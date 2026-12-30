"""Personal assistance for eight simulated categories."""

from agent_control import Controller

from action_rules import register_scenario


controller = Controller("personal-assistant", workflow="personal.workflow.md", event_table="personal.events.json")
INITIAL = {"email": "draft-reply", "calendar": "reserve-slot", "shopping": "prepare-cart",
           "work": "record-plan", "life": "set-reminder", "bill": "verify-bill",
           "insurance": "record-checklist", "payment": "prepare-payment"}
AFTER_APPROVAL = {"shopping": "place-order", "payment": "pay"}


def next_action(record, now):
    kind, actions = record["kind"], record["actions"]
    if now < record["facts"].get("start_at", 0):
        return None
    if (initial := INITIAL.get(kind)) and initial not in actions:
        return initial
    if (final := AFTER_APPROVAL.get(kind)) and final not in actions:
        if actions.get("approve", {}).get("approval") == "approved":
            return final
    return None


register_scenario(controller, "personal", next_action)
