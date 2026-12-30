from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_control import Candidate, Controller, Outcome, SourceResult
from agent_control.conformance import FIELDS, REQUIREMENTS, run_suite
from agent_control.engine import OUTCOMES, decide, make_notice
from agent_control.workflow import Application, load_application, parse_workflow


ROOT = Path(__file__).resolve().parents[1]
GITHUB = ROOT / ".github" / "agent-control"


class ConformanceTest(unittest.TestCase):
    def load_role(self, role):
        cwd = Path.cwd()
        try:
            with patch.dict(os.environ), \
                    patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()):
                os.environ.pop("AGENT_CONTROL_REPO", None)
                for module in ("control", "github_app", "webhook"):
                    sys.modules.pop(module, None)
                return load_application(GITHUB / f"{role}.py")
        finally:
            os.chdir(cwd)

    def test_generated_project_passes_without_opening_the_state_database(self):
        with TemporaryDirectory() as directory:
            project = Path(directory) / "review"
            state = Path(directory) / "existing.sqlite3"
            state.write_bytes(b"existing listener state")
            subprocess.run([sys.executable, "-B", "-m", "agent_control", "init", str(project)],
                           cwd=ROOT, check=True, capture_output=True)
            result = subprocess.run([sys.executable, "-B", "-m", "agent_control", str(project / "control.py"),
                                     "test", "--state", str(state)], cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('"compliant": true', result.stdout)
            self.assertEqual(state.read_bytes(), b"existing listener state")

    def test_generated_project_reports_new_event_until_its_case_is_filled(self):
        with TemporaryDirectory() as directory:
            project = Path(directory)
            subprocess.run([sys.executable, "-B", "-m", "agent_control", "init", str(project)],
                           cwd=ROOT, check=True, capture_output=True)
            table = project / "events.json"
            entries = json.loads(table.read_text(encoding="utf-8"))
            entries["documents"]["document.archive_requested"] = {
                "step": "@workflow.md#Review document", "done": "document.archived",
            }
            table.write_text(json.dumps(entries), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", "-m", "agent_control", str(project / "control.py"),
                                     "test"], cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
            reports = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertIn({"requirement": "lifecycle", "target": ["documents", "document.archive_requested"],
                           "status": "missing", "detail": "补充能验证此要求的用例：派发并结束映射事件"}, reports)

    def test_three_scenario_suites_pass(self):
        scenarios = ROOT / "examples" / "scenarios"
        for name in ("github", "support", "personal"):
            with self.subTest(scenario=name):
                result = subprocess.run([sys.executable, "-B", "-m", "agent_control", str(scenarios / f"{name}.py"),
                                         "test", str(scenarios / f"{name}.conformance.json")],
                                        cwd=ROOT, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_scenarios_detect_missing_target_returned_as_empty_observation(self):
        scenarios = ROOT / "examples" / "scenarios"
        for name in ("github", "support", "personal"):
            with self.subTest(scenario=name):
                cwd = Path.cwd()
                try:
                    with patch.object(sys, "path", sys.path.copy()):
                        application = load_application(scenarios / f"{name}.py")
                finally:
                    os.chdir(cwd)
                target_type = application.controller.sources[name].collect.__globals__["VirtualTarget"]
                with patch.object(target_type, "observation", return_value={"records": {}, "events": [], "cursor": 0}):
                    reports = run_suite(application, scenarios / f"{name}.conformance.json")
                self.assertTrue(any(row.get("field", "").endswith(f".queries.{name}.error")
                                    and row["status"] == "failed" for row in reports), reports)

    def test_condition_step_requires_both_dispatch_and_terminal_state(self):
        controller = Controller("reviewer")
        controller.source("manual")

        @controller.condition
        def manual_candidate(ctx):
            for event in ctx.events:
                if event.type == "manual.ready":
                    yield Candidate(event.data["key"], {}, consumes=(event.key,))

        @controller.track
        def manual_status(task, ctx):
            for event in ctx.events:
                if event.type == "manual.done" and event.data["key"] == task["key"]:
                    return Outcome("done", "action recorded", consumes=(event.key,))
            return Outcome()

        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflow = root / "workflow.md"
            workflow.write_text("## Manual\n- id: manual\n- needs: manual\n"
                                "- condition: manual_candidate\n- track: manual_status\n", encoding="utf-8")
            application = Application(root, controller, parse_workflow(workflow, controller))
            suite = root / "conformance.json"
            start = {"version": 1, "source": "manual", "id": "first", "type": "manual.ready", "data": {"key": "one"}}
            done = {**start, "id": "last", "type": "manual.done"}
            task = {"source": None, "step": "manual", "key": "one", "state": "active", "blocked": False,
                    "reason": "", "message": None}
            notice = {"step": "@workflow.md#Manual", "key": "one", "kind": "new", "event": None,
                      "message": None, "origin": None}

            def moment(at, events, tasks, notices):
                return {"at": at, "queries": {}, "push": events,
                        "expect": {"observations": [], "events": [], "tasks": tasks, "notices": notices}}

            moments = [moment(0, [], [], []), moment(1, [start], [task], [notice]), moment(2, [start], [task], []),
                       moment(3, [done], [{**task, "state": "done", "reason": "action recorded"}], [])]
            for count in (1, 3, 4):
                with self.subTest(moment_count=count):
                    suite.write_text(json.dumps({"version": 1, "cases": [{"name": "manual", "moments": moments[:count]}]}),
                                     encoding="utf-8")
                    reports = run_suite(application, suite)
                    lifecycles = [row for row in reports if row.get("requirement") == "step_lifecycle"]
                    self.assertEqual(len(lifecycles), 1, reports)
                    lifecycle = lifecycles[0]
                    self.assertEqual(lifecycle["target"], ["manual"])
                    self.assertEqual(lifecycle["status"], "passed" if count == 4 else "missing", reports)
                    self.assertEqual(all(row["status"] == "passed" for row in reports), count == 4, reports)

    def test_protocol_document_lists_the_fields_states_and_requirements(self):
        document = (ROOT / "docs" / "application-protocol.md").read_text(encoding="utf-8")
        rows = dict(re.findall(r"^\| `([a-z_]+)` \| ([^|]+) \|", document, re.MULTILINE))
        for name, keys in FIELDS.items():
            self.assertEqual(tuple(re.findall(r"`([^`]+)`", rows[name])), keys)
        states = document.split("| 状态 | 应用使用时机 | 框架行为 |", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(set(re.findall(r"^\| `([^`]+)`", states, re.MULTILINE)), OUTCOMES)
        requirements = document.split("| 必测项 | 为什么需要 |", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(set(re.findall(r"^\| `([^`]+)`", requirements, re.MULTILINE)), set(REQUIREMENTS))

    def test_all_repository_github_roles_pass_without_reading_github_or_state(self):
        for role in ("lead", "implementer", "reviewer"):
            with self.subTest(role=role):
                application = self.load_role(role)
                with patch("subprocess.run", side_effect=AssertionError("offline suite accessed GitHub")), \
                        patch("agent_control.store.Store.connect", side_effect=AssertionError("suite opened state")):
                    result = run_suite(application, GITHUB / f"{role}.conformance.json")
                self.assertTrue(result)
                self.assertTrue(all(report["status"] == "passed" for report in result), result)

    def test_github_fixture_detects_faults_independently(self):
        application = self.load_role("implementer")
        fixture_file = GITHUB / "implementer.conformance.json"
        source = application.controller.sources["github"]

        def wrong_state(task, snapshot):
            return Outcome("done", "ended too soon")

        def changed_observation(input_data, cursor, at, *, field, value):
            observation = source.fixture(input_data, cursor, at)
            rows = deepcopy(observation.snapshot)
            for row in rows.values():
                if row.get("event"):
                    row[field] = value(row)
            return replace(observation, snapshot=rows)

        faults = (
            (replace(source, status=wrong_state), ".tasks"),
            (replace(source, fixture=lambda raw, cursor, at: changed_observation(
                raw, cursor, at, field="key", value=lambda row: f"{row['key']}:{at}" if at else row["key"])),
             "moments[2].expect.observations"),
            (replace(source, fixture=lambda raw, cursor, at: changed_observation(
                raw, cursor, at, field="event", value=lambda row: "issue.wrong")), ".event"),
        )
        for broken, location in faults:
            with self.subTest(location=location), patch.dict(application.controller.sources, {"github": broken}):
                reports = run_suite(application, fixture_file)
                self.assertTrue(any(report["status"] == "failed" and location in report["field"]
                                    for report in reports), reports)

        def drops_task(app, batch):
            result = decide(app, batch)
            if not batch["sources"]["github"]["available"]:
                result.tasks.clear()
            return result

        def repeats_notice(app, batch):
            result = decide(app, batch)
            if batch["now"] == 1 and batch["sources"]["github"]["available"] and not result.notices:
                active = next((task for task in result.tasks.values() if task["state"] == "active"), None)
                if active is not None:
                    result.notices.append(make_notice(active, "new"))
            return result

        for broken, location in ((drops_task, "moments[3].expect.tasks"),
                                 (repeats_notice, "moments[2].expect.notices")):
            with self.subTest(location=location), patch("agent_control.conformance.decide", broken):
                reports = run_suite(application, fixture_file)
                self.assertTrue(any(report["status"] == "failed" and report["field"] == location
                                    for report in reports), reports)

    def test_github_fixture_reports_missing_field_and_missing_case(self):
        application = self.load_role("implementer")
        suite = json.loads((GITHUB / "implementer.conformance.json").read_text(encoding="utf-8"))
        del suite["cases"][0]["moments"][0]["expect"]["notices"]
        suite["cases"] = [case for case in suite["cases"] if case["name"] != "pull.changes"]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "incomplete.json"
            path.write_text(json.dumps(suite), encoding="utf-8")
            reports = run_suite(application, path)
        self.assertTrue(any(report["status"] == "failed" and report["field"] == "moments[1].expect.notices"
                            for report in reports), reports)
        self.assertIn({"requirement": "lifecycle", "target": ["github", "pull.changes"], "status": "missing",
                       "detail": "补充能验证此要求的用例：派发并结束映射事件"}, reports)

    def test_failed_read_must_not_be_reported_as_an_empty_snapshot(self):
        application = self.load_role("implementer")
        suite = GITHUB / "implementer.conformance.json"
        source = application.controller.sources["github"]
        self.assertTrue(all(row["status"] == "passed" for row in run_suite(application, suite)))

        def reports_empty(raw, cursor, now):
            try:
                return source.fixture(raw, cursor, now)
            except OSError:
                return SourceResult(snapshot={})

        broken = replace(source, fixture=reports_empty)
        with patch.dict(application.controller.sources, {"github": broken}):
            report = run_suite(application, suite)
        self.assertTrue(any(row["status"] == "failed" and row["field"] == "moments[3].queries.github.error"
                            for row in report), report)
