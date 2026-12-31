"""Rotate lead prompts on durable observations of the GitHub work queue."""

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from subprocess import TimeoutExpired

from agent_control import Candidate, Event, SourceResult

if __package__:
    from .comment_events import timestamp
    from .github_app import REPOSITORY
else:
    from comment_events import timestamp
    from github_app import REPOSITORY


SOURCE = "github-idle"
EVENT = "lead.idle"
UNAVAILABLE = "lead.idle_unavailable"
OPEN_ITEMS = "issues?state=open&per_page=100"
OPEN_PULLS = "pulls?state=open&per_page=100"
RECENT = "?state=all&sort=updated&direction=desc"
DEFAULT_INTERVAL = 1800


@dataclass(frozen=True)
class IdleSettings:
    interval: int
    repositories: tuple


def settings_for(path, repository):
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return IdleSettings(DEFAULT_INTERVAL, (repository,))
    except json.JSONDecodeError as error:
        raise ValueError(f"{path}: correct the JSON syntax: {error}") from error
    if not isinstance(values, dict) or values.keys() - {"interval_seconds", "repositories"}:
        raise ValueError(f"{path}: use interval_seconds and optional repositories")
    interval = values.get("interval_seconds", DEFAULT_INTERVAL)
    if type(interval) is not int or interval < 0:
        raise ValueError(f"{path}: interval_seconds must be a nonnegative integer; use 0 to disable")
    repositories = values.get("repositories", [repository])
    if not isinstance(repositories, list) or any(
        not isinstance(name, str) or not re.fullmatch(REPOSITORY, name) for name in repositories
    ):
        raise ValueError(f"{path}: list repositories in OWNER/REPO format")
    scope = {name.casefold() for name in repositories}
    if repository.casefold() not in scope or len(scope) != len(repositories):
        raise ValueError(f"{path}: include the current repository and list each repository once")
    return IdleSettings(interval, tuple(sorted(scope)))


def updated_at(item):
    updated = timestamp(item.get("updated_at"))
    if updated is None or type(item.get("id")) is not int or type(item.get("number")) is not int:
        raise ValueError("recent issue or pull request lacks a number, id or valid updated_at")
    return updated


def lead_comment_only(item, timeline, since, lead):
    if any((timestamp(item.get(field)) or 0) > since for field in ("created_at", "closed_at", "merged_at")):
        return False
    latest = updated_at(item)
    matching_comment = False
    for event in timeline:
        kind = event.get("event")
        fields = ("created_at", "updated_at") if kind == "commented" else ("created_at", "submitted_at")
        moment = max(timestamp(event.get(field)) or 0 for field in fields)
        if moment <= since:
            continue
        author = (event.get("user") or {}).get("login") or (event.get("actor") or {}).get("login")
        if kind != "commented" or not isinstance(author, str) or author.casefold() != lead.casefold():
            return False
        matching_comment |= moment == latest
    return matching_comment


def recent_activity(query, collection, previous, lead, timelines):
    recent = collection + RECENT
    rows = query(recent + "&per_page=1")
    seen = previous.get("seen")
    if not rows:
        return previous
    latest = rows[0]
    newest = updated_at(latest)
    if seen is not None and newest <= seen:
        return previous

    def meaningful(item):
        if lead is None or seen is None:
            return True
        number = item["number"]
        if number not in timelines:
            timelines[number] = query(f"issues/{number}/timeline?per_page=100")
        return not lead_comment_only(item, timelines[number], seen, lead)

    if meaningful(latest):
        return {"seen": newest, "activity": [newest, latest["id"]]}

    # The latest update was the lead's own comment. Older updates in the same
    # polling window still count, including an update to a different item.
    page = 1
    while True:
        rows = query(f"{recent}&per_page=100&page={page}")
        for item in rows:
            updated = updated_at(item)
            if updated <= seen:
                return {**previous, "seen": newest}
            if meaningful(item):
                return {"seen": max(newest, updated), "activity": [updated, item["id"]]}
        if len(rows) < 100:
            return {**previous, "seen": newest}
        page += 1


def observe_repository(query, working_labels, *, previous=None, lead=None):
    items = [*query(OPEN_ITEMS), *query(OPEN_PULLS)]
    busy = any(label["name"] in working_labels for item in items for label in item["labels"])
    if busy:
        return {"busy": True, "activity": None}
    old_streams = (previous or {}).get("streams", {})
    timelines = {}
    streams = {name: recent_activity(query, name, old_streams.get(name, {}), lead, timelines)
               for name in ("issues", "pulls")}
    return {"busy": False, "streams": streams,
            "activity": {name: stream.get("activity") for name, stream in streams.items()}}


def advance_idle(repository, references, interval, observations, cursor, now):
    previous = cursor or {}
    busy = any(sample["busy"] for sample in observations.values())
    period = previous.get("period", 0)
    last = previous.get("last")
    clock = previous.get("clock")
    shown = [reference for reference in previous.get("shown", ()) if reference in references]
    serial = previous.get("serial", 0)
    def activity(samples):
        return {name: (sample["busy"], sample["activity"]) for name, sample in samples.items()}

    if activity(observations) != activity(previous.get("observations", {})):
        period += 1
        clock = None if busy else now
        shown = []
        serial = 0

    events = ()
    if not busy and clock is not None and now - clock >= interval:
        start = references.index(last) + 1 if last in references else 0
        ordered = references[start:] + references[:start]
        if reference := next((value for value in ordered if value not in shown), None):
            shown.append(reference)
            serial += 1
            last, clock = reference, now
            data = {"repo": repository, "period": period, "reference": reference}
            events = (Event(SOURCE, f"{period}:{serial}", EVENT, data),)

    return SourceResult(
        snapshot={"period": None if busy else period}, events=events,
        cursor={"observations": deepcopy(observations), "period": period, "last": last,
                "clock": clock, "shown": shown, "serial": serial,
                "incident_sequence": previous.get("incident_sequence", 0)},
    )


def collect_scope(repository, settings, references, observe, cursor, now, *, failure_after):
    previous = cursor or {}
    if settings.interval == 0:
        # Drop the old observation so enabling the rotation starts with a fresh sample.
        return SourceResult(snapshot={"period": None}, cursor={
            "period": previous.get("period", 0), "incident_sequence": previous.get("incident_sequence", 0),
        })
    observations, failures = {}, {}
    old_observations = previous.get("observations", {})
    for name in settings.repositories:
        try:
            observations[name] = observe(name, old_observations.get(name))
        except (OSError, RuntimeError, TimeoutExpired, ValueError, TypeError, KeyError) as error:
            failures[name] = f"{type(error).__name__}: {error}"
    if not failures:
        return advance_idle(repository, references, settings.interval, observations, previous, now)

    incident = previous.get("incident")
    sequence = previous.get("incident_sequence", 0)
    if incident is None:
        sequence += 1
        incident = {"since": now, "warned": False}
    events = ()
    if not incident["warned"] and now - incident["since"] >= failure_after:
        data = {"repo": repository, "incident": sequence, "repositories": sorted(failures)}
        events = (Event(SOURCE, f"unavailable:{sequence}", UNAVAILABLE, data),)
        incident = {**incident, "warned": True}
    return SourceResult(
        snapshot={"period": previous.get("period"), "incident": sequence}, events=events,
        cursor={**previous, "incident_sequence": sequence, "incident": incident, "failures": failures},
    )


def candidates(ctx, references):
    state = ctx.snapshots[SOURCE]
    incident = state.get("incident")
    for event in ctx.events:
        data = event.data
        if event.type == EVENT and data["period"] == state["period"] and data["reference"] in references:
            if incident is None:
                yield Candidate(event.id, data, consumes=(event.key,), prompts=data["reference"], event=EVENT)
                return
            continue
        if event.type == UNAVAILABLE and incident is not None and data.get("incident") == incident:
            yield Candidate(event.id, data, consumes=(event.key,), event=UNAVAILABLE)
            return
        ctx.consume(event.key)
