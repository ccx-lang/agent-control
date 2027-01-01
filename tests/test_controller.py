from io import StringIO
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_control import Candidate, Controller, Event, Outcome, SourceResult, command
from agent_control.engine import decide
from agent_control.receiver import receive
from agent_control.runner import flush_notices, public_notice
from agent_control.store import ConflictingEvent, Store
from agent_control.workflow import Application, load_application, parse_workflow


ROOT = Path(__file__).resolve().parents[1]


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "outside-project"
        self.state = self.project.parent / "state.sqlite3"
        self.exec("init", str(self.project))

    def exec(self, *args, payload=None, status=0, error=None, quiet=False):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agent_control", *args],
            cwd=self.project.parent,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            input=payload, text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        if error is not None:
            self.assertIn(error, result.stderr)
        if quiet:
            self.assertEqual(result.stderr, "")
        return [json.loads(line) for line in result.stdout.splitlines()]

    def control(self, *args, **kwargs):
        return self.exec(str(self.project / "control.py"), *args, "--state", str(self.state), **kwargs)

    def test_status_distinguishes_a_live_lock_from_a_leftover_file(self):
        stopped = {"state": str(self.state.resolve()), "running": False, "pid": None}
        lock = self.state.with_suffix(".lock")
        self.assertEqual(self.control("status"), [stopped])
        self.assertFalse(self.state.exists())
        self.assertFalse(lock.exists())
        with Store(self.state).claim():
            self.assertEqual(self.control("status"), [{**stopped, "running": True, "pid": os.getpid()}])
            self.control("wait", "--timeout", "0", status=2, error="controller is already running")
        self.assertTrue(lock.is_file())
        self.assertEqual(self.control("status"), [stopped])

    def test_watch_announcement_identifies_the_process_holding_the_state_lock(self):
        with Store(self.state).claim():
            self.assertEqual(self.control("watch", "--announce-ready", status=2,
                                          error="controller is already running"), [])
        command = [sys.executable, "-B", "-m", "agent_control", str(self.project / "control.py"),
                   "watch", "--announce-ready", "--state", str(self.state)]
        listener = subprocess.Popen(command, cwd=self.project.parent, text=True,
                                    env={**os.environ, "PYTHONPATH": str(ROOT)},
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            readable, _, _ = select.select([listener.stdout], [], [], 5)
            self.assertTrue(readable, "watch did not announce that it started")
            line = listener.stdout.readline()
            self.assertTrue(line, "watch exited before announcing that it started")
            self.assertEqual(json.loads(line), {"kind": "listener_ready", "pid": listener.pid})
            self.assertEqual(self.control("status"), [
                {"state": str(self.state.resolve()), "running": True, "pid": listener.pid},
            ])
            self.assertEqual(self.control("pending"), [[]])
        finally:
            listener.terminate()
            listener.communicate(timeout=5)

    def test_listener_announcement_flag_is_only_for_watch(self):
        self.assertEqual(self.control("wait", "--timeout", "0", "--announce-ready", status=2,
                                      error="--announce-ready is used with watch"), [])

    def test_check_accepts_long_and_empty_workflow_bodies_without_warning(self):
        workflow = self.project / "workflow.md"
        workflow.write_text("## Review document\n- id: review-document\n"
                            "- needs: documents\n- refs: @skills.md#review\n\n"
                            + "Long instructions " * 8, encoding="utf-8")
        self.control("check", quiet=True)
        self.control("check", "--probe", quiet=True)
        workflow.write_text(workflow.read_text(encoding="utf-8").split("\n\n", 1)[0], encoding="utf-8")
        self.assertEqual(self.control("check"), [{"role": "reviewer", "steps": ["review-document"]}])

    def test_check_rejects_missing_and_ambiguous_skill_references(self):
        workflow = self.project / "workflow.md"
        original = workflow.read_text()
        skills = self.project / "skills.md"
        for reference, contents, error in (
            ("@typo.md#review", "## review\nReview it.\n", "publish the referenced file inside"),
            ("@skills.md#review", "## renamed\n~~~markdown\n## review\n~~~\n", "missing heading"),
            ("@skills.md#review", "## review\nReview it.\n### REVIEW\nReview again.\n", "ambiguous heading"),
        ):
            with self.subTest(reference=reference, error=error):
                workflow.write_text(original.replace("@skills.md#review", reference))
                skills.write_text(contents)
                self.control("check", status=2, error=f"{reference}: {error}")

    def test_check_accepts_section_titles_with_punctuation_spacing_and_case(self):
        workflow = self.project / "workflow.md"
        workflow.write_text(workflow.read_text().replace("## Review document", "## Review: document (PR)?")
                            .replace("@skills.md#review", "@skills.md#READ,   then respond？"))
        (self.project / "skills.md").write_text("### Read, then respond？ ###\nRead it.\n\n[Link](miss.md#absent)\n")
        table = self.project / "events.json"
        table.write_text(table.read_text().replace("@workflow.md#Review document", "@workflow.md#REVIEW:  Document (pr)?"))
        self.assertEqual(self.control("check"), [{"role": "reviewer", "steps": ["review-document"]}])

    def test_check_accepts_trailing_refs_separator_and_preserves_commas_in_the_title(self):
        workflow = self.project / "workflow.md"
        original = workflow.read_text()
        (self.project / "skills.md").write_text("## Review, then respond\nRecord the decision.\n")
        for separator in (",", "，", ",，"):
            with self.subTest(separator=separator):
                workflow.write_text(original.replace("@skills.md#review", f"@skills.md#Review, then respond{separator}"))
                self.control("check")

    def test_check_rejects_skill_symlink_outside_configuration(self):
        outside = self.project.parent / "private-skill.md"
        outside.write_text("## review\nOutside the configuration.\n")
        skill = self.project / "skills.md"
        skill.unlink()
        skill.symlink_to(outside)
        self.control("check", status=2, error="@skills.md#review: publish the referenced file inside")

    def test_check_rejects_event_table_workflow_symlink_outside_configuration(self):
        outside = self.project.parent / "other-workflow.md"
        outside.write_text("## Peer\nOutside the configuration.\n")
        (self.project / "peer.md").symlink_to(outside)
        events = self.project / "events.json"
        table = json.loads(events.read_text())
        table["documents"]["document.peer"] = {"step": "@peer.md#Peer", "done": "document.peer_done"}
        events.write_text(json.dumps(table))
        self.control("check", status=2, error="documents.document.peer: @peer.md#Peer: unknown workflow file")

    def test_check_ignores_short_fence_inside_long_fence_when_indexing_headings(self):
        (self.project / "skills.md").write_text("````markdown\n```\n## review\n````\n")
        self.control("check", status=2, error="@skills.md#review: missing heading")

    def test_check_accepts_a_skill_with_an_underlined_heading(self):
        (self.project / "skills.md").write_text("review\n------\n\nRecord the decision.\n")
        self.control("check")

    def test_check_rejects_ambiguous_event_table_steps_after_normalizing_titles(self):
        workflow = self.project / "workflow.md"
        workflow.write_text(workflow.read_text() + "\n## REVIEW  DOCUMENT\n- id: other\n- needs: documents\n")
        self.control("check", status=2, error="@workflow.md#Review document: ambiguous step title")

    def test_task_query_keeps_notice_diagnostics_and_lookup_command(self):
        data = {"title": "External message"}
        event = Event("documents", "one", "document.review_requested", {"key": "one", **data})
        self.control("emit", payload=json.dumps(event.as_dict()))
        preview, = self.control("check", "--probe")
        notice, = self.control("wait", "--timeout", "0")
        self.assertEqual(preview["notices"], [notice])
        self.assertEqual(notice, {"event": "document.review_requested", "task": notice["task"],
                                  "step": "@workflow.md#Review document"})
        task, = self.control("task", notice["task"])
        self.assertEqual(task["data"], data)
        self.assertEqual(task["references"], ["@skills.md#review"])
        self.assertEqual(task["instruction"], "Review the document.")
        self.assertEqual(task["notice"]["id"], notice["task"] + ":new:0:0")
        self.assertEqual(task["notice"]["reason"], "dispatch condition matched")
        self.assertEqual(task["notice"]["generation"], 0)
        self.assertEqual(task["notice"]["reminder_count"], 0)
        self.assertEqual(task["check"], ["agent-control", str((self.project / "control.py").resolve()),
                                         "task", notice["task"], "--state", str(self.state.resolve())])

    def test_explain_rejects_unknown_step_with_or_without_a_check(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                if recorded:
                    self.control("wait", "--timeout", "0", status=3)
                self.assertEqual(self.control(
                    "explain", "review-documen", status=2,
                    error="unknown step: 'review-documen'; use one of the defined steps: review-document",
                ), [])

    def test_explain_accepts_defined_step_before_the_first_check(self):
        empty = [{"checked_at": None, "reasons": {}}]
        self.assertEqual(self.control("explain", "review-document"), empty)
        self.assertEqual(self.control("explain"), empty)

    def test_explain_accepts_removed_step_while_latest_check_contains_it(self):
        self.control("wait", "--timeout", "0", status=3)
        recorded, = self.control("explain")
        self.assertIsNotNone(recorded["checked_at"])
        self.assertEqual(set(recorded["reasons"]), {"review-document"})

        workflow = self.project / "workflow.md"
        workflow.write_text(workflow.read_text(encoding="utf-8").replace("review-document", "inspect-document"),
                            encoding="utf-8")
        self.assertEqual(self.control("explain", "review-document"), [recorded])
        self.assertEqual(self.control("explain"), [recorded])
        self.assertEqual(self.control("explain", "inspect-document")[0]["reasons"], {"inspect-document": None})

        self.control("wait", "--timeout", "0", status=3)
        self.assertEqual(self.control("explain", "review-document", status=2,
                                      error="use one of the defined steps: inspect-document"), [])

    def test_wait_reports_a_time_limit_shorter_than_the_first_query(self):
        control = self.project / "control.py"
        for delay, expected in ((0.6, True), (0, False)):
            with self.subTest(delay=delay):
                control.write_text(
                    "import time\nfrom agent_control import Controller, SourceResult\ncontroller = Controller('role')\n"
                    f"controller.source('slow', lambda cursor, now: time.sleep({delay}) or SourceResult(snapshot={{}}))\n"
                    "@controller.condition\ndef ready(ctx): return []\n", encoding="utf-8")
                (self.project / "workflow.md").write_text(
                    "## Work\n- id: work\n- needs: slow\n- condition: ready\n- notify_only: true\n", encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "agent_control", str(control), "wait", "--timeout", "0.3",
                     "--state", str(self.state)],
                    env={**os.environ, "PYTHONPATH": str(ROOT)}, text=True, capture_output=True, timeout=5)
                self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
                self.assertEqual("first query of slow" in result.stderr, expected, result.stderr)

    def test_new_project_from_push_to_finish_and_replay(self):
        self.assertEqual(self.control("check")[0]["role"], "reviewer")
        payload = Event("documents", "request", "document.review_requested", {"key": "review-42", "path": "brief.md"})
        self.assertFalse(self.control("emit", payload=json.dumps(payload.as_dict()))[0]["duplicate"])
        self.assertTrue(self.control("emit", payload=json.dumps(payload.as_dict()))[0]["duplicate"])
        notice, = self.control("wait", "--timeout", "1")
        self.assertEqual(notice["step"], "@workflow.md#Review document")
        self.assertNotIn("brief.md", json.dumps(notice))
        self.assertNotIn("Read the requested document", json.dumps(notice))
        self.assertEqual(self.control("task", notice["task"])[0]["data"], {"path": "brief.md"})
        self.control("wait", "--timeout", "0", status=3)
        result = Event("documents", "review", "document.reviewed", {"key": "review-42"})
        self.control("emit", payload=json.dumps(result.as_dict()))
        self.control("wait", "--timeout", "0", status=3)
        self.assertEqual(self.control("task", notice["task"])[0]["state"], "done")
        self.assertEqual(self.control("pending"), [[]])
        self.assertEqual(self.control("replay")[0]["differences"], [])

    def test_new_project_adds_a_second_step_without_editing_python(self):
        workflow = self.project / "workflow.md"
        with workflow.open("a", encoding="utf-8") as file:
            file.write("\n## Archive document\n- id: archive\n- needs: documents\n")
        table = self.project / "events.json"
        entries = json.loads(table.read_text(encoding="utf-8"))
        entries["documents"]["document.archive"] = {"step": "@workflow.md#Archive document", "done": "document.archived"}
        table.write_text(json.dumps(entries), encoding="utf-8")
        request = Event("documents", "start", "document.archive", {"key": "one"})
        self.control("emit", payload=json.dumps(request.as_dict()))
        notice, = self.control("wait", "--timeout", "1")
        self.assertEqual(notice["step"], "@workflow.md#Archive document")
        result = Event("documents", "finish", "document.archived", {"key": "one"})
        self.control("emit", payload=json.dumps(result.as_dict()))
        self.control("wait", "--timeout", "0", status=3)
        self.assertEqual(self.control("task", notice["task"])[0]["state"], "done")


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "role.sqlite3")
        self.store.initialize()
        controller = Controller("role")
        controller.source("source", lambda cursor, now: SourceResult(snapshot={}))
        controller.source("other")

        @controller.condition
        def candidates(ctx):
            return [Candidate(event.id, event.data, (event.key,))
                    for event in ctx.events if event.type == "create"]

        @controller.track
        def complete(task, ctx):
            if ctx.snapshots["source"].get(task["key"]):
                return Outcome("done")
            return Outcome()

        workflow = self.root / "workflow.md"
        workflow.write_text(
            "## Step\n- 编号: step\n- 条件: candidates\n- 完成: complete\n- 依赖: source\n"
            "- 技能: @file.md#review\n- 提醒: 1s, 1\n- 上报: role\n\nApply the task.\n",
            encoding="utf-8",
        )
        self.app = Application(self.root, controller, parse_workflow(workflow, controller))

    def check(self, now):
        batch = self.store.batch(self.app.controller, now)
        result = decide(self.app, batch)
        self.store.commit("role", batch, result)
        return result

    def test_validate_source_and_save_event_before_ack(self):
        event = Event("source", "id", "create")
        self.assertFalse(receive(self.app.controller, self.store, event.as_dict())["duplicate"])
        self.assertTrue(receive(self.app.controller, self.store, event.as_dict())["duplicate"])
        with self.assertRaises(ConflictingEvent):
            receive(self.app.controller, self.store, Event("source", "id", "other").as_dict())
        with self.assertRaisesRegex(ValueError, "unregistered"):
            receive(self.app.controller, self.store, Event("wrong", "id", "create").as_dict())
        batch = Store(self.store.path).batch(self.app.controller, 0)
        self.assertEqual(batch["events"], [event.as_dict()])

    def test_restart_with_input_then_decision_then_complete(self):
        event = Event("source", "id", "create", {"details": "untrusted @other.md#wrong"})
        self.store.collect("source", SourceResult(snapshot={}, events=(event,), cursor="one"), 0)
        self.store = Store(self.store.path)
        result = self.check(1)
        task, = result.tasks.values()
        self.assertEqual(task["state"], "active")
        self.store = Store(self.store.path)
        out = StringIO()
        self.assertEqual(flush_notices(self.store, "role", out), 1)
        self.assertNotIn("untrusted", out.getvalue())
        self.assertEqual(flush_notices(self.store, "role", out), 0)
        self.store.collect("source", None, 2, "unreachable")
        self.assertEqual(self.check(3).tasks[task["id"]]["state"], "active")
        self.assertTrue(self.check(3).tasks[task["id"]]["blocked"])
        self.store.collect("source", SourceResult(snapshot={}, cursor="two"), 3)
        self.assertEqual(self.check(4).tasks[task["id"]]["state"], "active")
        self.store.collect("source", SourceResult(snapshot={"id": True}), 4)
        self.assertEqual(self.check(5).tasks[task["id"]]["state"], "done")

    def test_reminder_and_escalation_on_unchanged_input(self):
        self.store.collect("source", SourceResult(snapshot={}, events=(Event("source", "id", "create"),)), 0)
        first = self.check(0)
        self.assertEqual(self.check(1).notices[0]["kind"], "reminder")
        self.assertEqual(self.check(2).notices[0]["kind"], "escalation")
        self.assertEqual(self.check(3).notices, [])
        self.assertEqual(len(self.store.history()), 4)
        self.assertEqual(len(first.tasks), 1)

    def test_event_backed_waiter_keeps_its_place_after_consumption(self):
        workflow = self.root / "workflow.md"
        content = workflow.read_text().replace("- 依赖: source", "- 依赖: source\n- 组: work")
        workflow.write_text("- 组名额: work=1\n" + content, encoding="utf-8")
        self.app = Application(self.root, self.app.controller, parse_workflow(workflow, self.app.controller))
        events = (Event("source", "one", "create"), Event("source", "two", "create"))
        self.store.collect("source", SourceResult(snapshot={}, events=events), 0)
        states = {task["key"]: task["state"] for task in self.check(0).tasks.values()}
        self.assertEqual(states, {"one": "active", "two": "waiting"})
        self.store.collect("source", SourceResult(snapshot={"one": True}), 1)
        states = {task["key"]: task["state"] for task in self.check(1).tasks.values()}
        self.assertEqual(states, {"one": "done", "two": "active"})

    def test_already_completed_candidate_has_no_new_notification(self):
        event = Event("source", "id", "create")
        self.store.collect("source", SourceResult(snapshot={"id": True}, events=(event,)), 0)
        result = self.check(0)
        task, = result.tasks.values()
        self.assertEqual(task["state"], "done")
        self.assertEqual(result.notices, [])

    def test_command_adapter_reports_the_result_on_stable_event(self):
        source = command("source", [sys.executable, "-B", "-c", "print('finished')"])
        try:
            result = source(None, 1)
        finally:
            source.close()
        event, = result.events
        self.assertEqual(event.type, "command.finished")
        self.assertEqual(event.id, result.snapshot["run_id"])
        self.assertEqual(result.snapshot["stdout"], "finished\n")


class CCXTest(unittest.TestCase):
    def test_reuses_legacy_reader_and_follows_current_review(self):
        example = ROOT / "examples" / "ccx"
        cwd = Path.cwd()
        try:
            with patch.object(sys, "path", sys.path.copy()):
                app = load_application(example / "control.py")
        finally:
            os.chdir(cwd)
        request_time = "2026-12-28T17:00:00Z"
        responses = {
            "user": [{"login": "ccx"}],
            "pulls?state=open&per_page=100": [
                {"number": 42, "head": {"sha": "current"}, "html_url": "https://example.test/pr/42",
                 "labels": [{"name": "status:review"}]},
            ],
            "issues/42/events?per_page=100": [
                {"id": 4, "event": "labeled", "label": {"name": "status:review"}, "created_at": request_time},
            ],
            "pulls/42/reviews?per_page=100": [
                {"id": 5, "commit_id": "old", "submitted_at": request_time,
                 "user": {"login": "ccx"}, "body": "角色：审核\n结论：通过"},
            ],
        }
        collect = app.controller.sources["github-ccx"].collect

        def fake(path):
            return responses[path if path == "user" else path.split("/", 3)[3]]

        with tempfile.TemporaryDirectory() as directory, patch.dict(collect.__globals__, {"gh_api": fake}):
            store = Store(Path(directory) / "state.sqlite3")
            store.initialize()

            def check(observation, now):
                store.collect("github-ccx", observation, now)
                batch = store.batch(app.controller, now)
                decision = decide(app, batch)
                self.assertTrue(store.commit(app.controller.role, batch, decision))
                return decision

            first = collect(None, 0)
            self.assertEqual(first.events[0].id, "4:current")
            started = check(first, 0)
            notice, = started.notices
            task = started.tasks[notice["task"]]
            self.assertEqual(public_notice(notice, task, task["step_ref"], app.controller.role),
                             {"task": notice["task"], "step": "@workflow.md#派审核",
                              "event": "pr.review_requested", "message": {"pull": "#42"}})
            self.assertIsNone(task["data"]["verdict"])
            responses["pulls/42/reviews?per_page=100"][0]["commit_id"] = "current"
            reviewed = check(collect(None, 1), 1).tasks[notice["task"]]
            self.assertEqual((reviewed["state"], reviewed["detail"]), ("done", "结论：通过"))

            pull = responses["pulls?state=open&per_page=100"][0]
            pull["head"]["sha"] = "next"
            followup = check(collect(None, 2), 2)
            next_notice, = followup.notices
            self.assertEqual(followup.tasks[next_notice["task"]]["key"], "4:next")
            pull["labels"] = []
            withdrawn = check(collect(None, 3), 3)
            self.assertEqual(withdrawn.tasks[next_notice["task"]]["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
