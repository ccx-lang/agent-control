"""Customer support with a customer confirmation before closure."""

from agent_control import Controller

from action_rules import register_action, source


controller = Controller("customer-support", workflow="support.workflow.md")
controller.source("support", source("support"), every=1)

register_action(controller, "support", "ticket", "route-ticket")
register_action(controller, "support", "ticket", "send-reply", after=("route-ticket",))
register_action(controller, "support", "ticket", "close-ticket", after=("confirm-resolution",))
