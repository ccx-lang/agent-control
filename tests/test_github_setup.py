"""Exercise the installed GitHub setup command without credentials or network."""

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from unittest.mock import patch

from agent_control._apps.github import entry, github_app, setup_check


class GitHubSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project"
        self.config = self.project / ".agent-control" / "github"
        templates = Path(entry.__file__).resolve().parent / "config"
        copytree(templates, self.config)
        self.keys = self.root / "keys"
        self.keys.mkdir()
        environment = patch.dict(os.environ, {"AGENT_CONTROL_KEYS": str(self.keys), "GH_TOKEN": "personal-secret"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENT_CONTROL_REPO", None)

    def check(self, *arguments, cwd=None):
        output, err = StringIO(), StringIO()
        with patch.object(entry.Path, "cwd", return_value=cwd or self.project), redirect_stdout(output), redirect_stderr(err):
            status = entry.main(["--preview", "setup-check", *arguments])
        self.assertEqual(err.getvalue(), "github: preview using unpublished checkout configuration\n")
        return status, output.getvalue()

    def test_blank_install_reports_independent_gaps_without_creating_state(self):
        before = set(self.root.rglob("*"))
        with patch.object(github_app, "urlopen") as network:
            code, report = self.check()
            network.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("MISSING checkout", report)
        self.assertIn("NOT CHECKED origin", report)
        for role in github_app.ROLES:
            self.assertIn(f"MISSING {role} apps.json.slug", report)
            self.assertIn(f"MISSING {role} apps.json.client_id", report)
            self.assertIn(f"NOT CHECKED {role} private key", report)
            self.assertIn(f"NOT CHECKED {role} installation", report)
            self.assertIn(f"NOT CHECKED {role} permissions", report)
        self.assertIn("NOT CHECKED repository labels", report)
        self.assertIn("READY git", report)
        self.assertIn("OPTIONAL", report)
        self.assertEqual(set(self.root.rglob("*")), before)

    def configure(self, *, keys=github_app.ROLES):
        subprocess.run(["git", "init", "-q", "--template=", str(self.project)], check=True,
                       env=github_app.git_environment(), capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "remote", "add", "origin",
                        "https://github.com/example/fixture"], check=True, env=github_app.git_environment())
        self.apps = {role: {"slug": f"fixture-{role}", "client_id": f"client-{role}"} for role in github_app.ROLES}
        self.permissions = {role: dict(permissions) for role, permissions in setup_check.PERMISSIONS.items()}
        for role in keys:
            (self.keys / f"fixture-{role}.private-key.pem").write_text("PEM-CONTENTS-TO-KEEP-PRIVATE")
        self.write_apps()
        self.labels = json.loads((self.config / "labels.json").read_text())
        self.network = self.start_patch("urlopen", side_effect=self.reply)
        self.sign = self.start_patch("sign_app_jwt", side_effect=lambda client, *_: f"jwt-secret-{client}")

    def start_patch(self, method, **options):
        mock = patch.object(github_app, method, **options)
        result = mock.start()
        self.addCleanup(mock.stop)
        return result

    def write_apps(self):
        (self.config / "apps.json").write_text(json.dumps(self.apps))

    def reply(self, request, *, timeout):
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertEqual(timeout, 10)
        endpoint = urlparse(request.full_url)
        self.assertEqual(endpoint.netloc, "api.github.com")
        authentication = request.get_header("Authorization")
        if endpoint.path == "/repos/example/fixture/labels":
            self.assertIsNone(authentication)
            data = self.labels
        else:
            self.assertIn(authentication, [f"Bearer jwt-secret-client-{role}" for role in github_app.ROLES])
            role = authentication.rsplit("-", 1)[-1]
            if endpoint.path == "/app":
                data = {"slug": f"fixture-{role}"}
            else:
                self.assertEqual(endpoint.path, "/repos/example/fixture/installation")
                data = {"id": 1, "permissions": self.permissions[role], "suspended_at": None}
        return BytesIO(json.dumps(data).encode())

    def test_complete_install_uses_only_get_and_does_not_expose_credentials(self):
        self.configure()
        before = set(self.root.rglob("*"))
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("READY origin — Fetch and push target example/fixture", report)
        self.assertIn("All required checks passed.", report)
        self.assertEqual(self.network.call_count, 7)
        self.assertEqual(set(self.root.rglob("*")), before)
        for secret in ("jwt-secret", "personal-secret", "PEM-CONTENTS", str(self.root)):
            self.assertNotIn(secret, report)

    def test_setup_check_reports_the_workflow_and_reference_when_section_is_missing(self):
        self.configure()
        workflow = self.config / "reviewer.md"
        workflow.write_text(workflow.read_text().replace("@github-skills.md#review-pr", "@github-skills.md#不存在"))
        code, report = self.check("--role", "reviewer")
        self.assertEqual(code, 1, report)
        for detail in ("reviewer.md", "审核 PR", "@github-skills.md#不存在"):
            self.assertIn(detail, report)

    def test_one_role_can_be_checked_with_only_its_key(self):
        self.configure(keys=("reviewer",))
        code, report = self.check("--role", "reviewer")
        self.assertEqual(code, 0, report)
        self.assertEqual(self.sign.call_count, 1)
        self.assertIn("READY reviewer permissions.pull_requests", report)
        self.assertNotIn("lead private key", report)
        self.assertNotIn("implementer private key", report)

    def test_actions_read_is_optional_for_draft_release(self):
        self.configure()
        self.assertNotIn("permissions.actions", self.check()[1])
        path = self.config / "drafts.json"
        path.write_text('{"enabled":true}')
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("OPTIONAL lead permissions.actions", report)
        self.assertIn("private repositories", report)
        self.assertNotIn("implementer permissions.actions", report)
        self.permissions["lead"]["actions"] = "read"
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("READY lead permissions.actions", report)

    def test_multiple_gaps_across_tools_entries_keys_installation_permissions_and_labels(self):
        self.configure(keys=("lead", "implementer"))
        self.apps["lead"]["client_id"] = ""
        self.write_apps()
        self.labels.pop()
        self.permissions["implementer"]["pull_requests"] = "read"
        self.permissions["implementer"].pop("metadata")

        original_tool = github_app.tool

        def tool(name):
            if name == "gh":
                raise RuntimeError("this text is not part of the diagnostic")
            return original_tool(name)

        self.start_patch("tool", side_effect=tool)
        code, report = self.check()
        self.assertEqual(code, 1, report)
        for gap in ("MISSING gh", "MISSING lead apps.json.client_id", "NOT CHECKED lead installation",
                    "MISSING reviewer private key", "NOT CHECKED reviewer permissions",
                    "MISSING implementer permissions.pull_requests", "MISSING implementer permissions.metadata",
                    "MISSING repository labels — status:approved", "READY implementer installation"):
            self.assertIn(gap, report)

    def test_installation_404_is_a_gap_after_the_app_identity_is_verified(self):
        self.configure()

        def missing_installation(request, *, timeout):
            if request.full_url.endswith("/installation") and request.get_header("Authorization").endswith("-lead"):
                raise HTTPError(request.full_url, 404, "not found", {}, BytesIO())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = missing_installation
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("MISSING lead installation", report)
        self.assertIn("NOT CHECKED lead permissions", report)
        self.assertIn("READY reviewer installation", report)

    def test_failed_requests_are_reported_without_guessing_missing_configuration(self):
        self.configure()

        def failed_request(request, *, timeout):
            if request.full_url.endswith("/app") and request.get_header("Authorization").endswith("-lead"):
                raise URLError("personal-secret")
            if request.full_url.endswith("/installation") and request.get_header("Authorization").endswith("-implementer"):
                raise HTTPError(request.full_url, 503, "service unavailable", {}, BytesIO())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = failed_request
        code, report = self.check()
        self.assertEqual(code, 2, report)
        self.assertIn("ERROR lead App identity — GitHub request failed", report)
        self.assertIn("ERROR implementer installation — GitHub request failed (HTTP 503)", report)
        self.assertIn("NOT CHECKED implementer permissions", report)
        self.assertIn("READY reviewer installation", report)
        self.assertNotIn("MISSING", report)
        self.assertNotIn("personal-secret", report)

    def test_invalid_key_and_duplicate_keys_do_not_prevent_other_checks(self):
        self.configure()
        (self.keys / "fixture-reviewer.extra.pem").touch()

        def broken_key(client, *_):
            if client == "client-lead":
                raise RuntimeError("PEM-CONTENTS-TO-KEEP-PRIVATE")
            return f"jwt-secret-{client}"

        self.sign.side_effect = broken_key
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("MISSING lead private key", report)
        self.assertIn("MISSING reviewer private key — Expected one regular App key, found 2", report)
        self.assertIn("READY implementer installation", report)
        self.assertNotIn("PEM-CONTENTS", report)

    def test_origin_conflict_and_invalid_apps_do_not_skip_local_label_validation(self):
        self.configure()
        subprocess.run(["git", "-C", str(self.project), "remote", "set-url", "--push", "origin",
                        "https://github.com/example/other"], check=True, env=github_app.git_environment())
        (self.config / "apps.json").write_text("{ damaged")
        (self.config / "labels.json").write_text("[{}]")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("MISSING origin", report)
        self.assertIn("MISSING apps.json", report)
        self.assertIn("MISSING labels.json", report)
        self.assertIn("NOT CHECKED repository labels", report)
        self.network.assert_not_called()

    def test_private_label_lookup_cannot_claim_readiness(self):
        self.configure()

        def private_labels(request, *, timeout):
            if "/labels?" in request.full_url:
                raise HTTPError(request.full_url, 404, "not public", {}, BytesIO())
            if request.full_url.endswith("/access_tokens"):
                raise HTTPError(request.full_url, 403, "access refused", {}, BytesIO())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = private_labels
        code, report = self.check()
        self.assertEqual(code, 2, report)
        self.assertIn("NOT CHECKED repository labels", report)
        self.assertIn("https://github.com/example/fixture/labels", report)
        self.assertNotIn("MISSING repository labels", report)

    def test_installation_can_be_suspended_even_when_permissions_are_present(self):
        self.configure()

        def suspended(request, *, timeout):
            if request.full_url.endswith("/installation") and request.get_header("Authorization").endswith("-lead"):
                return BytesIO(json.dumps({"id": 1, "permissions": self.permissions["lead"],
                                           "suspended_at": "2026-05-01T12:00:00Z"}).encode())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = suspended
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("MISSING lead installation — The App installation is suspended", report)
        self.assertIn("READY lead permissions.contents", report)

    def test_invalid_credential_and_wrong_slug_have_specific_results(self):
        self.configure()

        def rejected_or_different(request, *, timeout):
            if request.full_url.endswith("/app"):
                authentication = request.get_header("Authorization")
                if authentication.endswith("-lead"):
                    raise HTTPError(request.full_url, 401, "jwt-secret", {}, BytesIO())
                if authentication.endswith("-reviewer"):
                    return BytesIO(b'{"slug": "other-app"}')
            return self.reply(request, timeout=timeout)

        self.network.side_effect = rejected_or_different
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("MISSING lead App identity — GitHub rejected the JWT (HTTP 401)", report)
        self.assertIn("MISSING reviewer App identity — The Client ID and key identify a different App", report)
        self.assertIn("NOT CHECKED reviewer installation", report)
        self.assertIn("READY implementer installation", report)
        self.assertNotIn("jwt-secret", report)

    def test_labels_on_a_later_page_are_not_reported_missing(self):
        self.configure()

        def paginated(request, *, timeout):
            if "/labels?" in request.full_url and request.full_url.endswith("&page=1"):
                return BytesIO(json.dumps([{"name": f"other-{i}"} for i in range(100)]).encode())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = paginated
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("READY repository labels", report)
        self.assertEqual(self.network.call_count, 8)

    def test_private_labels_use_a_repo_scoped_token_with_one_read_permission(self):
        self.configure(keys=("reviewer",))
        self.permissions["reviewer"].pop("issues")
        token = "installation-secret"
        scopes = []

        def private_repo(request, *, timeout):
            path = urlparse(request.full_url).path
            authentication = request.get_header("Authorization")
            if path == "/app/installations/1/access_tokens":
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(authentication, "Bearer jwt-secret-client-reviewer")
                scopes.append(json.loads(request.data))
                return BytesIO(json.dumps({"token": token}).encode())
            if path == "/repos/example/fixture/labels":
                if authentication is None:
                    raise HTTPError(request.full_url, 404, "not public", {}, BytesIO())
                self.assertEqual(request.get_method(), "GET")
                self.assertEqual(authentication, f"Bearer {token}")
                return BytesIO(json.dumps(self.labels).encode())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = private_repo
        code, report = self.check("--role", "reviewer")
        self.assertEqual(scopes, [{"repositories": ["fixture"], "permissions": {"pull_requests": "read"}}])
        self.assertIn("READY repository labels", report)
        self.assertIn("MISSING reviewer permissions.issues", report)
        self.assertNotIn(token, report)
        self.assertEqual(code, 1, report)

    def test_private_repo_without_label_read_permission_does_not_issue_token(self):
        self.configure(keys=("reviewer",))
        self.permissions["reviewer"].pop("issues")
        self.permissions["reviewer"].pop("pull_requests")

        def private_labels(request, *, timeout):
            if "/labels?" in request.full_url:
                raise HTTPError(request.full_url, 404, "not public", {}, BytesIO())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = private_labels
        code, report = self.check("--role", "reviewer")
        self.assertEqual(self.network.call_count, 3)
        self.assertIn("NOT CHECKED repository labels", report)
        self.assertIn("MISSING reviewer permissions.pull_requests", report)
        self.assertEqual(code, 1, report)

    def test_single_role_reports_incomplete_shared_app_entries(self):
        self.configure(keys=("implementer",))
        self.apps["lead"] = {"slug": "", "client_id": ""}
        del self.apps["reviewer"]
        self.write_apps()

        code, report = self.check("--role", "implementer")

        self.assertEqual(code, 1, report)
        self.assertIn("MISSING lead apps.json.slug", report)
        self.assertIn("MISSING lead apps.json.client_id", report)
        self.assertIn("MISSING reviewer apps.json.slug", report)
        self.assertIn("MISSING reviewer apps.json.client_id", report)
        self.assertIn("READY implementer installation", report)
        self.assertNotIn("lead private key", report)
        self.assertNotIn("reviewer installation", report)
        self.assertNotIn("reviewer permissions", report)
        self.assertEqual(self.sign.call_count, 1)

    def test_running_in_a_subdirectory_points_to_the_checkout_root(self):
        self.configure(keys=("implementer",))
        child = self.project / "subdirectory"
        child.mkdir()

        code, report = self.check("--role", "implementer", cwd=child)

        self.assertEqual(code, 1, report)
        self.assertIn("MISSING checkout — Run from the checkout root", report)
        self.assertIn("READY implementer installation", report)
        self.assertNotIn("apps install github", report)

    def test_anonymous_label_rate_limit_uses_a_scoped_read_token(self):
        self.configure(keys=("implementer",))
        token = "installation-secret"
        attempts = []

        def rate_limited(request, *, timeout):
            path = urlparse(request.full_url).path
            authorization = request.get_header("Authorization")
            if path == "/app/installations/1/access_tokens":
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(authorization, "Bearer jwt-secret-client-implementer")
                self.assertEqual(json.loads(request.data),
                                 {"repositories": ["fixture"], "permissions": {"issues": "read"}})
                return BytesIO(json.dumps({"token": token}).encode())
            if path == "/repos/example/fixture/labels":
                attempts.append(authorization)
                if authorization is None:
                    raise HTTPError(request.full_url, 403, "rate-limited",
                                    {"X-RateLimit-Remaining": "0"}, BytesIO())
                self.assertEqual(request.get_method(), "GET")
                self.assertEqual(authorization, f"Bearer {token}")
                return BytesIO(json.dumps(self.labels).encode())
            return self.reply(request, timeout=timeout)

        self.network.side_effect = rate_limited
        code, report = self.check("--role", "implementer")

        self.assertEqual(code, 0, report)
        self.assertEqual(attempts, [None, f"Bearer {token}"])
        self.assertIn("READY repository labels", report)
        self.assertNotIn(token, report)

    def test_anonymous_rate_limit_without_an_installation_remains_a_query_error(self):
        self.configure(keys=())

        def rate_limited(request, *, timeout):
            self.assertIn("/labels?", request.full_url)
            raise HTTPError(request.full_url, 429, "try again later", {}, BytesIO())

        self.network.side_effect = rate_limited
        code, report = self.check("--role", "implementer")

        self.assertEqual(code, 1, report)
        self.assertIn("ERROR repository labels — GitHub request was rate-limited (HTTP 429)", report)
        self.assertEqual(self.network.call_count, 1)
