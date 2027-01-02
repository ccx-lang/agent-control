from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_control._apps.github import action_retry
from agent_control._apps.github import github_app


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".agent-control/github"
PROJECT = json.loads((CONFIG / "apps.json").read_text(encoding="utf-8"))
REPO = "ccx-lang/agent-control"
BASE = f"repos/{REPO}"


def bot(role):
    return f"{PROJECT[role]['slug']}[bot]"


class FakeGitHub:
    """The parts of GitHub that act.py uses, for one Issue (#1) and one pull request (#2)."""

    def __init__(self):
        self.items = {1: {"number": 1, "state": "open", "title": "Issue", "body": "", "user": {"login": bot("lead")},
                          "labels": [{"name": "bug"}, {"name": "status:ready"}]}}
        self.head = "a" * 40
        self.merged = False
        self.comments = {1: [], 2: []}
        self.reviews = []
        self.timeline = []
        self.issue_timeline = {1: []}
        self.threads = []
        self.checks = []
        self.commit_status = {"total_count": 0, "state": "pending"}
        self.more_threads = False
        self.branches = {"feat/topic": self.head}
        self.writes = []

    def status(self, number):
        return [label["name"] for label in self.items[number]["labels"] if label["name"].startswith("status:")]

    def event(self, name, *, number=2, **fields):
        history = self.timeline if number == 2 else self.issue_timeline.setdefault(number, [])
        history.append({"id": len(history) + 20, "event": name,
                        "created_at": "2026-12-31T00:00:02Z", **fields})

    def api(self, role, method, path, body=None):
        path, _, query = path.partition("?")
        if path == "graphql":
            return self.graphql(role, body)
        if method != "GET":
            self.writes.append((role, method, path, body))
        path = path.removeprefix(BASE)
        if (method, path) == ("GET", ""):
            return {"default_branch": "main"}
        if (method, path) == ("GET", "/issues"):
            return [item for item in self.items.values() if item["state"] == "open" or "state=all" in query]
        if method == "GET" and (match := re.fullmatch(r"/issues/(\d+)/timeline", path)):
            number = int(match[1])
            return self.timeline if number == 2 else self.issue_timeline.get(number, [])
        if (method, path) == ("POST", "/issues"):
            number = max(self.items.keys() | {2}) + 1
            self.items[number] = {"number": number, "state": "open", "title": body["title"], "body": body["body"],
                                  "user": {"login": bot(role)}, "labels": []}
            self.comments[number] = []
            return self.items[number]
        if (method, path) == ("GET", "/pulls"):
            return [self.pull()] if 2 in self.items and self.items[2]["state"] == "open" else []
        if (method, path) == ("POST", "/pulls"):
            self.items[2] = {"number": 2, "state": "open", "title": body["title"], "body": body["body"], "labels": [],
                             "user": {"login": bot(role)}, "pull_request": {"merged_at": None}}
            return self.pull(body["base"])
        if match := re.fullmatch(r"/issues/(\d+)", path):
            item = self.items[int(match[1])]
            item.update(body or {})
            return item
        if match := re.fullmatch(r"/issues/(\d+)/labels", path):
            number = int(match[1])
            previous = {entry["name"] for entry in self.items[number]["labels"]}
            for label in set(body["labels"]) - previous:
                self.event("labeled", number=number, label={"name": label}, actor={"login": bot(role)})
            self.items[number]["labels"] = [{"name": name} for name in body["labels"]]
            return None
        if method == "DELETE" and (match := re.fullmatch(r"/issues/(\d+)/labels/status%3Aready", path)):
            item = self.items[int(match[1])]
            item["labels"] = [label for label in item["labels"] if label["name"] != "status:ready"]
            return item["labels"]
        if match := re.fullmatch(r"/issues/(\d+)/comments", path):
            comments = self.comments[int(match[1])]
            if method == "GET":
                return comments
            entry = {"user": {"login": bot(role)}, "body": body["body"]}
            if match[1] == "2":
                self.event("commented", **entry)
            return comments.append(entry)
        if path == "/pulls/2":
            if method == "PATCH":
                self.items[2].update(body)
            return self.pull()
        if path == "/pulls/2/reviews":
            if method == "GET":
                return self.reviews
            state = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}[body["event"]]
            return self.review(role, state, body["commit_id"], body["body"])
        if path == "/pulls/2/merge":
            assert body["sha"] == self.head
            self.merged = True
            self.items[2]["state"] = "closed"
            self.items[2]["pull_request"]["merged_at"] = "2026-12-30T00:00:00Z"
            return None
        if path.startswith("/git/matching-refs/heads/"):
            prefix = path.removeprefix("/git/matching-refs/heads/")
            return [{"ref": f"refs/heads/{name}", "object": {"sha": sha}}
                    for name, sha in self.branches.items() if name.startswith(prefix)]
        if method == "DELETE" and path.startswith("/git/refs/heads/"):
            return self.branches.pop(path.removeprefix("/git/refs/heads/")) and None
        if path == f"/commits/{self.head}/status":
            return self.commit_status
        raise AssertionError(f"unexpected GitHub call: {method} {path}")

    def pull(self, base="main"):
        return {**self.items[2], "merged": self.merged, "base": {"ref": base},
                "head": {"sha": self.head, "ref": "feat/topic", "repo": {"full_name": REPO.title()}}}

    def review(self, role, state, commit, body=None):
        review_id = len(self.reviews) + 500
        entry = {"id": review_id, "html_url": f"https://github.com/{REPO}/pull/2#pullrequestreview-{review_id}",
                 "user": {"login": bot(role) if role in {"lead", "reviewer"} else role},
                 "state": state, "commit_id": commit, "submitted_at": "2026-12-31T00:00:02Z"}
        if body is not None:
            entry["body"] = body
        self.reviews.append(entry)
        self.event("reviewed", **{**entry, "state": state.lower()})
        return entry

    def graphql(self, role, body):
        if "mutation" in body["query"]:
            next(entry for entry in self.threads if entry["id"] == body["variables"]["id"])["isResolved"] = True
            self.writes.append((role, "POST", "graphql", body))
            return None
        return {"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": self.more_threads}, "nodes": self.threads}}}}}

    def thread(self, name, kind="Bot"):
        self.threads.append({"id": f"thread-{len(self.threads)}", "isResolved": False, "comments": {"nodes": [
            {"author": {"__typename": kind, "login": name}, "url": f"https://example.test/{len(self.threads)}"}]}})

    def run(self, role, command, body=None):
        return json.dumps([{"check_runs": self.checks}])


class GitHubActionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        checkout = Path(temporary.name).resolve()
        original = Path.cwd()
        os.chdir(checkout)
        self.addCleanup(os.chdir, original)
        self.text = checkout / "text.md"
        self.text.write_text("说明\n", encoding="utf-8")
        apps = patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True)
        apps.start()
        self.addCleanup(apps.stop)
        from agent_control._apps.github import act

        self.module = act
        self.hub = FakeGitHub()
        self.hub.local = self.hub.head
        self.checkout = {"branch": "feat/topic", "status": ""}
        self.real_run = self.module.run
        for module, name, value in ((act, "REPO", REPO), (act, "api", self.hub.api), (act, "run", self.hub.run),
                                    (act, "git", self.git), (act, "verify_checkout", lambda directory: None),
                                    (act, "state_path", lambda args: checkout / f"{args.role}.sqlite3"),
                                    (act, "environment", lambda role: {"GH_TOKEN": role}),
                                    (subprocess, "run", self.push)):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, command, *arguments, env=None):
        if command == "rev-parse":
            return self.hub.local if arguments == ("HEAD",) else f".git/{arguments[1]}"
        if command == "branch":
            return self.checkout["branch"]
        if "status" in arguments:
            return self.checkout["status"]
        return ""

    def push(self, command, *, env, **options):
        self.assertEqual(command[2:4], ["push", f"https://github.com/{REPO}.git"])
        self.assertEqual(command[-1], f"{self.hub.local}:refs/heads/feat/topic")
        self.hub.head = self.hub.local
        self.hub.branches["feat/topic"] = self.hub.local
        self.hub.writes.append((env["GH_TOKEN"], "push", command[-1], None))
        return subprocess.CompletedProcess(command, 0, "", "")

    def act(self, *arguments, refused=None, body=True):
        arguments = [str(value) for value in arguments] + (["--body-file", str(self.text)] if body else [])
        out, err = StringIO(), StringIO()
        writes = len(self.hub.writes)
        with patch.dict(os.environ, {"AGENT_CONTROL_REPO": REPO}), redirect_stdout(out), redirect_stderr(err):
            code = self.module.main(arguments)
        if refused:
            self.assertEqual(code, 1, out.getvalue())
            self.assertIn(refused, err.getvalue())
            self.assertEqual(self.hub.writes[writes:], [], "a refused action changed GitHub")
            return None
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def interrupted(self, *arguments, method, path):
        """Run an action whose first matching request fails."""
        real = self.hub.api

        def api(role, verb, target, body=None):
            if (verb, target) == (method, f"{BASE}{path}"):
                raise self.module.Refused("connection lost")
            return real(role, verb, target, body)

        with patch.object(self.module, "api", api), redirect_stderr(StringIO()) as err:
            self.assertEqual(self.module.main([str(value) for value in arguments]), 1)
        self.assertIn("connection lost", err.getvalue())

    def opened(self):
        self.act("implementer", "claim", 1, body=False)
        self.act("implementer", "open", 1, "--base", "main", "--title", "feat: Topic")

    def approved(self):
        self.opened()
        self.act("reviewer", "approve", 2, "--head", self.hub.head)

    def test_inspect_reads_discussion_and_review_with_the_requested_app(self):
        self.opened()
        inline_comment = {"path": "README.md", "line": 3, "body": "Explain the result."}
        self.hub.comments[1].append({"body": "Issue discussion"})
        self.hub.review("reviewer", "APPROVED", self.hub.head)
        original = self.hub.api
        writes = self.hub.writes.copy()

        def read(role, method, path, body=None):
            self.assertEqual((role, method, body), ("reviewer", "GET", None))
            if path == f"{BASE}/pulls/2/comments?per_page=100":
                return [inline_comment]
            return original(role, method, path, body)

        with patch.object(self.module, "api", side_effect=read):
            issue = self.act("reviewer", "inspect", 1, body=False)
            pull = self.act("reviewer", "inspect", 2, body=False)
        self.assertEqual(issue["item"]["kind"], "issue")
        self.assertEqual(issue["comments"][-1]["body"], "Issue discussion")
        self.assertEqual(pull["item"]["kind"], "pull")
        self.assertEqual(pull["reviews"][0]["commit_id"], self.hub.head)
        self.assertEqual(pull["inline_comments"], [inline_comment])
        self.assertEqual(self.hub.writes, writes)

    def test_inspect_projects_discussion_fields_and_prints_unicode(self):
        self.opened()
        self.hub.items[2].update(title="待复核", body="说明", html_url="https://example.test/pull/2", node_id="internal")
        discussion = {"body": "请再核对", "user": {"login": bot("reviewer"), "id": 42},
                      "html_url": "https://example.test/note", "url": "https://api.example.test/note"}
        self.hub.comments[2].append(discussion)
        self.hub.reviews.append({**discussion, "state": "CHANGES_REQUESTED", "commit_id": self.hub.head})
        inline = {**discussion, "path": "README.md", "line": None, "original_line": 4, "diff_hunk": "unneeded"}
        original = self.hub.api

        def read(role, method, path, body=None):
            if path == f"{BASE}/pulls/2/comments?per_page=100":
                return [inline]
            return original(role, method, path, body)

        with patch.object(self.module, "api", side_effect=read), redirect_stdout(StringIO()) as out:
            self.assertEqual(self.module.main(["reviewer", "inspect", "2"]), 0)
        self.assertIn("待复核", out.getvalue())
        self.assertIn("请再核对", out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["item"], {
            "kind": "pull", "number": 2, "state": "open", "status": "status:review",
            "title": "待复核", "body": "说明", "url": "https://example.test/pull/2",
            "author": bot("implementer"), "head": self.hub.head,
        })
        note = {"body": "请再核对", "author": bot("reviewer"), "url": "https://example.test/note"}
        self.assertEqual(result["comments"], [note])
        self.assertEqual(result["reviews"], [{**note, "state": "CHANGES_REQUESTED", "commit_id": self.hub.head}])
        self.assertEqual(result["inline_comments"], [{**note, "path": "README.md", "line": None, "original_line": 4}])

    def test_whole_cycle_uses_each_role_and_cleans_up(self):
        self.opened()
        self.assertEqual(self.hub.items[2]["body"], "Closes #1\n\n说明")
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.act("reviewer", "request-changes", 2, "--head", self.hub.head)
        self.hub.thread(PROJECT["reviewer"]["slug"])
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
        for role, action in (("reviewer", "merge"), ("implementer", "approve"), ("lead", "claim"),
                             ("reviewer", "cancel"), ("lead", "stop")):
            with self.subTest(role=role), redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit):
                head = ["--head", self.hub.head] if action == "approve" else []
                body = [] if action in {"claim", "stop"} else ["--body-file", str(self.text)]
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
                                ({"branch": "release"}, "switch to a feature branch"),
                                ({"status": " M file"}, "commit the changes first")):
            with self.subTest(change=change), patch.dict(self.checkout, change):
                base = "release" if change.get("branch") == "release" else "main"
                self.act("implementer", "open", 1, "--base", base, "--title", "feat: Topic", refused=message)
        with patch.dict(self.checkout, {"branch": "main"}):
            self.act("implementer", "open", 1, "--base", "release", "--title", "feat: Topic",
                     refused="switch to a feature branch")
        self.act("implementer", "open", 1, "--base", "main", "--title", "feat: Topic")
        self.act("lead", "return", 2)
        with patch.dict(self.checkout, {"branch": "other"}):
            self.act("implementer", "submit", 2, refused="switch to feat/topic")
        self.hub.items[2]["user"] = {"login": "someone-else"}
        self.act("implementer", "submit", 2, refused="was not opened by")

    def test_only_the_latest_reviewer_verdict_on_the_current_head_releases(self):
        self.opened()
        self.hub.review("someone-else", "APPROVED", self.hub.head)
        self.hub.review(PROJECT["reviewer"]["slug"], "APPROVED", self.hub.head)
        self.hub.review("reviewer", "APPROVED", "older")
        self.act("lead", "release", 2, body=False, refused="has not approved")
        self.hub.review("reviewer", "APPROVED", self.hub.head)
        self.hub.review("reviewer", "CHANGES_REQUESTED", self.hub.head)
        self.act("lead", "release", 2, body=False, refused="has not approved")
        self.hub.reviews[-1]["state"] = "DISMISSED"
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
        self.hub.commit_status = {"total_count": 40, "state": "pending"}
        self.act("lead", "merge", 2, refused="commit status pending")
        self.hub.commit_status["state"] = "success"
        self.hub.more_threads = True
        self.act("lead", "merge", 2, refused="more than 100 review threads")
        self.hub.more_threads = False
        self.act("lead", "merge", 2)

    def test_release_leaves_threads_of_other_people_open(self):
        self.approved()
        self.hub.thread(PROJECT["reviewer"]["slug"])
        self.hub.thread(PROJECT["reviewer"]["slug"], kind="User")
        self.act("lead", "release", 2, body=False)
        self.assertEqual([thread["isResolved"] for thread in self.hub.threads], [True, False])

    def test_interrupted_merge_finishes_its_cleanup_once(self):
        self.approved()
        self.act("lead", "release", 2, body=False)
        self.interrupted("lead", "merge", 2, "--body-file", self.text, method="PATCH", path="/issues/1")
        self.assertTrue(self.hub.merged)
        self.act("lead", "merge", 2)
        self.assertEqual((self.hub.items[1]["state"], self.hub.status(2), self.hub.branches), ("closed", [], {}))
        self.hub.items[1]["state"] = "open"
        self.act("lead", "merge", 2, refused="already merged and cleaned up")

    def test_merge_deletes_only_its_own_unchanged_branch(self):
        self.approved()
        self.act("lead", "release", 2, body=False)
        self.hub.branches = {"feat/topic": "moved", "feat/topic-2": self.hub.head}
        self.act("lead", "merge", 2)
        self.assertEqual(self.hub.branches, {"feat/topic": "moved", "feat/topic-2": self.hub.head})

    def test_merge_keeps_the_branch_of_a_fork(self):
        self.approved()
        self.act("lead", "release", 2, body=False)
        real = self.hub.pull
        with patch.object(self.hub, "pull", lambda: {**real(), "head": {**real()["head"], "repo": {"full_name": "a/b"}}}):
            self.act("lead", "merge", 2)
        self.assertIn("feat/topic", self.hub.branches)

    def test_interrupted_claim_and_open_can_be_repeated(self):
        self.interrupted("implementer", "claim", 1, method="POST", path="/issues/1/comments")
        self.act("implementer", "claim", 1, body=False)
        self.act("implementer", "claim", 1, body=False)
        opening = ("implementer", "open", 1, "--base", "main", "--title", "feat: Topic")
        self.interrupted(*opening, "--body-file", self.text, method="PUT", path="/issues/2/labels")
        self.assertEqual(self.hub.status(2), [])
        for change in ({"user": {"login": "someone-else"}}, {"body": "Closes #7"}):
            with self.subTest(change=change), patch.dict(self.hub.items[2], change):
                self.act(*opening, refused="already has pull request #2")
        self.act(*opening)
        self.assertEqual(self.hub.status(2), ["status:review"])
        self.assertEqual([path for _, method, path, _ in self.hub.writes if (method, path) == ("POST", f"{BASE}/pulls")],
                         [f"{BASE}/pulls"])
        self.act(*opening, refused="already has pull request #2")
        with patch.dict(self.checkout, {"branch": ""}):
            self.act(*opening, refused="HEAD is detached")

    def test_lead_queues_issues_opens_only_one_and_takes_back_ready_work(self):
        self.hub.items[1]["labels"] = [{"name": "bug"}]
        created = self.act("lead", "create", "--title", "Later")
        second = created["number"]
        self.assertIsNone(created["status"])
        self.assertEqual(self.hub.status(second), [])
        queue = self.act("lead", "queue", body=False)
        self.assertEqual([row["number"] for row in queue["queued"]], [1, second])
        self.act("lead", "ready", second, body=False)
        self.act("lead", "ready", 1, body=False, refused=f"#{second}")
        self.act("lead", "take-back", second, body=False)
        self.assertEqual(self.hub.items[second]["state"], "open")
        self.assertFalse(any(label.startswith("status:") for label in self.hub.status(second)))
        self.act("lead", "ready", 1, body=False)
        self.act("implementer", "claim", 1, body=False)
        self.act("lead", "take-back", 1, body=False, refused="status:ready")
        self.act("lead", "ready", second, body=False, refused="#1")

    def test_blocked_issue_releases_the_lane_until_it_can_resume(self):
        self.act("implementer", "claim", 1, body=False)
        self.act("implementer", "block", 1)
        second = self.act("lead", "create", "--title", "Later")["number"]
        self.act("lead", "ready", second, body=False)
        self.assertEqual(self.hub.status(1), ["status:blocked"])
        self.act("lead", "unblock", 1, "--to", "in-progress", refused=f"#{second}")
        self.act("lead", "take-back", second, body=False)
        self.act("lead", "unblock", 1, "--to", "in-progress")
        self.assertEqual(self.hub.status(1), ["status:in-progress"])

    def test_take_back_only_deletes_ready_label(self):
        api = self.hub.api

        def concurrent_label(role, method, path, body=None):
            if method == "DELETE" and path == f"{BASE}/issues/1/labels/status%3Aready":
                self.hub.items[1]["labels"].append({"name": "documentation"})
            return api(role, method, path, body)

        with patch.object(self.module, "api", side_effect=concurrent_label):
            self.act("lead", "take-back", 1, body=False)
        self.assertEqual([label["name"] for label in self.hub.items[1]["labels"]], ["bug", "documentation"])

    def test_items_in_an_unexpected_state_are_refused(self):
        self.act("lead", "ready", 1, body=False, refused="already has status:ready")
        self.act("lead", "release", 1, body=False, refused="#1 is not a pull request")
        self.hub.items[1]["labels"].append({"name": "status:blocked"})
        self.act("implementer", "claim", 1, body=False, refused="status:ready, status:blocked")
        self.hub.items[1].update(labels=[{"name": "status:ready"}], state="closed")
        self.act("implementer", "claim", 1, body=False, refused="is closed")

    def test_reviewer_cannot_review_its_own_pull_request(self):
        self.opened()
        self.hub.items[2]["user"] = {"login": bot("reviewer")}
        self.act("reviewer", "approve", 2, "--head", self.hub.head, refused="its own pull request")

    def test_commands_run_with_the_token_of_the_role(self):
        completed = subprocess.CompletedProcess([], 0, "{}", "")
        with patch.object(self.module, "environment", lambda role: {"GH_TOKEN": f"token of {role}"}), \
                patch.object(subprocess, "run", return_value=completed) as run:
            self.real_run("reviewer", ["gh", "api", "user"])
        self.assertEqual(run.call_args.kwargs["env"], {"GH_TOKEN": "token of reviewer"})
        with patch.object(self.module, "environment", side_effect=RuntimeError("no private key")), \
                patch.object(subprocess, "run") as run, self.assertRaisesRegex(RuntimeError, "no private key"):
            self.real_run("reviewer", ["gh", "api", "user"])
        run.assert_not_called()

    def test_blocked_item_resumes_in_a_status_that_fits(self):
        self.act("implementer", "block", 1)
        self.assertEqual(self.hub.status(1), ["status:blocked"])
        self.act("implementer", "block", 1, refused="has status:blocked")
        self.act("lead", "unblock", 1, "--to", "review", refused="--to must be in-progress or ready")
        self.act("lead", "unblock", 1, "--to", "ready")
        self.assertEqual(self.hub.status(1), ["status:ready"])

    def test_cancel_closes_ready_and_blocked_issues_and_preserves_other_labels(self):
        for status in ("status:ready", "status:blocked"):
            with self.subTest(status=status):
                issue = self.hub.items[1]
                issue.update(state="open", labels=[{"name": "bug"}, {"name": status}])
                self.act("lead", "cancel", 1)
                self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "not_planned"))
                self.assertEqual(issue["labels"], [{"name": "bug"}])
                self.assertIn("说明", self.hub.comments[1][-1]["body"])
                self.act("implementer", "stop", 1, body=False, refused="not awaiting acknowledgment")

    def test_cancel_claimed_issue_keeps_label_until_stop(self):
        self.act("implementer", "claim", 1, body=False)
        self.act("lead", "cancel", 1)
        self.assertEqual(self.hub.status(1), ["status:in-progress"])
        self.act("implementer", "open", 1, "--base", "main", "--title", "feat: Topic", refused="is closed")
        self.act("implementer", "stop", 1, body=False)
        self.assertEqual(self.hub.items[1]["labels"], [{"name": "bug"}])
        self.act("implementer", "stop", 1, body=False, refused="not awaiting acknowledgment")
        writes = list(self.hub.writes)
        self.act("lead", "cancel", 1)
        self.assertEqual(self.hub.writes, writes)

    def test_cancel_records_reason_once_for_a_manual_close_awaiting_stop(self):
        self.act("implementer", "claim", 1, body=False)
        self.hub.items[1].update(state="closed", state_reason="not_planned")

        self.act("lead", "cancel", 1)
        self.act("lead", "cancel", 1)

        self.assertEqual(self.hub.status(1), ["status:in-progress"])
        note = self.hub.comments[1][-1]
        self.assertEqual(note["user"], {"login": bot("lead")})
        self.assertEqual(self.module.without_marker(note["body"]), self.module.handoff_text("撤回原因\n\n说明"))
        self.assertEqual(len(self.hub.comments[1]), 2)

    def test_cancel_returned_pull_closes_it_and_keeps_label_until_stop(self):
        self.opened()
        self.act("lead", "return", 2)
        self.act("lead", "cancel", 2)
        self.assertEqual((self.hub.items[2]["state"], self.hub.status(2)), ("closed", ["status:changes"]))
        self.assertFalse(self.hub.merged)
        self.assertEqual(self.hub.items[1]["state"], "open")
        self.act("implementer", "submit", 2, refused="is closed")
        self.act("implementer", "stop", 2, body=False)
        self.assertEqual(self.hub.status(2), [])

    def test_cancel_resumes_after_the_comment_or_closure(self):
        action = ("lead", "cancel", 1, "--body-file", self.text)
        self.interrupted(*action, method="PATCH", path="/issues/1")
        self.assertEqual(self.hub.items[1]["state"], "open")
        self.interrupted(*action, method="PUT", path="/issues/1/labels")
        self.assertEqual(self.hub.items[1]["state"], "closed")
        self.assertEqual(self.hub.status(1), ["status:ready"])
        self.act("lead", "cancel", 1)
        self.assertEqual((len(self.hub.comments[1]), self.hub.status(1)), (1, []))

    def test_stop_can_confirm_a_manual_close_as_not_planned(self):
        self.act("implementer", "claim", 1, body=False)
        self.hub.items[1].update(state="closed", state_reason="not_planned")
        self.act("implementer", "stop", 1, body=False)
        self.assertEqual(self.hub.status(1), [])

    def test_stop_records_an_optional_note_once_before_clearing_the_label(self):
        self.act("implementer", "claim", 1, body=False)
        self.act("lead", "cancel", 1)
        before = len(self.hub.comments[1])

        self.interrupted("implementer", "stop", 1, "--body-file", self.text,
                         method="PUT", path="/issues/1/labels")
        self.assertEqual(self.hub.status(1), ["status:in-progress"])
        self.assertEqual(len(self.hub.comments[1]), before + 1)
        note = self.hub.comments[1][-1]
        self.assertEqual(note["user"], {"login": bot("implementer")})
        self.assertIn("说明", note["body"])
        self.hub.comments[1].append({"body": "Another comment during the retry"})

        self.act("implementer", "stop", 1)
        self.assertEqual(self.hub.comments[1].count(note), 1)
        self.assertEqual(len(self.hub.comments[1]), before + 2)
        self.assertEqual(self.hub.status(1), [])

    def test_stop_refuses_open_completed_merged_and_foreign_items(self):
        self.opened()
        self.act("implementer", "stop", 1, body=False, refused="not awaiting acknowledgment")
        self.hub.items[1].update(state="closed", state_reason="completed")
        self.act("lead", "cancel", 1, refused="already closed as completed")
        self.act("implementer", "stop", 1, body=False, refused="not awaiting acknowledgment")
        pull = self.hub.items[2]
        pull.update(state="closed", labels=[{"name": "status:changes"}], user={"login": "someone-else"})
        self.act("implementer", "stop", 2, body=False, refused="not awaiting acknowledgment")
        pull.update(user={"login": bot("implementer")}, pull_request={"merged_at": "2026-12-30T00:00:00Z"})
        self.hub.merged = True
        self.act("lead", "cancel", 2, refused="already merged")
        self.act("implementer", "stop", 2, body=False, refused="not awaiting acknowledgment")

    def test_comment_keeps_the_status(self):
        self.act("implementer", "comment", 1)
        self.assertEqual(self.module.without_marker(self.hub.comments[1][-1]["body"]), "说明")
        self.assertEqual(self.hub.status(1), ["status:ready"])
        self.act("reviewer", "comment", 1, refused="on pull requests only")

    def test_review_returns_the_link_to_the_posted_review_even_after_a_lost_response(self):
        real_api = self.hub.api

        def lose_response(role, method, path, body=None):
            result = real_api(role, method, path, body)
            if (method, path) == ("POST", f"{BASE}/pulls/2/reviews"):
                raise OSError("review response lost")
            return result

        for action, event in (("approve", "APPROVE"), ("request-changes", "REQUEST_CHANGES")):
            for retry in (False, True):
                with self.subTest(action=action, retry=retry):
                    self.hub.__init__()
                    self.hub.local = self.hub.head
                    self.opened()
                    command = ("reviewer", action, "2", "--head", self.hub.head)
                    if retry:
                        args = [*command, "--body-file", str(self.text)]
                        with patch.object(self.module, "api", lose_response), redirect_stderr(StringIO()) as err:
                            self.assertEqual(self.module.main(args), 1)
                        self.assertIn("review response lost", err.getvalue())
                        self.assertEqual(len(self.hub.reviews), 1)
                    result = self.act(*command)
                    self.assertEqual(len(self.hub.reviews), 1)
                    self.assertEqual(self.hub.status(2), ["status:review"])
                    self.assertEqual(result, {
                        "action": action, "number": 2, "status": f"{event}; the lead continues",
                        "url": f"https://github.com/{REPO}/pull/2",
                        "review_url": self.hub.reviews[0]["html_url"],
                    })

    def test_retries_role_actions_after_losing_each_write_response(self):
        def clear_label():
            self.hub.items[1]["labels"] = [{"name": "bug"}]

        def returned():
            self.opened()
            self.act("lead", "return", 2)
            self.hub.local = "b" * 40

        def blocked():
            self.act("implementer", "block", 1)

        def withdrawn():
            self.act("implementer", "claim", 1, body=False)
            self.act("lead", "cancel", 1)

        def releasable():
            self.approved()
            self.hub.thread(PROJECT["reviewer"]["slug"])

        cases = [
            (None, ("lead", "create", "--title", "Another issue"), True),
            (clear_label, ("lead", "ready", 1), False),
            (None, ("lead", "take-back", 1), False),
            (None, ("implementer", "claim", 1), False),
            (lambda: self.act("implementer", "claim", 1, body=False),
             ("implementer", "open", 1, "--base", "main", "--title", "feat: Topic"), True),
            (returned, ("implementer", "submit", 2), True),
            (self.opened, ("reviewer", "approve", 2, "--head", "a" * 40), True),
            (self.opened, ("reviewer", "request-changes", 2, "--head", "a" * 40), True),
            (None, ("lead", "comment", 1), True),
            (self.opened, ("lead", "return", 2), True),
            (releasable, ("lead", "release", 2), False),
            (lambda: (self.approved(), self.act("lead", "release", 2, body=False)), ("lead", "merge", 2), True),
            (None, ("implementer", "block", 1), True),
            (blocked, ("lead", "unblock", 1, "--to", "ready"), True),
            (None, ("lead", "cancel", 1), True),
            (withdrawn, ("implementer", "stop", 1), True),
        ]

        def prepare(setup):
            self.hub.__init__()
            self.hub.local = self.hub.head
            if setup is not None:
                setup()

        def observed():
            return ({n: (row["state"], self.hub.status(n)) for n, row in self.hub.items.items()},
                    {n: len(comments) for n, comments in self.hub.comments.items()},
                    len(self.hub.reviews), self.hub.merged, self.hub.head, self.hub.branches.copy(),
                    [thread["isResolved"] for thread in self.hub.threads],
                    sum((method, path) == ("PUT", f"{BASE}/pulls/2/merge")
                        for _, method, path, _ in self.hub.writes))

        real_api = self.hub.api
        for setup, command, body in cases:
            prepare(setup)
            offset = len(self.hub.writes)
            expected = self.act(*command, body=body)
            write_count = len(self.hub.writes) - offset
            expected_state = observed()
            for index in range(1, write_count + 1):
                with self.subTest(action=command[1], after_write=index):
                    prepare(setup)
                    reached = len(self.hub.writes) + index

                    def lose_response():
                        if len(self.hub.writes) == reached:
                            raise OSError("network interrupted after write")

                    def api(role, method, path, payload=None):
                        before = len(self.hub.writes)
                        result = real_api(role, method, path, payload)
                        if len(self.hub.writes) != before:
                            lose_response()
                        return result

                    def push(*args, **kwargs):
                        result = self.push(*args, **kwargs)
                        lose_response()
                        return result

                    arguments = list(map(str, command))
                    if body:
                        arguments += ["--body-file", str(self.text)]
                    with patch.object(self.module, "api", api), patch("subprocess.run", push), redirect_stderr(StringIO()) as err:
                        self.assertEqual(self.module.main(arguments), 1)
                    self.assertIn("network interrupted after write", err.getvalue())
                    self.assertEqual(self.act(*command, body=body), expected)
                    self.assertEqual(observed(), expected_state)

    def test_same_comment_can_be_sent_again_after_a_successful_retry(self):
        command = ("lead", "comment", "1")
        api = self.hub.api

        def lose_response(role, method, path, body=None):
            result = api(role, method, path, body)
            if method == "POST":
                raise OSError("response lost")
            return result

        with patch.object(self.module, "api", lose_response), redirect_stderr(StringIO()) as err:
            self.assertEqual(self.module.main([*command, "--body-file", str(self.text)]), 1)
        self.assertIn("response lost", err.getvalue())
        self.act(*command)
        self.assertEqual(len(self.hub.comments[1]), 1)
        self.act(*command)
        self.assertEqual(len(self.hub.comments[1]), 2)

    def test_abandoned_release_does_not_block_releasing_the_next_head(self):
        self.approved()
        self.lose_label_response(("lead", "release", 2), "/issues/2/labels")
        self.assertEqual(self.hub.status(2), ["status:approved"])
        self.act("lead", "return", 2)
        self.hub.local = "b" * 40
        self.act("implementer", "submit", 2)
        self.act("reviewer", "approve", 2, "--head", self.hub.head)
        self.act("lead", "release", 2, body=False)
        self.assertEqual(self.hub.status(2), ["status:approved"])

    def test_abandoned_block_does_not_hide_a_new_explanation(self):
        self.lose_label_response(("implementer", "block", 1, "--body-file", self.text), "/issues/1/labels")
        self.assertEqual(self.hub.status(1), ["status:blocked"])
        self.act("lead", "unblock", 1, "--to", "ready")
        self.act("implementer", "block", 1)
        notes = [entry for entry in self.hub.comments[1] if entry["user"]["login"] == bot("implementer")]
        self.assertEqual(len(notes), 2)
        self.assertEqual(self.hub.status(1), ["status:blocked"])

    def lose_label_response(self, command, endpoint):
        api = self.hub.api

        def lose_response(role, method, path, body=None):
            result = api(role, method, path, body)
            if (method, path) == ("PUT", BASE + endpoint):
                raise OSError("label response lost")
            return result

        with patch.object(self.module, "api", lose_response), redirect_stderr(StringIO()) as err:
            self.assertEqual(self.module.main(list(map(str, command))), 1)
        self.assertIn("label response lost", err.getvalue())

    def test_abandoned_review_does_not_hide_a_new_verdict_on_the_same_head(self):
        self.opened()
        api = self.hub.api

        def lose_response(role, method, path, body=None):
            result = api(role, method, path, body)
            if (method, path) == ("POST", f"{BASE}/pulls/2/reviews"):
                raise OSError("review response lost")
            return result

        approve = ("reviewer", "approve", "2", "--head", self.hub.head)
        with patch.object(self.module, "api", lose_response), redirect_stderr(StringIO()) as err:
            self.assertEqual(self.module.main([*approve, "--body-file", str(self.text)]), 1)
        self.assertIn("review response lost", err.getvalue())
        self.act("reviewer", "request-changes", 2, "--head", self.hub.head)
        self.act(*approve)
        self.assertEqual([row["state"] for row in self.hub.reviews], ["APPROVED", "CHANGES_REQUESTED", "APPROVED"])

    def test_abandoned_commands_do_not_exhaust_the_retry_store(self):
        with patch.object(action_retry, "MAX_PENDING", 3):
            for number in range(3):
                self.text.write_text(f"Abandoned message {number}", encoding="utf-8")
                self.interrupted("lead", "comment", 1, "--body-file", self.text, method="POST",
                                 path="/issues/1/comments")
            self.text.write_text("New message", encoding="utf-8")
            self.act("lead", "comment", 1)
            self.act("lead", "take-back", 1, body=False)
            args = self.module.parse(["lead", "take-back", "1"])
            pending = self.module.state_path(args).with_suffix(".actions.json")
            self.assertEqual(len(json.loads(pending.read_text(encoding="utf-8"))), 2)
        self.assertEqual(len(self.hub.comments[1]), 1)
        self.assertEqual(self.hub.status(1), [])

    def test_only_active_role_commands_hold_the_retry_lock(self):
        args = self.module.parse(["lead", "comment", "1", "--body-file", str(self.text)])
        state = self.module.state_path(args).parent / "new-state-directory" / "lead.sqlite3"
        self.assertFalse(state.parent.exists())
        with patch.object(self.module, "state_path", return_value=state):
            with action_retry.action_attempt(state, {"action": "fixture"}):
                self.assertTrue(state.parent.is_dir())
                self.act("lead", "comment", 1, refused="another command is running")
            self.act("lead", "comment", 1)
        self.assertEqual(len(self.hub.comments[1]), 1)

    def fail_timeline(self):
        api = self.hub.api

        def read(role, method, path, body=None):
            if (method, path) == ("GET", f"{BASE}/issues/1/timeline?per_page=100"):
                raise OSError("timeline request lost")
            return api(role, method, path, body)

        return patch.object(self.module, "api", read)

    def test_timeline_failure_stops_before_the_first_comment(self):
        with self.fail_timeline():
            self.act("lead", "comment", 1, refused="timeline request lost")
        self.act("lead", "comment", 1)
        self.assertEqual(len(self.hub.comments[1]), 1)

    def test_timeline_failure_during_retry_preserves_an_applied_label(self):
        command = ("implementer", "block", 1)
        self.lose_label_response((*command, "--body-file", self.text), "/issues/1/labels")
        self.assertEqual(self.hub.status(1), ["status:blocked"])
        writes = self.hub.writes[:]
        with self.fail_timeline():
            self.act(*command, refused="timeline request lost")
        self.assertEqual(self.act(*command)["status"], "status:blocked")
        self.assertEqual(self.hub.writes, writes)
        self.assertEqual(len(self.hub.comments[1]), 1)

    def test_empty_text_is_refused(self):
        self.text.write_text(" \n", encoding="utf-8")
        self.act("lead", "create", "--title", "Topic", refused="is empty")

    def test_each_role_command_is_valid_and_documented_once(self):
        roles = ("lead", "implementer", "reviewer")
        pattern = r"`agent-control apps run github act ([^`]+)`"
        for role in roles:
            workflow = (CONFIG / f"{role}.md").read_text(encoding="utf-8")
            self.assertNotRegex(workflow, pattern)
        packaged = ROOT / "apps/github/config"
        guides = "\n".join((packaged / name).read_text(encoding="utf-8")
                           for name in ("github-skills.md", "listener.md"))
        commands = []
        for command in re.findall(pattern, guides):
            with self.subTest(command=command):
                values = ["1" if word == "N" else "ready" if word == "STATUS" else word for word in shlex.split(command)]
                for role in roles if values[0] == "ROLE" else (values[0],):
                    args = self.module.parse([role, *values[1:]])
                    commands.append((args.role, args.action))
        self.assertCountEqual(commands, [(role, action) for action, (allowed, *_rest) in self.module.ACTIONS.items()
                                         for role in allowed])


if __name__ == "__main__":
    unittest.main()
