"""GitHub-style issue, CI, review, and merge workflow."""

from agent_control import Controller

from action_rules import register_scenario


controller = Controller("github-collaboration", workflow="github.workflow.md", event_table="github.events.json")


def next_action(record, now):
    actions = record["actions"]
    if record["kind"] != "issue":
        return None
    if "open-pr" not in actions:
        return "open-pr"
    if "review-pr" not in actions and actions.get("record-ci", {}).get("result") == "passed":
        return "review-pr"
    if "merge-pr" not in actions and actions.get("review-pr", {}).get("verdict") == "approved":
        return "merge-pr"
    return None


register_scenario(controller, "github", next_action)
