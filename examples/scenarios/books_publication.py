"""Publication adapter for a virtual library's independently released rules."""

import json

from agent_control import __version__
from agent_control.deployment import PublicationUnavailable


class BooksPublication:
    target = "demo:books"
    url = "https://example.invalid/books"
    runtime = "a" * 40

    def __init__(self):
        self.current = "1" * 40
        self.rule = b"First edition"
        self.offline = False

    def latest(self, branch=None):
        if self.offline:
            raise PublicationUnavailable("publisher unavailable")
        if branch not in (None, "published"):
            raise PublicationUnavailable(f"unknown publication branch: {branch}")
        return "published", self.current

    def read(self, app, branch=None):
        branch, commit = self.latest()
        manifest = {"name": app, "version": "1.0.0", "files": {},
                    "runtime": {"framework": __version__, "url": self.url, "commit": self.runtime}}
        return branch, commit, {".installed.json": json.dumps(manifest).encode(), "rules.md": self.rule}, []
