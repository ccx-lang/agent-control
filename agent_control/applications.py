"""Discover packaged applications and maintain their project configuration."""

import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
from importlib import import_module, resources
import json
import os
from pathlib import Path
import re
from shlex import join
import sys
from tempfile import NamedTemporaryFile

from . import __version__


BUNDLED_APPLICATIONS = f"{__package__}._apps"
MANIFEST = ".installed.json"
APP_NAME = re.compile(r"[a-z][a-z0-9_]*")
CONFIG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
RELEASE = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}")


def configuration_root(app, project=None):
    return (Path.cwd() if project is None else Path(project)) / ".agent-control" / app


def application_catalog():
    packaged = resources.files(BUNDLED_APPLICATIONS)
    return {path.name: path for path in packaged.iterdir()
            if APP_NAME.fullmatch(path.name) and path.is_dir() and path.joinpath("app.json").is_file()}


def release(value, *, location):
    if not isinstance(value, str) or not RELEASE.fullmatch(value):
        raise ValueError(f"{location}: expected a version in major.minor.patch form")
    return tuple(int(part) for part in value.split("."))


def read_metadata(package):
    path = package.joinpath("app.json")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    required = ("name", "version", "description", "requires_framework", "guide", "setup")
    if not isinstance(metadata, dict) or any(not isinstance(metadata.get(key), str)
                                             or not metadata[key].strip() for key in required):
        raise ValueError(f"{path}: expected nonempty {', '.join(required)}")
    if metadata["name"] != package.name:
        raise ValueError(f"{path}: name must match the package directory {package.name}")
    for key in ("version", "requires_framework"):
        release(metadata[key], location=f"{path} {key}")
    if not CONFIG_NAME.fullmatch(metadata["guide"]) or not package.joinpath("config", metadata["guide"]).is_file():
        raise ValueError(f"{path}: application guide does not exist")
    return metadata


def read_install_record(path, app):
    raw = read_configuration_file(path)
    if raw is None:
        return None
    record = json.loads(raw)
    if not isinstance(record, dict) or record.get("name") != app or not isinstance(record.get("files"), dict):
        raise ValueError(f"{path}: invalid installed configuration manifest for {app}")
    release(record.get("version"), location=f"{path} version")
    if any(not CONFIG_NAME.fullmatch(name)
           or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
           for name, value in record["files"].items()):
        raise ValueError(f"{path}: invalid configuration file fingerprint")
    if "runtime" in record and not isinstance(record["runtime"], dict):
        raise ValueError(f"{path}: runtime pin must be an object")
    return record


def digest(contents):
    return sha256(contents).hexdigest() if contents is not None else None


def read_configuration_file(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"{path}: expected a regular configuration file")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def write_configuration_file(path, data):
    if data is None:
        path.unlink()
        return
    with NamedTemporaryFile(dir=path.parent, prefix=".install-", delete=False) as staging:
        temporary = Path(staging.name)
        try:
            staging.write(data)
            staging.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def lock_configuration(directory):
    for candidate in (directory.parent, directory):
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_dir()):
            raise ValueError(f"{candidate}: expected an application directory; move the conflicting entry before retrying")
    directory.parent.mkdir(parents=True, exist_ok=True)
    owner = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"{directory.parent}: another configuration install or update is running") from error
        yield
    finally:
        os.close(owner)


def install_configuration(directory, files, *, version, update=False, accept_merged=(), runtime=None,
                          program=("agent-control",)):
    """Apply template changes after checking all affected files for conflicts."""
    if any(not CONFIG_NAME.fullmatch(name) for name in files):
        raise ValueError("packaged configuration must contain ordinary filenames")
    app = directory.name
    target_release = release(version, location=f"{app} version")
    incoming = {name: digest(data) for name, data in files.items()}
    with lock_configuration(directory):
        manifest = directory / MANIFEST
        record = read_install_record(manifest, app)
        if update and record is None:
            raise ValueError(f"{directory}: application is not installed; run apps install first")
        if record is not None:
            if not update:
                return []
            previous_version = record["version"]
            previous_release = release(previous_version, location=f"{manifest} version")
            if target_release < previous_release:
                raise ValueError(f"{app}: cannot update from {previous_version} to older version {version}")
            if target_release == previous_release and record["files"] != incoming:
                raise ValueError(f"{app}: configuration templates changed without an application version increase")
        previous = record["files"] if record is not None else {}
        accepted = set(accept_merged)
        changed_templates = {name for name in previous.keys() | incoming.keys() if previous.get(name) != incoming.get(name)}
        if unexpected := sorted(accepted - changed_templates):
            raise ValueError(f"{app}: --accept-merged requires files changed by the new template: {', '.join(unexpected)}")
        changes, conflicts = {}, []
        for name in sorted(previous.keys() | incoming.keys()):
            content = read_configuration_file(directory / name)
            before, current, new = previous.get(name), digest(content), incoming.get(name)
            if current == new or before == new:
                continue
            if current == before:
                changes[name] = content, files.get(name)
            elif name not in accepted:
                conflicts.append(name)
        if conflicts:
            export = join((*program, "apps", "template", app, "FILE", "--use-invoked-program"))
            retry = join((*program, "apps", "update", app, "--use-invoked-program"))
            raise ValueError(f"{directory}: conflicting files: {', '.join(conflicts)}; "
                             f"show incoming content with {export}; "
                             f"merge it into your local file and rerun {retry} "
                             "with --accept-merged FILE for each resolved conflict")
        directory.mkdir(exist_ok=True)
        for name, (expected, data) in changes.items():
            path = directory / name
            if read_configuration_file(path) != expected:
                raise ValueError(f"{path}: changed during installation; reconcile this file before retrying")
            write_configuration_file(path, data)
        updated = {"name": app, "version": version, "files": incoming}
        if runtime is not None:
            updated["runtime"] = runtime
        if record != updated:
            write_configuration_file(manifest, (json.dumps(updated, sort_keys=True, indent=2) + "\n").encode())
        return list(changes)


def main(argv):
    parser = argparse.ArgumentParser(prog="agent-control apps")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("list", help="list the packaged applications")
    for mode in ("install", "update"):
        command = modes.add_parser(mode, help=f"{mode} an application's project configuration")
        command.add_argument("app")
        if mode == "update":
            command.add_argument("--use-invoked-program", action="store_true",
                                 help="use this executable's templates instead of the deployed program")
            command.add_argument("--accept-merged", action="append", default=[], metavar="FILE",
                                 help="record a manually merged file while preserving its contents")
    template = modes.add_parser("template", help="print one packaged configuration file")
    template.add_argument("app")
    template.add_argument("file")
    template.add_argument("--use-invoked-program", action="store_true",
                          help="use this executable's template instead of the deployed program")
    deploy = modes.add_parser("deploy", help="deploy the configuration from a published branch")
    deploy.add_argument("app")
    deploy.add_argument("--branch", help="published branch (defaults to the previous or remote default branch)")
    deploy.add_argument("--expect-commit", help="refuse deployment unless the published branch has this commit")
    status = modes.add_parser("status", help="show the active deployment and its versions")
    status.add_argument("app")
    publication_test = modes.add_parser("test-publication", help="verify an application's offline publication protocol")
    publication_test.add_argument("app")
    run = modes.add_parser("run", help="run a packaged application")
    run.add_argument("app")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    catalog = application_catalog()
    if args.mode == "list":
        for name in sorted(catalog):
            info = read_metadata(catalog[name])
            print(f"{info['name']}\t{info['version']}\t{info['description']} (agent-control >= {info['requires_framework']})")
        return 0
    if args.app not in catalog:
        raise ValueError(f"unknown application {args.app!r}; run agent-control apps list")
    package = catalog[args.app]
    metadata = read_metadata(package)
    minimum = metadata["requires_framework"]
    if release(__version__, location="agent-control") < release(minimum, location=args.app):
        raise ValueError(f"{args.app} {metadata['version']} requires agent-control >= {minimum}; "
                         f"installed version is {__version__}; run uv tool upgrade agent-control")
    if args.mode in {"update", "template"}:
        from .deployment import maintenance_program

        entry = import_module(f"{BUNDLED_APPLICATIONS}.{args.app}.entry")
        maintenance_program(args.app, metadata["version"], ("apps", *argv), getattr(entry, "publication", None),
                            Path.cwd(), use_invoked=args.use_invoked_program)
    if args.mode == "run":
        return import_module(f"{BUNDLED_APPLICATIONS}.{args.app}.entry").main(args.arguments)
    if args.mode == "test-publication":
        from .conformance import FixtureFailure, run_publication_suite

        entry = import_module(f"{BUNDLED_APPLICATIONS}.{args.app}.entry")
        fixture = getattr(entry, "publication_fixture", None)
        if fixture is None:
            raise ValueError(f"{args.app}: provide entry.publication_fixture(directory) to test publication updates")
        try:
            report = run_publication_suite(args.app, metadata["version"], fixture)
        except FixtureFailure as error:
            print(json.dumps({"status": "failed", **error.report}, sort_keys=True))
            return 4
        except (ValueError, OSError) as error:
            print(json.dumps({"status": "failed", "detail": str(error)}, sort_keys=True))
            return 4
        print(json.dumps(report, sort_keys=True))
        return 0
    if args.mode in {"deploy", "status"}:
        from .deployment import (Deployment, installed_runtime, matches_runtime, publication_next_action,
                                 runtime_mismatch, use_equivalent_runtime)

        entry = import_module(f"{BUNDLED_APPLICATIONS}.{args.app}.entry")
        publication = getattr(entry, "publication", None)
        if publication is None:
            raise ValueError(f"{args.app}: this application does not define a publication source")
        source = publication(Path.cwd())
        deployment = Deployment(args.app, source.target, Path.cwd())
        running = installed_runtime(metadata["version"])
        if args.mode == "deploy":
            validate_candidate = getattr(entry, "validate_candidate", None)
            validate = None
            if validate_candidate is not None:
                project = Path.cwd()

                def validate(directory, record):
                    try:
                        validate_candidate(directory, project, offline=True)
                    except (OSError, ValueError) as error:
                        required = record.copy()
                        try:
                            use_equivalent_runtime(required, source, running)
                        except (OSError, ValueError):
                            # If equivalence cannot be checked, the published pin is still available.
                            required = record
                        if matches_runtime(required, running):
                            raise
                        raise ValueError(f"{error}\n{runtime_mismatch(required, running)}") from error

            report = deployment.deploy(source, args.branch, expected_commit=args.expect_commit, validate=validate)
        elif deployment.configuration.is_symlink():
            with deployment.locked():
                report = deployment.status()
        else:
            report = {"app": args.app, "target": source.target, "configuration": None}
        status = {**report, "installed": running, "matches": matches_runtime(report, running)}
        if args.mode == "status" and running["runtime_commit"]:
            if action := publication_next_action(report, source, running):
                status["next_action"] = action
        print(json.dumps(status, sort_keys=True))
        return 0
    if args.mode == "template":
        if not CONFIG_NAME.fullmatch(args.file) or not package.joinpath("config", args.file).is_file():
            raise ValueError(f"{args.app}: no packaged template named {args.file!r}")
        sys.stdout.buffer.write(package.joinpath("config", args.file).read_bytes())
        return 0
    directory = configuration_root(args.app)
    files = {path.name: path.read_bytes() for path in package.joinpath("config").iterdir() if path.is_file()}
    previous = read_install_record(directory / MANIFEST, args.app)
    version = metadata["version"]
    from .deployment import runtime_command, runtime_pin

    program = runtime_command()
    pin = previous.get("runtime") if previous else None
    if pin and pin.get("commit") != "publication" and previous["version"] != version:
        pin = None
    changes = install_configuration(directory, files, version=version, update=args.mode == "update",
                                    accept_merged=getattr(args, "accept_merged", ()), runtime=runtime_pin(pin), program=program)
    if args.mode == "install" and previous is not None:
        update = join((*program, "apps", "update", args.app, "--use-invoked-program"))
        print(f"{args.app} {previous['version']} already installed; use {update} for new templates")
    else:
        transition = f"{previous['version']} -> {version}" if previous and previous["version"] != version else version
        detail = ", ".join(changes) if changes else "no configuration changes"
        print(f"{args.app} {transition}: {detail}")
    print(f"Read {directory.relative_to(Path.cwd()) / metadata['guide']}")
    print(metadata["setup"].replace("{program}", join(program)))
    return 0
