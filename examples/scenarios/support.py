"""Customer support with a customer confirmation before closure."""

from dataclasses import replace

from agent_control import Controller, complete_when_absent

from action_rules import source


controller = Controller("customer-support", workflow="support.workflow.md", event_table="support.events.json")
observe = source("support")

def collect(cursor, now):
    result = observe(cursor, now)
    snapshot = {}
    for key, ticket in result.snapshot.items():
        if ticket["kind"] != "ticket":
            continue
        actions = ticket["actions"]
        if "route-ticket" not in actions:
            event, action = "support.opened", "route-ticket"
        elif "send-reply" not in actions:
            event, action = "support.route-ticket", "send-reply"
        elif "confirm-resolution" in actions and "close-ticket" not in actions:
            event, action = "support.confirm-resolution", "close-ticket"
        else:
            continue
        snapshot[f"{key}:{action}"] = {"key": key, "event": event, "message": {"ticket": key},
                                       "data": {"record": key, "title": ticket["title"], "action": action,
                                                "facts": ticket["facts"], "evidence": actions}}
    return replace(result, snapshot=snapshot)


controller.source("support", collect, every=1, status=complete_when_absent)
