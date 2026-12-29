"""Decisions over committed input. Database writes and I/O belong to the runner."""

from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256

from .api import Candidate, Context, Event, MISSING, Outcome, json_text


TERMINAL = {"done", "cancelled", "notified"}
OUTCOMES = {"pending", "done", "cancelled", "hold", "unknown"}


def task_id(role, step, key):
    return sha256(json_text([role, step, key]).encode()).hexdigest()[:24]


@dataclass
class Decision:
    tasks: dict
    notices: list
    consumed: list
    reasons: dict


def make_notice(task, kind, target=None):
    generation, count = task["generation"], task["reminders"]
    return {
        "id": f"{task['id']}:{kind}:{generation}:{count}",
        "kind": kind, "task": task["id"], "step": task["title"],
        "generation": generation,
        "instruction": task["instruction"], "references": task["references"],
        **({"target": target} if target is not None else {}),
    }


def new_task(role, step, candidate, now):
    return {
        "id": task_id(role, step.id, candidate.key), "key": candidate.key,
        "step": step.id, "title": step.title, "instruction": step.instruction,
        "references": list(step.refs), "data": candidate.data, "state": "waiting",
        "blocked": False, "activated": False, "from_event": bool(candidate.consumes),
        "clock": now, "reminders": 0,
        "generation": 0, "reported": False,
    }


def event_keys(keys, visible):
    for key in keys:
        if not isinstance(key, tuple) or len(key) != 2 or key not in visible:
            raise ValueError(f"cannot consume an event outside this step's input: {key!r}")


def evaluate(step, controller, snapshots, events, tasks, now):
    seen = {event.key for event in events}
    ctx = Context(now, deepcopy(snapshots), tuple(deepcopy(events)))
    candidates = {}
    for candidate in controller.conditions[step.condition](ctx):
        if not isinstance(candidate, Candidate) or not isinstance(candidate.key, str) or not candidate.key:
            raise ValueError("a condition must yield Candidate objects with nonempty keys")
        if candidate.key in candidates or not isinstance(candidate.data, dict):
            raise ValueError(f"invalid or duplicate candidate: {candidate.key!r}")
        json_text(candidate.data)
        event_keys(candidate.consumes, seen)
        candidates[candidate.key] = deepcopy(candidate)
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
            if outcome.progress is not MISSING:
                json_text(outcome.progress)
            event_keys(outcome.consumes, seen)
            outcomes[task["id"]] = outcome
    return candidates, outcomes


def apply_outcome(task, outcome, now):
    task["detail"] = outcome.detail
    if outcome.state == "unknown":
        task["blocked"] = True
        return
    if task["blocked"] or task["state"] == "hold":
        task["clock"] = now
    task["blocked"] = False
    if outcome.state in {"done", "cancelled", "hold"}:
        task["state"] = outcome.state
        return
    if task["state"] == "hold":
        task["state"] = "waiting"
    if outcome.progress is not MISSING and (
        "progress" not in task or task["progress"] != outcome.progress
    ):
        task.update(progress=outcome.progress, clock=now, reminders=0, reported=False,
                    generation=task["generation"] + 1)


def decide(application, batch):
    controller = application.controller
    steps = application.workflow.steps
    tasks = deepcopy(batch["tasks"])
    now = batch["now"]
    sources = batch["sources"]
    snapshots = {name: record["snapshot"] for name, record in sources.items()
                 if record["available"] and "snapshot" in record}
    events = [Event.parse(raw) for raw in batch["events"]]
    already = {tuple(marker) for marker in batch["consumed"]}
    decision = Decision(tasks, [], [], {})
    evaluated = {}
    by_step = {step.id: [] for step in steps}
    for task in tasks.values():
        if task["step"] in by_step:
            by_step[task["step"]].append(task)
        elif task["state"] not in TERMINAL:
            task.update(blocked=True, detail="workflow step unavailable")
    for step in steps:
        records = [task for task in by_step[step.id] if task["state"] not in TERMINAL]
        missing = [key for key in step.needs if not sources.get(key, {}).get("available")]
        if missing:
            for task in records:
                task["blocked"] = True
            decision.reasons[step.id] = "unavailable sources: " + ", ".join(missing)
            continue
        visible = [event for event in events if (step.id, *event.key) not in already]
        try:
            candidates, outcomes = evaluate(step, controller, snapshots, visible, by_step[step.id], now)
        except Exception as error:
            for task in records:
                task["blocked"] = True
            decision.reasons[step.id] = f"callback failed: {type(error).__name__}: {error}"
            continue
        evaluated[step.id] = candidates
        decision.reasons[step.id] = f"{len(candidates)} eligible candidate(s)"
        for task in records:
            if outcome := outcomes.get(task["id"]):
                apply_outcome(task, outcome, now)
                decision.consumed.extend((step.id, *key) for key in outcome.consumes)
        for key, candidate in candidates.items():
            ident = task_id(controller.role, step.id, key)
            if ident not in tasks:
                task = new_task(controller.role, step, candidate, now)
                tasks[ident] = task
                by_step[step.id].append(task)
                if outcome := outcomes.get(ident):
                    apply_outcome(task, outcome, now)
                    decision.consumed.extend((step.id, *event) for event in outcome.consumes)
            elif tasks[ident]["state"] not in TERMINAL:
                tasks[ident]["data"] = candidate.data
            decision.consumed.extend((step.id, *key) for key in candidate.consumes)
    active = {group: 0 for group in application.workflow.groups}
    for step in steps:
        if step.group:
            active[step.group] += sum(task["state"] == "active" for task in by_step[step.id])
    for step in steps:
        if step.id not in evaluated:
            continue
        for task in sorted(by_step[step.id], key=lambda item: item["key"]):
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
                task.update(state="notified" if step.notify_only else "active", activated=True, clock=now)
                if step.group and not step.notify_only:
                    active[step.group] += 1
                decision.notices.append(make_notice(task, kind))
            elif task["state"] == "active" and step.reminder and now - task["clock"] >= step.reminder:
                if task["reminders"] < step.attempts:
                    task.update(clock=now, reminders=task["reminders"] + 1)
                    decision.notices.append(make_notice(task, "reminder"))
                elif not task["reported"] and step.report_to:
                    task["reported"] = True
                    decision.notices.append(make_notice(task, "escalation", step.report_to))
    return decision
