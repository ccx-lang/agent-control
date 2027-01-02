"""Connect durable inputs, pure decisions, and monitored stdout."""

from concurrent.futures import Future
from copy import deepcopy
from json import JSONDecodeError
import os
import sqlite3
import sys
from threading import Thread
import time
import uuid

from .api import Event, json_text, timestamp
from .engine import TERMINAL, decide, make_notice, validated_message
from .receiver import listen
from .store import Store, source_record


def origin_store(store, notice):
    path = notice.get("origin_path") or store.path.parent / f"{notice['origin']}.sqlite3"
    return Store(path)


def task_for(store, role, ident):
    task = store.task(ident)
    if task is not None:
        return task
    for notice in store.notices(role, unwritten=False):
        if notice.get("task") == ident and notice["origin"] != role:
            task = origin_store(store, notice).task(ident)
            if task is not None:
                return task
    return None


def import_escalations(store, role, previous_errors=None):
    previous_errors = previous_errors or {}
    errors = {}
    for path in store.path.parent.iterdir():
        try:
            if not path.is_file() or path.resolve() == store.path:
                continue
            try:
                file = path.open("rb")
            except FileNotFoundError:
                continue
            with file:
                if file.read(16) != b"SQLite format 3\0":
                    continue
            peer = Store(path)
            store.import_notices({"origin_path": str(peer.path), **notice} for notice in peer.notices(role, peer=True)
                                 if notice["kind"] == "escalation" and notice["origin"] != role)
        except (OSError, sqlite3.Error, JSONDecodeError) as error:
            errors[path] = str(error)
            if previous_errors.get(path) != errors[path]:
                print(f"cannot read peer {path.name}: {error}", file=sys.stderr)
    return errors


def public_notice(notice, task, step_ref, role, *, notice_message=None, deployment=None):
    public = {"task": notice["task"], "step": step_ref}
    if deployment:
        public["configuration"] = deployment["configuration"]
    if notice["kind"] != "new":
        public["kind"] = notice["kind"]
    if event := task.get("event"):
        public["event"] = event
    if prompts := notice.get("prompts", task.get("prompts")):
        public["prompts"] = prompts
    message = task.get("message")
    if notice_message is not None:
        try:
            message = validated_message(notice_message(deepcopy(task["data"])), "notice_message")
        except Exception as error:
            raise ValueError(f"notice_message failed for task {notice['task']}: {error}") from error
    if message is not None:
        public["message"] = message
    if notice["kind"] == "escalation":
        public["origin"] = role
    return public


def flush_notices(store, role, out, unavailable_steps=(), *, workflow=None, notice_message=None, deployment=None):
    count = 0
    step_refs = {step.id: step.reference for step in workflow.steps} if workflow else {}
    for notice in store.notices(role):
        try:
            task = task_for(store, role, notice["task"])
        except (OSError, sqlite3.Error) as error:
            print(f"cannot resolve original task {notice['task']}: {error}", file=sys.stderr)
            continue
        if task is None:
            print(f"cannot resolve original task {notice['task']}; keeping notice pending", file=sys.stderr)
            continue
        if task["state"] in TERMINAL and task["state"] != "notified":
            store.written(notice["id"])
            continue
        if notice["origin"] == role and task["step"] in unavailable_steps:
            continue
        if notice["kind"] != "new" and notice.get("generation", task["generation"]) != task["generation"]:
            store.written(notice["id"])
            continue
        if task["blocked"] or task["state"] in {"waiting", "hold"}:
            continue
        origin = notice["origin"]
        step_ref = task.get("step_ref")
        if origin == role:
            step_ref = step_refs.get(task["step"], step_ref)
        if not step_ref:
            print(f"cannot resolve workflow step for task {notice['task']}; keeping notice pending; "
                  f"check the workflow and restart the {origin} listener", file=sys.stderr)
            continue
        try:
            public = public_notice(notice, task, step_ref, origin, notice_message=notice_message,
                                   deployment=deployment)
        except ValueError as error:
            print(f"{error}; keeping notice pending", file=sys.stderr)
            continue
        print(json_text(public), file=out, flush=True)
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
               if reason.startswith(("callback failed:", "skipped invalid events:"))}
    for step, reason in current.items():
        if previous_errors.get(step) != reason:
            print(f"{step}: {reason}", file=sys.stderr, flush=True)
    return current


def recover_notices(role, decision, store, recovering):
    already = {notice.get("task") for notice in [*store.notices(role), *decision.notices]}
    for ident in sorted(recovering):
        task = decision.tasks[ident]
        if ident in already or task["state"] != "active":
            recovering.remove(ident)
        elif not task["blocked"]:
            notice = make_notice(task, "recovery")
            notice["id"] += f":{uuid.uuid4().hex}"
            recovering.remove(ident)
            yield notice


class SourceWorkers:
    """Collectors may block indefinitely. They must not own process shutdown."""

    def __init__(self):
        self.threads = []

    def submit(self, collect, *args):
        future = Future()

        def work():
            try:
                future.set_result(collect(*args))
            except BaseException as error:
                if not isinstance(error, Exception):
                    error = RuntimeError(f"source raised {type(error).__name__}: {error}")
                future.set_exception(error)

        thread = Thread(target=work, name="agent-control-source", daemon=True)
        self.threads = [worker for worker in self.threads if worker.is_alive()]
        self.threads.append(thread)
        thread.start()
        return future

    def stop(self, sources):
        closers = [self.submit(close) for source in sources.values()
                   if (close := getattr(source.collect, "close", None))]
        deadline = time.monotonic() + 1
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
        for future in closers:
            if future.done() and future.exception() is not None:
                print(f"source cleanup failed: {future.exception()}", file=sys.stderr, flush=True)


class AlertDelivery:
    def __init__(self, store, handler):
        self.store = store
        self.handler = handler
        self.workers = SourceWorkers()
        self.pending = None

    def finish(self, now):
        if self.pending is None:
            return
        ident, future = self.pending
        if future.done():
            error = future.exception()
            if error is not None:
                error = f"{type(error).__name__}: {error}"
                print(f"alert {ident}: {error}", file=sys.stderr, flush=True)
            self.store.alert_attempt(ident, now, error)
            self.pending = None

    def advance(self, now):
        self.finish(now)
        if self.pending is not None:
            return
        alert = self.store.next_alert(now)
        if alert is None:
            return
        ident = alert["id"]
        if self.handler is None:
            print(f"agent-control alert: {json_text(alert)}", file=sys.stderr, flush=True)
            self.store.alert_attempt(ident, now)
        else:
            self.pending = ident, self.workers.submit(self.handler, alert)


def run(application, store, stop, *, once=False, timeout=None, interval=60, port=None, out=sys.stdout,
        recover=True, announce_ready=False, updates=None):
    with store.claim(), listen(port, application.controller, store):
        if updates is not None:
            updates.record_running(store)
        if announce_ready:
            print(json_text({"kind": "listener_ready", "pid": os.getpid()}), file=out, flush=True)
        if updates is not None and updates.notify_activated(store, out, application.command) and once:
            return 0
        sources = {key: value for key, value in application.controller.sources.items() if value.collect is not None}
        executor = SourceWorkers()
        try:
            return run_loop(application, store, stop, sources, executor, once, timeout, interval, out,
                            recover=recover, updates=updates)
        finally:
            if updates is not None and not updates.reload:
                updates.close()
            executor.stop(sources)


def run_loop(application, store, stop, sources, executor, once, timeout, interval, out, *, recover=True, updates=None):
    controller = application.controller
    role = controller.role
    started = time.monotonic()
    next_poll = dict.fromkeys(sources, started)
    first_queries = set(sources)
    first_queries_only = once and timeout == 0
    futures = {}
    next_check = started
    last_check = started
    last_alert_sample = None
    interval = min(interval, controller.source_failure_after, controller.callback_failure_after)
    delivery = AlertDelivery(store, controller.alert_handler)
    due = float("inf")
    previous_errors = {}
    source_errors = {}
    peer_errors = {}
    initial_batch = store.batch(application.controller, timestamp())
    tasks = initial_batch["tasks"]
    event_seq = initial_batch["event_seq"]
    recovering = ({ident for ident, task in initial_batch["tasks"].items() if task["state"] == "active"}
                  if recover and not once else set())
    initial = True
    status = 0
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
                conflicts = store.collect(key, future.result(), now)
                message = "; ".join(conflicts)
            except Exception as error:
                message = f"{type(error).__name__}: {error}"
                store.collect(key, None, now, message)
            if message:
                if source_errors.get(key) != message:
                    print(f"{key}: {message}", file=sys.stderr, flush=True)
                    source_errors[key] = message
            else:
                source_errors.pop(key, None)
            first_queries.discard(key)
        for key, source in sources.items():
            if first_queries_only and key not in first_queries:
                continue
            if key not in futures and tick >= next_poll[key]:
                futures[key] = executor.submit(source.collect, store.cursor(key), now)
        event_seq, event_types = store.event_signal(event_seq)
        triggered = event_types and any(not step.on or event_types.intersection(step.on)
                                        for step in application.workflow.steps)
        checking = tick >= next_check or now >= due or changed or triggered
        if checking:
            batch = store.batch(application.controller, now)
            for key in first_queries:
                batch["sources"][key]["available"] = False
            unavailable_steps = {
                step.id for step in application.workflow.steps
                if any(not batch["sources"][key]["available"] for key in step.needs)
            }
            decision = decide(application, batch)
            previous_errors = report_errors(decision, previous_errors)
            next_recovering = recovering.copy()
            outstanding = list(recover_notices(role, decision, store, next_recovering))
            if not store.commit(role, batch, decision, outstanding, alert_input=(application, tick - last_check)):
                next_check = tick
                continue
            last_check = tick
            tasks = decision.tasks
            last_alert_sample = batch, decision
            recovering = next_recovering
            event_seq = batch["event_seq"]
            due = min(deadlines(application, decision.tasks), default=float("inf"))
            next_check = tick + interval
        delivery.advance(now)
        if checking:
            peer_errors = import_escalations(store, role, peer_errors)
            if flush_notices(
                store, role, out, unavailable_steps, workflow=application.workflow,
                notice_message=controller.notice_message, deployment=application.deployment,
            ) and once:
                break
        if updates is not None:
            idle = not any(task["state"] == "active" for task in tasks.values())
            if updates.advance(store, executor, tick, min(interval, 60), out, idle=idle, once=once,
                               command=application.command):
                if once and not updates.printed:
                    status = 3
                break
        if once and timeout is not None and tick - started >= timeout:
            if not initial and (not first_queries_only or not first_queries):
                status = 0 if updates is not None and updates.printed else 3
                if first_queries:
                    print(f"wait: the time limit ended before the first query of {', '.join(sorted(first_queries))} "
                          "finished; use a longer --timeout", file=sys.stderr, flush=True)
                break
        initial = False
        stop.wait(0.15)
    now = timestamp()
    if last_alert_sample is not None:
        store.finish_alert_time(application, *last_alert_sample, now, time.monotonic() - last_check)
    delivery.finish(now)
    # Preserve a result that reached the controller before shutdown without
    # waiting for a collector that is still running or dispatching more work.
    for key, future in futures.items():
        if future.done() and not future.cancelled() and future.exception() is None:
            try:
                for conflict in store.collect(key, future.result(), now):
                    print(f"{key}: {conflict}", file=sys.stderr, flush=True)
            except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error) as error:
                print(f"{key}: cannot save final query result: {error}", file=sys.stderr, flush=True)
    return status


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
                if result.coalesce:
                    batch.setdefault("wakeups", {})[key] = event.as_dict()
                elif event.key not in by_key:
                    batch["events"].append(event.as_dict())
        except Exception as error:
            batch["sources"][key] = source_record(previous, None, batch["now"], str(error))
    return decide(application, batch)
