"""Command line entry for controllers and event senders."""

import argparse
from contextlib import contextmanager, redirect_stdout
import json
from pathlib import Path
import signal
import sqlite3
import sys
import threading

from .api import json_text, positive_seconds, timestamp
from .engine import decide
from .receiver import MAX_EVENT_BYTES, receive
from .runner import probe, run, task_for
from .starter import start_project
from .store import Store, state_path
from .workflow import load_application


def emit_json(value):
    print(json_text(value), flush=True)


def present_task(task, ident):
    if task is None:
        return {"id": ident, "state": "missing"}
    if task["state"] in {"done", "cancelled", "hold"} or task["blocked"]:
        return {key: task[key] for key in ("id", "state", "blocked", "detail") if key in task}
    return {key: task[key] for key in
            ("id", "key", "state", "step", "title", "instruction", "references", "data")}


def replay(application, history):
    if not history:
        return {"checks": 0, "differences": [], "unavailable": []}
    differences, unavailable = [], []
    tasks = history[0][0]["tasks"]
    consumed = {tuple(mark) for mark in history[0][0]["consumed"]}
    for number, (inputs, recorded) in enumerate(history, 1):
        result = decide(application, {**inputs, "tasks": tasks, "consumed": sorted(consumed)})
        tasks = result.tasks
        consumed.update(result.consumed)
        errors = {step: reason for step, reason in result.reasons.items()
                  if reason.startswith(("callback failed:", "unavailable sources:"))}
        if errors:
            unavailable.append({"check": number, "reasons": errors})
        old = {key: item["state"] for key, item in recorded["tasks"].items()}
        new = {key: item["state"] for key, item in tasks.items()}
        changes = {key: [old.get(key), new.get(key)] for key in sorted(old.keys() | new.keys())
                   if old.get(key) != new.get(key)}
        if changes or recorded["notices"] != result.notices:
            differences.append({"check": number, "at": inputs["now"], "tasks": changes,
                                "before": recorded["notices"], "after": result.notices})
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


def parse(argv):
    parser = argparse.ArgumentParser(prog="agent-control", description=__doc__)
    parser.add_argument("control", help="project controller script (or init to generate a skeleton)")
    parser.add_argument("mode", nargs="?", default="watch",
                        choices=("watch", "wait", "check", "pending", "task", "explain", "replay", "emit"))
    parser.add_argument("item", nargs="?", help="task identifier or step id")
    parser.add_argument("--state", type=Path, help="SQLite state path (default: per project and role)")
    parser.add_argument("--interval", type=float, default=60, help="maximum seconds between checks")
    parser.add_argument("--timeout", type=float, help="wait exits 3 when this many seconds elapse")
    parser.add_argument("--listen", type=int, metavar="PORT", help="receive local HTTP POST /events")
    parser.add_argument("--probe", action="store_true", help="check: query sources, including configured commands")
    parser.add_argument("--event-file", type=Path, help="emit: read event JSON from this file instead of stdin")
    args = parser.parse_args(argv)
    if args.mode == "task" and not args.item:
        parser.error("task requires an identifier")
    if args.item is not None and args.mode not in {"task", "explain"}:
        parser.error("only task and explain take an item argument")
    if args.mode != "check" and args.probe:
        parser.error("--probe is used with check")
    if args.mode not in {"watch", "wait"} and args.listen is not None:
        parser.error("--listen is used with watch or wait")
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


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    try:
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
        with redirect_stdout(sys.stderr):
            application = load_application(args.control)
        store = Store(location or state_path(application))
        role = application.controller.role
        if args.mode in {"watch", "wait"}:
            notices = sys.stdout
            with stop_on_signal() as stop, redirect_stdout(sys.stderr):
                return run(application, store, stop, once=args.mode == "wait",
                           timeout=args.timeout, interval=interval, port=args.listen, out=notices)
        if args.mode == "emit":
            store.initialize()
            emit_json(receive(application.controller, store, read_event(event_file)))
        elif args.mode == "task":
            emit_json(present_task(task_for(store, role, args.item), args.item))
        elif args.mode == "pending":
            emit_json([present_task(task, task["id"]) for task in store.tasks()
                       if task["state"] not in {"done", "cancelled", "notified"}])
        elif args.mode == "check":
            if args.probe:
                with redirect_stdout(sys.stderr):
                    result = probe(application, store.batch(application.controller, timestamp()))
                emit_json({"reasons": result.reasons, "notices": result.notices})
            else:
                emit_json({"role": role, "steps": [step.id for step in application.workflow.steps]})
        elif args.mode == "explain":
            previous = store.history(latest=True)
            if not previous:
                emit_json({"checked_at": None, "reasons": {}})
            else:
                inputs, result = previous[0]
                reasons = result["reasons"]
                if args.item:
                    reasons = {args.item: reasons.get(args.item)}
                emit_json({"checked_at": inputs["now"], "reasons": reasons})
        elif args.mode == "replay":
            with redirect_stdout(sys.stderr):
                comparison = replay(application, store.history())
            emit_json(comparison)
        return 0
    except (OSError, ValueError, ImportError, SyntaxError, sqlite3.Error) as error:
        print(f"agent-control: {error}", file=sys.stderr)
        return 2
