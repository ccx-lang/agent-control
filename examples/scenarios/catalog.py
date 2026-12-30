"""Business rules for the simulated target, separate from agent-control."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Action:
    fields: tuple
    after: tuple = ()
    actor: str = "agent"
    gates: tuple = ()
    choices: tuple = ()
    matches: tuple = ()
    facts: tuple = ()
    result_id: tuple = ()


ACTIONS = {
    "github": {
        "issue": {
            "open-pr": Action(("pull_request", "head")),
            "record-ci": Action(("head", "result"), ("open-pr",), actor="ci",
                                choices=(("result", ("passed", "failed")),),
                                matches=(("head", "open-pr", "head"),)),
            "review-pr": Action(("head", "verdict"), ("record-ci",),
                                gates=(("record-ci", "result", "passed"),),
                                choices=(("verdict", ("approved", "changes_requested")),),
                                matches=(("head", "open-pr", "head"),)),
            "merge-pr": Action(("head", "merge_commit"), ("review-pr",),
                               gates=(("review-pr", "verdict", "approved"),),
                               matches=(("head", "review-pr", "head"),)),
        },
    },
    "support": {
        "ticket": {
            "route-ticket": Action(("queue",)),
            "send-reply": Action(("reply",), ("route-ticket",)),
            "confirm-resolution": Action(("confirmation",), ("send-reply",), actor="customer",
                                         choices=(("confirmation", ("confirmed", "not_satisfied")),)),
            "close-ticket": Action(("summary",), ("confirm-resolution",),
                                   gates=(("confirm-resolution", "confirmation", "confirmed"),)),
        },
    },
    "personal": {
        "email": {"draft-reply": Action(("draft",))},
        "calendar": {"reserve-slot": Action(("slot",))},
        "shopping": {
            "prepare-cart": Action(("item", "quoted_total")),
            "approve": Action(("approval",), ("prepare-cart",), actor="owner",
                              choices=(("approval", ("approved", "refused")),)),
            "place-order": Action((), ("approve",), gates=(("approve", "approval", "approved"),),
                                  result_id=("order_id", "demo-order")),
        },
        "work": {"record-plan": Action(("next_action",))},
        "life": {"set-reminder": Action(("reminder_time",))},
        "bill": {"verify-bill": Action(("checked_amount", "result"),
                                       choices=(("result", ("matched", "needs_attention")),),
                                       facts=(("checked_amount", "amount"),))},
        "insurance": {"record-checklist": Action(("renewal_date", "documents"))},
        "payment": {
            "prepare-payment": Action(("payee", "amount"), facts=(("payee", "payee"), ("amount", "amount"))),
            "approve": Action(("approval",), ("prepare-payment",), actor="owner",
                              choices=(("approval", ("approved", "refused")),)),
            "pay": Action((), ("approve",), gates=(("approve", "approval", "approved"),),
                          result_id=("receipt", "demo-receipt")),
        },
    },
}


FIXTURES = {
    "github": [
        ("issue-18", "issue", "修复文档导出时丢失标题", {"repository": "demo/docs", "number": 18}),
    ],
    "support": [
        ("ticket-100", "ticket", "客户无法访问团队工作区", {"account": "demo-customer", "category": "access"}),
    ],
    "personal": [
        ("email-01", "email", "回复会议后续邮件", {"sender": "alex@example.invalid"}),
        ("calendar-01", "calendar", "安排周五同步会", {"duration_minutes": 30}),
        ("shopping-01", "shopping", "购买打印纸", {"item": "A4 打印纸", "budget": 30}),
        ("work-01", "work", "准备项目周报", {"due": "2026-12-30"}),
        ("life-01", "life", "提醒取干洗衣物", {"due": "2026-12-31"}),
        ("bill-01", "bill", "核对本月网络账单", {"amount": 49, "payee": "虚拟网络服务"}),
        ("insurance-01", "insurance", "整理续保资料", {"renewal_date": "2027-02-01"}),
        ("payment-01", "payment", "处理已核对的水费缴费单", {"amount": 18, "payee": "虚拟供水服务"}),
    ],
}
