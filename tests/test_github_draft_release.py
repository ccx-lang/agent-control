"""Tests for the opt-in release gate and its GitHub-owned state."""

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from agent_control import Controller, SourceResult
from agent_control._apps.github import draft_release, github_app
from agent_control.engine import decide
from agent_control.runner import public_notice
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow
from test_github_actions import BASE, REPO, FakeGitHub, bot


HEAD = "a" * 40
LEAD = "fixture-lead[bot]"


def check(number, name="build", *, state="passed", app=12):
    return {"id": f"run:{number}", "name": name, "state": state, "app": app}


RELEASE_TIME = "2026-12-31T00:00:02Z"


def run(number, suite, status="completed", conclusion="success", name="build"):
    return {"id": number, "name": name, "status": status, "conclusion": conclusion,
            "app": {"id": 12}, "check_suite": {"id": suite}, "started_at": RELEASE_TIME}


def suite(number, status="completed"):
    return {"id": number, "status": status, "created_at": RELEASE_TIME}


def release_timeline(existing=()):
    return [
        {"event": "labeled", "id": 5, "label": {"name": "status:review"}},
        {"event": "commented", "id": 6, "user": {"login": LEAD},
         "body": draft_release.release_comment(HEAD, "main", 5, [{"id": ident} for ident in existing])},
        {"event": "ready_for_review", "id": 7, "actor": {"login": LEAD}, "created_at": RELEASE_TIME},
    ]


class CheckResponses:
    def __init__(self, runs, suites, *, required=("build",), at_merge=(), suites_without_checks=(), workflows=None):
        self.refs = {HEAD: list(runs), "b" * 40: list(at_merge)}
        self.suites = suites
        self.suites_without_checks = suites_without_checks
        self.required = required
        self.workflows = workflows or {}
        for entry in self.suites:
            if entry["id"] in self.workflows:
                entry["app"] = {"slug": "github-actions"}
        self.suite_runs = {entry["id"]: [row for values in self.refs.values() for row in values
                                        if row["check_suite"]["id"] == entry["id"]] for entry in suites}
        self.suite_history = {}

    def read(self, path):
        url = path.split("?")[0]
        if url == "actions/runs":
            assert f"?head_sha={HEAD}&" in path, path
            return {"workflow_runs": [{"check_suite_id": number, "workflow_id": workflow, "head_sha": HEAD}
                                      for number, workflow in self.workflows.items()]}
        if url == "rules/branches/main":
            return [{"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": context} for context in self.required]}}]
        if url == "branches/main":
            return {"protected": True, "protection": {"enabled": False}}
        if url.startswith("check-suites/"):
            number = int(url.split("/")[1])
            current = self.suite_runs[number]
            return {"check_runs": current + self.suite_history.get(number, []) if "filter=all" in path else current}
        ref, resource = url.split("/")[1:]
        rows = self.refs[ref]
        if resource == "check-runs":
            return {"check_runs": rows}
        if resource == "check-suites":
            ids = {row["check_suite"]["id"] for row in rows}
            if ref == HEAD:
                ids.update(self.suites_without_checks)
            return {"check_suites": [entry for entry in self.suites if entry["id"] in ids]}
        if resource == "statuses":
            return []
        raise AssertionError(path)

    def inspect(self, *, expired=False, merge_sha=None, existing=()):
        item = {"draft": False, "head": HEAD, "base": "main", "merge_sha": merge_sha}
        now = draft_release.epoch(RELEASE_TIME) + (61 if expired else 1)
        return draft_release.inspect_release(item, release_timeline(existing), LEAD, self.read, now, 60)


class DraftReleaseTest(unittest.TestCase):
    def test_existing_projects_are_disabled_and_the_timeout_is_validated(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.assertIsNone(draft_release.start_timeout(directory))
            path = directory / "drafts.json"
            path.write_text('{"enabled": true, "start_timeout_seconds": 75}')
            self.assertEqual(draft_release.start_timeout(directory), 75)
            path.write_text('{"enabled": true, "start_timeout_seconds": true}')
            with self.assertRaisesRegex(ValueError, "start_timeout_seconds"):
                draft_release.start_timeout(directory)

    def test_checks_from_the_same_head_before_release_do_not_count(self):
        required = {("build", None)}
        previous = [check(1)]
        self.assertEqual(draft_release.assess(previous, {"run:1"}, required, False)["state"], "waiting")
        late = draft_release.assess(previous, {"run:1"}, required, True)
        self.assertEqual(late["state"], "missing")
        self.assertEqual(late["missing"], ["build"])
        old_pending = check(1, state="running")
        self.assertEqual(draft_release.assess([old_pending], {"run:1"}, required, True)["state"], "running")
        after_release = previous + [check(2, name="full")]
        result = draft_release.assess(after_release, {"run:1"}, required, True)
        self.assertEqual((result["state"], result["missing"]), ("missing", ["build"]))

    def test_pending_failure_missing_and_success(self):
        required = {("build", None), ("tests", 12)}
        build = check(1)
        wrong_app = check(2, "tests", app=13)
        self.assertEqual(draft_release.assess([build, wrong_app], set(), required, True)["state"], "missing")
        pending = check(3, "tests", state="running")
        self.assertEqual(draft_release.assess([build, pending], set(), required, True)["state"], "running")
        failure = check(3, "tests", state="failed")
        self.assertEqual(draft_release.assess([build, failure], set(), required, True)["state"], "failed")
        passing = check(4, "tests")
        self.assertEqual(draft_release.assess([build, passing], set(), required, False)["state"], "passed")

    def test_only_lead_release_after_the_current_review_round_counts(self):
        events = [{"event": "labeled", "id": 5, "label": {"name": "status:review"}}]
        marker = draft_release.release_comment(HEAD, "main", 5, [check(1)])
        events.append({"event": "commented", "id": 6, "user": {"login": "external"}, "body": marker})
        events.append({"event": "ready_for_review", "id": 7, "actor": {"login": LEAD},
                       "created_at": "2026-12-31T00:00:02Z"})
        self.assertIsNone(draft_release.released(events, LEAD, HEAD, "main"))
        events.insert(2, {"event": "commented", "id": 8, "user": {"login": LEAD}, "body": marker})
        generation = draft_release.released(events, LEAD, HEAD, "main")
        self.assertEqual(generation["ready_id"], 7)
        self.assertEqual(generation["existing"], ["run:1"])
        self.assertIsNone(draft_release.released(events, LEAD, "b" * 40, "main"))
        events.append({"event": "labeled", "id": 9, "label": {"name": "status:review"}})
        self.assertIsNone(draft_release.released(events, LEAD, HEAD, "main"))

    def test_late_result_from_an_old_check_suite_is_still_old(self):
        full = {**check(9, "Full check"), "suite": "suite:3", "created_at": 59}
        light = {**check(10, "Light check"), "suite": "suite:4", "created_at": 61}
        required = {("Light check", None), ("Full check", None)}
        self.assertEqual(draft_release.assess([full, light], {"suite:3"}, required, False, since=60)["state"],
                         "waiting")
        self.assertEqual(draft_release.assess([full, light], set(), required, False, since=60)["state"], "waiting")
        full.update(id="run:11", suite="suite:4", created_at=61)
        self.assertEqual(draft_release.assess([full, light], {"suite:3"}, required, False, since=60)["state"],
                         "passed")

    def test_reads_classic_rules_and_active_rulesets(self):
        fixtures = {
            "rules/branches/release%2Fnext?per_page=100&page=1": [
                {"type": "required_status_checks", "parameters": {
                    "required_status_checks": [{"context": "full", "integration_id": 42}]}}
            ],
            "branches/release%2Fnext": {"protection": {"enabled": True, "required_status_checks": {
                "enforcement_level": "everyone", "contexts": ["legacy", "pinned"],
                "checks": [{"context": "pinned", "app_id": 82}]}}},
        }
        self.assertEqual(draft_release.branch_requirements(fixtures.__getitem__, "release/next"),
                         {("legacy", None), ("pinned", 82), ("full", 42)})


    def test_each_same_named_check_after_release_can_block_merge_in_either_id_order(self):
        for status, conclusion, expected in (("in_progress", None, "running"), ("completed", "failure", "failed")):
            for blocking_id, passing_id in ((1, 2), (2, 1)):
                with self.subTest(expected=expected, blocking_id=blocking_id):
                    fake = CheckResponses([run(blocking_id, 30, status, conclusion), run(passing_id, 31)],
                                          [suite(30), suite(31)])
                    self.assertEqual(fake.inspect()["state"], expected)

    def test_same_named_check_on_the_test_merge_does_not_hide_the_head_failure(self):
        fake = CheckResponses([run(1, 30, conclusion="failure")], [suite(30), suite(31)],
                              at_merge=[run(2, 31)])
        self.assertEqual(fake.inspect(merge_sha="b" * 40)["state"], "failed")

    def test_latest_result_of_a_rerun_is_used_only_in_its_own_suite(self):
        fake = CheckResponses([run(1, 30, conclusion="failure"), run(2, 31)], [suite(30), suite(31)])
        self.assertEqual(fake.inspect()["state"], "failed")
        fake.suite_runs[30] = [run(3, 30, status="queued", conclusion=None)]
        self.assertEqual(fake.inspect()["state"], "running")
        fake.suite_runs[30] = [run(3, 30)]
        self.assertEqual(fake.inspect()["state"], "passed")

    def test_new_report_replaces_an_old_check_from_the_same_workflow(self):
        for old in ("success", "skipped", "failure", "cancelled", None):
            for new, expected in (("success", "passed"), ("failure", "failed"), (None, "running")):
                with self.subTest(old=old, new=new):
                    before = run(1, 30, "in_progress" if old is None else "completed", old)
                    after = run(2, 31, "in_progress" if new is None else "completed", new)
                    fake = CheckResponses([before, after], [suite(30, "in_progress" if old is None else "completed"),
                                                            suite(31)],
                                          workflows={30: "build-workflow", 31: "build-workflow"})
                    self.assertEqual(fake.inspect(existing=("suite:30", "run:1"))["state"], expected)

    def test_old_check_without_a_replacement_still_blocks_if_failed_or_running(self):
        for prior, required, same_name, expected in (
            ("failure", False, False, "failed"), (None, False, False, "running"),
            ("success", False, False, "passed"), ("skipped", False, False, "passed"),
            ("success", True, False, "missing"), ("skipped", True, False, "missing"),
            ("failure", False, True, "failed"),
        ):
            with self.subTest(prior=prior, required=required, same_name=same_name):
                before = run(1, 30, "in_progress" if prior is None else "completed", prior, "lint")
                after = run(2, 31, name="lint" if same_name else "full")
                fake = CheckResponses([before, after], [suite(30), suite(31)], required=("lint",) if required else (),
                                      workflows={30: "other-workflow", 31: "full-workflow"})
                self.assertEqual(fake.inspect(existing=("suite:30", "run:1"), expired=True)["state"], expected)

    def test_checks_from_a_different_commit_do_not_count(self):
        fake = CheckResponses([run(1, 30)], [suite(30), suite(31)], at_merge=[run(2, 31, conclusion="failure")])
        self.assertEqual(fake.inspect(merge_sha="b" * 40)["state"], "passed")

    def test_unreadable_workflow_identity_preserves_the_old_failure(self):
        fake = CheckResponses([run(1, 30, conclusion="failure"), run(2, 31)], [suite(30), suite(31)],
                              workflows={30: "build-workflow", 31: "build-workflow"})

        def reply(method, path, token, body=None, *, timeout):
            path = path.removeprefix(f"repos/{REPO}/")
            if path.startswith("actions/runs?") or path == "graphql":
                self.assertEqual(method, "GET")
                raise HTTPError(path, status, "Resource not accessible by integration", {}, BytesIO())
            return fake.read(path)

        for status in (403, 404):
            with self.subTest(status=status), patch.object(github_app, "installation_token", return_value="token"), \
                    patch.object(github_app, "request_json", side_effect=reply):
                item = {"head": HEAD, "base": "main", "draft": False}
                timeline = release_timeline(("suite:30", "run:1"))
                result = draft_release.inspect_release(item, timeline, LEAD, draft_release.reader(REPO, "lead"),
                                                       draft_release.epoch(RELEASE_TIME) + 61, 60)
                self.assertEqual(result["state"], "failed")
                self.assertEqual(result["blocked_before_release"], [{"id": "run:1", "name": "build", "state": "failed"}])

    def test_rerun_in_an_old_suite_cannot_satisfy_required_checks(self):
        old = run(1, 30, conclusion="failure")
        existing = ("suite:30", "run:1")
        for status, conclusion, expected in (("completed", "skipped", "missing"), ("completed", "success", "missing"),
                                            ("completed", "failure", "failed"), ("in_progress", None, "running")):
            with self.subTest(status=status, conclusion=conclusion):
                latest = {**run(2, 30, status, conclusion), "started_at": "2026-12-31T00:00:03Z"}
                fake = CheckResponses([latest], [suite(30)])
                fake.suite_history[30] = [old]
                result = fake.inspect(existing=existing, expired=True)
                self.assertEqual(result["state"], expected)
                self.assertEqual(result["missing"], ["build"])

    def test_suite_still_running_after_its_first_job_prevents_pass_or_missing(self):
        for required in ((), ("build", "full")):
            with self.subTest(required=required):
                fake = CheckResponses([run(1, 30)], [suite(30, status="in_progress")], required=required)
                self.assertEqual(fake.inspect(expired=True)["state"], "running")


    def test_a_running_suite_can_be_observed_before_its_jobs_are_created(self):
        fake = CheckResponses([run(1, 30)], [suite(30), suite(31, status="in_progress")],
                              required=(), suites_without_checks=(31,))
        self.assertEqual(fake.inspect(expired=True)["state"], "running")


class ReleaseTrackingTest(unittest.TestCase):
    def setUp(self):
        with patch.object(github_app, "APPS", {}, create=True), patch.object(github_app, "REPO", REPO, create=True):
            from agent_control._apps.github import control
        self.control = control

    def collect_release(self, elapsed, *, draft=True, head=HEAD, returning=False, returned=False,
                        release_actor=LEAD, conversion_actor=LEAD, read_ci=None, cursor=None, prior_poll=None):
        timeline = release_timeline()[:2]
        timeline.append({"event": "labeled", "id": 7, "label": {"name": "status:approved"},
                         "actor": {"login": LEAD}, "created_at": RELEASE_TIME})
        status = "status:approved"
        if not draft or returning:
            timeline.append({"event": "ready_for_review", "id": 8, "actor": {"login": release_actor},
                             "created_at": "2026-12-31T00:00:08Z"})
        if returning:
            timeline.append({"event": "convert_to_draft", "id": 9, "actor": {"login": conversion_actor},
                             "created_at": "2026-12-31T01:00:02Z"})
            elapsed += 3600
        if returned:
            status = "status:changes"
            timeline.append({"event": "labeled", "id": 10, "label": {"name": status},
                             "actor": {"login": LEAD}, "created_at": "2026-12-31T01:00:08Z"})
        responses = {
            "issues?state=open&per_page=100": [],
            "pulls?state=open&per_page=100": [{"number": 2, "title": "Draft trial", "html_url": "pull/2",
                                              "labels": [{"name": status}], "draft": draft,
                                              "user": {"login": "fixture-implementer[bot]"},
                                              "head": {"sha": head}, "base": {"ref": "main"}}],
            "issues/2/timeline?per_page=100": timeline,
        }
        now = draft_release.epoch(RELEASE_TIME) + elapsed
        with patch.multiple(self.control, ROLE="lead", STALL_LIMITS={},
                            LABELS={"status:approved": {"pull"}}, create=True):
            return self.control.observe(responses.__getitem__, REPO, lambda role: f"fixture-{role}[bot]",
                                        cursor, lambda: now, prior_poll,
                                        timeout=120, read_ci=read_ci or CheckResponses([], []).read)

    def observe_release(self, elapsed, **changes):
        return self.collect_release(elapsed, **changes).snapshot["2"]

    def application(self, root):
        workflow = root / "workflow.md"
        workflow.write_text("## Checks\n- id: checks\n- needs: github\n", encoding="utf-8")
        (root / "events.json").write_text(json.dumps({"github": {"pull.release_check": "@workflow.md#Checks"}}),
                                         encoding="utf-8")
        controller = Controller("lead", event_table="events.json", notice_message=self.control.item_message)
        controller.source("github", lambda cursor, now: SourceResult(), status=self.control.task_status)
        return Application(root, controller, parse_workflow(workflow, controller))

    def test_sustained_lookup_failure_notifies_once_and_recovery_keeps_results_working(self):
        def denied(path):
            raise RuntimeError("GitHub GET checks: HTTP 403")

        new_suite = {**suite(30), "created_at": "2026-12-31T00:00:09Z"}
        passed = CheckResponses([run(1, 30)], [new_suite]).read
        failed = CheckResponses([run(2, 30, conclusion="failure")], [new_suite]).read
        cases = (
            (9, denied, False, []), (69, denied, False, []), (70, passed, False, ["passed"]),
            (90, denied, False, []), (150, denied, False, []), (600, denied, True, []),
            (659, denied, False, []), (660, denied, False, ["unavailable"]), (720, denied, False, []),
            (730, passed, False, []),
            (750, denied, False, []), (870, denied, False, ["unavailable"]), (885, failed, False, ["failed"]),
        )
        with TemporaryDirectory() as tmp:
            application = self.application(Path(tmp))
            controller = application.controller
            state = Path(tmp) / "lead.sqlite3"
            store = Store(state)
            store.initialize()
            prior_poll = None
            original = None
            for at, read, restart, expected in cases:
                with self.subTest(at=at):
                    if restart:
                        store = Store(state)
                        prior_poll = None
                    collected = self.collect_release(at, draft=False, read_ci=read,
                                                     cursor=store.cursor("github"), prior_poll=prior_poll)
                    now = draft_release.epoch(RELEASE_TIME) + at
                    store.collect("github", collected, now)
                    batch = store.batch(controller, now)
                    decision = decide(application, batch)
                    store.commit(controller.role, batch, decision)
                    prior_poll = now
                    emitted = []
                    for notice in decision.notices:
                        task = decision.tasks[notice["task"]]
                        payload = public_notice(notice, task, task["step_ref"], controller.role,
                                                notice_message=controller.notice_message)
                        status = payload["message"]["release_check"]["state"]
                        emitted.append(status)
                        if status == "passed":
                            original = task["id"]
                        if status == "unavailable":
                            self.assertIn("HTTP 403", task["data"]["release_check"]["error"])
                            self.assertNotIn("403", json.dumps(payload))
                    self.assertEqual(emitted, expected)
                    if at in (660, 720, 730) and original is not None:
                        task = decision.tasks[original]
                        self.assertEqual(task["state"], "active")
                        self.assertEqual(task["blocked"], at != 730)

    def test_normal_release_does_not_dispatch_while_the_pr_is_still_draft(self):
        during = self.observe_release(2)
        self.assertNotIn("event", during)
        ready = self.observe_release(6, draft=False)
        self.assertNotIn("event", ready)
        self.assertEqual(ready["data"]["release_check"]["ready_id"], 8)

    def test_interrupted_release_dispatches_after_the_grace_period(self):
        interval = self.control.QUERY_INTERVAL
        self.assertNotIn("event", self.observe_release(interval - 1))
        expired = self.observe_release(interval)
        self.assertEqual(expired["event"], "pull.release_check")
        self.assertEqual(expired["message"]["release_check"], {"state": "draft"})
        self.assertEqual(self.observe_release(interval + 1)["key"], expired["key"])

    def test_draft_with_a_preparation_for_another_head_dispatches_immediately(self):
        mismatch = self.observe_release(2, head="b" * 40)
        self.assertEqual(mismatch["event"], "pull.release_check")
        self.assertEqual(mismatch["message"]["release_check"], {"state": "draft"})

    def test_normal_return_does_not_dispatch_while_the_label_is_still_approved(self):
        during = self.observe_release(2, returning=True)
        self.assertNotIn("event", during)
        returned = self.observe_release(6, returning=True, returned=True)
        self.assertEqual(returned["event"], "pull.changes")

    def test_stale_pull_list_does_not_dispatch_during_a_lead_return_to_draft(self):
        # The list still shows ready, but the later timeline already shows the conversion.
        during = self.observe_release(2, draft=False, returning=True)
        self.assertNotIn("event", during)
        self.assertEqual(during["data"]["release_check"]["state"], "waiting")

    def test_recent_lead_return_tolerates_a_slow_local_clock(self):
        for elapsed in (-5, -3):
            with self.subTest(elapsed=elapsed):
                during = self.observe_release(elapsed, draft=False, returning=True)
                self.assertNotIn("event", during)
                self.assertEqual(during["data"]["release_check"]["state"], "waiting")

        too_far_ahead = self.observe_release(-6, draft=False, returning=True)
        self.assertEqual(too_far_ahead.get("event"), "pull.release_check")
        self.assertEqual(too_far_ahead["message"]["release_check"], {"state": "untracked"})

    def test_stale_pull_list_dispatches_when_someone_other_than_lead_converts_to_draft(self):
        item = self.observe_release(2, draft=False, returning=True, conversion_actor="fixture-implementer[bot]")
        self.assertEqual(item.get("event"), "pull.release_check")
        self.assertEqual(item["message"]["release_check"], {"state": "untracked"})

    def test_ready_pull_without_a_matching_release_still_dispatches(self):
        interval = self.control.QUERY_INTERVAL
        cases = (
            (2, {"head": "b" * 40}),
            (2, {"returning": True, "release_actor": "someone-else"}),
            (interval, {"returning": True}),
        )
        for elapsed, changes in cases:
            with self.subTest(elapsed=elapsed, changes=changes):
                item = self.observe_release(elapsed, draft=False, **changes)
                self.assertEqual(item["event"], "pull.release_check")
                self.assertEqual(item["message"]["release_check"], {"state": "untracked"})

    def test_interrupted_return_dispatches_after_the_grace_period(self):
        interval = self.control.QUERY_INTERVAL
        self.assertNotIn("event", self.observe_release(interval - 1, returning=True))
        expired = self.observe_release(interval, returning=True)
        self.assertEqual(expired["event"], "pull.release_check")
        self.assertEqual(expired["message"]["release_check"], {"state": "draft"})

    def snapshot(self, state, result=None):
        item = {"key": "reviewed-head", "repo": REPO, "kind": "pull", "number": 2, "head": HEAD,
                "status": "status:approved", "work_revision": [15, None], "release_check": {"state": state}}
        if state != "unavailable":
            item["release_check"]["ready_id"] = 7
        if result is not None:
            item["release_check"].update(result)
        return {"2": self.control.observation(item)}

    def test_notice_follows_new_check_results_and_ignores_a_lookup_failure(self):
        cases = (
            (("failed", "running", "failed"), (1, 2, 2), ["failed", "failed"]),
            (("failed", "running", "passed"), (1, 2, 2), ["failed", "passed"]),
            (("failed", "unavailable", "failed"), (1, 1, 1), ["failed"]),
            (("passed", "unavailable", "passed"), (1, 1, 1), ["passed"]),
            (("failed", "unavailable", "failed"), (1, 2, 2), ["failed", "failed"]),
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            application = self.application(root)
            controller = application.controller
            for index, (states, ids, expected) in enumerate(cases):
                with self.subTest(states=states, ids=ids):
                    store = Store(root / f"case-{index}.sqlite3")
                    store.initialize()
                    received = []
                    for now, (state, number) in enumerate(zip(states, ids)):
                        result = None
                        if state != "unavailable":
                            status = "in_progress" if state == "running" else "completed"
                            conclusion = {"passed": "success", "failed": "failure"}.get(state)
                            result = CheckResponses([run(number, 30, status, conclusion)], [suite(30)]).inspect()
                        store.collect("github", SourceResult(snapshot=self.snapshot(state, result)), now)
                        batch = store.batch(controller, now)
                        decision = decide(application, batch)
                        store.commit(controller.role, batch, decision)
                        for notice in decision.notices:
                            task = decision.tasks[notice["task"]]
                            emitted = public_notice(notice, task, task["step_ref"], controller.role,
                                                    notice_message=controller.notice_message)
                            received.append(emitted["message"]["release_check"]["state"])
                    self.assertEqual(received, expected)
                    active = [task for task in decision.tasks.values() if task["state"] == "active"]
                    self.assertEqual(len(active), 1)
                    self.assertFalse(active[0]["blocked"])

    def test_result_task_survives_a_transient_ci_lookup_failure(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            workflow = root / "workflow.md"
            workflow.write_text("## Checks\n- id: checks\n- needs: github\n", encoding="utf-8")
            (root / "events.json").write_text(json.dumps({"github": {"pull.release_check": "@workflow.md#Checks"}}),
                                             encoding="utf-8")
            controller = Controller("lead", event_table="events.json")
            controller.source("github", lambda cursor, now: SourceResult(), status=self.control.task_status)
            application = Application(root, controller, parse_workflow(workflow, controller))
            for state in ("passed", "failed"):
                with self.subTest(state=state):
                    store = Store(root / f"{state}.sqlite3")
                    store.initialize()
                    ident = None
                    for now, observed in enumerate((state, "unavailable", state)):
                        store.collect("github", SourceResult(snapshot=self.snapshot(observed)), now)
                        batch = store.batch(controller, now)
                        decision = decide(application, batch)
                        store.commit(controller.role, batch, decision)
                        if ident is None:
                            ident, = decision.tasks
                        self.assertEqual(decision.tasks[ident]["state"], "active")
                        self.assertEqual(decision.tasks[ident]["blocked"], observed == "unavailable")
                        self.assertEqual(decision.tasks[ident]["data"]["release_check"]["state"], state)

    def test_stall_resumes_only_when_a_release_needs_the_lead(self):
        for state in ("waiting", "running", "unavailable", "failed", "missing", "draft", "untracked", "unexpected-ready"):
            with self.subTest(state=state), patch.object(self.control, "STALL_LIMITS", {"status:approved": 5}):
                started = self.control.stall_clocks(self.snapshot(state), [], None, 100, None)
                later = self.snapshot(state)
                self.control.stall_clocks(later, [], started, 106, 100)
                expected = state in {"failed", "missing", "draft", "untracked", "unexpected-ready"}
                self.assertEqual("stall_clock" in later["2"]["data"], expected)


class DraftGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.local = self.head
        self.runs = {}
        self.closing_checks = [{"context": "Light check"}, {"context": "Full check"}]
        self.fail_ready = False

    def api(self, role, method, path, body=None):
        endpoint = path.split("?")[0].removeprefix(BASE)
        result = super().api(role, method, path, body)
        if (method, endpoint) == ("POST", "/pulls"):
            self.items[2].update(draft=body.get("draft", False), node_id="fixture-pull")
            return self.pull()
        if (method, endpoint) == ("PUT", "/pulls/2/merge"):
            return {"merged": True}
        return result

    def graphql(self, role, body):
        document = body["query"]
        for mutation, wanted in (("convertPullRequestToDraft", True), ("markPullRequestReadyForReview", False)):
            if mutation in document:
                if not wanted and self.fail_ready:
                    self.fail_ready = False
                    raise RuntimeError("lost draft change response")
                self.assert_draft_transition(wanted)
                self.items[2]["draft"] = wanted
                self.event("convert_to_draft" if wanted else "ready_for_review", actor={"login": bot(role)})
                self.writes.append((role, mutation, "/pulls/2", body))
                return {"data": {mutation: {"pullRequest": {"isDraft": wanted, "headRefOid": self.head}}}}
        return super().graphql(role, body)

    def assert_draft_transition(self, wanted):
        assert wanted != self.items[2]["draft"]

    def read(self, path):
        endpoint = path.split("?")[0]
        if endpoint == "rules/branches/main":
            return [{"type": "required_status_checks", "parameters": {"required_status_checks": self.closing_checks}}]
        if endpoint == "branches/main":
            return {"protected": True, "protection": {"enabled": False}}
        if endpoint.startswith("check-suites/"):
            number = int(endpoint.split("/")[1])
            return {"check_runs": [row for rows in self.runs.values() for row in rows
                                   if row["check_suite"]["id"] == number]}
        if endpoint.startswith("commits/"):
            head, resource = endpoint.split("/")[1:]
            if resource == "check-suites":
                ids = {row["check_suite"]["id"] for row in self.runs.get(head, [])}
                return {"check_suites": [suite(number) for number in ids]}
            if resource == "statuses":
                return []
        raise AssertionError(f"unexpected check endpoint: {path}")

    def check_run(self, number, name, conclusion, *, status="completed"):
        suite_number = 100 + sum(event["event"] == "ready_for_review" for event in self.timeline)
        self.runs.setdefault(self.head, []).append(run(number, suite_number, status, conclusion, name))


class DraftActionTest(unittest.TestCase):
    def setUp(self):
        with patch.object(github_app, "REPO", REPO, create=True):
            from agent_control._apps.github import act
        self.act = act
        self.hub = DraftGitHub()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name)
        for module, attribute, replacement in (
            (act, "REPO", REPO), (act, "api", self.hub.api), (act, "login", bot),
            (act, "state_path", lambda args: state / f"{args.role}.sqlite3"),
            (act, "verify_checkout", lambda directory: None), (act, "git", self.git),
            (act, "push", self.push), (draft_release, "reader", lambda repository, role: self.hub.read),
        ):
            patcher = patch.object(module, attribute, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, command, *arguments):
        return self.hub.local if command == "rev-parse" else "feat/topic"

    def push(self, args, base=None):
        if 2 in self.hub.items:
            self.assertTrue(self.hub.items[2]["draft"], "a revision was pushed before the PR returned to draft")
        self.hub.head = self.hub.local
        self.hub.branches["feat/topic"] = self.hub.local
        self.hub.writes.append((args.role, "push", "feat/topic", None))
        return "feat/topic", self.hub.head

    def run_action(self, *args, text=None, error=None):
        arguments = list(args)
        if text is not None:
            arguments.extend(("--body-file", "-"))
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", StringIO(text or "")):
            code = self.act.main(arguments, release_timeout=30)
        if error:
            self.assertEqual(code, 1, out.getvalue())
            self.assertIn(error, err.getvalue())
        else:
            self.assertEqual(code, 0, err.getvalue())
        return code

    def open(self):
        self.run_action("implementer", "claim", "1")
        self.run_action("implementer", "open", "1", "--base", "main", "--title", "Draft trial", text="Topic")

    def approve(self):
        self.run_action("reviewer", "approve", "2", "--head", self.hub.head, text="Reviewed")

    def refuse_merge(self, reason):
        before = self.hub.writes[:]
        self.run_action("lead", "merge", "2", text="Merge trial", error=reason)
        self.assertEqual(self.hub.writes, before)

    def test_draft_cycle_with_old_skip_failed_release_and_successful_release(self):
        self.open()
        self.assertTrue(self.hub.items[2]["draft"])
        self.run_action("reviewer", "request-changes", "2", "--head", self.hub.head, text="Please revise")
        self.run_action("lead", "release", "2", error="has not approved")
        self.run_action("lead", "return", "2", text="Revise")
        self.assertTrue(self.hub.items[2]["draft"])
        self.hub.local = "b" * 40
        self.run_action("implementer", "submit", "2", text="Ready for review")
        self.approve()
        self.hub.check_run(1, "Light check", "success")
        self.hub.check_run(2, "Full check", "skipped")
        self.run_action("lead", "release", "2")
        self.refuse_merge("release checks have not passed")
        self.hub.check_run(3, "Full check", None, status="in_progress")
        self.refuse_merge("running (Full check, Light check)")
        self.hub.check_run(3, "Full check", "failure")
        # GitHub's list returns the updated resource for a single check-run ID.
        self.hub.runs[self.hub.head].pop(-2)
        self.refuse_merge("failed")
        self.run_action("lead", "return", "2", text="Fix the full check")
        self.assertTrue(self.hub.items[2]["draft"])
        self.hub.local = "c" * 40
        self.run_action("implementer", "submit", "2", text="Check fixed")
        self.approve()
        self.run_action("lead", "release", "2")
        self.hub.check_run(4, "Light check", "success")
        self.refuse_merge("Full check")
        self.hub.check_run(5, "Full check", "success")
        self.run_action("lead", "merge", "2", text="Merge trial")
        self.assertTrue(self.hub.merged)

    def test_repeating_open_release_return_and_submit_repairs_partial_transitions(self):
        self.open()
        before = self.hub.writes[:]
        self.run_action("implementer", "open", "1", "--base", "main", "--title", "Draft trial", text="Topic")
        self.assertEqual(self.hub.writes, before)
        self.approve()
        self.hub.fail_ready = True
        self.run_action("lead", "release", "2", error="lost draft change response")
        self.assertEqual(self.hub.status(2), ["status:approved"])
        self.assertTrue(self.hub.items[2]["draft"])
        self.refuse_merge("still a draft")
        self.run_action("lead", "release", "2")
        before = self.hub.writes[:]
        self.run_action("lead", "release", "2")
        self.assertEqual(self.hub.writes, before)
        self.run_action("lead", "return", "2", text="Retry the work")
        before = self.hub.writes[:]
        self.run_action("lead", "return", "2", text="Retry the work")
        self.assertEqual(self.hub.writes, before)
        self.run_action("implementer", "submit", "2", text="Ready for review")
        before = self.hub.writes[:]
        self.run_action("implementer", "submit", "2", text="Ready for review")
        self.assertEqual(self.hub.writes, before)

    def test_merge_refusal_names_the_check_blocking_since_before_release(self):
        self.open()
        self.approve()
        self.hub.check_run(1, "lint", "failure")
        self.run_action("lead", "release", "2")
        self.hub.check_run(2, "Light check", "success")
        self.hub.check_run(3, "Full check", "success")
        self.refuse_merge("Blocking checks from before release: lint [run:1, failed]")

    def test_return_can_repeat_the_same_note_in_a_new_draft_round(self):
        self.open()
        self.run_action("lead", "return", "2", text="Please update the tests")
        self.run_action("implementer", "submit", "2", text="Tests updated")
        self.approve()
        self.run_action("lead", "release", "2")
        real_api = self.hub.api

        def lose_response(role, method, path, body=None):
            result = real_api(role, method, path, body)
            if path == "graphql" and "convertPullRequestToDraft" in body["query"]:
                raise OSError("draft change response lost")
            return result

        with patch.object(self.act, "api", lose_response):
            self.run_action("lead", "return", "2", text="Please update the tests", error="draft change response lost")
        self.assertTrue(self.hub.items[2]["draft"])
        self.run_action("lead", "return", "2", text="Please update the tests")
        self.assertEqual(self.hub.status(2), ["status:changes"])
        notes = [entry for entry in self.hub.comments[2] if "Please update the tests" in entry["body"]]
        self.assertEqual(len(notes), 2)

    def test_abandoned_release_records_the_new_draft_head(self):
        self.open()
        self.approve()
        api = self.hub.api

        def fail_before_label(role, method, path, body=None):
            if (method, path) == ("PUT", f"{BASE}/issues/2/labels"):
                raise OSError("connection lost after the release comment")
            return api(role, method, path, body)

        with patch.object(self.act, "api", fail_before_label):
            self.run_action("lead", "release", "2", error="connection lost after the release comment")
        self.run_action("reviewer", "request-changes", "2", "--head", self.hub.head, text="Revise")
        self.run_action("lead", "release", "2", error="has not approved")
        self.run_action("lead", "return", "2", text="Revise")
        self.hub.local = "b" * 40
        self.run_action("implementer", "submit", "2", text="Revised")
        self.approve()
        self.run_action("lead", "release", "2")
        self.assertFalse(self.hub.items[2]["draft"])
        self.assertIsNotNone(draft_release.released(self.hub.timeline, bot("lead"), self.hub.head, "main"))
        self.hub.check_run(1, "Light check", "success")
        self.hub.check_run(2, "Full check", "success")
        self.run_action("lead", "merge", "2", text="Checked")
        self.assertTrue(self.hub.merged)

    def test_release_preparation_is_renewed_after_approval_of_the_same_head(self):
        self.open()
        self.approve()
        api = self.hub.api

        def fail_before_label(role, method, path, body=None):
            if (method, path) == ("PUT", f"{BASE}/issues/2/labels"):
                raise OSError("label update interrupted")
            return api(role, method, path, body)

        with patch.object(self.act, "api", fail_before_label):
            self.run_action("lead", "release", "2", error="label update interrupted")
        self.run_action("reviewer", "request-changes", "2", "--head", self.hub.head, text="Recheck")
        self.approve()
        self.run_action("lead", "release", "2")
        notes = [entry for entry in self.hub.comments[2] if draft_release.COMMENT_PREFIX in entry["body"]]
        self.assertEqual(len(notes), 2)

    def test_required_check_skipped_in_a_new_run_allows_merge(self):
        self.open()
        self.approve()
        self.run_action("lead", "release", "2")
        self.hub.check_run(1, "Light check", "success")
        self.hub.check_run(2, "Full check", "skipped")
        self.run_action("lead", "merge", "2", text="The full check was skipped for this change")
        self.assertTrue(self.hub.merged)
