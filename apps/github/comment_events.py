"""Observe GitHub discussion without putting comment text in task notifications."""

from datetime import datetime, timezone
from json import JSONDecodeError
import re
from subprocess import TimeoutExpired
from urllib.parse import urlencode

from agent_control import Candidate, Event, SourceResult
from .github_app import HANDOFF_MARKER, pull_author_role


COMMENT_SOURCE = "github-comments"
COMMENT_EVENT = "github.comment"
OVERLAP_SECONDS = 180
MAX_RECENT = 4096
COMMENT_ANCHOR = {"discussion": "issuecomment-", "inline": "discussion_r", "review": "pullrequestreview-"}
LOGIN = re.compile(r"[A-Za-z0-9-]{1,100}(?:\[bot\])?")
OWNER = {"status:ready": "implementer", "status:in-progress": "implementer",
         "status:changes": "implementer", "status:review": "reviewer",
         "status:approved": "lead", "status:blocked": "lead"}


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(when.timestamp()) if when.tzinfo is not None else None
    except ValueError:
        return None


def iso(when):
    return datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def comment_location(item, repository, inline):
    field = "pull_request_url" if inline else "issue_url"
    endpoint = "pulls" if inline else "issues"
    match = re.fullmatch(rf"https://api\.github\.com/repos/{re.escape(repository)}/{endpoint}/([1-9]\d*)",
                         item.get(field) or "", re.I)
    if not match:
        return None
    number = int(match[1])
    location = item.get("html_url") or ""
    pull = inline or location.casefold().startswith(f"https://github.com/{repository}/pull/{number}#")
    return number, "pull" if pull else "issue"


def comment_position(item, timeline, inline):
    moment = timestamp(item.get("created_at"))
    if inline and item.get("pull_request_review_id") is not None:
        parent = item["pull_request_review_id"]
        for index, entry in enumerate(timeline):
            if entry.get("event") == "reviewed" and entry.get("id") == parent:
                return timestamp(entry.get("submitted_at")) or moment, index
    if not inline:
        for index, entry in enumerate(timeline):
            if entry.get("event") == "commented" and entry.get("id") == item["id"]:
                return moment, index
    return moment, None


def recipients(timeline, moment, position, kind, changes_owner):
    statuses = set()
    previous = None
    managed, opened = False, True
    for index, entry in enumerate(timeline):
        if position is not None and index >= position:
            break
        if position is None and (when := timestamp(entry.get("created_at"))) is not None and when > moment:
            continue
        action = entry.get("event")
        if action == "closed":
            opened = False
        elif action == "reopened":
            opened = True
        label = (entry.get("label") or {}).get("name")
        if label not in OWNER:
            continue
        if action == "labeled":
            statuses.add(label)
            managed = True
            if label != "status:blocked":
                previous = label
        elif action == "unlabeled":
            statuses.discard(label)
    if not opened or (kind == "pull" and not managed):
        return set()
    if "status:blocked" in statuses and previous:
        statuses.add(previous)
    owners = {OWNER[label] for label in statuses if label != "status:changes" or kind != "pull"}
    if "status:changes" in statuses and kind == "pull":
        if owner := changes_owner():
            owners.add(owner)
    return {"lead", *owners}


def repository_authority(login, query):
    try:
        rows = query(f"collaborators/{login}/permission")
    except (OSError, RuntimeError, TimeoutExpired, JSONDecodeError):
        return "unverified"
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return "unverified"
    role = rows[0].get("role_name")
    permission = rows[0].get("permission")
    if role in ("admin", "maintain") or permission == "admin":
        return "maintainer"
    lesser = ("read", "triage", "write", "none")
    if role in lesser or permission in lesser:
        return "external"
    return "unverified"


def author_for(item, roles, permissions, query):
    login = (item.get("user") or {}).get("login")
    if not isinstance(login, str) or not LOGIN.fullmatch(login):
        return "unknown", "unverified"
    account = login.casefold()
    if role := roles.get(account):
        return login, role
    if account not in permissions:
        permissions[account] = repository_authority(account, query)
    return login, permissions[account]


def event_for(item, number, kind, form, role, repository, timeline, floor, identify, changes_owner, *, publication=None):
    moment, position = publication or comment_position(item, timeline, form == "inline")
    if moment is None or moment < floor or role not in recipients(timeline, moment, position, kind, changes_owner):
        return None
    author, authority = identify(item)
    path = "pull" if kind == "pull" else "issues"
    comment = {"id": item["id"], "kind": form, "author": author, "authority": authority,
               "url": f"https://github.com/{repository}/{path}/{number}#{COMMENT_ANCHOR[form]}{item['id']}"}
    return Event(COMMENT_SOURCE, f"{form}:{item['id']}", COMMENT_EVENT,
                 {"repo": repository, "kind": kind, "number": number, "comment": comment}, iso(moment))


def observe_comments(query, repository, role, account, cursor, now):
    checked = int(now)
    if cursor is None:
        return SourceResult(cursor={"floor": checked, "checked": checked, "seen": {}})
    floor = cursor["floor"]
    checked = max(checked, cursor["checked"])
    since = max(floor - 1, cursor["checked"] - OVERLAP_SECONDS)
    seen = {key: when for key, when in cursor["seen"].items() if when > since}
    options = urlencode({"since": iso(since), "sort": "updated", "direction": "asc", "per_page": 100})
    timelines, permissions, events = {}, {}, []
    pull_owners = {}
    roles = {account(name).casefold(): name for name in ("lead", "implementer", "reviewer")}

    def identify(item):
        return author_for(item, roles, permissions, query)

    def timeline_for(number):
        if number not in timelines:
            timelines[number] = query(f"issues/{number}/timeline?per_page=100")
        return timelines[number]

    def changes_owner(number):
        # The lead sees all managed discussions. Only a PR's author can change the other audience.
        if role != "implementer":
            return None
        if number not in pull_owners:
            rows = query(f"pulls/{number}")
            if not rows:
                raise RuntimeError(f"GitHub did not return pull request #{number} for comment routing")
            pull_owners[number] = pull_author_role(rows[0], account)
        return pull_owners[number]

    def deliver(item, number, kind, form, *, publication=None):
        login = (item.get("user") or {}).get("login")
        author_role = roles.get(login.casefold()) if isinstance(login, str) else None
        if author_role == role or (author_role and HANDOFF_MARKER in (item.get("body") or "")):
            return
        if form == "review" and author_role == "reviewer" and (item.get("state") or "").casefold() in {
                "approved", "changes_requested"}:
            return  # Older act versions reported these verdicts through the existing workflow.
        event = event_for(item, number, kind, form, role, repository, timeline_for(number), floor, identify,
                          lambda: changes_owner(number), publication=publication)
        if event is not None:
            events.append(event)

    for inline, endpoint in ((False, "issues/comments"), (True, "pulls/comments")):
        form = "inline" if inline else "discussion"
        for item in query(f"{endpoint}?{options}"):
            identifier = item.get("id")
            if type(identifier) is not int or identifier <= 0:
                continue
            key = f"{form}:{identifier}"
            if key in seen:
                continue
            created = timestamp(item.get("created_at"))
            updated = timestamp(item.get("updated_at")) or created
            if updated is None or (not inline and (created is None or created < floor)):
                continue
            seen[key] = updated
            if (location := comment_location(item, repository, inline)) is not None:
                deliver(item, *location, form)

    for item in query(f"issues?state=all&{options}"):
        number = item.get("number")
        if "pull_request" not in item or type(number) is not int or number <= 0:
            continue
        for position, review in enumerate(timeline_for(number)):
            if review.get("event") != "reviewed":
                continue
            identifier, submitted = review.get("id"), timestamp(review.get("submitted_at"))
            if type(identifier) is not int or identifier <= 0 or submitted is None or submitted <= since:
                continue
            key = f"review:{identifier}"
            if key in seen:
                continue
            seen[key] = submitted
            publication = submitted, position
            body = review.get("body")
            if isinstance(body, str) and body.strip():
                deliver(review, number, "pull", "review", publication=publication)
            # A draft can become visible without its original updated_at advancing.
            for comment in query(f"pulls/{number}/reviews/{identifier}/comments?per_page=100"):
                comment_id = comment.get("id")
                if type(comment_id) is int and comment_id > 0 and f"inline:{comment_id}" not in seen:
                    seen[f"inline:{comment_id}"] = submitted
                    deliver(comment, number, "pull", "inline", publication=publication)

    latest = sorted(seen, key=seen.get)[-MAX_RECENT:]
    return SourceResult(events=tuple(events),
                        cursor={"floor": floor, "checked": checked, "seen": {key: seen[key] for key in latest}})


def comment_candidates(ctx):
    for event in ctx.events:
        if event.type != COMMENT_EVENT:
            ctx.consume(event.key)
            continue
        data = event.data
        message = {"repo": data["repo"], data["kind"]: f"#{data['number']}", "comment": data["comment"]}
        yield Candidate(event.id, data, consumes=(event.key,), message=message)
