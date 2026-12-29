from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from agent_control import Event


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


if __name__ == "__main__":
    unittest.main()
