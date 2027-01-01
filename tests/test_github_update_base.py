"""Exercise the role actions with GitHub fixtures and a real local Git remote."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_control._apps.github import draft_release, github_app
from test_github_actions import BASE, REPO, bot
from test_github_draft_release import DraftGitHub


class UpdateGitHub(DraftGitHub):
    def pull(self, base="main"):
        result = super().pull(base)
        # The pull request keeps the base SHA from when GitHub last synchronized it.
        result["base"]["sha"] = self.old_base
        result["base"]["repo"] = {"full_name": REPO}
        if hasattr(self, "head_ref"):
            result["head"]["ref"] = self.head_ref
        return result

    def api(self, role, method, path, body=None):
        if method == "GET" and path == f"{BASE}/git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"sha": self.base_head}}
        if method == "GET" and path == f"{BASE}/compare/{self.base_head}...{self.head}":
            return {"behind_by": int(self.behind), "merge_base_commit": {"sha": self.old_base}}
        if method == "GET" and path == f"{BASE}/compare/{self.old_base}...{self.head}":
            return {"behind_by": 0, "merge_base_commit": {"sha": self.old_base}}
        return super().api(role, method, path, body)

    def graphql(self, role, body):
        answer = super().graphql(role, body)
        if "mergeStateStatus" in body["query"]:
            item = answer["data"]["repository"]["pullRequest"]
            item.update(headRefOid=self.head, mergeStateStatus="BEHIND" if self.behind else "CLEAN")
        return answer


class UpdateBaseTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "work"
        self.remote = self.root / "remote.git"
        self.project.mkdir()
        original = Path.cwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, original)
        self.real_run = subprocess.run
        self.hub = UpdateGitHub()
        self.hub.behind = False
        self.race = None
        self.pushes = []
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("init", "-q", "--bare", "--template=", str(self.remote))
        self.hub.old_base = self.commit("topic.txt", "Original\n")
        self.hub.base_head = self.hub.old_base
        self.git("push", "-q", str(self.remote), "main")
        self.git("switch", "-q", "-c", "feat/topic")
        self.initial_head = self.commit("topic.txt", "Feature\n")
        with patch.object(github_app, "REPO", REPO, create=True):
            from agent_control._apps.github import act
        self.act = act
        for module, name, substitute in (
            (act, "REPO", REPO), (act, "api", self.hub.api), (act, "login", bot),
            (act, "state_path", lambda args: self.root / f"{args.role}.sqlite3"),
            (act, "environment", lambda role: {}), (act, "verify_checkout", lambda project: None),
            (act, "run", self.hub.run), (subprocess, "run", self.transport),
            (draft_release, "reader", lambda repository, role: self.hub.read),
        ):
            patcher = patch.object(module, name, substitute)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *args, ok=True):
        result = self.real_run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                               capture_output=True, text=True, env={**github_app.git_environment(), "GIT_EDITOR": "true"},
                               timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout.strip()

    def commit(self, name, text):
        (self.project / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-qm", f"Change {name}")
        return self.git("rev-parse", "HEAD")

    def transport(self, command, *args, **kwargs):
        target = f"https://github.com/{REPO}.git"
        if "push" not in command or target not in command:
            return self.real_run(command, *args, **kwargs)
        self.pushes.append(command)
        if self.race:
            self.git(f"--git-dir={self.remote}", "update-ref", "refs/heads/feat/topic", self.race)
            self.hub.head = self.race
            self.race = None
        result = self.real_run([str(self.remote) if value == target else value for value in command], *args, **kwargs)
        if result.returncode == 0:
            self.hub.head = self.git(f"--git-dir={self.remote}", "rev-parse", "refs/heads/feat/topic")
            self.hub.branches["feat/topic"] = self.hub.head
            self.hub.behind = self.hub.head == self.initial_head and self.hub.base_head != self.hub.old_base
        return result

    def action(self, *arguments, error=None, text=None, drafts=False):
        arguments = [str(arg) for arg in arguments]
        if text is not None:
            arguments += ["--body-file", "-"]
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", StringIO(text or "")):
            code = self.act.main(arguments, release_timeout=30 if drafts else None)
        self.assertEqual(code, 1 if error else 0, errors.getvalue() or output.getvalue())
        if error:
            self.assertIn(error, errors.getvalue())
        else:
            return output.getvalue()

    def open_for_review(self, *, draft=False):
        self.action("implementer", "claim", 1, drafts=draft)
        self.action("implementer", "open", 1, "--base", "main", "--title", "Topic", text="Feature", drafts=draft)

    def open_reviewed(self, *, draft=False, release=True):
        self.open_for_review(draft=draft)
        self.action("reviewer", "approve", 2, "--head", self.initial_head, text="Reviewed", drafts=draft)
        if release:
            self.action("lead", "release", 2, drafts=draft)

    def advance_base(self, *, conflict=False, filename="upstream.txt"):
        self.git("switch", "-q", "main")
        self.hub.base_head = self.commit("topic.txt" if conflict else filename, "Upstream work\n")
        self.git("push", "-q", str(self.remote), "main")
        self.git("switch", "-q", "feat/topic")
        self.hub.behind = True

    def request_update(self, *, drafts=False):
        self.action("lead", "request-update", 2, "--head", self.initial_head, drafts=drafts)
        self.assertEqual(self.hub.status(2), ["status:changes"])

    def assert_base_unchanged(self):
        self.assertEqual(self.git(f"--git-dir={self.remote}", "rev-parse", "refs/heads/main"), self.hub.base_head)

    def check_lead_pull_cycle(self, *, drafts, linked):
        association = ("1",) if linked else ()
        self.action("lead", "open", *association, "--base", "main", "--title", "Plan",
                    text="Document the decision", drafts=drafts)
        self.assertEqual(self.hub.items[2]["user"]["login"], bot("lead"))
        self.assertEqual(self.hub.items[2]["draft"], drafts)
        self.assertEqual(github_app.closed_issues(self.hub.items[2]["body"]), [1] if linked else [])
        self.action("lead", "release", 2, drafts=drafts, error="has not approved")

        self.action("reviewer", "request-changes", 2, "--head", self.hub.head, text="Clarify a decision", drafts=drafts)
        self.action("lead", "return", 2, text="Clarify the decision", drafts=drafts)
        self.action("implementer", "submit", 2, text="Wrong author", drafts=drafts, error="was not opened by")
        revised = self.commit("plan.md", "Clarified plan\n")
        self.action("lead", "submit", 2, text="Clarified", drafts=drafts)
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.action("reviewer", "approve", 2, "--head", revised, text="Reviewed", drafts=drafts)

        self.advance_base()
        self.action("lead", "request-update", 2, "--head", revised, drafts=drafts)
        self.git("rebase", "main")
        self.action("implementer", "submit-update", 2, text="Wrong author", drafts=drafts, error="was not opened by")
        rebased = self.git("rev-parse", "HEAD")
        self.action("lead", "submit-update", 2, text="Rebased", drafts=drafts)
        self.assertEqual(self.hub.head, rebased)
        self.assertEqual(self.hub.items[2]["draft"], drafts)
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.action("lead", "release", 2, drafts=drafts, error="has not approved")
        self.action("reviewer", "approve", 2, "--head", rebased, text="Reviewed the update", drafts=drafts)
        self.action("lead", "release", 2, drafts=drafts)
        if drafts:
            self.hub.check_run(1, "Light check", "success")
            self.hub.check_run(2, "Full check", "success")
        self.action("lead", "merge", 2, text="Merge the plan", drafts=drafts)
        self.assertTrue(self.hub.merged)
        self.assertEqual((self.hub.status(2), self.hub.branches), ([], {}))
        self.assertEqual(self.hub.items[1]["state"], "closed" if linked else "open")
        self.assert_base_unchanged()

    def test_lead_owns_the_draft_pull_cycle_without_an_issue(self):
        self.check_lead_pull_cycle(drafts=True, linked=False)

    def test_lead_owns_the_pull_cycle_with_an_issue(self):
        self.action("lead", "take-back", 1)
        self.check_lead_pull_cycle(drafts=False, linked=True)

    def test_lead_owns_open_retry_without_an_issue(self):
        api = self.hub.api

        def interrupted_create(role, method, path, body=None):
            result = api(role, method, path, body)
            if method == "POST" and path == f"repos/{REPO}/pulls":
                raise OSError("pull request response lost")
            return result

        opening = ("lead", "open", "--base", "main", "--title", "Plan")
        with patch.object(self.act, "api", interrupted_create):
            self.action(*opening, text="Document the decision", error="pull request response lost")
        self.assertEqual(self.hub.status(2), [])
        self.action(*opening, text="Unrelated plan", error="already has pull request #2")
        self.action(*opening, text="Document the decision")
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.assertEqual(sum(method == "POST" and path == f"repos/{REPO}/pulls"
                             for _, method, path, _ in self.hub.writes), 1)

    def test_lead_open_refuses_a_ready_issue_until_it_is_taken_back(self):
        opening = ("lead", "open", 1, "--base", "main", "--title", "Plan")
        self.action(*opening, text="Document the decision", error="use lead take-back 1")
        self.assertEqual((self.pushes, self.hub.writes), ([], []))
        self.action("lead", "take-back", 1)
        self.action(*opening, text="Document the decision")
        self.assertEqual(self.hub.status(2), ["status:review"])

    def test_lead_open_refuses_an_issue_claimed_by_the_implementer(self):
        self.action("implementer", "claim", 1)
        before = list(self.hub.writes)
        self.action("lead", "open", 1, "--base", "main", "--title", "Plan", text="Document the decision",
                    error="already claimed by the implementer")
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.hub.writes, before)

    def test_lead_open_checks_issues_linked_in_the_body(self):
        self.action("lead", "open", "--base", "main", "--title", "Plan", text="Closes #1\n\nDocument the decision",
                    error="use lead take-back 1")
        self.assertEqual((self.pushes, self.hub.writes), ([], []))

    def test_update_before_release_keeps_draft_until_new_head_is_approved(self):
        self.open_reviewed(draft=True, release=False)
        self.advance_base()
        self.request_update(drafts=True)
        self.assertTrue(self.hub.items[2]["draft"])
        self.git("rebase", "main")
        rebased = self.git("rev-parse", "HEAD")
        self.action("implementer", "submit-update", 2, text="Rebased and checked", drafts=True)
        self.assertTrue(self.hub.items[2]["draft"])
        self.assertEqual(self.hub.status(2), ["status:review"])

        self.action("lead", "release", 2, drafts=True, error="has not approved the current head")
        self.assertFalse(any(event["event"] == "ready_for_review" for event in self.hub.timeline))
        self.action("reviewer", "approve", 2, "--head", rebased, text="Reviewed new head", drafts=True)
        self.hub.check_run(1, "Full check", "skipped")
        self.action("lead", "release", 2, drafts=True)
        self.action("lead", "release", 2, drafts=True)
        self.assertFalse(self.hub.items[2]["draft"])
        self.assertEqual(sum(event["event"] == "ready_for_review" for event in self.hub.timeline), 1)
        self.action("lead", "merge", 2, text="Merge", drafts=True, error="release checks have not passed")
        self.hub.check_run(2, "Light check", "success")
        self.hub.check_run(3, "Full check", "success")
        self.action("lead", "merge", 2, text="Merge", drafts=True)
        self.assertTrue(self.hub.merged)

    def test_update_before_release_works_without_draft_mode(self):
        self.open_reviewed(release=False)
        self.advance_base()
        self.request_update()
        self.assertFalse(self.hub.items[2]["draft"])

    def test_submit_update_recovers_after_review_label_response_is_lost(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.git("rebase", "main")
        upstream = self.hub.base_head
        real_api = self.hub.api

        def lose_response(role, method, endpoint, body=None):
            result = real_api(role, method, endpoint, body)
            if (method, endpoint) == ("PUT", f"{BASE}/issues/2/labels"):
                raise OSError("review label response lost")
            return result

        with patch.object(self.act, "api", lose_response):
            self.action("implementer", "submit-update", 2, text="Rebased", error="review label response lost")
        writes = self.hub.writes[:]
        result = json.loads(self.action("implementer", "submit-update", 2, text="Rebased"))
        self.assertEqual(result["status"], "status:review")
        self.assertEqual(self.hub.writes, writes)
        self.assertEqual(self.hub.base_head, upstream)

    def test_update_before_release_requires_reviewer_approval_of_current_round_and_head(self):
        self.open_for_review(draft=True)
        self.advance_base()
        self.hub.review("maintainer", "APPROVED", self.initial_head)
        original_writes = self.hub.writes[:]
        self.action("lead", "request-update", 2, "--head", self.initial_head, drafts=True,
                    error="has not approved the current head")
        self.assertEqual(self.hub.writes, original_writes)

        self.action("reviewer", "approve", 2, "--head", self.initial_head, text="Reviewed old head", drafts=True)
        original_writes = self.hub.writes[:]
        self.hub.head = self.commit("topic.txt", "Changed after review\n")
        self.hub.event("head_ref_force_pushed", commit_id=self.hub.head)
        self.action("lead", "request-update", 2, "--head", self.hub.head, drafts=True,
                    error="has not approved the current head")
        # GitHub can move the old review to the new commit without a new approval.
        self.hub.reviews[-1]["commit_id"] = self.hub.head
        next(event for event in reversed(self.hub.timeline) if event["event"] == "reviewed")["commit_id"] = self.hub.head
        self.action("lead", "request-update", 2, "--head", self.hub.head, drafts=True,
                    error="the current review round needs a new approval")
        self.assertEqual(self.hub.writes, original_writes)
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.assertTrue(self.hub.items[2]["draft"])

    def test_update_before_release_refuses_a_pr_that_is_already_up_to_date(self):
        self.open_reviewed(draft=True, release=False)
        original_writes = self.hub.writes[:]
        self.action("lead", "request-update", 2, "--head", self.initial_head, drafts=True,
                    error="the PR already contains main")
        self.assertEqual(self.hub.writes, original_writes)
        self.assertEqual(self.hub.status(2), ["status:review"])

    def test_behind_clean_update_reports_unchanged_content_and_needs_fresh_approval(self):
        self.open_reviewed()
        self.advance_base()
        self.assertNotEqual(self.hub.pull()["base"]["sha"], self.hub.base_head)
        self.action("lead", "merge", 2, text="Merge", error="behind main")
        self.request_update()
        self.git("rebase", "main")
        rebased = self.git("rev-parse", "HEAD")
        self.action("implementer", "submit-update", 2, text="Rebased and checked")
        self.assert_base_unchanged()
        self.assertEqual(self.hub.head, rebased)
        self.assertIn(f"--force-with-lease=refs/heads/feat/topic:{self.initial_head}", self.pushes[-1])
        note = self.hub.comments[2][-1]["body"]
        self.assertIn(self.initial_head, note)
        self.assertIn(rebased, note)
        self.assertIn("差异一致", note)
        self.assertIn(f"https://github.com/{REPO}/pull/2#pullrequestreview-{self.hub.reviews[0]['id']}", note)
        # GitHub can assign the new commit to the old approval after a rebase.
        self.hub.reviews[-1]["commit_id"] = rebased
        next(row for row in self.hub.timeline if row["event"] == "reviewed")["commit_id"] = rebased
        self.action("lead", "release", 2, error="the current review round needs a new approval")
        self.action("reviewer", "approve", 2, "--head", rebased, text="已复核前后差异")
        self.action("lead", "release", 2)
        self.action("lead", "merge", 2, text="Merge")
        self.assertTrue(self.hub.merged)

    def test_merge_does_not_use_an_approval_from_before_a_head_rewrite(self):
        self.open_reviewed()
        self.hub.head = self.commit("topic.txt", "Changed after review\n")
        self.hub.reviews[-1]["commit_id"] = self.hub.head
        next(row for row in self.hub.timeline if row["event"] == "reviewed")["commit_id"] = self.hub.head
        self.hub.event("head_ref_force_pushed", commit_id=self.hub.head)
        self.action("lead", "merge", 2, text="Merge", error="the current review round needs a new approval")
        self.assertFalse(self.hub.merged)

    def test_conflict_is_resolved_and_the_handoff_points_to_the_changed_patch(self):
        self.open_reviewed(draft=True)
        self.assertFalse(self.hub.items[2]["draft"])
        self.advance_base(conflict=True)
        self.request_update(drafts=True)
        self.assertTrue(self.hub.items[2]["draft"])
        self.git("rebase", "main", ok=False)
        self.action("implementer", "submit-update", 2, text="Unresolved", drafts=True, error="feature branch")
        (self.project / "topic.txt").write_text("Feature with upstream work\n", encoding="utf-8")
        self.git("add", "topic.txt")
        self.git("rebase", "--continue")
        head = self.git("rev-parse", "HEAD")
        self.action("implementer", "submit-update", 2, text="Resolved conflict", drafts=True)
        self.assert_base_unchanged()
        self.assertTrue(self.hub.items[2]["draft"])
        note = self.hub.comments[2][-1]["body"]
        ranges = f"{self.hub.old_base}..{self.initial_head} {self.hub.base_head}..{head}"
        self.assertIn(f"先用 `git --no-replace-objects range-diff {ranges}`", note)
        self.assertNotIn("需要完整审核", note)
        self.action("lead", "release", 2, drafts=True, error="has not approved")
        self.action("reviewer", "approve", 2, "--head", head, text="重新审核解决冲突的改动", drafts=True)
        self.action("lead", "release", 2, drafts=True)
        self.action("lead", "merge", 2, text="Merge", drafts=True, error="release checks have not passed")
        self.hub.check_run(1, "Light check", "success")
        self.hub.check_run(2, "Full check", "success")
        self.action("lead", "merge", 2, text="Merge", drafts=True)
        self.assertTrue(self.hub.merged)

    def test_push_race_keeps_the_other_commit_and_the_update_request(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.git("rebase", "main")
        self.race = self.hub.base_head
        self.action("implementer", "submit-update", 2, text="Rebased", error="stale info")
        self.assert_base_unchanged()
        self.assertEqual(self.hub.head, self.hub.base_head)
        self.assertEqual(self.hub.status(2), ["status:changes"])

    def test_submit_identifies_a_remote_head_that_advanced_before_it_started(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.git("rebase", "main")
        other_head = self.hub.base_head
        self.git(f"--git-dir={self.remote}", "update-ref", "refs/heads/feat/topic", other_head)
        self.hub.head = other_head
        pushes = len(self.pushes)
        written = self.hub.writes[:]

        self.action("implementer", "submit-update", 2, text="Rebased", error="the remote branch advanced")
        self.assertEqual(len(self.pushes), pushes)
        self.assertEqual(self.hub.writes, written)
        self.assertEqual(self.hub.head, other_head)

    def test_another_review_round_cannot_reuse_an_old_update_request(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.action("implementer", "submit", 2, text="Ordinary review of the same head")
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.hub.api("lead", "PUT", f"{BASE}/issues/2/labels", {"labels": ["status:changes"]})
        self.git("rebase", "main")
        pushes = len(self.pushes)

        self.action("implementer", "submit-update", 2, text="Rebased", error="no active update authorization")
        self.assertEqual(self.hub.head, self.initial_head)
        self.assertEqual(len(self.pushes), pushes)

    def test_regular_return_cannot_authorize_a_rewrite(self):
        self.open_reviewed()
        self.advance_base()
        self.action("lead", "return", 2, text="Regular revision")
        self.git("rebase", "main")
        self.action("implementer", "submit-update", 2, text="Rebased", error="no active update authorization")
        self.action("implementer", "submit", 2, text="Rebased", error="git push")
        self.assertEqual(self.hub.head, self.initial_head)
        self.assertFalse(any(argument.startswith("--force") for command in self.pushes for argument in command))

    def test_update_refuses_the_target_branch_before_writing(self):
        self.open_reviewed()
        self.advance_base()
        self.hub.head_ref = "main"
        written = self.hub.writes[:]
        self.action("lead", "request-update", 2, "--head", self.initial_head, error="must use a feature branch")
        self.assertEqual(self.hub.writes, written)
        self.assert_base_unchanged()

    def test_update_retries_the_handoff_without_pushing_again(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.request_update()
        self.assertEqual(len(self.hub.comments[2]), 1)
        self.git("rebase", "main")
        rebased = self.git("rev-parse", "HEAD")
        real_api = self.hub.api

        def fail_before_comment(role, method, path, body=None):
            if (method, path) == ("POST", f"{BASE}/issues/2/comments"):
                raise OSError("connection lost")
            return real_api(role, method, path, body)

        with patch.object(self.act, "api", fail_before_comment):
            self.action("implementer", "submit-update", 2, text="Rebased", error="connection lost")
        self.assertEqual(self.hub.head, rebased)
        self.assertEqual(self.hub.status(2), ["status:changes"])
        pushes = len(self.pushes)
        self.action("implementer", "submit-update", 2, text="Rebased")
        self.assertEqual(len(self.pushes), pushes)
        self.assertEqual(len(self.hub.comments[2]), 2)
        self.assertEqual(self.hub.status(2), ["status:review"])

    def test_submit_rejects_a_rebase_onto_a_target_that_advanced_again(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.git("rebase", "main")
        self.advance_base(filename="second-upstream.txt")
        pushes = len(self.pushes)
        self.action("implementer", "submit-update", 2, text="Rebased", error="fetch and rebase onto the current main")
        self.assertEqual(self.hub.head, self.initial_head)
        self.assertEqual(len(self.pushes), pushes)


if __name__ == "__main__":
    unittest.main()
