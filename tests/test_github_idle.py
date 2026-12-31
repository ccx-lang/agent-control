import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event as StopEvent
import unittest
from unittest.mock import patch

from agent_control import Controller
from agent_control._apps.github import github_app, idle
from agent_control.runner import run
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow


FIRST = "@idle-prompts.md#First"
SECOND = "@idle-prompts.md#Second"
THIRD = "@idle-prompts.md#Third"
HOME = "example/main"
PEER = "example/another"


class IdleRotationTest(unittest.TestCase):
    def sample(self, now, cursor=None, *, activity=None, prompts=(FIRST, SECOND), interval=10):
        observed = {HOME: {"busy": False, "activity": None}} if activity is None else activity
        return idle.advance_idle(HOME, prompts, interval, observed, cursor, now)

    def test_prompts_rotate_one_at_a_time_and_wait_after_one_round(self):
        started = self.sample(0)
        self.assertEqual(self.sample(9, started.cursor).events, ())
        first = self.sample(10, started.cursor)
        self.assertEqual([event.data["reference"] for event in first.events], [FIRST])
        self.assertEqual(self.sample(19, first.cursor).events, ())
        second = self.sample(20, first.cursor)
        self.assertEqual([event.data["reference"] for event in second.events], [SECOND])
        self.assertEqual(self.sample(200, second.cursor).events, ())

        new = {HOME: {"busy": False, "activity": [201, 4]}}
        reset = self.sample(201, second.cursor, activity=new)
        self.assertEqual(reset.events, ())
        self.assertEqual(self.sample(210, reset.cursor, activity=new).events, ())
        again = self.sample(211, reset.cursor, activity=new)
        self.assertEqual([event.data["reference"] for event in again.events], [FIRST])
        self.assertNotEqual(again.events[0].id, first.events[0].id)

    def test_new_activity_restarts_the_idle_interval_and_ordinary_work_stays_busy(self):
        start = self.sample(0)
        active = {HOME: {"busy": True, "activity": [8, 1]}}
        worked = self.sample(8, start.cursor, activity=active)
        self.assertEqual(self.sample(100, worked.cursor, activity=active).events, ())
        idle = {HOME: {"busy": False, "activity": [101, 1]}}
        finished = self.sample(101, worked.cursor, activity=idle)
        updated = {HOME: {"busy": False, "activity": [108, 2]}}
        comment = self.sample(108, finished.cursor, activity=updated)
        self.assertEqual(self.sample(117, comment.cursor, activity=updated).events, ())
        self.assertEqual(len(self.sample(118, comment.cursor, activity=updated).events), 1)

    def test_restart_keeps_deadline_and_rotation_and_accepts_new_heading(self):
        previous = self.sample(0)
        restored = json.loads(json.dumps(previous.cursor))
        first = self.sample(10, restored)
        self.assertEqual([event.data["reference"] for event in first.events], [FIRST])
        restored_again = json.loads(json.dumps(first.cursor))
        self.assertEqual(self.sample(12, restored_again).events, ())
        second = self.sample(20, restored_again)
        self.assertEqual([event.data["reference"] for event in second.events], [SECOND])
        added = self.sample(30, second.cursor, prompts=(FIRST, SECOND, THIRD))
        self.assertEqual([event.data["reference"] for event in added.events], [THIRD])

    def test_work_and_activity_in_another_repository_reset_the_same_round(self):
        peers = {HOME: {"busy": False, "activity": None}, PEER: {"busy": True, "activity": [0, 3]}}
        working = self.sample(0, activity=peers)
        self.assertEqual(self.sample(50, working.cursor, activity=peers).events, ())
        peers[PEER] = {"busy": False, "activity": [50, 3]}
        idle = self.sample(50, working.cursor, activity=peers)
        peers[PEER] = {"busy": False, "activity": [57, 4]}
        changed = self.sample(57, idle.cursor, activity=peers)
        self.assertEqual(self.sample(66, changed.cursor, activity=peers).events, ())
        notice, = self.sample(67, changed.cursor, activity=peers).events
        self.assertEqual(notice.data["repo"], HOME)

    def test_only_blocked_items_allow_idle_and_recent_item_resets_it(self):
        responses = {
            "issues?state=open&per_page=100": [
                {"labels": [{"name": "status:blocked"}]},
                {"pull_request": {}, "labels": [{"name": "status:review"}]},
            ],
            "issues?state=all&sort=updated&direction=desc&per_page=1": [
                {"id": 10, "updated_at": "2026-12-30T00:00:01Z"},
            ],
        }
        result = idle.observe_repository(responses.__getitem__, {"status:review"})
        self.assertTrue(result["busy"])
        responses["issues?state=open&per_page=100"].pop()
        blocked = idle.observe_repository(responses.__getitem__, {"status:review"})
        self.assertFalse(blocked["busy"])
        self.assertEqual(blocked["activity"][1], 10)

    def test_persistent_peer_failure_notifies_once_and_recovery_waits_a_full_interval(self):
        settings = idle.IdleSettings(10, (HOME, PEER))
        failed = {PEER}

        def sample(repo):
            if repo in failed:
                raise RuntimeError("private API diagnostic")
            return {"busy": False, "activity": None}

        def collect(now, cursor=None):
            return idle.collect_scope(HOME, settings, (FIRST,), sample, cursor, now, failure_after=6)

        failing = collect(0)
        self.assertEqual(failing.events, ())
        self.assertEqual(collect(5, failing.cursor).events, ())
        alerted = collect(6, json.loads(json.dumps(failing.cursor)))
        warning, = alerted.events
        self.assertEqual(warning.type, "lead.idle_unavailable")
        self.assertEqual(warning.data["repositories"], [PEER])
        self.assertNotIn("private API diagnostic", json.dumps(warning.as_dict()))
        self.assertEqual(collect(60, alerted.cursor).events, ())
        failed.clear()
        recovered = collect(61, alerted.cursor)
        self.assertEqual(recovered.events, ())
        self.assertEqual(collect(70, recovered.cursor).events, ())
        prompt, = collect(71, recovered.cursor).events
        self.assertEqual(prompt.type, "lead.idle")

    def test_activity_credentials_are_read_only_and_cached_per_repository(self):
        requests = []

        def request(method, path, jwt, body=None):
            requests.append((method, path, body))
            if method == "GET":
                return {"id": 7 if HOME in path else 8}
            return {"token": path, "expires_at": "2032-01-01T00:00:00Z"}

        with patch.object(github_app, "tokens", {}), patch.object(github_app, "request", request), \
                patch.object(github_app.time, "time", return_value=1798675200), \
                patch.object(github_app, "app_jwt", return_value="fixture-jwt"):
            primary = github_app.activity_environment(HOME)
            peer = github_app.activity_environment(PEER)
            self.assertEqual(primary, github_app.activity_environment(HOME))
        self.assertNotEqual(primary["GH_TOKEN"], peer["GH_TOKEN"])
        self.assertEqual(requests, [
            ("GET", f"repos/{HOME}/installation", None),
            ("POST", "app/installations/7/access_tokens",
             {"repositories": ["main"], "permissions": {"issues": "read"}}),
            ("GET", f"repos/{PEER}/installation", None),
            ("POST", "app/installations/8/access_tokens",
             {"repositories": ["another"], "permissions": {"issues": "read"}}),
        ])

    def test_disabled_source_does_not_query_any_repository(self):
        def unexpected(repository):
            self.fail(f"disabled idle query accessed {repository}")

        config = idle.IdleSettings(0, (HOME, PEER))
        previous = self.sample(0).cursor
        disabled = idle.collect_scope(HOME, config, (FIRST,), unexpected, previous, 1800, failure_after=600)
        self.assertEqual(disabled.events, ())
        self.assertIsNone(disabled.snapshot["period"])

    def test_run_restarts_with_the_same_clock_and_does_not_repeat_a_notice(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "workflow.md"
            workflow.write_text(
                "## Idle\n- id: idle\n- needs: github-idle\n- condition: candidates\n"
                "- on: lead.idle\n- notify_only: true\n",
                encoding="utf-8",
            )
            (root / "idle-prompts.md").write_text("## First\nCheck direction.\n## Second\nReview the queue.\n",
                                                  encoding="utf-8")
            state = root / "lead.sqlite3"

            def run_once(now):
                controller = Controller("lead", prompt_file="idle-prompts.md")
                controller.source(idle.SOURCE, lambda cursor, at: self.sample(at, cursor), accept_push=False)

                @controller.condition
                def candidates(ctx):
                    return idle.candidates(ctx, controller.prompt_refs)

                application = Application(root, controller, parse_workflow(workflow, controller))
                stream = io.StringIO()
                with patch("agent_control.runner.timestamp", return_value=now):
                    status = run(application, Store(state), StopEvent(), once=True, timeout=0, out=stream)
                return status, [json.loads(line) for line in stream.getvalue().splitlines()]

            self.assertEqual(run_once(0), (3, []))
            self.assertEqual(run_once(9), (3, []))
            status, (first,) = run_once(10)
            self.assertEqual(status, 0)
            self.assertEqual(first["prompts"], FIRST)
            self.assertEqual(run_once(19), (3, []))
            status, (second,) = run_once(20)
            self.assertEqual(status, 0)
            self.assertEqual(second["prompts"], SECOND)
            self.assertNotEqual(first["task"], second["task"])
            self.assertEqual(run_once(100), (3, []))
