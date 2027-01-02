"""Run the installed GitHub entry from two local worktrees of one publication."""

from base64 import b64encode
from concurrent.futures import Future
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer, current_thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from agent_control import __version__, cli, deployment, runner
from agent_control._apps.github import entry, github_app
from agent_control.runner import run
from agent_control.store import Store
from test_github_actions import PROJECT
from test_github_configuration import GitHubFixture, issue, label_event, project_role, pull


ROOT = Path(__file__).resolve().parents[1]
REPO = "example/deployment"
URL = "https://github.com/example/deployment"
RUNTIME_COMMIT = "a" * 40
FIXTURE_PASSWORD = "publication-test-secret"


@contextmanager
def authenticated_git(remote):
    credentials = "Basic " + b64encode(f"fixture:{FIXTURE_PASSWORD}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def serve_git(self):
            if self.headers.get("Authorization") != credentials:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="publication fixture"')
                self.end_headers()
                return
            address = urlsplit(self.path)
            size = self.headers.get("Content-Length", "0")
            result = subprocess.run(
                ["git", "http-backend"], capture_output=True, timeout=10, check=True,
                input=self.rfile.read(int(size)),
                env={**os.environ, "GIT_PROJECT_ROOT": str(remote.parent), "GIT_HTTP_EXPORT_ALL": "1",
                     "REQUEST_METHOD": self.command, "PATH_INFO": address.path, "QUERY_STRING": address.query,
                     "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": size},
            )
            header, _, body = result.stdout.partition(b"\r\n\r\n")
            headers = dict(line.decode().split(": ", 1) for line in header.splitlines())
            self.send_response(int(headers.pop("Status", "200").split()[0]))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = serve_git

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/{remote.name}"
        finally:
            server.shutdown()
            worker.join(timeout=2)


class PublishedDeploymentTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.remote = self.root / "origin.git"
        self.git("init", "-q", "-b", "main")
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.config = self.checkout / ".agent-control/github"
        copytree(ROOT / "apps/github/config", self.config)
        self.write_config("apps.json", PROJECT)
        self.version = json.loads((ROOT / "apps/github/app.json").read_text())["version"]
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": RUNTIME_COMMIT},
        })
        (self.config / "local.pem").write_text("fixture key")
        (self.config / "local.sqlite3").write_text("fixture state")
        self.git("add", ".agent-control")
        self.git("commit", "-qm", "Publish configuration")
        self.published = self.git("rev-parse", "HEAD")
        self.git("push", "-q", str(self.remote), "main")
        self.git("remote", "add", "origin", URL + ".git")
        self.other = self.root / "feature"
        self.git("worktree", "add", "-q", "-b", "feature", str(self.other))
        for checkout in (self.checkout, self.other):
            (checkout / ".agent-control/github/apps.json").write_text("{}")
        self.patch(patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root / "data"),
                                          "XDG_CONFIG_HOME": str(self.root / "config"),
                                          "HOME": str(self.root), "AGENT_CONTROL_KEYS": str(self.root / "keys")}))
        os.environ.pop("AGENT_CONTROL_REPO", None)
        self.patch(patch.object(entry, "publication", self.publication, create=True))

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=self.checkout, check=True, capture_output=True, text=True, timeout=15,
        )
        return result.stdout.strip()

    def write_config(self, name, value):
        (self.config / name).write_text(json.dumps(value), encoding="utf-8")

    def publication(self, project):
        from agent_control.deployment import GitPublication
        return GitPublication(REPO, URL, str(self.remote))

    def invoke(self, *args, checkout=None):
        out, err = StringIO(), StringIO()
        previous = Path.cwd()
        try:
            os.chdir(checkout or self.checkout)
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["apps", *args])
        finally:
            os.chdir(previous)
        return code, out.getvalue(), err.getvalue()

    def deploy(self, *args):
        code, out, err = self.invoke("deploy", "github", *args, checkout=self.other)
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        report.pop("skipped", None)
        return report

    @contextmanager
    def controlled_wait(self):
        """Run fixture queries at the next loop tick with no wall-clock deadline."""
        tick = 0

        def submit(workers, collect, *args):
            future = Future()
            try:
                future.set_result(collect(*args))
            except Exception as error:
                future.set_exception(error)
            return future

        class Stop(Event):
            def wait(self, delay):
                nonlocal tick
                tick += delay
                return self.is_set()

        @contextmanager
        def stop_on_signal():
            yield Stop()

        from agent_control._apps.github import control

        clock = SimpleNamespace(monotonic=lambda: tick, time=lambda: tick)
        with patch.object(runner, "time", clock), patch.object(entry, "time", clock), \
                patch.object(deployment, "time", clock), patch.object(cli, "stop_on_signal", stop_on_signal), \
                patch.object(runner.SourceWorkers, "submit", submit), \
                patch.object(control, "wait_for_poll", return_value=(0, None)):
            yield

    @contextmanager
    def stop_on_watchdog(self, stop):
        @contextmanager
        def stop_on_signal():
            yield stop

        watchdog = Timer(30, stop.set)
        watchdog.start()
        try:
            with patch.object(cli, "stop_on_signal", stop_on_signal):
                yield
        finally:
            watchdog.cancel()

    def test_deploy_uses_git_credentials_without_disclosing_helper_diagnostics(self):
        from agent_control.deployment import GitPublication

        with authenticated_git(self.remote) as url, \
                patch.object(entry, "publication", return_value=GitPublication(REPO, URL, url)):
            self.git("config", "--global", "credential.helper", "")
            helper = f"credential.http://{urlsplit(url).netloc}.helper"
            self.git("config", "--global", helper,
                     f"!f() {{ if test \"$1\" = get; then echo {FIXTURE_PASSWORD} >&2; fi; }}; f")
            code, out, err = self.invoke("deploy", "github")
            self.assertEqual(code, 2, out + err)
            self.assertNotIn(FIXTURE_PASSWORD, out + err)
            self.assertIn("GIT_TERMINAL_PROMPT=0 git ls-remote origin", err)
            self.git("config", "--global", helper,
                     f"!f() {{ if test \"$1\" = get; then printf 'username=fixture\\npassword={FIXTURE_PASSWORD}\\n'; fi; }}; f")
            code, out, err = self.invoke("deploy", "github")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["commit"], self.published)
        self.assertNotIn(FIXTURE_PASSWORD, out + err)
        self.assertNotIn(FIXTURE_PASSWORD, (Path(report["configuration"]) / ".deployment.json").read_text())

    def test_deploy_through_a_symlinked_data_subdirectory(self):
        data = Path(os.environ["XDG_DATA_HOME"])
        data.mkdir()
        destination = self.root / "data-volume"
        destination.mkdir()
        (data / "agent-control").symlink_to(destination, target_is_directory=True)
        first = Path(self.deploy()["configuration"]).resolve(strict=True)
        self.assertIn(destination.resolve(), first.parents)
        code, out, err = self.invoke("status", "github")
        self.assertEqual(code, 0, out + err)

        self.git("commit", "--allow-empty", "-qm", "Publish a new release")
        self.git("push", "-q", str(self.remote), "main")
        report = self.deploy()
        active = Path(report["configuration"]).resolve(strict=True)
        self.assertEqual(report["commit"], self.git("rev-parse", "HEAD"))
        self.assertFalse(first.exists())
        self.assertEqual(list(active.parent.glob("release-*")), [active])

    def test_deploy_lists_every_skipped_configuration_file(self):
        for name in ("helper.sh", "说明.md"):
            (self.config / name).write_text("Not copied\n", encoding="utf-8")
        self.git("add", ".agent-control")
        self.git("commit", "-qm", "Publish an unsupported extension and filename")
        self.git("push", "-q", str(self.remote), "main")
        code, out, err = self.invoke("deploy", "github")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        skipped = ["helper.sh", "local.pem", "local.sqlite3", "说明.md"]
        self.assertEqual(report["skipped"], skipped)
        self.assertTrue(all(not (Path(report["configuration"]) / name).exists() for name in skipped))

    def test_two_role_worktrees_use_the_same_published_copy_and_notice_root(self):
        deployed = self.deploy()
        config = Path(deployed["configuration"]).resolve()
        self.assertEqual(deployed["commit"], self.published)
        self.assertNotIn(self.checkout, config.parents)
        self.assertNotIn(self.other, config.parents)
        self.assertFalse((config / "local.pem").exists())
        self.assertFalse((config / "local.sqlite3").exists())
        self.assertEqual(json.loads((config / "apps.json").read_text()), PROJECT)

        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(
            REPO,
            issues=[issue(1, "status:blocked")],
            pulls=[pull(2, "status:review")],
            histories={1: [label_event(1, "status:blocked")], 2: [label_event(2, "status:review")]},
        )
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0):
            for role, checkout in (("lead", self.checkout), ("reviewer", self.other)):
                with self.subTest(role=role):
                    path = checkout / f".agent-control/github/{role}.md"
                    path.write_text("Unpublished content\n")
                    state = self.root / f"{role}.sqlite3"
                    code, out, err = self.invoke("run", "github", "role", role, "wait", "--timeout", "1",
                                                 "--state", str(state), checkout=checkout)
                    self.assertEqual(code, 0, err + out)
                    notice = json.loads(out)
                    self.assertEqual(notice["configuration"], str(config))
                    self.assertTrue((config / notice["step"][1:].split("#", 1)[0]).is_file())
                    code, task, err = self.invoke("run", "github", "role", role, "task", notice["task"],
                                                  "--state", str(state), checkout=checkout)
                    self.assertEqual(code, 0, err + task)
                    self.assertEqual(json.loads(task)["configuration"], str(config))
            code, out, err = self.invoke("run", "github", "act", "implementer", "state-path", checkout=self.other)
            self.assertEqual(code, 0, err)
            self.assertTrue(out.strip().endswith(f"/{REPO}/implementer.sqlite3"))
            code, out, err = self.invoke("status", "github", checkout=self.other)
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertTrue(report["matches"])
            self.assertEqual(report["installed"]["runtime_commit"], RUNTIME_COMMIT)
        with patch.object(deployment, "installed_source", return_value=None), \
                patch.object(deployment.GitPublication, "read", side_effect=AssertionError("status fetched a release")):
            code, out, err = self.invoke("status", "github", checkout=self.other)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), deployed)

    def test_wait_delivers_and_applies_a_publication_without_stopping_peer_roles(self):
        deployed = self.deploy()
        earlier = Path(deployed["configuration"]).resolve()
        guide = self.config / "github-skills.md"
        guide.write_text(guide.read_text() + "\n# Revised guide\n")
        self.git("add", ".agent-control/github/github-skills.md")
        self.git("commit", "-qm", "Publish revised skills")
        self.git("push", "-q", str(self.remote), "main")

        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO)
        state = str(self.root / "wait.sqlite3")
        runtime = deployment.Deployment("github", REPO)
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.object(entry, "validate_publication"), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0), \
                runtime.use(self.version, role="lead", pin=True):
            args = ("run", "github", "role", "implementer", "wait", "--state", state)
            submit = runner.SourceWorkers.submit
            publication_query = Future()

            def defer_inspection(workers, collect, *inputs):
                if getattr(collect, "__func__", None) is deployment.PublishedUpdates.inspect:
                    return publication_query
                return submit(workers, collect, *inputs)

            with patch.object(runner.SourceWorkers, "submit", defer_inspection):
                code, out, err = self.invoke(*args, "--timeout", "5", checkout=self.other)
            self.assertEqual((code, out), (3, ""), err)
            self.assertEqual(runtime.role_status("implementer")["commit"], deployed["commit"])

            code, out, err = self.invoke(*args, "--timeout", "5", checkout=self.other)
            self.assertEqual(code, 0, out + err)
            notice = json.loads(out)
            self.assertEqual(notice["kind"], "deployment_update")
            self.assertEqual(notice["message"]["files"], ["github-skills.md"])
            self.assertEqual(notice["configuration"], str(earlier))
            self.assertEqual(runtime.role_status("implementer")["commit"], self.git("rev-parse", "HEAD"))
            self.assertEqual(Path(runtime.role_status("lead")["configuration"]), earlier)
            code, out, err = self.invoke(*args, "--timeout", "0")
            self.assertEqual(code, 3, out + err)
            self.assertFalse(out)
            code, out, err = self.invoke("run", "github", "role", "implementer", "task", notice["task"],
                                         "--state", state)
            self.assertEqual(code, 0, out + err)
            self.assertEqual(json.loads(out)["state"], "done")

    def test_wait_finishes_program_update_only_after_matching_install_starts(self):
        earlier = self.deploy()
        target = "b" * 40
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": target},
        })
        self.git("add", ".agent-control/github/.installed.json")
        self.git("commit", "-qm", "Publish a new runtime pin")
        self.git("push", "-q", str(self.remote), "main")

        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO)
        args = ("run", "github", "role", "implementer", "wait", "--state", str(self.root / "wait.sqlite3"))
        with self.controlled_wait(), patch.object(entry, "validate_publication"), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0), \
                patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)) as installed:
            code, out, err = self.invoke(*args, "--timeout", "5")
            self.assertEqual(code, 0, out + err)
            notice = json.loads(out)
            self.assertEqual(notice["message"]["action"], "program")
            runtime = deployment.Deployment("github", REPO)
            self.assertEqual(runtime.role_status("implementer")["commit"], earlier["commit"])
            installed.return_value = URL, target
            code, out, err = self.invoke(*args, "--timeout", "0")
            self.assertEqual(code, 3, out + err)
            self.assertFalse(out)
            self.assertEqual(runtime.role_status("implementer")["runtime_commit"], target)
            _, task, _, _ = Store(self.root / "wait.sqlite3").deployment_update()
            self.assertEqual((task["id"], task["state"]), (notice["task"], "done"))

    def test_stopping_a_role_cancels_github_workers_waiting_for_the_next_poll(self):
        self.deploy()
        stop, release = Event(), Event()
        calls = []

        def signal_for_poll(_):
            calls.append(current_thread())
            if len(calls) >= 3:
                stop.set()
            return None

        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + (120 if release.is_set() else 0),
                                time=time.time, sleep=time.sleep)
        with self.deployment_fixture():
            from agent_control._apps.github import control

            with self.stop_on_watchdog(stop), \
                    patch.object(control, "read_signal", signal_for_poll), patch.object(control, "time", clock):
                try:
                    code, out, err = self.invoke("run", "github", "role", "implementer", "wait",
                                                 "--state", str(self.root / "polling.sqlite3"))
                    self.assertEqual((code, out), (0, ""), err)
                    self.assertGreaterEqual(len(calls), 3, "the next polling worker was never started")
                    self.assertFalse(any(worker.is_alive() for worker in calls),
                                     "a completed listener still owns GitHub query workers")
                finally:
                    release.set()
                    for worker in set(calls):
                        worker.join(timeout=2)

    def test_stopping_a_lead_role_during_an_idle_read_skips_the_next_page_quietly(self):
        self.deploy()
        stop, idle_closed = Event(), Event()
        requests = []
        original_application = entry.role_application
        original_run = subprocess.run
        first_page = f"repos/{REPO}/issues?state=open&per_page=100"
        next_page = first_page + "&page=2"

        def application(*args, **kwargs):
            app = original_application(*args, **kwargs)
            reader = app.controller.sources["github-idle"].collect
            original_close = reader.close

            def close():
                original_close()
                idle_closed.set()

            reader.close = close
            return app

        def request(command, *args, **kwargs):
            if command[0] != "fixture-gh":
                return original_run(command, *args, **kwargs)
            headers = "HTTP/2.0 200 OK"
            if kwargs["env"]["GH_TOKEN"] == "fixture-idle":
                requests.append(command[-1])
                if command[-1] == first_page:
                    stop.set()
                    self.assertTrue(idle_closed.wait(5), "the idle query never received its close signal")
                    headers += f'\nLink: <https://api.github.com/{next_page}>; rel="next"'
            return subprocess.CompletedProcess(command, 0, headers + "\n\n[]", "")

        with self.deployment_fixture(real_queries=True):
            from agent_control._apps.github import control

            with self.stop_on_watchdog(stop), patch.object(entry, "role_application", application), \
                    patch.multiple(control, tool=lambda name: "fixture-gh",
                                   environment=lambda role: {"GH_TOKEN": "fixture-role"},
                                   activity_environment=lambda repository: {"GH_TOKEN": "fixture-idle"}), \
                    patch.object(subprocess, "run", request):
                code, out, err = self.invoke("run", "github", "role", "lead", "wait",
                                             "--state", str(self.root / "idle-reading.sqlite3"))
        self.assertEqual((code, out), (0, ""), err)
        self.assertEqual(requests, [first_page])
        self.assertNotIn("GitHub polling stopped", err)

    @contextmanager
    def deployment_fixture(self, *, real_queries=False):
        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        github = control.github if real_queries else GitHubFixture(REPO)
        with patch.object(entry, "validate_publication"), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=github, github_time=lambda: 0), \
                patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)) as installed:
            yield installed

    def publish_files(self, message, *names):
        self.git("add", *(f".agent-control/github/{name}" for name in names))
        self.git("commit", "-qm", message)
        self.git("push", "-q", str(self.remote), "main")
        return self.git("rev-parse", "HEAD")

    def revise_guide(self, name):
        guide = self.config / name
        guide.write_text(guide.read_text() + "\n<!-- Changed in published configuration. -->\n")

    def pin_runtime(self, commit):
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": commit},
        })

    def test_offline_role_notices_all_files_changed_across_multiple_releases(self):
        self.deploy()
        state = str(self.root / "offline.sqlite3")
        wait = ("run", "github", "role", "implementer", "wait", "--timeout", "0", "--state", state)
        target = "b" * 40
        with self.deployment_fixture() as installed:
            self.assertEqual(self.invoke(*wait)[:2], (3, ""))
            self.pin_runtime(target)
            self.revise_guide("implementer.md")
            self.publish_files("Publish work instructions and a new program", "implementer.md", ".installed.json")
            self.revise_guide("github-skills.md")
            removed = "claude-code-example.json"
            (self.config / removed).unlink()
            commit = self.publish_files("Update a skill and remove an example", "github-skills.md", removed)
            installed.return_value = (URL, target)

            code, out, err = self.invoke(*wait)
            self.assertEqual(code, 0, out + err)
            notice = json.loads(out)
            self.assertEqual(notice["kind"], "deployment_update")
            self.assertEqual(notice["message"]["commit"], commit)
            self.assertEqual(notice["message"]["files"], [removed, "github-skills.md", "implementer.md"])
            self.assertFalse((Path(notice["configuration"]) / removed).exists())
            self.assertEqual(self.invoke(*wait)[:2], (3, ""))

    def test_program_install_reports_files_added_since_the_original_notice(self):
        self.deploy()
        state = str(self.root / "manual.sqlite3")
        role = ("run", "github", "role", "implementer")
        wait = (*role, "wait", "--state", state, "--timeout")
        target = "b" * 40
        with self.deployment_fixture() as installed, self.controlled_wait():
            self.pin_runtime(target)
            self.revise_guide("implementer.md")
            self.publish_files("Update instructions and program", "implementer.md", ".installed.json")
            code, out, err = self.invoke(*wait, "3")
            self.assertEqual(code, 0, out + err)
            original = json.loads(out)
            self.assertEqual(original["message"]["files"], ["implementer.md"])
            self.revise_guide("github-skills.md")
            latest = self.publish_files("Publish another skill", "github-skills.md")
            installed.return_value = (URL, target)

            code, out, err = self.invoke(*wait, "0")
            self.assertEqual(code, 0, out + err)
            changed = json.loads(out)
            self.assertEqual(changed["task"], original["task"])
            self.assertEqual(changed["message"]["commit"], latest)
            self.assertEqual(changed["message"]["files"], ["github-skills.md", "implementer.md"])
            code, out, err = self.invoke(*role, "task", original["task"], "--state", state)
            self.assertEqual(code, 0, out + err)
            task = json.loads(out)
            self.assertEqual(task["state"], "done")
            self.assertEqual(task["data"]["files"], changed["message"]["files"])
            self.assertEqual(self.invoke(*wait, "0")[:2], (3, ""))

    def test_explicit_deploy_reports_config_delta_after_pruning_the_old_release(self):
        from agent_control.deployment import PublishedUpdates

        old = Path(self.deploy()["configuration"]).resolve()
        state = str(self.root / "redeployed.sqlite3")
        wait = ("run", "github", "role", "implementer", "wait", "--timeout", "0", "--state", state)
        with self.deployment_fixture():
            self.assertEqual(self.invoke(*wait)[:2], (3, ""))
            self.revise_guide("implementer.md")
            commit = self.publish_files("Update a deployed rule", "implementer.md")
            self.deploy()
            self.assertFalse(old.exists())

            with patch.object(PublishedUpdates, "write_notice", side_effect=OSError("stdout closed")):
                code, out, err = self.invoke(*wait)
            self.assertEqual((code, out), (2, ""), err)
            _, pending, written, _ = Store(state).deployment_update()
            self.assertFalse(written)
            self.assertEqual(pending["data"]["commit"], commit)
            self.assertEqual(pending["data"]["files"], ["implementer.md"])

            self.revise_guide("github-skills.md")
            commit = self.publish_files("Deploy another skill before the notice was delivered", "github-skills.md")
            self.deploy()
            code, out, err = self.invoke(*wait)
            self.assertEqual(code, 0, out + err)
            notice = json.loads(out)
            self.assertEqual(notice["message"]["commit"], commit)
            self.assertEqual(notice["task"], pending["id"])
            self.assertEqual(notice["message"]["files"], ["github-skills.md", "implementer.md"])
            self.assertEqual(self.invoke(*wait)[:2], (3, ""))

    def test_legacy_roles_notice_the_same_update_after_one_role_moves_the_shared_copy(self):
        from agent_control import Controller, deployment
        from agent_control.workflow import Application, Workflow

        old = self.deploy()
        runtime = deployment.Deployment("github", REPO)
        runtime.baseline_file.unlink(missing_ok=True)
        states = {role: str(self.root / f"old-{role}.sqlite3") for role in ("lead", "implementer")}
        for role, state in states.items():
            app = Application(Path(old["configuration"]), Controller(role), Workflow((), {}))
            self.assertEqual(run(app, Store(state), Event(), once=True, timeout=0, out=StringIO()), 3)

        target = "b" * 40
        self.pin_runtime(target)
        self.revise_guide("implementer.md")
        commit = self.publish_files("Publish a shared program and instructions", ".installed.json", "implementer.md")
        with self.deployment_fixture() as installed:
            installed.return_value = (URL, target)
            for role, state in states.items():
                wait = ("run", "github", "role", role, "wait", "--timeout", "0", "--state", state)
                code, out, err = self.invoke(*wait)
                self.assertEqual(code, 0, out + err)
                notice = json.loads(out)
                self.assertEqual(notice["message"]["commit"], commit)
                self.assertEqual(notice["message"]["files"], ["implementer.md"])
                self.assertEqual(self.invoke(*wait)[:2], (3, ""))

    def test_blocked_business_task_still_requires_acknowledging_an_update(self):
        deployed = self.deploy()
        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO, issues=[issue(2, "status:ready")], histories={2: [label_event(2, "status:ready")]})
        state = str(self.root / "wait.sqlite3")
        args = ("run", "github", "role", "implementer")
        runtime = deployment.Deployment("github", REPO)
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.object(entry, "validate_publication"), patch.object(control, "github_time", return_value=0), \
                patch.object(control, "github", side_effect=fixture) as query:
            code, out, err = self.invoke(*args, "wait", "--timeout", "2", "--state", state)
            self.assertEqual(code, 0, out + err)
            business = json.loads(out)
            self.assertEqual(business["event"], "issue.ready")

            query.side_effect = RuntimeError("GitHub query unavailable")
            code, out, err = self.invoke(*args, "wait", "--timeout", "0", "--state", state)
            self.assertEqual((code, out), (3, ""), err)
            saved = Store(state).tasks()[0]
            self.assertEqual(saved["id"], business["task"])
            self.assertTrue(saved["blocked"])

            guide = self.config / "github-skills.md"
            guide.write_text(guide.read_text() + "\n# New rules while GitHub is unavailable\n")
            self.git("add", ".agent-control/github/github-skills.md")
            self.git("commit", "-qm", "Publish skill during query outage")
            self.git("push", "-q", str(self.remote), "main")
            code, out, err = self.invoke(*args, "wait", "--timeout", "2", "--state", state)
            self.assertEqual(code, 0, out + err)
            notice = json.loads(out)
            self.assertEqual(notice["kind"], "deployment_update")
            self.assertEqual(runtime.role_status("implementer")["commit"], deployed["commit"])
            code, out, err = self.invoke(*args, "update-ready", notice["task"], "--state", state)
            self.assertEqual(code, 0, out + err)
            with patch.object(entry.os, "execvp"):
                code, out, err = self.invoke(*args, "wait", "--timeout", "8", "--state", state)
            self.assertIn(code, (None, 3), err)
            self.assertFalse(out)
            self.assertEqual(runtime.role_status("implementer")["commit"], self.git("rev-parse", "HEAD"))
            code, out, err = self.invoke(*args, "wait", "--timeout", "0", "--state", state)
            self.assertEqual((code, out), (3, ""), err)
            self.assertEqual(Store(state).tasks()[0]["id"], business["task"])

    def test_manually_installed_program_is_accepted_after_a_docs_only_release(self):
        from agent_control import deployment
        publication = deployment.GitPublication(REPO, URL, self.remote.as_uri())
        self.patch(patch.object(entry, "publication", return_value=publication))
        package = self.checkout / "agent_control"
        package.mkdir()
        program = package / "cli.py"
        program.write_text("# old program")
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": "publication"},
        })
        self.git("add", ".agent-control/github/.installed.json", "agent_control")
        self.git("commit", "-qm", "Publish the old program")
        self.git("push", "-q", str(self.remote), "main")
        old_runtime = self.git("rev-parse", "HEAD")
        self.deploy()
        deployed = deployment.Deployment("github", REPO)
        tool = deployed.root / "runtime-previous"
        environment = tool / "tools" / "agent-control"
        internal = environment / "bin" / "agent-control"
        internal.parent.mkdir(parents=True)
        internal.touch()
        launcher = tool / "bin" / "agent-control"
        launcher.parent.mkdir()
        launcher.symlink_to(internal)
        with deployed.prepare(publication, "main") as (stage, record, _):
            record["launcher"] = launcher.relative_to(deployed.root).as_posix()
            (stage / ".deployment.json").write_text(json.dumps(record))
            deployed.apply(stage, record, "implementer")
        program.write_text("# new program")
        self.git("add", "agent_control/cli.py")
        self.git("commit", "-qm", "Publish the new program")
        self.git("push", "-q", str(self.remote), "main")
        new_runtime = self.git("rev-parse", "HEAD")

        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO)
        state = str(self.root / "wait.sqlite3")
        args = ("run", "github", "role", "implementer", "wait", "--state", state)
        with self.controlled_wait(), patch.object(entry, "validate_publication"), \
                patch.object(sys, "prefix", str(environment)), \
                patch.object(entry.os, "execv", side_effect=AssertionError("restarted the current program")), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0), \
                patch.object(deployment, "installed_source", return_value=(URL, old_runtime)) as installed:
            code, out, err = self.invoke(*args, "--timeout", "2")
            self.assertEqual(code, 0, out + err)
            notice = json.loads(out)
            self.assertEqual(notice["message"]["runtime_commit"], new_runtime)
            (self.checkout / "notes.md").write_text("More documentation")
            self.git("add", "notes.md")
            self.git("commit", "-qm", "Publish documentation while the program is installing")
            self.git("push", "-q", str(self.remote), "main")
            latest = self.git("rev-parse", "HEAD")

            installed.return_value = URL, self.published
            code, out, err = self.invoke(*args, "--timeout", "0")
            self.assertEqual((code, out), (2, ""), err)
            self.assertIn(f"git+{URL}@{latest}", err)
            self.assertNotIn(f"git+{URL}@{old_runtime}", err)

            installed.return_value = URL, new_runtime
            code, out, err = self.invoke(*args, "--timeout", "0")
            self.assertEqual((code, out), (3, ""), err)
            active = deployment.Deployment("github", REPO).role_status("implementer")
            self.assertEqual((active["commit"], active["runtime_commit"]), (latest, new_runtime))
            self.assertEqual(deployed.launcher(active), launcher)
            _, task, _, _ = Store(state).deployment_update()
            self.assertEqual((task["id"], task["state"]), (notice["task"], "done"))

    def test_role_start_reclaims_only_abandoned_candidate_directories(self):
        self.deploy()
        from agent_control import deployment
        runtime = deployment.Deployment("github", REPO)
        abandoned = runtime.root / ".candidate-abandoned"
        abandoned.mkdir()
        (abandoned / "unfinished").touch()
        with runtime.prepare(self.publication(self.checkout), "main") as (stage, _, _), \
                patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                runtime.use(self.version, role="lead", pin=True):
            self.assertTrue((stage / "lead.md").is_file())
            self.assertFalse(abandoned.exists())

    def test_repeated_install_failure_does_not_starve_wait_business_notices(self):
        self.deploy()
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": "b" * 40},
        })
        self.git("add", ".agent-control/github/.installed.json")
        self.git("commit", "-qm", "Pin an unavailable runtime")
        self.git("push", "-q", str(self.remote), "main")
        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO)
        args = ("run", "github", "role", "implementer", "wait", "--auto-install",
                "--timeout", "2", "--state", str(self.root / "wait.sqlite3"))
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0), \
                patch.object(deployment.Deployment, "install_program", side_effect=ValueError("uv failed")):
            code, out, err = self.invoke(*args)
            self.assertEqual(code, 0, out + err)
            self.assertEqual(json.loads(out)["kind"], "deployment_update")
            fixture.issues = [issue(4, "status:ready")]
            fixture.histories[4] = [label_event(4, "status:ready")]
            code, out, err = self.invoke(*args)
            self.assertEqual(code, 0, out + err)
            self.assertTrue(out, err)
            self.assertEqual(json.loads(out)["event"], "issue.ready")
            code, out, err = self.invoke(*args)
            self.assertEqual((code, out), (3, ""), err)

    def test_wait_delivers_business_while_publication_source_is_blocked(self):
        self.deploy()
        querying, release, finished = Event(), Event(), Event()
        stop = Event()
        workers = []

        def slow_head(*args):
            workers.append(current_thread())
            querying.set()
            release.wait(30)
            finished.set()
            return "main", self.published

        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO, issues=[issue(2, "status:ready")], histories={2: [label_event(2, "status:ready")]})

        def business_query(path, **options):
            if not querying.wait(30):
                raise TimeoutError("the publication query did not start")
            return fixture(path, **options)

        with self.stop_on_watchdog(stop), \
                patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=business_query, github_time=lambda: 0), \
                patch.object(deployment.GitPublication, "latest", side_effect=slow_head):
            try:
                code, out, err = self.invoke("run", "github", "role", "implementer", "wait",
                                             "--state", str(self.root / "wait.sqlite3"))
                self.assertEqual(code, 0, out + err)
                self.assertFalse(finished.is_set(), "the publication query returned before the notice")
                self.assertEqual(json.loads(out)["event"], "issue.ready")
            finally:
                release.set()
                for worker in workers:
                    worker.join(timeout=2)

    def test_wait_observes_the_configured_release_branch_and_ignores_main(self):
        self.git("branch", "release", self.published)
        self.git("push", "-q", str(self.remote), "release")
        self.deploy("--branch", "release")
        self.git("switch", "-q", "release")
        guide = self.config / "github-skills.md"
        guide.write_text(guide.read_text() + "\n# Release update\n")
        self.git("add", ".agent-control/github/github-skills.md")
        self.git("commit", "-qm", "Publish release branch skill")
        self.git("push", "-q", str(self.remote), "release")
        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO)
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.object(entry, "validate_publication"), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0):
            code, out, err = self.invoke("run", "github", "role", "implementer", "wait", "--timeout", "2",
                                         "--state", str(self.root / "wait.sqlite3"))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)["message"]["branch"], "release")
        self.assertEqual(deployment.Deployment("github", REPO).role_status("implementer")["commit"],
                         self.git("rev-parse", "HEAD"))

    def test_wait_records_a_docs_only_publication_without_requiring_program_install(self):
        guide = self.checkout / "notes.md"
        guide.write_text("Old project notes")
        package = self.checkout / "agent_control"
        package.mkdir()
        (package / "cli.py").write_text("# program")
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": "publication"},
        })
        self.git("add", ".agent-control/github/.installed.json", "notes.md", "agent_control")
        self.git("commit", "-qm", "Publish self-hosted release")
        self.git("push", "-q", str(self.remote), "main")
        program = self.git("rev-parse", "HEAD")
        self.deploy()
        guide.write_text("New project notes")
        manifest_path = self.config / ".installed.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["version"] = "9.9.9"
        self.write_config(".installed.json", manifest)
        self.git("add", "notes.md", ".agent-control/github/.installed.json")
        self.git("commit", "-qm", "Change project notes only")
        self.git("push", "-q", str(self.remote), "main")
        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        fixture = GitHubFixture(REPO)
        args = ("run", "github", "role", "implementer", "wait", "--timeout", "2",
                "--state", str(self.root / "wait.sqlite3"))
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, program)), \
                patch.object(entry, "validate_publication"), \
                patch.multiple(control, REPO=REPO, APPS=PROJECT, github=fixture, github_time=lambda: 0):
            code, out, err = self.invoke(*args)
            self.assertEqual((code, out), (3, ""), err)
            active = deployment.Deployment("github", REPO).role_status("implementer")
            self.assertEqual((active["commit"], active["runtime_commit"]), (self.git("rev-parse", "HEAD"), program))
            self.assertEqual((active["configuration_version"], active["app_version"]), ("9.9.9", self.version))

            (package / "cli.py").write_text("# new program")
            self.git("add", "agent_control/cli.py")
            self.git("commit", "-qm", "Change program")
            self.git("push", "-q", str(self.remote), "main")
            code, out, err = self.invoke(*args)
            self.assertEqual(code, 0, err)
            notice = json.loads(out)
            self.assertEqual(notice["message"]["action"], "program")
            self.assertEqual(notice["message"]["runtime_commit"], self.git("rev-parse", "HEAD"))

    def test_auto_install_recovers_capacity_without_removing_a_peers_install(self):
        self.deploy()
        from agent_control import deployment
        runtime = deployment.Deployment("github", REPO)
        retained = runtime.root / "runtime-retained"
        launcher = retained / "bin" / "agent-control"
        launcher.parent.mkdir(parents=True)
        launcher.touch()
        with runtime.prepare(self.publication(self.checkout), "main") as (stage, record, _):
            record["launcher"] = launcher.relative_to(runtime.root).as_posix()
            (stage / ".deployment.json").write_text(json.dumps(record))
            runtime.apply(stage, record, "lead")
        for number in range(deployment.MAX_MANAGED_TOOLS):
            (runtime.root / f"runtime-abandoned{number}").mkdir()

        def uv_and_probe(command, **options):
            if command[0] == "uv":
                binary = Path(options["env"]["UV_TOOL_BIN_DIR"]) / "agent-control"
                binary.parent.mkdir()
                binary.touch()
                return subprocess.CompletedProcess(command, 0)
            expected = {field: record[field] for field in ("framework", "app_version", "runtime_url", "runtime_commit")}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(expected))

        with runtime.prepare(self.publication(self.checkout), "main") as (stage, record, _), \
                patch.object(deployment.subprocess, "run", side_effect=uv_and_probe):
            installed = runtime.install_program(record, stage, lambda *_: None)
        self.assertEqual(runtime.launcher(runtime.role_status("lead")), launcher)
        self.assertTrue(installed.exists())
        self.assertEqual(set(runtime.root.glob("runtime-*")), {retained, installed.parent.parent})

    def test_auto_install_preserves_new_launcher_when_peer_adopted_same_publication_manually(self):
        self.deploy()
        from agent_control import deployment
        runtime = deployment.Deployment("github", REPO)
        self.git("commit", "--allow-empty", "-qm", "Publish another release")
        self.git("push", "-q", str(self.remote), "main")
        with runtime.prepare(self.publication(self.checkout), "main") as (stage, record, _):
            lead = runtime.apply(stage, record, "lead")
        self.assertIsNone(runtime.launcher(lead))
        with runtime.prepare(self.publication(self.checkout), "main") as (stage, record, _):
            launcher = runtime.root / "runtime-new" / "bin" / "agent-control"
            launcher.parent.mkdir(parents=True)
            launcher.touch()
            record["launcher"] = launcher.relative_to(runtime.root).as_posix()
            (stage / ".deployment.json").write_text(json.dumps(record))
            implementation = runtime.apply(stage, record, "implementer")
        self.assertEqual(runtime.launcher(implementation), launcher)
        self.assertIsNone(runtime.launcher(runtime.role_status("lead")))

    def test_wrong_package_revision_cannot_start_a_role(self):
        self.deploy()
        from agent_control import deployment
        with patch.object(deployment, "installed_source", return_value=(URL, "b" * 40)), \
                patch.object(github_app, "configure") as configure:
            code, _, err = self.invoke("run", "github", "role", "lead", "status")
        self.assertEqual(code, 2, err)
        self.assertIn(RUNTIME_COMMIT, err)
        self.assertIn("uv tool install --reinstall", err)
        configure.assert_not_called()

    def test_status_points_to_listener_start_when_the_new_runtime_is_installed(self):
        from agent_control import deployment

        self.deploy()
        existing = deployment.Deployment("github", REPO)
        original = existing.status()
        runtime = "b" * 40
        self.write_config(".installed.json", {
            "name": "github", "version": self.version, "files": {},
            "runtime": {"framework": __version__, "url": URL, "commit": runtime},
        })
        self.git("add", ".agent-control/github/.installed.json")
        self.git("commit", "-qm", "Publish configuration for the new runtime")
        self.git("push", "-q", str(self.remote), "main")
        state = self.root / "status.sqlite3"
        expected = {"action": "start_listener", "commit": self.git("rev-parse", "HEAD"), "runtime_commit": runtime}
        with patch.object(deployment, "installed_source", return_value=(URL, runtime)):
            for args in (("status", "github"), ("run", "github", "role", "implementer", "status", "--state", str(state))):
                with self.subTest(args=args):
                    code, out, err = self.invoke(*args)
                    self.assertEqual(code, 0, out + err)
                    self.assertEqual(json.loads(out)["next_action"], expected)
                    self.assertNotIn("uv tool install", err)
        self.assertFalse(state.exists())
        self.assertEqual(existing.status(), original)

    def test_wrong_revision_names_the_uv_directories_of_this_installation(self):
        self.deploy()
        from agent_control import deployment

        tools = self.root / "project tools"
        environment = tools / "agent-control"
        internal = environment / "bin/agent-control"
        internal.parent.mkdir(parents=True)
        internal.touch()
        (environment / "uv-receipt.toml").touch()
        launcher = self.root / "project bin/agent-control"
        launcher.parent.mkdir()
        launcher.symlink_to(internal)
        with patch.object(sys, "argv", [str(launcher)]), patch.object(sys, "prefix", str(environment)), \
                patch.object(deployment, "installed_source", return_value=(URL, "b" * 40)):
            code, _, err = self.invoke("run", "github", "role", "lead", "status")
        self.assertEqual(code, 2, err)
        self.assertIn(f"UV_TOOL_DIR='{tools}'", err)
        self.assertIn(f"UV_TOOL_BIN_DIR='{launcher.parent}'", err)
        self.assertIn(f"uv tool install --reinstall git+{URL}@{RUNTIME_COMMIT}", err)

    def test_old_notice_and_task_are_read_from_the_original_state_file(self):
        fixture = GitHubFixture(REPO, issues=[issue(1, "status:ready")],
                                histories={1: [label_event(1, "status:ready")]})
        app, collector = project_role(self.config, "implementer", repo=REPO)
        state = self.root / "old.sqlite3"
        output = StringIO()
        with patch.dict(collector.__globals__, {"github": fixture, "github_time": lambda: 0, "QUERY_INTERVAL": 0}):
            self.assertEqual(run(app, Store(state), Event(), once=True, timeout=1, out=output), 0)
        earlier = json.loads(output.getvalue())
        self.assertNotIn("configuration", earlier)
        deployed = self.deploy()
        from agent_control import deployment
        launcher = self.root / "role bin/agent-control"
        launcher.parent.mkdir()
        launcher.touch()
        with patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.object(sys, "argv", [str(launcher)]):
            code, out, err = self.invoke("run", "github", "role", "implementer", "task", earlier["task"],
                                         "--state", str(state), checkout=self.other)
        self.assertEqual(code, 0, err)
        task = json.loads(out)
        self.assertEqual(task["id"], earlier["task"])
        self.assertEqual(task["step_ref"], earlier["step"])
        self.assertEqual(task["configuration"], deployed["configuration"])
        self.assertEqual(task["check"][:6], [str(launcher), "apps", "run", "github", "role", "implementer"])

    def test_a_running_role_keeps_the_active_copy_and_a_bad_publish_does_not_replace_it(self):
        from agent_control import deployment
        earlier = self.deploy()
        runtime = deployment.Deployment("github", REPO)
        with patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), runtime.use(self.version):
            code, _, err = self.invoke("deploy", "github")
            self.assertEqual(code, 2, err)
            self.assertIn("is in use", err)

        self.write_config(".installed.json", {"name": "github", "version": self.version, "files": {}})
        self.git("add", ".agent-control/github/.installed.json")
        self.git("commit", "-qm", "Publish missing runtime pin")
        self.git("push", "-q", str(self.remote), "main")
        code, _, err = self.invoke("deploy", "github")
        self.assertEqual(code, 2, err)
        self.assertIn("no runtime pin", err)
        code, out, err = self.invoke("status", "github")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), earlier)

    def test_explicit_published_branch_is_remembered_independent_of_worktree_branch(self):
        self.git("branch", "released", self.published)
        self.git("push", "-q", str(self.remote), "released")
        released = self.deploy("--branch", "released", "--expect-commit", self.published)
        self.assertEqual((released["branch"], released["commit"]), ("released", self.published))
        self.assertEqual(self.deploy(), released)
        code, _, err = self.invoke("deploy", "github", "--expect-commit", "c" * 40)
        self.assertEqual(code, 2, err)
        self.assertIn(self.published, err)
        code, out, err = self.invoke("status", "github")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), released)

    def test_publication_head_does_not_follow_a_branch_under_review(self):
        source = self.publication(self.checkout)
        self.git("switch", "-qc", "under-review")
        self.git("commit", "--allow-empty", "-qm", "Change under review")
        self.git("push", "-q", str(self.remote), "under-review")
        self.assertEqual(source.latest(), ("main", self.published))
        self.git("switch", "-q", "main")
        self.git("merge", "--ff-only", "under-review")
        self.git("push", "-q", str(self.remote), "main")
        self.assertEqual(source.latest(), ("main", self.git("rev-parse", "HEAD")))

    def test_deploy_refuses_a_skill_outside_its_publication(self):
        guide = self.config / "implementer.md"
        guide.write_text(guide.read_text().replace("@github-skills.md#", "@../unpublished.md#"))
        self.git("add", ".agent-control/github/implementer.md")
        self.git("commit", "-qm", "Publish an out-of-directory Skill reference")
        self.git("push", "-q", str(self.remote), "main")
        code, _, err = self.invoke("deploy", "github")
        self.assertEqual(code, 2, err)
        self.assertIn("publish the referenced file inside", err)
        self.assertNotIn("example/fixture", err)

    def test_deploy_reports_the_pinned_runtime_when_an_old_validator_rejects_it(self):
        from agent_control import deployment

        workflow = self.config / "lead.md"
        workflow.write_text(workflow.read_text().replace("- needs: github\n", "- needs: github, github-future\n", 1))
        commit = self.publish_files("Use a source that requires the pinned program", "lead.md")
        with patch.object(deployment, "installed_source", return_value=(URL, "b" * 40)):
            code, out, err = self.invoke("deploy", "github")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("unknown sources: github-future", err)
        self.assertIn(f"deployment {commit} needs framework {__version__} and app {self.version} from {RUNTIME_COMMIT}", err)
        self.assertIn(f"uv tool install --reinstall git+{URL}@{RUNTIME_COMMIT}", err)
        self.assertNotIn("example/fixture", err)
        code, out, err = self.invoke("status", "github")
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["configuration"])

    def test_mismatched_managed_program_reports_the_required_version_without_relaunching(self):
        from agent_control import deployment

        self.deploy()
        target = deployment.Deployment("github", REPO)
        environment = target.root / "runtime-current"
        launcher = environment / "bin" / "agent-control"
        launcher.parent.mkdir(parents=True)
        launcher.touch()
        path = target.configuration / deployment.DEPLOYMENT_RECORD
        record = json.loads(path.read_text())
        record["launcher"] = launcher.relative_to(target.root).as_posix()
        path.write_text(json.dumps(record), encoding="utf-8")
        with patch.object(sys, "prefix", str(environment)), \
                patch.object(deployment, "installed_source", return_value=(URL, "b" * 40)), \
                patch.object(deployment.os, "execve") as relaunch:
            code, out, err = self.invoke("update", "github")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn(f"app {self.version} from {RUNTIME_COMMIT}", err)
        self.assertIn("--use-invoked-program", err)
        relaunch.assert_not_called()

    def test_reference_section_is_checked_in_preview_offline_tests_and_deploy(self):
        from agent_control import deployment

        deployed = self.deploy()
        self.write_config("apps.json", PROJECT)
        workflow = self.config / "reviewer.md"
        workflow.write_text(workflow.read_text().replace("@github-skills.md#review-pr", "@github-skills.md#不存在"))
        for command in (("run", "github", "--preview", "role", "reviewer", "check"),
                        ("run", "github", "--preview", "test")):
            with self.subTest(command=command), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)):
                code, _, err = self.invoke(*command)
                self.assertEqual(code, 2, err)
                for detail in ("reviewer.md", "审核 PR", "@github-skills.md#不存在"):
                    self.assertIn(detail, err)
        self.git("add", ".agent-control/github/reviewer.md")
        self.git("commit", "-qm", "Publish missing Skill section")
        self.git("push", "-q", str(self.remote), "main")
        for installed in (RUNTIME_COMMIT, "b" * 40):
            with self.subTest(installed=installed), patch.object(deployment, "installed_source", return_value=(URL, installed)):
                code, _, err = self.invoke("deploy", "github")
                self.assertEqual(code, 2, err)
                for detail in ("reviewer.md", "审核 PR", "@github-skills.md#不存在"):
                    self.assertIn(detail, err)
                self.assertEqual("uv tool install" in err, installed != RUNTIME_COMMIT)
        _, out, err = self.invoke("status", "github")
        self.assertEqual(json.loads(out)["commit"], deployed["commit"], err)

    def test_invalid_reference_update_keeps_the_running_configuration_and_records_the_reason(self):
        deployed = self.deploy()
        skill = self.config / "github-skills.md"
        skill.write_text(skill.read_text().replace("## review-pr\n", "## renamed-review\n"))
        self.git("add", ".agent-control/github/github-skills.md")
        self.git("commit", "-qm", "Rename referenced Skill section")
        self.git("push", "-q", str(self.remote), "main")

        from agent_control import deployment
        with patch.multiple(github_app, REPO=REPO, APPS=PROJECT, create=True):
            from agent_control._apps.github import control
        state = self.root / "wait.sqlite3"
        with self.controlled_wait(), patch.object(deployment, "installed_source", return_value=(URL, RUNTIME_COMMIT)), \
                patch.object(entry, "validate_publication", lambda directory, project, python=None:
                             entry.validate_candidate(directory, project)), \
                patch.multiple(control, github=GitHubFixture(REPO), github_time=lambda: 0):
            code, out, err = self.invoke("run", "github", "role", "implementer", "wait", "--timeout", "5",
                                         "--state", str(state))
        self.assertEqual(code, 0, out + err)
        notice = json.loads(out)
        running, task, _, _ = Store(state).deployment_update()
        self.assertEqual(notice["task"], task["id"])
        self.assertEqual(task["data"]["action"], "invalid")
        for detail in ("reviewer.md", "审核 PR", "@github-skills.md#review-pr"):
            self.assertIn(detail, task["data"]["error"])
        self.assertEqual(running["commit"], deployed["commit"])
        self.assertEqual(deployment.Deployment("github", REPO).role_status("implementer")["commit"], deployed["commit"])

    def test_worktree_configuration_requires_explicit_preview(self):
        (self.config / "apps.json").write_text(json.dumps(PROJECT))
        code, _, err = self.invoke("run", "github", "role", "implementer", "check")
        self.assertEqual(code, 2, err)
        self.assertIn("agent-control apps deploy github", err)
        code, out, err = self.invoke("run", "github", "--preview", "role", "implementer", "check")
        self.assertEqual(code, 0, err)
        self.assertIn("preview", err)
        self.assertIn("implement-issue", json.loads(out)["steps"])

    def test_published_application_runs_its_offline_conformance_command(self):
        with patch.dict(vars(github_app)):
            code, out, err = self.invoke("test-publication", "github")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out), {"case": "published configuration update", "status": "passed"})
