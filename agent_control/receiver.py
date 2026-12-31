"""Local HTTP transport for the same event protocol used by application adapters."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import sys
from threading import Thread

from .api import Event, json_text
from .store import ConflictingEvent, EventBacklogFull


MAX_EVENT_BYTES = 65536


def receive(controller, store, payload):
    event = Event.parse(payload)
    if event.source not in controller.sources:
        raise ValueError(f"unregistered source: {event.source}")
    if not controller.sources[event.source].accept_push:
        raise ValueError(f"source {event.source} does not accept pushed events")
    inserted = store.receive(event)
    return {"received": True, "duplicate": not inserted, "source": event.source, "id": event.id}


@contextmanager
def listen(port, controller, store):
    if port is None:
        yield
        return

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            if "Origin" in self.headers:
                self.reply(403, {"error": "Origin is not accepted"})
                return
            hosts = self.headers.get_all("Host", [])
            port = self.server.server_port
            allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if port == 80:
                allowed.update(("127.0.0.1", "localhost"))
            if len(hosts) != 1 or hosts[0].lower() not in allowed:
                self.reply(400, {"error": "Host must identify the local listener"})
                return
            if self.path != "/events":
                self.reply(404, {"error": "use POST /events"})
                return
            try:
                self.connection.settimeout(5)
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_EVENT_BYTES:
                    raise ValueError(f"event body must be between 1 and {MAX_EVENT_BYTES} bytes")
                result = receive(controller, store, json.loads(self.rfile.read(size)))
            except ConflictingEvent as error:
                self.reply(409, {"error": str(error)})
            except EventBacklogFull as error:
                self.reply(503, {"error": str(error)})
            except (ValueError, TimeoutError, OverflowError) as error:
                self.reply(400, {"error": str(error)})
            except sqlite3.Error:
                self.reply(503, {"error": "event store unavailable; retry"})
            else:
                self.reply(200 if result["duplicate"] else 201, result)

        def reply(self, status, payload):
            body = json_text(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        print(f"events: http://127.0.0.1:{server.server_port}/events", file=sys.stderr, flush=True)
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
