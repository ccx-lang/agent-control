from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event as StopEvent
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent_control import Controller, SourceResult
from agent_control.receiver import receive
from agent_control.runner import run
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow

from agent_control._apps.github.comment_events import (
    COMMENT_SOURCE,
    HANDOFF_MARKER,
    observe_comments,
    comment_candidates,
)


REPO = "example/project"
ORIGIN = f"https://api.github.com/repos/{REPO}"


def login(role):
    return f"example-{role}[bot]"


def at(seconds):
    return f"2026-01-01T12:00:{seconds:02}Z"


def moment(seconds):
    return datetime.fromisoformat(at(seconds).replace("Z", "+00:00")).timestamp()


def status(seconds, label, action="labeled"):
    return {"event": action, "created_at": at(seconds), "label": {"name": f"status:{label}"}}


def comment(identifier, seconds, author, *, inline=False, association="NONE", marked=False):
    kind = "pull" if inline else "issues"
    result = {
        "id": identifier, "created_at": at(seconds), "updated_at": at(seconds),
        "html_url": f"https://github.com/{REPO}/{kind}/1#unused",
        "user": {"login": author}, "author_association": association,
        "body": "External text must stay out of notifications" + ("\n" + HANDOFF_MARKER if marked else ""),
    }
    url = "pull_request_url" if inline else "issue_url"
    result[url] = f"{ORIGIN}/{'pulls' if inline else 'issues'}/1"
    return result


class CommentSourceTest(unittest.TestCase):
    def query(self, entries, timeline, calls):
        def read(path):
            calls.append(path)
            if path.startswith("issues/comments?"):
                return [entry for entry in entries if "issue_url" in entry]
            if path.startswith("pulls/comments?"):
                return [entry for entry in entries if "pull_request_url" in entry]
            if path == "issues/1/timeline?per_page=100":
                return timeline
            raise AssertionError(path)
        return read

    def test_poll_uses_saved_baseline_and_routes_each_comment_to_its_owner_and_lead(self):
        entries = [comment(1, 4, "old-contributor"), comment(2, 11, login("lead")),
                   comment(3, 12, login("implementer")), comment(4, 13, "maintainer", association="OWNER"),
                   comment(5, 14, login("lead"), marked=True),
                   comment(6, 15, "visitor", marked=True)]
        timeline = [status(6, "ready"), status(8, "ready", "unlabeled"), status(8, "in-progress")]
        expected = {"lead": [3, 4, 6], "implementer": [2, 4, 6], "reviewer": []}
        for role, identifiers in expected.items():
            with self.subTest(role=role):
                calls = []
                read = self.query(entries, timeline, calls)
                first = observe_comments(read, REPO, role, login, None, moment(5))
                self.assertEqual(first.events, ())
                self.assertEqual(calls, [])
                later = observe_comments(read, REPO, role, login, first.cursor, moment(20))
                self.assertEqual([event.data["comment"]["id"] for event in later.events], identifiers)
                self.assertTrue(all(event.source == COMMENT_SOURCE for event in later.events))
                self.assertFalse(any("External text" in str(event.data) for event in later.events))
                repeat = observe_comments(read, REPO, role, login, later.cursor, moment(25))
                self.assertFalse(repeat.events)
                self.assertEqual(calls.count("issues/1/timeline?per_page=100"), 1)

    def test_read_only_collaborators_remain_external(self):
        entries = [comment(7, 11, "reader", association="COLLABORATOR"),
                   comment(8, 12, "maintainer", association="MEMBER")]
        fallback = self.query(entries, [status(6, "in-progress")], [])

        def query(path):
            if path == "collaborators/reader/permission":
                return [{"permission": "read", "role_name": "read"}]
            if path == "collaborators/maintainer/permission":
                return [{"permission": "write", "role_name": "maintain"}]
            return fallback(path)

        cursor = observe_comments(query, REPO, "implementer", login, None, moment(5)).cursor
        result = observe_comments(query, REPO, "implementer", login, cursor, moment(20))
        self.assertEqual([event.data["comment"]["authority"] for event in result.events],
                         ["external", "maintainer"])

    def test_inline_comments_go_to_the_role_at_publication_time(self):
        entries = [comment(12, 10, "visitor", inline=True), comment(13, 18, login("reviewer"), inline=True)]
        timeline = [status(8, "review"), status(15, "review", "unlabeled"), status(15, "changes")]
        expected = {"lead": [12, 13], "implementer": [13], "reviewer": [12]}
        for role, identifiers in expected.items():
            with self.subTest(role=role):
                read = self.query(entries, timeline, [])
                baseline = observe_comments(read, REPO, role, login, None, moment(7)).cursor
                events = observe_comments(read, REPO, role, login, baseline, moment(20)).events
                self.assertEqual([event.data["comment"]["id"] for event in events], identifiers)
                for event in events:
                    self.assertEqual(event.data["kind"], "pull")
                    self.assertTrue(event.data["comment"]["url"].endswith(f"#discussion_r{event.data['comment']['id']}"))

    def test_a_collection_only_source_rejects_pushed_events(self):
        controller = Controller("implementer")
        controller.source(COMMENT_SOURCE, lambda cursor, now: SourceResult(), accept_push=False)
        store = Mock()
        with self.assertRaisesRegex(ValueError, "does not accept pushed events"):
            receive(controller, store, {"version": 1, "source": COMMENT_SOURCE, "id": "fixture",
                                        "type": "github.comment", "data": {}})
        store.receive.assert_not_called()

    def test_comment_candidate_acknowledges_only_its_event(self):
        read = self.query([comment(2, 11, login("lead"))], [status(6, "ready")], [])
        cursor = observe_comments(read, REPO, "implementer", login, None, moment(5)).cursor
        result = observe_comments(read, REPO, "implementer", login, cursor, moment(20))
        candidate, = comment_candidates(SimpleNamespace(events=result.events))
        self.assertEqual(candidate.consumes, ((COMMENT_SOURCE, "discussion:2"),))
        self.assertEqual(candidate.message["comment"]["authority"], "lead")

    def test_restart_delivers_stored_and_new_comments_once(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            workflow = directory / "workflow.md"
            workflow.write_text(
                "## Read comment\n- id: comment\n- needs: github-comments\n"
                "- condition: comment_candidates\n- on: github.comment\n- notify_only: true\n",
                encoding="utf-8",
            )
            rows = [comment(2, 11, login("lead"))]
            timeline = [status(6, "ready")]

            def collect(cursor, now):
                return observe_comments(self.query(rows, timeline, []), REPO, "implementer", login, cursor, now)

            controller = Controller("implementer")
            controller.source(COMMENT_SOURCE, collect, accept_push=False)
            controller.condition(comment_candidates)
            app = Application(directory, controller, parse_workflow(workflow, controller))
            state = directory / "role.sqlite3"
            initial = Store(state)
            initial.initialize()
            initial.collect(COMMENT_SOURCE, collect(None, moment(5)), moment(5))
            initial.collect(COMMENT_SOURCE, collect(initial.cursor(COMMENT_SOURCE), moment(15)), moment(15))

            def once(now):
                output = StringIO()
                with patch("agent_control.runner.timestamp", return_value=now):
                    code = run(app, Store(state), StopEvent(), once=True, timeout=1, interval=0.02, out=output)
                self.assertEqual(code, 0, output.getvalue())
                return [json.loads(line) for line in output.getvalue().splitlines()]

            received = once(moment(16))
            self.assertEqual([item["message"]["comment"]["id"] for item in received], [2])
            rows.append(comment(3, 18, "a-maintainer", association="OWNER"))
            received = once(moment(20))
            self.assertEqual([item["message"]["comment"]["id"] for item in received], [3])
