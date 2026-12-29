"""Durable inputs and transactional task and notification updates."""

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from .api import Event, MISSING, json_text, timestamp


HISTORY_LIMIT = 1000
SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (name TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, source TEXT NOT NULL, id TEXT NOT NULL,
    body TEXT NOT NULL, received REAL NOT NULL, UNIQUE(source, id)
);
CREATE TABLE IF NOT EXISTS consumed (
    step TEXT NOT NULL, source TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(step, source, id)
);
CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notices (
    seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, target TEXT NOT NULL,
    record TEXT NOT NULL, written INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS checks (
    seq INTEGER PRIMARY KEY, input TEXT NOT NULL, decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS check_snapshots (
    check_seq INTEGER NOT NULL, snapshot TEXT NOT NULL, PRIMARY KEY(check_seq,snapshot)
);
"""


def state_path(application):
    try:
        git = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=application.root,
                             capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        git = None
    if git and git.returncode == 0:
        directory = (application.root / git.stdout.strip()).resolve() / "agent-control"
    else:
        home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        project = hashlib.sha256(str(application.root).encode()).hexdigest()[:24]
        directory = home / "agent-control" / project
    return directory / f"{application.controller.role}.sqlite3"


def source_record(previous, result, now, error=None):
    record = dict(previous)
    record.update(available=error is None, checked_at=now, error=error)
    if error is None:
        if result.snapshot is not MISSING:
            record.update(snapshot=result.snapshot, observed_at=now)
        if result.cursor is not MISSING:
            record["cursor"] = result.cursor
    return record


class ConflictingEvent(ValueError):
    pass


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()

    @contextmanager
    def connect(self, *, readonly=False):
        location = self.path.as_uri() + "?mode=ro" if readonly else str(self.path)
        with closing(sqlite3.connect(location, uri=readonly, timeout=3)) as database, database:
            yield database

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as database:
            database.executescript(SCHEMA)

    @contextmanager
    def claim(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a+") as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                owner.seek(0)
                raise ValueError(f"controller is already running (PID {owner.read().strip() or 'unknown'})") from None
            owner.seek(0)
            owner.truncate()
            owner.write(str(os.getpid()))
            owner.flush()
            self.initialize()
            yield

    @staticmethod
    def _insert_event(database, event, now):
        canonical = Event.parse(event.as_dict())
        body = json_text(canonical.as_dict())
        row = database.execute(
            "INSERT OR IGNORE INTO events (source,id,body,received) VALUES (?,?,?,?)",
            (*canonical.key, body, now),
        )
        if row.rowcount:
            return True
        existing = database.execute("SELECT body FROM events WHERE source=? AND id=?",
                                    canonical.key).fetchone()[0]
        if existing != body:
            raise ConflictingEvent(f"event {canonical.source}/{canonical.id} has a different body")
        return False

    def receive(self, event):
        with self.connect() as database:
            return self._insert_event(database, event, timestamp())

    def collect(self, source, result, now, error=None):
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT record FROM sources WHERE name=?", (source,)).fetchone()
            record = source_record(json.loads(row[0]) if row else {}, result, now, error)
            if error is None:
                for event in result.events:
                    if not isinstance(event, Event) or event.source != source:
                        raise ValueError(f"{source}: returned an event from another source")
                    self._insert_event(database, event, now)
            database.execute(
                "INSERT INTO sources VALUES (?,?) ON CONFLICT(name) DO UPDATE SET record=excluded.record",
                (source, json_text(record)),
            )

    def batch(self, controller, now):
        batch = {"now": now, "sources": {}, "events": [], "tasks": {}, "consumed": [], "event_seq": 0}
        if self.path.is_file():
            with self.connect(readonly=True) as database:
                database.execute("BEGIN")
                batch["sources"] = {key: json.loads(row) for key, row in database.execute("SELECT * FROM sources")}
                for seq, body in database.execute("SELECT seq,body FROM events ORDER BY seq"):
                    batch["event_seq"] = seq
                    batch["events"].append(json.loads(body))
                batch["tasks"] = {key: json.loads(row) for key, row in database.execute("SELECT * FROM tasks")}
                batch["consumed"] = database.execute("SELECT step,source,id FROM consumed").fetchall()
        for key, source in controller.sources.items():
            record = batch["sources"].setdefault(key, {"available": source.collect is None})
            observed_at = record.get("observed_at", record.get("checked_at"))
            if source.fresh_for is not None and observed_at is not None and now - observed_at > source.fresh_for:
                record["available"] = False
        return batch

    def event_signal(self, after):
        with self.connect(readonly=True) as database:
            latest = after
            types = set()
            for latest, body in database.execute("SELECT seq,body FROM events WHERE seq>? ORDER BY seq", (after,)):
                types.add(json.loads(body)["type"])
            return latest, types

    def cursor(self, source):
        with self.connect(readonly=True) as database:
            row = database.execute("SELECT record FROM sources WHERE name=?", (source,)).fetchone()
            return json.loads(row[0]).get("cursor") if row else None

    @staticmethod
    def _save_notice(database, role, notice):
        notice = {"origin": role, **notice}
        database.execute(
            "INSERT OR IGNORE INTO notices (id,target,record) VALUES (?,?,?)",
            (notice["id"], notice.get("target", role), json_text(notice)),
        )

    def commit(self, role, batch, decision, recovery=()):
        with self.connect() as database:
            database.executemany(
                "INSERT INTO tasks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                ((key, json_text(task)) for key, task in decision.tasks.items()
                 if task != batch["tasks"].get(key)),
            )
            database.executemany("INSERT OR IGNORE INTO consumed VALUES (?,?,?)", decision.consumed)
            for notice in [*decision.notices, *recovery]:
                self._save_notice(database, role, notice)
            self._save_check(database, batch, decision)

    @staticmethod
    def _save_check(database, batch, decision):
        sources = {name: dict(record) for name, record in batch["sources"].items()}
        snapshots = {}
        for record in sources.values():
            if "snapshot" in record:
                body = json_text(record.pop("snapshot"))
                digest = hashlib.sha256(body.encode()).hexdigest()
                snapshots[digest] = body
                record["snapshot_ref"] = digest
        database.executemany("INSERT OR IGNORE INTO snapshots VALUES (?,?)", snapshots.items())
        row = database.execute(
            "INSERT INTO checks (input,decision) VALUES (?,?)",
            (json_text({**batch, "sources": sources}),
             json_text({"reasons": decision.reasons, "notices": decision.notices, "tasks": decision.tasks})),
        )
        database.executemany("INSERT INTO check_snapshots VALUES (?,?)",
                             ((row.lastrowid, digest) for digest in snapshots))
        old = database.execute(
            "SELECT seq FROM checks ORDER BY seq DESC LIMIT 1 OFFSET ?", (HISTORY_LIMIT,),
        ).fetchone()
        if old:
            database.execute("DELETE FROM checks WHERE seq<=?", old)
            database.execute("DELETE FROM check_snapshots WHERE check_seq<=?", old)
            database.execute("DELETE FROM snapshots WHERE id NOT IN (SELECT snapshot FROM check_snapshots)")

    def notices(self, role, *, unwritten=True):
        if not self.path.is_file():
            return []
        with self.connect(readonly=True) as database:
            sql = "SELECT record FROM notices WHERE target=?"
            if unwritten:
                sql += " AND written=0"
            return [json.loads(row) for (row,) in database.execute(sql + " ORDER BY seq", (role,))]

    def import_notices(self, notices):
        if notices:
            with self.connect() as database:
                for notice in notices:
                    self._save_notice(database, notice["origin"], notice)

    def written(self, ident):
        with self.connect() as database:
            database.execute("UPDATE notices SET written=1 WHERE id=?", (ident,))

    def task(self, ident):
        if self.path.is_file():
            with self.connect(readonly=True) as database:
                row = database.execute("SELECT record FROM tasks WHERE id=?", (ident,)).fetchone()
                if row:
                    return json.loads(row[0])
        return None

    def tasks(self):
        if not self.path.is_file():
            return []
        with self.connect(readonly=True) as database:
            return [json.loads(row) for (row,) in database.execute("SELECT record FROM tasks ORDER BY id")]

    def history(self, latest=False):
        if not self.path.is_file():
            return []
        query = "SELECT input,decision FROM checks ORDER BY seq"
        if latest:
            query += " DESC LIMIT 1"
        with self.connect(readonly=True) as database:
            database.execute("BEGIN")
            snapshots = {}
            history = []
            for inputs, outputs in database.execute(query):
                batch = json.loads(inputs)
                for record in batch["sources"].values():
                    if "snapshot_ref" in record:
                        digest = record.pop("snapshot_ref")
                        if digest not in snapshots:
                            row = database.execute("SELECT body FROM snapshots WHERE id=?", (digest,)).fetchone()
                            snapshots[digest] = json.loads(row[0])
                        record["snapshot"] = snapshots[digest]
                history.append((batch, json.loads(outputs)))
            return history
