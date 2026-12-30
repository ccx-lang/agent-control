"""Durable inputs and transactional task and notification updates."""

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from .api import BACKLOG_REASONS, Event, MISSING, json_text, timestamp


HISTORY_LIMIT = 1000
HISTORY_BYTES = 50 * 1024 * 1024
EVENT_BACKLOG_LIMIT = 10_000
EVENT_BACKLOG_BYTES = 32 * 1024 * 1024
BUSY_TIMEOUT = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (name TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, source TEXT NOT NULL, id TEXT NOT NULL,
    body TEXT NOT NULL, received REAL NOT NULL, fingerprint TEXT, UNIQUE(source, id)
);
CREATE INDEX IF NOT EXISTS live_events ON events(seq) WHERE body <> '';
CREATE INDEX IF NOT EXISTS live_events_by_source ON events(source) WHERE body <> '';
CREATE TABLE IF NOT EXISTS wakeups (source TEXT PRIMARY KEY, id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deferred_batches (source TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS backlog_alerts (source TEXT PRIMARY KEY, level TEXT, generation INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS consumed (
    step TEXT NOT NULL, source TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(step, source, id)
);
CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cancellations (task TEXT PRIMARY KEY);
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
CREATE INDEX IF NOT EXISTS snapshot_checks ON check_snapshots(snapshot);
CREATE TABLE IF NOT EXISTS event_set_members (
    event_set TEXT NOT NULL, event TEXT NOT NULL, PRIMARY KEY(event_set,event)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS event_memberships ON event_set_members(event);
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


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


def event_fingerprint(event):
    return digest(json_text({key: event[key] for key in ("version", "type", "data")}))


class ConflictingEvent(ValueError):
    pass


class EventBacklogFull(RuntimeError):
    def __init__(self, level="full", events=()):
        self.level = level
        self.events = events
        super().__init__(BACKLOG_REASONS[level])


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()

    @contextmanager
    def connect(self, *, readonly=False):
        location = self.path.as_uri() + "?mode=ro" if readonly else str(self.path)
        # SQLite retries competing writers up to this deadline. Transactions are
        # never re-executed by this context manager after a failed commit.
        with closing(sqlite3.connect(location, uri=readonly, timeout=BUSY_TIMEOUT)) as database, database:
            yield database

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as database:
            database.execute("PRAGMA auto_vacuum=INCREMENTAL")
            if database.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                database.execute("PRAGMA journal_mode=WAL").fetchone()
            database.executescript(SCHEMA)
            database.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in database.execute("PRAGMA table_info(events)")}
            if "fingerprint" not in columns:
                database.execute("ALTER TABLE events ADD COLUMN fingerprint TEXT")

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
            return len(body.encode())
        existing, fingerprint = database.execute(
            "SELECT body,fingerprint FROM events WHERE source=? AND id=?", canonical.key,
        ).fetchone()
        if (fingerprint or event_fingerprint(json.loads(existing))) != event_fingerprint(canonical.as_dict()):
            raise ConflictingEvent(f"event {canonical.source}/{canonical.id} has a different body")
        return 0

    def receive(self, event):
        with self.connect() as database:
            inserted = self._insert_event(database, event, timestamp())
            if inserted:
                self._check_event_capacity(database, event.source)
            return bool(inserted)

    @staticmethod
    def _check_event_capacity(database, source):
        count, size = database.execute(
            "SELECT count(*), coalesce(sum(length(cast(body AS blob))),0) "
            "FROM events WHERE source=? AND body <> ''", (source,),
        ).fetchone()
        if count > EVENT_BACKLOG_LIMIT or size > EVENT_BACKLOG_BYTES:
            raise EventBacklogFull()

    @classmethod
    def _admit_events(cls, database, source, events, now):
        database.execute("SAVEPOINT collected_events")
        pending = []
        size = 0
        conflicts = []
        try:
            for event in events:
                try:
                    inserted = cls._insert_event(database, event, now)
                except ConflictingEvent as conflict:
                    conflicts.append(str(conflict))
                    continue
                if inserted:
                    pending.append(event.as_dict())
                    size += inserted
                    if len(pending) > EVENT_BACKLOG_LIMIT or size > EVENT_BACKLOG_BYTES:
                        raise EventBacklogFull("oversized_batch")
            if pending:
                cls._check_event_capacity(database, source)
        except EventBacklogFull as full:
            if full.level == "full":
                full.events = pending
            database.execute("ROLLBACK TO collected_events")
            raise
        finally:
            database.execute("RELEASE collected_events")
        return conflicts

    @staticmethod
    def _save_wakeup(database, event):
        database.execute("DELETE FROM consumed WHERE source=? AND id IN "
                         "(SELECT wakeups.id FROM wakeups WHERE source=? AND id<>? AND NOT EXISTS "
                         "(SELECT 1 FROM events WHERE events.source=wakeups.source AND events.id=wakeups.id "
                         "AND events.body <> ''))",
                         (event.source, *event.key))
        database.execute("INSERT INTO wakeups VALUES (?,?,?) ON CONFLICT(source) DO UPDATE "
                         "SET id=excluded.id, body=excluded.body", (*event.key, json_text(event.as_dict())))

    def collect(self, source, result, now, error=None):
        backlog = None
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT record FROM sources WHERE name=?", (source,)).fetchone()
            previous = json.loads(row[0]) if row else {}
            record = source_record(previous, result, now, error)
            record.pop("conflicts", None)
            record.pop("backlog_error", None)
            record.pop("backlog_status", None)
            conflicts = []
            staged = database.execute("SELECT body FROM deferred_batches WHERE source=?", (source,)).fetchone()
            cursorless = error is None and result.cursor is MISSING
            if staged and error is None:
                backlog = EventBacklogFull()
                cursorless = "cursor" not in json.loads(staged[0])
            elif error is None and result.events:
                if any(not isinstance(event, Event) or event.source != source for event in result.events):
                    raise ValueError(f"{source}: returned an event from another source")
                if result.coalesce:
                    if len(result.events) != 1:
                        raise ValueError(f"{source}: a coalesced result requires exactly one event")
                    self._save_wakeup(database, Event.parse(result.events[0].as_dict()))
                else:
                    try:
                        conflicts = self._admit_events(database, source, result.events, now)
                    except EventBacklogFull as full:
                        backlog = full
                        if full.level == "full":
                            buffered = {"events": full.events}
                            if not cursorless:
                                buffered["cursor"] = result.cursor
                            database.execute("INSERT INTO deferred_batches VALUES (?,?)",
                                             (source, json_text(buffered)))
            if conflicts:
                record["conflicts"] = conflicts
            if backlog:
                record["backlog_status"] = backlog.level
                record.pop("cursor", None)
                if "cursor" in previous:
                    record["cursor"] = previous["cursor"]
                if "snapshot" in record and (cursorless or result.snapshot is MISSING):
                    record["available"] = False
                if cursorless and backlog.level == "oversized_batch":
                    record["available"] = False
            elif staged:
                record["backlog_status"] = "full"
            database.execute(
                "INSERT INTO sources VALUES (?,?) ON CONFLICT(name) DO UPDATE SET record=excluded.record",
                (source, json_text(record)),
            )
        if backlog:
            raise backlog
        return conflicts

    def retry_deferred(self, source, now):
        with self.connect(readonly=True) as database:
            if database.execute("SELECT 1 FROM deferred_batches WHERE source=?", (source,)).fetchone() is None:
                return
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT body FROM deferred_batches WHERE source=?", (source,)).fetchone()
            if row is None:
                return
            buffered = json.loads(row[0])
            try:
                conflicts = self._admit_events(database, source, [Event.parse(event) for event in buffered["events"]], now)
            except EventBacklogFull:
                # A cursor-backed collector can refresh its snapshot by
                # rereading from the last committed cursor.
                if "cursor" in buffered:
                    return
                raise
            database.execute("DELETE FROM deferred_batches WHERE source=?", (source,))
            raw, = database.execute("SELECT record FROM sources WHERE name=?", (source,)).fetchone()
            record = json.loads(raw)
            record.pop("backlog_status", None)
            if "cursor" in buffered:
                record["cursor"] = buffered["cursor"]
            if conflicts:
                record["conflicts"] = conflicts
            database.execute("UPDATE sources SET record=? WHERE name=?", (json_text(record), source))

    def batch(self, controller, now):
        batch = {"now": now, "sources": {}, "events": [], "tasks": {}, "consumed": [],
                 "event_seq": 0, "cancel_seq": 0, "wakeups": {}, "backlog": {}, "backlog_alerts": {}}
        usage = {}
        if self.path.is_file():
            with self.connect(readonly=True) as database:
                database.execute("BEGIN")
                batch["sources"] = {key: json.loads(row) for key, row in database.execute("SELECT * FROM sources")}
                batch["event_seq"] = database.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
                for (body,) in database.execute("SELECT body FROM events WHERE body <> '' ORDER BY seq"):
                    batch["events"].append(json.loads(body))
                batch["tasks"] = {key: json.loads(row) for key, row in database.execute("SELECT * FROM tasks")}
                batch["consumed"] = database.execute("SELECT step,source,id FROM consumed").fetchall()
                batch["cancel_seq"] = self._cancel_seq(database, allow_legacy=True)
                tables = {name for (name,) in database.execute(
                    "SELECT name FROM sqlite_master WHERE name IN ('wakeups','backlog_alerts')",
                )}
                if "wakeups" in tables:
                    batch["wakeups"] = {name: json.loads(body) for name, body in database.execute(
                        "SELECT source,body FROM wakeups WHERE NOT EXISTS "
                        "(SELECT 1 FROM events WHERE events.source=wakeups.source AND events.id=wakeups.id) "
                        "ORDER BY source",
                    )}
                if "backlog_alerts" in tables:
                    batch["backlog_alerts"] = {name: (level, generation) for name, level, generation in
                                               database.execute("SELECT * FROM backlog_alerts")}
                usage = {name: (count, size) for name, count, size in database.execute(
                    "SELECT source,count(*),sum(length(cast(body AS blob))) "
                    "FROM events WHERE body <> '' GROUP BY source",
                )}
        for key, source in controller.sources.items():
            record = batch["sources"].setdefault(key, {"available": source.collect is None})
            observed_at = record.get("observed_at", record.get("checked_at"))
            if source.fresh_for is not None and observed_at is not None and now - observed_at > source.fresh_for:
                record["available"] = False
            count, size = usage.get(key, (0, 0))
            level = record.get("backlog_status")
            if level and "snapshot" in record and observed_at is not None and now - observed_at > source.every:
                record["available"] = False
            if level is None:
                if count >= EVENT_BACKLOG_LIMIT or size >= EVENT_BACKLOG_BYTES:
                    level = "full"
                elif count >= 0.8 * EVENT_BACKLOG_LIMIT or size >= 0.8 * EVENT_BACKLOG_BYTES:
                    level = "near_limit"
            batch["backlog"][key] = level
        return batch

    def event_signal(self, after):
        with self.connect(readonly=True) as database:
            latest = after
            types = set()
            for latest, body in database.execute("SELECT seq,body FROM events WHERE seq>? ORDER BY seq", (after,)):
                if body:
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
            database.execute("BEGIN IMMEDIATE")
            if self._cancel_seq(database) != batch.get("cancel_seq", 0):
                return False
            database.executemany(
                "INSERT INTO tasks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                ((key, json_text(task)) for key, task in decision.tasks.items()
                 if task != batch["tasks"].get(key)),
            )
            database.executemany("INSERT OR IGNORE INTO consumed VALUES (?,?,?)", decision.consumed)
            for notice in [*decision.notices, *recovery]:
                self._save_notice(database, role, notice)
            database.executemany("INSERT INTO backlog_alerts VALUES (?,?,?) ON CONFLICT(source) "
                                 "DO UPDATE SET level=excluded.level,generation=excluded.generation",
                                 ((name, *status) for name, status in decision.backlog_alerts.items()))
            trimmed = self._save_check(database, batch, decision)
            for source, ident in decision.retired:
                row = database.execute("SELECT body FROM events WHERE source=? AND id=?", (source, ident)).fetchone()
                if row and row[0]:
                    database.execute("UPDATE events SET body='', fingerprint=? WHERE source=? AND id=?",
                                     (event_fingerprint(json.loads(row[0])), source, ident))
                    database.execute("DELETE FROM consumed WHERE source=? AND id=?", (source, ident))
            if trimmed:
                database.execute("PRAGMA incremental_vacuum(65536)").fetchall()
        return True

    @staticmethod
    def _cancel_seq(database, *, allow_legacy=False):
        try:
            return database.execute("SELECT coalesce(max(rowid),0) FROM cancellations").fetchone()[0]
        except sqlite3.OperationalError as error:
            if allow_legacy and str(error) == "no such table: cancellations":
                return 0
            raise

    def cancel(self, ident, reason):
        if not reason.strip():
            raise ValueError("a cancellation reason is required")
        if not self.path.is_file():
            raise ValueError(f"task not found: {ident}")
        self.initialize()
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT record FROM tasks WHERE id=?", (ident,)).fetchone()
            if row is None:
                raise ValueError(f"task not found: {ident}")
            task = json.loads(row[0])
            if task["state"] == "cancelled":
                return task
            if task["state"] in {"done", "notified"}:
                raise ValueError(f"task already ended: {ident}")
            task.update(state="cancelled", blocked=False, detail=reason, cancelled_manually=True)
            task.pop("paused_at", None)
            database.execute("UPDATE tasks SET record=? WHERE id=?", (json_text(task), ident))
            database.execute("INSERT INTO cancellations VALUES (?)", (ident,))
        return task

    @staticmethod
    def _save_check(database, batch, decision):
        sources = {name: dict(record) for name, record in batch["sources"].items()}
        blobs = {}
        direct = set()

        def reference(value, *, member=False):
            body = json_text(value)
            key = digest(body)
            blobs[key] = body
            if not member:
                direct.add(key)
            return key

        for record in sources.values():
            if "snapshot" in record:
                record["snapshot_ref"] = reference(record.pop("snapshot"))
        inputs = {**batch, "sources": sources}
        outputs = {"reasons": decision.reasons, "notices": decision.notices, "tasks": decision.tasks}
        members = [(event["source"], reference(event, member=True)) for event in inputs.pop("events")]
        event_set = inputs["events_ref"] = reference(members)
        if "wakeups" in inputs:
            inputs["wakeups_ref"] = reference(inputs.pop("wakeups"))
        for record in (inputs, outputs):
            record["task_refs"] = [reference(task) for task in record.pop("tasks").values()]
        inputs["consumed_ref"] = reference(inputs.pop("consumed"))
        database.executemany("INSERT OR IGNORE INTO snapshots VALUES (?,?)", blobs.items())
        if members and database.execute("SELECT 1 FROM event_set_members WHERE event_set=? LIMIT 1",
                                        (event_set,)).fetchone() is None:
            database.executemany("INSERT INTO event_set_members VALUES (?,?)",
                                 ((event_set, key) for key in {key for _, key in members}))
        row = database.execute(
            "INSERT INTO checks (input,decision) VALUES (?,?)",
            (json_text(inputs), json_text(outputs)),
        )
        database.executemany("INSERT INTO check_snapshots VALUES (?,?)",
                             ((row.lastrowid, key) for key in direct))
        return Store._prune_history(database)

    @staticmethod
    def _prune_history(database):
        def trim(through):
            database.execute("DELETE FROM checks WHERE seq<=?", through)
            database.execute("DELETE FROM check_snapshots WHERE check_seq<=?", through)
            database.execute("DELETE FROM event_set_members WHERE event_set NOT IN "
                             "(SELECT snapshot FROM check_snapshots)")
            database.execute("DELETE FROM snapshots WHERE id NOT IN (SELECT snapshot FROM check_snapshots) "
                             "AND id NOT IN (SELECT event FROM event_set_members)")

        trimmed = False
        old = database.execute(
            "SELECT seq FROM checks ORDER BY seq DESC LIMIT 1 OFFSET ?", (max(1, HISTORY_LIMIT),),
        ).fetchone()
        if old:
            trim(old)
            trimmed = True
        while True:
            count, size = database.execute(
                "SELECT count(*),coalesce(sum(length(cast(input AS blob))"
                "+length(cast(decision AS blob))),0) FROM checks",
            ).fetchone()
            blobs_size = database.execute("SELECT coalesce(sum(length(cast(body AS blob))),0) FROM snapshots").fetchone()[0]
            direct_refs = database.execute("SELECT count(*) FROM check_snapshots").fetchone()[0]
            member_refs = database.execute("SELECT count(*) FROM event_set_members").fetchone()[0]
            # Each direct link stores an 8-byte check identifier and a 64-byte digest.
            if count <= 1 or size + blobs_size + 72 * direct_refs + 128 * member_refs <= HISTORY_BYTES:
                return trimmed
            old = database.execute(
                "SELECT seq FROM checks ORDER BY seq LIMIT 1 OFFSET ?", (count // 8,),
            ).fetchone()
            trim(old)
            trimmed = True

    def notices(self, role, *, unwritten=True, peer=False):
        if not self.path.is_file():
            return []
        with self.connect(readonly=True) as database:
            if peer:
                tables = {name for (name,) in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"sources", "events", "tasks", "notices", "checks"}.issubset(tables):
                    return []
            sql = "SELECT record FROM notices WHERE target=?"
            if unwritten:
                sql += " AND written=0"
            return [json.loads(row) for (row,) in database.execute(sql + " ORDER BY seq", (role,))]

    def import_notices(self, notices):
        with self.connect() as database:
            database.executemany(
                "INSERT INTO notices (id,target,record) VALUES (?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET record=excluded.record "
                "WHERE notices.written=0 AND notices.record<>excluded.record",
                ((notice["id"], notice["target"], json_text(notice)) for notice in notices),
            )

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
            history = list(self._read_history(database, query))
            if history and not latest:
                self._mark_event_gaps(database, history)
        return history

    @staticmethod
    def _mark_event_gaps(database, history):
        available = {(event["source"], event["id"]) for inputs, _ in history for event in inputs["events"]}
        # The oldest retained check provides the starting state. Previously
        # retired events are outside the comparison unless that check refers to them.
        ledger = database.execute("SELECT seq,source,id FROM events WHERE seq>? AND seq<=? ORDER BY seq",
                                  (history[0][0]["event_seq"], history[-1][0]["event_seq"]))
        missing = ((seq, source) for seq, source, ident in ledger if (source, ident) not in available)
        entry = next(missing, None)
        for inputs, _ in history:
            sources = set(inputs.get("missing_event_sources", ()))
            while entry is not None and entry[0] <= inputs["event_seq"]:
                sources.add(entry[1])
                entry = next(missing, None)
            if sources:
                inputs["missing_event_sources"] = sorted(sources)

    @staticmethod
    def _read_history(database, query):
        snapshots = {}

        def resolve(key, *, optional=False):
            if key not in snapshots:
                row = database.execute("SELECT body FROM snapshots WHERE id=?", (key,)).fetchone()
                if row is None and optional:
                    return None
                snapshots[key] = json.loads(row[0])
            return snapshots[key]

        for inputs, outputs in database.execute(query):
            batch = json.loads(inputs)
            decision = json.loads(outputs)
            for source in batch["sources"].values():
                if "snapshot_ref" in source:
                    source["snapshot"] = resolve(source.pop("snapshot_ref"))
            if "wakeups_ref" in batch:
                batch["wakeups"] = resolve(batch.pop("wakeups_ref"))
            if "events_ref" in batch or "event_refs" in batch:
                refs = batch.pop("event_refs", None)
                if "events_ref" in batch:
                    refs = resolve(batch.pop("events_ref"), optional=True)
                    if refs is None:
                        batch["event_gap"] = True
                        refs = ()
                batch["events"] = []
                missing = set()
                for ref in refs:
                    source, key = (None, ref) if isinstance(ref, str) else ref
                    event = resolve(key, optional=True)
                    if event is not None:
                        batch["events"].append(event)
                    elif source is None:
                        batch["event_gap"] = True
                    else:
                        missing.add(source)
                if missing:
                    batch["missing_event_sources"] = sorted(missing)
                batch["consumed"] = resolve(batch.pop("consumed_ref"))
            for record in (batch, decision):
                if "task_refs" in record:
                    tasks = [resolve(key) for key in record.pop("task_refs")]
                    record["tasks"] = {task["id"]: task for task in tasks}
            yield batch, decision
