"""One CCX review handoff using the framework's public application API."""

import os

from agent_control import Candidate, Controller, Event, Outcome, SourceResult
from legacy_events import gh_api, github_account, signed, status_labels


SOURCE = "github-ccx"
REPO = os.environ.get("CCX_REPO", "ccx-lang/ccx")
controller = Controller("lead")


def review_request(repo, number):
    events = gh_api(f"repos/{repo}/issues/{number}/events?per_page=100")
    assigned = (event for event in events
                if event.get("event") == "labeled" and (event.get("label") or {}).get("name") == "status:review")
    return max(assigned, key=lambda event: (event["created_at"], event["id"]), default=None)


def latest_verdict(repo, account, number, head, since):
    verdicts = []
    for review in gh_api(f"repos/{repo}/pulls/{number}/reviews?per_page=100"):
        if review.get("commit_id") != head or (review.get("submitted_at") or "") < since:
            continue
        signature, _ = signed(review, account)
        lines = (review.get("body") or "").splitlines()
        if signature == "角色：审核" and len(lines) > 1 and lines[0].strip() == signature:
            if lines[1].strip() in {"结论：通过", "结论：需修改"}:
                verdicts.append((review["submitted_at"], review["id"], lines[1].strip()))
    return max(verdicts)[2] if verdicts else None


def collect(cursor, checked_at):
    account = github_account(gh_api)
    pulls = {}
    events = []
    for pull in gh_api(f"repos/{REPO}/pulls?state=open&per_page=100"):
        number = pull["number"]
        head = pull["head"]["sha"]
        item = {"number": number, "head": head, "url": pull["html_url"],
                "review_requested": "status:review" in status_labels(pull)}
        pulls[str(number)] = item
        if item["review_requested"] and (request := review_request(REPO, number)):
            key = f"{request['id']}:{head}"
            item.update(request=key, verdict=latest_verdict(REPO, account, number, head, request["created_at"]))
            events.append(Event(SOURCE, key, "pr.review_requested", {"number": number, "head": head},
                                request["created_at"]))
    return SourceResult(snapshot=pulls, events=tuple(events))


controller.source(SOURCE, collect, every=60, fresh_for=180)


@controller.condition
def ready_for_review(ctx):
    events = {event.id: event.key for event in ctx.events}
    for item in ctx.snapshots[SOURCE].values():
        key = item.get("request")
        if key and item["verdict"] is None:
            yield Candidate(key, item, consumes=(events[key],) if key in events else ())


@controller.track
def review_recorded(task, ctx):
    item = ctx.snapshots[SOURCE].get(str(task["data"]["number"]))
    if item is None or not item["review_requested"]:
        return Outcome("cancelled", "PR closed or review request withdrawn")
    if "request" not in item:
        return Outcome("unknown")
    if item["request"] != task["key"]:
        return Outcome("cancelled", "the review request or revision changed")
    if item["verdict"] is not None:
        return Outcome("done", item["verdict"])
    return Outcome()
