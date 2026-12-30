import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_control.engine import decide
from agent_control.workflow import load_application


ROOT = Path(__file__).resolve().parents[1]
ALTERNATE = "example/rehearsal"
ROLES = ("lead", "implementer", "reviewer")


class RepositorySelectionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.app = self.root / ".github" / "agent-control"
        copytree(ROOT / ".github", self.root / ".github")
        self.config = self.app / "apps.json"
        self.env = {**os.environ, "PYTHONPATH": str(ROOT), "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "AGENT_CONTROL_KEYS": str(self.root / "no-keys")}
        self.env.pop("AGENT_CONTROL_REPO", None)
        for args in (("init", "-q"), ("remote", "add", "origin", f"git@github.com:{ALTERNATE}.git")):
            subprocess.run(["git", *args], cwd=self.root, env=self.env, timeout=5, check=True, capture_output=True)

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
        other.mkdir()
        for args in (("init", "-q"), ("remote", "add", "origin", "https://github.com/example/other.git")):
            subprocess.run(["git", *args], cwd=other, env=self.env, timeout=5, check=True, capture_output=True)
        result = self.command(str(self.app / "act.py"), "implementer", "claim", "1", cwd=other)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("example/other", result.stderr)
        self.assertIn(ALTERNATE, result.stderr)
        self.assertNotIn("private key", result.stderr)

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
