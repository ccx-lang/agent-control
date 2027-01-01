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
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import urlsplit

from . import __version__
from .applications import CONFIG_NAME, MANIFEST, digest, read_install_record, release


COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
DEPLOYMENT_RECORD = ".deployment.json"
CONFIG_SUFFIXES = {".json", ".md", ".rules", ".toml", ".txt", ".yaml", ".yml"}
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_CONFIGURATION_BYTES = 32 * 1024 * 1024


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
        raise ValueError(f"git {command}: timed out after 90 seconds; check access to the publication source") from None
    if result.returncode:
        if access_remote:
            # Credential helpers and servers can include secrets in stderr.
            raise ValueError(f"git {command}: cannot read the published repository; check the branch and verify "
                             "that GIT_TERMINAL_PROMPT=0 git ls-remote origin succeeds in the target checkout")
        error = result.stderr.decode(errors="replace").strip()[:500]
        raise ValueError(f"git {command}: {error}; check the published branch and configuration")
    return result.stdout


@dataclass(frozen=True)
class GitPublication:
    target: str
    url: str
    remote: str

    def read(self, app, branch=None):
        with TemporaryDirectory(prefix="agent-control-publication-") as directory:
            git(directory, "init", "--bare", "--template=")
            if branch is None:
                head = git(directory, "ls-remote", "--symref", "--exit-code", "--", self.remote, "HEAD")
                match = re.search(rb"^ref: refs/heads/(.+)\tHEAD$", head, re.M)
                if not match:
                    raise ValueError("the remote did not report its default branch; specify apps deploy --branch")
                branch = match[1].decode()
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

    def status(self):
        if not self.configuration.is_symlink():
            raise self.missing()
        snapshot = self.configuration.resolve()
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
        return {**record, "configuration": str(self.configuration)}

    def deploy(self, source, branch=None, *, expected_commit=None):
        if expected_commit is not None and not COMMIT.fullmatch(expected_commit):
            raise ValueError("--expect-commit requires a complete published commit identifier")
        with self.locked(install=True):
            if branch is None and self.configuration.is_symlink():
                branch = self.status()["branch"]
            branch, commit, files, skipped = source.read(self.app, branch)
            if expected_commit is not None and commit != expected_commit:
                raise ValueError(f"{branch} publishes {commit}, but --expect-commit names {expected_commit}; "
                                 "use the intended published branch and confirm its current commit")
            snapshot = Path(mkdtemp(prefix="release-", dir=self.root))
            link = self.root / f".{snapshot.name}"
            try:
                total = 0
                for name, contents in files.items():
                    if not config_file(name):
                        raise ValueError(f"invalid published configuration path: {name}")
                    validate_contents(name, contents)
                    total += len(contents)
                    if total > MAX_CONFIGURATION_BYTES:
                        raise ValueError("published configuration is too large; remove files before deployment")
                    path = snapshot / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(contents)
                record = publication_record(self.app, source, branch, commit, snapshot)
                (snapshot / DEPLOYMENT_RECORD).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
                link.symlink_to(snapshot.name, target_is_directory=True)
                link.replace(self.configuration)
            finally:
                link.unlink(missing_ok=True)
                if self.configuration.resolve() != snapshot:
                    rmtree(snapshot)
            for previous in self.root.glob("release-*"):
                if previous != snapshot and previous.is_dir() and not previous.is_symlink():
                    rmtree(previous)
            return {**record, "configuration": str(self.configuration), "skipped": sorted(skipped)}

    @contextmanager
    def use(self, application_version):
        with self.locked():
            record = self.status()
            running = installed_runtime(application_version)
            if not matches_runtime(record, running):
                pin = shlex.quote(f"git+{record['runtime_url']}@{record['runtime_commit']}")
                raise ValueError(f"{self.app} deployment {record['commit']} needs framework {record['framework']} "
                                 f"and app {record['app_version']} from {record['runtime_commit']}; "
                                 f"running framework {running['framework']} and app {running['app_version']} "
                                 f"from {running['runtime_commit'] or 'an unpinned install'}. "
                                 f"Stop roles using this tool environment, then run uv tool install --reinstall {pin}")
            yield record
