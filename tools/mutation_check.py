#!/usr/bin/env python3
"""Run Cosmic Ray against a disposable copy of an application's checkout."""

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


COSMIC_RAY = "cosmic-ray==8.10.0"
GITHUB_MODULE = ".github/agent-control/control.py"
GITHUB_DATA_TEST = (
    "env PYTHONPATH=tests python3 -B -m unittest -f "
    "test_conformance.ConformanceTest.test_all_repository_github_roles_pass_without_reading_github_or_state"
)
GITHUB_TEST = (GITHUB_DATA_TEST + " test_github_configuration.GitHubConfigurationTest"
               " test_github_webhook.QueryWakeupTest")
SKIP_FILES = shutil.ignore_patterns(".git", ".venv", ".agent-control-worktrees", ".DS_Store", "__pycache__", ".pytest_cache",
                                   "build", "dist", "*.egg-info", "*.sqlite3*", "*.pem", ".env")


def ignore(directory, entries, workspace):
    excluded = SKIP_FILES(directory, entries)
    for name in entries:
        path = Path(directory, name)
        if path.is_symlink():
            target = path.readlink()
            normalized = Path(os.path.abspath(path.parent / target))
            if target.is_absolute() or not normalized.is_relative_to(workspace) or not path.resolve().is_relative_to(workspace):
                excluded.add(name)
    return excluded


def copy_origin(workspace, project, env):
    if not (workspace / ".git").exists():
        return
    fetch = subprocess.run(["git", "remote", "get-url", "--all", "origin"], cwd=workspace,
                           env=env, capture_output=True, text=True, timeout=5)
    if fetch.returncode:
        return
    push = subprocess.run(["git", "remote", "get-url", "--push", "--all", "origin"], cwd=workspace,
                          env=env, capture_output=True, text=True, timeout=5, check=True)
    subprocess.run(["git", "init", "-q", "--template="], cwd=project, env=env, timeout=5, check=True)
    for field, urls in (("url", fetch.stdout), ("pushurl", push.stdout)):
        for url in urls.splitlines():
            result = subprocess.run(["git", "config", "--local", "--add", f"remote.origin.{field}", url],
                                    cwd=project, env=env, capture_output=True, timeout=5)
            if result.returncode:
                raise ValueError("could not copy Git origin to the temporary checkout")


def report_counts(lines):
    counts = Counter()
    for line in lines.splitlines():
        _, result = json.loads(line)
        if result is None or result["worker_outcome"] != "normal":
            counts["other"] += 1
            continue
        outcome = result["test_outcome"]
        # Cosmic Ray 8.10.0 records its test timeout as a killed result with this exact output.
        if outcome == "killed" and result["output"] == "timeout":
            outcome = "timeout"
        counts[outcome if outcome in ("killed", "survived", "timeout") else "other"] += 1
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", default=GITHUB_MODULE, help="Python module or package under the current directory")
    tests = parser.add_mutually_exclusive_group()
    tests.add_argument("--test-command", help="offline test command run from the copy of the current directory")
    tests.add_argument("--data-only", action="store_true", help="run only this repository's GitHub conformance data")
    parser.add_argument("--timeout", type=float, default=10, help="per-mutant test time limit in seconds")
    parser.add_argument("--json", action="store_true", help="write Cosmic Ray's JSON Lines instead of the survivor report")
    args = parser.parse_args(argv)

    workspace = Path.cwd()
    module = Path(args.module).resolve()
    if not module.is_relative_to(workspace) or not module.exists():
        parser.error("--module must name an existing file or directory inside the current directory")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a positive finite number")
    uv = shutil.which("uv")
    if uv is None:
        parser.error("install uv to run the development-only Cosmic Ray tool")
    command = args.test_command or (GITHUB_DATA_TEST if args.data_only else GITHUB_TEST)

    try:
        with TemporaryDirectory(prefix="agent-control-mutation-") as temporary:
            directory = Path(temporary)
            project = directory / "project"
            shutil.copytree(workspace, project, symlinks=True,
                            ignore=lambda path, entries: ignore(path, entries, workspace))
            env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            copy_origin(workspace, project, env)
            relative_module = module.relative_to(workspace)
            if not (project / relative_module).exists():
                parser.error("--module was excluded from the temporary copy")
            config = directory / "mutation.toml"
            config.write_text(
                "[cosmic-ray]\n"
                f"module-path = {json.dumps(relative_module.as_posix(), ensure_ascii=False)}\n"
                f"timeout = {args.timeout}\n"
                f"test-command = {json.dumps(command, ensure_ascii=False)}\n"
                '[cosmic-ray.distributor]\nname = "local"\n',
                encoding="utf-8",
            )
            session = directory / "session.sqlite"
            def run(*arguments, stdout=sys.stderr):
                return subprocess.run([uv, "tool", "run", "--from", COSMIC_RAY, *arguments],
                                      cwd=project, env=env, stdout=stdout, text=True, check=True)

            run("cosmic-ray", "baseline", str(config))
            run("cosmic-ray", "init", str(config), str(session))
            run("cosmic-ray", "exec", str(config), str(session))
            if args.json:
                run("cosmic-ray", "dump", str(session), stdout=sys.stdout)
            else:
                results = run("cosmic-ray", "dump", str(session), stdout=subprocess.PIPE)
                counts = report_counts(results.stdout)
                run("cr-report", "--surviving-only", "--show-diff", str(session), stdout=sys.stdout)
                print(f"Detected by tests: {counts['killed']} | Timed out: {counts['timeout']} | "
                      f"Survived: {counts['survived']} | Other or incomplete: {counts['other']}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"mutation check: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
