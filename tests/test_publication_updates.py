"""Run deployed roles against an application-owned publication source."""

from io import StringIO
import json
import fcntl
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from agent_control import Candidate, Controller
from agent_control.deployment import Deployment, PublishedUpdates
from agent_control.runner import run
from agent_control.store import Store
from agent_control.workflow import Application, Step, Workflow
from examples.scenarios.books_publication import BooksPublication


class VersionUpdatesTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.publisher = BooksPublication()
        fixture = (BooksPublication.url, BooksPublication.runtime)
        patcher = patch("agent_control.deployment.installed_source", return_value=fixture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def role(self, role):
        root = self.root / role
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(root / "data")}):
            deployment = Deployment("books", self.publisher.target)
        deployment.deploy(self.publisher)
        return deployment, Store(root / "state.sqlite3")

    def validate(self, path):
        if (path / "rules.md").read_bytes() == b"Broken":
            raise ValueError("rules.md cannot be loaded")

    def listen(self, deployment, store, out, stop, role, *, follow=False, business=False):
        while not stop.is_set():
            with deployment.use("1.0.0", role=role, pin=True) as record:
                controller = Controller(role)
                steps = ()
                if business:
                    controller.condition(self.business)
                    steps = (Step("work", "Read a book", "business", None, (), (), (), None, 0, 0, None, False,
                                  "", "@rules.md#Read a book"),)
                application = Application(Path(record["configuration"]), controller, Workflow(steps, {}),
                                          deployment=record)
                updates = PublishedUpdates(deployment, self.publisher, role, record, self.validate)
                run(application, store, stop, interval=0.05, out=out, recover=False, updates=updates)
            if not updates.reload or not follow:
                return
            if not updates.apply(updates.reload):
                raise AssertionError("published candidate did not activate")
            with deployment.use("1.0.0", role=role) as record:
                self.assertEqual((Path(record["configuration"]) / "rules.md").read_bytes(), self.publisher.rule)

    def test_two_roles_in_independent_data_directories_adopt_one_publication(self):
        listeners = {role: self.role(role) for role in ("reader", "editor")}
        stop = Event()
        started = {role: Event() for role in listeners}
        completed = {role: Event() for role in listeners}
        outputs = {role: StringIO() for role in listeners}
        for role, (_, store) in listeners.items():
            method = store.running_deployment

            def record_running(record, *, start=started[role], complete=completed[role], save=method, **options):
                save(record, **options)
                if record["commit"] == "2" * 40:
                    complete.set()
                else:
                    start.set()

            self.enter_patch(store, "running_deployment", record_running)
        threads = [Thread(target=self.listen, args=(*parts, outputs[role], stop, role), kwargs={"follow": True})
                   for role, parts in listeners.items()]
        for thread in threads:
            thread.start()
        try:
            for role, start in started.items():
                self.assertTrue(start.wait(5), role)
            self.publisher.rule = b"Second edition"
            self.publisher.current = "2" * 40
            for role, (_, store) in listeners.items():
                self.assertTrue(completed[role].wait(5), role)
                running, task, written, _ = store.deployment_update()
                self.assertEqual(running["commit"], "2" * 40)
                self.assertEqual(task["state"], "done")
                self.assertTrue(written)
                notice, = map(json.loads, outputs[role].getvalue().splitlines())
                self.assertEqual(notice["task"], task["id"])
                self.assertEqual(notice["message"]["files"], ["rules.md"])
        finally:
            stop.set()
            for thread in threads:
                thread.join(5)

    def enter_patch(self, instance, name, value):
        patcher = patch.object(instance, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_rejected_publication_survives_failed_query_and_restart_without_duplicate(self):
        deployment, store = self.role("reader")
        self.publisher.current, self.publisher.rule = "2" * 40, b"Broken"
        out = StringIO()
        notice_emitted = Event()
        self.enter_patch(store, "mark_deployment_update",
                         self.signal_delivery(store.mark_deployment_update, notice_emitted))
        stop = Event()
        thread = Thread(target=self.listen, args=(deployment, store, out, stop, "reader"))
        thread.start()
        try:
            self.assertTrue(notice_emitted.wait(5))
        finally:
            stop.set()
            thread.join(5)
        running, task, written, _ = store.deployment_update()
        self.assertTrue(written)
        self.assertEqual(task["data"]["action"], "invalid")
        self.assertIn("rules.md cannot be loaded", task["data"]["error"])
        self.assertEqual(running["commit"], "1" * 40)

        self.publisher.offline = True
        polled = Event()
        original = self.publisher.latest

        def latest(branch=None):
            polled.set()
            return original(branch)

        self.enter_patch(self.publisher, "latest", latest)
        stop = Event()
        thread = Thread(target=self.listen, args=(deployment, store, out, stop, "reader"))
        thread.start()
        try:
            self.assertTrue(polled.wait(5))
        finally:
            stop.set()
            thread.join(5)
        self.assertEqual(store.deployment_update()[1]["id"], task["id"])
        self.assertEqual(len(out.getvalue().splitlines()), 1)

    @staticmethod
    def business(_):
        return [Candidate("story")]

    def test_active_task_defers_update_and_explicit_safe_point_continues_after_restart(self):
        deployment, store = self.role("reader")
        out = StringIO()
        with deployment.use("1.0.0", role="reader", pin=True) as record:
            controller = Controller("reader")
            controller.condition(self.business)
            step = Step("work", "Read", "business", None, (), (), (), None, 0, 0, None, False, "", "@rules.md#Read")
            app = Application(Path(record["configuration"]), controller, Workflow((step,), {}), deployment=record)
            self.assertEqual(run(app, store, Event(), once=True, timeout=1, out=out), 0)
        task, = store.tasks()
        self.assertEqual(task["state"], "active")
        self.publisher.current, self.publisher.rule = "2" * 40, b"Second edition"
        signalled = Event()
        self.enter_patch(store, "mark_deployment_update", self.signal_delivery(store.mark_deployment_update, signalled))
        stop = Event()
        out = StringIO()
        thread = Thread(target=self.listen, args=(deployment, store, out, stop, "reader"),
                        kwargs={"follow": True, "business": True})
        thread.start()
        try:
            self.assertTrue(signalled.wait(5))
        finally:
            stop.set()
            thread.join(5)
        self.assertEqual(deployment.role_status("reader")["commit"], "1" * 40)
        self.assertTrue(store.mark_deployment_update(store.deployment_update()[1]["id"], ready=True))
        completed = Event()
        save = store.running_deployment

        def record_running(record, **options):
            save(record, **options)
            if record["commit"] == "2" * 40:
                completed.set()

        self.enter_patch(store, "running_deployment", record_running)
        stop = Event()
        thread = Thread(target=self.listen, args=(deployment, store, out, stop, "reader"),
                        kwargs={"follow": True, "business": True})
        thread.start()
        try:
            self.assertTrue(completed.wait(5))
        finally:
            stop.set()
            thread.join(5)
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertEqual(store.tasks()[0]["id"], task["id"])

    def test_different_runtime_is_reported_while_the_old_publication_remains_active(self):
        deployment, store = self.role("reader")
        self.publisher.current, self.publisher.runtime = "2" * 40, "b" * 40
        out = StringIO()
        with deployment.use("1.0.0", role="reader", pin=True) as record:
            app = Application(Path(record["configuration"]), Controller("reader"), Workflow((), {}), deployment=record)
            updates = PublishedUpdates(deployment, self.publisher, "reader", record, self.validate)
            self.assertEqual(run(app, store, Event(), once=True, timeout=2, out=out, updates=updates), 0)
        notice = json.loads(out.getvalue())
        self.assertEqual(notice["message"]["runtime_commit"], "b" * 40)
        self.assertEqual(notice["message"]["action"], "program")
        self.assertFalse(updates.reload)
        task = store.deployment_update()[1]
        self.assertIn("uv tool install --reinstall git+" + BooksPublication.url + "@" + "b" * 40, task["data"]["install"])
        self.assertEqual(deployment.role_status("reader")["commit"], "1" * 40)

    def test_managed_releases_reclaim_capacity_and_respect_live_install_lease(self):
        deployment, _ = self.role("reader")
        in_flight = deployment.root / "runtime-inflight"
        in_flight.mkdir()
        with (in_flight / ".lease").open("w") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for sequence in range(2, 13):
                self.publisher.current = f"{sequence:040x}"
                self.publisher.runtime = f"{sequence + 100:040x}"
                with deployment.prepare(self.publisher, "published") as (stage, record, _):
                    launcher = deployment.root / f"runtime-version{sequence}" / "bin/agent-control"
                    launcher.parent.mkdir(parents=True)
                    launcher.touch()
                    record["launcher"] = launcher.relative_to(deployment.root).as_posix()
                    (stage / ".deployment.json").write_text(json.dumps(record))
                    deployed = deployment.apply(stage, record, "reader")
                    self.assertEqual(deployment.launcher(deployed), launcher)
                    self.assertTrue(in_flight.exists())
            self.assertLessEqual(len(list(deployment.root.glob("runtime-*"))), 3)
        with deployment.changing():
            deployment.prune_tools()
        self.assertFalse(in_flight.exists())

    def test_completed_update_clears_the_last_install_failure(self):
        deployment, store = self.role("reader")
        self.publisher.current, self.publisher.rule = "2" * 40, b"Second edition"
        with store.claim():
            store.save_deployment_update({
                "id": "same-update", "kind": "deployment_update", "state": "active",
                "data": {"branch": "published", "commit": self.publisher.current, "action": "configuration",
                         "error": "previous installation failed", "retry_at": 0, "files": ["rules.md"]},
            })
            store.mark_deployment_update("same-update")
        complete, stop = Event(), Event()
        save = store.running_deployment

        def record_running(record, **options):
            save(record, **options)
            if record["commit"] == self.publisher.current:
                complete.set()

        self.enter_patch(store, "running_deployment", record_running)
        thread = Thread(target=self.listen, args=(deployment, store, StringIO(), stop, "reader"),
                        kwargs={"follow": True})
        thread.start()
        try:
            self.assertTrue(complete.wait(5))
        finally:
            stop.set()
            thread.join(5)
        _, task, written, _ = store.deployment_update()
        self.assertEqual((task["id"], task["state"], written), ("same-update", "done", True))
        self.assertNotIn("error", task["data"])
        self.assertNotIn("retry_at", task["data"])

    @staticmethod
    def signal_delivery(mark, done):
        def wrapped(*args, **kwargs):
            marked = mark(*args, **kwargs)
            done.set()
            return marked

        return wrapped
