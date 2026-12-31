from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from agent_control.applications import install_configuration


class AppInstallTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name) / ".agent-control" / "fixture"
        self.guide = self.directory / "README.md"
        self.events = self.directory / "events.json"
        self.original = {"README.md": b"Guide", "events.json": b"{}"}

    def test_install_twice_and_update_without_overwriting_local_edits(self):
        self.assertEqual(install_configuration(self.directory, self.original, version="1.0.0"),
                         ["README.md", "events.json"])
        self.assertEqual(install_configuration(self.directory, self.original, version="1.0.0"), [])
        self.events.write_bytes(b'{"local": true}')
        revised = {**self.original, "README.md": b"New guide", "skills.md": b"New skills"}
        self.assertEqual(install_configuration(self.directory, revised, version="1.1.0", update=True),
                         ["README.md", "skills.md"])
        self.assertEqual(self.events.read_bytes(), b'{"local": true}')
        self.assertEqual(self.guide.read_bytes(), b"New guide")

    def test_install_collision_and_update_conflict_write_nothing(self):
        self.directory.mkdir(parents=True)
        self.events.write_bytes(b"User configuration")
        with self.assertRaisesRegex(ValueError, "events.json"):
            install_configuration(self.directory, self.original, version="1.0.0")
        self.assertFalse(self.guide.exists())
        self.assertEqual(self.events.read_bytes(), b"User configuration")
        self.events.unlink()
        install_configuration(self.directory, self.original, version="1.0.0")

        self.events.write_bytes(b"Local edits")
        revised = {"README.md": b"New guide", "events.json": b"New events"}
        with self.assertRaisesRegex(ValueError, "events.json"):
            install_configuration(self.directory, revised, version="1.1.0", update=True)
        self.assertEqual(self.guide.read_bytes(), b"Guide")
        self.assertEqual(self.events.read_bytes(), b"Local edits")

    def test_merged_conflict_can_be_accepted_without_overwriting_user_data(self):
        install_configuration(self.directory, self.original, version="1.0.0")
        self.events.write_bytes(b"local")
        revised = {"README.md": b"New guide", "events.json": b"upstream"}
        with self.assertRaisesRegex(ValueError, "accept-merged"):
            install_configuration(self.directory, revised, version="1.1.0", update=True)
        merged = b"merged local and upstream"
        self.events.write_bytes(merged)
        self.assertEqual(install_configuration(self.directory, revised, version="1.1.0", update=True,
                                               accept_merged=("events.json",)), ["README.md"])
        self.assertEqual(self.events.read_bytes(), merged)
        self.assertEqual(json.loads((self.directory / ".installed.json").read_text())["version"], "1.1.0")
        self.assertFalse((self.directory.parent / ".fixture.lock").exists())
        later = {"README.md": b"Later guide", "events.json": b"upstream"}
        install_configuration(self.directory, later, version="1.2.0", update=True)
        self.assertEqual(self.events.read_bytes(), merged)

    def test_manifest_records_versions_and_refuses_downgrades(self):
        install_configuration(self.directory, self.original, version="1.0.0")
        manifest = self.directory / ".installed.json"
        self.assertEqual(json.loads(manifest.read_text())["name"], "fixture")
        self.assertEqual(json.loads(manifest.read_text())["version"], "1.0.0")
        same_files = self.original.copy()
        self.assertEqual(install_configuration(self.directory, same_files, version="1.1.0", update=True), [])
        self.assertEqual(json.loads(manifest.read_text())["version"], "1.1.0")
        with self.assertRaisesRegex(ValueError, "1.1.0.*1.0.0"):
            install_configuration(self.directory, same_files, version="1.0.0", update=True)
        with self.assertRaisesRegex(ValueError, "version"):
            install_configuration(self.directory, {"README.md": b"changed"}, version="1.1.0", update=True)
        self.assertEqual(self.guide.read_bytes(), b"Guide")

    def test_symlinks_are_not_updated(self):
        install_configuration(self.directory, self.original, version="1.0.0")
        self.events.unlink()
        self.events.symlink_to(self.guide)
        with self.assertRaisesRegex(ValueError, "events.json"):
            install_configuration(self.directory, self.original, version="1.1.0", update=True)
        self.assertEqual(self.guide.read_bytes(), b"Guide")
        self.assertTrue(self.events.is_symlink())


class AppInputTest(unittest.TestCase):
    def test_publication_files_cannot_read_outside_the_checkout(self):
        from unittest.mock import patch
        from agent_control._apps.github import github_app

        with TemporaryDirectory() as workspace:
            directory = Path(workspace)
            project = directory / "project"
            project.mkdir()
            hidden = directory / "separate.txt"
            hidden.write_text("private fixture")
            topic = project / "topic.md"
            topic.write_text("review text")
            link = project / "linked.md"
            link.symlink_to(hidden)
            github_app.configure(project, project, fixture=True)
            from agent_control._apps.github import act

            with patch.object(Path, "cwd", return_value=project):
                self.assertEqual(act.read_text(str(topic)), "review text")
                for path in (hidden, link):
                    with self.subTest(path=path.name), self.assertRaisesRegex(act.Refused, "inside this checkout"):
                        act.read_text(str(path))
