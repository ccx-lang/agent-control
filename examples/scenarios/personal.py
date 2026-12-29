"""Personal assistance for eight simulated categories."""

from agent_control import Controller

from action_rules import register_action, source


controller = Controller("personal-assistant", workflow="personal.workflow.md")
controller.source("personal", source("personal"), every=1)

for kind, action in (
    ("email", "draft-reply"),
    ("calendar", "reserve-slot"),
    ("shopping", "prepare-cart"),
    ("work", "record-plan"),
    ("life", "set-reminder"),
    ("bill", "verify-bill"),
    ("insurance", "record-checklist"),
    ("payment", "prepare-payment"),
):
    register_action(controller, "personal", kind, action)

register_action(controller, "personal", "shopping", "place-order", after=("approve",))
register_action(controller, "personal", "payment", "pay", after=("approve",))
