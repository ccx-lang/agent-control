from contextlib import redirect_stderr, redirect_stdout
import importlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


CONFIG = Path(__file__).resolve().parents[1] / ".github" / "agent-control"
REPO = "ccx-lang/agent-control"
BASE = f"repos/{REPO}"


def bot(role):
    return f"ccx-agent-{role}[bot]"


class FakeGitHub:
    """The parts of GitHub that act.py uses, for one Issue (#1) and one pull request (#2)."""

    def __init__(self):
        self.items = {1: {"number": 1, "state": "open", "title": "Issue", "body": "", "user": {"login": bot("lead")},
                          "labels": [{"name": "bug"}, {"name": "status:ready"}]}}
        self.head = "a" * 40
        self.merged = False
        self.comments = {1: [], 2: []}
        self.reviews = []
        self.threads = []
        self.checks = []
        self.branches = {"feat/topic": self.head}
        self.writes = []

    def status(self, number):
        return [label["name"] for label in self.items[number]["labels"] if label["name"].startswith("status:")]

    def api(self, role, method, path, body=None):
        path = path.split("?")[0]
        if path == "graphql":
            return self.graphql(role, body)
        if method != "GET":
            self.writes.append((role, method, path, body))
        path = path.removeprefix(BASE)
        if (method, path) == ("GET", ""):
            return {"default_branch": "main"}
        if (method, path) == ("POST", "/issues"):
            self.items[3] = {**self.items[1], "number": 3, "labels": [{"name": name} for name in body["labels"]]}
            return self.items[3]
        if (method, path) == ("POST", "/pulls"):
            self.items[2] = {"number": 2, "state": "open", "title": body["title"], "body": body["body"], "labels": [],
                             "user": {"login": bot(role)}, "pull_request": {}}
            return self.pull(body["base"])
        if match := re.fullmatch(r"/issues/(\d+)", path):
            item = self.items[int(match[1])]
            item.update(body or {})
            return item
        if match := re.fullmatch(r"/issues/(\d+)/labels", path):
            self.items[int(match[1])]["labels"] = [{"name": name} for name in body["labels"]]
            return None
        if match := re.fullmatch(r"/issues/(\d+)/comments", path):
            comments = self.comments[int(match[1])]
            if method == "GET":
                return comments
            return comments.append({"user": {"login": bot(role)}, "body": body["body"]})
        if path == "/pulls/2":
            return self.pull()
        if path == "/pulls/2/reviews":
            if method == "GET":
                return self.reviews
            state = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}[body["event"]]
            return self.review(role, state, body["commit_id"])
        if path == "/pulls/2/merge":
            assert body["sha"] == self.head
            self.merged = True
            self.items[2]["state"] = "closed"
            return None
        if path.startswith("/git/matching-refs/heads/"):
            prefix = path.removeprefix("/git/matching-refs/heads/")
            return [{"ref": f"refs/heads/{name}", "object": {"sha": sha}}
                    for name, sha in self.branches.items() if name.startswith(prefix)]
        if method == "DELETE" and path.startswith("/git/refs/heads/"):
            return self.branches.pop(path.removeprefix("/git/refs/heads/")) and None
        if path == f"/commits/{self.head}/status":
            return {"statuses": []}
        raise AssertionError(f"unexpected GitHub call: {method} {path}")

    def pull(self, base="main"):
        return {**self.items[2], "merged": self.merged, "base": {"ref": base},
                "head": {"sha": self.head, "ref": "feat/topic", "repo": {"full_name": REPO}}}

    def review(self, role, state, commit):
        self.reviews.append({"user": {"login": bot(role) if role in {"lead", "reviewer"} else role},
                             "state": state, "commit_id": commit})

    def graphql(self, role, body):
        if "mutation" in body["query"]:
            next(entry for entry in self.threads if entry["id"] == body["variables"]["id"])["isResolved"] = True
            return None
        return {"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": False}, "nodes": self.threads}}}}}

    def thread(self, name, kind="Bot"):
        self.threads.append({"id": f"thread-{len(self.threads)}", "isResolved": False, "comments": {"nodes": [
            {"author": {"__typename": kind, "login": name}, "url": f"https://example.test/{len(self.threads)}"}]}})

    def run(self, role, command, body=None):
        if command[:2] == ["git", "push"]:
            assert command[2] == f"https://github.com/{REPO}.git" and "--force" not in command
            self.head = self.local
            self.branches["feat/topic"] = self.local
            self.writes.append((role, "push", command[3], None))
            return ""
        return json.dumps([{"check_runs": self.checks}])


class GitHubActionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.text = Path(temporary.name) / "text.md"
        self.text.write_text("说明\n", encoding="utf-8")
        with patch.dict(os.environ), patch.object(sys, "path", [str(CONFIG), *sys.path]):
            os.environ.pop("AGENT_CONTROL_REPO", None)
            for module in ("github_app", "act"):
                sys.modules.pop(module, None)
            self.module = importlib.import_module("act")
        self.hub = FakeGitHub()
        self.hub.local = self.hub.head
        self.checkout = {"branch": "feat/topic", "status": "", "rev-parse": None}
        for name, value in (("api", self.hub.api), ("run", self.hub.run), ("git", self.git)):
            patcher = patch.object(self.module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, command, *arguments):
        return self.hub.local if command == "rev-parse" else self.checkout[command]

    def act(self, *arguments, refused=None, body=True):
        arguments = [str(value) for value in arguments] + (["--body-file", str(self.text)] if body else [])
        out, err = StringIO(), StringIO()
        writes = len(self.hub.writes)
        with redirect_stdout(out), redirect_stderr(err):
            code = self.module.main(arguments)
        if refused:
            self.assertEqual(code, 1, out.getvalue())
            self.assertIn(refused, err.getvalue())
            self.assertEqual(self.hub.writes[writes:], [], "a refused action changed GitHub")
            return None
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def opened(self):
        self.act("implementer", "claim", 1, body=False)
        self.act("implementer", "open", 1, "--base", "main", "--title", "feat: Topic")

    def approved(self):
        self.opened()
        self.act("reviewer", "approve", 2, "--head", self.hub.head)

    def test_whole_cycle_uses_each_role_and_cleans_up(self):
        self.opened()
        self.assertEqual(self.hub.items[2]["body"], "Closes #1\n\n说明")
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.act("reviewer", "request-changes", 2, "--head", self.hub.head)
        self.hub.thread("ccx-agent-reviewer")
        self.act("lead", "release", 2, body=False, refused="has not approved the current head")
        self.act("lead", "return", 2)
        self.hub.local = "b" * 40
        self.act("implementer", "submit", 2)
        self.assertIn("b" * 40, self.hub.comments[2][-1]["body"])
        self.act("reviewer", "approve", 2, "--head", "a" * 40, refused="the head is now")
        self.act("reviewer", "approve", 2, "--head", "b" * 40)
        self.act("lead", "release", 2, body=False)
        self.assertTrue(self.hub.threads[0]["isResolved"])
        self.assertEqual(self.hub.status(2), ["status:approved"])
        self.act("lead", "merge", 2)
        self.assertEqual((self.hub.items[1]["state"], self.hub.items[1]["labels"]), ("closed", [{"name": "bug"}]))
        self.assertEqual((self.hub.status(2), self.hub.branches), ([], {}))
        writers = {path.rsplit("/", 1)[-1]: role for role, _, path, _ in self.hub.writes}
        self.assertEqual((writers["pulls"], writers["reviews"], writers["merge"]), ("implementer", "reviewer", "lead"))

    def test_role_may_only_take_its_own_actions(self):
        for role, action in (("reviewer", "merge"), ("implementer", "approve"), ("lead", "claim")):
            with self.subTest(role=role), redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit):
                head = ["--head", self.hub.head] if action == "approve" else []
                body = [] if action == "claim" else ["--body-file", str(self.text)]
                self.module.main([role, action, "2", *head, *body])
            self.assertIn(f"{action} is done by the", err.getvalue())
        self.assertEqual(self.hub.writes, [])

    def test_claim_continues_only_its_own_issue(self):
        self.act("implementer", "claim", 1, body=False)
        writes = len(self.hub.writes)
        self.act("implementer", "claim", 1, body=False)
        self.assertEqual(len(self.hub.writes), writes)
        self.hub.comments[1] = [{"user": {"login": "someone-else"}}]
        self.act("implementer", "claim", 1, body=False, refused="was not claimed by")

    def test_push_needs_a_committed_feature_branch(self):
        self.act("implementer", "claim", 1, body=False)
        for change, message in (({"branch": "main"}, "switch to a feature branch"), ({"branch": ""}, "detached"),
                                ({"status": " M file"}, "commit the changes first")):
            with self.subTest(change=change), patch.dict(self.checkout, change):
                self.act("implementer", "open", 1, "--base", "main", "--title", "feat: Topic", refused=message)
        self.act("implementer", "open", 1, "--base", "main", "--title", "feat: Topic")
        self.act("lead", "return", 2)
        with patch.dict(self.checkout, {"branch": "other"}):
            self.act("implementer", "submit", 2, refused="switch to feat/topic")
        self.hub.items[2]["user"] = {"login": "someone-else"}
        self.act("implementer", "submit", 2, refused="was not opened by")

    def test_only_the_latest_reviewer_verdict_on_the_current_head_releases(self):
        self.opened()
        self.hub.review("someone-else", "APPROVED", self.hub.head)
        self.hub.review("ccx-agent-reviewer", "APPROVED", self.hub.head)
        self.hub.review("reviewer", "APPROVED", "older")
        self.act("lead", "release", 2, body=False, refused="has not approved")
        self.hub.review("reviewer", "APPROVED", self.hub.head)
        self.hub.review("reviewer", "CHANGES_REQUESTED", self.hub.head)
        self.act("lead", "release", 2, body=False, refused="has not approved")

    def test_merge_stops_on_new_commits_open_threads_and_checks(self):
        self.approved()
        self.act("lead", "merge", 2, refused="merge needs status:approved")
        self.act("lead", "release", 2, body=False)
        head, self.hub.head = self.hub.head, "c" * 40
        self.act("lead", "merge", 2, refused="has not approved the current head")
        self.hub.head = head
        self.hub.thread("maintainer", kind="User")
        self.act("lead", "merge", 2, refused="unresolved review threads")
        self.hub.threads.clear()
        for conclusion in ("failure", None):
            self.hub.checks = [{"name": "tests", "conclusion": conclusion}]
            self.act("lead", "merge", 2, refused="checks have not passed: tests")
        self.hub.checks = [{"name": "tests", "conclusion": "success"}]
        self.act("lead", "merge", 2)

    def test_release_leaves_threads_of_other_people_open(self):
        self.approved()
        self.hub.thread("ccx-agent-reviewer")
        self.hub.thread("ccx-agent-reviewer", kind="User")
        self.act("lead", "release", 2, body=False)
        self.assertEqual([thread["isResolved"] for thread in self.hub.threads], [True, False])

    def test_interrupted_merge_finishes_its_cleanup(self):
        self.approved()
        self.act("lead", "release", 2, body=False)
        real = self.hub.api

        def interrupted(role, method, path, body=None):
            if path == f"{BASE}/issues/1" and method == "PATCH":
                raise self.module.Refused("connection lost")
            return real(role, method, path, body)

        with patch.object(self.module, "api", interrupted), redirect_stderr(StringIO()):
            self.assertEqual(self.module.main(["lead", "merge", "2", "--body-file", str(self.text)]), 1)
        self.assertTrue(self.hub.merged)
        self.hub.branches["feat/topic"] = "moved"
        self.act("lead", "merge", 2)
        self.assertEqual(self.hub.items[1]["state"], "closed")
        self.assertEqual(self.hub.branches, {"feat/topic": "moved"})

    def test_blocked_item_resumes_in_a_status_that_fits(self):
        self.act("implementer", "block", 1)
        self.assertEqual(self.hub.status(1), ["status:blocked"])
        self.act("implementer", "block", 1, refused="has status:blocked")
        self.act("lead", "unblock", 1, "--to", "review", refused="--to must be in-progress or ready")
        self.act("lead", "unblock", 1, "--to", "ready")
        self.assertEqual(self.hub.status(1), ["status:ready"])

    def test_comment_keeps_the_status(self):
        self.act("implementer", "comment", 1)
        self.assertEqual(self.hub.comments[1][-1]["body"], "说明")
        self.assertEqual(self.hub.status(1), ["status:ready"])
        self.act("reviewer", "comment", 1, refused="on pull requests only")

    def test_empty_text_is_refused(self):
        self.text.write_text(" \n", encoding="utf-8")
        self.act("lead", "create", "--title", "Topic", refused="is empty")

    def test_every_command_in_the_workflows_is_valid(self):
        commands = []
        for role in ("lead", "implementer", "reviewer"):
            text = (CONFIG / f"{role}.md").read_text(encoding="utf-8")
            found = re.findall(r"`python3 \.github/agent-control/act\.py ([^`]+)`", text)
            self.assertTrue(found)
            commands += [(role, command) for command in found]
        commands += [("lead", command) for command in re.findall(
            r"`python3 \.github/agent-control/act\.py ([^`]+)`", (CONFIG / "github-skills.md").read_text(encoding="utf-8"))]
        for role, command in commands:
            with self.subTest(command=command):
                values = ["1" if word == "N" else "ready" if word == "STATUS" else word for word in shlex.split(command)]
                self.assertEqual(self.module.parse(values).role, role)


if __name__ == "__main__":
    unittest.main()
