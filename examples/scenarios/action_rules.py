"""Query adapters shared by the three simulation scenarios."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from agent_control import Event, SourceResult, complete_when_absent

from virtual_target import VirtualTarget


def register_scenario(controller, scenario, next_action, *, event_names=None, message_field="record"):
    configured_target = VirtualTarget(os.environ.get("AGENT_CONTROL_DEMO_DB", ".demo-target.sqlite3"))
    configured_url = os.environ.get("AGENT_CONTROL_DEMO_URL")
    event_names = event_names or {}

    def interpret(raw, now):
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

    def collect(cursor, now, *, target=configured_target, url=configured_url):
        after = cursor or 0
        if url:
            with urlopen(f"{url.rstrip('/')}/{scenario}/snapshot?after={after}", timeout=5) as response:
                return interpret(json.load(response), now)
        return interpret(target.observation(scenario, after), now)

    def fixture(raw, cursor, now):
        if raw.get("missing_target") is True:
            with TemporaryDirectory(prefix="agent-control-missing-target-") as directory:
                target = VirtualTarget(Path(directory) / "missing.sqlite3")
                try:
                    return collect(cursor, now, target=target, url=None)
                except FileNotFoundError as error:
                    # Keep the fixture's message independent of the temporary path.
                    raise FileNotFoundError("fixture: virtual target unavailable") from error
        return interpret(raw, now)

    controller.source(scenario, collect, every=1, status=complete_when_absent, fixture=fixture)
