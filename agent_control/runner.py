"""Connect durable inputs, pure decisions, and monitored stdout."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import sqlite3
import sys
import time
import uuid

from .api import Event, json_text, timestamp
from .engine import TERMINAL, decide, make_notice
from .receiver import listen
from .store import Store, source_record


def origin_store(store, role):
    return Store(store.path.parent / f"{role}.sqlite3")


def task_for(store, role, ident):
    task = store.task(ident)
    if task is not None:
        return task
    for notice in store.notices(role, unwritten=False):
        if notice["task"] == ident and notice["origin"] != role:
            task = origin_store(store, notice["origin"]).task(ident)
            if task is not None:
                return task
    return None


def import_escalations(store, role):
    for path in store.path.parent.glob("*.sqlite3"):
        if path == store.path:
            continue
        try:
            peer = Store(path)
            store.import_notices(notice for notice in peer.notices(role)
                                 if notice["kind"] == "escalation" and notice["origin"] != role)
        except sqlite3.Error as error:
            print(f"cannot read peer {path.name}: {error}", file=sys.stderr)


def flush_notices(store, role, out):
    count = 0
    for notice in store.notices(role):
        task = task_for(store, role, notice["task"])
        if task is None or (task["state"] in TERMINAL and task["state"] != "notified"):
            store.written(notice["id"])
            continue
        if notice["kind"] != "new" and notice.get("generation", task["generation"]) != task["generation"]:
            store.written(notice["id"])
            continue
        if task["blocked"] or task["state"] in {"waiting", "hold"}:
            continue
        print(json_text(notice), file=out, flush=True)
        store.written(notice["id"])
        count += 1
    return count


def deadlines(application, tasks):
    steps = {step.id: step for step in application.workflow.steps}
    for task in tasks.values():
        step = steps.get(task["step"])
        if step and task["state"] == "active" and not task["blocked"] and step.reminder:
            if task["reminders"] < step.attempts or (step.report_to and not task["reported"]):
                yield task["clock"] + step.reminder


def report_errors(decision, previous_errors):
    current = {step: reason for step, reason in decision.reasons.items()
               if reason.startswith("callback failed:")}
    for step, reason in current.items():
        if previous_errors.get(step) != reason:
            print(f"{step}: {reason}", file=sys.stderr, flush=True)
    return current


def recover_notices(role, decision, store, recovering):
    already = {notice["task"] for notice in [*store.notices(role), *decision.notices]}
    for ident in sorted(recovering):
        task = decision.tasks[ident]
        if ident in already or task["state"] != "active":
            recovering.remove(ident)
        elif not task["blocked"]:
            notice = make_notice(task, "recovery")
            notice["id"] += f":{uuid.uuid4().hex}"
            recovering.remove(ident)
            yield notice


def run(application, store, stop, *, once=False, timeout=None, interval=60, port=None, out=sys.stdout):
    with store.claim(), listen(port, application.controller, store):
        sources = {key: value for key, value in application.controller.sources.items() if value.collect}
        executor = ThreadPoolExecutor(max_workers=max(1, len(sources)), thread_name_prefix="source")
        try:
            return run_loop(application, store, stop, sources, executor, once, timeout, interval, out)
        finally:
            for source in sources.values():
                if close := getattr(source.collect, "close", None):
                    close()
            executor.shutdown(wait=True, cancel_futures=True)


def run_loop(application, store, stop, sources, executor, once, timeout, interval, out):
    role = application.controller.role
    started = time.monotonic()
    next_poll = dict.fromkeys(sources, started)
    futures = {}
    next_check = started
    due = float("inf")
    previous_errors = {}
    source_errors = {}
    initial_batch = store.batch(application.controller, timestamp())
    event_seq = initial_batch["event_seq"]
    recovering = set() if once else {ident for ident, task in initial_batch["tasks"].items()
                                      if task["state"] == "active"}
    initial = True
    while not stop.is_set():
        changed = False
        now = timestamp()
        tick = time.monotonic()
        for key in list(futures):
            future = futures[key]
            if not future.done():
                continue
            del futures[key]
            next_poll[key] = tick + sources[key].every
            changed = True
            try:
                store.collect(key, future.result(), now)
                source_errors.pop(key, None)
            except Exception as error:
                message = f"{type(error).__name__}: {error}"
                store.collect(key, None, now, message)
                if source_errors.get(key) != message:
                    print(f"{key}: {message}", file=sys.stderr, flush=True)
                    source_errors[key] = message
        event_seq, event_types = store.event_signal(event_seq)
        triggered = event_types and any(not step.on or event_types.intersection(step.on)
                                        for step in application.workflow.steps)
        if tick >= next_check or now >= due or changed or triggered:
            batch = store.batch(application.controller, now)
            decision = decide(application, batch)
            previous_errors = report_errors(decision, previous_errors)
            outstanding = list(recover_notices(role, decision, store, recovering))
            store.commit(role, batch, decision, outstanding)
            event_seq = batch["event_seq"]
            due = min(deadlines(application, decision.tasks), default=float("inf"))
            next_check = tick + interval
            import_escalations(store, role)
            if flush_notices(store, role, out) and once:
                return 0
        for key, source in sources.items():
            if key not in futures and tick >= next_poll[key]:
                futures[key] = executor.submit(source.collect, store.cursor(key), now)
        if once and timeout is not None and tick - started >= timeout:
            if not initial and (timeout != 0 or not futures):
                return 3
        initial = False
        stop.wait(0.15)
    return 0


def probe(application, batch):
    batch = deepcopy(batch)
    for key, source in application.controller.sources.items():
        if source.collect is None:
            continue
        previous = batch["sources"][key]
        try:
            result = source.collect(previous.get("cursor"), batch["now"])
            events = [Event.parse(event.as_dict()) for event in result.events]
            if any(event.source != key for event in events):
                raise ValueError(f"{key}: returned an event from another source")
            batch["sources"][key] = source_record(previous, result, batch["now"])
            by_key = {(item["source"], item["id"]): item for item in batch["events"]}
            for event in events:
                if event.key not in by_key:
                    batch["events"].append(event.as_dict())
        except Exception as error:
            batch["sources"][key] = source_record(previous, None, batch["now"], str(error))
    return decide(application, batch)
