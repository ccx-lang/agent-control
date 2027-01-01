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
from uuid import uuid4

from agent_control._apps.github import draft_release, github_app, pre_push
from test_github_actions import BASE, REPO, bot
from test_github_draft_release import DraftGitHub


PRE_PUSH = ".agent-control/github/pre-push.json"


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
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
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

    def open_reviewed(self, *, draft=False):
        self.action("implementer", "claim", 1, drafts=draft)
        self.action("implementer", "open", 1, "--base", "main", "--title", "Topic", text="Feature", drafts=draft)
        self.action("reviewer", "approve", 2, "--head", self.initial_head, text="Reviewed", drafts=draft)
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

    def test_only_the_pushed_commit_can_enable_a_pre_push_check(self):
        self.action("implementer", "claim", 1)
        (self.project / PRE_PUSH).parent.mkdir(parents=True)
        (self.project / PRE_PUSH).write_text("{", encoding="utf-8")
        self.action("implementer", "open", 1, "--base", "main", "--title", "Topic", text="Feature")
        self.action("lead", "return", 2, text="Revise")
        self.commit(PRE_PUSH, "{")
        writes, pushes = self.hub.writes[:], self.pushes[:]
        self.action("implementer", "submit", 2, text="Revised", error=PRE_PUSH)
        self.assertEqual(self.hub.writes, writes)
        self.assertEqual(self.pushes, pushes)
        self.assertEqual(self.hub.head, self.initial_head)

    def test_a_pre_push_check_also_blocks_an_authorized_base_update(self):
        self.open_reviewed()
        self.advance_base()
        self.request_update()
        self.git("rebase", "main")
        self.commit(PRE_PUSH, json.dumps({"image": "fixture:local", "command": []}))
        pushes = self.pushes[:]
        self.action("implementer", "submit-update", 2, text="Rebased", error="command must be a nonempty")
        self.assertEqual(self.pushes, pushes)
        self.assertEqual(self.hub.status(2), ["status:changes"])

    def test_pre_push_checks_and_pushes_the_same_commit_when_head_advances(self):
        self.action("implementer", "claim", 1)
        expected = self.commit(PRE_PUSH, json.dumps({"image": "fixture:local", "command": ["./verify"],
                                                    "timeout_seconds": 2400}))
        (self.project / "untracked").write_text("local", encoding="utf-8")
        self.git("config", "core.hooksPath", "hooks")
        hooks = self.project / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-push"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

        def check(checkout, image, command, timeout, tool_path):
            self.assertEqual((image, command, timeout), ("fixture:local", ["./verify"], 2400))
            self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), expected)
            self.assertEqual(self.git("-C", str(checkout), "remote"), "")
            self.assertFalse((checkout / "untracked").exists())
            self.assertFalse((checkout / ".git/objects/info/alternates").exists())
            self.commit("topic.txt", "Concurrent change")

        with patch.object(pre_push, "run_container", side_effect=check) as checker:
            self.action("implementer", "open", 1, "--base", "main", "--title", "Topic", text="Feature")
        checker.assert_called_once()
        self.assertNotEqual(self.git("rev-parse", "HEAD"), expected)
        self.assertEqual(self.hub.head, expected)
        self.assertIn("core.hooksPath=/dev/null", self.pushes[-1])

    @unittest.skipUnless(os.environ.get("AGENT_CONTROL_TEST_DOCKER_IMAGE"), "requires a local Docker fixture image")
    def test_pre_push_container_isolates_credentials_and_reports_failures(self):
        image = os.environ["AGENT_CONTROL_TEST_DOCKER_IMAGE"]
        keys = self.root / "github-app-priv-key"
        keys.mkdir()
        (keys / "test.pem").write_text("fixture-key", encoding="utf-8")
        untracked = self.project / "untracked-secret"
        untracked.write_text("fixture-secret", encoding="utf-8")
        (self.project / "linked-secret").symlink_to(keys / "test.pem")
        self.git("add", "linked-secret")
        self.git("commit", "-qm", "Add test symlink")
        env = {"GH_TOKEN": "fixture-token", "GITHUB_TOKEN": "fixture-token", "AGENT_CONTROL_KEYS": str(keys)}
        self.action("implementer", "claim", 1)

        for command, timeout, error in ((["/bin/sh", "-c", "echo test-record-missing; exit 2"], 15, "test-record-missing"),
                                        (["no-fixture-executable"], 15, "command not found"),
                                        (["/bin/sh", "-c", "sleep 60"], 2, "timed out after 2 seconds")):
            identifier = uuid4()
            with self.subTest(command=command), patch.dict(os.environ, env), patch.object(pre_push, "uuid4", return_value=identifier):
                self.commit(PRE_PUSH, json.dumps({"image": image, "command": command, "timeout_seconds": timeout}))
                self.action("implementer", "open", 1, "--base", "main", "--title", "Topic",
                            text="Feature", error=error)
                self.assertEqual(self.pushes, [])
                container = f"agent-control-check-{identifier.hex}"
                result = self.real_run(["docker", "ps", "-aq", "--filter", f"name=^{container}$"],
                                       capture_output=True, text=True, check=True, timeout=10)
                self.assertEqual(result.stdout, "")

        probe = ('test -z "${GH_TOKEN+x}${GITHUB_TOKEN+x}${AGENT_CONTROL_KEYS+x}" && '
                 'test ! -r "$1" && test ! -r "$2" && test ! -r linked-secret && '
                 'test ! -e /var/run/docker.sock && test ! -e .git/objects/info/alternates && '
                 'test "$(cat topic.txt)" = Feature')
        expected = self.commit(PRE_PUSH, json.dumps({"image": image, "command":
                               ["/bin/sh", "-c", probe, "fixture", str(keys / "test.pem"), str(untracked)]}))
        with patch.dict(os.environ, env):
            self.action("implementer", "open", 1, "--base", "main", "--title", "Topic", text="Feature")
        self.assertEqual(self.hub.head, expected)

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

    def test_conflict_has_to_be_resolved_and_a_changed_patch_goes_to_full_review(self):
        self.open_reviewed(draft=True)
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
        self.assertIn("完整审核", self.hub.comments[2][-1]["body"])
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
        with patch.object(self.act, "comment_once", side_effect=self.act.Refused("connection lost")):
            self.action("implementer", "submit-update", 2, text="Rebased", error="connection lost")
        self.assertEqual(self.hub.head, rebased)
        self.assertEqual(self.hub.status(2), ["status:changes"])
        pushes = len(self.pushes)
        self.action("implementer", "submit-update", 2, text="Rebased")
        self.assertEqual(len(self.pushes), pushes)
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
