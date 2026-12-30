"""Run the virtual target and the three workflows without a live service or agent."""

import argparse
from itertools import takewhile
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from virtual_target import ActionConflict, VirtualTarget


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


class Demo:
    def __init__(self, scenario, directory):
        self.scenario = scenario
        self.routes = json.loads((HERE / f"{scenario}.events.json").read_text(encoding="utf-8"))[scenario]
        self.target = VirtualTarget(directory / "target.sqlite3")
        self.state = directory / f"{scenario}.sqlite3"
        self.env = {**os.environ, "AGENT_CONTROL_DEMO_DB": str(self.target.path),
                    "PYTHONPATH": os.pathsep.join(filter(None, (str(ROOT), os.environ.get("PYTHONPATH"))))}
        self.env.pop("AGENT_CONTROL_DEMO_URL", None)

    def call(self, *args, payload=None, statuses=(0,)):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agent_control", str(HERE / f"{self.scenario}.py"),
             *args, "--state", str(self.state)],
            cwd=ROOT, env=self.env, text=True, input=payload, capture_output=True, timeout=10,
        )
        if result.returncode not in statuses:
            raise RuntimeError(result.stderr or f"controller exited {result.returncode}")
        return [json.loads(line) for line in result.stdout.splitlines()]

    def collect(self, expected=()):
        notices = self.call("wait", "--timeout", "0", statuses=(0, 3))
        sections = []
        message_field = "ticket" if self.scenario == "support" else "record"
        for notice in notices:
            if self.routes[notice["event"]] != notice["step"] or not notice["message"][message_field]:
                raise RuntimeError(f"{self.scenario}: expected a routed event and its record ID")
            filename, title = notice["step"].removeprefix("@").split("#", 1)
            if filename != f"{self.scenario}.workflow.md":
                raise RuntimeError(f"{self.scenario}: unexpected workflow reference {notice['step']}")
            lines = (HERE / filename).read_text(encoding="utf-8").splitlines()
            start = lines.index(f"## {title}") + 1
            step_lines = takewhile(lambda line: not line.startswith("## "), lines[start:])
            references = [line.removeprefix("- 技能: ") for line in step_lines if line.startswith("- 技能: ")]
            sections.extend(ref.split("#", 1)[1] for ref in references)
            print(f"  {notice['step']}  {' '.join(references)}")
        if sorted(sections) != sorted(expected):
            raise RuntimeError(f"{self.scenario}: expected {list(expected)}, received {sections}")

    def act(self, record, action, data, actor="agent"):
        return self.target.act(self.scenario, record, action, data, actor)

    def require_refusal(self, record, action, data):
        try:
            self.act(record, action, data)
        except ActionConflict:
            return
        raise RuntimeError(f"{action} should be refused for {record}")

    def finished(self):
        if self.call("pending") != [[]] or self.call("replay")[0]["differences"]:
            raise RuntimeError(f"{self.scenario}: expected finished tasks and consistent replay")


def github(demo, approved):
    event, = demo.target.seed("github")
    first, = demo.call("emit", payload=json.dumps(event))
    retry, = demo.call("emit", payload=json.dumps(event))
    if first["duplicate"] or not retry["duplicate"]:
        raise RuntimeError("the same push event should be acknowledged twice and kept once")
    demo.collect(("implement-issue",))
    demo.act("issue-18", "open-pr", {"pull_request": 42, "head": "demo-head"})
    demo.collect()
    print("  等待虚拟 CI")
    demo.act("issue-18", "record-ci", {"head": "demo-head", "result": "passed"}, "ci")
    demo.collect(("pr-review",))
    verdict = "approved" if approved else "changes_requested"
    demo.act("issue-18", "review-pr", {"head": "demo-head", "verdict": verdict})
    merge = {"head": "demo-head", "merge_commit": "demo-merge"}
    if not approved:
        demo.collect()
        demo.require_refusal("issue-18", "merge-pr", merge)
        print("  审核退回，未派发合并")
        return
    demo.collect(("merge-pr",))
    result = demo.act("issue-18", "merge-pr", merge)
    demo.collect()
    print(f"  虚拟合并记录 {result['record']['actions']['merge-pr']['merge_commit']}")


def support(demo, approved):
    demo.target.seed("support")
    demo.collect(("route-ticket",))
    demo.act("ticket-100", "route-ticket", {"queue": "account-access"})
    demo.collect(("reply-ticket",))
    demo.act("ticket-100", "send-reply", {"reply": "请在刷新权限后重试。"})
    demo.collect()
    print("  等待虚拟客户确认")
    confirmation = "confirmed" if approved else "not_satisfied"
    demo.act("ticket-100", "confirm-resolution", {"confirmation": confirmation}, "customer")
    close = {"summary": "客户确认工作区访问恢复。"}
    if not approved:
        demo.collect()
        demo.require_refusal("ticket-100", "close-ticket", close)
        print("  客户不满意，工单仍开放")
        return
    demo.collect(("close-ticket",))
    demo.act("ticket-100", "close-ticket", close)
    demo.collect()


def personal(demo, approved):
    demo.target.seed("personal")
    demo.collect(("email", "calendar", "shopping", "work", "life", "bill", "insurance", "prepare-payment"))
    for record, action, data in (
        ("email-01", "draft-reply", {"draft": "收到，谢谢。我会同步后续进展。"}),
        ("calendar-01", "reserve-slot", {"slot": "2027-01-01 10:00–10:30"}),
        ("shopping-01", "prepare-cart", {"item": "A4 打印纸", "quoted_total": 19}),
        ("work-01", "record-plan", {"next_action": "汇总本周的完成项"}),
        ("life-01", "set-reminder", {"reminder_time": "2026-12-31 17:00"}),
        ("bill-01", "verify-bill", {"checked_amount": 49, "result": "matched"}),
        ("insurance-01", "record-checklist", {"renewal_date": "2027-02-01", "documents": ["现有保单"]}),
        ("payment-01", "prepare-payment", {"amount": 18, "payee": "虚拟供水服务"}),
    ):
        demo.act(record, action, data)
    demo.collect()
    restricted = (("shopping-01", "place-order"), ("payment-01", "pay"))
    for record, action in restricted:
        demo.require_refusal(record, action, {})
    print("  等待模拟所有者批准购物和缴费")
    approval = "approved" if approved else "refused"
    for record, _ in restricted:
        demo.act(record, "approve", {"approval": approval}, "owner")
    if not approved:
        demo.collect()
        for record, action in restricted:
            demo.require_refusal(record, action, {})
        print("  所有者拒绝，未下单和缴费")
        return
    demo.collect(("order", "pay"))
    order = demo.act("shopping-01", "place-order", {})["record"]["actions"]["place-order"]["order_id"]
    receipt = demo.act("payment-01", "pay", {})["record"]["actions"]["pay"]["receipt"]
    demo.collect()
    print(f"  虚拟订单 {order}，虚拟缴费收据 {receipt}")


def main():
    scenarios = {"github": github, "support": support, "personal": personal}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=tuple(scenarios))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="agent-control-scenarios-") as temporary:
        for name, scenario in scenarios.items():
            if args.scenario and args.scenario != name:
                continue
            for approved, label in ((True, "成功"), (False, "拒绝")):
                print(f"{name} · {label}")
                directory = Path(temporary) / name / label
                demo = Demo(name, directory)
                scenario(demo, approved)
                demo.finished()
                print("  已派发的待办已结束，回放结果一致")


if __name__ == "__main__":
    main()
