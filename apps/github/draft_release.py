"""Read and evaluate the GitHub state of an opt-in draft release."""

from datetime import datetime
import json
from urllib.error import HTTPError
from urllib.parse import quote

from . import github_app


COMMENT_PREFIX = "<!-- agent-control:draft-release "
COMMENT_END = " -->"
PASSED = {"success", "neutral", "skipped"}
WAITING = {"waiting", "running", "unavailable"}


def start_timeout(directory):
    path = directory / "drafts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: restore a readable drafts.json") from error
    if not isinstance(data, dict) or set(data) - {"enabled", "start_timeout_seconds"}:
        raise ValueError(f"{path}: use enabled and start_timeout_seconds")
    enabled = data.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError(f"{path}: enabled must be true or false")
    timeout = data.get("start_timeout_seconds", 600)
    if type(timeout) is not int or timeout <= 0:
        raise ValueError(f"{path}: start_timeout_seconds must be a positive integer")
    return timeout if enabled else None


def reader(repository, role):
    token = github_app.installation_token(role, repository=repository)

    def get(path):
        try:
            return github_app.request_json("GET", f"repos/{repository}/{path}", token, timeout=15)
        except HTTPError as error:
            error.close()
            raise RuntimeError(f"GitHub GET {path}: HTTP {error.code}") from None

    return get


def pages(get, path, field=None):
    for page in range(1, 11):
        response = get(f"{path}?per_page=100&page={page}")
        entries = response if field is None else response[field]
        if not isinstance(entries, list):
            raise ValueError("GitHub did not return a list of checks or rules")
        yield from entries
        if len(entries) < 100:
            return
    raise ValueError("GitHub checks or branch rules exceed the supported page limit")


def branch_requirements(get, branch):
    encoded = quote(branch, safe="")
    active = set()
    for rule in pages(get, f"rules/branches/{encoded}"):
        if rule["type"] == "required_status_checks":
            for check in rule["parameters"]["required_status_checks"]:
                active.add((check["context"], check.get("integration_id") or None))
    branch_info = get(f"branches/{encoded}")
    protection = branch_info.get("protection")
    if not isinstance(protection, dict):
        if branch_info.get("protected") is not False:
            raise ValueError("GitHub did not report the target branch's protection")
        protection = {}
    classic = protection.get("required_status_checks")
    if classic is not None and classic.get("enforcement_level") != "off":
        entries = classic.get("checks", [])
        names = {entry["context"] for entry in entries}
        active.update((entry["context"], entry["app_id"] if (entry.get("app_id") or 0) > 0 else None)
                      for entry in entries)
        active.update((name, None) for name in classic.get("contexts", []) if name not in names)
    return active


def latest(records, identity):
    values = {}
    for record in records:
        source = identity(record)
        if source not in values or values[source]["id"] < record["id"]:
            values[source] = record
    return values.values()


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None


def commit_checks(get, head):
    suites = {row["id"]: epoch(row.get("created_at")) for row in pages(get, f"commits/{head}/check-suites", "check_suites")}
    runs = pages(get, f"commits/{head}/check-runs", "check_runs")
    statuses = pages(get, f"commits/{head}/statuses")
    checks = [{"id": f"suite:{number}", "state": "suite"} for number in suites]
    for run in latest(runs, lambda entry: (entry["name"], (entry.get("app") or {}).get("id"))):
        state = "running" if run["status"] != "completed" else "passed" if run["conclusion"] in PASSED else "failed"
        suite = (run.get("check_suite") or {}).get("id")
        checks.append({"id": f"run:{run['id']}", "name": run["name"], "state": state,
                       "app": (run.get("app") or {}).get("id"), "suite": f"suite:{suite}" if suite else None,
                       "created_at": suites.get(suite) or epoch(run.get("started_at"))})
    for status in latest(statuses, lambda entry: entry["context"]):
        state = "passed" if status["state"] == "success" else "running" if status["state"] == "pending" else "failed"
        checks.append({"id": f"status:{status['id']}", "name": status["context"], "state": state, "app": None,
                       "created_at": epoch(status.get("created_at"))})
    return checks


def check_identity(entry):
    return entry["id"].split(":")[0], entry.get("name"), entry.get("app")


def pull_checks(get, head, merge_sha):
    at_head = commit_checks(get, head)
    at_merge = commit_checks(get, merge_sha) if merge_sha and merge_sha != head else []
    # GitHub can attach required evidence to the latest test merge.
    merged = {check_identity(entry) for entry in at_merge if entry["state"] != "suite"}
    return [entry for entry in at_head if check_identity(entry) not in merged] + at_merge


def assess(checks, existing, required, expired, *, since=None):
    fresh = [entry for entry in checks if entry["state"] != "suite" and entry["id"] not in existing
             and entry.get("suite") not in existing
             and (since is None or entry.get("created_at") is None or entry["created_at"] >= since)]
    completed = {(entry["name"], entry["app"]) for entry in fresh if entry["state"] == "passed"}
    any_app = {name for name, _ in completed}
    missing = sorted({name for name, app in required
                      if (name not in any_app if app is None else (name, app) not in completed)})
    running = sorted({entry["name"] for entry in checks if entry["state"] == "running"})
    failed = sorted({entry["name"] for entry in checks if entry["state"] == "failed"})
    fresh_states = {entry["state"] for entry in fresh}
    if "running" in fresh_states:
        state = "running"
    elif "failed" in fresh_states:
        state = "failed"
    elif missing or not fresh:
        state = "missing" if expired else "waiting"
    elif running:
        state = "running"
    elif failed:
        state = "failed"
    else:
        state = "passed"
    return {"state": state, "missing": missing, "running": running, "failed": failed}


def review_round(timeline):
    return next((event["id"] for event in reversed(timeline)
                 if event.get("event") == "labeled" and (event.get("label") or {}).get("name") == "status:review"), None)


def release_comment(head, base, cycle, checks):
    metadata = {"head": head, "base": base, "cycle": cycle, "existing": sorted({entry["id"] for entry in checks})}
    return "已记录本次放行的提交和检查基线。\n\n" + COMMENT_PREFIX + json.dumps(metadata, separators=(",", ":")) + COMMENT_END


def preparation(timeline, lead, head, base):
    cycle = review_round(timeline)
    if cycle is None:
        return None
    for position in range(len(timeline) - 1, -1, -1):
        event = timeline[position]
        if event.get("event") != "commented" or (event.get("user") or {}).get("login") != lead:
            continue
        line = next((line for line in (event.get("body") or "").splitlines()
                     if line.startswith(COMMENT_PREFIX) and line.endswith(COMMENT_END)), None)
        if line is None:
            continue
        try:
            recorded = json.loads(line[len(COMMENT_PREFIX):-len(COMMENT_END)])
        except ValueError:
            continue
        if not isinstance(recorded, dict) or (recorded.get("head"), recorded.get("base"), recorded.get("cycle")) != (
                head, base, cycle):
            continue
        existing = recorded.get("existing")
        if isinstance(existing, list) and all(isinstance(entry, str) for entry in existing):
            return position, recorded
    return None


def released(timeline, lead, head, base):
    prepared = preparation(timeline, lead, head, base)
    if prepared is None:
        return None
    position, recorded = prepared
    event = next((row for row in reversed(timeline[position + 1:])
                  if row.get("event") in {"ready_for_review", "convert_to_draft"}), None)
    if event is None or event["event"] != "ready_for_review" or (event.get("actor") or {}).get("login") != lead:
        return None
    if event.get("commit_id") not in (None, head):
        return None
    elapsed_from = epoch(event["created_at"])
    return {**recorded, "ready_id": event["id"], "since": elapsed_from}


def inspect_release(item, timeline, lead, read, now, timeout):
    if item["draft"]:
        return {"state": "draft"}
    release = released(timeline, lead, item["head"], item["base"])
    if release is None:
        return {"state": "untracked"}
    checks = pull_checks(read, item["head"], item.get("merge_sha"))
    required = branch_requirements(read, item["base"])
    return {**assess(checks, set(release["existing"]), required, now - release["since"] >= timeout,
                     since=release["since"]),
            "ready_id": release["ready_id"], "since": release["since"]}
