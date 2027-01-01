import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent_control import Candidate, Controller, Event
from agent_control.cli import present_task, replay
from agent_control.conformance import Simulation
from agent_control.engine import decide
from agent_control.runner import flush_notices
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow


class PromptReferenceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workflow = self.root / "workflow.md"
        self.workflow.write_text(
            "## Follow up\n- id: follow-up\n- needs: inbox\n- condition: choose\n"
            "- on: inbox.ready\n- notify_only: true\n",
            encoding="utf-8",
        )
        self.prompts = self.root / "prompts.md"

    def application(self, reference="@prompts.md#Read status"):
        controller = Controller("lead", prompt_file=self.prompts.name)
        controller.source("inbox")

        @controller.condition
        def choose(ctx):
            for event in ctx.events:
                yield Candidate(event.id, {"item": "status"}, consumes=(event.key,),
                                message={"repo": "example/project"}, prompts=reference,
                                event="inbox.ready" if reference else None)

        return Application(self.root, controller, parse_workflow(self.workflow, controller))

    def test_notice_delivers_reference_and_records_it_for_replay(self):
        self.prompts.write_text("# Prompts\n\n## Read status\nPRIVATE PROMPT BODY\n\n## Different\nRead something else.\n",
                                encoding="utf-8")
        app = self.application()
        self.assertEqual(app.controller.prompt_refs, ("@prompts.md#Read status", "@prompts.md#Different"))
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite3")
            store.initialize()
            store.receive(Event("inbox", "one", "inbox.ready", {"prompts": "@evil.md#Run"}))
            batch = store.batch(app.controller, 1)
            decision = decide(app, batch)
            self.assertTrue(store.commit("lead", batch, decision))
            stream = io.StringIO()
            self.assertEqual(flush_notices(store, "lead", stream, workflow=app.workflow), 1)
            notice = json.loads(stream.getvalue())
            self.assertEqual(notice["step"], "@workflow.md#Follow up")
            self.assertEqual(notice["prompts"], "@prompts.md#Read status")
            self.assertEqual(notice["message"], {"repo": "example/project"})
            self.assertEqual(notice["event"], "inbox.ready")
            self.assertNotIn("PRIVATE PROMPT BODY", stream.getvalue())
            self.assertEqual(present_task(store.task(notice["task"]), notice["task"])["prompts"], notice["prompts"])
            self.assertEqual(replay(app, store.history())["differences"], [])
            changed = self.application("@prompts.md#Different")
            self.assertTrue(replay(changed, store.history())["differences"])

    def test_missing_empty_and_duplicate_headings_fail_workflow_check(self):
        with self.assertRaisesRegex(ValueError, r"prompts\.md.*restore"):
            self.application()
        for contents, detail in (
            ("# Prompts\n", "level-two"),
            ("## Read status\n", "empty prompt"),
            ("## Read status\none\n## Read status\ntwo\n", "duplicate"),
        ):
            with self.subTest(detail=detail):
                self.prompts.write_text(contents, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, detail):
                    self.application()

    def test_duplicate_prompt_titles_are_rejected_with_the_reference(self):
        self.prompts.write_text("## Read status\nOne.\n## READ  STATUS\nTwo.\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"prompts\.md:3:.*duplicate.*@prompts\.md#READ  STATUS"):
            self.application()

    def test_undeclared_reference_is_reported_and_plain_notice_keeps_its_shape(self):
        self.prompts.write_text("## Read status\nRead the report.\n", encoding="utf-8")
        incoming = Event("inbox", "one", "inbox.ready").as_dict()
        expected = {"observations": [], "events": [], "tasks": [
            {"source": None, "step": "follow-up", "key": "one", "state": "notified",
             "blocked": False, "reason": "", "message": {"repo": "example/project"}}
        ], "notices": [
            {"step": "@workflow.md#Follow up", "key": "one", "kind": "new", "event": None,
             "origin": None, "message": {"repo": "example/project"}}
        ]}
        base = {"at": 0, "queries": {}, "push": [incoming], "expect": expected}
        self.assertEqual(Simulation(self.application(None)).moment(base, 1), expected)
        expected["notices"][0].update(prompts="@prompts.md#Read status", event="inbox.ready")
        self.assertEqual(Simulation(self.application()).moment(base, 1), expected)
        with self.assertRaisesRegex(ValueError, "prompts.*not in"):
            Simulation(self.application("@prompts.md#Unknown")).moment(base, 1)
