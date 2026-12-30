"""A persistent mock management target with callable, CLI, and local HTTP access."""

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import parse_qs, urlsplit
from wsgiref.simple_server import make_server

from catalog import ACTIONS, FIXTURES


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    scenario TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (scenario, id)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, scenario TEXT NOT NULL, body TEXT NOT NULL
);
"""


class UnknownRecord(ValueError):
    pass


class ActionConflict(ValueError):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class VirtualTarget:
    def __init__(self, path):
        self.path = Path(path).resolve()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect(writable=True) as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self, *, writable=False):
        location = str(self.path) if writable else self.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(location, uri=not writable)) as db, db:
            yield db

    @staticmethod
    def write_event(db, scenario, item, action):
        event = {
            "version": 1, "source": scenario, "id": f"{item['id']}:{item['revision']}",
            "type": f"{scenario}.{action}",
            "data": {"record": item["id"], "kind": item["kind"], "revision": item["revision"]},
        }
        db.execute("INSERT INTO events (scenario,body) VALUES (?,?)", (scenario, encode(event)))
        return event

    def seed(self, scenario, *, records=None):
        defaults = FIXTURES[scenario]
        self.initialize()
        created = []
        with self.connect(writable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            for ident, kind, title, facts in defaults if records is None else records:
                item = {"id": ident, "kind": kind, "title": title, "facts": facts, "revision": 0, "actions": {}}
                inserted = db.execute("INSERT OR IGNORE INTO items VALUES (?,?,?)",
                                      (scenario, ident, encode(item))).rowcount
                if inserted:
                    created.append(self.write_event(db, scenario, item, "opened"))
        return created

    def observation(self, scenario, after=0):
        if scenario not in FIXTURES:
            raise ValueError(f"unknown scenario: {scenario}")
        if type(after) is not int or after < 0:
            raise ValueError("after must be a nonnegative integer")
        if not self.path.exists():
            raise FileNotFoundError(f"virtual target database not found: {self.path}; check AGENT_CONTROL_DEMO_DB")
        with self.connect() as db:
            db.execute("BEGIN")
            records = {key: json.loads(body) for key, body in db.execute(
                "SELECT id,body FROM items WHERE scenario=? ORDER BY id", (scenario,),
            )}
            cursor = after
            events = []
            for cursor, body in db.execute(
                "SELECT seq,body FROM events WHERE scenario=? AND seq>? ORDER BY seq", (scenario, after),
            ):
                events.append(json.loads(body))
        return {"records": records, "events": events, "cursor": cursor}

    def act(self, scenario, ident, action, fields, actor="agent"):
        if not isinstance(fields, dict):
            raise ValueError("action data must be a JSON object")
        if not self.path.is_file():
            raise UnknownRecord(f"unknown {scenario} record: {ident}")
        with self.connect(writable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM items WHERE scenario=? AND id=?", (scenario, ident)).fetchone()
            if not row:
                raise UnknownRecord(f"unknown {scenario} record: {ident}")
            item = json.loads(row[0])
            rule = ACTIONS[scenario][item["kind"]].get(action)
            if rule is None:
                raise ValueError(f"unknown {item['kind']} action: {action}")
            if actor != rule.actor:
                raise ActionConflict(f"{action} requires the simulated {rule.actor} actor")
            if set(fields) != set(rule.fields) or any(value is None or value == "" for value in fields.values()):
                raise ValueError(f"{action} requires fields: {', '.join(rule.fields)}")
            evidence = dict(fields)
            if rule.result_id:
                field, prefix = rule.result_id
                evidence[field] = f"{prefix}-{ident}"
            actions = item["actions"]
            if action in actions:
                if actions[action] != evidence:
                    raise ActionConflict(f"{action} was already recorded with different data")
                return {"changed": False, "record": item}
            missing = set(rule.after) - actions.keys()
            if missing:
                raise ActionConflict(f"{action} is waiting for: {', '.join(sorted(missing))}")
            for previous, field, value in rule.gates:
                if actions[previous][field] != value:
                    raise ActionConflict(f"{action} requires {previous}.{field} = {value}")
            for field, values in rule.choices:
                if fields[field] not in values:
                    raise ValueError(f"{field} must be one of: {', '.join(values)}")
            for field, previous, previous_field in rule.matches:
                if fields[field] != actions[previous][previous_field]:
                    raise ActionConflict(f"{field} doesn't match {previous}.{previous_field}")
            for field, fact in rule.facts:
                if fields[field] != item["facts"][fact]:
                    raise ActionConflict(f"{field} doesn't match record fact {fact}")
            actions[action] = evidence
            item["revision"] += 1
            db.execute("UPDATE items SET body=? WHERE scenario=? AND id=?", (encode(item), scenario, ident))
            event = self.write_event(db, scenario, item, action)
            return {"changed": True, "record": item, "event": event}


def http_app(target):
    def request(environ, start_response):
        path = environ["PATH_INFO"].strip("/").split("/")
        method = environ["REQUEST_METHOD"]
        status = "200 OK"
        try:
            if len(path) == 2 and path[1] == "snapshot" and method == "GET":
                after = int(parse_qs(environ.get("QUERY_STRING", "")).get("after", ["0"])[0])
                result = target.observation(path[0], after)
            elif len(path) == 2 and path[1] == "seed" and method == "POST":
                result = {"events": target.seed(path[0])}
            elif len(path) == 5 and (path[1], path[3]) == ("records", "actions") and method == "POST":
                length = int(environ.get("CONTENT_LENGTH") or 0)
                if not 0 < length <= 65536:
                    raise ValueError("action body must contain at most 65536 bytes")
                payload = json.loads(environ["wsgi.input"].read(length))
                if not isinstance(payload, dict):
                    raise ValueError("action body must be a JSON object")
                result = target.act(path[0], path[2], path[4], payload.get("data", {}),
                                    payload.get("actor", "agent"))
            else:
                status, result = "404 Not Found", {"error": "unknown simulator route"}
        except (KeyError, UnknownRecord) as error:
            status, result = "404 Not Found", {"error": str(error)}
        except ActionConflict as error:
            status, result = "409 Conflict", {"error": str(error)}
        except ValueError as error:
            status, result = "400 Bad Request", {"error": str(error)}
        except (OSError, sqlite3.Error) as error:
            status, result = "503 Service Unavailable", {"error": str(error)}
        body = encode(result).encode("utf-8")
        start_response(status, [("Content-Type", "application/json; charset=utf-8"),
                                ("Content-Length", str(len(body)))])
        return [body]

    return request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("AGENT_CONTROL_DEMO_DB", ".demo-target.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("seed", "show", "events"):
        sub = commands.add_parser(command)
        sub.add_argument("scenario", choices=FIXTURES)
        if command == "events":
            sub.add_argument("--after", type=int, default=0)
    act = commands.add_parser("act")
    act.add_argument("scenario", choices=FIXTURES)
    act.add_argument("record")
    act.add_argument("action")
    act.add_argument("--actor", default="agent")
    act.add_argument("--data", default="{}")
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    target = VirtualTarget(args.db)
    try:
        if args.command == "seed":
            print(encode({"events": target.seed(args.scenario)}))
        elif args.command == "show":
            print(encode(target.observation(args.scenario)["records"]))
        elif args.command == "events":
            for event in target.observation(args.scenario, args.after)["events"]:
                print(encode(event))
        elif args.command == "act":
            print(encode(target.act(args.scenario, args.record, args.action, json.loads(args.data), args.actor)))
        else:
            with make_server("127.0.0.1", args.port, http_app(target)) as server:
                print(f"virtual target: http://127.0.0.1:{server.server_port}", file=sys.stderr, flush=True)
                server.serve_forever()
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"virtual target: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
