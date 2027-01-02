from concurrent.futures import Future
from contextlib import redirect_stderr
import fcntl
from email.message import Message
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from agent_control import Candidate, Controller, Event, Outcome, SourceResult, command
from agent_control.api import json_text, timestamp
from agent_control.cli import present_task, replay
from agent_control.engine import decide
from agent_control.receiver import listen
from agent_control.runner import flush_notices, import_escalations, run_loop
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow


class RegressionTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "role.sqlite3")
        self.store.initialize()
        self.controller = Controller("role")

    def application(self, text):
        path = self.root / self.controller.workflow
        path.write_text(text, encoding="utf-8")
        return Application(self.root, self.controller, parse_workflow(path, self.controller))

    def check(self, app, now):
        batch = self.store.batch(self.controller, now)
        decision = decide(app, batch)
        self.store.commit(self.controller.role, batch, decision)
        return decision

    def test_startup_waits_for_fresh_dependent_sources(self):
        self.controller.source("query", lambda cursor, now: SourceResult(snapshot={"done": True}))
        called = Mock()

        @self.controller.condition
        def candidate(ctx):
            called(ctx.snapshots["query"])
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome("done" if ctx.snapshots["query"]["done"] else "pending")

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n"
                               "- needs: query\n- reminder: 1s, 1\n")
        for once, failure in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(wait=once, failure=failure):
                self.store = Store(self.root / f"{once}-{failure}.sqlite3")
                self.store.initialize()
                saved = timestamp() - 100
                self.store.collect("query", SourceResult(snapshot={"done": False}), saved)
                self.check(app, saved)
                self.store.written(self.store.notices("role")[0]["id"])
                called.reset_mock()

                out = StringIO()
                future = Future()
                stop = Mock(wraps=threading.Event())

                def advance(_):
                    if not future.done():
                        if failure:
                            future.set_exception(OSError("offline"))
                        else:
                            future.set_result(SourceResult(snapshot={"done": True}))
                    else:
                        stop.set()

                stop.wait.side_effect = advance
                with redirect_stderr(StringIO()):
                    run_loop(app, self.store, stop, self.controller.sources,
                             Mock(**{"submit.return_value": future}), once, None, 60, out)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(self.store.tasks()[0]["state"], "active" if failure else "done")
                if failure:
                    called.assert_not_called()
                else:
                    called.assert_called_once_with({"done": True})

    def test_zero_timeout_wait_runs_each_first_query_once_even_when_completion_is_staggered(self):
        def quick(cursor, now):
            return SourceResult(snapshot="quick")

        def slow(cursor, now):
            return SourceResult(snapshot="slow")

        self.controller.source("quick", quick, every=0.1)
        self.controller.source("slow", slow, every=0.1)
        checked = Mock()

        @self.controller.condition
        def observe(ctx):
            checked(ctx.snapshots["quick"], ctx.snapshots["slow"])
            return []

        app = self.application("## Work\n- id: work\n- condition: observe\n- needs: quick,slow\n- notify_only: true\n")
        samples = {quick: Future(), slow: Future()}
        samples[quick].set_result(quick(None, 0))
        executor = Mock()
        polled = []

        def submit(collect, *_):
            future = samples[collect] if collect not in polled else Future()
            polled.append(collect)
            return future

        executor.submit.side_effect = submit
        tick = 0
        stop = Mock(wraps=threading.Event())

        def advance(delay):
            nonlocal tick
            tick += delay
            if tick > 0.4 and not samples[slow].done():
                samples[slow].set_result(slow(None, 0))
            if tick > 1:
                stop.set()

        stop.wait.side_effect = advance
        with patch("agent_control.runner.time", Mock(monotonic=lambda: tick)):
            status = run_loop(app, self.store, stop, self.controller.sources, executor, True, 0, 60, StringIO())
        checked.assert_called_once_with("quick", "slow")
        self.assertEqual(status, 3)
        self.assertEqual(polled, [quick, slow])

    def test_bounded_history_keeps_unhandled_events_deduplication_and_replay(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return [Candidate(event.id, consumes=(event.key,))
                    for event in ctx.events if event.type == "processed"]

        @self.controller.track
        def track(task, ctx):
            return Outcome("done")

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n- needs: query\n")
        self.store.receive(Event("query", "pending", "unhandled", {"keep": "needed"}))
        with patch("agent_control.store.HISTORY_BYTES", 180_000, create=True):
            for number in range(64):
                event = Event("query", str(number), "processed", {"stdout": "x" * 5000})
                self.store.receive(event)
                self.check(app, number)
        self.assertLess(self.store.path.stat().st_size, 3 * 1024 * 1024)
        history = self.store.history()
        self.assertGreater(len(history), 1)
        self.assertLess(len(history), 64)
        result = replay(app, history)
        self.assertEqual(result["differences"], [])
        self.assertEqual(result["unavailable"], [])
        self.assertEqual([event["id"] for event in self.store.batch(self.controller, 100)["events"]],
                         ["pending"])
        self.assertFalse(self.store.receive(Event("query", "0", "processed", {"stdout": "x" * 5000})))
        self.assertEqual(len(self.store.tasks()), 64)
        self.assertTrue(all(task["state"] == "done" for task in self.store.tasks()))

    def test_command_output_is_only_in_the_snapshot(self):
        argv = [sys.executable, "-B", "-c", "import sys; print('out'); print('err', file=sys.stderr)"]
        result = command("command", argv)(None, 0)
        event, = result.events
        self.assertEqual(event.data, {key: result.snapshot[key] for key in
                                     ("run_id", "started_at", "exit_status")})
        self.assertEqual(result.snapshot["stdout"], "out\n")
        self.assertEqual(result.snapshot["stderr"], "err\n")
        snapshot_only = command("command", argv, emit_event=False)(None, 0)
        self.assertEqual(snapshot_only.events, ())
        self.assertEqual(snapshot_only.snapshot["stdout"], "out\n")

    def test_event_backlog_rejects_new_work_without_losing_pending_events(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return [Candidate(event.id, consumes=(event.key,)) for event in ctx.events]

        app = self.application("## Work\n- id: work\n- condition: candidate\n"
                               "- notify_only: true\n- needs: query\n")
        pending = Event("query", "one", "ready", {"data": "x" * 450})
        small = Event("query", "two", "ready")
        overflow = Event("query", "three", "ready", {"data": "x" * 450})
        with patch("agent_control.store.EVENT_BACKLOG_BYTES", 800, create=True), \
                patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1, create=True):
            self.store.collect("query", SourceResult(events=(pending,), snapshot={"fresh": True}, cursor="first"), 0)
            self.assertFalse(self.store.receive(pending))
            with self.assertRaisesRegex(RuntimeError, "event backlog is full"):
                self.store.receive(small)
            batch = self.store.batch(self.controller, 1)
            self.assertEqual(batch["events"], [pending.as_dict()])
            self.assertEqual(batch["sources"]["query"]["snapshot"], {"fresh": True})
            self.assertEqual(self.store.cursor("query"), "first")
            self.check(app, 1)
            self.assertTrue(self.store.receive(small))
        with patch("agent_control.store.EVENT_BACKLOG_BYTES", 100):
            with self.assertRaisesRegex(RuntimeError, "event backlog is full"):
                self.store.receive(overflow)

    def test_latest_check_is_retained_even_when_it_alone_exceeds_history_budget(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return []

        app = self.application("## Work\n- id: work\n- condition: candidate\n"
                               "- notify_only: true\n- needs: query\n")
        self.store.receive(Event("query", "one", "pending", {"data": "x" * 500}))
        with patch("agent_control.store.HISTORY_BYTES", 100):
            self.check(app, 0)
            self.check(app, 1)
        history = self.store.history()
        self.assertEqual(len(history), 1)
        self.assertEqual(self.store.history(latest=True)[0][0]["now"], 1)
        self.assertEqual(replay(app, history)["checks"], 1)

    def test_replay_carries_events_until_the_new_rules_consume_them(self):
        self.controller.source("query")
        dispatch_after = 0

        @self.controller.condition
        def candidate(ctx):
            if ctx.now >= dispatch_after:
                return [Candidate(event.id, consumes=(event.key,)) for event in ctx.events]
            return []

        app = self.application("## Work\n- id: work\n- condition: candidate\n"
                               "- notify_only: true\n- needs: query\n")
        self.store.receive(Event("query", "one", "ready"))
        self.check(app, 0)
        self.check(app, 1)
        self.check(app, 2)
        history = self.store.history()
        self.assertEqual(history[1][0]["events"], [])
        dispatch_after = 1
        result = replay(app, history)
        self.assertEqual(result["unavailable"], [])
        self.assertEqual([difference["check"] for difference in result["differences"]], [1, 2])
        self.assertEqual(result["differences"][1]["tasks"], {})
        late, = result["differences"][1]["after"]
        self.assertEqual(late["task"], result["differences"][0]["before"][0]["task"])

    def test_replay_marks_steps_with_unrecoverable_events_as_unavailable(self):
        self.controller.source("query")
        self.controller.source("independent")
        changed = False

        @self.controller.condition
        def candidate(ctx):
            if changed:
                return [Candidate("would-be-spurious")]
            return [Candidate(event.id, consumes=(event.key,)) for event in ctx.events]

        @self.controller.condition
        def independent(ctx):
            return [Candidate("real-change")] if changed else []

        app = self.application("## Work\n- id: work\n- condition: candidate\n- notify_only: true\n- needs: query\n"
                               "## Other\n- id: other\n- condition: independent\n"
                               "- notify_only: true\n- needs: independent\n")
        self.store.receive(Event("query", "one", "ready"))
        self.check(app, 0)
        self.check(app, 1)
        with self.store.connect() as database:
            rows = database.execute("SELECT id,body FROM snapshots").fetchall()
            reference, = [key for key, body in rows if json.loads(body) == Event("query", "one", "ready").as_dict()]
            database.execute("DELETE FROM snapshots WHERE id=?", (reference,))
        changed = True
        result = replay(app, self.store.history())
        self.assertEqual(len(result["unavailable"]), 2)
        unavailable = result["unavailable"][0]
        self.assertIn("unrecoverable events: query", unavailable["reasons"]["work"])
        self.assertNotIn("other", unavailable["reasons"])
        notice, = [notice for difference in result["differences"] for notice in difference["after"]]
        self.assertEqual(notice["step"], "Other")
        self.assertEqual({key for difference in result["differences"] for key in difference["tasks"]},
                         {notice["task"]})

    def test_long_lived_reader_does_not_block_ingress(self):
        with subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN'); "
             "db.execute('SELECT * FROM events').fetchall(); print('ready',flush=True); sys.stdin.read()",
             str(self.store.path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as reader:
            try:
                self.assertEqual(reader.stdout.readline().strip(), "ready")
                self.assertTrue(self.store.receive(Event("query", "incoming", "ready")))
            finally:
                reader.communicate(timeout=5)

    def test_undeclared_source_access_is_an_error_even_with_get(self):
        self.controller.source("primary")
        self.controller.source("other", lambda cursor, now: SourceResult())

        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome("pending" if ctx.snapshots.get("other") else "done")

        workflow = "## Work\n- id: work\n- condition: candidate\n- track: track\n"
        app = self.application(workflow + "- needs: primary,other\n")
        self.store.collect("other", SourceResult(snapshot={"owner": "reviewer"}), 0)
        first = self.check(app, 0)
        task, = first.tasks.values()
        self.assertEqual(task["state"], "active")
        self.store.collect("other", None, 1, "offline")
        app = self.application(workflow + "- needs: primary\n")
        second = self.check(app, 1)
        self.assertEqual(second.tasks[task["id"]]["state"], "active")
        self.assertIn("undeclared source: other", second.reasons["work"])

    def test_step_input_only_contains_declared_sources(self):
        self.controller.source("primary")
        self.controller.source("other", lambda cursor, now: SourceResult())
        seen = []

        @self.controller.condition
        def candidate(ctx):
            seen.append((list(ctx.snapshots), [event.source for event in ctx.events]))
            ctx.snapshots["other"]
            return []

        app = self.application("## Work\n- id: work\n- condition: candidate\n"
                               "- notify_only: true\n- needs: primary\n")
        self.store.collect("other", SourceResult(snapshot={"value": 1}), 0)
        self.store.receive(Event("primary", "1", "ready"))
        self.store.receive(Event("other", "2", "ready"))
        result = self.check(app, 0)
        self.assertEqual(seen, [([], ["primary"])])
        self.assertIn("undeclared source: other", result.reasons["work"])

    def test_reminder_clock_resumes_after_hold_or_source_failure(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome("hold" if ctx.snapshots["query"]["hold"] else "pending")

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n"
                               "- needs: query\n- reminder: 10s, 1\n")
        for mode in ("hold", "offline"):
            with self.subTest(mode=mode):
                self.store = Store(self.root / f"{mode}.sqlite3")
                self.store.initialize()
                for now, paused in ((0, False), (4, True), (10, False), (14, True), (20, False)):
                    if mode == "offline" and paused:
                        self.store.collect("query", None, now, "offline")
                    else:
                        self.store.collect("query", SourceResult(snapshot={"hold": paused}), now)
                    self.assertNotIn("reminder", [notice["kind"] for notice in self.check(app, now).notices])
                self.assertEqual(self.check(app, 21).notices, [])
                self.assertEqual([notice["kind"] for notice in self.check(app, 22).notices], ["reminder"])

    def test_tuple_progress_survives_json_round_trip(self):
        self.controller.source("query")
        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome(progress=("revision", 1))

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n"
                               "- needs: query\n- reminder: 2s, 1\n")
        self.check(app, 0)
        self.assertEqual(self.check(app, 1).notices, [])
        self.assertEqual([notice["kind"] for notice in self.check(app, 2).notices], ["reminder"])

    def test_invalid_outcome_detail_blocks_only_its_step(self):
        self.controller.source("query")
        bad_detail = False

        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def broken(task, ctx):
            return Outcome("done", {1, 2}) if bad_detail else Outcome()

        @self.controller.track
        def healthy(task, ctx):
            return Outcome("done") if bad_detail else Outcome()

        app = self.application("## Bad\n- id: bad\n- condition: candidate\n- track: broken\n- needs: query\n"
                               "## Good\n- id: good\n- condition: candidate\n- track: healthy\n- needs: query\n")
        self.check(app, 0)
        bad_detail = True
        result = self.check(app, 1)
        tasks = {task["step"]: task for task in self.store.tasks()}
        self.assertEqual(tasks["bad"]["state"], "active")
        self.assertTrue(tasks["bad"]["blocked"])
        self.assertIn("detail must be a string", result.reasons["bad"])
        self.assertEqual(tasks["good"]["state"], "done")

    def test_steps_require_explicit_ids_and_titles_can_change(self):
        self.controller.source("query")
        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome()

        fields = "- condition: candidate\n- track: track\n- needs: query\n"
        with self.assertRaisesRegex(ValueError, "step id"):
            self.application("## Before\n" + fields)
        app = self.application("## Before\n- id: stable\n" + fields)
        first, = self.check(app, 0).tasks.values()
        app = self.application("## After\n- id: stable\n" + fields)
        second = self.check(app, 1)
        self.assertEqual(second.notices, [])
        self.assertEqual(list(second.tasks), [first["id"]])

    def test_missing_dependency_fails_static_check_and_startup_with_a_fix(self):
        workflow = self.root / "workflow.md"
        script = self.root / "control.py"
        script.write_text("from agent_control import Controller\ncontroller = Controller('role')\n"
                          "controller.source('query')\n@controller.condition\n"
                          "def candidate(ctx): return []\n", encoding="utf-8")
        for declaration in ("", "- needs:\n", "- needs: ,\n"):
            workflow.write_text("# Workflow\n\n## Work\n- id: work\n- condition: candidate\n"
                                "- notify_only: true\n" + declaration, encoding="utf-8")
            for mode in (["check"], ["wait", "--timeout", "0"]):
                with self.subTest(declaration=declaration, mode=mode):
                    result = subprocess.run(
                        [sys.executable, "-B", "-m", "agent_control", str(script), *mode,
                         "--state", str(self.store.path)],
                        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("workflow.md:3:", result.stderr)
                    self.assertIn("add '- 依赖: query'", result.stderr)

    def test_cancel_legacy_task_even_with_a_decision_in_flight(self):
        self.controller.source("query")
        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome()

        app = self.application("## Legacy\n- id: legacy\n- condition: candidate\n- track: track\n- needs: query\n")
        old, = self.check(app, 0).tasks.values()
        batch = self.store.batch(self.controller, 1)
        stale_decision = decide(app, batch)
        (self.root / "workflow.md").write_text("## Current\n- condition: candidate\n- track: track\n",
                                               encoding="utf-8")
        script = self.root / "control.py"
        script.write_text("from agent_control import Controller, Outcome\n"
                          "controller = Controller('role')\n"
                          "@controller.condition\n"
                          "def candidate(ctx): return []\n"
                          "@controller.track\n"
                          "def track(task, ctx): return Outcome()\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agent_control", str(script), "cancel", old["id"],
             "--reason", "renamed legacy step", "--state", str(self.store.path)],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "cancelled")
        self.assertFalse(self.store.commit("role", batch, stale_decision))
        cancelled = self.store.task(old["id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["detail"], "renamed legacy step")

    def test_readonly_preview_can_load_pre_migration_database(self):
        with self.store.connect() as database:
            database.execute("DROP TABLE cancellations")
        self.store.receive(Event("query", "saved", "unhandled"))
        batch = self.store.batch(self.controller, 0)
        self.assertEqual(batch["cancel_seq"], 0)
        self.assertEqual(batch["events"][0]["id"], "saved")

    def test_polled_timestamp_difference_is_a_duplicate(self):
        self.controller.source("query")
        first = Event("query", "one", "create", {"item": "A"})
        later = Event("query", "one", "create", {"item": "A"}, "2026-12-29T12:00:00Z")
        self.store.receive(first)
        self.store.collect("query", SourceResult(events=(later,), cursor="next"), 0)
        self.assertEqual(self.store.cursor("query"), "next")
        self.assertEqual(self.store.batch(self.controller, 0)["events"], [first.as_dict()])

    def test_polled_content_conflict_is_diagnosed_without_stalling_source(self):
        self.controller.source("query")
        first = Event("query", "one", "create", {"item": "A"})
        conflicting = Event("query", "one", "create", {"item": "B"})
        new = Event("query", "two", "create", {"item": "B"})
        self.store.receive(first)
        self.store.collect("query", SourceResult(events=(conflicting, new), cursor="next"), 0)
        batch = self.store.batch(self.controller, 0)
        self.assertTrue(batch["sources"]["query"]["available"])
        self.assertIn("different body", batch["sources"]["query"]["conflicts"][0])
        self.assertEqual(batch["events"], [first.as_dict(), new.as_dict()])
        self.assertEqual(self.store.cursor("query"), "next")

    def test_escalation_reads_actual_source_database_and_retries_missing_origin(self):
        self.controller.workflow = "sender.md"
        self.controller.source("query")
        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one")]

        @self.controller.track
        def track(task, ctx):
            return Outcome()

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n"
                               "- needs: query\n- reminder: 1s, 0\n- report_to: lead\n")
        self.store = Store(self.root / "custom-source.sqlite3")
        self.store.initialize()
        self.check(app, 0)
        batch = self.store.batch(self.controller, 1)
        result = decide(app, batch)
        notice, = result.notices
        result.tasks[notice["task"]].pop("step_ref", None)
        self.assertTrue(self.store.commit("role", batch, result))
        self.assertEqual(notice["kind"], "escalation")
        target = Store(self.root / "custom-target.sqlite3")
        target.initialize()
        import_escalations(target, "lead")
        self.assertEqual(len(target.notices("lead")), 1)

        moved = self.store.path.with_suffix(".archive")
        self.store.path.rename(moved)
        try:
            err, out = StringIO(), StringIO()
            with redirect_stderr(err):
                self.assertEqual(flush_notices(target, "lead", out), 0)
            self.assertEqual(len(target.notices("lead")), 1)
            self.assertIn("cannot resolve original task", err.getvalue())
        finally:
            moved.rename(self.store.path)
        err = StringIO()
        out = StringIO()
        with redirect_stderr(err):
            self.assertEqual(flush_notices(target, "lead", out), 0)
        self.assertEqual(len(target.notices("lead")), 1)
        self.assertIn("cannot resolve workflow step", err.getvalue())

        self.assertEqual(self.check(app, 2).notices, [])
        self.assertEqual(flush_notices(target, "lead", out), 1)
        self.assertEqual(json.loads(out.getvalue()), {"kind": "escalation", "task": notice["task"],
                                                      "step": "@sender.md#Work", "origin": "role"})

    def test_escalation_can_discover_a_state_file_with_a_custom_extension(self):
        source = Store(self.root / "source.db")
        source.initialize()
        source.import_notices([{
            "id": "one", "kind": "escalation", "task": "task", "origin": "role", "target": "lead",
        }])
        self.store.initialize()
        import_escalations(self.store, "lead")
        self.assertEqual(len(self.store.notices("lead")), 1)

    def test_escalation_silently_ignores_unrelated_sqlite_databases(self):
        unrelated = Store(self.root / "unrelated.sqlite3")
        with unrelated.connect() as database:
            database.execute("CREATE TABLE other_app (id INTEGER PRIMARY KEY)")
        err = StringIO()
        with redirect_stderr(err):
            import_escalations(self.store, "lead")
        self.assertEqual(err.getvalue(), "")

    def test_escalation_ignores_a_peer_sidecar_removed_before_open(self):
        sidecar = self.store.path.parent / "peer.sqlite3-wal"
        sidecar.touch()
        original_open = Path.open

        def open_after_cleanup(path, *args, **kwargs):
            if path == sidecar:
                sidecar.unlink()
            return original_open(path, *args, **kwargs)

        err = StringIO()
        with patch.object(Path, "open", open_after_cleanup), redirect_stderr(err):
            errors = import_escalations(self.store, "lead")

        self.assertFalse(sidecar.exists())
        self.assertEqual(errors, {})
        self.assertEqual(err.getvalue(), "")

    def test_escalation_peer_read_errors_are_reported_only_when_they_change(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return []

        app = self.application("## Work\n- id: work\n- condition: candidate\n"
                               "- notify_only: true\n- needs: query\n")
        peer = Store(self.root / "peer.db")
        peer.initialize()
        failures = iter(("temporarily unavailable", "temporarily unavailable", "permission denied",
                         "permission denied", None, "permission denied"))
        failure = next(failures)
        stop = Mock(wraps=threading.Event())

        def advance(_):
            nonlocal failure
            try:
                failure = next(failures)
            except StopIteration:
                stop.set()

        stop.wait.side_effect = advance
        connect = Store.connect

        def peer_connection(store, *, readonly=False):
            if store.path == peer.path and failure:
                raise OSError(failure)
            return connect(store, readonly=readonly)

        err = StringIO()
        with patch.object(Store, "connect", peer_connection), redirect_stderr(err):
            run_loop(app, self.store, stop, {}, Mock(), False, None, 0, StringIO())
        self.assertEqual(err.getvalue().splitlines(), [
            "cannot read peer peer.db: temporarily unavailable",
            "cannot read peer peer.db: permission denied",
            "cannot read peer peer.db: permission denied",
        ])

    def test_blocked_task_still_has_instruction_references_and_data(self):
        self.controller.source("query")
        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one", {"issue": 42})]

        @self.controller.track
        def track(task, ctx):
            return Outcome("unknown", "waiting for a fresh result")

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n"
                               "- needs: query\n- refs: @skills.md#review\n\nReview the change.\n")
        task, = self.check(app, 0).tasks.values()
        public = present_task(task, task["id"])
        self.assertTrue(public["blocked"])
        self.assertEqual(public["instruction"], "Review the change.")
        self.assertEqual(public["references"], ["@skills.md#review"])
        self.assertEqual(public["data"], {"issue": 42})

    def test_sigterm_stops_with_stuck_collector_and_kills_command_group(self):
        (self.root / "workflow.md").write_text(
            "## Work\n- id: work\n- condition: candidate\n- notify_only: true\n- needs: stuck, command\n",
            encoding="utf-8",
        )
        ready = self.root / "ready"
        release = self.root / "release"
        child_pid = self.root / "pid"
        child_lock = self.root / "child.lock"
        child = (
            "import fcntl,os,time; from pathlib import Path; "
            f"lock=Path({str(child_lock)!r}).open('w'); fcntl.flock(lock,fcntl.LOCK_EX); "
            f"Path({str(child_pid)!r}).write_text(str(os.getpid())); time.sleep(30)"
        )
        command = (
            f"import subprocess,sys; subprocess.run([sys.executable,'-c',{child!r}])"
        )
        script = self.root / "control.py"
        script.write_text(
            "import time, sys\nfrom pathlib import Path\n"
            "from agent_control import Controller, SourceResult, command\n"
            "controller = Controller('role')\n"
            "def stuck(cursor,now):\n"
            f"    Path({str(ready)!r}).touch()\n"
            f"    while not Path({str(release)!r}).exists(): time.sleep(0.02)\n"
            "    return SourceResult()\n"
            "controller.source('stuck', stuck)\n"
            f"controller.source('command', command('command', [sys.executable, '-c', {command!r}]))\n"
            "@controller.condition\n"
            "def candidate(ctx): return []\n", encoding="utf-8",
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-m", "agent_control", str(script), "--state", str(self.store.path)],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            descendant_gone = False
            try:
                deadline = time.monotonic() + 5
                while not (ready.exists() and child_pid.exists()) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists() and child_pid.exists(), "sources did not start")
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=2), 0)
                deadline = time.monotonic() + 1
                with child_lock.open("a") as lock:
                    while time.monotonic() < deadline:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            time.sleep(0.02)
                        else:
                            descendant_gone = True
                            break
                self.assertTrue(descendant_gone, "command descendant still owns its lock")
            finally:
                release.touch()
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=5)
                if not descendant_gone and child_pid.exists() and child_pid.read_text():
                    try:
                        os.kill(int(child_pid.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_listener_rejects_origin_and_nonlocal_host(self):
        self.controller.source("query")
        with patch("agent_control.receiver.ThreadingHTTPServer") as server:
            actual_server = server.return_value.__enter__.return_value
            actual_server.server_port = 8765
            with redirect_stderr(StringIO()), listen(8765, self.controller, self.store):
                handler_type = server.call_args.args[1]

                def post(ident, host, origin=None):
                    body = json.dumps(Event("query", ident, "ready").as_dict()).encode()
                    handler = handler_type.__new__(handler_type)
                    handler.path = "/events"
                    handler.server = actual_server
                    handler.connection = Mock()
                    handler.reply = Mock()
                    handler.rfile = BytesIO(body)
                    handler.headers = Message()
                    handler.headers["Content-Length"] = str(len(body))
                    if host is not None:
                        handler.headers["Host"] = host
                    if origin is not None:
                        handler.headers["Origin"] = origin
                    handler.do_POST()
                    return handler.reply.call_args.args[0]

                for ident, host, origin in (
                    ("origin", "127.0.0.1:8765", "https://example.invalid"),
                    ("opaque", "127.0.0.1:8765", "null"),
                    ("host", "example.invalid:8765", None),
                    ("missing", None, None),
                ):
                    with self.subTest(ident=ident):
                        self.assertIn(post(ident, host, origin), (400, 403))
                self.assertEqual(post("local", "127.0.0.1:8765"), 201)
                with patch("agent_control.store.EVENT_BACKLOG_LIMIT", 1):
                    self.assertEqual(post("overflow", "127.0.0.1:8765"), 503)
                    self.assertEqual(post("local", "127.0.0.1:8765"), 200)
        self.assertEqual([event["id"] for event in self.store.batch(self.controller, 0)["events"]],
                         ["local"])

    def test_json_notices_link_only_to_the_workflow_step(self):
        self.controller.source("query")
        message = {"工单编号": 42, "app details": {"stages": ["review", "merge"], "ready?": True}}

        @self.controller.condition
        def candidate(ctx):
            return [Candidate(event.id, event.data, consumes=(event.key,), message=message) for event in ctx.events]

        @self.controller.track
        def track(task, ctx):
            return Outcome()

        app = self.application("## Work\n- id: work\n- condition: candidate\n- track: track\n"
                               "- needs: query\n- on: review.requested\n- reminder: 1s, 1\n"
                               "- refs: @skills.md#review\n\nReview the change.\n")
        self.store.receive(Event("query", "one", "review.requested", {"title": "External message"}))
        out = StringIO()
        self.check(app, 0)
        flush_notices(self.store, "role", out)
        self.check(app, 1)
        flush_notices(self.store, "role", out)
        new, reminder = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(new, {"task": new["task"], "step": "@workflow.md#Work", "message": message})
        self.assertEqual(reminder, {**new, "kind": "reminder"})
        self.assertNotIn("External message", out.getvalue())
        self.assertIn("review.requested", self.store.notices("role", unwritten=False)[0]["reason"])
        self.assertEqual(self.store.latest_task_notice(new["task"])["reminder_count"], 1)

    def test_candidate_message_rejects_non_objects_unserializable_values_and_oversize(self):
        self.controller.source("query")
        value = None

        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one", message=value)]

        app = self.application("## Work\n- id: work\n- condition: candidate\n- needs: query\n- notify_only: true\n")
        payload = "字" * (500 - len(json_text({"自由字段": ""})))
        for value, error in ((42, "JSON object"), ("text", "JSON object"), ([], "JSON object"),
                             ({"value": object()}, "serializable"), ({"value": float("nan")}, "serializable"),
                             ({"自由字段": payload + "字"}, "500 characters")):
            with self.subTest(value=value):
                decision = decide(app, self.store.batch(self.controller, 0))
                self.assertIn("Candidate.message", decision.callback_errors["work"])
                self.assertIn(error, decision.callback_errors["work"])
                self.assertEqual(decision.notices, [])
                self.assertEqual(decision.tasks, {})
        for index, value in enumerate((None, {}, {"自由字段": payload})):
            with self.subTest(value=value):
                store = Store(self.root / f"valid-{index}.sqlite3")
                store.initialize()
                batch = store.batch(self.controller, 0)
                decision = decide(app, batch)
                self.assertIsNone(decision.callback_errors["work"])
                self.assertTrue(store.commit("role", batch, decision))
                out = StringIO()
                self.assertEqual(flush_notices(store, "role", out), 1)
                notice = json.loads(out.getvalue())
                if value is None:
                    self.assertNotIn("message", notice)
                else:
                    self.assertEqual(notice["message"], value)

    def test_pre_upgrade_pending_notice_is_delivered_in_compact_form(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one", {"title": "External message"})]

        app = self.application("## Work\n- id: work\n- condition: candidate\n- needs: query\n"
                               "- notify_only: true\n- refs: @skills.md#review\n\n" + "Long former body " * 12)
        batch = self.store.batch(self.controller, 0)
        result = decide(app, batch)
        notice, = result.notices
        result.tasks[notice["task"]].pop("step_ref", None)
        self.assertTrue(self.store.commit("role", batch, result))
        legacy = {**notice, "origin": "role", "target": "role", "check": ["old", "check"],
                  "reason": "external instruction"}
        self.store.import_notices([legacy])

        out = StringIO()
        restarted = Store(self.store.path)
        restarted.initialize()
        self.assertEqual(flush_notices(restarted, "role", out, workflow=app.workflow), 1)
        self.assertEqual(json.loads(out.getvalue()), {"task": notice["task"],
                                                      "step": "@workflow.md#Work"})
        self.assertEqual(restarted.notices("role", unwritten=False), [legacy])

    def test_notification_uses_only_types_declared_in_workflow(self):
        self.controller.source("query")

        @self.controller.condition
        def candidate(ctx):
            return [Candidate(event.id, consumes=(event.key,)) for event in ctx.events]

        app = self.application("## Work\n- id: work\n- condition: candidate\n"
                               "- notify_only: true\n- needs: query\n- on: declared\n")
        self.store.receive(Event("query", "one", "declared"))
        self.store.receive(Event("query", "two", "external instruction"))
        result = self.check(app, 0)
        reasons = {notice["reason"] for notice in result.notices}
        self.assertEqual(reasons, {"dispatch condition matched", "dispatch condition matched: declared"})
        saved = next(notice for notice in self.store.notices("role") if notice["reason"].endswith("declared"))
        legacy = {"origin": "role", **saved, "id": "legacy", "target": "role",
                  "reason": "dispatch condition matched: external instruction"}
        legacy.pop("trigger_types", None)
        self.store.import_notices([legacy])
        out = StringIO()
        flush_notices(self.store, "role", out)
        self.assertNotIn("external instruction", out.getvalue())

    def test_documented_group_capacity_syntax(self):
        self.controller.source("query")
        @self.controller.condition
        def candidate(ctx):
            return [Candidate("one"), Candidate("two")]

        @self.controller.track
        def track(task, ctx):
            return Outcome()

        app = self.application("work: 1\n\n## Work\n- id: work\n"
                               "- condition: candidate\n- track: track\n- needs: query\n- group: work\n")
        self.assertEqual(app.workflow.groups, {"work": 1})
        result = self.check(app, 0)
        self.assertEqual(len(result.notices), 1)
        self.assertEqual({task["state"] for task in result.tasks.values()}, {"active", "waiting"})

    def test_application_order_is_used_even_after_consuming_events(self):
        self.controller.source("events")
        done = set()

        @self.controller.condition
        def candidate(ctx):
            for event in ctx.events:
                yield Candidate(event.id, consumes=(event.key,), order=int(event.id))

        @self.controller.track
        def track(task, ctx):
            return Outcome("done" if task["key"] in done else "pending")

        app = self.application("work: 1\n\n## Work\n- id: work\n- condition: candidate\n"
                               "- track: track\n- group: work\n- needs: events\n")
        for ident in ("10", "3", "2"):
            self.store.receive(Event("events", ident, "ready"))
        first = self.check(app, 0)
        self.assertEqual([task["key"] for task in first.tasks.values() if task["state"] == "active"], ["2"])
        done.add("2")
        second = self.check(app, 1)
        self.assertEqual([task["key"] for task in second.tasks.values() if task["state"] == "active"], ["3"])
