"""Tests for the opt-in release gate and its GitHub-owned state."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_control._apps.github import draft_release, github_app
from test_github_actions import BASE, REPO, FakeGitHub, bot


HEAD = "a" * 40
LEAD = "fixture-lead[bot]"


def check(number, name="build", *, state="passed", app=12):
    return {"id": f"run:{number}", "name": name, "state": state, "app": app}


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
        self.assertEqual(draft_release.assess([old_pending], {"run:1"}, required, True)["state"], "missing")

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


class DraftGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.local = self.head
        self.timeline = []
        self.runs = {}
        self.closing_checks = [{"context": "Light check"}, {"context": "Full check"}]
        self.fail_ready = False

    def event(self, name, **fields):
        event = {"id": len(self.timeline) + 20, "event": name, "created_at": "2026-12-31T00:00:02Z", **fields}
        self.timeline.append(event)

    def api(self, role, method, path, body=None):
        endpoint = path.split("?")[0].removeprefix(BASE)
        if (method, endpoint) == ("GET", "/issues/2/timeline"):
            return self.timeline
        if (method, endpoint) == ("PUT", "/issues/2/labels"):
            for label in set(body["labels"]) - {entry["name"] for entry in self.items[2]["labels"]}:
                self.event("labeled", label={"name": label})
        if (method, endpoint) == ("POST", "/issues/2/comments"):
            self.event("commented", user={"login": bot(role)}, body=body["body"])
        result = super().api(role, method, path, body)
        if (method, endpoint) == ("POST", "/pulls"):
            self.items[2].update(draft=body.get("draft", False), node_id="fixture-pull")
            return self.pull()
        if (method, endpoint) == ("PUT", "/pulls/2/merge"):
            return {"merged": True}
        return result

    def review(self, role, state, commit):
        super().review(role, state, commit)
        self.reviews[-1]["submitted_at"] = "2026-12-31T00:00:02Z"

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
        if endpoint.startswith("commits/"):
            head, resource = endpoint.split("/")[1:]
            if resource == "check-runs":
                return {"check_runs": self.runs.get(head, [])}
            if resource == "check-suites":
                return {"check_suites": []}
            if resource == "statuses":
                return []
        raise AssertionError(f"unexpected check endpoint: {path}")

    def check_run(self, number, name, conclusion, *, status="completed"):
        self.runs.setdefault(self.head, []).append({"id": number, "name": name, "status": status, "conclusion": conclusion,
                                                     "app": {"id": 12}, "started_at": "2026-12-31T00:00:02Z"})


class DraftActionTest(unittest.TestCase):
    def setUp(self):
        with patch.object(github_app, "REPO", REPO, create=True):
            from agent_control._apps.github import act
        self.act = act
        self.hub = DraftGitHub()
        for module, attribute, replacement in (
            (act, "REPO", REPO), (act, "api", self.hub.api), (act, "login", bot),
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
