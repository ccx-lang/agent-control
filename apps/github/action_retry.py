"""Keep unfinished role commands identifiable across invocations."""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4


MAX_PENDING = 128
MARKER_LINE = re.compile(r"\n\n<!-- agent-control:action [a-f0-9]{32} -->")


def without_marker(body):
    return MARKER_LINE.sub("", body or "")


class Attempt:
    def __init__(self, path, entries, signature):
        self.path = path
        self.entries = entries
        self.key = sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
        self.resuming = self.key in entries
        self.record = entries.get(self.key) if self.resuming else {"id": uuid4().hex}

    @property
    def marker(self):
        return f"<!-- agent-control:action {self.record['id']} -->"

    def save(self, **fields):
        if self.key not in self.entries and len(self.entries) >= MAX_PENDING:
            del self.entries[next(iter(self.entries))]
        if self.entries.get(self.key) != {**self.record, **fields}:
            self.record.update(fields)
            self.entries[self.key] = self.record
            self._write()

    def restart(self):
        self.finish()
        self.resuming = False
        self.record = {"id": uuid4().hex}

    def finish(self):
        if self.key in self.entries:
            del self.entries[self.key]
            self._write()

    def _write(self):
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                prefix=f".{self.path.name}.", delete=False) as handle:
            temporary = Path(handle.name)
            try:
                json.dump(self.entries, handle)
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)


@contextmanager
def action_attempt(state, signature):
    path = state.with_suffix(".actions.json")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+b") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another command is running for this repository and role; retry after it exits") from None
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            entries = {}
        yield Attempt(path, entries, signature)
