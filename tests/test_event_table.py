import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent_control import Controller, Event, Outcome, SourceResult
from agent_control.cli import replay
from agent_control.engine import decide
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow


class EventTableTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workflow = self.root / "workflow.md"
        self.table = self.root / "events.json"
        self.store = Store(self.root / "state.sqlite3")
        self.store.initialize()

    def application(self, entries, steps, *, queried=False, status=None):
        self.workflow.write_text(steps, encoding="utf-8")
        self.table.write_text(json.dumps(entries), encoding="utf-8")
        controller = Controller("role", event_table=self.table.name)
        if queried:
            controller.source("feed", lambda cursor, now: SourceResult(snapshot={}), status=status)
        return Application(self.root, controller, parse_workflow(self.workflow, controller))

    def check(self, app, now):
        batch = self.store.batch(app.controller, now)
        decision = decide(app, batch)
        self.assertTrue(self.store.commit(app.controller.role, batch, decision))
        return decision

    def test_application_status_controls_outcomes_and_leaving_the_list_does_not_end_work(self):
        def status(task, snapshot):
            row = snapshot.get("item", {})
            if task["key"] in row.get("finished", ()):
                return Outcome("done", "application confirmed completion")
            return Outcome(row.get("state", "pending"))

        app = self.application({"feed": {"work.ready": "@workflow.md#Work", "work.claimed": "@workflow.md#Work"}},
                               "## Work\n- id: work\n- needs: feed\n", queried=True, status=status)

        def observe(now, records):
            self.store.collect("feed", SourceResult(snapshot=records), now)
            return self.check(app, now)

        ready = {"event": "work.ready", "key": "first", "data": {"stage": "initial"}}
        first, = observe(0, {"item": ready}).notices
        ident = first["task"]
        self.assertEqual(observe(1, {}).tasks[ident]["state"], "active")
        self.store.collect("feed", None, 2, "unavailable")
        self.assertTrue(self.check(app, 2).tasks[ident]["blocked"])
        uncertain = observe(3, {"item": {"state": "unknown"}})
        self.assertTrue(uncertain.tasks[ident]["blocked"])
        held = observe(4, {"item": {"state": "hold"}})
        self.assertEqual(held.tasks[ident]["state"], "hold")
        claimed = observe(5, {"item": {**ready, "event": "work.claimed"}})
        self.assertEqual(claimed.tasks[ident]["state"], "active")
        self.assertEqual([notice["kind"] for notice in claimed.notices], ["resumed"])
        changed = observe(6, {"item": {**ready, "key": "second"}})
        self.assertEqual(changed.tasks[ident]["state"], "active")
        second, = changed.notices
        finished = observe(7, {"item": {"finished": ["first", "second"]}})
        self.assertEqual(finished.tasks[ident]["state"], "done")
        self.assertEqual(finished.tasks[second["task"]]["state"], "done")
        self.assertEqual(replay(app, self.store.history())["differences"], [])

    def test_invalid_application_status_keeps_work_and_explains_failure(self):
        def status(task, snapshot):
            failure = snapshot.get("failure", {}).get("data", {}).get("type")
            if failure == "invalid":
                return Outcome("unrecognized")
            if failure == "raised":
                raise RuntimeError("source status failed")
            if failure is None:
                return Outcome()

        app = self.application({"feed": {"work.ready": "@workflow.md#Work"}},
                               "## Work\n- id: work\n- needs: feed\n", queried=True, status=status)
        self.store.collect("feed", SourceResult(snapshot={"item": {"event": "work.ready"}}), 0)
        first, = self.check(app, 0).notices
        for now, failure, error in ((1, "missing", "must return Outcome"),
                                    (2, "invalid", "must return Outcome"), (3, "raised", "source status failed")):
            with self.subTest(failure=failure):
                self.store.collect("feed", SourceResult(snapshot={"failure": {"data": {"type": failure}}}), now)
                result = self.check(app, now)
                self.assertEqual(result.tasks[first["task"]]["state"], "active")
                self.assertTrue(result.tasks[first["task"]]["blocked"])
                self.assertIn(error, result.reasons["work"])

    def test_push_mapping_tracks_completion_with_the_same_key_and_can_be_remapped(self):
        entries = {"feed": {"work.ready": {"step": "@workflow.md#Work", "done": "work.done"},
                            "other.ready": {"step": "@workflow.md#Other", "done": "other.done"}}}
        steps = "## Work\n- id: work\n- needs: feed\n\n## Other\n- id: other\n- needs: feed\n"
        app = self.application(entries, steps)
        self.assertTrue(self.store.receive(Event("feed", "one", "work.ready", {"key": "first"})))
        self.assertFalse(self.store.receive(Event("feed", "one", "work.ready", {"key": "first"})))
        first, = self.check(app, 0).notices
        self.store.receive(Event("feed", "two", "work.done", {"key": "elsewhere"}))
        self.assertEqual(self.check(app, 1).tasks[first["task"]]["state"], "active")
        self.store.receive(Event("feed", "three", "work.done", {"key": "first"}))
        self.assertEqual(self.check(app, 2).tasks[first["task"]]["state"], "done")
        entries["feed"]["work.ready"]["step"] = "@workflow.md#Other"
        entries["feed"]["other.ready"]["step"] = "@workflow.md#Work"
        edited = self.application(entries, steps)
        self.store.receive(Event("feed", "four", "work.ready", {"key": "second"}))
        changed = self.check(edited, 3)
        second, = changed.notices
        self.assertEqual(changed.tasks[second["task"]]["step"], "other")

    def test_invalid_push_events_do_not_block_later_starts_or_completions(self):
        app = self.application({"feed": {"work.ready": {"step": "@workflow.md#Work", "done": "work.done"}}},
                               "## Work\n- id: work\n- needs: feed\n")
        self.store.receive(Event("feed", "earlier", "work.ready", {"key": "earlier"}))
        earlier, = self.check(app, 0).notices
        for ident, kind, data in (
            ("missing-key", "work.ready", {}),
            ("long-message", "work.ready", {"key": "bad", "message": {"note": "x" * 501}}),
            ("wrong-done", "work.done", {"key": "later", "message": []}),
            ("start-later", "work.ready", {"key": "later"}),
            ("finish-earlier", "work.done", {"key": "earlier"}),
        ):
            self.store.receive(Event("feed", ident, kind, data))

        decision = self.check(app, 1)
        started, = decision.notices
        self.assertEqual(decision.tasks[started["task"]]["key"], "later")
        self.assertEqual(decision.tasks[earlier["task"]]["state"], "done")
        self.assertEqual(decision.tasks[started["task"]]["state"], "active")
        reasons = self.store.history(latest=True)[0][1]["reasons"]["work"]
        self.assertIn("feed/missing-key", reasons)
        self.assertIn("data.key", reasons)
        self.assertIn("feed/long-message", reasons)
        self.assertIn("500 characters", reasons)
        self.assertIn("feed/wrong-done", reasons)
        self.assertIn("JSON object", reasons)
        self.assertEqual(self.store.batch(app.controller, 2)["events"], [])
        self.store.receive(Event("feed", "finish-later", "work.done", {"key": "later"}))
        self.assertEqual(self.check(app, 2).tasks[started["task"]]["state"], "done")
        self.assertEqual(replay(app, self.store.history())["differences"], [])

    def test_latest_start_data_wins_regardless_of_check_boundaries(self):
        app = self.application({"feed": {"work.ready": {"step": "@workflow.md#Work", "done": "work.done"}}},
                               "## Work\n- id: work\n- needs: feed\n")
        for split in (False, True):
            with self.subTest(split=split):
                self.store = Store(self.root / f"split-{split}.sqlite3")
                self.store.initialize()
                self.store.receive(Event("feed", "first", "work.ready", {"key": "same", "data": "first"}))
                initial = self.check(app, 0).notices if split else []
                self.store.receive(Event("feed", "second", "work.ready",
                                         {"key": "same", "data": "second", "message": {"current": "second"}}))
                decision = self.check(app, 1)
                self.assertEqual(len(initial) + len(decision.notices), 1)
                task, = decision.tasks.values()
                self.assertEqual(task["data"], {"data": "second"})
                self.assertEqual(task["message"], {"current": "second"})
                self.store.receive(Event("feed", "done", "work.done", {"key": "same"}))
                self.assertEqual(self.check(app, 2).tasks[task["id"]]["state"], "done")
                self.store.receive(Event("feed", "again", "work.ready", {"key": "same"}))
                repeated = self.check(app, 3)
                self.assertEqual(repeated.notices, [])
                self.assertIn("0 eligible", repeated.reasons["work"])
                self.assertIn("'same'", repeated.reasons["work"])
                self.assertIn("done", repeated.reasons["work"])

    def test_repeated_table_keys_are_reported_with_their_entry(self):
        self.workflow.write_text("## Work\n- id: work\n- needs: feed\n", encoding="utf-8")
        start = '{"step":"@workflow.md#Work","done":"work.done"}'
        for contents, reason in (
            (f'{{"feed":{{"work.ready":{start}}},"feed":{{"work.ready":{start}}}}}',
             r"events\.json: feed: duplicate.*feed"),
            (f'{{"feed":{{"work.ready":{start},"work.ready":{start}}}}}',
             r"events\.json: feed\.work\.ready: duplicate.*work\.ready"),
        ):
            with self.subTest(reason=reason):
                self.table.write_text(contents, encoding="utf-8")
                controller = Controller("role", event_table=self.table.name)
                with self.assertRaisesRegex(ValueError, reason):
                    parse_workflow(self.workflow, controller)

    def test_invalid_table_reports_the_file_entry_and_similar_name(self):
        step = "## Work\n- id: work\n- needs: feed\n"
        entries = {"feed": {"work.ready": "@workflow.md#Wrok"}}
        with self.assertRaisesRegex(ValueError, r"events\.json: feed\.work\.ready:.*Wrok.*Work"):
            self.application(entries, step, queried=True)
        entries["feed"]["work.ready"] = "@workflwo.md#Work"
        with self.assertRaisesRegex(ValueError, r"events\.json: feed\.work\.ready:.*workflwo.md.*workflow.md"):
            self.application(entries, step, queried=True)
        entries["feed"]["work.ready"] = "@workflow.md#Work"
        with self.assertRaisesRegex(ValueError, r"events\.json: feed\.work\.ready:.*source.*registered"):
            self.application(entries, step)
        with self.assertRaisesRegex(ValueError, r"events\.json: feed\.work\.ready:.*status callback"):
            self.application(entries, step, queried=True)
        with self.assertRaisesRegex(ValueError, r"workflow\.md:1:.*entry or condition"):
            self.application({}, step, queried=True)
        with self.assertRaisesRegex(ValueError, r"events\.json: feeb\.work\.ready:.*feeb.*feed"):
            self.application({"feeb": {"work.ready": {"step": "@workflow.md#Work", "done": "work.done"}}}, step)

    def test_invalid_json_and_callback_overlap_fail_at_load(self):
        self.workflow.write_text("## Work\n- id: work\n- needs: feed\n- condition: request\n", encoding="utf-8")
        controller = Controller("role", event_table=self.table.name)
        controller.source("feed", lambda cursor, now: SourceResult(snapshot={}), status=lambda task, snapshot: Outcome())

        @controller.condition
        def request(ctx):
            return []

        self.table.write_text('{"feed":', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"events\.json:1:\d+: invalid JSON"):
            parse_workflow(self.workflow, controller)
        self.table.write_text('{"feed":{"work.ready":"@workflow.md#Work"}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"events\.json: feed\.work\.ready:.*also has a condition"):
            parse_workflow(self.workflow, controller)


if __name__ == "__main__":
    unittest.main()
