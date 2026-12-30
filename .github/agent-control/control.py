"""GitHub collaboration for this repository using read-only observations."""

import json
import os
from pathlib import Path
import re
import subprocess

from agent_control import Candidate, Controller, Outcome, SourceResult


ROLE = os.environ.get("AGENT_CONTROL_ROLE", "lead")
REPO = os.environ.get("AGENT_CONTROL_REPO", "ccx-lang/agent-control")
HANDOFF = os.environ.get("AGENT_CONTROL_HANDOFF", "shared")
SOURCE = "github"
ROUTES = {
    "lead": {"status:review", "status:approved", "status:blocked"},
    "implementer": {"status:ready", "status:in-progress", "status:changes"},
    "reviewer": {"status:review"},
}
if ROLE not in ROUTES:
    raise ValueError("AGENT_CONTROL_ROLE must be lead, implementer, or reviewer")
if HANDOFF not in {"shared", "account"}:
    raise ValueError("AGENT_CONTROL_HANDOFF must be shared or account")
if not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", REPO) or REPO.endswith(("/.", "/..")):
    raise ValueError("AGENT_CONTROL_REPO must name a GitHub OWNER/REPO")

LABELS = {label["name"]: set(label["kinds"]) for label in json.loads(
    (Path(__file__).resolve().parent.parent / "labels.json").read_text(encoding="utf-8")
)}
controller = Controller(ROLE, workflow=f"{ROLE}.md")


def github(path):
    result = subprocess.run(["gh", "api", "--method", "GET", "--paginate", "--slurp", path],
                            capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f"GitHub GET {path}: {result.stderr.strip()[:300]}")
    return [entry for page in json.loads(result.stdout) for entry in (page if isinstance(page, list) else [page])]


def current_assignment(raw, kind, login):
    if ROLE == "lead":
        return True
    if ROLE == "reviewer":
        return kind == "pull" and (HANDOFF == "shared" or (
            raw["user"]["login"] != login
            and any(user["login"] == login for user in raw.get("requested_reviewers", []))
        ))
    if kind == "issue":
        return HANDOFF == "shared" or [user["login"] for user in raw.get("assignees", [])] == [login]
    first_line = (raw.get("body") or "").strip().partition("\n")[0].strip()
    return raw["user"]["login"] == login and first_line in {"Role: implementer", "角色：实现"}


def event_order(event):
    return event.get("created_at", ""), event["id"]


def latest_event(events, kinds, field, key, value):
    return max((event for event in events
                if event.get("event") in kinds and (event.get(field) or {}).get(key) == value),
               key=event_order, default=None)


def review_results(item, events, round_start, pending_reviewers):
    requests = {}
    for event in events:
        reviewer = (event.get("requested_reviewer") or {}).get("login")
        if reviewer and event["event"] == "review_requested" and event_order(event) >= event_order(round_start):
            requests[reviewer] = max(requests.get(reviewer, ""), event["created_at"])
    if not requests:
        return False, []
    latest = {}
    for review in github(f"repos/{REPO}/pulls/{item['number']}/reviews?per_page=100"):
        login = (review.get("user") or {}).get("login")
        state = review.get("state")
        submitted = review.get("submitted_at") or ""
        if (login not in requests or review.get("commit_id") != item["head"] or submitted < requests[login]
                or state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}):
            continue
        review_order = submitted, review["id"]
        if login not in latest or review_order > latest[login][0]:
            latest[login] = review_order, {"id": review["id"], "login": login, "state": state,
                                           "url": review.get("html_url")}
    results = [review for _, review in sorted(latest.values()) if review["state"] != "DISMISSED"]
    pending = {user["login"] for user in pending_reviewers}
    return bool(pending.intersection(requests) or results), results


def shared_review(item, round_start, login):
    reviews = github(f"repos/{REPO}/pulls/{item['number']}/reviews?per_page=100")
    dispatch = None
    result = None
    verdicts = {"结论：通过": "APPROVED", "结论：需修改": "CHANGES_REQUESTED"}
    for review in sorted(reviews, key=lambda entry: (entry.get("submitted_at") or "", entry["id"])):
        if (review.get("state") != "COMMENTED" or (review.get("user") or {}).get("login") != login
                or review.get("commit_id") != item["head"]
                or (review.get("submitted_at") or "") < round_start["created_at"]):
            continue
        signature = (review.get("body") or "").splitlines()[:3]
        if signature == ["角色：主管", "派审核", f"轮次：{round_start['id']}"]:
            dispatch = review["id"]
            result = None
        elif (dispatch is not None and len(signature) == 3 and signature[0] == "角色：审核"
              and signature[2] == f"派发：{dispatch}"):
            state = verdicts.get(signature[1])
            if state:
                result = {"id": review["id"], "login": login, "state": state, "url": review.get("html_url")}
    return dispatch, [result] if result else []


def item_state(raw, kind, login):
    statuses = sorted(label["name"] for label in raw["labels"] if label["name"].startswith("status:"))
    status = statuses[0] if len(statuses) == 1 else None
    item = {
        "repo": REPO, "number": raw["number"], "kind": kind, "status": status,
        "title": raw["title"], "url": raw["html_url"], "assigned": current_assignment(raw, kind, login),
    }
    if kind == "pull":
        item.update(head=raw["head"]["sha"], draft=raw["draft"])
    if statuses and (not status or kind not in LABELS.get(status, ())):
        item["problem"] = "GitHub item has incompatible or multiple status labels"
    elif status in ROUTES[ROLE] and item["assigned"]:
        events = github(f"repos/{REPO}/issues/{item['number']}/events?per_page=100")
        event = latest_event(events, {"labeled", "unlabeled"}, "label", "name", status)
        if event is None or event["event"] != "labeled":
            item["problem"] = "GitHub has not returned the current label application"
            return item
        if status == "status:in-progress":
            # Claiming a ready Issue continues its existing assignment.
            ready = latest_event(
                (entry for entry in events if event_order(entry) < event_order(event)),
                {"labeled"}, "label", "name", "status:ready",
            )
            event = ready or event
        key = [REPO, kind, item["number"], event["id"], login]
        assignment = None
        if HANDOFF == "account" and ROLE == "reviewer":
            assignment = latest_event(events, {"review_requested", "review_request_removed"},
                                      "requested_reviewer", "login", login)
        elif HANDOFF == "account" and ROLE == "implementer" and kind == "issue":
            assignment = latest_event(events, {"assigned", "unassigned"}, "assignee", "login", login)
        if assignment is not None:
            if assignment["event"] in {"unassigned", "review_request_removed"}:
                item["problem"] = "GitHub assignment and event history have not converged"
                return item
            key.append(assignment["id"])
        if kind == "pull":
            key.append(item["head"])
        if status == "status:review" and HANDOFF == "shared":
            dispatch, item["reviews"] = shared_review(item, event, login)
            item["review_round"] = event["id"]
            item["review_dispatch"] = dispatch
            item["review_assigned"] = dispatch is not None
            if ROLE == "reviewer":
                if dispatch is None:
                    item["assigned"] = False
                    return item
                key.append(dispatch)
        item["key"] = json.dumps(key, separators=(",", ":"))
        if ROLE == "lead" and status == "status:review" and HANDOFF == "account":
            item["review_assigned"], item["reviews"] = review_results(
                item, events, event, raw.get("requested_reviewers", []),
            )
    return item


def collect(cursor, now):
    login = github("user")[0]["login"] if ROLE != "lead" or HANDOFF == "shared" else None
    issues = github(f"repos/{REPO}/issues?state=open&per_page=100")
    pulls = github(f"repos/{REPO}/pulls?state=open&per_page=100")
    items = ([(raw, "issue") for raw in issues if "pull_request" not in raw]
             + [(raw, "pull") for raw in pulls])
    return SourceResult(snapshot={
        str(raw["number"]): item_state(raw, kind, login) for raw, kind in items
    })


controller.source(SOURCE, collect, every=60, fresh_for=180)


def work_for(*statuses):
    def condition(ctx):
        for item in ctx.snapshots[SOURCE].values():
            if item["status"] in statuses and "key" in item:
                if HANDOFF == "shared" and item["status"] == "status:review":
                    if (ROLE == "lead" and item["review_assigned"]) or (ROLE == "reviewer" and item["reviews"]):
                        continue
                yield Candidate(item["key"], item)

    # Use the same stable name in the workflow and on registration.
    condition.__name__ = statuses[0].removeprefix("status:").replace("-", "_")
    return controller.condition(condition)


work_for("status:ready", "status:in-progress")
work_for("status:changes")
work_for("status:review")
work_for("status:approved")
work_for("status:blocked")


@controller.condition
def receive_review(ctx):
    for item in ctx.snapshots[SOURCE].values():
        for review in item.get("reviews", ()):
            yield Candidate(f"{item['key']}:{review['id']}", {**item, "review": review})


@controller.track
def handoff(task, ctx):
    previous = task["data"]
    current = ctx.snapshots[SOURCE].get(str(previous["number"]))
    if current is None or not current["assigned"]:
        return Outcome("cancelled", "GitHub item closed or assignment withdrawn")
    if "problem" in current:
        return Outcome("unknown", current["problem"])
    if current["status"] == "status:blocked" and previous["status"] != "status:blocked":
        return Outcome("hold", "GitHub item is blocked")
    if current.get("key") == task["key"]:
        if task["step"] == "arrange-review" and current.get("review_assigned"):
            return Outcome("done", "GitHub review dispatch was recorded")
        if HANDOFF == "shared" and task["step"] == "review-pr" and current.get("reviews"):
            return Outcome("done", "GitHub review verdict was recorded")
    if task["step"] == "receive-review" and current.get("key") == previous["key"]:
        if any(review["id"] == previous["review"]["id"] for review in current["reviews"]):
            return Outcome()
        return Outcome("cancelled", "GitHub review was withdrawn or superseded")
    if current.get("key") == task["key"]:
        return Outcome()
    if current["status"] is None or current.get("head") != previous.get("head"):
        return Outcome("cancelled", "GitHub label or revision was withdrawn")
    return Outcome("done", "GitHub workflow moved to a different handoff")
