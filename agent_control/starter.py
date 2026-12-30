"""Starter files for a project with an application-owned workflow."""


FILES = {
    "control.py": """import json
import sys

from agent_control import Candidate, Controller, Outcome

controller = Controller("reviewer")
controller.source("documents")


@controller.on_alert
def report(alert):
    # Send to your application's alert destination here.
    print(json.dumps(alert, ensure_ascii=False), file=sys.stderr)


@controller.condition
def requested(ctx):
    for event in ctx.events:
        if event.type == "document.review_requested":
            yield Candidate(event.id, event.data, consumes=(event.key,))
        elif event.type != "document.reviewed":
            ctx.consume(event.key)


@controller.track
def reviewed(task, ctx):
    matches = tuple(event.key for event in ctx.events
                    if event.type == "document.reviewed" and event.data.get("request") == task["key"])
    if matches:
        return Outcome("done", consumes=matches)
    return Outcome()
""",
    "workflow.md": """## Review document
- 编号: review-document
- 条件: requested
- 完成: reviewed
- 依赖: documents
- 技能: @skills.md#review

Review the document.
""",
    "skills.md": """# Document review

## review

Read the requested document and record any blocking problems with references to the relevant passages.
Record a `document.reviewed` event with the original request identifier.
""",
    "rule.md": """# Controller session

Start the controller from this project with your session's Monitor. In Codex use
`codex-monitor --watch --name 'Document reviews' -- agent-control control.py`.

When a JSON notification arrives, use its `task` value as `ID` in
`agent-control control.py task ID`. Reuse your listener's `--state` if you set one.
Use the task's `data` field as project input.
For an `@file#section` reference, apply the section already in context. If it is missing or
known to have changed, use your file tools to read the specified section before continuing.
""",
}


def start_project(directory):
    directory.mkdir(parents=True, exist_ok=True)
    targets = [(directory / file, contents) for file, contents in FILES.items()]
    for target, _ in targets:
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"starter would overwrite {target}")
    for target, contents in targets:
        with target.open("x", encoding="utf-8") as file:
            file.write(contents)
