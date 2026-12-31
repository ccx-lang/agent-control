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
RECENT_ITEM = "issues?state=all&sort=updated&direction=desc&per_page=1"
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


def observe_repository(query, working_labels):
    items = query(OPEN_ITEMS)
    busy = any(label["name"] in working_labels for item in items for label in item["labels"])
    if busy:
        return {"busy": True, "activity": None}
    rows = query(RECENT_ITEM)
    activity = None
    if rows:
        latest = rows[0]
        updated = timestamp(latest.get("updated_at"))
        if updated is None or type(latest.get("id")) is not int:
            raise ValueError("latest issue or pull request lacks an id or a valid updated_at")
        activity = [updated, latest["id"]]
    return {"busy": False, "activity": activity}


def advance_idle(repository, references, interval, observations, cursor, now):
    previous = cursor or {}
    busy = any(sample["busy"] for sample in observations.values())
    period = previous.get("period", 0)
    last = previous.get("last")
    clock = previous.get("clock")
    shown = [reference for reference in previous.get("shown", ()) if reference in references]
    serial = previous.get("serial", 0)
    if observations != previous.get("observations"):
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
                "clock": clock, "shown": shown, "serial": serial},
    )


def collect_scope(repository, settings, references, observe, cursor, now, *, failure_after):
    previous = cursor or {}
    if settings.interval == 0:
        # Drop the old observation so enabling the rotation starts with a fresh sample.
        return SourceResult(snapshot={"period": None}, cursor={"period": previous.get("period", 0)})
    observations, failures = {}, {}
    for name in settings.repositories:
        try:
            observations[name] = observe(name)
        except (OSError, RuntimeError, TimeoutExpired, ValueError, TypeError, KeyError) as error:
            failures[name] = f"{type(error).__name__}: {error}"
    if not failures:
        return advance_idle(repository, references, settings.interval, observations, previous, now)

    period = previous.get("period", 0)
    incident = previous.get("incident")
    if incident is None:
        period += 1
        incident = {"since": now, "warned": False}
    events = ()
    if not incident["warned"] and now - incident["since"] >= failure_after:
        data = {"repo": repository, "period": period, "repositories": sorted(failures)}
        events = (Event(SOURCE, f"unavailable:{period}", UNAVAILABLE, data),)
        incident = {**incident, "warned": True}
    return SourceResult(
        snapshot={"period": None, "incident": period}, events=events,
        cursor={"period": period, "incident": incident, "last": previous.get("last"), "failures": failures},
    )


def candidates(ctx, references):
    state = ctx.snapshots[SOURCE]
    for event in ctx.events:
        data = event.data
        if event.type == EVENT and data["period"] == state["period"] and data["reference"] in references:
            yield Candidate(event.id, data, consumes=(event.key,), prompts=data["reference"], event=EVENT)
            return
        if event.type == UNAVAILABLE and data["period"] == state.get("incident"):
            yield Candidate(event.id, data, consumes=(event.key,), event=UNAVAILABLE)
            return
        ctx.consume(event.key)
