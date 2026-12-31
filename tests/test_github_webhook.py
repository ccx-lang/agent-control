from contextlib import closing
import hashlib
import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import runpy
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch


APP = Path(__file__).resolve().parents[1] / ".github" / "agent-control"
REPO = "example/project"
SECRET = b"test-webhook-secret"


class WebhookTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.signal = self.root / "webhook.signal"
        self.signal.write_bytes(b"previous")
        self.secret = self.root / "webhook.secret"
        self.secret.write_bytes(SECRET + b"\n")
        self.webhook = runpy.run_path(str(APP / "webhook.py"))

    def start(self):
        server = self.webhook["WebhookServer"](REPO, 0, secret_file=self.secret, signal_file=self.signal)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.port = server.server_address[1]

    def signature(self, body):
        return "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()

    def post(self, body, signature, *, event="issues", length=None, path="/webhook"):
        headers = {"Host": "my-tunnel.example", "X-GitHub-Event": event, "Content-Type": "application/json"}
        if signature is not None:
            headers["X-Hub-Signature-256"] = signature
        if length is not None:
            headers["Content-Length"] = str(length)
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=2)) as connection:
            connection.request("POST", path, body, headers)
            with connection.getresponse() as response:
                response.read()
                return response.status

    def test_signed_delivery_updates_one_signal_on_each_delivery(self):
        self.start()
        body = json.dumps({"repository": {"full_name": REPO}}).encode()
        previous = self.signal.read_bytes()
        for _ in range(2):
            self.assertEqual(self.post(body, self.signature(body)), 204)
            current = self.signal.read_bytes()
            self.assertNotEqual(current, previous)
            previous = current
        self.assertEqual(set(self.root.iterdir()), {self.signal, self.secret})

    def test_invalid_signatures_and_changed_raw_body_leave_signal_unchanged(self):
        self.start()
        body = json.dumps({"repository": {"full_name": REPO}}).encode()
        for received, signature in ((body, None), (body, self.signature(b"wrong")),
                                    (body + b" ", self.signature(body)), (b"{", self.signature(body))):
            with self.subTest(received=received, signature=signature is not None):
                self.assertEqual(self.post(received, signature), 401)
                self.assertEqual(self.signal.read_bytes(), b"previous")

    def test_ping_other_repositories_and_other_paths_leave_signal_unchanged(self):
        self.start()
        body = json.dumps({"repository": {"full_name": REPO}}).encode()
        other = json.dumps({"repository": {"full_name": "example/other"}}).encode()
        self.assertEqual(self.post(body, self.signature(body), event="ping"), 204)
        self.assertEqual(self.post(other, self.signature(other)), 204)
        self.assertEqual(self.post(body, self.signature(body), path="/other"), 404)
        self.assertEqual(self.signal.read_bytes(), b"previous")

    def test_oversized_request_is_rejected_without_reading_its_body(self):
        self.start()
        self.assertEqual(self.post(b"", self.signature(b""), length=self.webhook["MAX_BODY_BYTES"] + 1), 413)
        self.assertEqual(self.signal.read_bytes(), b"previous")

    def test_incomplete_read_ends_within_the_request_deadline(self):
        handler = self.webhook["WebhookHandler"]
        with patch.dict(handler.handle.__globals__, {"READ_TIMEOUT": 0.1}):
            self.start()
            with socket.create_connection(("127.0.0.1", self.port), timeout=2) as connection:
                connection.sendall(b"POST /webhook HTTP/1.0\r\nContent-Length: 8\r\n\r\nx")
                self.assertEqual(connection.recv(1024), b"")
        self.assertEqual(self.signal.read_bytes(), b"previous")

    def test_server_refuses_missing_or_empty_secret_file(self):
        self.secret.unlink()
        create = self.webhook["WebhookServer"]
        with self.assertRaisesRegex(RuntimeError, "webhook secret"):
            create(REPO, 0, secret_file=self.secret, signal_file=self.signal)
        self.secret.write_bytes(b"\n")
        with self.assertRaisesRegex(RuntimeError, "webhook secret"):
            create(REPO, 0, secret_file=self.secret, signal_file=self.signal)


class Clock:
    def __init__(self):
        self.now = 0
        self.after_sleep = lambda: None

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.after_sleep()


class QueryWakeupTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.signal = Path(directory.name) / "webhook.signal"
        self.clock = Clock()
        self.starts = []
        self.on_query = lambda: None

        with patch.dict(os.environ, {"AGENT_CONTROL_ROLE": "implementer"}), \
                patch.object(sys, "path", [str(APP), *sys.path]), patch.dict(sys.modules):
            os.environ.pop("AGENT_CONTROL_REPO", None)
            sys.modules.pop("github_app", None)
            config = runpy.run_path(str(APP / "control.py"))
        self.collect = config["collect"]
        patcher = patch.dict(self.collect.__globals__, {"time": self.clock, "SIGNAL_FILE": self.signal,
                                                       "github": self.github})
        patcher.start()
        self.addCleanup(patcher.stop)

    def github(self, path):
        if "/issues?state=open" in path:
            self.starts.append(self.clock.now)
            self.on_query()
        return []

    def test_first_query_is_immediate_and_missing_webhook_falls_back_to_60_seconds(self):
        self.collect(None, 0)
        self.collect(None, 0)
        self.assertEqual(self.starts, [0, 60])

    def test_query_starts_when_waiting_overshoots_the_deadline(self):
        advance = self.clock.sleep

        def oversleep(seconds):
            self.assertGreater(seconds, 0)
            advance(seconds + 0.01)

        self.clock.sleep = oversleep
        self.collect(None, 0)
        self.collect(None, 0)
        self.assertEqual(len(self.starts), 2)
        self.assertEqual(self.starts[0], 0)
        self.assertGreater(self.starts[1], 60)
        self.assertLess(self.starts[1], 60.02)

    def test_signal_wakes_waiting_query_and_debounces_a_burst(self):
        self.collect(None, 0)

        def signal_during_wait():
            self.signal.write_bytes(str(self.clock.now).encode())

        self.clock.after_sleep = signal_during_wait
        self.collect(None, 0)
        self.assertGreaterEqual(self.starts[1], 0.5)
        self.assertLess(self.starts[1], 3)

        self.clock.after_sleep = lambda: None
        self.collect(None, 0)
        self.assertAlmostEqual(self.starts[2] - self.starts[1], 60)

    def test_delivery_during_query_causes_another_query(self):
        self.on_query = lambda: self.signal.write_bytes(b"arrived during query")
        self.collect(None, 0)
        self.on_query = lambda: None
        self.collect(None, 0)
        self.assertEqual(self.starts[0], 0)
        self.assertLess(self.starts[1], 3)

    def test_failed_query_with_an_existing_signal_does_not_retry_without_delay(self):
        self.signal.write_bytes(b"present before the first query")

        def fail():
            raise RuntimeError("GitHub query failed")

        self.on_query = fail
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "GitHub query failed"):
                self.collect(None, 0)
        self.assertEqual(self.starts, [0, 60])
