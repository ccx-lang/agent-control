from datetime import datetime, timezone
from email.utils import formatdate
from io import StringIO
import json
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Event as StopEvent
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from agent_control import Controller, SourceResult
from agent_control.receiver import receive
from agent_control.runner import run
from agent_control.store import Store
from agent_control.workflow import Application, parse_workflow

from agent_control._apps.github import github_app
from agent_control._apps.github.comment_events import (
    COMMENT_SOURCE,
    HANDOFF_MARKER,
    iso,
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
    def query(self, entries, timeline, calls, *, updated_pulls=(), review_comments=None, permissions=None,
              pull_author=None):
        def read(path):
            calls.append(path)
            endpoint, _, options = path.partition("?")
            if endpoint in ("issues/comments", "pulls/comments", "issues"):
                since = parse_qs(options)["since"][0]
                if endpoint == "issues":
                    return [entry for entry in updated_pulls if entry["updated_at"] > since]
                field = "issue_url" if endpoint == "issues/comments" else "pull_request_url"
                return [entry for entry in entries if field in entry and entry["updated_at"] > since]
            if endpoint.startswith("collaborators/") and endpoint.endswith("/permission"):
                account = endpoint.split("/")[1]
                return (permissions or {}).get(account, [{"permission": "read", "role_name": "read"}])
            if endpoint.startswith("pulls/1/reviews/") and endpoint.endswith("/comments"):
                return (review_comments or {}).get(int(endpoint.split("/")[3]), [])
            if endpoint == "pulls/1":
                return [{"user": {"login": pull_author or login("implementer")}}]
            if path == "issues/1/timeline?per_page=100":
                return timeline
            raise AssertionError(path)
        return read

    def test_returned_pull_comments_follow_the_pr_author_during_changes_and_hold(self):
        entries = [comment(11, 9, "visitor", inline=True), comment(12, 15, "visitor", inline=True)]
        timeline = [status(6, "changes"), status(12, "changes", "unlabeled"), status(12, "blocked")]
        for owner in ("lead", "implementer"):
            for role in ("lead", "implementer", "reviewer"):
                with self.subTest(owner=owner, role=role):
                    read = self.query(entries, timeline, [], pull_author=login(owner))
                    cursor = observe_comments(read, REPO, role, login, None, moment(5)).cursor
                    result = observe_comments(read, REPO, role, login, cursor, moment(20))
                    expected = ["inline:11", "inline:12"] if role in {"lead", owner} else []
                    self.assertEqual([event.id for event in result.events], expected)

    def test_implementer_can_ask_for_an_answer_before_claiming_an_issue(self):
        request = comment(91, 10, login("implementer"))
        request["body"] = "Waiting for the lead to confirm the acceptance criteria."
        timeline = [status(6, "ready")]
        for role, expected in (("lead", ["discussion:91"]), ("implementer", []), ("reviewer", [])):
            with self.subTest(role=role):
                read = self.query([request], timeline, [])
                baseline = observe_comments(read, REPO, role, login, None, moment(5)).cursor
                result = observe_comments(read, REPO, role, login, baseline, moment(20))
                self.assertEqual([event.id for event in result.events], expected)
                for event in result.events:
                    self.assertEqual(event.data["comment"]["authority"], "implementer")
                    self.assertNotIn(request["body"], str(event.data))

    def test_unlabeled_issues_route_to_lead_before_dispatch(self):
        entries = [comment(1, 9, "maintainer", association="OWNER")]
        for role, expected in (("lead", [1]), ("implementer", []), ("reviewer", [])):
            with self.subTest(role=role):
                read = self.query(entries, [], [])
                cursor = observe_comments(read, REPO, role, login, None, moment(5)).cursor
                events = observe_comments(read, REPO, role, login, cursor, moment(12)).events
                self.assertEqual([event.data["comment"]["id"] for event in events], expected)

    def test_since_uses_committed_restart_position_and_overlaps(self):
        calls = []
        timeline = [status(6, "ready")]
        read = self.query([comment(1, 14, "maintainer", association="OWNER")], timeline, calls)
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "role.sqlite3")
            store.initialize()
            baseline = observe_comments(read, REPO, "implementer", login, None, moment(5))
            store.collect(COMMENT_SOURCE, baseline, moment(5))
            old = observe_comments(read, REPO, "implementer", login, store.cursor(COMMENT_SOURCE), moment(14))
            store.collect(COMMENT_SOURCE, old, moment(14))
            self.assertIn("since=2026-01-01T12%3A00%3A04Z", calls[0])
            calls.clear()

            # An API response delayed past the last check is still inside its overlap.
            delayed = comment(2, 15, "maintainer", association="OWNER")
            delayed["updated_at"] = iso(moment(14) + 200)
            before = Store(store.path)
            cursor = before.cursor(COMMENT_SOURCE)
            future = cursor["checked"] + 220
            before.collect(COMMENT_SOURCE, SourceResult(cursor={**cursor, "checked": future}), future)
            read = self.query([delayed], timeline, calls)
            outcome = observe_comments(read, REPO, "implementer", login,
                                       Store(store.path).cursor(COMMENT_SOURCE), future + 600)
            params = parse_qs(calls[0].partition("?")[2])
            self.assertEqual(params["since"], [iso(future - 180)])
            self.assertEqual([event.id for event in outcome.events], ["discussion:2"])

    def test_draft_inline_comment_follows_submission_owner(self):
        draft = comment(3, 8, "visitor", inline=True)
        draft["pull_request_review_id"] = 42
        timeline = [status(6, "changes"), status(14, "changes", "unlabeled"), status(14, "review"),
                    {"event": "reviewed", "id": 42, "submitted_at": at(18)}]
        for role, expected in (("lead", [3]), ("implementer", []), ("reviewer", [3])):
            with self.subTest(role=role):
                read = self.query([draft], timeline, [])
                cursor = observe_comments(read, REPO, role, login, None, moment(5)).cursor
                events = observe_comments(read, REPO, role, login, cursor, moment(20)).events
                self.assertEqual([event.data["comment"]["id"] for event in events], expected)
                self.assertTrue(all(event.occurred_at == at(18) for event in events))

    def test_prebaseline_draft_is_read_when_its_review_is_submitted(self):
        draft = comment(3, 3, "visitor", inline=True)
        draft["pull_request_review_id"] = 42
        timeline = [status(2, "changes"), status(14, "changes", "unlabeled"), status(14, "review"),
                    {"event": "reviewed", "id": 42, "submitted_at": at(18), "state": "commented", "body": ""}]
        calls = []
        review_comments = "pulls/1/reviews/42/comments?per_page=100"
        read = self.query([draft], timeline, calls, review_comments={42: [draft]},
                          updated_pulls=[{"number": 1, "pull_request": {}, "updated_at": at(18)}])
        baseline = observe_comments(read, REPO, "reviewer", login, None, moment(5)).cursor
        outcome = observe_comments(read, REPO, "reviewer", login, baseline, moment(20))
        self.assertEqual([(event.id, event.occurred_at) for event in outcome.events], [("inline:3", at(18))])
        self.assertFalse(observe_comments(read, REPO, "reviewer", login, outcome.cursor, moment(25)).events)
        self.assertEqual(calls.count(review_comments), 1)

    def test_same_second_uses_timeline_order_and_blocked_keeps_previous_owner(self):
        entries = [comment(4, 9, "maintainer"), comment(5, 14, "maintainer"), comment(6, 23, "maintainer")]
        timeline = [
            status(6, "in-progress"), {"event": "commented", "id": 4, "created_at": at(9)},
            status(9, "in-progress", "unlabeled"), status(9, "review"),
            status(12, "review", "unlabeled"), status(12, "blocked"),
            {"event": "commented", "id": 5, "created_at": at(14)},
            {"event": "closed", "created_at": at(20)},
            {"event": "commented", "id": 6, "created_at": at(23)},
            {"event": "reopened", "created_at": at(23)},
        ]
        entries.append(comment(7, 24, "maintainer"))
        for role, expected in (("implementer", [4]), ("reviewer", [5, 7]), ("lead", [4, 5, 7])):
            with self.subTest(role=role):
                read = self.query(entries, timeline, [])
                cursor = observe_comments(read, REPO, role, login, None, moment(5)).cursor
                events = observe_comments(read, REPO, role, login, cursor, moment(28)).events
                self.assertEqual([event.data["comment"]["id"] for event in events], expected)

    def test_review_summary_without_inline_comments_notifies_current_owner_and_lead(self):
        reviews = [
            {"event": "reviewed", "id": 41, "submitted_at": at(10), "state": "commented",
             "body": "A maintainer's review summary", "user": {"login": "maintainer"}, "author_association": "OWNER"},
            {"event": "reviewed", "id": 42, "submitted_at": at(11), "state": "commented",
             "body": "   ", "user": {"login": "maintainer"}, "author_association": "OWNER"},
            {"event": "reviewed", "id": 43, "submitted_at": at(12), "state": "approved",
             "body": HANDOFF_MARKER, "user": {"login": login("reviewer")}},
        ]
        for role, expected in (("lead", ["review:41"]), ("implementer", []), ("reviewer", ["review:41"])):
            with self.subTest(role=role):
                calls = []
                read = self.query([], [status(6, "review"), *reviews], calls,
                                  updated_pulls=[{"number": 1, "pull_request": {}, "updated_at": at(12)}],
                                  permissions={"maintainer": [{"permission": "admin", "role_name": "admin"}]})
                cursor = observe_comments(read, REPO, role, login, None, moment(5)).cursor
                outcome = observe_comments(read, REPO, role, login, cursor, moment(20))
                self.assertEqual([event.id for event in outcome.events], expected)
                for event in outcome.events:
                    metadata = event.data["comment"]
                    self.assertEqual((metadata["kind"], metadata["authority"]), ("review", "maintainer"))
                    self.assertTrue(metadata["url"].endswith("/pull/1#pullrequestreview-41"))
                    self.assertNotIn("review summary", str(event.data))
                repeat = observe_comments(read, REPO, role, login, outcome.cursor, moment(25))
                self.assertFalse(repeat.events)

    def test_live_collector_sets_since_from_github_even_if_local_clock_is_fast(self):
        with patch.multiple(github_app, APPS={}, REPO=REPO, create=True):
            from agent_control._apps.github import control

        read = self.query([comment(2, 11, "visitor")], [status(6, "ready")], [])
        replies = [SimpleNamespace(returncode=0, stdout=f"HTTP/2.0 200 OK\nDate: {formatdate(now, usegmt=True)}")
                   for now in (moment(5), moment(20))]
        replies.append(SimpleNamespace(returncode=0, stdout="HTTP/2.0 200 OK\nDate: invalid"))
        with patch.object(control, "ROLE", "implementer"), patch.object(control, "login", login), \
                patch.object(control, "query_for_repository", read), patch.object(control, "REPO", REPO), \
                patch.object(control, "wait_for_poll", return_value=(0, None)), \
                patch.object(control, "environment", return_value={}), \
                patch.object(control, "tool", return_value="gh"), \
                patch("subprocess.run", side_effect=replies) as run_command:
            baseline = control.collect_comments(None, moment(5) + 600)
            outcome = control.collect_comments(baseline.cursor, moment(20) + 600)
            with self.assertRaisesRegex(RuntimeError, "no valid Date header"):
                control.collect_comments(outcome.cursor, moment(25) + 600)
        self.assertEqual([call.args[0][-1] for call in run_command.call_args_list], ["rate_limit"] * 3)
        self.assertEqual(outcome.cursor["checked"], moment(20))
        self.assertEqual([event.id for event in outcome.events], ["discussion:2"])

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

    def test_authority_uses_effective_permissions_without_public_org_membership(self):
        entries = [
            comment(21, 10, "hidden-admin", association="NONE"),
            comment(22, 11, "known-contributor", association="CONTRIBUTOR"),
            comment(23, 12, "outside-reader", association="NONE"),
            comment(24, 13, "member-with-write", association="MEMBER"),
            comment(25, 14, "apparent-owner", association="OWNER"),
            comment(26, 15, "Hidden-Admin", association="CONTRIBUTOR"),
        ]
        calls = []
        read = self.query(entries, [status(6, "ready")], calls, permissions={
            "hidden-admin": [{"role_name": "admin", "permission": "admin"}],
            "known-contributor": [{"role_name": "maintain", "permission": "write"}],
            "member-with-write": [{"role_name": "write", "permission": "write"}],
        })
        cursor = observe_comments(read, REPO, "implementer", login, None, moment(5)).cursor
        result = observe_comments(read, REPO, "implementer", login, cursor, moment(20))
        self.assertEqual([event.data["comment"]["authority"] for event in result.events],
                         ["maintainer", "maintainer", "external", "external", "external", "maintainer"])
        self.assertEqual(calls.count("collaborators/hidden-admin/permission"), 1)
        self.assertNotIn("collaborators/Hidden-Admin/permission", calls)

    def test_unavailable_permissions_are_visible_in_the_notification(self):
        entries = [comment(31, 10, "member", association="MEMBER"),
                   comment(32, 11, "contributor", association="CONTRIBUTOR"),
                   comment(33, 12, "owner", association="OWNER")]
        read = self.query(entries, [status(6, "ready")], [])

        def query(path):
            if path == "collaborators/member/permission":
                raise RuntimeError("GitHub denied the lookup")
            if path == "collaborators/contributor/permission":
                raise TimeoutExpired("gh", 90)
            if path == "collaborators/owner/permission":
                return [{}]
            return read(path)

        cursor = observe_comments(query, REPO, "implementer", login, None, moment(5)).cursor
        result = observe_comments(query, REPO, "implementer", login, cursor, moment(20))
        candidates = comment_candidates(SimpleNamespace(events=result.events))
        self.assertEqual([candidate.message["comment"]["authority"] for candidate in candidates],
                         ["unverified", "unverified", "unverified"])

    def test_older_reviewer_verdicts_are_not_repeated_as_comment_notices(self):
        reviews = [
            {"event": "reviewed", "id": identifier, "submitted_at": at(8 + index), "state": state,
             "body": "Existing handoff summary without the marker", "user": {"login": login("reviewer")}}
            for index, (identifier, state) in enumerate(((51, "approved"), (52, "changes_requested"),
                                                        (53, "commented")))
        ]
        read = self.query([], [status(6, "review"), *reviews], [],
                          updated_pulls=[{"number": 1, "pull_request": {}, "updated_at": at(10)}])
        cursor = observe_comments(read, REPO, "lead", login, None, moment(5)).cursor
        result = observe_comments(read, REPO, "lead", login, cursor, moment(20))
        self.assertEqual([event.id for event in result.events], ["review:53"])

    def test_unmanaged_pull_discussion_does_not_notify_the_lead(self):
        unmanaged = comment(61, 12, "visitor")
        unmanaged["html_url"] = f"https://github.com/{REPO}/pull/1#issuecomment-61"
        read = self.query([unmanaged], [], [])
        cursor = observe_comments(read, REPO, "lead", login, None, moment(5)).cursor
        result = observe_comments(read, REPO, "lead", login, cursor, moment(20))
        self.assertEqual(result.events, ())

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
