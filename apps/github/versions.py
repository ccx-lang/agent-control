"""Report running application versions on the target branch for the lead."""

import json
import subprocess
from urllib.error import HTTPError

from . import github_app


PREFIX = "agent-control/version/"


def statuses(commit, role):
    result = subprocess.run(
        [github_app.tool("gh"), "api", "--method", "GET", "--paginate", "--slurp",
         f"repos/{github_app.REPO}/commits/{commit}/statuses?per_page=100"],
        capture_output=True, text=True, env=github_app.environment(role), timeout=30,
    )
    if result.returncode:
        raise ValueError("cannot read GitHub version reports; check the role App's Commit statuses permission")
    result_by_role = {}
    for page in json.loads(result.stdout):
        for status in page:
            context = status.get("context", "")
            if not context.startswith(PREFIX):
                continue
            name = context.removeprefix(PREFIX)
            creator = (status.get("creator") or {}).get("login")
            if name in github_app.ROLES and creator == github_app.login(name):
                result_by_role.setdefault(name, status)
    return result_by_role


def report(role, commit, running):
    description = (f"config {running['commit'][:12]} runtime {running['runtime_commit']} "
                   f"framework {running['framework']} app {running['app_version']}")
    state = "success" if commit == running["commit"] else "pending"
    previous = statuses(commit, role).get(role, {})
    if previous.get("description") == description and previous.get("state") == state:
        return
    try:
        github_app.request_json("POST", f"repos/{github_app.REPO}/statuses/{commit}",
                                github_app.installation_token(role), {
                                    "context": PREFIX + role, "state": state, "description": description,
                                }, timeout=15)
    except HTTPError as error:
        raise ValueError(f"cannot publish GitHub version report ({error.code}); "
                         "grant the role App Commit statuses: Read and write") from error


def running_versions(branch, commit):
    reports = statuses(commit, "lead")
    return {"branch": branch, "commit": commit, "roles": {
        role: {key: reports[role][key] for key in ("state", "description", "updated_at")}
        if role in reports else None for role in github_app.ROLES
    }}
