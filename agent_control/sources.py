import math
import os
import signal
import subprocess
import threading
import uuid

from .api import Event, SourceResult, positive_seconds, utc_text


def timer(source, every, *, retain_events=False):
    positive_seconds(every)

    def collect(cursor, now):
        slot = math.floor(now / every)
        if cursor is not None and slot <= cursor:
            return SourceResult()
        event = Event(source, str(slot), "timer", occurred_at=utc_text(slot * every))
        return SourceResult(events=(event,), cursor=slot, coalesce=not retain_events)

    return collect


class Command:
    def __init__(self, source, argv, cwd, timeout, emit_event, retain_events):
        if isinstance(argv, (str, bytes)) or not argv:
            raise ValueError("command requires an argument list")
        self.source = source
        self.argv = list(argv)
        self.cwd = cwd
        self.timeout = positive_seconds(timeout)
        self.emit_event = emit_event
        self.retain_events = retain_events
        self.lock = threading.Lock()
        self.closed = False
        self.process = None

    def __call__(self, cursor, now):
        with self.lock:
            if self.closed:
                raise RuntimeError("command source stopped")
            process = subprocess.Popen(
                self.argv, cwd=self.cwd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
            self.process = process
        try:
            try:
                out, err = process.communicate(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self._signal(process, signal.SIGKILL)
                process.communicate()
                raise RuntimeError(f"command timed out after {self.timeout}s") from None
        finally:
            with self.lock:
                self.process = None
        run = {
            "run_id": uuid.uuid4().hex, "started_at": utc_text(now), "exit_status": process.returncode,
        }
        snapshot = {**run, "stdout": out.decode(errors="replace"), "stderr": err.decode(errors="replace")}
        events = (Event(self.source, run["run_id"], "command.finished", run),) if self.emit_event else ()
        return SourceResult(snapshot=snapshot, events=events, coalesce=not self.retain_events)

    def close(self):
        with self.lock:
            self.closed = True
            if self.process is not None:
                self._signal(self.process, signal.SIGKILL)

    @staticmethod
    def _signal(process, signum):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass


def command(source, argv, *, cwd=None, timeout=120, emit_event=True, retain_events=False):
    return Command(source, argv, cwd, timeout, emit_event, retain_events)
