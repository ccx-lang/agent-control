"""Exercise the built distribution from a checkout that contains only user configuration."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


from agent_control import __version__


ROOT = Path(__file__).resolve().parents[1]
UV = shutil.which("uv")


@unittest.skipUnless(UV, "uv is needed for the package smoke test")
class PackagedApplicationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.project = self.temp / "project"
        self.project.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("PYTHON", "GIT_", "UV_", "AGENT_CONTROL_"))}
        self.env.update(UV_TOOL_DIR=str(self.temp / "tools"), UV_TOOL_BIN_DIR=str(self.temp / "bin"),
                        UV_OFFLINE="1", UV_NO_CONFIG="1", UV_NO_PYTHON_DOWNLOADS="1",
                        XDG_DATA_HOME=str(self.temp / "data"))
        self.source = self.temp / "source"
        self.source.mkdir()
        for name in ("README.md", "pyproject.toml", "LICENSE"):
            shutil.copyfile(ROOT / name, self.source / name)
        for name in ("agent_control", "apps"):
            shutil.copytree(ROOT / name, self.source / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        self.cli = str(self.temp / "bin" / "agent-control")
        self.python = str(self.temp / "tools" / "agent-control" / "bin" / "python")

    def build_and_install(self, output_name):
        output = self.temp / output_name
        output.mkdir()
        built = self.run_command(UV, "build", "--wheel", "--out-dir", str(output), cwd=self.source)
        if built.returncode and "offline mode" in built.stderr and "setuptools" in built.stderr:
            self.skipTest("setuptools is not cached for an offline wheel build")
        self.assertEqual(built.returncode, 0, built.stderr)
        wheel, = output.glob("*.whl")
        self.checked(UV, "tool", "install", "--force", "--python", sys.executable, str(wheel))

    def fixture_app(self, name, version, minimum=__version__):
        app = self.source / "apps" / name
        config = app / "config"
        config.mkdir(parents=True, exist_ok=True)
        (app / "__init__.py").touch()
        (app / "app.json").write_text(json.dumps({
            "name": name, "version": version, "description": "A synthetic application",
            "requires_framework": minimum, "guide": "guide.md", "setup": "Fixture setup note",
        }))
        (app / "entry.py").write_text("def main(argv):\n    print('fixture ran')\n    return 0\n")
        (config / "guide.md").write_text(f"Fixture guide version {version}\n")

    def run_command(self, *command, cwd=None, extra=None):
        return subprocess.run(command, cwd=cwd or self.project, env={**self.env, **(extra or {})},
                              check=False, capture_output=True, text=True, timeout=60)

    def checked(self, *command, extra=None):
        result = self.run_command(*command, extra=extra)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def test_installed_application_lists_installs_and_runs_without_source(self):
        self.build_and_install("github-wheel")
        self.assertEqual(self.checked(self.cli, "--version").strip(), f"agent-control {__version__}")
        self.assertIn("github\t", self.checked(self.cli, "apps", "list"))
        result = self.checked(self.cli, "apps", "install", "github")
        self.assertIn(".agent-control/github/README.md", result)
        next_run, = (line.removeprefix("Next run: ") for line in result.splitlines() if line.startswith("Next run: "))
        self.assertEqual(shlex.split(next_run), [self.cli, "apps", "run", "github",
                                                "--use-invoked-program", "--preview", "setup-check"])
        report = self.run_command(self.cli, "apps", "run", "github", "--preview", "setup-check", "--role", "implementer")
        self.assertEqual(report.returncode, 1, report.stderr + report.stdout)
        self.assertIn("MISSING implementer apps.json.client_id", report.stdout)
        self.assertIn("MISSING lead apps.json.client_id", report.stdout)
        self.assertNotIn("lead private key", report.stdout)
        self.assertIn("already installed", self.checked(self.cli, "apps", "install", "github"))
        config = self.project / ".agent-control" / "github"
        self.assertEqual(set(config.glob("*.py")), set())
        self.assertEqual(json.loads((config / "apps.json").read_text())["lead"], {"slug": "", "client_id": ""})
        self.assertEqual(self.checked(self.cli, "apps", "run", "github", "test").count('"compliant": true'), 3)
        (config / "idle.json").write_text(json.dumps({"repositories": ["owners/project", "owners/peer"]}))
        self.assertEqual(self.checked(self.cli, "apps", "run", "github", "test").count('"compliant": true'), 3)
        result = self.run_command(self.cli, "apps", "install", "missing")
        self.assertIn("unknown application", result.stderr)
        self.assertEqual(result.returncode, 2)

        self.checked("git", "init", "-q")
        self.checked("git", "remote", "add", "origin", "https://github.com/example/fixture")
        self.check_install_revision_from_checkout()
        (config / "apps.json").write_text(json.dumps({
            role: {"slug": f"fixture-{role}", "client_id": f"fixture-{role}"}
            for role in ("lead", "implementer", "reviewer")
        }))
        # The installed isolated entry must ignore similarly named files and the project's Python lookup path.
        (self.project / "apps.py").write_text("not valid Python !\n")
        (config / "act.py").write_text("not valid Python !\n")
        result = self.checked(self.python, "-I", "-m", "agent_control._apps.github.entry", "--preview",
                              "act", "implementer", "state-path",
                              extra={"PYTHONPATH": str(self.project), "GIT_DIR": str(config)})
        self.assertTrue(result.strip().endswith("/example/fixture/implementer.sqlite3"))
        apps = json.loads((config / "apps.json").read_text())
        apps["lead"]["command"] = ["unrecognized-setting"]
        (config / "apps.json").write_text(json.dumps(apps))
        result = self.run_command(self.cli, "apps", "run", "github", "--preview", "act", "lead", "state-path")
        self.assertIn("accepts only slug and client_id", result.stderr)
        self.assertEqual(result.returncode, 2)

    def check_install_revision_from_checkout(self):
        packages = self.checked(self.python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))")
        info, = Path(packages.strip()).glob("agent_control-*.dist-info")
        revision = "a" * 40
        (info / "direct_url.json").write_text(json.dumps({
            "url": "https://github.com/example/tool",
            "vcs_info": {"vcs": "git", "commit_id": revision},
        }))
        egg = self.project / "agent_control.egg-info"
        egg.mkdir()
        (egg / "PKG-INFO").write_text(f"Name: agent-control\nVersion: {__version__}\n")
        report = self.checked(self.cli, "apps", "status", "github", extra={"PYTHONPATH": str(self.project)})
        published = json.loads(report)
        self.assertEqual(published["installed"]["runtime_commit"], revision)
        self.assertIsNone(published["configuration"])
        self.assertFalse(published["matches"])

    def test_project_apps_package_does_not_shadow_bundled_applications(self):
        self.build_and_install("namespaced-wheel")
        project_package = self.project / "apps"
        project_package.mkdir()
        (project_package / "__init__.py").write_text("raise RuntimeError('project package should not be imported')\n")
        for tool in ((self.cli,), (self.python, "-m", "agent_control")):
            with self.subTest(tool=tool):
                result = self.checked(*tool, "apps", "list", extra={"PYTHONPATH": "."})
                self.assertIn("github\t", result)

    def test_new_application_can_be_packaged_and_updated_without_framework_changes(self):
        self.fixture_app("test_app", "1.0.0")
        self.fixture_app("future_app", "1.0.0", minimum="999.0.0")
        self.build_and_install("first-wheel")
        catalog = self.checked(self.cli, "apps", "list")
        self.assertIn("test_app\t1.0.0", catalog)
        self.assertIn("future_app\t1.0.0", catalog)
        rejected = self.run_command(self.cli, "apps", "install", "future_app")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn(f"requires agent-control >= 999.0.0; installed version is {__version__}", rejected.stderr)
        self.assertFalse((self.project / ".agent-control" / "future_app").exists())

        installed = self.checked(self.cli, "apps", "install", "test_app")
        self.assertIn(".agent-control/test_app/guide.md", installed)
        self.assertIn("Fixture setup note", installed)
        config = self.project / ".agent-control" / "test_app"
        self.assertEqual(json.loads((config / ".installed.json").read_text())["version"], "1.0.0")
        self.assertEqual(self.checked(self.cli, "apps", "run", "test_app").strip(), "fixture ran")

        (config / "guide.md").write_text("local additions\n")
        self.fixture_app("test_app", "1.1.0")
        shutil.rmtree(self.source / "build", ignore_errors=True)
        self.build_and_install("second-wheel")
        conflict = self.run_command(self.cli, "apps", "update", "test_app")
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("agent-control apps template test_app FILE", conflict.stderr)
        self.assertIn("--accept-merged FILE", conflict.stderr)
        incoming = self.checked(self.cli, "apps", "template", "test_app", "guide.md")
        self.assertEqual(incoming, "Fixture guide version 1.1.0\n")
        merged = incoming + "local additions\n"
        (config / "guide.md").write_text(merged)
        upgraded = self.checked(self.cli, "apps", "update", "test_app", "--accept-merged", "guide.md")
        self.assertIn("test_app 1.0.0 -> 1.1.0", upgraded)
        self.assertEqual((config / "guide.md").read_text(), merged)
        self.assertEqual(json.loads((config / ".installed.json").read_text())["version"], "1.1.0")
