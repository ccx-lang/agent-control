"""Read and evaluate the GitHub state of an opt-in draft release."""

from datetime import datetime
from hashlib import sha256
import json
from urllib.error import HTTPError
from urllib.parse import quote

from . import github_app


COMMENT_PREFIX = "<!-- agent-control:draft-release "
COMMENT_END = " -->"
PASSED = {"success", "neutral", "skipped"}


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
            headers = error.headers or {}
            limited = headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After")
            error.close()
            if path.startswith("actions/runs?") and error.code in {403, 404} and not limited:
                # Workflow identity is optional. Keep unmatched check results as merge blockers.
                return {"workflow_runs": []}
            raise RuntimeError(f"GitHub GET {path}: HTTP {error.code}") from None

    return get


def pages(get, path, field=None):
    for page in range(1, 11):
        separator = "&" if "?" in path else "?"
        response = get(f"{path}{separator}per_page=100&page={page}")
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


def observed_after_release(entry, existing, since):
    created = entry.get("created_at")
    return entry.get("rerun_after_release", False) or (
        entry["id"] not in existing and entry.get("suite") not in existing
        and (since is None or created is None or created >= since)
    )


def reruns_after_release(get, path, runs, existing, since):
    # A job can start late in an old suite without having been rerun.
    recent = [run for run in runs if f"run:{run['id']}" not in existing
              and (epoch(run.get("started_at")) or 0) >= since]
    if not recent:
        return set()
    earlier = {run["name"] for run in pages(get, f"{path}?filter=all", "check_runs")
               if f"run:{run['id']}" in existing or (epoch(run.get("started_at")) or since) < since}
    return {run["id"] for run in recent if run["name"] in earlier}


def commit_checks(get, head, *, existing=frozenset(), since=None):
    checks = []
    suites = list(pages(get, f"commits/{head}/check-suites", "check_suites"))
    workflows = {}
    if since is not None and any((suite.get("app") or {}).get("slug") == "github-actions" for suite in suites):
        actions = pages(get, f"actions/runs?head_sha={head}", "workflow_runs")
        workflows = {run["check_suite_id"]: run["workflow_id"] for run in actions if run["head_sha"] == head}
    for suite in suites:
        number = suite["id"]
        record = {"id": f"suite:{number}", "state": "suite", "status": suite["status"],
                  "created_at": epoch(suite.get("created_at")), "workflow": workflows.get(number)}
        checks.append(record)
        # GitHub's latest view replaces reruns within this suite. Querying
        # suites individually keeps same-named jobs from different workflows.
        path = f"check-suites/{number}/check-runs"
        runs = list(pages(get, f"{path}?filter=latest", "check_runs"))
        reruns = set()
        if since is not None and not observed_after_release(record, existing, since):
            reruns = reruns_after_release(get, path, runs, existing, since)
        for run in runs:
            state = "running" if run["status"] != "completed" else "passed" if run["conclusion"] in PASSED else "failed"
            checks.append({"id": f"run:{run['id']}", "name": run["name"], "state": state,
                           "app": (run.get("app") or {}).get("id"), "suite": record["id"],
                           "created_at": record["created_at"] or epoch(run.get("started_at")),
                           "started_at": run.get("started_at"), "completed_at": run.get("completed_at"),
                           "workflow": record["workflow"], "rerun_after_release": run["id"] in reruns})
    statuses = pages(get, f"commits/{head}/statuses")
    for status in latest(statuses, lambda entry: (entry["context"], (entry.get("creator") or {}).get("id"))):
        state = "passed" if status["state"] == "success" else "running" if status["state"] == "pending" else "failed"
        checks.append({"id": f"status:{status['id']}", "name": status["context"], "state": state, "app": None,
                       "created_at": epoch(status.get("created_at"))})
    return checks


def assess(checks, existing, required, expired, *, since=None):
    jobs = [entry for entry in checks if entry["state"] != "suite"]
    fresh = [entry for entry in jobs if observed_after_release(entry, existing, since)]
    replacements = {(entry["workflow"], entry["name"]) for entry in fresh if entry.get("workflow")}
    older = [entry for entry in jobs if not observed_after_release(entry, existing, since)]
    replaced = {entry["id"] for entry in older if (entry.get("workflow"), entry["name"]) in replacements}
    older_blockers = [entry for entry in older if entry["id"] not in replaced and entry["state"] != "passed"]
    effective = fresh + older_blockers
    suites_with_checks = {entry.get("suite") for entry in jobs}
    suites_with_unreplaced_checks = {entry.get("suite") for entry in jobs if entry["id"] not in replaced}
    active_suites = [
        entry for entry in checks if entry["state"] == "suite" and entry["status"] != "completed"
        and (entry["status"] == "in_progress" or entry.get("workflow") or entry["id"] in suites_with_checks)
        and (entry["id"] not in suites_with_checks or entry["id"] in suites_with_unreplaced_checks)
    ]
    completed = {(entry["name"], entry["app"]) for entry in fresh if entry["state"] == "passed"}
    any_app = {name for name, _ in completed}
    missing = sorted({name for name, app in required
                      if (name not in any_app if app is None else (name, app) not in completed)})
    running = sorted({entry["name"] for entry in effective if entry["state"] == "running"})
    failed = sorted({entry["name"] for entry in effective if entry["state"] == "failed"})
    if active_suites or running:
        state = "running"
    elif failed:
        state = "failed"
    elif missing or not fresh:
        state = "missing" if expired else "waiting"
    else:
        state = "passed"
    blockers = [{"id": entry["id"], "name": entry["name"], "state": entry["state"]} for entry in older_blockers]
    named_running = {entry.get("suite") for entry in older_blockers if entry["state"] == "running"}
    blockers.extend({"id": suite["id"], "name": "check suite", "state": "running"} for suite in active_suites
                    if suite["id"] not in named_running and not observed_after_release(suite, existing, since))
    result = {"state": state, "missing": missing, "running": running, "failed": failed,
              "blocked_before_release": sorted(blockers, key=lambda entry: entry["id"])}
    if state in {"passed", "failed"}:
        evidence = sorted((entry["id"], entry.get("started_at"), entry.get("completed_at"), entry["state"])
                          for entry in effective)
        result["result_revision"] = sha256(json.dumps(evidence, separators=(",", ":")).encode()).hexdigest()
    return result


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


def draft_transition_since(timeline, lead, head, base, approved_at):
    prepared = preparation(timeline, lead, head, base)
    if prepared is None:
        return None
    position, _ = prepared
    last = next((row for row in reversed(timeline[position + 1:])
                 if row.get("event") in {"ready_for_review", "convert_to_draft"}), None)
    if last and last["event"] == "convert_to_draft" and (last.get("actor") or {}).get("login") == lead:
        if last.get("commit_id") in (None, head):
            converted_at = epoch(last.get("created_at"))
            if converted_at is not None and (approved_at is None or converted_at > approved_at):
                return converted_at
    return approved_at


def inspect_release(item, timeline, lead, read, now, timeout):
    if item["draft"]:
        return {"state": "draft"}
    release = released(timeline, lead, item["head"], item["base"])
    if release is None:
        return {"state": "untracked"}
    existing = set(release["existing"])
    since = release["since"]
    checks = commit_checks(read, item["head"], existing=existing, since=since)
    required = branch_requirements(read, item["base"])
    return {**assess(checks, existing, required, now - since >= timeout, since=since),
            "ready_id": release["ready_id"], "since": release["since"]}
