from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import runpy
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from agent_control.engine import decide
from agent_control.runner import run
from agent_control.store import Store
from agent_control.workflow import load_application
from test_github_actions import FakeGitHub
from test_github_configuration import GitHubFixture, issue, label_event, pull


ROOT = Path(__file__).resolve().parents[1]
MIXED_CASE_ORIGIN = "Example/Rehearsal"
ALTERNATE = MIXED_CASE_ORIGIN.casefold()
ROLES = ("lead", "implementer", "reviewer")


class RepositorySelectionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.app = self.root / ".github" / "agent-control"
        copytree(ROOT / ".github", self.root / ".github")
        self.config = self.app / "apps.json"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(PYTHONPATH=str(ROOT), HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / ".config"),
                        AGENT_CONTROL_KEYS=str(self.root / "no-keys"))
        self.env.pop("AGENT_CONTROL_REPO", None)
        self.initialize_checkout(self.root, f"git@github.com:{MIXED_CASE_ORIGIN}.git")

    def initialize_checkout(self, directory, origin):
        directory.mkdir(exist_ok=True)
        for args in (("init", "-q"), ("remote", "add", "origin", origin)):
            subprocess.run(["git", *args], cwd=directory, env=self.env, timeout=5, check=True, capture_output=True)

    def command(self, *args, env=None, cwd=None):
        return subprocess.run([sys.executable, "-B", *args], cwd=cwd or self.root, env=env or self.env,
                              timeout=5, capture_output=True, text=True)

    def configure(self):
        self.config.write_text(json.dumps({
            role: {"slug": f"rehearsal-{role}", "client_id": f"TestClient{index}"}
            for index, role in enumerate(ROLES, 1)
        }), encoding="utf-8")

    def test_copied_apps_use_the_alternate_origin_without_a_repository_setting(self):
        control = str(self.app / "implementer.py")
        result = self.command("-m", "agent_control", control, "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(ALTERNATE, result.stderr)

    def test_copied_role_guides_link_to_their_listener_instructions(self):
        for role in ROLES:
            with self.subTest(role=role):
                guide = (self.app / f"{role}.md").read_text(encoding="utf-8")
                reference = re.search(r"\[运行监听\]\(([^)]+)\)", guide)
                self.assertIsNotNone(reference)
                target = self.app / reference[1].split("#", 1)[0]
                self.assertTrue(target.is_file(), target)
                listener = target.read_text(encoding="utf-8")
                self.assertIn("apps run github act ROLE state-path", listener)
                self.assertIn("apps run github role ROLE status --state STATE", listener)
                self.assertIn("--no-recovery", listener)

    def test_source_checkout_role_action_scripts_still_start_directly(self):
        path = ROOT / ".github" / "agent-control" / "act.py"
        for role in ROLES:
            with self.subTest(role=role):
                result = self.command(str(path), role, "state-path", cwd=ROOT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.strip().endswith(f"/{role}.sqlite3"))

    def test_state_path_for_copied_roles_is_repository_scoped_and_read_only(self):
        for role in ROLES:
            with self.subTest(role=role):
                result = self.command(str(self.app / "act.py"), role, "state-path")
                state = (self.root / ".local/state/agent-control" / ALTERNATE / f"{role}.sqlite3").resolve()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(state))
                self.assertIn(f"GitHub repository: {ALTERNATE} ({role})", result.stderr)
                self.assertFalse(state.parent.exists())
                status = self.command("-m", "agent_control", str(self.app / f"{role}.py"), "status", "--state", str(state))
                self.assertEqual(status.returncode, 0, status.stderr)
                self.assertEqual(json.loads(status.stdout), {"state": str(state), "running": False, "pid": None})
                self.assertFalse(state.parent.exists())

    def test_missing_repository_stops_before_an_app_can_sign(self):
        self.configure()
        subprocess.run(["git", "remote", "remove", "origin"], cwd=self.root, env=self.env,
                       timeout=5, check=True, capture_output=True)
        result = self.command(str(self.app / "act.py"), "implementer", "claim", "1",
                              env={**self.env, "AGENT_CONTROL_REPO": ALTERNATE})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("origin", result.stderr)
        self.assertNotIn("private key", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_conflicting_environment_stops_before_an_app_can_sign(self):
        self.configure()
        result = self.command(str(self.app / "github_app.py"), "implementer", "gh", "api", "user",
                              env={**self.env, "AGENT_CONTROL_REPO": "example/other"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGENT_CONTROL_REPO", result.stderr)
        self.assertIn(ALTERNATE, result.stderr)
        self.assertNotIn("private key", result.stderr)

    def test_conflicting_push_origin_stops_before_an_app_can_sign(self):
        self.configure()
        subprocess.run(["git", "remote", "set-url", "--push", "origin", "https://github.com/example/other.git"],
                       cwd=self.root, env=self.env, timeout=5, check=True, capture_output=True)
        result = self.command(str(self.app / "act.py"), "implementer", "claim", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Git origin push", result.stderr)
        self.assertIn(ALTERNATE, result.stderr)
        self.assertNotIn("private key", result.stderr)

    def test_act_stops_when_invoked_from_a_different_checkout(self):
        self.configure()
        other = self.root / "other"
        self.initialize_checkout(other, "https://github.com/example/other.git")
        for extra in ({}, {"GIT_DIR": str(self.root / ".git")}):
            with self.subTest(extra=extra):
                result = self.command(str(self.app / "act.py"), "implementer", "claim", "1", cwd=other,
                                      env={**self.env, **extra})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("example/other", result.stderr)
                self.assertIn(ALTERNATE, result.stderr)
                self.assertNotIn("expected one", result.stderr)

    def test_one_session_routes_the_same_issue_and_pr_numbers_to_two_checkouts(self):
        other_repo = "example/other"
        other = self.root / "other"
        self.initialize_checkout(other, f"https://github.com/{other_repo}.git")
        copytree(self.root / ".github", other / ".github")
        checkouts = {ALTERNATE: self.root, other_repo: other}
        received = {}
        hubs = {repo: FakeGitHub() for repo in checkouts}
        body = self.root / "comment.md"
        body.write_text("Handled in the repository from the notice.\n", encoding="utf-8")
        for hub in hubs.values():
            hub.items[2] = {**issue(2, "status:changes"), "pull_request": {}}
        cwd = Path.cwd()

        def enter(directory):
            os.chdir(directory)
            for module in ("github_app", "act", "control", "webhook"):
                sys.modules.pop(module, None)
            return directory / ".github" / "agent-control"

        def act(directory, repo, note, action, *options):
            actual_repo = next(name for name, path in checkouts.items() if path == directory)
            with patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()), \
                    patch.dict(os.environ, self.env, clear=True), redirect_stderr(StringIO()) as err:
                try:
                    entry = enter(directory) / "act.py"
                    sys.path.insert(0, str(entry.parent))
                    main = runpy.run_path(str(entry))["main"]
                    calls = []

                    def request(*args):
                        calls.append(args[2])
                        return hubs[actual_repo].api(*args)

                    number = note.get("issue", note.get("pull"))[1:]
                    with patch.dict(main.__globals__, {"api": request}), \
                            patch("test_github_actions.BASE", f"repos/{actual_repo}"), redirect_stdout(StringIO()):
                        code = main(["implementer", action, number, "--repo", repo, *options])
                finally:
                    os.chdir(cwd)
            return code, calls, err.getvalue()

        for repo, directory in checkouts.items():
            fixture = GitHubFixture(repo, issues=[issue(1, "status:ready")], pulls=[pull(2, "status:changes")],
                                    histories={1: [label_event(1, "status:ready")],
                                               2: [label_event(2, "status:changes")]})
            output = StringIO()
            with patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()), \
                    patch.dict(os.environ, self.env, clear=True):
                try:
                    app = load_application(enter(directory) / "implementer.py")
                    collect = app.controller.sources["github"].collect
                    with patch.dict(collect.__globals__, {"github": fixture, "QUERY_INTERVAL": 0}):
                        result = run(app, Store(directory / "state" / "implementer.sqlite3"), Event(),
                                     once=True, timeout=1, out=output)
                finally:
                    os.chdir(cwd)
            self.assertEqual(result, 0, output.getvalue())
            received[repo] = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertCountEqual([notice["message"] for notice in received[repo]],
                                  [{"repo": repo, "issue": "#1"}, {"repo": repo, "pull": "#2"}])

        all_notices = [notice for notices in received.values() for notice in notices]
        self.assertEqual(len({notice["task"] for notice in all_notices}), 4)
        for notice in all_notices:
            message = notice["message"]
            repo = message["repo"]
            directory = checkouts[repo]
            wrong_directory, = set(checkouts.values()) - {directory}
            action, options = ("claim", []) if "issue" in message else ("comment", ["--body-file", str(body)])
            code, calls, err = act(wrong_directory, repo, message, action, *options)
            self.assertEqual((code, calls), (1, []), err)
            self.assertIn(repo, err)
            self.assertIn(next(name for name, path in checkouts.items() if path == wrong_directory), err)
            code, calls, err = act(directory, repo.upper(), message, action, *options)
            self.assertEqual(code, 0, err)
            self.assertTrue(calls)
            self.assertTrue(all(path.startswith(f"repos/{repo}/") for path in calls), calls)
        for hub in hubs.values():
            self.assertEqual(hub.status(1), ["status:in-progress"])
            self.assertEqual(len(hub.comments[2]), 1)

    def test_role_check_uses_its_checkout_despite_git_environment(self):
        other = self.root / "other"
        self.initialize_checkout(other, "https://github.com/example/other.git")
        overrides = (
            {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)},
            {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.https://github.com/example/other.git.insteadOf",
             "GIT_CONFIG_VALUE_0": f"git@github.com:{MIXED_CASE_ORIGIN}.git"},
        )
        for extra in overrides:
            with self.subTest(extra=extra):
                result = self.command("-m", "agent_control", str(self.app / "lead.py"), "check",
                                      env={**self.env, **extra})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"GitHub repository: {ALTERNATE} (lead)", result.stderr)

    def test_git_commands_use_the_checkout_after_its_origin_is_verified(self):
        other = self.root / "other"
        self.initialize_checkout(other, "https://github.com/example/other.git")
        for directory, branch in ((self.root, "local-work"), (other, "other-work")):
            subprocess.run(["git", "symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd=directory,
                           env=self.env, timeout=5, check=True, capture_output=True)
        code = """
from pathlib import Path
import subprocess
import act
import github_app

github_app.verify_checkout(Path.cwd())
assert act.git("branch", "--show-current") == "local-work"
github_app.installation_token = lambda role: "test-token"
environment = github_app.environment("implementer")
assert environment["GH_REPO"] == "example/rehearsal"
result = subprocess.check_output(["git", "branch", "--show-current"], env=environment, text=True)
assert result.strip() == "local-work"
"""
        env = {**self.env, "PYTHONPATH": str(self.app), "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
        result = self.command("-c", code, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ssh_alias_diagnostic_explains_which_origin_to_use(self):
        subprocess.run(["git", "remote", "set-url", "origin", f"git@github.com-work:{MIXED_CASE_ORIGIN}.git"],
                       cwd=self.root, env=self.env, timeout=5, check=True, capture_output=True)
        result = self.command("-m", "agent_control", str(self.app / "lead.py"), "check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SSH host aliases", result.stderr)
        self.assertIn("git@github.com:OWNER/REPO.git", result.stderr)

    def test_copied_roles_use_project_repository_and_reuse_test_data(self):
        self.configure()
        for role in ROLES:
            with self.subTest(role=role):
                control = str(self.app / f"{role}.py")
                fixture = self.app / f"{role}.conformance.json"
                original = fixture.read_bytes()
                result = self.command("-m", "agent_control", control, "test", str(fixture))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[-1]), {"compliant": True})
                self.assertIn(ALTERNATE, result.stderr)
                self.assertEqual(fixture.read_bytes(), original)

    def test_copied_roles_query_only_their_project_with_configured_app_names(self):
        self.configure()

        def item(number, status, author, *, pull=False):
            row = {"number": number, "labels": [{"name": status}], "title": "Fixture work",
                   "user": {"login": author}, "html_url": f"https://example.invalid/{number}"}
            if pull:
                row.update(head={"sha": "fixture-head"}, base={"ref": "main"}, draft=False)
            return row

        issues = [item(1, "status:ready", "maintainer")]
        pulls = [item(2, "status:review", "rehearsal-reviewer[bot]", pull=True),
                 item(3, "status:review", "rehearsal-implementer[bot]", pull=True),
                 item(4, "status:review", "rehearsal-implementer[bot]", pull=True),
                 item(5, "status:changes", "unrelated-implementer[bot]", pull=True),
                 item(6, "status:changes", "rehearsal-implementer[bot]", pull=True)]
        responses = {"issues?state=open&per_page=100": issues, "pulls?state=open&per_page=100": pulls,
                     "issues?state=closed&labels=status:in-progress&per_page=100": [],
                     "issues?state=closed&labels=status:changes&per_page=100": []}
        for row in issues + pulls:
            responses[f"issues/{row['number']}/timeline?per_page=100"] = [
                {"id": row["number"], "event": "labeled", "label": row["labels"][0]}
            ]
        responses["issues/4/timeline?per_page=100"].append(
            {"id": 10, "event": "reviewed", "commit_id": "fixture-head", "state": "APPROVED",
             "user": {"login": "rehearsal-reviewer[bot]"}})

        def github(path):
            self.assertTrue(path.startswith(f"repos/{ALTERNATE}/"), path)
            return responses[path.removeprefix(f"repos/{ALTERNATE}/")]

        expected = {"lead": {4}, "implementer": {1, 6}, "reviewer": {3}}
        cwd = Path.cwd()
        for role in ROLES:
            with self.subTest(role=role), patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()), \
                    patch.dict(os.environ, self.env, clear=True):
                try:
                    for module in ("github_app", "control", "webhook"):
                        sys.modules.pop(module, None)
                    app = load_application(self.app / f"{role}.py")
                    collect = app.controller.sources["github"].collect
                    with patch.dict(collect.__globals__, {"github": github, "SIGNAL_FILE": self.root / "signal"}):
                        snapshot = collect(None, 0).snapshot
                    decision = decide(app, {"now": 0, "sources": {"github": {"available": True, "snapshot": snapshot}},
                                            "events": [], "tasks": {}, "consumed": []})
                    notified = [decision.tasks[notice["task"]]["data"] for notice in decision.notices]
                    self.assertEqual({(data["repo"], data["number"]) for data in notified},
                                     {(ALTERNATE, number) for number in expected[role]})
                finally:
                    os.chdir(cwd)
