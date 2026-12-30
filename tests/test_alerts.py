from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from agent_control import Candidate, Controller, Event, SourceResult
from agent_control.api import json_text
from agent_control.cli import replay
from agent_control.engine import decide
from agent_control.runner import probe, run
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow


class AlertTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "role.sqlite3")
        self.store.initialize()
        self.clock = 0
        self.errors = StringIO()
        self.out = StringIO()

    def application(self, controller, needs):
        path = self.root / "workflow.md"
        path.write_text("## Work\n- id: work\n- condition: condition\n"
                        f"- needs: {needs}\n- notify_only: true\n", encoding="utf-8")
        return Application(self.root, controller, parse_workflow(path, controller))

    def watch(self, app, seconds, step=0.25):
        target = self.clock + seconds
        stop = Mock(wraps=threading.Event())

        def advance(_):
            self.clock += step
            if self.clock >= target:
                stop.set()
            threading.Event().wait(0.001)

        stop.wait.side_effect = advance
        with patch("agent_control.runner.time", Mock(monotonic=lambda: self.clock)), \
                patch("agent_control.runner.timestamp", lambda: self.clock), redirect_stderr(self.errors):
            self.assertEqual(run(app, self.store, stop, interval=1, out=self.out), 0)

    def cli(self, *args):
        path = self.root / "control.py"
        path.write_text("from agent_control import Controller\ncontroller = Controller('role')\n"
                        "controller.source('feed')\ncontroller.source('other')\n"
                        "@controller.condition\ndef condition(ctx): return []\n", encoding="utf-8")
        return subprocess.run([sys.executable, "-B", "-m", "agent_control", str(path), *args,
                               "--state", str(self.store.path)], capture_output=True, text=True, timeout=5)

    def test_source_alert_counts_only_running_time_and_does_not_repeat_on_restart(self):
        controller = Controller("role", source_failure_after=4)
        offline = True
        delivered = []

        def feed(cursor, now):
            if offline:
                raise OSError("unreachable")
            return SourceResult()

        controller.source("feed", feed, every=0.5)

        @controller.condition
        def condition(ctx):
            self.assertFalse(offline, "workflow ran while the source was failing")
            return []

        @controller.on_alert
        def report(alert):
            delivered.append(alert)

        app = self.application(controller, "feed")
        self.watch(app, 2)
        offline = False
        self.watch(app, 2)
        self.assertFalse(delivered)
        offline = True
        self.store.receive(Event("feed", "waiting", "item"))
        self.watch(app, 2)
        self.clock += 100
        self.watch(app, 1)
        self.assertFalse(delivered)
        self.watch(app, 4)
        started, = delivered
        self.assertEqual((started["problem"], started["source"], started["status"]), ("source_failing", "feed", "started"))
        self.assertEqual((started["unseen"], started["unacknowledged"]), (1, 0))
        self.assertIn("unreachable", started["error"])
        self.clock += 100
        self.watch(app, 2)
        self.assertEqual(delivered, [started])
        offline = False
        self.watch(app, 3)
        self.watch(app, 3)
        _, resolved = delivered
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(started["since"], resolved["since"])
        self.assertNotEqual(started["id"], resolved["id"])
        self.assertEqual(self.out.getvalue(), "")

    def test_callback_and_backlog_alerts_recover_without_running_from_probe_or_replay(self):
        controller = Controller("role", callback_failure_after=2, backlog_events=3)
        controller.source("feed")
        failing = True
        delivered = []

        @controller.condition
        def condition(ctx):
            if failing:
                raise ValueError("bad condition")
            return [Candidate(event.id, consumes=(event.key,)) for event in ctx.events]

        controller.on_alert(delivered.append)
        app = self.application(controller, "feed")
        for number in range(4):
            self.store.receive(Event("feed", str(number), "item"))
        probe(app, self.store.batch(controller, 0))
        decide(app, self.store.batch(controller, 0))
        self.assertFalse(delivered)
        self.watch(app, 5)
        self.assertEqual({(item["problem"], item["status"]) for item in delivered},
                         {("backlog", "started"), ("callback_failing", "started")})
        started = next(item for item in delivered if item["problem"] == "backlog")
        self.assertEqual((started["unseen"], started["unacknowledged"]), (4, 0))
        failing = False
        self.watch(app, 3)
        self.assertEqual(len(self.store.tasks()), 4)
        self.assertEqual(len(delivered), 4)
        self.assertEqual({item["problem"] for item in delivered if item["status"] == "resolved"},
                         {"backlog", "callback_failing"})
        replay(app, self.store.history())
        self.assertEqual(len(delivered), 4)

    def test_alert_clock_keeps_running_time_after_the_last_check_before_stop(self):
        controller = Controller("role", source_failure_after=2)
        delivered = []

        def broken(cursor, now):
            raise OSError("offline")

        controller.source("feed", broken)
        controller.on_alert(delivered.append)

        @controller.condition
        def condition(ctx):
            return []

        app = self.application(controller, "feed")
        for _ in range(6):
            self.watch(app, 0.75)
            self.clock += 20
        started, = delivered
        self.assertEqual(started["problem"], "source_failing")

    def test_backlog_alert_stays_active_at_half_and_rearms_after_recovery(self):
        controller = Controller("role", backlog_events=4)
        controller.source("feed")
        delivered = []
        controller.on_alert(delivered.append)
        acknowledged = set()

        @controller.condition
        def condition(ctx):
            ctx.consume(*(event.key for event in ctx.events if event.id in acknowledged))
            return []

        app = self.application(controller, "feed")
        for ident in "1234":
            self.store.receive(Event("feed", ident, "item"))
        self.watch(app, 2)
        acknowledged.update("12")
        self.watch(app, 3)
        self.assertEqual([item["status"] for item in delivered], ["started"])
        acknowledged.add("3")
        self.watch(app, 3)
        self.assertEqual([item["status"] for item in delivered], ["started", "resolved"])
        for ident in "567":
            self.store.receive(Event("feed", ident, "item"))
        self.watch(app, 2)
        self.assertEqual([item["status"] for item in delivered], ["started", "resolved", "started"])

    def test_delivery_retries_after_a_minute_with_same_id_and_explains_failure(self):
        controller = Controller("role", backlog_events=1)
        controller.source("feed")
        attempts = []

        @controller.on_alert
        def report(alert):
            attempts.append((self.clock, alert["id"]))
            if len(attempts) == 1:
                raise OSError("report endpoint unavailable")

        @controller.condition
        def condition(ctx):
            return []

        app = self.application(controller, "feed")
        self.store.receive(Event("feed", "waiting", "item"))
        self.watch(app, 5)
        self.assertEqual(len(attempts), 1)
        explained = self.cli("explain")
        self.assertEqual(explained.returncode, 0, explained.stderr)
        self.assertIn("report endpoint unavailable", explained.stdout)
        self.watch(app, 45, step=1)
        self.assertEqual(len(attempts), 1)
        self.watch(app, 20, step=1)
        first, second = attempts
        self.assertEqual(first[1], second[1])
        self.assertGreaterEqual(second[0] - first[0], 60)
        self.assertIn("report endpoint unavailable", self.errors.getvalue())

    def test_stuck_delivery_does_not_delay_polling_tasks_or_stop(self):
        controller = Controller("role", backlog_events=1)
        controller.source("feed")
        calls = []

        def poll(cursor, now):
            calls.append(now)
            return SourceResult(snapshot=len(calls))

        controller.source("other", poll, every=1)
        begun, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        @controller.on_alert
        def report(alert):
            begun.set()
            release.wait(timeout=3)

        @controller.condition
        def condition(ctx):
            return [Candidate("continued")] if ctx.snapshots["other"] >= 3 else []

        self.store.receive(Event("feed", "waiting", "item"))
        self.watch(self.application(controller, "other"), 8)
        self.assertTrue(begun.is_set())
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual([task["key"] for task in self.store.tasks()], ["continued"])

    def test_alert_is_dispatched_before_writing_a_pending_session_notice(self):
        controller = Controller("role", backlog_events=1)
        controller.source("feed")
        controller.source("other")
        self.store.receive(Event("feed", "waiting", "item"))
        delivered = threading.Event()

        @controller.on_alert
        def report(alert):
            delivered.set()

        @controller.condition
        def condition(ctx):
            return [Candidate("session work")]

        out = Mock(wraps=StringIO())

        def write(text):
            self.assertTrue(delivered.wait(timeout=0.25), "alert waited for session stdout")
            return len(text)

        out.write.side_effect = write
        self.out = out
        self.watch(self.application(controller, "other"), 1)
        self.assertTrue(out.write.called)

    def test_unregistered_handler_warns_and_reports_only_in_stderr_and_explain(self):
        controller = Controller("role", backlog_events=1)
        controller.source("feed")

        @controller.condition
        def condition(ctx):
            return []

        self.store.receive(Event("feed", "waiting", "item"))
        self.watch(self.application(controller, "feed"), 3)
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn('"problem": "backlog"', self.errors.getvalue())
        result = self.cli("check")
        self.assertEqual(result.returncode, 0)
        self.assertIn("on_alert", result.stderr)
        result = self.cli("explain")
        self.assertIn('"unacknowledged": 1', result.stdout)

    def test_discard_chooses_only_old_seen_events_and_replay_respects_discard(self):
        controller = Controller("role")
        controller.source("feed")
        controller.source("other")

        @controller.condition
        def condition(ctx):
            return [Candidate(event.id) for event in ctx.events] if ctx.now >= 1 else []

        app = self.application(controller, "feed")
        self.store.collect("feed", SourceResult(events=(Event("feed", "seen", "item"),)), 1)
        self.store.collect("other", SourceResult(events=(Event("other", "unrelated", "item"),)), 1)
        self.watch(app, 1)
        self.store.collect("feed", SourceResult(events=(Event("feed", "unseen", "item"),)), 1)
        self.store.receive(Event("feed", "recent", "item"))
        batch = self.store.batch(controller, 1)
        result = self.cli("discard", "feed", "--older-than", "1h", "--reason", "obsolete")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["discarded"], 1)
        self.assertFalse(self.store.commit("role", batch, decide(app, batch)))
        self.assertFalse(self.store.receive(Event("feed", "seen", "item")))
        result = self.cli("discard", "feed", "--older-than", "1h", "--reason", "obsolete", "--include-unseen")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["discarded"], 1)
        self.watch(app, 1)
        self.assertEqual({event["id"] for event in self.store.batch(controller, 2)["events"]}, {"recent", "unrelated"})
        self.assertEqual([task["key"] for task in self.store.tasks()], ["recent"])
        result = replay(app, self.store.history())
        self.assertEqual(result["unavailable"], [])
        self.assertEqual(result["differences"], [])

    def test_initialize_migrates_cursorless_batches_and_keeps_cursor_for_replayable_batches(self):
        with self.store.connect() as database:
            database.execute("CREATE TABLE IF NOT EXISTS deferred_batches (source TEXT PRIMARY KEY, body TEXT)")
            database.execute("CREATE TABLE IF NOT EXISTS backlog_alerts (source TEXT PRIMARY KEY, level TEXT, generation INTEGER)")
            for source, cursor in (("feed", {}), ("other", {"cursor": 2})):
                event = Event(source, "pending", "item")
                database.execute("INSERT INTO deferred_batches VALUES (?,?)",
                                 (source, json_text({**cursor, "events": [event.as_dict()]})))
                database.execute("INSERT INTO sources VALUES (?,?)",
                                 (source, json_text({"available": False, "error": None,
                                                     **({"cursor": 1} if cursor else {}), "backlog_status": "full"})))
        self.store.initialize()
        self.store.initialize()
        batch = self.store.batch(Controller("role"), 0)
        self.assertEqual([event["source"] for event in batch["events"]], ["feed"])
        self.assertEqual(self.store.cursor("other"), 1)
        self.assertNotIn("backlog_status", batch["sources"]["feed"])
        with self.store.connect(readonly=True) as database:
            self.assertIsNone(database.execute("SELECT name FROM sqlite_master WHERE name='deferred_batches'").fetchone())

    def discard(self, source, *options):
        controller = Controller("role")
        controller.source("feed")

        @controller.condition
        def condition(ctx):
            return []

        self.application(controller, "feed")
        return self.cli("discard", source, "--older-than", "1h", "--reason", "obsolete", *options)

    def test_discard_rejects_unknown_source_and_lists_registered_ones(self):
        self.store.collect("feed", SourceResult(events=(Event("feed", "old", "item"),)), 1)
        for store in (self.store, Store(self.root / "missing.sqlite3")):
            with self.subTest(state=store.path.name):
                self.store = store
                result = self.discard("fed", "--include-unseen")
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertIn("unknown source: fed; it is not registered and has no stored events; "
                              "use one of the registered sources: feed, other", result.stderr)

    def test_discard_without_registered_sources_asks_to_register_them(self):
        (self.root / "workflow.md").write_text("## Work\n- id: work\n- condition: condition\n"
                                               "- notify_only: true\n", encoding="utf-8")
        path = self.root / "control.py"
        path.write_text("from agent_control import Controller\ncontroller = Controller('role')\n"
                        "@controller.condition\ndef condition(ctx): return []\n", encoding="utf-8")
        result = subprocess.run([sys.executable, "-B", "-m", "agent_control", str(path), "discard", "fed",
                                 "--older-than", "1h", "--reason", "obsolete", "--state", str(self.store.path)],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("register the required sources", result.stderr)
        self.assertNotIn("use one of", result.stderr)

    def test_discard_accepts_unregistered_source_with_stored_events(self):
        self.store.collect("retired", SourceResult(events=(Event("retired", "old", "item"),)), 1)
        for options, count in (((), 0), (("--include-unseen",), 1), (("--include-unseen",), 0)):
            result = self.discard("retired", *options)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"source": "retired", "discarded": count})

    def test_discard_accepts_unregistered_source_whose_events_await_migration(self):
        with self.store.connect() as database:
            database.execute("CREATE TABLE deferred_batches (source TEXT PRIMARY KEY, body TEXT)")
            database.execute("INSERT INTO deferred_batches VALUES (?,?)",
                             ("retired", json_text({"events": [Event("retired", "old", "item").as_dict()]})))
        result = self.discard("retired")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"source": "retired", "discarded": 0})

    def test_discard_reports_zero_for_registered_source_without_events(self):
        for store in (self.store, Store(self.root / "missing.sqlite3")):
            with self.subTest(state=store.path.name):
                self.store = store
                result = self.discard("feed")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"source": "feed", "discarded": 0})

    def test_discard_protects_events_still_unseen_by_another_subscribing_step(self):
        controller = Controller("role")
        controller.source("feed")
        controller.source("other", lambda cursor, now: SourceResult())

        @controller.condition
        def condition(ctx):
            return []

        app = self.application(controller, "feed")
        path = self.root / "workflow.md"
        with path.open("a", encoding="utf-8") as file:
            file.write("\n## Second\n- id: second\n- condition: condition\n"
                       "- needs: feed,other\n- notify_only: true\n")
        app = Application(app.root, controller, parse_workflow(path, controller))
        self.store.collect("feed", SourceResult(events=(Event("feed", "waiting", "item"),)), 1)
        batch = self.store.batch(controller, 2)
        self.assertTrue(self.store.commit("role", batch, decide(app, batch)))
        self.assertEqual(self.store.discard(app.workflow, "feed", 3, "obsolete"), 0)
        self.assertEqual(self.store.discard(app.workflow, "feed", 3, "obsolete", include_unseen=True), 1)
