from concurrent.futures import Future
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from agent_control import Candidate, Controller, Event, SourceResult, command, timer
from agent_control.cli import replay
from agent_control.engine import decide
from agent_control.runner import run, run_loop
from agent_control.store import EventBacklogFull, Store
from agent_control.workflow import Application, parse_workflow


class EventRetentionTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "role.sqlite3")
        self.store.initialize()
        self.controller = Controller("role")

    def application(self, sources):
        workflow = self.root / "workflow.md"
        workflow.write_text("## Observe\n- id: observe\n- condition: observe\n"
                            f"- notify_only: true\n- needs: {sources}\n", encoding="utf-8")
        return Application(self.root, self.controller, parse_workflow(workflow, self.controller))

    def check(self, app, now):
        batch = self.store.batch(self.controller, now)
        result = decide(app, batch)
        self.assertTrue(self.store.commit("role", batch, result))
        return result

    def test_builtin_wakeups_keep_command_and_timer_running_past_the_backlog_limit(self):
        count = self.root / "runs"
        script = ("from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                  "n=int(p.read_text())+1 if p.exists() else 1; tmp=p.with_suffix('.next'); "
                  "tmp.write_text(str(n)); tmp.replace(p); "
                  "print('failed' if n >= 8 else 'passed')")
        self.controller.source("command", command("command", [sys.executable, "-B", "-c", script, str(count)]),
                               every=0.01)
        self.controller.source("timer", timer("timer", 0.01), every=0.01)
        slots = set()

        @self.controller.condition
        def observe(ctx):
            slots.update(event.id for event in ctx.events if event.source == "timer")
            if ctx.snapshots["command"]["stdout"].strip() == "failed":
                yield Candidate("test-failed")

        app = self.application("command, timer")
        stop = Mock(wraps=threading.Event())
        deadline = time.monotonic() + 4
        out = StringIO()

        def advance(_):
            if (len(slots) >= 8 and out.getvalue()) or time.monotonic() > deadline:
                stop.set()
            else:
                threading.Event().wait(0.02)

        stop.wait.side_effect = advance
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 5), redirect_stderr(StringIO()):
            run(app, self.store, stop, interval=0.03, out=out)
        self.assertGreaterEqual(int(count.read_text()), 8)
        self.assertGreaterEqual(len(slots), 8)
        self.assertEqual(self.store.batch(self.controller, time.time())["sources"]["command"]["snapshot"]["stdout"],
                         "failed\n")
        notice, = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(notice["kind"], "new")
        self.assertEqual(self.store.tasks()[0]["key"], "test-failed")
        batch = self.store.batch(self.controller, time.time())
        self.assertEqual(batch["events"], [])
        self.assertEqual(set(batch["wakeups"]), {"command", "timer"})
        self.assertEqual(replay(app, self.store.history())["differences"], [])

    def test_builtin_timer_can_opt_into_individually_retained_events(self):
        source = timer("timer", 1, retain_events=True)
        for now in range(3):
            self.store.collect("timer", source(self.store.cursor("timer"), now), now)
        self.assertEqual([event["id"] for event in self.store.batch(self.controller, 3)["events"]],
                         ["0", "1", "2"])

    def test_step_can_consume_an_event_without_dispatching_and_failed_steps_do_not_consume(self):
        self.controller.source("inbox")
        failed = True

        @self.controller.condition
        def observe(ctx):
            for event in ctx.events:
                ctx.consume(event.key)
            if failed:
                raise ValueError("cannot classify event yet")
            return []

        app = self.application("inbox")
        event = Event("inbox", "ignored", "update")
        self.store.receive(event)
        self.check(app, 0)
        self.assertEqual(self.store.batch(self.controller, 1)["events"], [event.as_dict()])
        failed = False
        result = self.check(app, 1)
        self.assertEqual(result.consumed, [("observe", "inbox", "ignored")])
        self.assertEqual(result.tasks, {})
        self.assertEqual(self.store.batch(self.controller, 2)["events"], [])

    def test_full_replayable_source_keeps_polling_from_old_cursor_and_refreshes_snapshot(self):
        event = Event("inbox", "next", "update")
        observed = []

        def collect(cursor, now):
            observed.append(cursor)
            return SourceResult(snapshot=len(observed), events=(event,), cursor=1)

        self.controller.source("inbox", collect, every=1)
        self.store.receive(Event("inbox", "pending", "update"))

        @self.controller.condition
        def observe(ctx):
            if ctx.snapshots["inbox"] >= 2:
                for item in ctx.events:
                    ctx.consume(item.key)
            return []

        app = self.application("inbox")
        stop = Mock(wraps=threading.Event())
        cursors = []

        def wait(_):
            cursors.append(self.store.cursor("inbox"))
            if len(cursors) == 6:
                stop.set()

        def submit(callback, *args):
            future = Future()
            future.set_result(callback(*args))
            return future

        stop.wait.side_effect = wait
        clock = Mock(monotonic=Mock(side_effect=iter(range(7))))
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1), \
                patch("agent_control.runner.time", clock), redirect_stderr(StringIO()):
            run_loop(app, self.store, stop, self.controller.sources, Mock(submit=submit), False, None, 1, StringIO())
        self.assertEqual(cursors, [None, None, None, None, 1, 1])
        self.assertGreaterEqual(len(observed), 3)
        self.assertEqual(observed[:3], [None, None, 1])
        self.assertEqual(self.store.batch(self.controller, 5)["sources"]["inbox"]["snapshot"], 3)
        self.assertFalse(self.store.receive(event))

    def test_full_source_does_not_block_push_or_poll_for_another_source(self):
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1):
            self.store.receive(Event("full", "one", "update"))
            with self.assertRaises(EventBacklogFull):
                self.store.receive(Event("full", "overflow", "update"))
            self.store.receive(Event("independent-push", "one", "update"))
            self.store.collect("independent-poll", SourceResult(snapshot=1, cursor=1,
                               events=(Event("independent-poll", "one", "update"),)), 1)
        self.assertEqual(self.store.cursor("independent-poll"), 1)
        self.assertEqual(len(self.store.batch(self.controller, 1)["events"]), 3)

    def test_cursorless_overflow_blocks_stale_snapshots_and_retains_batch_across_restart(self):
        self.controller.source("inbox", lambda cursor, now: SourceResult())
        old = Event("inbox", "pending", "update")
        new = Event("inbox", "deferred", "update")
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1):
            self.store.collect("inbox", SourceResult(snapshot=1, events=(old,)), 0)
            with self.assertRaises(EventBacklogFull):
                self.store.collect("inbox", SourceResult(snapshot=2, events=(new,)), 1)
        self.assertFalse(self.store.batch(self.controller, 1)["sources"]["inbox"]["available"])
        reopened = Store(self.store.path)
        reopened.initialize()
        reopened.retry_deferred("inbox", 2)
        self.assertEqual([item["id"] for item in reopened.batch(self.controller, 2)["events"]],
                         ["pending", "deferred"])

    def test_replayable_overflow_retains_the_exact_unadmitted_batch_across_restart(self):
        first = Event("inbox", "pending", "update")
        second = Event("inbox", "deferred", "update")
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1):
            self.store.collect("inbox", SourceResult(events=(first,), cursor=1), 0)
            with self.assertRaises(EventBacklogFull):
                self.store.collect("inbox", SourceResult(events=(second,), cursor=2), 1)
            self.assertEqual(self.store.cursor("inbox"), 1)
        reopened = Store(self.store.path)
        reopened.initialize()
        reopened.retry_deferred("inbox", 2)
        self.assertEqual(reopened.cursor("inbox"), 2)
        self.assertEqual([item["id"] for item in reopened.batch(self.controller, 2)["events"]],
                         ["pending", "deferred"])

    def test_backlog_pressure_is_reported_in_a_notice_and_explain(self):
        self.controller.source("inbox")

        @self.controller.condition
        def observe(ctx):
            return []

        app = self.application("inbox")
        script = self.root / "control.py"
        script.write_text("from agent_control import Controller\ncontroller = Controller('role')\n"
                          "controller.source('inbox')\n@controller.condition\ndef observe(ctx): return []\n",
                          encoding="utf-8")
        out = StringIO()
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 5):
            for count, expected in ((4, "near_limit"), (5, "full")):
                self.store.receive(Event("inbox", str(count), "update"))
                if count == 4:
                    for ident in range(3):
                        self.store.receive(Event("inbox", str(ident), "update"))
                run(app, self.store, threading.Event(), once=True, timeout=0.01, out=out)
                notice = json.loads(out.getvalue().splitlines()[-1])
                self.assertEqual((notice["kind"], notice["source"], notice["level"]),
                                 ("backlog", "inbox", expected))
            status = run(app, self.store, threading.Event(), once=True, timeout=0, out=out)
        self.assertEqual(status, 3)
        self.assertEqual(len(out.getvalue().splitlines()), 2)
        result = subprocess.check_output(
            [sys.executable, "-B", "-m", "agent_control", str(script), "explain", "observe",
             "--state", str(self.store.path)], text=True,
        )
        explained = json.loads(result)
        self.assertIn("event backlog is full", explained["reasons"]["observe"])
        self.assertEqual(explained["backlog"]["inbox"]["level"], "full")

    def test_oversized_batch_tells_the_adapter_to_paginate(self):
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1):
            with self.assertRaisesRegex(EventBacklogFull, "batch.*too large.*paginate"):
                self.store.collect("inbox", SourceResult(events=(Event("inbox", "1", "update"),
                                    Event("inbox", "2", "update")), cursor=1), 0)
        self.assertIsNone(self.store.cursor("inbox"))
        self.assertEqual(self.store.batch(self.controller, 1)["events"], [])

    def test_history_shares_identical_event_sets_and_counts_their_references_in_its_budget(self):
        self.controller.source("inbox")

        @self.controller.condition
        def observe(ctx):
            return []

        app = self.application("inbox")
        events = tuple(Event("inbox", str(ident), "update") for ident in range(350))
        self.store.collect("inbox", SourceResult(events=events), 0)
        with patch("agent_control.store.HISTORY_BYTES", 160_000):
            for now in range(20):
                self.check(app, now)
        with self.store.connect(readonly=True) as database:
            references = database.execute("SELECT count(*) FROM check_snapshots").fetchone()[0]
        self.assertLess(references, 100)
        history = self.store.history()
        self.assertEqual(len(history), 20)
        self.assertEqual(len(history[0][0]["events"]), 350)
        with patch("agent_control.store.HISTORY_BYTES", 60_000):
            self.check(app, 20)
        self.assertEqual(len(self.store.history()), 1)
