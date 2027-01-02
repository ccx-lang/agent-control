from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from agent_control import __version__
from agent_control._apps.github import entry, github_app
from agent_control.deployment import DEPLOYMENT_RECORD, Deployment
from agent_control.engine import decide
from agent_control.runner import run
from agent_control.store import Store
from test_github_actions import PROJECT, FakeGitHub
from test_github_configuration import GitHubFixture, issue, label_event, project_role, pull


ROOT = Path(__file__).resolve().parents[1]
MIXED_CASE_ORIGIN = "Example/Rehearsal"
ALTERNATE = MIXED_CASE_ORIGIN.casefold()
ROLES = ("lead", "implementer", "reviewer")


class RepositorySelectionTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        deployment_data = TemporaryDirectory()
        self.addCleanup(deployment_data.cleanup)
        self.app = self.root / ".agent-control/github"
        self.config = self.app / "apps.json"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(PYTHONPATH=str(ROOT), HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / ".config"),
                        AGENT_CONTROL_KEYS=str(self.root / "no-keys"), XDG_DATA_HOME=deployment_data.name)
        self.env.pop("AGENT_CONTROL_REPO", None)
        self.initialize_checkout(self.root, f"git@github.com:{MIXED_CASE_ORIGIN}.git")
        installed = self.command("-m", "agent_control", "apps", "install", "github")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.configure()

    def initialize_checkout(self, directory, origin):
        directory.mkdir(exist_ok=True)
        for args in (("init", "-q"), ("remote", "add", "origin", origin)):
            subprocess.run(["git", *args], cwd=directory, env=self.env, timeout=5, check=True, capture_output=True)

    def command(self, *args, env=None, cwd=None):
        return subprocess.run([sys.executable, "-B", *args], cwd=cwd or self.root, env=env or self.env,
                              timeout=5, capture_output=True, text=True)

    def application(self, *args, env=None, cwd=None):
        return self.command("-m", "agent_control", "apps", "run", "github", *args, env=env, cwd=cwd)

    def preview(self, *args, env=None, cwd=None):
        return self.application("--preview", *args, env=env, cwd=cwd)

    def configure(self):
        self.config.write_text(json.dumps({
            role: {"slug": f"rehearsal-{role}", "client_id": f"TestClient{index}"}
            for index, role in enumerate(ROLES, 1)
        }), encoding="utf-8")

    def deploy_program(self, repository, revision, version, *, role=None, managed=True):
        deployment = Deployment("github", repository, data_directory=self.env["XDG_DATA_HOME"])
        snapshot = deployment.root / f"release-{revision[0]}"
        snapshot.mkdir(parents=True)
        record = {"app": "github", "target": repository, "branch": "main", "commit": revision,
                  "framework": __version__, "app_version": version, "runtime_commit": revision,
                  "runtime_url": f"https://github.com/{repository}"}
        if managed:
            relative = f"runtime-{revision[0]}/bin/agent-control"
            launcher = deployment.root / relative
            launcher.parent.mkdir(parents=True)
            launcher.write_text(f'#!/bin/sh\nprintf "%s\\n" "{version}"\npwd -P\nprintf "%s\\n" "$@"\n',
                                encoding="utf-8")
            launcher.chmod(0o700)
            record["launcher"] = relative
        (snapshot / DEPLOYMENT_RECORD).write_text(json.dumps(record), encoding="utf-8")
        deployment.point(deployment.configuration, snapshot)
        if role:
            deployment.point(deployment.role_pointer(role), snapshot)

    def assert_maintenance_program(self, cwd, arguments, *, version, revision):
        result = self.command("-m", "agent_control", *arguments, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [version, str(cwd.resolve()), *arguments])
        self.assertIn(version, result.stderr)
        self.assertIn(revision, result.stderr)

    def test_maintenance_commands_forward_to_the_deployed_program(self):
        revision, version = "a" * 40, "9.1.0"
        self.deploy_program(ALTERNATE, revision, version)
        for args in (
            ("apps", "update", "github", "--accept-merged", "README.md"),
            ("apps", "template", "github", "events.json"),
            ("apps", "run", "github", "--preview", "test"),
            ("apps", "run", "github", "role", "lead", "test"),
            ("apps", "run", "github", "--preview", "role", "implementer", "check"),
            ("apps", "run", "github", "--preview", "setup-check", "--role", "reviewer"),
        ):
            with self.subTest(args=args):
                self.assert_maintenance_program(self.root, args, version=version, revision=revision)

    def test_maintenance_program_selection_is_scoped_to_the_project_and_role(self):
        first, second, reviewer = "a" * 40, "b" * 40, "c" * 40
        other = self.root / "other"
        self.initialize_checkout(other, "https://github.com/example/other.git")
        self.deploy_program(ALTERNATE, reviewer, "9.3.0", role="reviewer")
        self.deploy_program(ALTERNATE, first, "9.1.0")
        self.deploy_program("example/other", second, "9.2.0")
        for root, version, revision in ((self.root, "9.1.0", first), (other, "9.2.0", second)):
            args = ("apps", "template", "github", "events.json")
            self.assert_maintenance_program(root, args, version=version, revision=revision)
        for command in (("role", "reviewer", "check"), ("act", "reviewer", "state-path")):
            with self.subTest(command=command):
                args = ("apps", "run", "github", "--preview", *command)
                self.assert_maintenance_program(self.root, args, version="9.3.0", revision=reviewer)

    def use_older_deployed_templates(self):
        old_template = self.root / "released-readme.md"
        old_template.write_text("# Released README\n", encoding="utf-8")
        self.deploy_program(ALTERNATE, "a" * 40, "1.0.0")
        deployment = Deployment("github", ALTERNATE, data_directory=self.env["XDG_DATA_HOME"])
        launcher = deployment.launcher(deployment.status())
        launcher.write_text(
            f'#!/bin/sh\nif [ "$1 $2" = "apps template" ]; then\n'
            f'    cat {shlex.quote(str(old_template))}\nelse\n'
            f'    printf "%s\\n" "dispatched to 1.0.0"\nfi\n',
            encoding="utf-8",
        )
        # A bare command on PATH starts the candidate, whose default would forward to the old deployment.
        candidate = self.root / "candidate bin" / "agent-control"
        candidate.parent.mkdir()
        candidate.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -m agent_control "$@"\n',
                             encoding="utf-8")
        candidate.chmod(0o700)
        self.env["PATH"] = str(candidate.parent) + os.pathsep + self.env["PATH"]
        guide = self.app / "README.md"
        guide.write_bytes(old_template.read_bytes())
        manifest = self.app / ".installed.json"
        record = json.loads(manifest.read_text())
        record["version"] = "1.0.0"
        record["files"]["README.md"] = sha256(guide.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(record), encoding="utf-8")
        return guide, manifest

    def follow_hint(self, command):
        return subprocess.run(shlex.split(command), cwd=self.root, env=self.env, timeout=5,
                              capture_output=True, text=True)

    def test_maintenance_conflict_hints_apply_the_candidate_template(self):
        guide, manifest = self.use_older_deployed_templates()
        local = "\nLocal note to keep.\n"
        guide.write_text(guide.read_text() + local, encoding="utf-8")
        original = manifest.read_bytes()
        result = self.command("-m", "agent_control", "apps", "update", "github", "--use-invoked-program")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("conflicting files: README.md", result.stderr)
        self.assertEqual(manifest.read_bytes(), original)

        export = re.search(r"show incoming content with (.*?);", result.stderr)
        self.assertIsNotNone(export, result.stderr)
        incoming = self.follow_hint(export[1].replace("FILE", "README.md"))
        self.assertEqual(incoming.returncode, 0, incoming.stderr)
        candidate = (ROOT / "apps/github/config/README.md").read_text()
        self.assertEqual(incoming.stdout, candidate)
        guide.write_text(incoming.stdout + local, encoding="utf-8")

        confirm = re.search(r"rerun (.*?) with --accept-merged FILE", result.stderr)
        self.assertIsNotNone(confirm, result.stderr)
        updated = self.follow_hint(confirm[1] + " --accept-merged README.md")
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        record = json.loads(manifest.read_text())
        self.assertEqual(record["version"], entry.read_metadata(ROOT / "apps/github")["version"])
        self.assertEqual(record["files"]["README.md"], sha256(candidate.encode()).hexdigest())
        self.assertEqual(guide.read_text(), candidate + local)

    def test_maintenance_update_setup_hint_uses_the_candidate(self):
        self.use_older_deployed_templates()
        updated = self.command("-m", "agent_control", "apps", "update", "github", "--use-invoked-program")
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        next_run = re.search(r"^Next run: (.*)$", updated.stdout, re.MULTILINE)
        self.assertIsNotNone(next_run, updated.stdout)
        # Missing keys and an empty label list keep this setup check offline.
        (self.app / "labels.json").write_text("[]", encoding="utf-8")
        checked = self.follow_hint(next_run[1])
        self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
        self.assertIn("using invoked program", checked.stderr)
        self.assertIn("MISSING labels.json", checked.stdout)

    def test_maintenance_install_hint_updates_with_the_same_program(self):
        guide, manifest = self.use_older_deployed_templates()
        installed = self.command("-m", "agent_control", "apps", "install", "github")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertEqual(json.loads(manifest.read_text())["version"], "1.0.0")
        update = re.search(r"already installed; use (.*?) for new templates", installed.stdout)
        self.assertIsNotNone(update, installed.stdout)
        updated = self.follow_hint(update[1])
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertEqual(json.loads(manifest.read_text())["version"], entry.read_metadata(ROOT / "apps/github")["version"])
        self.assertEqual(guide.read_bytes(), (ROOT / "apps/github/config/README.md").read_bytes())

    def test_maintenance_can_explicitly_use_the_invoked_program_to_prepare_an_upgrade(self):
        self.deploy_program(ALTERNATE, "a" * 40, "9.1.0")
        config = ROOT / "apps/github/config/events.json"
        exported = self.command("-m", "agent_control", "apps", "template", "github", "events.json", "--use-invoked-program")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertEqual(exported.stdout, config.read_text(encoding="utf-8"))
        updated = self.command("-m", "agent_control", "apps", "update", "github", "--use-invoked-program")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertIn("no configuration changes", updated.stdout)
        previewed = self.preview("--use-invoked-program", "test")
        self.assertEqual(previewed.returncode, 0, previewed.stdout + previewed.stderr)
        self.assertEqual(previewed.stdout.count('{"compliant": true}'), len(ROLES))
        for result in (exported, updated, previewed):
            self.assertIn("invoked program", result.stderr)
            self.assertIn(f"framework {__version__}", result.stderr)
            self.assertNotIn("9.1.0", result.stdout + result.stderr)
        formal = self.application("--use-invoked-program", "act", "implementer", "state-path")
        self.assertEqual(formal.returncode, 2, formal.stdout + formal.stderr)
        self.assertIn("requires --preview or test", formal.stderr)

    def test_maintenance_reports_the_pin_when_the_deployed_program_has_no_launcher(self):
        revision = "a" * 40
        self.deploy_program(ALTERNATE, revision, "9.1.0", managed=False)
        result = self.command("-m", "agent_control", "apps", "template", "github", "events.json")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f"uv tool install --reinstall git+https://github.com/{ALTERNATE}@{revision}", result.stderr)
        self.assertIn("--use-invoked-program", result.stderr)

    def test_maintenance_without_a_deployment_uses_the_invoked_program(self):
        env = {**self.env, "XDG_DATA_HOME": str(self.root / "local-data")}
        updated = self.command("-m", "agent_control", "apps", "update", "github", env=env)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertIn("no configuration changes", updated.stdout)
        exported = self.command("-m", "agent_control", "apps", "template", "github", "events.json", env=env)
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertEqual(exported.stdout, (self.app / "events.json").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "local-data").exists())

    def test_maintenance_does_not_import_modules_from_the_invoked_pythonpath(self):
        self.deploy_program(ALTERNATE, "a" * 40, "9.1.0")
        deployment = Deployment("github", ALTERNATE, data_directory=self.env["XDG_DATA_HOME"])
        launcher = deployment.launcher(deployment.status())
        imports = "from importlib.util import find_spec; print(find_spec('invoked_program_only') is None)"
        launcher.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(imports)}\n",
                            encoding="utf-8")
        modules = self.root / "invoked-modules"
        modules.mkdir()
        (modules / "invoked_program_only.py").write_text("\n", encoding="utf-8")
        env = {**self.env, "PYTHONPATH": os.pathsep.join((str(ROOT), str(modules)))}
        result = self.application("--preview", "test", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "True\n")

    def test_installed_app_uses_the_alternate_origin_without_a_repository_setting(self):
        result = self.preview("role", "implementer", "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(ALTERNATE, result.stderr)

    def test_installed_role_guides_link_to_their_listener_instructions(self):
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

    def test_repository_uses_the_normal_installed_configuration(self):
        checkout = self.root / "repository-config"
        installed = checkout / ".agent-control/github"
        copytree(ROOT / ".agent-control/github", installed, symlinks=True)
        result = self.command("-m", "agent_control", "apps", "update", "github", cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no configuration changes", result.stdout)
        self.assertFalse((ROOT / ".github" / "agent-control").exists())
        self.assertTrue(all(path.is_file() and not path.is_symlink() for path in installed.iterdir()))
        for role in ROLES:
            with self.subTest(role=role):
                state = self.preview("act", role, "state-path", cwd=ROOT)
                self.assertEqual(state.returncode, 0, state.stderr)
                self.assertTrue(state.stdout.strip().endswith(f"/{role}.sqlite3"))
                help_text = self.preview("act", role, "--help", cwd=ROOT)
                self.assertEqual(help_text.returncode, 0, help_text.stderr)
                self.assertIn("submit-update", help_text.stdout)

    def test_state_path_for_installed_roles_is_repository_scoped_and_read_only(self):
        for role in ROLES:
            with self.subTest(role=role):
                result = self.preview("act", role, "state-path")
                state = (self.root / ".local/state/agent-control" / ALTERNATE / f"{role}.sqlite3").resolve()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(state))
                self.assertIn(f"GitHub repository: {ALTERNATE} ({role})", result.stderr)
                self.assertFalse(state.parent.exists())
                status = self.preview("role", role, "status", "--state", str(state))
                self.assertEqual(status.returncode, 0, status.stderr)
                self.assertEqual(json.loads(status.stdout), {"state": str(state), "running": False, "pid": None})
                self.assertFalse(state.parent.exists())

    def test_missing_repository_stops_before_an_app_can_sign(self):
        subprocess.run(["git", "remote", "remove", "origin"], cwd=self.root, env=self.env,
                       timeout=5, check=True, capture_output=True)
        result = self.application("act", "implementer", "claim", "1",
                                  env={**self.env, "AGENT_CONTROL_REPO": ALTERNATE})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("origin", result.stderr)
        self.assertNotIn("private key", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_conflicting_environment_stops_before_an_app_can_sign(self):
        result = self.application("act", "implementer", "claim", "1",
                                  env={**self.env, "AGENT_CONTROL_REPO": "example/other"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGENT_CONTROL_REPO", result.stderr)
        self.assertIn(ALTERNATE, result.stderr)
        self.assertNotIn("private key", result.stderr)

    def test_conflicting_push_origin_stops_before_an_app_can_sign(self):
        subprocess.run(["git", "remote", "set-url", "--push", "origin", "https://github.com/example/other.git"],
                       cwd=self.root, env=self.env, timeout=5, check=True, capture_output=True)
        result = self.application("act", "implementer", "claim", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Git origin push", result.stderr)
        self.assertIn(ALTERNATE, result.stderr)
        self.assertNotIn("private key", result.stderr)

    def test_act_stops_when_invoked_from_a_different_checkout(self):
        other = self.root / "other"
        self.initialize_checkout(other, "https://github.com/example/other.git")
        copytree(self.app, other / ".agent-control/github")
        for extra in ({}, {"GIT_DIR": str(self.root / ".git")}):
            with self.subTest(extra=extra):
                result = self.application("act", "implementer", "claim", "1", "--repo", ALTERNATE, cwd=other,
                                          env={**self.env, **extra})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("example/other", result.stderr)
                self.assertIn("no deployed github configuration", result.stderr)
                self.assertNotIn("expected one", result.stderr)

    def test_one_session_routes_the_same_issue_and_pr_numbers_to_two_checkouts(self):
        other_repo = "example/other"
        other = self.root / "other"
        self.initialize_checkout(other, f"https://github.com/{other_repo}.git")
        self.config.write_text(json.dumps(PROJECT), encoding="utf-8")
        copytree(self.app, other / ".agent-control/github")
        checkouts = {ALTERNATE: self.root, other_repo: other}
        received = {}
        hubs = {repo: FakeGitHub() for repo in checkouts}
        for hub in hubs.values():
            hub.items[2] = {**issue(2, "status:changes"), "pull_request": {}}
        cwd = Path.cwd()
        with patch.multiple(github_app, REPO=ALTERNATE, APPS=PROJECT, create=True):
            from agent_control._apps.github import act

        @contextmanager
        def configured_checkout(deployment, version, *, role=None):
            yield {"configuration": str(checkouts[deployment.target] / ".agent-control/github"),
                   "commit": "a" * 40, "branch": "main", "framework": "0.3.0", "app_version": version}

        def perform(directory, repo, note, action, *options):
            actual_repo = next(name for name, path in checkouts.items() if path == directory)
            calls = []

            def request(*args):
                calls.append(args[2])
                return hubs[actual_repo].api(*args)

            number = note.get("issue", note.get("pull"))[1:]
            with patch.dict(os.environ, self.env, clear=True), redirect_stderr(StringIO()) as err, \
                    patch.dict(vars(github_app)), patch.multiple(act, REPO=actual_repo, api=request), \
                    patch.object(entry.Deployment, "use", configured_checkout), \
                    patch("test_github_actions.BASE", f"repos/{actual_repo}"), redirect_stdout(StringIO()), \
                    patch.object(sys, "stdin", StringIO("Handled in the repository from the notice.\n")):
                try:
                    os.chdir(directory)
                    code = entry.main(["act", "implementer", action, number, "--repo", repo, *options])
                finally:
                    os.chdir(cwd)
            return code, calls, err.getvalue()

        for repo, directory in checkouts.items():
            fixture = GitHubFixture(repo, issues=[issue(1, "status:ready")], pulls=[pull(2, "status:changes")],
                                    histories={1: [label_event(1, "status:ready")],
                                               2: [label_event(2, "status:changes")]})
            output = StringIO()
            app, collect = project_role(directory / ".agent-control/github", "implementer", repo=repo)
            with patch.dict(collect.__globals__, {"github": fixture, "QUERY_INTERVAL": 0, "github_time": lambda: 0}):
                result = run(app, Store(directory / "state" / "implementer.sqlite3"), Event(),
                             once=True, timeout=1, out=output)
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
            action, options = ("claim", []) if "issue" in message else ("comment", ["--body-file", "-"])
            code, calls, err = perform(wrong_directory, repo, message, action, *options)
            self.assertEqual((code, calls), (1, []), err)
            self.assertIn(repo, err)
            self.assertIn(next(name for name, path in checkouts.items() if path == wrong_directory), err)
            code, calls, err = perform(directory, repo.upper(), message, action, *options)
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
                result = self.preview("role", "lead", "check", env={**self.env, **extra})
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
from agent_control._apps.github import github_app
from agent_control.applications import configuration_root

github_app.configure(configuration_root("github"), Path.cwd())
from agent_control._apps.github import act
github_app.verify_checkout(Path.cwd())
assert act.git("branch", "--show-current") == "local-work"
github_app.installation_token = lambda role: "test-token"
environment = github_app.environment("implementer")
assert environment["GH_REPO"] == "example/rehearsal"
result = subprocess.check_output(["git", "branch", "--show-current"], env=environment, text=True)
assert result.strip() == "local-work"
"""
        env = {**self.env, "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
        result = self.command("-c", code, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ssh_alias_diagnostic_explains_which_origin_to_use(self):
        subprocess.run(["git", "remote", "set-url", "origin", f"git@github.com-work:{MIXED_CASE_ORIGIN}.git"],
                       cwd=self.root, env=self.env, timeout=5, check=True, capture_output=True)
        result = self.application("role", "lead", "check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SSH host aliases", result.stderr)
        self.assertIn("git@github.com:OWNER/REPO.git", result.stderr)

    def test_installed_roles_reuse_local_offline_test_data(self):
        for role in ROLES:
            with self.subTest(role=role):
                fixture = self.app / f"{role}.conformance.json"
                original = fixture.read_bytes()
                result = self.application("role", role, "test")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[-1]), {"compliant": True})
                self.assertIn("example/fixture", result.stderr)
                self.assertEqual(fixture.read_bytes(), original)

    def test_installed_offline_suites_accept_project_settings(self):
        settings = (
            ("stalls.json", {"ready": 7, "in-progress": 7200, "review": 13, "changes": 14400, "approved": 9}),
            ("stalls.json", {phase: 1 for phase in ("ready", "in-progress", "review", "changes", "approved")}),
            ("idle.json", {"interval_seconds": 37, "repositories": [ALTERNATE, "example/peer"]}),
            ("idle.json", {"interval_seconds": 0}),
            ("drafts.json", {"enabled": True, "start_timeout_seconds": 137}),
            ("idle-prompts.md", "## 核对当日工作\n查阅当前队列。\n"),
        )
        for name, value in settings:
            with self.subTest(name=name, value=value):
                path = self.app / name
                original = path.read_bytes()
                try:
                    text = value if isinstance(value, str) else json.dumps(value)
                    path.write_text(text, encoding="utf-8")
                    result = self.preview("test")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stdout.count('{"compliant": true}'), len(ROLES))
                    self.assertEqual(path.read_text(encoding="utf-8"), text)
                finally:
                    path.write_bytes(original)

    def test_changed_project_settings_do_not_hide_broken_workflow_routes(self):
        (self.app / "idle.json").write_text('{"interval_seconds": 0}', encoding="utf-8")
        table_path = self.app / "events.json"
        table = json.loads(table_path.read_text(encoding="utf-8"))
        del table["github"]["pull.lead-changes"]
        table_path.write_text(json.dumps(table), encoding="utf-8")
        result = self.preview("test")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("step requires an event table entry or condition", result.stderr)

    def test_offline_suite_checks_the_projects_exact_stall_deadline(self):
        path = self.app / "stalls.json"
        limits = json.loads(path.read_text(encoding="utf-8"))
        limits["changes"] = 14400
        path.write_text(json.dumps(limits), encoding="utf-8")
        script = """
from pathlib import Path
import sys
from agent_control._apps.github import entry, github_app

project = Path.cwd()
github_app.configure(project / '.agent-control/github', project, fixture=True)
from agent_control._apps.github import control

observe = control.observe

def wrong_deadline(*args, limits=None, **kwargs):
    if limits is None:
        limits = {**control.STALL_LIMITS, 'status:changes': int(sys.argv[1])}
    return observe(*args, limits=limits, **kwargs)

control.observe = wrong_deadline
sys.exit(entry.main(['--preview', 'role', 'lead', 'test']))
"""
        for deadline in (14399, 14401):
            with self.subTest(deadline=deadline):
                result = self.command("-c", script, str(deadline))
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
                self.assertIn("stalls.json: status:changes must notify at 14400 seconds", result.stdout)

    def test_installed_roles_query_only_their_project_with_configured_app_names(self):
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
        for role in ROLES:
            with self.subTest(role=role):
                apps = json.loads(self.config.read_text(encoding="utf-8"))
                app, collect = project_role(self.app, role, repo=ALTERNATE, apps=apps)
                with patch.dict(collect.__globals__, {"github": github, "SIGNAL_FILE": self.root / "signal"}):
                    snapshot = collect(None, 0).snapshot
                decision = decide(app, {"now": 0, "sources": {"github": {"available": True, "snapshot": snapshot}},
                                        "events": [], "tasks": {}, "consumed": []})
                notified = [decision.tasks[notice["task"]]["data"] for notice in decision.notices]
                self.assertEqual({(data["repo"], data["number"]) for data in notified},
                                 {(ALTERNATE, number) for number in expected[role]})
