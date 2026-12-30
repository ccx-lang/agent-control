"""Query adapters shared by the three simulation scenarios."""

import json
import os
from urllib.request import urlopen

from agent_control import Event, SourceResult, complete_when_absent

from virtual_target import VirtualTarget


def register_scenario(controller, scenario, next_action, *, event_names=None, message_field="record"):
    target = VirtualTarget(os.environ.get("AGENT_CONTROL_DEMO_DB", ".demo-target.sqlite3"))
    url = os.environ.get("AGENT_CONTROL_DEMO_URL")
    event_names = event_names or {}

    def observe(read, now):
        raw = read()
        snapshot = {}
        for key, record in raw["records"].items():
            action = next_action(record, now)
            if action is None:
                continue
            snapshot[f"{key}:{action}"] = {
                "key": key,
                "event": event_names.get(action, f"{scenario}.{action}"),
                "message": {message_field: key},
                "data": {"record": key, "title": record["title"], "action": action,
                         "facts": record["facts"], "evidence": record["actions"]},
            }
        return SourceResult(snapshot=snapshot, events=tuple(Event.parse(event) for event in raw["events"]),
                            cursor=raw["cursor"])

    def read_target(after):
        if url:
            with urlopen(f"{url.rstrip('/')}/{scenario}/snapshot?after={after}", timeout=5) as response:
                return json.load(response)
        return target.observation(scenario, after)

    def collect(cursor, now):
        return observe(lambda: read_target(cursor or 0), now)

    def fixture(raw, cursor, now):
        def read():
            if "error" in raw:
                raise OSError(raw["error"])
            return raw

        return observe(read, now)

    controller.source(scenario, collect, every=1, status=complete_when_absent, fixture=fixture)
