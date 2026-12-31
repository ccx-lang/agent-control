"""Decisions over committed input. Database writes and I/O belong to the runner."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json

from .api import Candidate, Context, Event, MISSING, Outcome, json_text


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
        **({"prompts": task["prompts"]} if "prompts" in task else {}),
        **({"trigger_types": types} if types else {}),
        **({"target": target} if target is not None else {}),
    }


def new_task(role, step, candidate, now):
    return {
        "id": task_id(role, step.id, candidate.key), "key": candidate.key,
        "step": step.id, "title": step.title, "step_ref": step.reference, "instruction": step.instruction,
        "references": list(step.refs), "data": candidate.data, "order": candidate.order, "state": "waiting",
        **({"message": candidate.message} if candidate.message is not None else {}),
        **({"prompts": candidate.prompts} if candidate.prompts is not None else {}),
        **({"event": candidate.event} if candidate.event is not None else {}),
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


def validated_message(value, field="Candidate.message"):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object or None")
    try:
        encoded = json_text(value)
        encoded.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError(f"{field} must be JSON serializable: {error}") from error
    if len(encoded) > 500:
        raise ValueError(f"{field} must serialize to at most 500 characters")
    return json.loads(encoded)


def validated_outcome(outcome, visible):
    if not isinstance(outcome, Outcome) or not isinstance(outcome.state, str) or outcome.state not in OUTCOMES:
        raise ValueError("a tracking or source status callback must return Outcome with a supported state")
    if not isinstance(outcome.detail, str):
        raise ValueError("Outcome.detail must be a string")
    if outcome.progress is not MISSING:
        outcome = replace(outcome, progress=json.loads(json_text(outcome.progress)))
    event_keys(outcome.consumes, visible)
    return outcome


def evaluate(step, controller, snapshots, events, tasks, now, read_sources):
    seen = {event.key: event.type for event in events}
    ctx = Context(now, StepSnapshots(step.needs, snapshots), tuple(deepcopy(events)))
    candidates = {}
    for candidate in controller.conditions[step.condition](ctx):
        if not isinstance(candidate, Candidate) or not isinstance(candidate.key, str) or not candidate.key:
            raise ValueError("a condition must yield Candidate objects with nonempty keys")
        if candidate.key in candidates or not isinstance(candidate.data, dict):
            raise ValueError(f"invalid or duplicate candidate: {candidate.key!r}")
        if candidate.order is not None and type(candidate.order) is not int:
            raise ValueError("Candidate.order must be an integer or None")
        if candidate.message is not None:
            candidate = replace(candidate, message=validated_message(candidate.message))
        if candidate.prompts is not None and candidate.prompts not in controller.prompt_refs:
            raise ValueError("Candidate.prompts is not in the declared prompt file; use a reference from controller.prompt_refs")
        json_text(candidate.data)
        event_keys(candidate.consumes, seen)
        if candidate.event is not None and (candidate.event not in step.on
                or not any(seen[key] == candidate.event for key in candidate.consumes)):
            raise ValueError("Candidate.event must match a consumed event declared in the step's triggers")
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
            outcomes[task["id"]] = validated_outcome(controller.tracking[step.track](item, ctx), seen)
    event_keys(ctx._consumed, seen)
    return candidates, outcomes, ctx._consumed


def query_routes(source, routes, rows):
    if not isinstance(rows, dict):
        raise ValueError(f"{source}: a successful mapped snapshot must be an object keyed by item identity")
    proposals, keys = [], set()
    for identity, row in rows.items():
        if not isinstance(identity, str) or not identity or not isinstance(row, dict):
            raise ValueError(f"{source}: mapped item needs a nonempty identity and an object")
        key, event = row.get("key", identity), row.get("event")
        if (not isinstance(key, str) or not key
                or (event is not None and (not isinstance(event, str) or not event.strip()))):
            raise ValueError(f"{source}/{identity}: invalid mapped item's key or event")
        if event not in routes:
            continue
        if key in keys:
            raise ValueError(f"{source}/{identity}: duplicate mapped task key {key!r}")
        keys.add(key)
        data = row.get("data", {})
        if not isinstance(data, dict):
            raise ValueError(f"{source}/{identity}: mapped item data must be an object")
        proposals.append((Candidate(key, deepcopy(data), message=validated_message(row.get("message"))),
                          {"route_source": source, "route_item": identity, "event": event}))
    return proposals


def push_routes(source, routes, events, tasks):
    proposals, completions, consumed = {}, {}, set()
    invalid = []
    done_types = set(routes.values()) | {task["route_done"] for task in tasks if "route_done" in task}
    for event in events:
        if event.type not in routes and event.type not in done_types:
            consumed.add(event.key)
            continue
        try:
            key = event.data.get("key")
            if not isinstance(key, str) or not key:
                raise ValueError("requires a nonempty data.key")
            message = validated_message(event.data.get("message"), "data.message")
        except ValueError as error:
            event_location = f"{source}/{event.id}"
            invalid.append(f"{event_location!r} ({event.type}): {error}")
            consumed.add(event.key)
            continue
        if event.type in routes:
            data = {field: value for field, value in event.data.items() if field not in {"key", "message"}}
            candidate = Candidate(key, deepcopy(data), (event.key,), message=message)
            done = proposals[key][1]["route_done"] if key in proposals else routes[event.type]
            proposals[key] = candidate, {"route_source": source, "event": event.type, "route_done": done}
            consumed.add(event.key)
        if event.type in done_types:
            completions.setdefault((event.type, key), []).append(event.key)
    return proposals.values(), completions, consumed, invalid


def evaluate_routes(step, controller, sources, events, tasks, now):
    by_source = {}
    for route in step.routes:
        by_source.setdefault(route.source, {})[route.event] = route.done
    known = {(task.get("route_source"), task["key"]): task for task in tasks}
    candidates, outcomes, consumed = {}, {}, set()
    callback_error = None
    invalid = []
    for source, routes in by_source.items():
        existing = [task for task in tasks if task.get("route_source", source if len(by_source) == 1 else None) == source]
        visible = [event for event in events if event.source == source]
        completions = {}
        status = controller.sources[source].status
        query_tasks = {}
        if status is None:
            proposals, completions, handled, rejected = push_routes(source, routes, visible, existing)
            consumed.update(handled)
            invalid.extend(rejected)
        else:
            snapshot = deepcopy(sources[source].get("snapshot"))
            proposals = query_routes(source, routes, snapshot)
            query_tasks = {task["id"]: task for task in existing if task["state"] not in TERMINAL}
            consumed.update(event.key for event in visible)

        for candidate, fields in proposals:
            previous = known.get((source, candidate.key)) or known.get((None, candidate.key))
            ident = previous["id"] if previous is not None else task_id(controller.role, step.id, [source, candidate.key])
            if ident in candidates:
                raise ValueError(f"cannot map existing task {ident} to multiple sources")
            if previous is not None and "route_done" in previous:
                fields["route_done"] = previous["route_done"]
            candidates[ident] = candidate, fields
            if status is not None:
                if previous is None:
                    query_tasks[ident] = {**new_task(controller.role, step, candidate, now), **fields, "id": ident}
                elif ident in query_tasks and "event" not in previous:
                    query_tasks[ident] = {**previous, **fields}
            if completed := completions.get((fields.get("route_done"), candidate.key)):
                outcomes[ident] = Outcome("done", "matching completion event received")
                consumed.update(completed)
        for task in existing:
            done = task.get("route_done")
            if done is None and len(routes) == 1:
                done = next(iter(routes.values()))
            if completed := completions.get((done, task["key"])):
                outcomes[task["id"]] = Outcome("done", "matching completion event received")
                consumed.update(completed)
        for ident, task in query_tasks.items():
            try:
                outcomes[ident] = validated_outcome(status(deepcopy(task), snapshot), ())
            except Exception as error:
                detail = f"{source} status for {ident}: {type(error).__name__}: {error}"
                outcomes[ident] = Outcome("unknown", detail)
                if callback_error is None:
                    callback_error = detail
    return candidates, outcomes, sorted(consumed), callback_error, invalid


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
    step_refs = {step.id: step.reference for step in steps}
    by_step = {step: [] for step in step_refs}
    for task in tasks.values():
        if task["step"] in by_step:
            by_step[task["step"]].append(task)
            if task["state"] not in TERMINAL:
                task["step_ref"] = step_refs[task["step"]]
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
        callback_error = None
        invalid = []
        try:
            if step.routes:
                candidates, outcomes, consumed, callback_error, invalid = evaluate_routes(
                    step, controller, sources, visible, by_step[step.id], now,
                )
                decision.read_sources[step.id] = tuple(sorted({event.source for event in visible}))
            else:
                supplied, outcomes, consumed = evaluate(
                    step, controller, snapshots, visible, by_step[step.id], now, decision.read_sources,
                )
                candidates = {task_id(controller.role, step.id, key): (candidate, {})
                              for key, candidate in supplied.items()}
        except Exception as error:
            for task in records:
                block(task, now)
            message = f"{type(error).__name__}: {error}"
            decision.callback_errors[step.id] = message
            decision.reasons[step.id] = f"callback failed: {message}"
            continue
        decision.callback_errors[step.id] = callback_error
        evaluated[step.id] = candidates
        decision.consumed.extend((step.id, *key) for key in consumed)
        ignored = [tasks[ident] for ident in candidates if ident in tasks and tasks[ident]["state"] in TERMINAL]
        reason = f"{len(candidates) - len(ignored)} eligible candidate(s)"
        if ignored:
            keys = ", ".join(f"{task['key']!r} ({task['state']})" for task in ignored)
            reason += f"; skipped terminal task keys: {keys}; use a new key for new work"
        if callback_error:
            reason = f"callback failed: {callback_error}; {reason}"
        if invalid:
            reason = f"skipped invalid events: {'; '.join(invalid)}; send corrected events with new ids; {reason}"
        decision.reasons[step.id] = reason
        for task in records:
            if outcome := outcomes.get(task["id"]):
                apply_outcome(task, outcome, now)
                decision.consumed.extend((step.id, *key) for key in outcome.consumes)
        for ident, (candidate, fields) in candidates.items():
            if ident not in tasks:
                task = new_task(controller.role, step, candidate, now)
                task["id"] = ident
                task.update(fields)
                task["trigger_types"] = sorted({event_types[key] for key in candidate.consumes}.intersection(step.on))
                tasks[ident] = task
                by_step[step.id].append(task)
                if outcome := outcomes.get(ident):
                    apply_outcome(task, outcome, now)
                    decision.consumed.extend((step.id, *event) for event in outcome.consumes)
            elif tasks[ident]["state"] not in TERMINAL:
                tasks[ident].update(data=candidate.data, order=candidate.order)
                tasks[ident].update(fields)
                if candidate.message is None:
                    tasks[ident].pop("message", None)
                else:
                    tasks[ident]["message"] = candidate.message
                if candidate.prompts is None:
                    tasks[ident].pop("prompts", None)
                else:
                    tasks[ident]["prompts"] = candidate.prompts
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
            eligible = task["activated"] or task.get("from_event") or task["id"] in evaluated[step.id]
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
