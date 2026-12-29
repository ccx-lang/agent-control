"""GitHub-style issue, CI, review, and merge workflow."""

from agent_control import Controller

from action_rules import register_action, source


controller = Controller("github-collaboration", workflow="github.workflow.md")
controller.source("github", source("github"), every=1)

register_action(controller, "github", "issue", "open-pr")
register_action(controller, "github", "issue", "review-pr", after=("record-ci",),
                when=lambda actions: actions["record-ci"]["result"] == "passed")
register_action(controller, "github", "issue", "merge-pr", after=("review-pr",),
                when=lambda actions: actions["review-pr"]["verdict"] == "approved")
