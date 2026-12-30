from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from agent_control import Event
from agent_control.engine import decide
from agent_control.store import Store
from agent_control.workflow import load_application


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "scenarios"
with patch.object(sys, "path", [str(EXAMPLES), *sys.path]):
    from virtual_target import VirtualTarget, http_app


class VirtualTargetTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.target = VirtualTarget(Path(temp.name) / "target.sqlite3")
        self.app = http_app(self.target)

    def call(self, path, *, method="GET", payload=None, expected=200):
        body = json.dumps(payload).encode() if payload is not None else b""
        environ = {}
        setup_testing_defaults(environ)
        environ.update(PATH_INFO=path.partition("?")[0], QUERY_STRING=path.partition("?")[2],
                       REQUEST_METHOD=method, CONTENT_LENGTH=str(len(body)), **{"wsgi.input": BytesIO(body)})
        statuses = []
        result = b"".join(self.app(environ, lambda status, headers: statuses.append(int(status.split()[0]))))
        self.assertEqual(statuses, [expected], result.decode())
        return json.loads(result)

    def action(self, scenario, ident, action, data=None, *, actor="agent", expected=200):
        return self.call(f"/{scenario}/records/{ident}/actions/{action}", method="POST",
                         payload={"data": data or {}, "actor": actor}, expected=expected)

    def github_controller(self, *args, target=None, status=0):
        env = {**os.environ, "AGENT_CONTROL_DEMO_DB": str(target or self.target.path)}
        env.pop("AGENT_CONTROL_DEMO_URL", None)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agent_control", str(EXAMPLES / "github.py"), *args,
             "--state", str(self.target.path.with_name("controller.sqlite3"))],
            cwd=EXAMPLES.parents[1], env=env, text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()], result.stderr

    def test_missing_target_preserves_pending_work_until_recovery(self):
        self.target.seed("github")
        (opened,), _ = self.github_controller("wait", "--timeout", "0")
        missing = self.target.path.with_name("missing.sqlite3")
        notices, diagnostic = self.github_controller("wait", "--timeout", "0", target=missing, status=3)
        self.assertEqual(notices, [])
        (pending,), _ = self.github_controller("pending")
        self.assertEqual([(task["id"], task["blocked"]) for task in pending], [(opened["task"], True)])
        self.assertIn(str(missing), diagnostic)
        self.assertIn("AGENT_CONTROL_DEMO_DB", diagnostic)
        (explanation,), _ = self.github_controller("explain")
        self.assertIn("unavailable sources: github", explanation["reasons"]["implement-issue"])

        self.target.act("github", "issue-18", "open-pr", {"pull_request": 42, "head": "sha-42"})
        self.target.act("github", "issue-18", "record-ci", {"head": "sha-42", "result": "passed"}, "ci")
        (review,), _ = self.github_controller("wait", "--timeout", "0")
        self.assertEqual(review["event"], "github.review-pr")
        (completed,), _ = self.github_controller("task", opened["task"])
        self.assertEqual(completed["state"], "done")
        self.target.act("github", "issue-18", "review-pr", {"head": "sha-42", "verdict": "changes_requested"})
        self.github_controller("wait", "--timeout", "0", status=3)
        self.assertEqual(self.github_controller("pending")[0], [[]])
        self.assertEqual(self.github_controller("replay")[0][0]["differences"], [])

    def test_missing_target_snapshot_reports_service_unavailable(self):
        result = self.call("/github/snapshot", expected=503)
        self.assertIn(str(self.target.path), result["error"])

    def test_failed_ci_does_not_dispatch_review(self):
        self.target.seed("github")
        self.github_controller("wait", "--timeout", "0")
        self.target.act("github", "issue-18", "open-pr", {"pull_request": 42, "head": "sha-42"})
        self.target.act("github", "issue-18", "record-ci", {"head": "sha-42", "result": "failed"}, "ci")
        notices, _ = self.github_controller("wait", "--timeout", "0", status=3)
        self.assertEqual(notices, [])
        self.assertEqual(self.github_controller("pending")[0], [[]])

    def test_github_durable_events_and_gate_on_current_ci(self):
        event, = self.call("/github/seed", method="POST")["events"]
        self.assertEqual(Event.parse(event).type, "github.opened")
        self.assertEqual(self.call("/github/seed", method="POST")["events"], [])
        before = self.call("/github/snapshot")
        self.action("github", "issue-18", "open-pr", {"pull_request": 42, "head": "sha-42"})
        self.action("github", "issue-18", "record-ci", {"head": "old", "result": "passed"},
                    actor="ci", expected=409)
        self.action("github", "issue-18", "record-ci", {"head": "sha-42", "result": "failed"}, actor="ci")
        self.action("github", "issue-18", "review-pr", {"head": "sha-42", "verdict": "approved"},
                    expected=409)
        after = self.call(f"/github/snapshot?after={before['cursor']}")
        self.assertEqual([event["type"] for event in after["events"]], ["github.open-pr", "github.record-ci"])
        reopened = VirtualTarget(self.target.path).observation("github", after["cursor"])
        self.assertEqual(reopened["events"], [])
        self.assertEqual(reopened["records"]["issue-18"]["actions"]["record-ci"]["result"], "failed")

    def test_customer_must_confirm_before_close(self):
        self.call("/support/seed", method="POST")
        self.action("support", "ticket-100", "route-ticket", {"queue": "access"})
        self.action("support", "ticket-100", "send-reply", {"reply": "请重试。"})
        self.action("support", "ticket-100", "close-ticket", {"summary": "已处理"}, expected=409)
        self.action("support", "ticket-100", "confirm-resolution", {"confirmation": "confirmed"}, expected=409)
        self.action("support", "ticket-100", "confirm-resolution", {"confirmation": "confirmed"},
                    actor="customer")
        result = self.action("support", "ticket-100", "close-ticket", {"summary": "已确认恢复"})
        self.assertEqual(result["event"]["type"], "support.close-ticket")

    def test_shopping_and_payment_require_separate_owner_approvals(self):
        self.call("/personal/seed", method="POST")
        records = self.call("/personal/snapshot")["records"]
        self.assertEqual({record["kind"] for record in records.values()},
                         {"email", "calendar", "shopping", "work", "life", "bill", "insurance", "payment"})
        self.action("personal", "shopping-01", "prepare-cart", {"item": "纸", "quoted_total": 19})
        self.action("personal", "payment-01", "prepare-payment", {"payee": "虚拟供水服务", "amount": 999},
                    expected=409)
        self.action("personal", "payment-01", "prepare-payment", {"payee": "虚拟供水服务", "amount": 18})
        self.action("personal", "shopping-01", "approve", {"approval": "approved"}, expected=409)
        self.action("personal", "shopping-01", "approve", {"approval": "approved"}, actor="owner")
        self.assertTrue(self.action("personal", "shopping-01", "place-order")["changed"])
        self.assertFalse(self.action("personal", "shopping-01", "place-order")["changed"])
        self.action("personal", "payment-01", "pay", expected=409)
        self.action("personal", "payment-01", "approve", {"approval": "approved"}, actor="owner")
        receipt = self.action("personal", "payment-01", "pay")["record"]["actions"]["pay"]["receipt"]
        self.assertEqual(receipt, "demo-receipt-payment-01")

    def test_negative_responses_do_not_grant_permission_to_finish(self):
        self.call("/support/seed", method="POST")
        self.action("support", "ticket-100", "route-ticket", {"queue": "access"})
        self.action("support", "ticket-100", "send-reply", {"reply": "请重试。"})
        self.action("support", "ticket-100", "confirm-resolution", {"confirmation": "not_satisfied"}, actor="customer")
        self.action("support", "ticket-100", "close-ticket", {"summary": "拟结案"}, expected=409)
        self.call("/personal/seed", method="POST")
        self.action("personal", "shopping-01", "prepare-cart", {"item": "纸", "quoted_total": 19})
        self.action("personal", "shopping-01", "approve", {"approval": "refused"}, actor="owner")
        self.action("personal", "shopping-01", "place-order", expected=409)
        self.action("personal", "payment-01", "prepare-payment", {"payee": "虚拟供水服务", "amount": 18})
        self.action("personal", "payment-01", "approve", {"approval": "refused"}, actor="owner")
        self.action("personal", "payment-01", "pay", expected=409)

    def test_scheduled_work_waits_for_its_start_and_completes(self):
        self.target.seed("personal", records=[("scheduled", "work", "定时工作", {"start_at": 10})])
        cwd = Path.cwd()
        try:
            with patch.dict(os.environ, {"AGENT_CONTROL_DEMO_DB": str(self.target.path)}), \
                    patch.object(sys, "path", sys.path.copy()):
                os.environ.pop("AGENT_CONTROL_DEMO_URL", None)
                app = load_application(EXAMPLES / "personal.py")
        finally:
            os.chdir(cwd)
        state = Store(self.target.path.with_name("controller.sqlite3"))
        state.initialize()
        source = app.controller.sources["personal"]

        def check(now):
            state.collect("personal", source.collect(state.cursor("personal"), now), now)
            batch = state.batch(app.controller, now)
            result = decide(app, batch)
            self.assertTrue(state.commit(app.controller.role, batch, result))
            return result

        self.assertEqual(check(9).notices, [])
        started = check(10)
        notice, = started.notices
        task = started.tasks[notice["task"]]
        self.assertEqual(task["event"], "personal.record-plan")
        self.assertEqual(task["message"], {"record": "scheduled"})
        self.assertEqual(check(11).notices, [])
        self.target.act("personal", "scheduled", "record-plan", {"next_action": "形成方案"})
        self.assertEqual(check(12).tasks[notice["task"]]["state"], "done")


if __name__ == "__main__":
    unittest.main()
