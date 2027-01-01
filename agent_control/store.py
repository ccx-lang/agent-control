"""Durable inputs and transactional task and notification updates."""

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import uuid

from .api import Event, MISSING, json_text, timestamp


HISTORY_LIMIT = 1000
HISTORY_BYTES = 50 * 1024 * 1024
EVENT_BACKLOG_LIMIT = 10_000
EVENT_BACKLOG_BYTES = 32 * 1024 * 1024
ALERT_RETRY_SECONDS = 60
BUSY_TIMEOUT = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (name TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, source TEXT NOT NULL, id TEXT NOT NULL,
    body TEXT NOT NULL, received REAL NOT NULL, fingerprint TEXT,
    discard_seq INTEGER NOT NULL DEFAULT 0, UNIQUE(source, id)
);
CREATE INDEX IF NOT EXISTS live_events ON events(seq) WHERE body <> '';
CREATE INDEX IF NOT EXISTS live_events_by_source ON events(source) WHERE body <> '';
CREATE TABLE IF NOT EXISTS wakeups (source TEXT PRIMARY KEY, id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS consumed (
    step TEXT NOT NULL, source TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(step, source, id)
);
CREATE INDEX IF NOT EXISTS consumed_events ON consumed(source, id);
CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deployment_update (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    running TEXT, task TEXT, revision TEXT, record TEXT,
    written INTEGER NOT NULL DEFAULT 0, ready INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cancellations (task TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS event_reads (step TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS discards (seq INTEGER PRIMARY KEY, source TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alert_state (
    problem TEXT NOT NULL, subject TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY(problem, subject)
);
CREATE TABLE IF NOT EXISTS alert_delivery (
    seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, problem TEXT NOT NULL, subject TEXT NOT NULL,
    body TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0, error TEXT
);
CREATE INDEX IF NOT EXISTS alert_delivery_subject ON alert_delivery(problem, subject, seq);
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
        record["last_success_at"] = now
        record.pop("failure_since", None)
        if result.snapshot is not MISSING:
            record.update(snapshot=result.snapshot, observed_at=now)
        if result.cursor is not MISSING:
            record["cursor"] = result.cursor
    else:
        health = source_health(previous)
        since = health["failure_since"]
        record.update(last_success_at=health["last_success_at"], failure_since=now if since is None else since)
    return record


def source_health(record):
    error = record.get("error")
    checked = record.get("checked_at")
    legacy_success = checked if error is None else record.get("observed_at")
    return {"last_success_at": record.get("last_success_at", legacy_success),
            "failure_since": record.get("failure_since", checked) if error is not None else None,
            "error": error}


def digest(body):
    return hashlib.sha256(body.encode()).hexdigest()


def event_fingerprint(event):
    return digest(json_text({key: event[key] for key in ("version", "type", "data")}))


class ConflictingEvent(ValueError):
    pass


class EventBacklogFull(RuntimeError):
    pass


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.lock_path = self.path.with_suffix(".lock")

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
            if "discard_seq" not in columns:
                database.execute("ALTER TABLE events ADD COLUMN discard_seq INTEGER NOT NULL DEFAULT 0")
            self._migrate_backlog(database)

    @classmethod
    def _migrate_backlog(cls, database):
        tables = {name for (name,) in database.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('deferred_batches','backlog_alerts')",
        )}
        if not tables:
            return
        conflicts = {}
        if "deferred_batches" in tables:
            for source, body in database.execute("SELECT source,body FROM deferred_batches"):
                batch = json.loads(body)
                if "cursor" in batch:
                    continue
                row = database.execute("SELECT record FROM sources WHERE name=?", (source,)).fetchone()
                received = json.loads(row[0]).get("checked_at", timestamp()) if row else timestamp()
                for item in batch["events"]:
                    try:
                        cls._insert_event(database, Event.parse(item), received)
                    except ConflictingEvent as error:
                        conflicts.setdefault(source, []).append(str(error))
            database.execute("DROP TABLE deferred_batches")
        database.execute("DROP TABLE IF EXISTS backlog_alerts")
        database.execute("DELETE FROM notices WHERE id LIKE 'backlog:%'")
        for source, raw in database.execute("SELECT name,record FROM sources").fetchall():
            record = json.loads(raw)
            if "backlog_status" in record or "backlog_error" in record or source in conflicts:
                record.pop("backlog_status", None)
                record.pop("backlog_error", None)
                record["available"] = record.get("error") is None
                if source in conflicts:
                    record["conflicts"] = conflicts[source]
                database.execute("UPDATE sources SET record=? WHERE name=?", (json_text(record), source))

    def listener_status(self):
        status = {"state": str(self.path), "running": False, "pid": None}
        sources = self.query_health()
        if sources:
            status["sources"] = sources
        try:
            owner = self.lock_path.open()
        except FileNotFoundError:
            return status
        with owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pid = owner.read().strip()
                status.update(running=True, pid=int(pid) if pid.isdecimal() else None)
        return status

    def query_health(self):
        if not self.path.is_file():
            return {}
        with self.connect(readonly=True) as database:
            if not database.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'"
            ).fetchone():
                return {}
            return {name: source_health(json.loads(record))
                    for name, record in database.execute("SELECT name, record FROM sources")}

    @contextmanager
    def claim(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+") as owner:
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

    def deployment_update(self):
        if not self.path.is_file():
            return None, None, False, False
        with self.connect(readonly=True) as database:
            if not database.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deployment_update'"
            ).fetchone():
                return None, None, False, False
            row = database.execute("SELECT running, record, written, ready FROM deployment_update").fetchone()
        if row is None:
            return None, None, False, False
        running, record, written, ready = row
        return (json.loads(running) if running else None, json.loads(record) if record else None,
                bool(written), bool(ready))

    def running_deployment(self, record, *, completed=None):
        with self.connect() as database:
            database.execute(
                "INSERT INTO deployment_update (singleton, running) VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET running=excluded.running",
                (json_text(record),),
            )
            if completed is not None:
                task, written = completed
                database.execute("UPDATE deployment_update SET task=?,revision=NULL,record=?,written=?,ready=0",
                                 (task["id"], json_text(task), written))
                return
            row = database.execute("SELECT revision,record FROM deployment_update WHERE revision IS NOT NULL").fetchone()
            if row is None:
                return
            revision, contents = row
            completed = json.loads(contents)
            update = completed["data"]
            # A later documentation release can run the program from the original update notice.
            installed_for_update = (update.get("action") == "program" and update.get("current") != record["commit"]
                                    and update.get("branch") == record["branch"]
                                    and update.get("runtime_url") == record["runtime_url"]
                                    and update.get("runtime_commit") == record["runtime_commit"])
            if revision != record["commit"] and not installed_for_update:
                return
            completed["state"] = "done"
            completed["configuration"] = record["configuration"]
            update.pop("error", None)
            update.pop("retry_at", None)
            database.execute("UPDATE deployment_update SET revision=NULL,record=?,written=1,ready=0",
                             (json_text(completed),))

    def save_deployment_update(self, task):
        with self.connect() as database:
            database.execute(
                "INSERT INTO deployment_update (singleton,task,revision,record) VALUES (1,?,?,?) "
                "ON CONFLICT(singleton) DO UPDATE SET task=excluded.task,revision=excluded.revision,record=excluded.record,"
                "written=(task=excluded.task AND written),ready=(task=excluded.task AND ready)",
                (task["id"], task["data"]["commit"], json_text(task)),
            )

    def mark_deployment_update(self, task, *, ready=False):
        with self.connect() as database:
            if ready:
                result = database.execute("UPDATE deployment_update SET ready=1 WHERE task=? AND revision IS NOT NULL",
                                          (task,))
            else:
                result = database.execute("UPDATE deployment_update SET written=1 WHERE task=?", (task,))
            return result.rowcount == 1

    def cancel_deployment_update(self, task):
        cancelled = {**task, "state": "cancelled", "detail": "publication no longer targets this version"}
        with self.connect() as database:
            database.execute("UPDATE deployment_update SET revision=NULL,record=?,written=1,ready=0 WHERE task=?",
                             (json_text(cancelled), task["id"]))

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
    def _event_usage(database, source):
        return database.execute(
            "SELECT count(*), coalesce(sum(length(cast(body AS blob))),0) "
            "FROM events WHERE source=? AND body <> ''", (source,),
        ).fetchone()

    @classmethod
    def _check_event_capacity(cls, database, source):
        count, size = cls._event_usage(database, source)
        if count > EVENT_BACKLOG_LIMIT or size > EVENT_BACKLOG_BYTES:
            raise EventBacklogFull("event backlog is full; retry after pending events are released")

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
        conflicts = []
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            row = database.execute("SELECT record FROM sources WHERE name=?", (source,)).fetchone()
            previous = json.loads(row[0]) if row else {}
            record = source_record(previous, result, now, error)
            record.pop("conflicts", None)
            if error is None and result.events:
                if any(not isinstance(event, Event) or event.source != source for event in result.events):
                    raise ValueError(f"{source}: returned an event from another source")
                if result.coalesce:
                    if len(result.events) != 1:
                        raise ValueError(f"{source}: a coalesced result requires exactly one event")
                    self._save_wakeup(database, Event.parse(result.events[0].as_dict()))
                else:
                    for event in result.events:
                        try:
                            self._insert_event(database, event, now)
                        except ConflictingEvent as conflict:
                            conflicts.append(str(conflict))
            if conflicts:
                record["conflicts"] = conflicts
            database.execute(
                "INSERT INTO sources VALUES (?,?) ON CONFLICT(name) DO UPDATE SET record=excluded.record",
                (source, json_text(record)),
            )
        return conflicts

    def batch(self, controller, now):
        batch = {"now": now, "sources": {}, "events": [], "tasks": {}, "consumed": [],
                 "event_seq": 0, "cancel_seq": 0, "discard_seq": 0, "wakeups": {}}
        if self.path.is_file():
            with self.connect(readonly=True) as database:
                database.execute("BEGIN")
                batch["sources"] = {key: json.loads(row) for key, row in database.execute("SELECT * FROM sources")}
                batch["event_seq"] = database.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
                for (body,) in database.execute("SELECT body FROM events WHERE body <> '' ORDER BY seq"):
                    batch["events"].append(json.loads(body))
                batch["tasks"] = {key: json.loads(row) for key, row in database.execute("SELECT * FROM tasks")}
                batch["consumed"] = database.execute("SELECT step,source,id FROM consumed").fetchall()
                tables = {name for (name,) in database.execute(
                    "SELECT name FROM sqlite_master WHERE name IN ('wakeups','cancellations','discards')",
                )}
                if "cancellations" in tables:
                    batch["cancel_seq"] = self._cancel_seq(database)
                if "discards" in tables:
                    batch["discard_seq"] = self._discard_seq(database)
                if "wakeups" in tables:
                    batch["wakeups"] = {name: json.loads(body) for name, body in database.execute(
                        "SELECT source,body FROM wakeups WHERE NOT EXISTS "
                        "(SELECT 1 FROM events WHERE events.source=wakeups.source AND events.id=wakeups.id) "
                        "ORDER BY source",
                    )}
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

    def commit(self, role, batch, decision, recovery=(), *, alert_input=None):
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if (self._cancel_seq(database) != batch.get("cancel_seq", 0)
                    or self._discard_seq(database) != batch.get("discard_seq", 0)):
                return False
            database.executemany(
                "INSERT INTO tasks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                ((key, json_text(task)) for key, task in decision.tasks.items()
                 if task != batch["tasks"].get(key)),
            )
            self._save_reads(database, decision.read_sources, batch["event_seq"])
            database.executemany("INSERT OR IGNORE INTO consumed VALUES (?,?,?)", decision.consumed)
            for notice in [*decision.notices, *recovery]:
                self._save_notice(database, role, notice)
            trimmed = self._save_check(database, batch, decision)
            for source, ident in decision.retired:
                row = database.execute("SELECT body FROM events WHERE source=? AND id=?", (source, ident)).fetchone()
                if row and row[0]:
                    self._release_event(database, source, ident, row[0])
            if alert_input is not None:
                application, elapsed = alert_input
                self._observe_alerts(database, application, batch, decision, elapsed)
            if trimmed:
                database.execute("PRAGMA incremental_vacuum(65536)").fetchall()
        return True

    @staticmethod
    def _cancel_seq(database):
        return database.execute("SELECT coalesce(max(rowid),0) FROM cancellations").fetchone()[0]

    @staticmethod
    def _discard_seq(database):
        return database.execute("SELECT coalesce(max(seq),0) FROM discards").fetchone()[0]

    @staticmethod
    def _save_reads(database, read_sources, through):
        for step, sources in read_sources.items():
            if not sources:
                continue
            marks = ",".join("?" for _ in sources)
            seq, = database.execute(
                f"SELECT max(seq) FROM events WHERE seq<=? AND body<>'' AND source IN ({marks}) "
                "AND NOT EXISTS (SELECT 1 FROM consumed WHERE step=? AND source=events.source AND id=events.id)",
                (through, *sources, step),
            ).fetchone()
            if seq is not None:
                database.execute("INSERT INTO event_reads VALUES (?,?) ON CONFLICT(step) DO UPDATE "
                                 "SET seq=max(event_reads.seq,excluded.seq)", (step, seq))

    @staticmethod
    def _read_cutoffs(database, steps):
        reads = dict(database.execute("SELECT step,seq FROM event_reads"))
        cutoffs = {}
        for step in steps:
            seq = reads.get(step.id, 0)
            for source in step.needs:
                cutoffs[source] = min(seq, cutoffs.get(source, seq))
        return cutoffs

    @staticmethod
    def _release_event(database, source, ident, body, discard_seq=0):
        database.execute("UPDATE events SET body='', fingerprint=?, discard_seq=? WHERE source=? AND id=?",
                         (event_fingerprint(json.loads(body)), discard_seq, source, ident))
        database.execute("DELETE FROM consumed WHERE source=? AND id=?", (source, ident))

    def has_events(self, source):
        """Report whether any event of the source is stored, including released ones."""
        if not self.path.is_file():
            return False
        with self.connect(readonly=True) as database:
            return database.execute("SELECT 1 FROM events WHERE source=? LIMIT 1", (source,)).fetchone() is not None

    def discard(self, workflow, source, cutoff, reason, *, include_unseen=False):
        if not reason.strip():
            raise ValueError("a discard reason is required")
        if not self.path.is_file():
            return 0
        self.initialize()
        with self.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            query = "SELECT seq,id,body FROM events WHERE source=? AND received<? AND body<>''"
            args = [source, cutoff]
            if not include_unseen:
                query += " AND seq<=?"
                args.append(self._read_cutoffs(database, workflow.steps).get(source, 0))
            query += " AND seq>? ORDER BY seq LIMIT 128"
            last = count = 0
            while events := database.execute(query, (*args, last)).fetchall():
                if not count:
                    revision = database.execute("INSERT INTO discards (source,reason) VALUES (?,?)",
                                                (source, reason)).lastrowid
                for last, ident, body in events:
                    self._release_event(database, source, ident, body, revision)
                count += len(events)
            return count

    @classmethod
    def _observe_alerts(cls, database, application, batch, decision, elapsed):
        controller = application.controller
        now = batch["now"]
        states = {(problem, subject): json.loads(record) for problem, subject, record in
                  database.execute("SELECT problem,subject,record FROM alert_state")}
        cutoffs = cls._read_cutoffs(database, application.workflow.steps)
        usage = {}
        for source in controller.sources:
            count, unseen, size = database.execute(
                "SELECT count(*),coalesce(sum(seq>?),0),coalesce(sum(length(cast(body AS blob))),0) "
                "FROM events WHERE source=? AND body<>''", (cutoffs.get(source, 0), source),
            ).fetchone()
            usage[source] = unseen, count - unseen, size

        def update(problem, subject, failing, threshold, counts, error=None):
            key = problem, subject
            previous = states.get(key)
            if not failing and previous is None:
                return
            since = previous["since"] if previous else now
            unseen, unacknowledged, size = counts
            payload = {
                "status": "started" if failing else "resolved",
                "problem": problem, "step" if problem == "callback_failing" else "source": subject,
                "since": since, "unseen": unseen, "unacknowledged": unacknowledged,
                "bytes": size, "error": error,
            }
            active = previous is not None and "id" in previous
            duration = previous["elapsed"] + elapsed if previous else 0
            if (failing and not active and duration >= threshold) or (not failing and active):
                payload["id"] = uuid.uuid4().hex
                database.execute(
                    "INSERT INTO alert_delivery (id,problem,subject,body) VALUES (?,?,?,?)",
                    (payload["id"], *key, json_text(payload)),
                )
            elif active:
                payload["id"] = previous["id"]
            if failing:
                record = {**payload, "elapsed": duration}
                database.execute("INSERT INTO alert_state VALUES (?,?,?) ON CONFLICT(problem,subject) "
                                 "DO UPDATE SET record=excluded.record", (*key, json_text(record)))
            else:
                database.execute("DELETE FROM alert_state WHERE problem=? AND subject=?", key)

        for source, declaration in controller.sources.items():
            counts = usage[source]
            if declaration.collect is not None:
                error = batch["sources"][source].get("error")
                update("source_failing", source, error is not None, controller.source_failure_after, counts, error)
            previous = states.get(("backlog", source))
            factor = 0.5 if previous and "id" in previous else 1
            count = counts[0] + counts[1]
            update("backlog", source,
                   count >= factor * controller.backlog_events or counts[2] >= factor * controller.backlog_bytes,
                   0, counts)
        for step in application.workflow.steps:
            if step.id in decision.callback_errors:
                error = decision.callback_errors[step.id]
                counts = tuple(sum(usage[source][index] for source in step.needs) for index in range(3))
                update("callback_failing", step.id, error is not None, controller.callback_failure_after, counts, error)

    def next_alert(self, now):
        with self.connect(readonly=True) as database:
            row = database.execute(
                "SELECT body FROM alert_delivery AS pending WHERE retry_at<=? "
                "AND NOT EXISTS (SELECT 1 FROM alert_delivery AS earlier WHERE earlier.problem=pending.problem "
                "AND earlier.subject=pending.subject AND earlier.seq<pending.seq) ORDER BY seq LIMIT 1", (now,),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def finish_alert_time(self, application, batch, decision, now, elapsed):
        if elapsed > 0:
            with self.connect() as database:
                database.execute("BEGIN IMMEDIATE")
                self._observe_alerts(database, application, {**batch, "now": now}, decision, elapsed)

    def alert_attempt(self, ident, now, error=None):
        with self.connect() as database:
            if error is None:
                database.execute("DELETE FROM alert_delivery WHERE id=?", (ident,))
            else:
                database.execute("UPDATE alert_delivery SET error=?, retry_at=? WHERE id=?",
                                 (error, now + ALERT_RETRY_SECONDS, ident))

    def alerts(self):
        if not self.path.is_file():
            return {}
        with self.connect(readonly=True) as database:
            database.execute("BEGIN")
            if database.execute("SELECT 1 FROM sqlite_master WHERE name='alert_state'").fetchone() is None:
                return {}
            active = [json.loads(record) for (record,) in
                      database.execute("SELECT record FROM alert_state ORDER BY problem,subject")]
            pending = [{**json.loads(body), "retry_at": retry_at, "delivery_error": error}
                       for body, retry_at, error in
                       database.execute("SELECT body,retry_at,error FROM alert_delivery ORDER BY seq")]
        return {"active": active, "pending": pending} if active or pending else {}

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

    def latest_task_notice(self, ident):
        with self.connect(readonly=True) as database:
            row = database.execute("SELECT record FROM notices WHERE id GLOB ? ORDER BY seq DESC LIMIT 1",
                                   (f"{ident}:*",)).fetchone()
        return json.loads(row[0]) if row else None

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
                self._attach_discards(database, history)
                self._mark_event_gaps(database, history)
        return history

    def has_checks(self):
        with self.connect(readonly=True) as database:
            return database.execute("SELECT 1 FROM checks LIMIT 1").fetchone() is not None

    @staticmethod
    def _attach_discards(database, history):
        first = history[0][0].get("discard_seq", 0)
        last = history[-1][0].get("discard_seq", 0)
        if first == last:
            return
        rows = iter(database.execute(
            "SELECT discard_seq,source,id FROM events WHERE discard_seq>? AND discard_seq<=? ORDER BY discard_seq,seq",
            (first, last),
        ))
        entry = next(rows, None)
        for inputs, _ in history:
            while entry is not None and entry[0] <= inputs.get("discard_seq", 0):
                inputs.setdefault("discarded_events", []).append(entry[1:])
                entry = next(rows, None)

    @staticmethod
    def _mark_event_gaps(database, history):
        available = {(event["source"], event["id"]) for inputs, _ in history for event in inputs["events"]}
        # The oldest retained check provides the starting state. Previously
        # retired events are outside the comparison unless that check refers to them.
        discard = "discard_seq" if history[-1][0].get("discard_seq") else "0"
        ledger = database.execute(f"SELECT seq,source,id,{discard} FROM events WHERE seq>? AND seq<=? ORDER BY seq",
                                  (history[0][0]["event_seq"], history[-1][0]["event_seq"]))
        missing = ((seq, source, revision) for seq, source, ident, revision in ledger
                   if (source, ident) not in available)
        entry = next(missing, None)
        for inputs, _ in history:
            sources = set(inputs.get("missing_event_sources", ()))
            while entry is not None and entry[0] <= inputs["event_seq"]:
                if not entry[2] or entry[2] > inputs.get("discard_seq", 0):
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
