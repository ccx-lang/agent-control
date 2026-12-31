from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import re
from typing import Callable, Mapping, Optional


NAME = re.compile(r"[\w.-]+")
MISSING = object()


def json_text(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def timestamp():
    return datetime.now(timezone.utc).timestamp()


def utc_text(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def name(value):
    if not isinstance(value, str) or value in {".", ".."} or not NAME.fullmatch(value):
        raise ValueError(f"invalid name: {value!r}")
    return value


def positive_seconds(seconds):
    if not isinstance(seconds, (float, int)) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("duration must be positive and finite")
    return seconds


@dataclass(frozen=True)
class Event:
    source: str
    id: str
    type: str
    data: dict = field(default_factory=dict)
    occurred_at: Optional[str] = None

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict):
            raise ValueError("event must be a JSON object")
        if set(value) - {"version", "source", "id", "type", "data", "occurred_at"}:
            raise ValueError("event contains unrecognized fields")
        if type(value.get("version")) is not int or value["version"] != 1:
            raise ValueError("event version must be 1")
        for key in ("source", "id", "type"):
            if not isinstance(value.get(key), str) or not value[key].strip():
                raise ValueError(f"event {key} must be a nonempty string")
        if not isinstance(value.get("data"), dict):
            raise ValueError("event data must be a JSON object")
        occurred = value.get("occurred_at")
        if "occurred_at" in value:
            if not isinstance(occurred, str):
                raise ValueError("occurred_at must be a timestamp with a timezone")
            if datetime.fromisoformat(occurred.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("occurred_at must include a timezone")
        json_text(value["data"])
        return cls(value["source"], value["id"], value["type"], value["data"], occurred)

    @property
    def key(self):
        return self.source, self.id

    def as_dict(self):
        value = {"version": 1, "source": self.source, "id": self.id,
                 "type": self.type, "data": self.data}
        if self.occurred_at is not None:
            value["occurred_at"] = self.occurred_at
        return value


@dataclass(frozen=True)
class SourceResult:
    snapshot: object = MISSING
    events: tuple = ()
    cursor: object = MISSING
    coalesce: bool = False


@dataclass(frozen=True)
class Candidate:
    key: str
    data: dict = field(default_factory=dict)
    consumes: tuple = ()
    order: Optional[int] = None
    message: Optional[dict] = None
    prompts: Optional[str] = None
    event: Optional[str] = None


@dataclass(frozen=True)
class Outcome:
    state: str = "pending"
    detail: str = ""
    progress: object = MISSING
    consumes: tuple = ()


def complete_when_absent(task, snapshot):
    """Use only when the snapshot lists every pending task by its item identity."""
    identity = task.get("route_item", task["key"])
    if identity not in snapshot:
        return Outcome("done", "item left the application's pending list")
    return Outcome()


@dataclass(frozen=True)
class Context:
    now: float
    snapshots: Mapping[str, object]
    events: tuple[Event, ...]
    _consumed: list = field(default_factory=list, init=False, repr=False, compare=False)

    def consume(self, *keys):
        self._consumed.extend(keys)


@dataclass(frozen=True)
class Source:
    collect: Optional[Callable]
    every: float
    fresh_for: Optional[float]
    status: Optional[Callable] = None
    fixture: Optional[Callable] = None
    accept_push: bool = True


class Controller:
    """Application declarations. Callbacks are invoked by the controller runner."""

    def __init__(self, role, workflow="workflow.md", *, event_table=None, source_failure_after=600, callback_failure_after=600,
                 backlog_events=1_000, backlog_bytes=4_000_000, notice_message=None, prompt_file=None):
        self.role = name(role)
        self.workflow = workflow
        self.event_table = event_table
        self.source_failure_after = positive_seconds(source_failure_after)
        self.callback_failure_after = positive_seconds(callback_failure_after)
        if any(type(limit) is not int or limit < 1 for limit in (backlog_events, backlog_bytes)):
            raise ValueError("backlog_events and backlog_bytes must be positive integers")
        self.backlog_events = backlog_events
        self.backlog_bytes = backlog_bytes
        if notice_message is not None and not callable(notice_message):
            raise ValueError("notice_message must be callable")
        self.notice_message = notice_message
        self.prompt_file = prompt_file
        self.prompt_refs = ()
        self.alert_handler = None
        self.sources = {}
        self.conditions = {}
        self.tracking = {}

    def source(self, source, collect=None, *, every=60, fresh_for=None, status=None, fixture=None, accept_push=True):
        source = name(source)
        if source in self.sources:
            raise ValueError(f"source already registered: {source}")
        if collect is not None and not callable(collect):
            raise ValueError(f"source must be callable: {source}")
        if status is not None and (collect is None or not callable(status)):
            raise ValueError(f"source status must be callable and requires a query source: {source}")
        if fixture is not None and (collect is None or not callable(fixture)):
            raise ValueError(f"source fixture must be callable and requires a query source: {source}")
        if type(accept_push) is not bool or (not accept_push and collect is None):
            raise ValueError(f"accept_push must be boolean and is optional only for query sources: {source}")
        self.sources[source] = Source(
            collect, positive_seconds(every),
            positive_seconds(fresh_for) if fresh_for is not None else None,
            status, fixture, accept_push,
        )

    def condition(self, function):
        return self._register(self.conditions, function)

    def track(self, function):
        return self._register(self.tracking, function)

    def on_alert(self, function):
        if self.alert_handler is not None:
            raise ValueError("register only one on_alert handler")
        if not callable(function):
            raise ValueError("on_alert handler must be callable")
        self.alert_handler = function
        return function

    @staticmethod
    def _register(registry, function):
        if function.__name__ in registry:
            raise ValueError(f"function already registered: {function.__name__}")
        registry[function.__name__] = function
        return function
