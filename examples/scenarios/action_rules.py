"""Application-side adapter and callbacks for the simulated target."""

import json
import os
from urllib.request import urlopen

from agent_control import Candidate, Event, Outcome, SourceResult

from virtual_target import VirtualTarget


def source(scenario):
    target = VirtualTarget(os.environ.get("AGENT_CONTROL_DEMO_DB", ".demo-target.sqlite3"))
    url = os.environ.get("AGENT_CONTROL_DEMO_URL")

    def collect(cursor, checked_at):
        after = cursor or 0
        if url:
            with urlopen(f"{url.rstrip('/')}/{scenario}/snapshot?after={after}", timeout=5) as response:
                result = json.load(response)
        else:
            result = target.observation(scenario, after)
        return SourceResult(snapshot=result["records"],
                            events=tuple(Event.parse(event) for event in result["events"]),
                            cursor=result["cursor"])

    return collect


def register_action(controller, target, kind, action, *, after=(), when=None):
    """A scenario requests an action and uses the recorded result as evidence."""
    suffix = action.replace("-", "_")

    def candidates(ctx):
        records = ctx.snapshots[target]
        for event in ctx.events:
            ctx.consume(event.key)
        for item in records.values():
            actions = item["actions"]
            if item["kind"] != kind or action in actions or not all(key in actions for key in after):
                continue
            if when is None or when(actions):
                yield Candidate(item["id"], {
                    "record": item["id"], "title": item["title"], "action": action,
                    "facts": item["facts"], "evidence": actions,
                })

    def track(task, ctx):
        item = ctx.snapshots[target].get(task["key"])
        if item is None:
            return Outcome("unknown", "virtual target record unavailable")
        if action in item["actions"]:
            return Outcome("done", f"virtual target recorded {action}")
        return Outcome()

    candidates.__name__ = f"request_{suffix}"
    track.__name__ = f"track_{suffix}"
    controller.condition(candidates)
    controller.track(track)
