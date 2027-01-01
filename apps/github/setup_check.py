"""Report local and GitHub prerequisites without starting a role or opening its database."""

from contextlib import redirect_stderr
from http.client import HTTPException
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError

from agent_control.applications import configuration_root

from . import draft_release, github_app


GUIDE = "https://github.com/ccx-lang/agent-control/blob/main/apps/github/config/app-setup.md"
TOOLS = {"git": "Git", "gh": "GitHub CLI", "openssl": "OpenSSL"}
PERMISSIONS = {
    "lead": {"contents": "write", "issues": "write", "pull_requests": "write",
             "checks": "read", "statuses": "read", "metadata": "read"},
    "implementer": {"contents": "write", "issues": "write", "pull_requests": "write", "metadata": "read"},
    "reviewer": {"contents": "read", "issues": "read", "pull_requests": "write", "metadata": "read"},
}
ACCESS = {"read": 1, "write": 2, "admin": 3}


class Report:
    def __init__(self):
        self.missing = False
        self.incomplete = False

    def add(self, status, name, detail, guide=None):
        self.missing |= status == "MISSING"
        self.incomplete |= status in {"NOT CHECKED", "ERROR"}
        link = f" ({GUIDE}#{guide})" if guide else ""
        print(f"{status} {name} — {detail}{link}")

    def finish(self):
        if self.missing:
            print("Required setup is incomplete.")
            return 1
        if self.incomplete:
            print("Required setup could not be fully checked.")
            return 2
        print("All required checks passed.")
        return 0


def check_tools(report):
    available = {}
    for command, name in TOOLS.items():
        try:
            available[command] = github_app.tool(command)
        except RuntimeError:
            report.add("MISSING", command, f"Install {name} in a standard system or Homebrew directory.",
                       "检查工具")
        else:
            report.add("READY", command, f"{name} is available.")
    return available


def check_repository(report, project, git):
    if not git:
        report.add("NOT CHECKED", "checkout and origin", "Install Git first.", "检查工具")
        return project, None
    try:
        result = subprocess.run([git, "-C", str(project), "rev-parse", "--show-toplevel"],
                                env=github_app.git_environment(), capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        report.add("ERROR", "checkout and origin", "Git did not complete the checkout check.", "检查-git-origin")
        return project, None
    root = result.stdout.rstrip("\r\n")
    if result.returncode or not root:
        report.add("MISSING", "checkout", "Run from the target Git checkout. Use git clone REPOSITORY_URL.",
                   "检查-git-origin")
        report.add("NOT CHECKED", "origin", "The current directory is not a Git checkout.", "检查-git-origin")
        return project, None
    checkout = Path(root)
    if checkout.resolve() == project.resolve():
        report.add("READY", "checkout", "The current directory is the Git checkout root.")
    else:
        report.add("MISSING", "checkout", 'Run from the checkout root: cd "$(git rev-parse --show-toplevel)".',
                   "检查-git-origin")
    try:
        repository = github_app.checkout_repository(checkout)
    except ValueError as error:
        report.add("MISSING", "origin", str(error).replace(str(checkout), ".") + ". See the commands in the guide.",
                   "检查-git-origin")
        return checkout, None
    if (selected := os.environ.get("AGENT_CONTROL_REPO")) is not None and selected.casefold() != repository:
        report.add("MISSING", "origin", "AGENT_CONTROL_REPO conflicts with origin. Run unset AGENT_CONTROL_REPO.",
                   "检查-git-origin")
        return checkout, None
    report.add("READY", "origin", f"Fetch and push target {repository}.")
    return checkout, repository


def read_config(report, directory, name, expected, guide):
    try:
        value = json.loads((directory / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        detail = (f"Restore .agent-control/github/{name}. View the default with agent-control apps template github {name}."
                  if directory.is_dir() else "Run agent-control apps install github.")
        report.add("MISSING", name, detail, guide)
    except (OSError, ValueError):
        report.add("MISSING", name, "Restore a readable JSON file in .agent-control/github/.", guide)
    else:
        if isinstance(value, expected):
            return value
        report.add("MISSING", name, "Check the JSON structure in .agent-control/github/.", guide)
    return None


def check_entries(report, apps, role):
    entry = apps.get(role) if apps is not None else None
    if not isinstance(entry, dict):
        entry = {}
    extras = bool(entry.keys() - {"slug", "client_id"})
    if extras:
        report.add("MISSING", f"{role} apps.json", "Keep only slug and client_id in this role entry.", "填写角色配置")
    values = {}
    for field, validate in (("slug", github_app.valid_slug), ("client_id", github_app.valid_client_id)):
        name = f"{role} apps.json.{field}"
        value = entry.get(field)
        if apps is None:
            report.add("NOT CHECKED", name, "Restore .agent-control/github/apps.json first.", "填写角色配置")
        elif not validate(value):
            report.add("MISSING", name, f"Set {role}.{field} in .agent-control/github/apps.json.", "填写角色配置")
        else:
            normalized = value.casefold() if field == "slug" else value
            duplicates = any(
                other_role != role and isinstance(other, dict) and validate(other.get(field))
                and (other[field].casefold() if field == "slug" else other[field]) == normalized
                for other_role, other in apps.items() if other_role in github_app.ROLES
            )
            if duplicates:
                report.add("MISSING", name, "Use a distinct GitHub App for each role.", "填写角色配置")
            else:
                report.add("READY", name, "Configured.")
                values[field] = value
    return values.get("slug"), values.get("client_id") if not extras else None


def check_key_directory(report):
    directory = github_app.key_directory()
    try:
        readable = directory.is_dir() and os.access(directory, os.R_OK | os.X_OK)
    except OSError:
        readable = False
    if not readable:
        report.add("MISSING", "private-key directory", "Provide a readable key directory. Use the default in the guide "
                   "or set AGENT_CONTROL_KEYS to your existing directory.", "保存私钥")
        return None
    report.add("READY", "private-key directory", "Readable.")
    return directory


def check_key(report, directory, role, slug, client_id, openssl):
    name = f"{role} private key"
    if slug is None or directory is None:
        report.add("NOT CHECKED", name, "Check the App slug and key directory to locate the key.", "保存私钥")
        return None
    try:
        keys = github_app.key_paths(directory, slug)
        if len(keys) != 1 or not keys[0].is_file():
            report.add("MISSING", name, f"Expected one regular App key, found {len(keys)} matching entries. "
                       "Check AGENT_CONTROL_KEYS and the <slug>.*pem filename.", "保存私钥")
            return None
        if not openssl:
            report.add("NOT CHECKED", name, "One key file found. Install OpenSSL to verify it.", "保存私钥")
            return None
        jwt = github_app.sign_app_jwt(client_id or "setup-check", keys[0], time.time())
    except (OSError, RuntimeError):
        report.add("MISSING", name, "OpenSSL could not read or sign with the App key. Check the PEM and its access.",
                   "保存私钥")
    except subprocess.TimeoutExpired:
        report.add("ERROR", name, "OpenSSL timed out while checking the App key.", "保存私钥")
    else:
        report.add("READY", name, "One key file found and used to sign.")
        return jwt if client_id else None
    return None


class QueryError(Exception):
    def __init__(self, message, status=None, *, rate_limited=False):
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited


def query(method, path, credential=None, body=None):
    try:
        return github_app.request_json(method, path, credential, body, timeout=10)
    except HTTPError as error:
        headers = error.headers or {}
        exhausted = headers.get("X-RateLimit-Remaining") == "0" or bool(headers.get("Retry-After"))
        rate_limited = error.code == 429 or (error.code == 403 and exhausted)
        error.close()
        if rate_limited:
            raise QueryError(f"GitHub request was rate-limited (HTTP {error.code}).",
                             error.code, rate_limited=True) from None
        raise QueryError(f"GitHub request failed (HTTP {error.code}).", error.code) from None
    except (OSError, HTTPException, ValueError):
        raise QueryError("GitHub request failed (network, timeout, or invalid response).") from None


def check_identity(report, role, jwt, slug):
    name = f"{role} App identity"
    if jwt is None:
        report.add("NOT CHECKED", name, "Complete the role's Client ID and key checks first.", "填写角色配置")
        return False
    try:
        details = query("GET", "app", jwt)
        actual = details.get("slug") if isinstance(details, dict) else None
        if not github_app.valid_slug(actual):
            raise QueryError("GitHub returned an invalid App identity.")
    except QueryError as error:
        if error.status == 401:
            report.add("MISSING", name, "GitHub rejected the JWT (HTTP 401). Check the Client ID, private key, "
                       "and system clock.", "填写角色配置")
        else:
            report.add("ERROR", name, str(error), "检查配置")
        return False
    if actual.casefold() != slug.casefold():
        report.add("MISSING", name, "The Client ID and key identify a different App. Correct the slug or key.",
                   "填写角色配置")
        return False
    report.add("READY", name, "GitHub verified the configured App.")
    return True


def check_installation(report, role, repository, jwt):
    name = f"{role} installation"
    if repository is None or jwt is None:
        report.add("NOT CHECKED", name, "Verify the repository origin and App identity first.", "给已有的-app-增加仓库")
        return None
    try:
        details = query("GET", f"repos/{repository}/installation", jwt)
        if not isinstance(details, dict) or not isinstance(details.get("id"), int):
            raise QueryError("GitHub returned invalid installation details.")
    except QueryError as error:
        if error.status == 404:
            report.add("MISSING", name, f"No installation for this App covers {repository} (HTTP 404). "
                       "Verify the repository and select it in the App's installation settings.",
                       "给已有的-app-增加仓库")
        else:
            report.add("ERROR", name, str(error), "检查配置")
        return None
    if details.get("suspended_at"):
        report.add("MISSING", name, "The App installation is suspended. Resume it in GitHub's installation settings.",
                   "给已有的-app-增加仓库")
    else:
        report.add("READY", name, f"The App is installed on {repository}.")
    return details


def check_permissions(report, role, installation, *, draft_release_enabled=False):
    name = f"{role} permissions"
    if installation is None:
        report.add("NOT CHECKED", name, "Verify the App installation first.", "各角色的权限")
        return
    granted = installation.get("permissions")
    if not isinstance(granted, dict):
        report.add("ERROR", name, "GitHub did not return the installation's permissions. Check Configure in GitHub.",
                   "各角色的权限")
        return
    for permission, minimum in PERMISSIONS[role].items():
        level = granted.get(permission, "none")
        label = f"{name}.{permission}"
        if not isinstance(level, str) or (level not in ACCESS and level != "none"):
            report.add("ERROR", label, "GitHub returned an unknown permission level. Check Configure in GitHub.",
                       "各角色的权限")
        elif ACCESS.get(level, 0) < ACCESS[minimum]:
            report.add("MISSING", label, f"Requires {minimum}, installation has {level}. Set it in Permissions & events "
                       "and approve the change in GitHub's installation settings.", "各角色的权限")
        else:
            report.add("READY", label, level)
    if draft_release_enabled and role == "lead":
        level = granted.get("actions")
        if level in ("read", "write", "admin"):
            report.add("READY", f"{name}.actions", level)
        else:
            report.add("OPTIONAL", f"{name}.actions", "Grant Actions read access to match workflow runs in private "
                       "repositories. The lead keeps unmatched checks from before release as blockers.", "草稿放行")


def label_names(entries):
    if not isinstance(entries, list) or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                                             or not row["name"] for row in entries):
        raise ValueError("expected named labels")
    return {row["name"] for row in entries if not row.get("archived_at")}


def list_labels(repository, expected, token=None):
    seen = set()
    for page in range(1, 11):
        rows = query("GET", f"repos/{repository}/labels?per_page=100&page={page}", token)
        seen.update(label_names(rows))
        if expected <= seen or len(rows) < 100:
            return seen
    raise QueryError("Label lookup reached its page limit. Compare labels.json with the repository Labels page.")


def read_repository_labels(repository, expected, installations):
    anonymous_limit = None
    try:
        return list_labels(repository, expected)
    except QueryError as error:
        if error.rate_limited:
            anonymous_limit = error
        elif error.status != 404:
            raise

    for jwt, installation in installations:
        if installation.get("suspended_at") or not isinstance(installation.get("permissions"), dict):
            continue
        granted = installation["permissions"]
        permission = next((name for name in ("issues", "pull_requests")
                           if granted.get(name) in ("read", "write", "admin")), None)
        if permission is None:
            continue
        scope = {"repositories": [repository.split("/", 1)[1]], "permissions": {permission: "read"}}
        try:
            response = query("POST", f"app/installations/{installation['id']}/access_tokens", jwt, scope)
            token = response.get("token") if isinstance(response, dict) else None
            if not isinstance(token, str) or not token:
                raise QueryError("GitHub did not return an installation token for label lookup.")
            return list_labels(repository, expected, token)
        except QueryError as error:
            if error.rate_limited or error.status not in (401, 403, 404, 422):
                raise
    if anonymous_limit is not None:
        raise anonymous_limit
    return None


def check_labels(report, directory, repository, installations):
    name = "repository labels"
    entries = read_config(report, directory, "labels.json", list, "创建仓库标签")
    try:
        expected = label_names(entries) if entries is not None else None
        if expected is not None and (not expected or len(expected) != len(entries)):
            raise ValueError("expected distinct labels")
    except ValueError:
        report.add("MISSING", "labels.json", "Define distinct required labels in the project file.", "创建仓库标签")
        expected = None
    if expected is not None:
        report.add("READY", "labels.json", f"{len(expected)} required labels defined.")
    if repository is None or expected is None:
        report.add("NOT CHECKED", name, "Verify the origin and local label definitions first.", "创建仓库标签")
        return
    try:
        seen = read_repository_labels(repository, expected, installations)
    except QueryError as error:
        report.add("ERROR", name, str(error), "创建仓库标签")
        return
    except ValueError:
        report.add("ERROR", name, "GitHub returned an invalid label list.", "创建仓库标签")
        return
    if seen is None:
        report.add("NOT CHECKED", name, "Public lookup was unavailable and no checked App could read the labels. "
                   "Check the App's Issues or Pull requests read permission, or compare labels.json with "
                   f"https://github.com/{repository}/labels.", "创建仓库标签")
        return
    if expected & seen:
        report.add("READY", name, ", ".join(sorted(expected & seen)))
    if expected - seen:
        report.add("MISSING", name, ", ".join(sorted(expected - seen)) +
                   f". Create these in https://github.com/{repository}/labels using labels.json.", "创建仓库标签")


def check(project, roles, *, directory=None):
    report = Report()
    tools = check_tools(report)
    checkout, repository = check_repository(report, project, tools.get("git"))
    directory = directory if directory is not None else configuration_root("github", checkout)
    from .entry import validate_candidate

    try:
        with redirect_stderr(StringIO()):
            validate_candidate(directory, checkout, offline=True)
    except (OSError, ValueError) as error:
        report.add("MISSING", "workflow configuration", str(error).replace(str(directory), ".agent-control/github"),
                   "检查配置")
    else:
        report.add("READY", "workflow configuration", "Step, Skill, and prompt references are valid.")
    try:
        draft_timeout = draft_release.start_timeout(directory)
    except ValueError:
        draft_timeout = None
        report.add("MISSING", "drafts.json", "Set enabled to a boolean and start_timeout_seconds to a positive integer.",
                   "草稿放行")
    else:
        if draft_timeout is not None:
            report.add("READY", "draft release settings", f"Report absent CI evidence after {draft_timeout} seconds.")
            report.add("OPTIONAL", "workflow trigger verification", "Verify that the full CI runs on ready_for_review "
                       "and that the lead App can read checks and commit statuses.", "草稿放行")
    apps = read_config(report, directory, "apps.json", dict, "填写角色配置")
    if apps is not None and apps.keys() - set(github_app.ROLES):
        report.add("MISSING", "apps.json", "Only lead, implementer and reviewer are accepted as role names.",
                   "填写角色配置")
    entries = {role: check_entries(report, apps, role) for role in github_app.ROLES}
    key_directory = check_key_directory(report)
    installations = []
    for role in roles:
        slug, client_id = entries[role]
        jwt = check_key(report, key_directory, role, slug, client_id, tools.get("openssl"))
        verified = check_identity(report, role, jwt, slug)
        installation = check_installation(report, role, repository, jwt if verified else None)
        check_permissions(report, role, installation, draft_release_enabled=draft_timeout is not None)
        if installation is not None:
            installations.append((jwt, installation))
    check_labels(report, directory, repository, installations)
    report.add("OPTIONAL", "gh personal login, webhook, and session permission examples",
               "Role commands use the App identity.", "可选配置")
    report.add("OPTIONAL", "notification delivery", "Check the monitor for your session host and any branch rules "
               "with the repository maintainer.", "检查配置")
    return report.finish()
