"""Decisions over committed input. Database writes and I/O belong to the runner."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json

from .api import Candidate, Context, Event, ITEM_IDENTIFIER, MISSING, Outcome, json_text


TERMINAL = {"done", "cancelled", "notified"}
OUTCOMES = {"pending", "done", "cancelled", "hold", "unknown"}
NOTICE_REASONS = {
    "new": "dispatch condition matched",
    "resumed": "task resumed after a hold",
    "reminder": "no progress during the reminder interval",
    "escalation": "no progress after all reminders",
    "recovery": "unfinished task recovered after startup",
}


class StepSnapshots(Mapping):
    def __init__(self, needs, snapshots):
        self._needs = frozenset(needs)
        self._values = {key: deepcopy(snapshots[key]) for key in needs if key in snapshots}

    def __getitem__(self, key):
        if key not in self._needs:
            # Mapping.get() treats KeyError as missing data, not a configuration error.
            raise ValueError(f"undeclared source: {key}")
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


def task_id(role, step, key):
    return sha256(json_text([role, step, key]).encode()).hexdigest()[:24]


@dataclass
class Decision:
    tasks: dict
    notices: list
    consumed: list
    reasons: dict
    retired: list = field(default_factory=list)
    read_sources: dict = field(default_factory=dict)
    callback_errors: dict = field(default_factory=dict)


def notice_reason(kind, trigger_types=()):
    reason = NOTICE_REASONS[kind]
    if kind == "new" and trigger_types:
        reason += ": " + ", ".join(trigger_types)
    return reason


def make_notice(task, kind, target=None, *, allowed_types=()):
    generation, count = task["generation"], task["reminders"]
    types = sorted(set(task.get("trigger_types", ())).intersection(allowed_types))
    return {
        "id": f"{task['id']}:{kind}:{generation}:{count}",
        "kind": kind, "task": task["id"], "step": task["title"],
        "generation": generation, "reason": notice_reason(kind, types), "reminder_count": count,
        "instruction": task["instruction"], "references": task["references"],
        **({"trigger_types": types} if types else {}),
        **({"target": target} if target is not None else {}),
    }


def new_task(role, step, candidate, now):
    return {
        "id": task_id(role, step.id, candidate.key), "key": candidate.key,
        "step": step.id, "title": step.title, "instruction": step.instruction,
        "references": list(step.refs), "data": candidate.data, "order": candidate.order, "state": "waiting",
        **({"item": candidate.item} if candidate.item is not None else {}),
        "blocked": False, "activated": False, "from_event": bool(candidate.consumes),
        "clock": now, "reminders": 0,
        "generation": 0, "reported": False,
    }


def event_keys(keys, visible):
    for key in keys:
        if not isinstance(key, tuple) or len(key) != 2 or key not in visible:
            raise ValueError(f"cannot consume an event outside this step's input: {key!r}")


def candidate_order(task):
    order = task.get("order")
    return order is None, order or 0, task["key"]


def evaluate(step, controller, snapshots, events, tasks, now, read_sources):
    seen = {event.key for event in events}
    ctx = Context(now, StepSnapshots(step.needs, snapshots), tuple(deepcopy(events)))
    candidates = {}
    for candidate in controller.conditions[step.condition](ctx):
        if not isinstance(candidate, Candidate) or not isinstance(candidate.key, str) or not candidate.key:
            raise ValueError("a condition must yield Candidate objects with nonempty keys")
        if candidate.key in candidates or not isinstance(candidate.data, dict):
            raise ValueError(f"invalid or duplicate candidate: {candidate.key!r}")
        if candidate.order is not None and type(candidate.order) is not int:
            raise ValueError("Candidate.order must be an integer or None")
        if candidate.item is not None and (
            not isinstance(candidate.item, str) or not ITEM_IDENTIFIER.fullmatch(candidate.item)
        ):
            raise ValueError("Candidate.item must be a short identifier (1–40 characters) or None")
        json_text(candidate.data)
        event_keys(candidate.consumes, seen)
        candidates[candidate.key] = deepcopy(candidate)
    event_keys(ctx._consumed, seen)
    read_sources[step.id] = tuple(sorted({event.source for event in events}))
    outcomes = {}
    if step.track is not None:
        known = {task["key"] for task in tasks}
        open_tasks = [task for task in tasks if task["state"] not in TERMINAL]
        open_tasks.extend(new_task(controller.role, step, item, now)
                          for key, item in candidates.items() if key not in known)
        for task in open_tasks:
            item = deepcopy(task)
            if candidate := candidates.get(task["key"]):
                item["data"] = candidate.data
            outcome = controller.tracking[step.track](item, ctx)
            if not isinstance(outcome, Outcome) or outcome.state not in OUTCOMES:
                raise ValueError("a tracking callback must return Outcome with a supported state")
            if not isinstance(outcome.detail, str):
                raise ValueError("Outcome.detail must be a string")
            if outcome.progress is not MISSING:
                outcome = replace(outcome, progress=json.loads(json_text(outcome.progress)))
            event_keys(outcome.consumes, seen)
            outcomes[task["id"]] = outcome
    event_keys(ctx._consumed, seen)
    return candidates, outcomes, ctx._consumed


def pause_clock(task, now):
    task.setdefault("paused_at", now)


def resume_clock(task, now):
    paused_at = task.pop("paused_at", None)
    if paused_at is not None:
        task["clock"] += max(0, now - paused_at)


def block(task, now):
    task["blocked"] = True
    pause_clock(task, now)


def apply_outcome(task, outcome, now):
    task["detail"] = outcome.detail
    if outcome.state == "unknown":
        block(task, now)
        return
    task["blocked"] = False
    if outcome.state in {"done", "cancelled", "hold"}:
        task["state"] = outcome.state
        if outcome.state == "hold":
            pause_clock(task, now)
        return
    if task["state"] == "hold":
        task["state"] = "waiting"
    elif task["state"] == "active":
        resume_clock(task, now)
    if outcome.progress is not MISSING and (
        "progress" not in task or task["progress"] != outcome.progress
    ):
        task.update(progress=outcome.progress, clock=now, reminders=0, reported=False,
                    generation=task["generation"] + 1)
        if "paused_at" in task:
            task["paused_at"] = now


def decide(application, batch):
    controller = application.controller
    steps = application.workflow.steps
    tasks = deepcopy(batch["tasks"])
    now = batch["now"]
    sources = batch["sources"]
    snapshots = {name: record["snapshot"] for name, record in sources.items()
                 if record["available"] and "snapshot" in record}
    reliable = {(raw["source"], raw["id"]): raw for raw in batch["events"]}
    visible_events = reliable.copy()
    for wake in batch.get("wakeups", {}).values():
        visible_events.setdefault((wake["source"], wake["id"]), wake)
    events = [Event.parse(raw) for raw in visible_events.values()]
    event_types = {event.key: event.type for event in events}
    already = {tuple(marker) for marker in batch["consumed"]}
    decision = Decision(tasks, [], [], {})
    evaluated = {}
    by_step = {step.id: [] for step in steps}
    for task in tasks.values():
        if task["step"] in by_step:
            by_step[task["step"]].append(task)
        elif task["state"] not in TERMINAL:
            block(task, now)
            task["detail"] = "workflow step unavailable"
    for step in steps:
        records = [task for task in by_step[step.id] if task["state"] not in TERMINAL]
        missing = [key for key in step.needs if not sources.get(key, {}).get("available")]
        if missing:
            for task in records:
                block(task, now)
            decision.reasons[step.id] = "unavailable sources: " + ", ".join(missing)
            continue
        visible = [event for event in events
                   if event.source in step.needs and (step.id, *event.key) not in already]
        try:
            candidates, outcomes, consumed = evaluate(
                step, controller, snapshots, visible, by_step[step.id], now, decision.read_sources,
            )
        except Exception as error:
            for task in records:
                block(task, now)
            message = f"{type(error).__name__}: {error}"
            decision.callback_errors[step.id] = message
            decision.reasons[step.id] = f"callback failed: {message}"
            continue
        decision.callback_errors[step.id] = None
        evaluated[step.id] = candidates
        decision.consumed.extend((step.id, *key) for key in consumed)
        decision.reasons[step.id] = f"{len(candidates)} eligible candidate(s)"
        for task in records:
            if outcome := outcomes.get(task["id"]):
                apply_outcome(task, outcome, now)
                decision.consumed.extend((step.id, *key) for key in outcome.consumes)
        for key, candidate in candidates.items():
            ident = task_id(controller.role, step.id, key)
            if ident not in tasks:
                task = new_task(controller.role, step, candidate, now)
                task["trigger_types"] = sorted({event_types[key] for key in candidate.consumes}.intersection(step.on))
                tasks[ident] = task
                by_step[step.id].append(task)
                if outcome := outcomes.get(ident):
                    apply_outcome(task, outcome, now)
                    decision.consumed.extend((step.id, *event) for event in outcome.consumes)
            elif tasks[ident]["state"] not in TERMINAL:
                tasks[ident].update(data=candidate.data, order=candidate.order)
                if candidate.item is None:
                    tasks[ident].pop("item", None)
                else:
                    tasks[ident]["item"] = candidate.item
            decision.consumed.extend((step.id, *key) for key in candidate.consumes)
    active = {group: 0 for group in application.workflow.groups}
    for step in steps:
        if step.group:
            active[step.group] += sum(task["state"] == "active" for task in by_step[step.id])
    for step in steps:
        if step.id not in evaluated:
            continue
        for task in sorted(by_step[step.id], key=candidate_order):
            if task["state"] in TERMINAL or task["blocked"]:
                continue
            eligible = task["activated"] or task.get("from_event") or task["key"] in evaluated[step.id]
            if task["state"] == "waiting" and eligible:
                if step.group and active[step.group] >= application.workflow.groups[step.group]:
                    decision.reasons[step.id] += f"; group {step.group} is full"
                    continue
                kind = "resumed" if task["activated"] else "new"
                if kind == "resumed":
                    task["generation"] += 1
                    resume_clock(task, now)
                else:
                    task["clock"] = now
                    task.pop("paused_at", None)
                task.update(state="notified" if step.notify_only else "active", activated=True)
                if step.group and not step.notify_only:
                    active[step.group] += 1
                decision.notices.append(make_notice(task, kind, allowed_types=step.on if kind == "new" else ()))
            elif task["state"] == "active" and step.reminder and now - task["clock"] >= step.reminder:
                if task["reminders"] < step.attempts:
                    task.update(clock=now, reminders=task["reminders"] + 1)
                    decision.notices.append(make_notice(task, "reminder"))
                elif not task["reported"] and step.report_to:
                    task["reported"] = True
                    decision.notices.append(make_notice(task, "escalation", step.report_to))
    subscribers = {}
    for step in steps:
        for source in step.needs:
            subscribers.setdefault(source, set()).add(step.id)
    handled = {}
    for step, source, ident in already.union(decision.consumed):
        handled.setdefault((source, ident), set()).add(step)
    decision.retired = [
        key for key in reliable
        if subscribers.get(key[0]) and subscribers[key[0]].issubset(handled.get(key, ()))
    ]
    return decision
