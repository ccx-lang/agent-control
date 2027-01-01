"""Deploy a published application configuration and pin it for each role process."""

from contextlib import contextmanager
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
from .applications import CONFIG_NAME, MANIFEST, digest, read_install_record, release


COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
DEPLOYMENT_RECORD = ".deployment.json"
CONFIG_SUFFIXES = {".json", ".md", ".rules", ".toml", ".txt", ".yaml", ".yml"}
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_CONFIGURATION_BYTES = 32 * 1024 * 1024
MAX_MANAGED_TOOLS = 8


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
    references = list(application.controller.prompt_refs)
    for step in application.workflow.steps:
        references.extend((step.reference, *step.refs))
    for reference in references:
        filename = reference[1:].split("#", 1)[0]
        if not config_file(filename) or not (application.root / filename).is_file():
            raise ValueError(f"{reference}: publish the referenced file inside the application's configuration "
                             "and deploy it again")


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

    def latest(self):
        with TemporaryDirectory(prefix="agent-control-publication-") as directory:
            git(directory, "init", "--bare", "--template=")
            return self.default_head(directory)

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
    if revision == "publication":
        if url != package_url(source.url):
            raise ValueError("a publication runtime pin must name the repository supplying the configuration")
        revision = commit
    if not url or not isinstance(revision, str) or not COMMIT.fullmatch(revision):
        raise ValueError(f"published {app} runtime must name an HTTPS Git repository and a complete commit")
    return {"app": app, "target": source.target, "branch": branch, "commit": commit,
            "framework": framework, "app_version": record["version"], "runtime_url": url,
            "runtime_commit": revision}


class Deployment:
    def __init__(self, app, target, project=None):
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        self.app = app
        self.target = target
        self.root = (data / "agent-control/deployments" / app).resolve() / digest(target.encode())
        if project is not None and self.root.is_relative_to(project.resolve()):
            raise ValueError("deployment data directory is inside this checkout; set XDG_DATA_HOME outside it")
        self.configuration = self.root / "current"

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

    def install_program(self, record, stage, validate):
        with self.changing():
            if len(list(self.root.glob("runtime-*"))) >= MAX_MANAGED_TOOLS:
                raise ValueError("managed tool limit reached; stop the roles and deploy explicitly to retire old tools")
            folder = Path(mkdtemp(prefix="runtime-", dir=self.root))
        launcher = folder / "bin/agent-control"
        try:
            result = subprocess.run(
                ["uv", "tool", "install", "--reinstall", f"git+{record['runtime_url']}@{record['runtime_commit']}"],
                env={**os.environ, "UV_TOOL_DIR": str(folder / "tools"), "UV_TOOL_BIN_DIR": str(launcher.parent)},
                capture_output=True, timeout=120,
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
            expected = {field: record[field] for field in ("framework", "app_version", "runtime_url", "runtime_commit")}
            if json.loads(probe.stdout) != expected:
                raise ValueError("the installed program does not match the published runtime pin")
            validate(stage, python)
        except (OSError, ValueError, subprocess.SubprocessError):
            rmtree(folder)
            raise
        record["launcher"] = launcher.relative_to(self.root).as_posix()
        try:
            (stage / DEPLOYMENT_RECORD).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
        except OSError:
            rmtree(folder)
            raise
        return launcher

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
    def prepare(self, source, branch, expected_commit=None):
        branch, commit, files, skipped = source.read(self.app, branch)
        if expected_commit is not None and commit != expected_commit:
            raise PublicationUnavailable(f"{branch} publishes {commit}, but --expect-commit names {expected_commit}; "
                                         "use the intended published branch and confirm its current commit")
        with TemporaryDirectory(prefix=".candidate-", dir=self.root) as directory:
            stage = Path(directory)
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
            (stage / DEPLOYMENT_RECORD).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
            yield stage, record, sorted(skipped)

    def activate(self, stage):
        snapshot = self.root / f"release-{stage.name.removeprefix('.candidate-')}"
        stage.replace(snapshot)
        try:
            self.point(self.configuration, snapshot)
        finally:
            if self.configuration.resolve() != snapshot:
                rmtree(snapshot)
        return snapshot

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

    def prune_tools(self):
        running = Path(sys.prefix).resolve()
        for tool in self.root.glob("runtime-*"):
            if tool.is_dir() and not tool.is_symlink() and not running.is_relative_to(tool):
                rmtree(tool)

    def apply(self, stage, record, role):
        with self.changing():
            current = self.status()
            if current["commit"] == record["commit"]:
                snapshot = self.configuration.resolve()
            else:
                snapshot = self.activate(stage)
            self.point(self.role_pointer(role), snapshot)
            self.prune(keep_previous=True)
            return self.release_status(snapshot)

    def deploy(self, source, branch=None, *, expected_commit=None):
        if expected_commit is not None and not COMMIT.fullmatch(expected_commit):
            raise ValueError("--expect-commit requires a complete published commit identifier")
        with self.locked(install=True), self.changing():
            if branch is None and self.configuration.is_symlink():
                branch = self.status()["branch"]
            with self.prepare(source, branch, expected_commit) as (stage, record, skipped):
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
                if role is not None and (pin or self.role_pointer(role).is_symlink()):
                    record = self.role_status(role)
                else:
                    record = self.status()
                running = installed_runtime(application_version)
                if not matches_runtime(record, running):
                    raise RuntimeMismatch(
                        f"{self.app} deployment {record['commit']} needs framework {record['framework']} "
                        f"and app {record['app_version']} from {record['runtime_commit']}; "
                        f"running framework {running['framework']} and app {running['app_version']} "
                        f"from {running['runtime_commit'] or 'an unpinned install'}. "
                        f"Stop roles using this tool environment, then run {install_command(record)}")
                if pin:
                    self.point(self.role_pointer(role), Path(record["configuration"]))
            yield record


def changed_configuration(previous, candidate):
    def files(root):
        return {path.relative_to(root).as_posix(): path.read_bytes()
                for path in root.rglob("*") if path.is_file() and path.name != DEPLOYMENT_RECORD}

    before, after = files(Path(previous)), files(candidate)
    return [name for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]


class PublishedUpdates:
    def __init__(self, deployment, source, role, record, validate, *, report=None, install=None):
        self.deployment = deployment
        self.source = source
        self.role = role
        self.record = record
        self.validate = validate
        self.query = None
        self.queried = False
        self.next_poll = 0
        self.reload = False
        self.error = None
        self.report = report
        self.reporting = None
        self.reported = None
        self.report_error = None
        self.next_report = 0
        self.desired = None
        self.install = install
        self.launcher = None

    def inspect(self, known):
        branch, commit = self.source.latest()
        if branch != self.record["branch"] or commit == self.record["commit"]:
            return (branch, commit), None
        if known and known["state"] == "active" and commit == known["data"]["commit"]:
            return (branch, commit), known
        ident = digest(json_text([self.record["app"], self.record["target"], self.role, branch, commit]).encode())[:24]
        data = {"branch": branch, "commit": commit, "current": self.record["commit"], "files": []}
        try:
            with self.deployment.prepare(self.source, branch, commit) as (stage, record, _):
                data["files"] = changed_configuration(self.record["configuration"], stage)
                if matches_runtime(record, installed_runtime(self.record["app_version"])):
                    self.validate(stage)
                    data["action"] = "configuration"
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
        return (branch, commit), {
            "id": ident, "kind": "deployment_update", "state": "active", "data": data,
            "title": "Published application update", "configuration": self.record["configuration"],
        }

    def apply(self, task):
        branch, commit = task["data"]["branch"], task["data"]["commit"]
        if self.source.latest() != (branch, commit):
            return False
        with self.deployment.prepare(self.source, branch, commit) as (stage, record, _):
            installed = None
            if matches_runtime(record, installed_runtime(self.record["app_version"])):
                self.validate(stage)
            elif self.install is not None and record["runtime_url"] == self.record["runtime_url"]:
                installed = self.install(record, stage)
            else:
                return False
            try:
                if self.source.latest() != (branch, commit):
                    return False
                deployed = self.deployment.apply(stage, record, self.role)
                self.launcher = self.deployment.launcher(deployed)
                return True
            finally:
                if installed is not None and self.launcher != installed:
                    rmtree(installed.parent.parent)

    def advance(self, store, workers, now, interval, out, *, idle, once=False, command=()):
        _, task, written, ready = store.deployment_update()
        if self.query is not None and self.query.done():
            query, self.query = self.query, None
            self.queried = True
            try:
                self.desired, result = query.result()
            except Exception as error:
                if str(error) != self.error:
                    self.error = str(error)
                    print(f"publication: {error}", file=sys.stderr, flush=True)
            else:
                self.error = None
                if result is not None and result != task:
                    store.save_deployment_update(result)
                    _, task, written, ready = store.deployment_update()
                elif result is None and task and task["state"] == "active":
                    store.cancel_deployment_update(task)
                    task = None
                if result and (idle or ready):
                    data = task["data"]
                    automated = self.install is not None and data.get("runtime_url") == self.record["runtime_url"]
                    if data["action"] == "configuration" or (data["action"] == "program" and automated):
                        self.reload = task

        if task and not written:
            data = task["data"]
            fields = ("branch", "commit", "current", "files", "action", "runtime_commit")
            message = {field: data[field] for field in fields if field in data}
            notice = {"kind": task["kind"], "task": task["id"], "configuration": task["configuration"],
                      "message": message}
            if command:
                notice["check"] = [*command, "task", task["id"], "--state", str(store.path)]
            print(json_text(notice), file=out, flush=True)
            store.mark_deployment_update(task["id"])
            if once:
                return True
        if self.reload:
            return True
        if self.query is None and now >= self.next_poll:
            self.next_poll = now + interval
            self.query = workers.submit(self.inspect, task)
        if self.report is not None:
            self.publish_version(workers, now)
        return False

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
