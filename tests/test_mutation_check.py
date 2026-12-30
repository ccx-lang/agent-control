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
