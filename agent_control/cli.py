"""Command line entry for controllers and event senders."""

import argparse
from contextlib import contextmanager, redirect_stdout
import json
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading

from . import __version__, applications
from .api import json_text, name, positive_seconds, timestamp
from .conformance import run_suite
from .engine import decide, notice_reason
from .receiver import MAX_EVENT_BYTES, receive
from .runner import probe, public_notice, run, task_for
from .starter import start_project
from .store import EventBacklogFull, Store, state_path
from .workflow import load_application


def emit_json(value):
    print(json_text(value), flush=True)


def present_task(task, ident):
    if task is None:
        return {"id": ident, "state": "missing"}
    if task["state"] in {"done", "cancelled"}:
        return {key: task[key] for key in ("id", "state", "blocked", "detail") if key in task}
    return {key: task[key] for key in
            ("id", "key", "state", "step", "title", "step_ref", "message", "event", "blocked", "detail", "instruction",
             "references", "prompts", "data")
            if key in task}


def replay(application, history):
    if not history:
        return {"checks": 0, "differences": [], "unavailable": []}
    differences, unavailable = [], []
    tasks = history[0][0]["tasks"]
    consumed = {tuple(mark) for mark in history[0][0]["consumed"]}
    pending_events = {}
    seen_events = set()
    missing = set()
    unknown_gap = False
    for number, (inputs, recorded) in enumerate(history, 1):
        for source, ident in inputs.get("discarded_events", ()):
            key = source, ident
            pending_events.pop(key, None)
            seen_events.add(key)
        for event in inputs["events"]:
            key = event["source"], event["id"]
            if key not in seen_events:
                pending_events[key] = event
                seen_events.add(key)
        missing.update(inputs.get("missing_event_sources", ()))
        unknown_gap |= inputs.get("event_gap", False)
        gaps = {step.id: sorted(missing.intersection(step.needs)) for step in application.workflow.steps
                if unknown_gap or missing.intersection(step.needs)}
        sources = {name: {**record, "available": False} if unknown_gap or name in missing else record
                   for name, record in inputs["sources"].items()}
        tasks = {**tasks, **{key: task for key, task in inputs["tasks"].items()
                             if task.get("cancelled_manually")}}
        result = decide(application, {**inputs, "sources": sources, "events": list(pending_events.values()),
                                      "tasks": tasks, "consumed": sorted(consumed)})
        tasks = result.tasks
        consumed.update(result.consumed)
        for key in result.retired:
            del pending_events[key]
        errors = {step: reason for step, reason in result.reasons.items()
                  if reason.startswith(("callback failed:", "unavailable sources:"))}
        errors.update({step: "unrecoverable events: " + (", ".join(names) or "unknown source")
                       for step, names in gaps.items()})
        if errors:
            unavailable.append({"check": number, "reasons": errors})
        old = {key: item["state"] for key, item in recorded["tasks"].items() if item["step"] not in gaps}
        new = {key: item["state"] for key, item in tasks.items() if item["step"] not in gaps}
        before = [notice for notice in recorded["notices"] if notice.get("task") in old]
        after = [notice for notice in result.notices if notice.get("task") in new]
        changes = {key: [old.get(key), new.get(key)] for key in sorted(old.keys() | new.keys())
                   if old.get(key) != new.get(key)}
        if changes or before != after:
            differences.append({"check": number, "at": inputs["now"], "tasks": changes,
                                "before": before, "after": after})
    return {"checks": len(history), "differences": differences, "unavailable": unavailable}


@contextmanager
def stop_on_signal():
    stop = threading.Event()

    def interrupt(signum, frame):
        stop.set()

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield stop
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def duration(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhdw]?)", value)
    if not match:
        raise argparse.ArgumentTypeError("expected a positive duration such as 30m or 7d")
    try:
        return positive_seconds(float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600,
                                                    "d": 86400, "w": 604800}[match[2]])
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def parse(argv):
    parser = argparse.ArgumentParser(prog="agent-control", description=__doc__)
    parser.add_argument("control", help="project controller script (or init to generate a skeleton)")
    parser.add_argument("mode", nargs="?", default="watch",
                        choices=("watch", "wait", "status", "check", "test", "pending", "task", "cancel", "discard",
                                 "explain", "replay", "emit", "update-ready"))
    parser.add_argument("item", nargs="?", help="task identifier, step id, source or test data file")
    parser.add_argument("--state", type=Path, help="SQLite state path (default: per project and role)")
    parser.add_argument("--interval", type=float, default=60, help="maximum seconds between checks")
    parser.add_argument("--timeout", type=float,
                        help="wait exits 3 after this many seconds, or after one query per source if zero")
    parser.add_argument("--listen", type=int, metavar="PORT", help="receive local HTTP POST /events")
    parser.add_argument("--no-recovery", action="store_true", help="watch: skip startup recovery notices for active tasks")
    parser.add_argument("--announce-ready", action="store_true", help="watch: announce the listener PID after startup")
    parser.add_argument("--probe", action="store_true", help="check: query sources, including configured commands")
    parser.add_argument("--event-file", type=Path, help="emit: read event JSON from this file instead of stdin")
    parser.add_argument("--reason", help="record why a task is cancelled or events are discarded")
    parser.add_argument("--older-than", type=duration, help="discard: only events received before this age")
    parser.add_argument("--include-unseen", action="store_true", help="discard: also remove events with unread work")
    args = parser.parse_args(argv)
    if args.mode in {"task", "cancel", "discard", "update-ready"} and not args.item:
        parser.error(f"{args.mode} requires an identifier")
    if args.item is not None and args.mode not in {"task", "cancel", "discard", "explain", "test", "update-ready"}:
        parser.error("only task, cancel, discard, explain, test and update-ready take an item argument")
    if args.mode in {"cancel", "discard"} and not (args.reason or "").strip():
        parser.error(f"{args.mode} requires a nonempty --reason")
    if args.mode not in {"cancel", "discard"} and args.reason is not None:
        parser.error("--reason is used with cancel or discard")
    if args.mode == "discard" and args.older_than is None:
        parser.error("discard requires --older-than")
    if args.mode != "discard" and (args.older_than is not None or args.include_unseen):
        parser.error("--older-than and --include-unseen are used with discard")
    if args.mode != "check" and args.probe:
        parser.error("--probe is used with check")
    if args.mode not in {"watch", "wait"} and args.listen is not None:
        parser.error("--listen is used with watch or wait")
    if args.no_recovery and args.mode != "watch":
        parser.error("--no-recovery is used with watch")
    if args.announce_ready and args.mode != "watch":
        parser.error("--announce-ready is used with watch")
    if args.listen is not None and not 0 <= args.listen <= 65535:
        parser.error("--listen must be in range 0–65535")
    if args.mode != "wait" and args.timeout is not None:
        parser.error("--timeout is used with wait")
    if args.timeout is not None and (args.timeout < 0 or args.timeout != args.timeout or args.timeout == float("inf")):
        parser.error("--timeout must be nonnegative and finite")
    if args.mode != "emit" and args.event_file is not None:
        parser.error("--event-file is used with emit")
    return args


def read_event(path):
    if path is None:
        payload = sys.stdin.buffer.read(MAX_EVENT_BYTES + 1)
    else:
        with path.open("rb") as file:
            payload = file.read(MAX_EVENT_BYTES + 1)
    if len(payload) > MAX_EVENT_BYTES:
        raise ValueError(f"event exceeds {MAX_EVENT_BYTES} bytes")
    return json.loads(payload)


def listener_status(store, deployment=None):
    status = store.listener_status()
    if deployment:
        status["deployment"] = deployment
        running, pending, _, _ = store.deployment_update()
        if running:
            running.pop("configuration_fingerprints", None)
            running.pop("configuration_notice_baseline", None)
        status["running_deployment"] = running
        status["deployment_update"] = pending
    return status


def main(argv=None, *, application_loader=load_application, updates=None):
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args == ["--version"]:
            print(f"agent-control {__version__}")
            return 0
        if args and args[0] == "apps":
            return applications.main(args[1:])
        if args and args[0] == "init":
            parser = argparse.ArgumentParser(prog="agent-control init")
            parser.add_argument("directory", type=Path)
            target = parser.parse_args(args[1:]).directory
            start_project(target)
            return 0
        args = parse(args)
        interval = positive_seconds(args.interval)
        location = args.state.resolve() if args.state is not None else None
        event_file = args.event_file.resolve() if args.event_file is not None else None
        suite_path = Path(args.item).resolve() if args.mode == "test" and args.item is not None else None
        with redirect_stdout(sys.stderr):
            application = application_loader(args.control, read_workflow=args.mode not in {"cancel", "status"})
        if application.deployment or args.mode in {"check", "test"}:
            from .deployment import validate_references

            validate_references(application)
        if args.mode == "test":
            output = sys.stdout
            with redirect_stdout(sys.stderr):
                reports = run_suite(application, suite_path or application.root / "conformance.json")
            for report in reports:
                print(json_text(report), file=output, flush=True)
            compliant = all(report["status"] == "passed" for report in reports)
            emit_json({"compliant": compliant})
            return 0 if compliant else 4
        store = Store(location or state_path(application))
        role = application.controller.role
        if args.mode == "status":
            emit_json(listener_status(store, application.deployment))
            return 0
        if args.mode in {"watch", "wait"}:
            notices = sys.stdout
            with stop_on_signal() as stop, redirect_stdout(sys.stderr):
                return run(application, store, stop, once=args.mode == "wait",
                           timeout=args.timeout, interval=interval, port=args.listen, out=notices,
                           recover=not args.no_recovery, announce_ready=args.announce_ready, updates=updates)
        if args.mode == "emit":
            store.initialize()
            emit_json(receive(application.controller, store, read_event(event_file)))
        elif args.mode == "task":
            if application.deployment:
                _, update, _, _ = store.deployment_update()
                if update and update["id"] == args.item:
                    update["check"] = [*application.command, "task", args.item, "--state", str(store.path)]
                    if update["state"] == "active":
                        update["ready"] = [*application.command, "update-ready", args.item, "--state", str(store.path)]
                    emit_json(update)
                    return 0
            task = present_task(task_for(store, role, args.item), args.item)
            if "data" in task:
                command = application.command or ("agent-control", str(application.script))
                task["check"] = [*command, "task", args.item, "--state", str(store.path)]
                if application.deployment:
                    task["configuration"] = application.deployment["configuration"]
                if notice := store.latest_task_notice(args.item):
                    notice["reason"] = notice_reason(notice["kind"], notice.get("trigger_types", ()))
                    task["notice"] = notice
            emit_json(task)
        elif args.mode == "cancel":
            emit_json(present_task(store.cancel(args.item, args.reason), args.item))
        elif args.mode == "discard":
            source = name(args.item)
            count = store.discard(application.workflow, source, timestamp() - args.older_than, args.reason,
                                  include_unseen=args.include_unseen)
            # Checked afterwards because discard may first migrate old events into the table.
            if source not in application.controller.sources and not store.has_events(source):
                raise ValueError(f"unknown source: {source}; it is not registered and has no stored events; "
                                 f"use one of the registered sources: {', '.join(sorted(application.controller.sources))}")
            emit_json({"source": source, "discarded": count})
        elif args.mode == "pending":
            pending = [present_task(task, task["id"]) for task in store.tasks()
                       if task["state"] not in {"done", "cancelled", "notified"}]
            if application.deployment:
                _, update, _, _ = store.deployment_update()
                if update and update["state"] == "active":
                    pending.append(update)
            emit_json(pending)
        elif args.mode == "update-ready":
            _, update, _, _ = store.deployment_update()
            if not application.deployment or not update or update["state"] != "active":
                raise ValueError("update-ready requires the current deployment update task ID")
            if not store.mark_deployment_update(args.item, ready=True):
                raise ValueError(f"{args.item}: this deployment update is no longer pending")
            emit_json({"id": args.item, "ready": True})
        elif args.mode == "check":
            if application.controller.alert_handler is None:
                print("agent-control: no on_alert handler registered; alerts go to stderr and explain", file=sys.stderr)
            if args.probe:
                with redirect_stdout(sys.stderr):
                    result = probe(application, store.batch(application.controller, timestamp()))
                notices = []
                for notice in result.notices:
                    task = result.tasks[notice["task"]]
                    notices.append(public_notice(notice, task, task["step_ref"], role,
                                                 notice_message=application.controller.notice_message,
                                                 deployment=application.deployment))
                emit_json({"reasons": result.reasons, "notices": notices})
            else:
                emit_json({"role": role, "steps": [step.id for step in application.workflow.steps]})
        elif args.mode == "explain":
            previous = store.history(latest=True)
            explanation = {"checked_at": None, "reasons": {}}
            if previous:
                inputs, result = previous[0]
                explanation = {"checked_at": inputs["now"], "reasons": result["reasons"]}
            if args.item is not None:
                reasons = explanation["reasons"]
                if args.item not in reasons:
                    steps = sorted(step.id for step in application.workflow.steps)
                    if args.item not in steps:
                        raise ValueError(f"unknown step: {args.item!r}; "
                                         f"use one of the defined steps: {', '.join(steps)}")
                if previous:
                    explanation["reasons"] = {args.item: reasons.get(args.item)}
            if alerts := store.alerts():
                explanation["alerts"] = alerts
            emit_json(explanation)
        elif args.mode == "replay":
            with redirect_stdout(sys.stderr):
                comparison = replay(application, store.history())
            emit_json(comparison)
        return 0
    except (OSError, ValueError, ImportError, SyntaxError, sqlite3.Error, EventBacklogFull) as error:
        print(f"agent-control: {error}", file=sys.stderr)
        return 2
