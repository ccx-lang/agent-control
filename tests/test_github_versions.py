import json
import subprocess
import unittest
from unittest.mock import patch

from agent_control._apps.github import github_app, versions
from test_github_actions import PROJECT


class GitHubVersionsTest(unittest.TestCase):
    def test_reports_only_the_latest_status_from_the_corresponding_app(self):
        process = subprocess.CompletedProcess([], 0, stdout=json.dumps([[
            {"context": versions.PREFIX + "reviewer", "creator": {"login": PROJECT["implementer"]["slug"] + "[bot]"}},
            {"context": versions.PREFIX + "lead", "creator": {"login": PROJECT["lead"]["slug"] + "[bot]"},
             "state": "pending", "description": "Running earlier publication", "updated_at": "now"},
            {"context": versions.PREFIX + "lead", "creator": {"login": PROJECT["lead"]["slug"] + "[bot]"},
             "state": "success", "description": "Older report", "updated_at": "before"},
        ]]))
        with patch.multiple(github_app, APPS=PROJECT, REPO="example/project", create=True), \
                patch.object(github_app, "tool", return_value="gh"), \
                patch.object(github_app, "environment", return_value={}), \
                patch.object(subprocess, "run", return_value=process):
            view = versions.running_versions("main", "a" * 40)
        self.assertEqual(view["roles"]["lead"]["state"], "pending")
        self.assertEqual(view["roles"]["lead"]["description"], "Running earlier publication")
        self.assertIsNone(view["roles"]["reviewer"])

    def test_version_report_is_reused_when_restart_observes_the_same_role_and_version(self):
        running = {"commit": "a" * 40, "runtime_commit": "b" * 40, "framework": "0.4.0", "app_version": "2.1.0"}
        reports = {}

        def request(method, url, token, payload, **options):
            reports["reviewer"] = payload
            self.assertEqual((method, url), ("POST", f"repos/example/project/statuses/{running['commit']}"))
            self.assertEqual(token, "synthetic-app-token")

        with patch.object(github_app, "REPO", "example/project", create=True), \
                patch.object(github_app, "installation_token", return_value="synthetic-app-token"), \
                patch.object(versions, "statuses", return_value=reports), \
                patch.object(github_app, "request_json", side_effect=request) as sent:
            versions.report("reviewer", running["commit"], running)
            versions.report("reviewer", running["commit"], running)
        sent.assert_called_once()
        self.assertEqual(reports["reviewer"]["state"], "success")
        self.assertIn(running["runtime_commit"], reports["reviewer"]["description"])
