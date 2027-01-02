"""GitHub collaboration for this repository using read-only observations.

Each role acts through its own GitHub App. Status labels say whose turn it is, and the login of an
App proves who opened a pull request or gave a verdict.
"""

from contextvars import ContextVar
from email.utils import parsedate_to_datetime
import json
import sys
from threading import Event
import time
from types import SimpleNamespace

from agent_control import Candidate, Controller, Outcome, SourceResult
from agent_control.workflow import parse_workflow

from . import draft_release, idle
from .comment_events import COMMENT_SOURCE, comment_candidates, iso, observe_comments
from .github_app import (APPS, ISSUE_WORK_LABEL, PULL_WORK_LABEL, REPO, activity_environment,
                         awaiting_stop, closed_issues, environment, login, pull_author_role, review_boundary, tool)
from .poll_reads import PollReads, RateLimited, ReadError
from .webhook import read_signal, signal_path


ROLE = None
SOURCE = "github"
FIXTURE_IDLE_PROMPTS = (
    "@idle-prompts.md#当前方向把控得对吗？",
    "@idle-prompts.md#已提出的 Issue 哪些不再需要，哪些应该先做？",
)
WORK_OWNERS = {
    "status:ready": "implementer",
    "status:in-progress": "implementer",
    "status:review": "reviewer",
    "status:changes": "implementer",
    "status:approved": "lead",
}
STALL_LIMITS = {}
QUERY_INTERVAL = 60
STALL_OBSERVATION_WINDOW = 90
SIGNAL_CHECK_INTERVAL = 0.25
SIGNAL_DEBOUNCE = 0.5
DRAFT_TIMEOUT = None
DRAFT_TRANSITION_CLOCK_SKEW = 5
RELEASE_WAITING = {"waiting", "running", "unavailable"}
STALL_POLL = {"observed_at": None}
POLL_READS = PollReads()
POLL_STOP = ContextVar("github_poll_stop", default=None)


def github(path, *, repository=None, paginate=True):
    def credentials():
        return environment(ROLE) if repository is None else activity_environment(repository)

    return POLL_READS.query(tool("gh"), path, credentials, paginate=paginate, stopped=POLL_STOP.get())


def github_time():
    headers, _ = POLL_READS.read(tool("gh"), "rate_limit", lambda: environment(ROLE), silent=True, stopped=POLL_STOP.get())
    try:
        date = parsedate_to_datetime(headers.get("date", ""))
        if date.tzinfo is not None:
            return date.timestamp()
    except (TypeError, ValueError):
        pass
    raise RuntimeError("GitHub GET rate_limit: no valid Date header; check the GitHub API connection")


def author(entry):
    return (entry.get("user") or {}).get("login")


def event_order(event):
    return event.get("created_at", ""), event["id"]


def latest_label(events, name):
    return max((event for event in events if event.get("event") in {"labeled", "unlabeled"}
                and event["label"]["name"] == name), key=event_order, default=None)


def verdict(timeline, round_start, head, reviewer):
    """The reviewer App's verdict on `head` since the review label was applied."""
    result = None
    # Timeline order distinguishes a review from a new round in the same second.
    start = next(index for index, entry in enumerate(timeline) if entry is round_start)
    for entry in timeline[start + 1:]:
        if review_boundary(entry):
            result = None
            continue
        if entry.get("event") != "reviewed" or entry.get("commit_id") != head or author(entry) != reviewer:
            continue
        state = (entry.get("state") or "").upper()
        if state in {"APPROVED", "CHANGES_REQUESTED"}:
            result = {"id": entry["id"], "state": state, "url": entry.get("html_url")}
        elif state == "DISMISSED":
            result = None
    return result


def item_state(raw, kind, query, repository, account, *, timeout=None, read_ci=None, clock=None, stall_statuses=()):
    statuses = sorted(label["name"] for label in raw["labels"] if label["name"].startswith("status:"))
    status = statuses[0] if len(statuses) == 1 else None
    item = {"repo": repository, "number": raw["number"], "kind": kind, "status": status,
            "title": raw["title"], "url": raw["html_url"]}
    if kind == "pull":
        item.update(head=raw["head"]["sha"], base=raw["base"]["ref"], draft=raw["draft"],
                    author_role=pull_author_role(raw, account))
    if statuses and (not status or (status in LABELS and kind not in LABELS[status])):
        item["problem"] = "GitHub item has incompatible or multiple status labels"
    elif status and (status != "status:changes" or item.get("author_role")):
        if status == "status:review" and ROLE == "reviewer" and author(raw) == account("reviewer"):
            return item
        timeline = query(f"issues/{item['number']}/timeline?per_page=100")
        label_event = latest_label(timeline, status)
        if label_event is None or label_event["event"] != "labeled":
            item["problem"] = "GitHub has not returned the current label application"
            return item
        event = label_event
        if status == "status:review":
            item["review"] = verdict(timeline, event, item["head"], account("reviewer"))
        if status in stall_statuses:
            position = next(index for index, entry in enumerate(timeline) if entry is event)
            owner = item["author_role"] if status == "status:changes" else WORK_OWNERS[status]
            if (timeout is not None and ROLE == "lead" and kind == "pull"
                    and status in {"status:review", "status:changes"} and not item["draft"]):
                owner = "lead"
            worker = account(owner)
            comment_id = next((entry["id"] for entry in reversed(timeline[position + 1:])
                               if entry.get("event") == "commented" and author(entry) == worker
                               and entry.get("id") is not None), None)
            item["work_revision"] = [event["id"], comment_id]
        if status == "status:in-progress":
            # Claiming a ready Issue continues the same task.
            ready = [entry for entry in timeline if entry.get("event") == "labeled"
                     and entry["label"]["name"] == "status:ready" and event_order(entry) < event_order(event)]
            event = max(ready, key=event_order, default=event)
        # Closing an item ends its task; reopening it with the same label starts another.
        reopened = [entry for entry in timeline if entry.get("event") == "reopened"]
        event = max([event, *reopened], key=event_order)
        key = json.dumps([repository, kind, item["number"], event["id"], item.get("head")], separators=(",", ":"))
        item["key"] = key
        if timeout is not None and ROLE == "lead" and kind == "pull":
            if status == "status:approved":
                now = clock()
                lead = account("lead")
                try:
                    check = draft_release.inspect_release(item, timeline, lead, read_ci, now, timeout)
                    if check["state"] in {"draft", "untracked"}:
                        approved_at = draft_release.epoch(label_event.get("created_at"))
                        since = draft_release.draft_transition_since(timeline, lead, item["head"], item["base"],
                                                                     approved_at, draft=item["draft"])
                        if since is not None and -DRAFT_TRANSITION_CLOCK_SKEW <= now - since < QUERY_INTERVAL:
                            check = {"state": "waiting"}
                    item["release_check"] = check
                except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                    item["release_check"] = {"state": "unavailable", "error": str(error)}
            elif status in {"status:review", "status:changes"} and not item["draft"]:
                item["release_check"] = {"state": "unexpected-ready"}
    return item


def withdrawn_items(query, repository, implementer):
    for status in (ISSUE_WORK_LABEL, PULL_WORK_LABEL):
        for raw in query(f"issues?state=closed&labels={status}&per_page=100"):
            if not awaiting_stop(raw, implementer=implementer):
                continue
            number = raw["number"]
            kind = "pull" if "pull_request" in raw else "issue"
            if kind == "pull":
                detail = query(f"pulls/{number}")[0]
                if detail["state"] != "closed" or detail.get("merged") is not False:
                    continue
            timeline = query(f"issues/{number}/timeline?per_page=100")
            lifecycle = max((entry for entry in timeline if entry.get("event") in {"closed", "reopened"}),
                            key=event_order, default=None)
            item = {"repo": repository, "number": number, "kind": kind, "status": status, "withdrawn": True,
                    "title": raw["title"], "url": raw["html_url"]}
            if lifecycle is not None and lifecycle["event"] == "closed":
                item["key"] = json.dumps([repository, kind, number, "withdrawn", lifecycle["id"]], separators=(",", ":"))
            else:
                item["problem"] = "GitHub has not returned the current closure"
            yield item


def item_message(item):
    if "kind" not in item:
        message = {"repo": item["repo"]}
        if "repositories" in item:
            message["unavailable"] = len(item["repositories"])
        return message
    message = {"repo": item["repo"], item["kind"]: f"#{item['number']}"}
    for field in ("comment", "stall"):
        if field in item:
            message[field] = item[field]
    if release := item.get("release_check"):
        message["release_check"] = {"state": release["state"]}
    return message


def item_event(item):
    if "key" not in item:
        return None
    if item.get("withdrawn"):
        return "item.withdrawn"
    if release := item.get("release_check"):
        if release["state"] not in RELEASE_WAITING or "outage_since" in release:
            return "pull.release_check"
        return None
    if item.get("review"):
        return "pull.reviewed"
    if item["status"] == "status:changes" and item.get("author_role") == "lead":
        return "pull.lead-changes"
    return f"{item['kind']}.{item['status'].removeprefix('status:')}"


def observation(item):
    row = {"data": item, "message": item_message(item)}
    if event := item_event(item):
        row.update(event=event, key=item["key"])
        if event == "pull.reviewed":
            row["key"] = f"{item['key']}:{item['review']['id']}"
        elif event == "pull.release_check":
            release = item["release_check"]
            row["key"] = f"{item['key']}:{release.get('ready_id', '')}:{release['state']}"
            if "result_revision" in release:
                row["key"] += f":{release['result_revision']}"
            if "outage_since" in release:
                row["key"] += f":{release['outage_since']}"
    return row


def task_status(task, snapshot):
    previous = task["data"]
    observed = snapshot.get(str(previous["number"]))
    event = task.get("event") or item_event(previous)
    if observed is None:
        if event == "item.withdrawn":
            return Outcome("done", "GitHub withdrawal no longer needs acknowledgment")
        return Outcome("cancelled", "GitHub item closed")
    current = observed["data"]
    if "problem" in current:
        return Outcome("unknown", current["problem"])
    if event == "item.withdrawn":
        if observed.get("key") != task["key"]:
            return Outcome("cancelled", "GitHub withdrawal was superseded")
    elif current.get("withdrawn"):
        return Outcome("cancelled", "GitHub item withdrawn")
    elif current["status"] == "status:blocked" and previous["status"] != "status:blocked":
        return Outcome("hold", "GitHub item is blocked")
    elif event == "pull.release_check" and observed.get("key") != task["key"]:
        release = current.get("release_check", {})
        previous_check = previous["release_check"]
        if (current.get("key") == previous["key"] and release.get("state") in RELEASE_WAITING
                and previous_check["state"] != "unavailable"):
            previous_release = previous_check.get("ready_id")
            if release.get("ready_id") in (None, previous_release):
                return Outcome("unknown", "GitHub release checks are pending or temporarily unavailable")
        return Outcome("done", "GitHub release check state changed")
    elif current.get("key") == previous["key"]:
        if event == "pull.reviewed":
            if (current.get("review") or {}).get("id") != previous["review"]["id"]:
                return Outcome("cancelled", "GitHub review was withdrawn or superseded")
        elif previous["status"] == "status:review" and current.get("review"):
            return Outcome("done", "GitHub review verdict was recorded")
    elif current["status"] is None or current.get("head") != previous.get("head"):
        return Outcome("cancelled", "GitHub label or revision was withdrawn")
    else:
        return Outcome("done", "GitHub workflow moved to a different handoff")
    return Outcome()


def stall_clocks(snapshot, pulls, cursor, now, prior_poll, *, limits=None):
    if limits is None:
        limits = STALL_LIMITS
    cursor = cursor or {}
    previous_at = cursor.get("observed_at")
    interval = now - previous_at if previous_at is not None and previous_at == prior_poll else 0
    if not 0 <= interval <= STALL_OBSERVATION_WINDOW:
        interval = 0
    previous = cursor.get("stall_clocks", {})
    clocks = {}
    pull_statuses = set(WORK_OWNERS) | {"status:blocked"}
    linked = {str(number) for raw in pulls
              if (item := snapshot[str(raw["number"])]["data"])["author_role"] and item["status"] in pull_statuses
              for number in closed_issues(raw.get("body"))}
    for number, observation in snapshot.items():
        item = observation["data"]
        revision = item.pop("work_revision", None)
        release = item.get("release_check")
        release_state = release["state"] if release else None
        if ("problem" in item or release_state == "unavailable") and number in previous:
            clocks[number] = previous[number]
            continue
        if release_state in RELEASE_WAITING:
            continue
        if revision is None or (item.get("review") and not release):
            continue
        if item["status"] == "status:in-progress" and number in linked:
            continue
        label, comment = revision
        phase = [item["key"], item["status"], label]
        if release:
            phase.extend((release.get("ready_id"), release_state))
            if "result_revision" in release:
                phase.append(release["result_revision"])
        old = previous.get(number)
        since, elapsed = now, 0
        if old and old.get("phase") == phase and old["comment"] == comment:
            since, elapsed = old["since"], old["elapsed"]
            if old["observed_at"] == previous_at:
                elapsed += interval
        clocks[number] = {"phase": phase, "comment": comment, "since": since,
                          "elapsed": elapsed, "observed_at": now}
        limit = limits[item["status"]]
        if elapsed >= limit:
            reminder = phase if comment is None else [*phase, comment]
            item["stall_clock"] = {"key": json.dumps(reminder, separators=(",", ":")),
                                   "since": iso(since), "limit_seconds": limit}
    return {"observed_at": now, "stall_clocks": clocks}


def stalled_candidates(ctx):
    for observation in ctx.snapshots[SOURCE].values():
        item = observation["data"]
        if clock := item.get("stall_clock"):
            data = {**item, "stall": {"status": item["status"], "since": clock["since"],
                                    "limit_seconds": clock["limit_seconds"]}}
            yield Candidate(clock["key"], data, message=item_message(data))


def release_lookup_failures(items, cursor, now, prior_poll, timeout):
    cursor = cursor or {}
    interval = max(0, now - prior_poll) if prior_poll is not None and prior_poll == cursor.get("observed_at") else 0
    previous = cursor.get("release_lookup_failures", {})
    failures = {}
    for item in items:
        release = item.get("release_check", {})
        if release.get("state") != "unavailable":
            continue
        key = item["key"]
        earlier = previous.get(key)
        since = earlier["since"] if earlier else now
        elapsed = earlier["elapsed"] + interval if earlier else 0
        failures[key] = {"since": since, "elapsed": elapsed}
        if elapsed >= timeout:
            release["outage_since"] = since
    return failures


def observe(query, repository, account, cursor, clock, prior_poll, *, timeout=None, read_ci=None, limits=None):
    if limits is None:
        limits = STALL_LIMITS
    issues = query("issues?state=open&per_page=100")
    pulls = query("pulls?state=open&per_page=100")
    items = ([(raw, "issue") for raw in issues if "pull_request" not in raw]
             + [(raw, "pull") for raw in pulls])
    states = {str(raw["number"]): item_state(raw, kind, query, repository, account,
                                            timeout=timeout, read_ci=read_ci, clock=clock, stall_statuses=limits)
              for raw, kind in items}
    updates = {}
    if limits or timeout is not None:
        now = clock()
        updates["observed_at"] = now
        if timeout is not None:
            updates["release_lookup_failures"] = release_lookup_failures(states.values(), cursor, now, prior_poll, timeout)
    snapshot = {number: observation(item) for number, item in states.items()}
    if ROLE == "implementer":
        snapshot.update((str(item["number"]), observation(item))
                        for item in withdrawn_items(query, repository, account("implementer")))
    if limits:
        updates.update(stall_clocks(snapshot, pulls, cursor, now, prior_poll, limits=limits))
    if updates:
        return SourceResult(snapshot=snapshot, cursor=updates)
    return SourceResult(snapshot=snapshot)


def fixture_observation(responses, cursor, now, limits):
    def query(path):
        response = responses[path]
        if isinstance(response, dict) and "error" in response:
            raise OSError(response["error"])
        return response

    previous = (cursor or {}).get("observed_at")
    timeout = responses.get("draft_start_timeout")
    return observe(query, "fixture:repository", lambda role: f"fixture-{role}[bot]", cursor, lambda: now, previous,
                   timeout=timeout, read_ci=query, limits=limits)


def verify_project_stall_limits():
    for status, limit in STALL_LIMITS.items():
        kind = "issue" if status in {"status:ready", "status:in-progress"} else "pull"
        item = {"number": 1, "title": "Synthetic work", "html_url": "https://example.invalid/work/1",
                "labels": [{"name": status}], "user": {"login": "fixture-lead[bot]"}}
        head = None
        if kind == "pull":
            head = "fixture-head"
            item.update(head={"sha": head}, base={"ref": "main"}, draft=False)
        responses = {
            "issues?state=open&per_page=100": [item] if kind == "issue" else [],
            "pulls?state=open&per_page=100": [item] if kind == "pull" else [],
            "issues/1/timeline?per_page=100": [{"id": 1, "event": "labeled", "label": {"name": status}}],
        }
        # Resume a saved clock one second before the deadline, regardless of the configured duration.
        phase = [json.dumps(["fixture:repository", kind, 1, 1, head], separators=(",", ":")), status, 1]
        cursor = {"observed_at": 0, "stall_clocks": {"1": {
            "phase": phase, "comment": None, "since": 0, "elapsed": limit - 1, "observed_at": 0,
        }}}
        for at, expected in ((0, []), (1, [limit])):
            result = fixture_observation(responses, cursor, at, limits=None)
            actual = [candidate.message["stall"]["limit_seconds"]
                      for candidate in stalled_candidates(SimpleNamespace(snapshots={SOURCE: result.snapshot}))]
            if actual != expected:
                raise ValueError(f"stalls.json: {status} must notify at {limit} seconds; "
                                 f"after {limit - 1 + at} seconds expected {expected}, got {actual}")


def fixture(responses, cursor, now):
    if responses.get("verify_project_stalls"):
        verify_project_stall_limits()
    return fixture_observation(responses, cursor, now, limits=responses.get("stalls"))


def query_for_repository(path):
    return github(f"repos/{REPO}/{path}")


def wait_for_poll(started, previous_signal, stopped):
    if started is not None:
        deadline = started + QUERY_INTERVAL
        while (remaining := deadline - time.monotonic()) > 0:
            signal = read_signal(SIGNAL_FILE)
            if signal is not None and signal != previous_signal:
                stopped.wait(min(remaining, SIGNAL_DEBOUNCE))
                break
            if stopped.wait(min(remaining, SIGNAL_CHECK_INTERVAL)):
                break
    if stopped.is_set():
        return started, previous_signal
    # A delivery during the query must remain visible to the next worker.
    return time.monotonic(), read_signal(SIGNAL_FILE)


def polling_source(collect, *, webhook=False):
    stopped = Event()
    started, signal = None, None

    def query(cursor, now):
        nonlocal started, signal
        if webhook and not stopped.is_set():
            started, signal = wait_for_poll(started, signal, stopped)
        if stopped.is_set():
            raise ReadError("GitHub polling stopped")
        token = POLL_STOP.set(stopped)
        try:
            return collect(cursor, now)
        finally:
            POLL_STOP.reset(token)

    query.close = stopped.set
    return query


def collect(cursor, now):
    poll = STALL_POLL
    prior_poll = poll["observed_at"]
    poll["observed_at"] = None

    def read_ci(path):
        try:
            return github(f"repos/{REPO}/{path}", paginate=False)
        except ReadError as error:
            if path.startswith("actions/runs?") and error.status in {403, 404} and not isinstance(error, RateLimited):
                return {"workflow_runs": []}
            raise

    outcome = observe(query_for_repository, REPO, login, cursor, time.time, prior_poll,
                      timeout=DRAFT_TIMEOUT, read_ci=read_ci)
    if STALL_LIMITS or DRAFT_TIMEOUT is not None:
        poll["observed_at"] = outcome.cursor["observed_at"]
    return outcome


def collect_comments(cursor, now):
    return observe_comments(query_for_repository, REPO, ROLE, login, cursor, github_time())


def fixture_comments(responses, cursor, now):
    def query(path):
        response = responses[path.partition("?")[0]]
        if isinstance(response, dict) and "error" in response:
            raise OSError(response["error"])
        return response

    return observe_comments(query, "example/fixture", ROLE, lambda role: f"fixture-{role}[bot]", cursor, now)


def stall_limits(config):
    try:
        values = json.loads(config.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"{config}: correct the JSON syntax: {error}") from error
    phases = {name.removeprefix("status:") for name in WORK_OWNERS}
    if (not isinstance(values, dict) or set(values) != phases
            or any(type(seconds) is not int or seconds <= 0 for seconds in values.values())):
        raise ValueError(f"{config}: use positive seconds for " + ", ".join(sorted(phases)))
    return {f"status:{phase}": seconds for phase, seconds in values.items()}


def register_lead(controller, directory, read_workflow, offline):
    controller.condition(stalled_candidates)
    settings = None

    @controller.condition
    def idle_candidates(ctx):
        return idle.candidates(ctx, controller.prompt_refs)

    def collect_idle(cursor, now):
        def observe(repository, previous):
            def query(path):
                paginate = path in {idle.OPEN_ITEMS, idle.OPEN_PULLS} or "/timeline?" in path
                return github(f"repos/{repository}/{path}", repository=repository, paginate=paginate)

            return idle.observe_repository(query, WORK_OWNERS, previous=previous, lead=login("lead"))

        result = idle.collect_scope(REPO, settings, controller.prompt_refs, observe, cursor, now,
                                    failure_after=controller.source_failure_after)
        previous = (cursor or {}).get("failures", {})
        for repository, failure in result.cursor.get("failures", {}).items():
            if previous.get(repository) != failure:
                print(f"{idle.SOURCE}: {repository}: {failure}", file=sys.stderr, flush=True)
        return result

    def fixture_idle(data, cursor, now):
        samples = data["repositories"]
        test_settings = idle.IdleSettings(data.get("interval_seconds", idle.DEFAULT_INTERVAL), tuple(sorted(samples)))

        def observe(repository, previous):
            def query(path):
                if "error" in samples[repository]:
                    raise OSError(samples[repository]["error"])
                return samples[repository][path]

            return idle.observe_repository(query, WORK_OWNERS, previous=previous, lead="fixture-lead[bot]")

        references = FIXTURE_IDLE_PROMPTS if data.get("fixture_prompts") else controller.prompt_refs
        return idle.collect_scope("example/fixture", test_settings, references, observe, cursor, now,
                                  failure_after=controller.source_failure_after)

    controller.source(idle.SOURCE, polling_source(collect_idle), every=QUERY_INTERVAL, fresh_for=180,
                      fixture=fixture_idle, accept_push=False)
    workflow = directory / controller.workflow
    if not read_workflow or not workflow.is_file():
        return
    steps = parse_workflow(workflow, controller).steps
    if not STALL_LIMITS and any(step.condition == stalled_candidates.__name__ for step in steps):
        raise ValueError(f"{directory / 'stalls.json'}: missing stall limits; restore stalls.json from the GitHub application configuration")
    if any(step.condition == idle_candidates.__name__ for step in steps):
        if not offline:
            settings = idle.settings_for(directory / "idle.json", REPO)
        controller.prompt_file = "idle-prompts.md"
    else:
        controller.sources.pop(idle.SOURCE)


def controller_for(role, labels, *, read_workflow=True, offline=False, announce=True):
    global ROLE, LABELS, SIGNAL_FILE, STALL_LIMITS, DRAFT_TIMEOUT, POLL_READS, STALL_POLL
    if role not in APPS:
        raise ValueError("select lead, implementer, or reviewer")
    ROLE = role
    SIGNAL_FILE = signal_path(REPO)
    POLL_READS = PollReads()
    STALL_POLL = {"observed_at": None}
    entries = json.loads(labels.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
        or not isinstance(entry.get("kinds"), list) or not all(isinstance(kind, str) for kind in entry["kinds"])
        for entry in entries
    ):
        raise ValueError(f"{labels}: give each label a name and a list of kinds")
    LABELS = {entry["name"]: set(entry["kinds"]) for entry in entries}
    directory = labels.parent
    DRAFT_TIMEOUT = draft_release.start_timeout(directory) if role == "lead" else None
    stall_file = directory / "stalls.json"
    STALL_LIMITS = stall_limits(stall_file) if role == "lead" and stall_file.is_file() else {}
    if announce:
        print(f"GitHub repository: {REPO} ({ROLE})", file=sys.stderr, flush=True)
    controller = Controller(ROLE, workflow=f"{ROLE}.md", event_table="events.json", notice_message=item_message)
    # The worker waits for the next query so the runner can accept a completed snapshot immediately.
    controller.source(SOURCE, polling_source(collect, webhook=True), every=0.1, fresh_for=180,
                      status=task_status, fixture=fixture)
    controller.source(COMMENT_SOURCE, polling_source(collect_comments, webhook=True), every=0.1,
                      fixture=fixture_comments, accept_push=False)
    controller.condition(comment_candidates)
    if role == "lead":
        register_lead(controller, directory, read_workflow, offline)
    return controller
