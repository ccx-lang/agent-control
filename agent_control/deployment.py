"""Deploy a published application configuration and pin it for each role process."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
from shutil import rmtree
import subprocess
import sys
import time
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import urlsplit

from . import __version__
from .api import json_text
from .applications import (CONFIG_NAME, MANIFEST, digest, read_configuration_file, read_install_record, release,
                           write_configuration_file)
from .workflow import markdown_headings, title_key


COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
DEPLOYMENT_RECORD = ".deployment.json"
CONFIG_SUFFIXES = {".json", ".md", ".rules", ".toml", ".txt", ".yaml", ".yml"}
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_CONFIGURATION_BYTES = 32 * 1024 * 1024
MAX_MANAGED_TOOLS = 8
RUNTIME_FIELDS = ("framework", "app_version", "runtime_url", "runtime_commit")


class RuntimeMismatch(ValueError):
    pass


class PublicationUnavailable(ValueError):
    pass


def package_url(url):
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return None
    try:
        address = urlsplit(url)
    except ValueError:
        return None
    if (address.scheme != "https" or not address.netloc or address.username or
            address.password or address.query or address.fragment or not address.path.strip("/")):
        return None
    return url.rstrip("/").removesuffix(".git")


def installed_source():
    # The checkout may contain an unrelated egg-info. Read metadata beside the loaded package.
    package_root = Path(__file__).resolve().parents[1]
    package = next(metadata.distributions(name="agent-control", path=[str(package_root)]), None)
    if package is None:
        return None
    try:
        direct = json.loads(package.read_text("direct_url.json") or "{}")
        vcs = direct["vcs_info"]
        url, commit = package_url(direct["url"]), vcs["commit_id"]
    except (KeyError, TypeError, ValueError):
        return None
    if url and vcs.get("vcs") == "git" and isinstance(commit, str) and COMMIT.fullmatch(commit):
        return url, commit
    return None


def installed_runtime(application_version):
    url, commit = installed_source() or (None, None)
    return {"framework": __version__, "app_version": application_version, "runtime_url": url, "runtime_commit": commit}


def matches_runtime(record, running):
    return all(record.get(field) == value for field, value in running.items())


def runtime_command():
    launcher = Path(sys.argv[0]).absolute()
    if launcher.name == "agent-control" and launcher.is_file():
        return (str(launcher),)
    if launcher.resolve() == Path(__file__).resolve().with_name("__main__.py"):
        return (sys.executable, "-m", "agent_control")
    return ("agent-control",)


def running_launcher(launcher):
    return launcher.resolve().parent.parent == Path(sys.prefix).resolve()


def uv_directories():
    environment = Path(sys.prefix)
    launcher = Path(runtime_command()[0])
    if ((environment / "uv-receipt.toml").is_file() and launcher.is_absolute() and
            launcher.resolve() == (environment / "bin/agent-control").resolve()):
        return environment.parent, launcher.parent
    return None


def install_command(record):
    pin = shlex.quote(f"git+{record['runtime_url']}@{record['runtime_commit']}")
    command = f"uv tool install --reinstall {pin}"
    if directories := uv_directories():
        tools, bin_directory = directories
        command = (f"UV_TOOL_DIR={shlex.quote(str(tools))} "
                   f"UV_TOOL_BIN_DIR={shlex.quote(str(bin_directory))} {command}")
    return command


def runtime_pin(previous=None):
    if previous and previous.get("commit") == "publication":
        return {**previous, "framework": __version__}
    if source := installed_source():
        url, commit = source
        return {"framework": __version__, "url": url, "commit": commit}
    return previous


def config_file(path):
    if path == MANIFEST:
        return True
    parts = PurePosixPath(path).parts
    return bool(parts and all(CONFIG_NAME.fullmatch(part) and part not in {".", ".."} for part in parts)
                and PurePosixPath(path).suffix in CONFIG_SUFFIXES)


def validate_contents(path, contents):
    if not isinstance(contents, bytes) or len(contents) > MAX_FILE_BYTES:
        raise ValueError(f"published configuration {path}: expected a small file")
    if re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----", contents) or contents.startswith(b"SQLite format 3\0"):
        raise ValueError(f"published configuration {path}: move private keys and state outside configuration")


def validate_references(application):
    root = application.root.resolve()
    headings = {}

    def referenced_file(reference, location):
        filename = reference[1:].split("#", 1)[0]
        path = root / filename
        if not config_file(filename) or not path.is_file() or not path.resolve().is_relative_to(root):
            raise ValueError(f"{location}: {reference}: publish the referenced file inside the application's configuration "
                             "and deploy it again")
        return path

    for reference in application.controller.prompt_refs:
        referenced_file(reference, application.controller.prompt_file)
    for step in application.workflow.steps:
        workflow = step.reference[1:].split("#", 1)[0]
        location = f"{root / workflow}: step {step.title!r} ({step.id})"
        referenced_file(step.reference, location)
        for reference in step.refs:
            path = referenced_file(reference, location)
            if path not in headings:
                indexed = {}
                for line, title in markdown_headings(path.read_text(encoding="utf-8").splitlines()):
                    indexed.setdefault(title_key(title), []).append(line)
                headings[path] = indexed
            section = reference.split("#", 1)[1]
            matches = headings[path].get(title_key(section), [])
            if not matches:
                raise ValueError(f"{location}: {reference}: missing heading in {path.name}; restore it or update refs")
            if len(matches) != 1:
                lines = ", ".join(map(str, matches))
                raise ValueError(f"{location}: {reference}: ambiguous heading at {path.name} lines {lines}; "
                                 "use unique headings and update refs")


def git(directory, *arguments):
    command = arguments[0]
    access_remote = command in {"ls-remote", "fetch"}
    # Remote reads use the account's credential helpers inside the temporary repository.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    if not access_remote:
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "-c", "protocol.ext.allow=never",
             "-c", f"core.hooksPath={os.devnull}", *arguments],
            env=env, capture_output=True, timeout=90,
        )
    except OSError as error:
        raise ValueError(f"git {command}: cannot run Git; check the Git installation") from error
    except subprocess.TimeoutExpired:
        raise PublicationUnavailable(
            f"git {command}: timed out after 90 seconds; check access to the publication source") from None
    if result.returncode:
        if access_remote:
            # Credential helpers and servers can include secrets in stderr.
            raise PublicationUnavailable(
                f"git {command}: cannot read the published repository; check the branch and verify "
                "that GIT_TERMINAL_PROMPT=0 git ls-remote origin succeeds in the target checkout")
        error = result.stderr.decode(errors="replace").strip()[:500]
        raise ValueError(f"git {command}: {error}; check the published branch and configuration")
    return result.stdout


@dataclass(frozen=True)
class GitPublication:
    target: str
    url: str
    remote: str

    def latest(self, branch=None):
        with TemporaryDirectory(prefix="agent-control-publication-") as directory:
            git(directory, "init", "--bare", "--template=")
            if branch is None:
                return self.default_head(directory)
            ref = f"refs/heads/{branch}"
            git(directory, "check-ref-format", ref)
            reply = git(directory, "ls-remote", "--exit-code", "--refs", "--", self.remote, ref)
            revision, _, actual = reply.strip().partition(b"\t")
            if actual != ref.encode() or not COMMIT.fullmatch(revision.decode()):
                raise PublicationUnavailable(f"the remote did not report the published branch {branch}")
            return branch, revision.decode()

    def default_head(self, directory):
        head = git(directory, "ls-remote", "--symref", "--exit-code", "--", self.remote, "HEAD")
        branch = re.search(rb"^ref: refs/heads/(.+)\tHEAD$", head, re.M)
        commit = re.search(rb"^([0-9a-f]+)\tHEAD$", head, re.M)
        if not branch or not commit or not COMMIT.fullmatch(commit[1].decode()):
            raise ValueError("the remote did not report its default branch and commit; check the remote HEAD")
        return branch[1].decode(), commit[1].decode()

    def read(self, app, branch=None):
        with TemporaryDirectory(prefix="agent-control-publication-") as directory:
            git(directory, "init", "--bare", "--template=")
            if branch is None:
                branch, _ = self.default_head(directory)
            ref = f"refs/heads/{branch}"
            git(directory, "check-ref-format", ref)
            git(directory, "fetch", "--depth=1", "--no-tags", "--", self.remote, ref)
            commit = git(directory, "rev-parse", "FETCH_HEAD").decode().strip()
            tree = f"{commit}:.agent-control/{app}"
            entries = git(directory, "ls-tree", "-rlz", tree).split(b"\0")
            files, skipped, total = {}, [], 0
            for entry in filter(None, entries):
                header, raw_path = entry.split(b"\t", 1)
                path = raw_path.decode(errors="surrogateescape")
                if not config_file(path):
                    skipped.append(path)
                    continue
                mode, kind, blob, size = header.split()
                if kind != b"blob" or mode not in {b"100644", b"100755"}:
                    raise ValueError(f"published configuration {path}: expected a regular file")
                total += int(size)
                if int(size) > MAX_FILE_BYTES or total > MAX_CONFIGURATION_BYTES:
                    raise ValueError(f"published configuration {path}: remove large files before deployment")
                files[path] = git(directory, "cat-file", "blob", blob.decode())
        return branch, commit, files, skipped

    def program_identity(self, commit, branch=None):
        if not COMMIT.fullmatch(commit):
            raise ValueError("program identity requires a complete commit identifier")
        with TemporaryDirectory(prefix="agent-control-program-") as directory:
            git(directory, "init", "--bare", "--template=")
            try:
                git(directory, "fetch", "--depth=1", "--no-tags", "--", self.remote, commit)
            except PublicationUnavailable:
                # Some Git servers only serve advertised refs, even for their reachable commits.
                if branch is None:
                    branch, _ = self.default_head(directory)
                ref = f"refs/heads/{branch}"
                git(directory, "check-ref-format", ref)
                git(directory, "fetch", "--no-tags", "--", self.remote, ref)
                try:
                    git(directory, "cat-file", "-e", f"{commit}^{{commit}}")
                except ValueError:
                    return None
            tree = git(directory, "ls-tree", "-rz", commit, "--",
                       "agent_control", "apps", "pyproject.toml", "setup.cfg", "setup.py", "MANIFEST.in")
            inputs = []
            for entry in filter(None, tree.split(b"\0")):
                header, _, filename = entry.partition(b"\t")
                if filename.lower().endswith((b".md", b".rst")) or re.match(rb"^apps/[^/]+/config/", filename):
                    continue
                if re.fullmatch(rb"apps/[^/]+/app\.json", filename):
                    metadata = json.loads(git(directory, "cat-file", "blob", header.split()[-1].decode()))
                    program = {key: value for key, value in metadata.items()
                               if key not in {"version", "description", "guide", "setup"}}
                    entry = filename + b"\t" + json_text(program).encode()
                inputs.append(entry)
            return digest(b"\0".join(inputs))


def publication_record(app, source, branch, commit, directory):
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError("the publication source must report a complete commit identifier")
    record = read_install_record(directory / MANIFEST, app)
    runtime = record.get("runtime") if record else None
    if not isinstance(runtime, dict):
        raise ValueError(f"published {app} has no runtime pin; install agent-control from a Git commit, "
                         f"run agent-control apps update {app}, and publish the configuration")
    framework = runtime.get("framework")
    release(framework, location=f"published {app} framework version")
    url, revision = package_url(runtime.get("url")), runtime.get("commit")
    identity = None
    if revision == "publication":
        if url != package_url(source.url):
            raise ValueError("a publication runtime pin must name the repository supplying the configuration")
        revision = commit
        if identity_for := getattr(source, "program_identity", None):
            identity = identity_for(commit, branch)
    if not url or not isinstance(revision, str) or not COMMIT.fullmatch(revision):
        raise ValueError(f"published {app} runtime must name an HTTPS Git repository and a complete commit")
    return {"app": app, "target": source.target, "branch": branch, "commit": commit,
            "framework": framework, "app_version": record["version"], "runtime_url": url,
            "runtime_commit": revision, **({"program_identity": identity} if identity else {})}


def use_equivalent_runtime(record, source, running):
    revision = running.get("runtime_commit")
    if (not record.get("program_identity") or not isinstance(revision, str) or not COMMIT.fullmatch(revision)
            or record["framework"] != running["framework"] or record["runtime_url"] != running["runtime_url"]):
        return
    if revision != record["runtime_commit"]:
        identity = running.get("program_identity") or source.program_identity(revision, record["branch"])
        if identity != record["program_identity"]:
            return
        record["runtime_commit"] = revision
    if record["app_version"] != running["app_version"]:
        record["configuration_version"] = record["app_version"]
        record["app_version"] = running["app_version"]


def runtime_mismatch(record, running):
    return RuntimeMismatch(
        f"{record['app']} deployment {record['commit']} needs framework {record['framework']} "
        f"and app {record['app_version']} from {record['runtime_commit']}; "
        f"running framework {running['framework']} and app {running['app_version']} "
        f"from {running['runtime_commit'] or 'an unpinned install'}. "
        f"Stop roles using this tool environment, then run {install_command(record)}")


def publication_next_action(record, source, running):
    if not record.get("configuration") or matches_runtime(record, running):
        return None
    try:
        with TemporaryDirectory(prefix="agent-control-status-") as directory:
            preview = Deployment(record["app"], record["target"], data_directory=directory)
            with preview.locked(install=True), preview.prepare(source, record["branch"]) as (_, published, _):
                use_equivalent_runtime(published, source, running)
    except (OSError, ValueError) as error:
        return {"action": "check_publication", "error": str(error)}
    version = {"commit": published["commit"], "runtime_commit": published["runtime_commit"]}
    if matches_runtime(published, running):
        return {"action": "start_listener", **version}
    return {"action": "install", **version, "command": install_command(published)}


def maintenance_program(app, version, arguments, publication, project, *, role=None, use_invoked=False):
    def announce(selection, program):
        revision = program["runtime_commit"] or "unpinned install"
        print(f"{app}: using {selection} program (framework {program['framework']}, "
              f"app {program['app_version']}, {revision})", file=sys.stderr, flush=True)

    if use_invoked:
        announce("invoked", installed_runtime(version))
        return
    if publication is None:
        return
    try:
        source = publication(project)
        deployment = Deployment(app, source.target, project)
    except (OSError, RuntimeError, ValueError):
        # Maintenance can also be used to prepare configuration outside a deployed checkout.
        return
    if not deployment.configuration.is_symlink():
        return
    with deployment.locked():
        record = deployment.role_status(role) if role else deployment.status()
        running = installed_runtime(version)
        if matches_runtime(record, running):
            return
        launcher = deployment.launcher(record)
        if launcher is None or running_launcher(launcher):
            raise RuntimeMismatch(f"{runtime_mismatch(record, running)}\n"
                                  "To prepare a different release with this program, use --use-invoked-program.")
        announce("deployed", record)
        # The installed launcher must import its own program, even when invoked from a source checkout.
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith("PYTHON") and name != "__PYVENV_LAUNCHER__"}
        environment["PYTHONNOUSERSITE"] = "1"
        os.execve(str(launcher), (str(launcher), *arguments), environment)


class Deployment:
    def __init__(self, app, target, project=None, *, data_directory=None):
        data = Path(data_directory or os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        self.app = app
        self.target = target
        self.root = (data / "agent-control/deployments" / app).resolve() / digest(target.encode())
        if project is not None and self.root.is_relative_to(project.resolve()):
            raise ValueError("deployment data directory is inside this checkout; set XDG_DATA_HOME outside it")
        self.configuration = self.root / "current"
        self.baseline_file = self.root / ".configuration-baseline.json"

    def missing(self):
        return ValueError(f"no deployed {self.app} configuration for {self.target}; "
                          f"run agent-control apps deploy {self.app} from the target checkout")

    @contextmanager
    def locked(self, *, install=False):
        if install:
            self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        elif not self.root.is_dir():
            raise self.missing()
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if install else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(f"{self.app} deployment for {self.target} is in use; "
                                 "stop the roles and Webhook before deploying, or retry after the deployment finishes") from error
            yield
        finally:
            os.close(fd)

    def release_status(self, configuration):
        snapshot = configuration.resolve()
        if snapshot.parent != self.root or not snapshot.name.startswith("release-"):
            raise ValueError(f"invalid deployment path for {self.target}; deploy the published configuration again")
        try:
            record = json.loads((snapshot / DEPLOYMENT_RECORD).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"cannot read deployment for {self.target}; deploy the published configuration again") from error
        if not isinstance(record, dict) or (record.get("app"), record.get("target")) != (self.app, self.target):
            raise ValueError(f"invalid deployment record for {self.target}; deploy the published configuration again")
        if (any(not isinstance(record.get(field), str) or not record[field]
                for field in ("branch", "commit", "framework", "app_version", "runtime_url", "runtime_commit"))
                or not COMMIT.fullmatch(record["commit"]) or not COMMIT.fullmatch(record["runtime_commit"])
                or record["runtime_url"] != package_url(record["runtime_url"])):
            raise ValueError(f"invalid deployment version for {self.target}; deploy the published configuration again")
        return {**record, "configuration": str(configuration)}

    def status(self):
        if not self.configuration.is_symlink():
            raise self.missing()
        return self.release_status(self.configuration)

    def role_pointer(self, role):
        if not CONFIG_NAME.fullmatch(role):
            raise ValueError("invalid deployment role")
        return self.root / f"role-{role}"

    def role_status(self, role):
        pointer = self.role_pointer(role)
        current = pointer if pointer.is_symlink() else self.configuration
        if not current.is_symlink():
            raise self.missing()
        return self.release_status(current.resolve())

    def launcher(self, record):
        relative = record.get("launcher")
        if relative is None:
            return None
        if not isinstance(relative, str) or not re.fullmatch(r"runtime-[a-z0-9_]+/bin/agent-control", relative):
            raise ValueError("invalid managed tool path in deployment")
        path = self.root / relative
        if not path.is_file() or not path.resolve().is_relative_to(path.parent.parent):
            raise ValueError(f"managed tool missing from deployment: {path}")
        return path

    def install_program(self, record, stage, validate, *, lifetime=None):
        with self.changing():
            self.prune_tools()
            if len(list(self.root.glob("runtime-*"))) >= MAX_MANAGED_TOOLS:
                raise ValueError("all managed tool slots are in use; wait for an existing role or install to finish")
            folder = Path(mkdtemp(prefix="runtime-", dir=self.root))
            lease = os.open(folder / ".lease", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        launcher = folder / "bin/agent-control"
        try:
            result = subprocess.run(
                ["uv", "tool", "install", "--reinstall", f"git+{record['runtime_url']}@{record['runtime_commit']}"],
                env={**os.environ, "UV_TOOL_DIR": str(folder / "tools"), "UV_TOOL_BIN_DIR": str(launcher.parent)},
                capture_output=True, timeout=120, pass_fds=(lease,),
            )
            if result.returncode or not launcher.is_file():
                raise ValueError("uv could not install the project-owned tool; check access to the published program")
            python = launcher.resolve().with_name("python")
            script = (
                "import sys; from agent_control.applications import application_catalog, read_metadata; "
                "from agent_control.deployment import installed_runtime; from agent_control.api import json_text; "
                "print(json_text(installed_runtime(read_metadata(application_catalog()[sys.argv[1]])['version'])))"
            )
            probe = subprocess.run([str(python), "-I", "-c", script, self.app],
                                   capture_output=True, text=True, timeout=15, check=True)
            expected = {field: record[field] for field in RUNTIME_FIELDS}
            if json.loads(probe.stdout) != expected:
                raise ValueError("the installed program does not match the published runtime pin")
            validate(stage, python)
            record["launcher"] = launcher.relative_to(self.root).as_posix()
            (stage / DEPLOYMENT_RECORD).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
        except BaseException:
            self.release_tool(lease)
            raise
        if lifetime is not None:
            lifetime.callback(self.release_tool, lease)
        else:
            os.close(lease)
        return launcher

    def release_tool(self, lease):
        os.close(lease)
        try:
            with self.changing():
                self.prune_tools()
        except PublicationUnavailable as error:
            print(f"publication tool cleanup: {error}", file=sys.stderr, flush=True)

    @contextmanager
    def changing(self):
        fd = os.open(self.root / ".change.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + 3
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as error:
                    if time.monotonic() >= deadline:
                        raise PublicationUnavailable(f"deployment for {self.target} is being updated; retry shortly") from error
                    time.sleep(0.05)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def candidate(self):
        with ExitStack() as lifetime:
            with self.changing():
                temporary = TemporaryDirectory(prefix=".candidate-", dir=self.root)
                try:
                    lease = os.open(temporary.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                except OSError:
                    temporary.cleanup()
                    raise
                lifetime.callback(os.close, lease)
                lifetime.callback(temporary.cleanup)
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield Path(temporary.name)

    @contextmanager
    def prepare(self, source, branch, expected_commit=None, *, previous=None):
        branch, commit, files, skipped = source.read(self.app, branch)
        if expected_commit is not None and commit != expected_commit:
            raise PublicationUnavailable(f"{branch} publishes {commit}, but --expect-commit names {expected_commit}; "
                                         "use the intended published branch and confirm its current commit")
        with self.candidate() as stage:
            total = 0
            for name, contents in files.items():
                if not config_file(name):
                    raise ValueError(f"invalid published configuration path: {name}")
                validate_contents(name, contents)
                total += len(contents)
                if total > MAX_CONFIGURATION_BYTES:
                    raise ValueError("published configuration is too large; remove files before deployment")
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
            record = publication_record(self.app, source, branch, commit, stage)
            if previous:
                use_equivalent_runtime(record, source, previous)
                if previous.get("launcher") and matches_runtime(record, {field: previous[field] for field in RUNTIME_FIELDS}):
                    record["launcher"] = previous["launcher"]
            (stage / DEPLOYMENT_RECORD).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
            yield stage, record, sorted(skipped)

    def activate(self, stage):
        if not self.baseline_file.exists():
            # Older roles shared current and did not record the release they last used.
            try:
                baseline = self.release_status(self.configuration.resolve()) if self.configuration.is_symlink() else None
            except ValueError:
                baseline = None
            if baseline:
                baseline = saved_configuration(baseline)
            write_configuration_file(self.baseline_file, json_text(baseline).encode())
        snapshot = self.root / f"release-{stage.name.removeprefix('.candidate-')}"
        stage.replace(snapshot)
        try:
            self.point(self.configuration, snapshot)
        finally:
            if self.configuration.resolve() != snapshot:
                rmtree(snapshot)
        return snapshot

    def initial_configuration(self):
        contents = read_configuration_file(self.baseline_file)
        return json.loads(contents) if contents is not None else None

    @staticmethod
    def point(pointer, snapshot):
        link = pointer.with_name(f".{pointer.name}-{snapshot.name}")
        try:
            link.symlink_to(snapshot.name, target_is_directory=True)
            link.replace(pointer)
        finally:
            link.unlink(missing_ok=True)

    def prune(self, *, keep_previous=False):
        retained = {link.resolve() for link in (self.configuration, *self.root.glob("role-*")) if link.is_symlink()}
        previous = [path for path in self.root.glob("release-*")
                    if path not in retained and path.is_dir() and not path.is_symlink()]
        if keep_previous and previous:
            previous.remove(max(previous, key=lambda path: path.stat().st_mtime_ns))
        for path in previous:
            rmtree(path)
        self.prune_candidates()

    def prune_candidates(self):
        for stage in self.root.glob(".candidate-*"):
            if not stage.is_dir() or stage.is_symlink():
                continue
            try:
                lease = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            try:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    rmtree(stage)
                except FileNotFoundError:
                    pass
            finally:
                os.close(lease)

    def prune_tools(self):
        running = Path(sys.prefix).resolve()
        retained = set()
        for release in self.root.glob("release-*"):
            if release.is_symlink() or not release.is_dir():
                continue
            record = self.release_status(release)
            if launcher := record.get("launcher"):
                retained.add(PurePosixPath(launcher).parts[0])
        for tool in self.root.glob("runtime-*"):
            if tool.name in retained or not tool.is_dir() or tool.is_symlink() or running.is_relative_to(tool):
                continue
            lease = os.open(tool / ".lease", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                rmtree(tool)
            finally:
                os.close(lease)

    def apply(self, stage, record, role):
        with self.locked(), self.changing():
            current = self.status()
            if record.get("launcher"):
                self.launcher(record)
            same_release = current["commit"] == record["commit"] and all(
                current[field] == record[field] for field in RUNTIME_FIELDS
            )
            if same_release and (not record.get("launcher") or current.get("launcher")):
                snapshot = self.configuration.resolve()
            else:
                snapshot = self.activate(stage)
            self.point(self.role_pointer(role), snapshot)
            self.prune(keep_previous=True)
            self.prune_tools()
            return self.release_status(snapshot)

    def deploy(self, source, branch=None, *, expected_commit=None, validate=None):
        if expected_commit is not None and not COMMIT.fullmatch(expected_commit):
            raise ValueError("--expect-commit requires a complete published commit identifier")
        with self.locked(install=True):
            if branch is None and self.configuration.is_symlink():
                branch = self.status()["branch"]
            with self.prepare(source, branch, expected_commit) as (stage, record, skipped):
                if validate is not None:
                    validate(stage, record)
                with self.changing():
                    self.activate(stage)
                    for pointer in self.root.glob("role-*"):
                        if pointer.is_symlink():
                            pointer.unlink()
                    self.prune()
                    self.prune_tools()
            return {**record, "configuration": str(self.configuration), "skipped": skipped}

    @contextmanager
    def use(self, application_version, *, role=None, pin=False):
        with self.locked():
            with self.changing():
                if pin:
                    self.prune_candidates()
                if role is not None and (pin or self.role_pointer(role).is_symlink()):
                    record = self.role_status(role)
                else:
                    record = self.status()
                running = installed_runtime(application_version)
                if not matches_runtime(record, running):
                    raise runtime_mismatch(record, running)
                if pin:
                    self.point(self.role_pointer(role), Path(record["configuration"]))
            yield record


def configuration_fingerprints(directory):
    root = Path(directory)
    return {path.relative_to(root).as_posix(): digest(path.read_bytes())
            for path in root.rglob("*") if path.is_file() and path.name not in {DEPLOYMENT_RECORD, MANIFEST}}


def saved_configuration(record):
    return {**record, "configuration_fingerprints": configuration_fingerprints(record["configuration"])}


def changed_files(before, after):
    return [name for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]


def update_task(role, current, data):
    identity = digest(json_text([current["app"], current["target"], role, data["branch"], data["commit"]]).encode())[:24]
    return {"id": identity, "kind": "deployment_update", "state": "active", "data": data,
            "title": "Published application update", "configuration": current["configuration"]}


class PublishedUpdates:
    def __init__(self, deployment, source, role, record, validate, *, report=None, install=None):
        self.deployment = deployment
        self.source = source
        self.role = role
        self.record = record
        self.validate = validate
        self.query = None
        self.next_poll = 0
        self.reload = False
        self.printed = False
        self.error = None
        self.report = report
        self.reporting = None
        self.reported = None
        self.report_error = None
        self.next_report = 0
        self.desired = None
        self.install = install
        self.launcher = None
        self.silent = None
        self.preparing = None
        self.prepared = None
        self.retry_after = 0

    def record_running(self, store, record=None):
        record = self.record if record is None else record
        previous, task, written, _ = store.deployment_update()
        if previous is None and store.has_checks():
            previous = self.deployment.initial_configuration()
        same_target = previous and (previous["app"], previous["target"]) == (record["app"], record["target"])
        same_release = same_target and all(previous[field] == record[field] for field in ("commit", "configuration", "branch"))
        fingerprints = previous.get("configuration_fingerprints") if same_release else None
        if fingerprints is None:
            fingerprints = configuration_fingerprints(record["configuration"])
        running = {**record, "configuration_fingerprints": fingerprints}
        completed = None
        undelivered = bool(task and task["state"] == "done" and not written)
        baseline = previous.get("configuration_notice_baseline") if same_target and undelivered else None
        if same_target and not same_release:
            if baseline is None:
                before = previous.get("configuration_fingerprints")
                if before is None and Path(previous["configuration"]).is_dir():
                    before = configuration_fingerprints(previous["configuration"])
                if before is not None:
                    baseline = {"commit": previous["commit"], "files": before}
            if baseline is not None:
                files = changed_files(baseline["files"], fingerprints)
                if files or undelivered:
                    completed = self.completed_configuration(baseline["commit"], record, task, written, files)
        notice_pending = (undelivered and same_release) or (completed is not None and not completed[1])
        if baseline is not None and notice_pending:
            running["configuration_notice_baseline"] = baseline
        store.running_deployment(running, completed=completed)

    def completed_configuration(self, previous_commit, record, task, written, files):
        data = {"branch": record["branch"], "commit": record["commit"], "current": previous_commit,
                "files": files, "action": "configuration", "runtime_commit": record["runtime_commit"],
                "runtime_url": record["runtime_url"]}
        prior = task["data"] if task and (task["state"] == "active" or (task["state"] == "done" and not written)) else None
        same_update = prior and prior["branch"] == data["branch"] and (
            prior["commit"] == data["commit"] or prior.get("current") == data["current"]
        )
        completed = update_task(self.role, record, data)
        if same_update:
            completed["id"] = task["id"]
        completed["state"] = "done"
        already_written = not files or bool(same_update and written and prior["action"] != "invalid" and prior["files"] == files)
        return completed, already_written

    def inspect(self, known):
        branch, commit = self.source.latest(self.record["branch"])
        if branch != self.record["branch"] or commit == self.record["commit"]:
            return (branch, commit), None
        if known and known["state"] == "active" and commit == known["data"]["commit"]:
            return (branch, commit), known
        data = {"branch": branch, "commit": commit, "current": self.record["commit"], "files": []}
        try:
            with self.deployment.prepare(self.source, branch, commit, previous=self.record) as (stage, record, _):
                data["files"] = changed_files(configuration_fingerprints(self.record["configuration"]),
                                              configuration_fingerprints(stage))
                if matches_runtime(record, installed_runtime(self.record["app_version"])):
                    if data["files"]:
                        self.validate(stage)
                        data["action"] = "configuration"
                    else:
                        data["action"] = "metadata"
                else:
                    data["action"] = "program"
                    data["install"] = install_command(record)
                    data["runtime_commit"] = record["runtime_commit"]
                    data["runtime_url"] = record["runtime_url"]
        except PublicationUnavailable:
            raise
        except ValueError as error:
            data["action"] = "invalid"
            data["error"] = str(error)
        return (branch, commit), update_task(self.role, self.record, data)

    def prepare_update(self, task):
        branch, commit = task["data"]["branch"], task["data"]["commit"]
        with ExitStack() as resources:
            stage, record, _ = resources.enter_context(
                self.deployment.prepare(self.source, branch, commit, previous=self.record))
            if matches_runtime(record, installed_runtime(self.record["app_version"])):
                if task["data"]["action"] != "metadata":
                    self.validate(stage)
            elif self.install is not None and record["runtime_url"] == self.record["runtime_url"]:
                self.install(record, stage, resources)
            else:
                raise RuntimeMismatch("the prepared program does not match the role's runtime")
            if self.source.latest(branch) != (branch, commit):
                raise PublicationUnavailable("the publication changed during preparation")
            return task["id"], stage, record, resources.pop_all()

    def apply(self, task):
        if self.prepared is None or self.prepared[0] != task["id"]:
            return False
        _, stage, record, resources = self.prepared
        self.prepared = None
        with resources:
            deployed = self.deployment.apply(stage, record, self.role)
            self.launcher = self.deployment.launcher(deployed)
        return True

    def close(self):
        if self.prepared is not None:
            self.prepared[3].close()
            self.prepared = None
        if self.preparing is not None:
            _, future = self.preparing
            self.preparing = None

            def discard(finished):
                if not finished.cancelled() and finished.exception() is None:
                    finished.result()[3].close()

            future.add_done_callback(discard)

    def write_notice(self, store, task, out, command):
        data = task["data"]
        fields = ("branch", "commit", "current", "files", "action", "runtime_commit")
        message = {field: data[field] for field in fields if field in data}
        notice = {"kind": task["kind"], "task": task["id"], "configuration": task["configuration"], "message": message}
        if command:
            notice["check"] = [*command, "task", task["id"], "--state", str(store.path)]
        print(json_text(notice), file=out, flush=True)
        store.mark_deployment_update(task["id"])
        self.printed = True

    def notify_activated(self, store, out, command):
        _, task, written, _ = store.deployment_update()
        if task and task["state"] == "done" and not written:
            self.write_notice(store, task, out, command)
            return True
        return False

    def advance(self, store, workers, now, interval, out, *, idle, once=False, command=()):
        _, task, written, ready = store.deployment_update()
        if self.query is not None and self.query.done():
            query, self.query = self.query, None
            try:
                self.desired, result = query.result()
            except Exception as error:
                if str(error) != self.error:
                    self.error = str(error)
                    print(f"publication: {error}", file=sys.stderr, flush=True)
            else:
                self.error = None
                self.silent = result if result and result["data"]["action"] == "metadata" else None
                if result is not None and not self.silent and result != task:
                    store.save_deployment_update(result)
                    _, task, written, ready = store.deployment_update()
                elif (result is None or self.silent) and task and task["state"] == "active":
                    store.cancel_deployment_update(task)
                    task, written, ready = None, False, False

        if task and not written:
            self.write_notice(store, task, out, command)

        desired_task = self.silent or task
        can_prepare = self.can_prepare(desired_task)
        if self.preparing is not None and self.preparing[1].done():
            preparing, future = self.preparing
            self.preparing = None
            try:
                self.prepared = future.result()
            except Exception as error:
                if desired_task and preparing == desired_task["id"]:
                    self.retry_after = now + max(1, interval)
                    if not self.silent:
                        desired_task["data"]["error"] = str(error)
                        desired_task["data"]["retry_at"] = time.time() + max(1, interval)
                        store.save_deployment_update(desired_task)
                    print(f"publication preparation: {error}", file=sys.stderr, flush=True)
        if self.prepared is not None:
            if not can_prepare or self.prepared[0] != desired_task["id"]:
                self.prepared[3].close()
                self.prepared = None
            elif idle or ready or self.silent:
                self.reload = desired_task
                return True
        if (can_prepare and self.prepared is None and self.preparing is None and now >= self.retry_after
                and time.time() >= desired_task["data"].get("retry_at", 0)):
            self.preparing = desired_task["id"], workers.submit(self.prepare_update, desired_task)
        if once and self.printed and self.preparing is None:
            return True
        if self.query is None and now >= self.next_poll:
            self.next_poll = now + interval
            self.query = workers.submit(self.inspect, task)
        if self.report is not None:
            self.publish_version(workers, now)
        return False

    def can_prepare(self, task):
        if not task or task["state"] != "active" or (task["data"]["branch"], task["data"]["commit"]) != self.desired:
            return False
        data = task["data"]
        return (data["action"] in {"metadata", "configuration"}
                or (data["action"] == "program" and self.install is not None
                    and data["runtime_url"] == self.record["runtime_url"]))

    def publish_version(self, workers, now):
        if self.reporting is not None and self.reporting[1].done():
            revision, report = self.reporting
            self.reporting = None
            try:
                report.result()
            except Exception as error:
                if str(error) != self.report_error:
                    self.report_error = str(error)
                    print(f"publication version report: {error}", file=sys.stderr, flush=True)
            else:
                self.reported = revision
                self.report_error = None
        if self.reporting is None and self.desired and now >= self.next_report:
            branch, commit = self.desired
            if branch == self.record["branch"] and commit != self.reported:
                self.next_report = now + 60
                self.reporting = commit, workers.submit(self.report, commit, self.record)


def run_published_role(deployment, source, role, version, validate, invoke, store, *,
                       once=False, deadline=None, restart=None, report=None, install=None):
    """Run an application role and switch its prepared release at a safe point."""
    if install is not None and restart is None:
        raise ValueError("automatic program installation requires a restart callback")
    resumed = False
    retry = False
    while True:
        try:
            with deployment.use(version, role=role, pin=True) as record:
                updates = PublishedUpdates(deployment, source, role, record, validate, report=report, install=install)
                if retry:
                    updates.next_poll = time.monotonic() + 60
                result = invoke(record, updates, resumed)
        except RuntimeMismatch:
            current = deployment.role_status(role)
            branch, commit = source.latest(current["branch"])
            if branch != current["branch"]:
                raise
            with deployment.prepare(source, branch, commit) as (stage, record, _):
                running = installed_runtime(version)
                use_equivalent_runtime(record, source, running)
                if not matches_runtime(record, running):
                    raise runtime_mismatch(record, running) from None
                if (launcher := deployment.launcher(current)) and running_launcher(launcher):
                    record["launcher"] = current["launcher"]
                validate(stage)
                (stage / DEPLOYMENT_RECORD).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
                with store.claim():
                    if store.deployment_update()[0] is None:
                        baseline = deployment.initial_configuration() if store.has_checks() else None
                        if baseline is None:
                            baseline = saved_configuration(current)
                        store.running_deployment(baseline)
                    deployment.apply(stage, record, role)
            continue
        if not updates.reload:
            return result
        try:
            with store.claim():
                applied = updates.apply(updates.reload)
                if applied and updates.reload["data"]["action"] == "metadata":
                    updates.record_running(store, deployment.role_status(role))
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"publication activation: {error}", file=sys.stderr)
            applied = False
        finally:
            updates.close()
        if once and (result != 3 or not applied or deadline is not None and time.monotonic() >= deadline):
            return result
        if applied and restart is not None and (
            not once or updates.reload["data"]["action"] != "metadata"
        ):
            return restart(updates.launcher)
        resumed = True
        retry = not applied
