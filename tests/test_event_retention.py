from contextlib import nullcontext, redirect_stderr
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
from agent_control.runner import SourceWorkers, run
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

    def test_run_recovers_work_when_collectors_and_dependencies_are_unavailable(self):
        for scenario in ("callback", "slow_restart", "two_sources", "repeated_restarts"):
            with self.subTest(scenario=scenario):
                self.check_recovery(scenario)

    def check_recovery(self, scenario):
        self.store = Store(self.root / scenario / "role.sqlite3")
        self.controller = Controller("role")
        clock = 0
        held = True
        slow = False
        release = threading.Event()
        self.addCleanup(release.set)
        reads = {"feed": 0, "other": 0}
        total = 18 if scenario == "repeated_restarts" else 6
        out = StringIO()

        def collect(source, cursor, now):
            if source == "other":
                if slow and not release.wait(timeout=3):
                    raise TimeoutError("test did not release the source")
                if held and scenario not in {"callback", "two_sources"}:
                    raise OSError("other is offline")
            reads[source] += 1
            number = reads[source]
            events = (Event(source, str(number), "item.ready"),) if number <= total else ()
            return SourceResult(snapshot=number, events=events)

        self.controller.source("feed", lambda cursor, now: collect("feed", cursor, now), every=0.5)
        self.controller.source("other", lambda cursor, now: collect("other", cursor, now), every=0.5)

        @self.controller.condition
        def observe(ctx):
            if held:
                raise ValueError("condition is temporarily broken")
            return [Candidate(f"{event.source}/{event.id}", consumes=(event.key,)) for event in ctx.events]

        app = self.application("feed,other")

        def watch(seconds):
            nonlocal clock
            target = clock + seconds
            stop = Mock(wraps=threading.Event())

            def advance(_):
                nonlocal clock
                clock += 0.25
                if slow and not release.is_set() and clock >= target - seconds / 2:
                    self.assertFalse(self.store.tasks(), "used an old snapshot before the first fresh query")
                    release.set()
                if clock >= target:
                    stop.set()
                threading.Event().wait(0.001)

            stop.wait.side_effect = advance
            self.assertEqual(run(app, self.store, stop, interval=0.5, out=out), 0)

        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 2), \
                patch("agent_control.runner.time", Mock(monotonic=lambda: clock)), \
                patch("agent_control.runner.timestamp", lambda: clock), redirect_stderr(StringIO()):
            watch(7)
            if scenario == "repeated_restarts":
                first = len(self.store.batch(self.controller, clock)["events"])
                watch(4)
                second = len(self.store.batch(self.controller, clock)["events"])
                watch(4)
                self.assertLess(first, second)
                self.assertLess(second, len(self.store.batch(self.controller, clock)["events"]))
            buffered = self.store.batch(self.controller, clock)["events"]
            self.assertGreater(sum(event["source"] == "feed" for event in buffered), 2)
            if scenario == "two_sources":
                self.assertGreater(sum(event["source"] == "other" for event in buffered), 2)
            self.assertFalse(self.store.tasks())
            held = False
            slow = scenario == "slow_restart"
            watch(25)

        self.assertEqual({task["key"] for task in self.store.tasks()},
                         {f"{source}/{number}" for source in reads for number in range(1, total + 1)})
        self.assertEqual(self.store.batch(self.controller, clock)["events"], [])
        self.assertEqual(sum(json.loads(line)["kind"] == "new" for line in out.getvalue().splitlines()), 2 * total)

    def test_polled_batches_ignore_push_capacity_and_commit_snapshot_cursor_and_events(self):
        self.controller.source("feed", lambda cursor, now: SourceResult(), fresh_for=5)
        self.store.receive(Event("feed", "pushed", "new"))
        with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1):
            events = tuple(Event("feed", str(number), "new") for number in range(4))
            self.store.collect("feed", SourceResult(snapshot="verified", cursor=4, events=events), 1)
            self.store.collect("feed", SourceResult(cursor=5, events=(Event("feed", "next", "new"),)), 2)
            with self.assertRaises(EventBacklogFull):
                self.store.receive(Event("feed", "rejected", "new"))
            self.assertFalse(self.store.receive(events[0]))
            self.assertTrue(self.store.receive(Event("other", "accepted", "new")))
        batch = self.store.batch(self.controller, 4)
        self.assertEqual(len(batch["events"]), 7)
        self.assertEqual(batch["sources"]["feed"]["cursor"], 5)
        self.assertTrue(batch["sources"]["feed"]["available"])
        self.assertEqual(batch["sources"]["feed"]["snapshot"], "verified")
        self.assertFalse(self.store.batch(self.controller, 7)["sources"]["feed"]["available"])

    def test_poll_cannot_commit_events_and_cursor_when_its_snapshot_is_invalid(self):
        self.controller.source("feed")
        self.store.collect("feed", SourceResult(snapshot="previous", cursor=1), 0)
        with self.assertRaises(TypeError):
            self.store.collect("feed", SourceResult(snapshot={"invalid": {1}}, cursor=2,
                                                   events=(Event("feed", "new", "item"),)), 1)
        batch = self.store.batch(self.controller, 1)
        self.assertEqual(batch["events"], [])
        self.assertEqual(batch["sources"]["feed"]["snapshot"], "previous")
        self.assertEqual(self.store.cursor("feed"), 1)

    def test_a_query_that_already_returned_is_saved_when_the_listener_stops(self):
        event = Event("feed", "last", "ready")
        self.controller.source("feed", lambda cursor, now: SourceResult(
            snapshot="last", cursor=1, events=(event,),
        ))

        @self.controller.condition
        def observe(ctx):
            return []

        futures = []
        submit = SourceWorkers.submit

        def capture(worker, collect, *args):
            future = submit(worker, collect, *args)
            futures.append(future)
            return future

        stop = Mock(wraps=threading.Event())

        def stop_after_result(_):
            futures[0].result(timeout=2)
            stop.set()

        stop.wait.side_effect = stop_after_result
        with patch.object(SourceWorkers, "submit", capture):
            self.assertEqual(run(self.application("feed"), self.store, stop, out=StringIO()), 0)
        batch = self.store.batch(self.controller, 1)
        self.assertEqual(batch["events"], [event.as_dict()])
        self.assertEqual(batch["sources"]["feed"]["snapshot"], "last")
        self.assertEqual(self.store.cursor("feed"), 1)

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

    def test_retiring_ten_thousand_events_uses_consumed_index_after_upgrade(self):
        with self.store.connect() as database:
            database.execute("DROP INDEX IF EXISTS consumed_events")
        self.store.initialize()
        with self.store.connect(readonly=True) as database:
            plan = database.execute("EXPLAIN QUERY PLAN DELETE FROM consumed WHERE source=? AND id=?",
                                    ("inbox", "1")).fetchall()
        self.assertTrue(any("SEARCH" in detail and "consumed_events" in detail for _, _, _, detail in plan), plan)

        self.controller.source("inbox")

        @self.controller.condition
        def observe(ctx):
            ctx.consume(*(event.key for event in ctx.events))
            return []

        app = self.application("inbox")
        events = tuple(Event("inbox", str(ident), "update") for ident in range(10_000))
        self.store.collect("inbox", SourceResult(events=events), 0)
        stop = Mock(wraps=threading.Event())
        stop.wait.side_effect = lambda delay: stop.set()
        self.assertEqual(run(app, self.store, stop, out=StringIO()), 0)
        self.assertEqual(self.store.batch(self.controller, 1)["events"], [])
        self.assertFalse(self.store.receive(events[0]))
        with self.store.connect(readonly=True) as database:
            self.assertEqual(database.execute("SELECT count(*) FROM consumed").fetchone()[0], 0)
