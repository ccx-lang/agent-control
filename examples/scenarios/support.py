"""Customer support with a customer confirmation before closure."""

from agent_control import Controller

from action_rules import register_scenario


controller = Controller("customer-support", workflow="support.workflow.md", event_table="support.events.json")
EVENT_NAMES = {"route-ticket": "support.opened", "send-reply": "support.route-ticket",
               "close-ticket": "support.confirm-resolution"}


def next_action(ticket, now):
    if ticket["kind"] != "ticket":
        return None
    actions = ticket["actions"]
    if "route-ticket" not in actions:
        return "route-ticket"
    if "send-reply" not in actions:
        return "send-reply"
    if ("close-ticket" not in actions
            and actions.get("confirm-resolution", {}).get("confirmation") == "confirmed"):
        return "close-ticket"
    return None


register_scenario(controller, "support", next_action, event_names=EVENT_NAMES, message_field="ticket")
