from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.mutation_check import main


class MutationCheckTest(unittest.TestCase):
    def test_default_module_uses_the_installed_application_source(self):
        relative = Path("apps/github/control.py")
        source = Path(__file__).resolve().parents[1] / relative
        cwd = Path.cwd()
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            module = root / relative
            module.parent.mkdir(parents=True)
            module.write_bytes(source.read_bytes())

            def run(command, **kwargs):
                if "baseline" in command:
                    config = Path(command[-1]).read_text(encoding="utf-8")
                    self.assertIn(f'module-path = "{relative.as_posix()}"', config)
                    self.assertTrue((kwargs["cwd"] / relative).is_file())
                return subprocess.CompletedProcess(command, 0, "", "")

            try:
                os.chdir(root)
                with patch("tools.mutation_check.shutil.which", return_value="uv"), \
                        patch("tools.mutation_check.subprocess.run", side_effect=run) as command, redirect_stdout(StringIO()):
                    self.assertEqual(main(["--data-only"]), 0)
                self.assertIn("baseline", command.call_args_list[0].args[0])
            finally:
                os.chdir(cwd)

    def test_copies_relative_project_links_but_excludes_external_links(self):
        cwd = Path.cwd()
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout"
            root.mkdir()
            (root / "apps").mkdir()
            (root / "apps" / "rule.py").write_text("enabled = True\n", encoding="utf-8")
            (root / "rule.py").symlink_to("apps/rule.py")
            (root / "package").symlink_to("apps", target_is_directory=True)
            outside = root.parent / "external.py"
            outside.write_text("outside = True\n", encoding="utf-8")
            (root / "external.py").symlink_to("../external.py")

            def run(command, **kwargs):
                project = kwargs["cwd"]
                self.assertEqual((project / "rule.py").read_text(), "enabled = True\n")
                self.assertEqual((project / "package/rule.py").resolve(), (project / "apps/rule.py").resolve())
                self.assertFalse((project / "external.py").is_symlink())
                return subprocess.CompletedProcess(command, 0, "", "")

            try:
                os.chdir(root)
                with patch("tools.mutation_check.shutil.which", return_value="uv"), \
                        patch("tools.mutation_check.subprocess.run", side_effect=run), redirect_stdout(StringIO()):
                    self.assertEqual(main(["--module", "rule.py"]), 0)
            finally:
                os.chdir(cwd)

    def test_reports_test_failures_and_timeouts_separately(self):
        results = [
            {"worker_outcome": "normal", "test_outcome": "killed", "output": "assertion failed"},
            {"worker_outcome": "normal", "test_outcome": "killed", "output": "timeout"},
            {"worker_outcome": "normal", "test_outcome": "survived", "output": ""},
            {"worker_outcome": "normal", "test_outcome": "incompetent", "output": "test command failed"},
            None,
        ]
        report = "\n".join(json.dumps([{"job_id": str(index)}, result]) for index, result in enumerate(results))

        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, report if "dump" in command else "", "")

        cwd = Path.cwd()
        output = StringIO()
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            (root / "rule.py").write_text("enabled = True\n", encoding="utf-8")
            try:
                os.chdir(root)
                with patch("tools.mutation_check.shutil.which", return_value="uv"), \
                        patch("tools.mutation_check.subprocess.run", side_effect=run), redirect_stdout(output):
                    self.assertEqual(main(["--module", "rule.py"]), 0)
            finally:
                os.chdir(cwd)
            self.assertEqual([path.name for path in root.iterdir()], ["rule.py"])

        self.assertIn("Detected by tests: 1", output.getvalue())
        self.assertIn("Timed out: 1", output.getvalue())
        self.assertIn("Survived: 1", output.getvalue())
        self.assertIn("Other or incomplete: 2", output.getvalue())
