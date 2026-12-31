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
from tempfile import NamedTemporaryFile

from . import __version__


MANIFEST = ".installed.json"
APP_NAME = re.compile(r"[a-z][a-z0-9_]*")
CONFIG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
RELEASE = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}")


def configuration_root(app, project=None):
    return (Path.cwd() if project is None else Path(project)) / ".agent-control" / app


def application_catalog():
    packaged = resources.files("apps")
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
    lock = directory.parent / f".{directory.name}.lock"
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)) as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"{directory}: another configuration install or update is running") from error
        yield


def install_configuration(directory, files, *, version, update=False):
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
        changes, conflicts = {}, []
        for name in sorted(previous.keys() | incoming.keys()):
            content = read_configuration_file(directory / name)
            before, current, new = previous.get(name), digest(content), incoming.get(name)
            if current == new or before == new:
                continue
            if current != before:
                conflicts.append(name)
            else:
                changes[name] = content, files.get(name)
        if conflicts:
            raise ValueError(f"{directory}: conflicting files: {', '.join(conflicts)}; "
                             "keep a copy of your changes and reconcile these files before retrying")
        directory.mkdir(exist_ok=True)
        for name, (expected, data) in changes.items():
            path = directory / name
            if read_configuration_file(path) != expected:
                raise ValueError(f"{path}: changed during installation; reconcile this file before retrying")
            write_configuration_file(path, data)
        updated = {"name": app, "version": version, "files": incoming}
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
    if args.mode == "run":
        return import_module(f"apps.{args.app}.entry").main(args.arguments)
    directory = configuration_root(args.app)
    files = {path.name: path.read_bytes() for path in package.joinpath("config").iterdir() if path.is_file()}
    previous = read_install_record(directory / MANIFEST, args.app)
    version = metadata["version"]
    changes = install_configuration(directory, files, version=version, update=args.mode == "update")
    if args.mode == "install" and previous is not None:
        print(f"{args.app} {previous['version']} already installed; use agent-control apps update {args.app} for new templates")
    else:
        transition = f"{previous['version']} -> {version}" if previous and previous["version"] != version else version
        detail = ", ".join(changes) if changes else "no configuration changes"
        print(f"{args.app} {transition}: {detail}")
    print(f"Read {directory.relative_to(Path.cwd()) / metadata['guide']}")
    print(metadata["setup"])
    return 0
