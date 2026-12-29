"""Starter files for a project with an application-owned workflow."""


FILES = {
    "control.py": """from agent_control import Candidate, Controller, Outcome

controller = Controller("reviewer")
controller.source("documents")


@controller.condition
def requested(ctx):
    for event in ctx.events:
        if event.type == "document.review_requested":
            yield Candidate(event.id, event.data, consumes=(event.key,))


@controller.track
def reviewed(task, ctx):
    for event in ctx.events:
        if event.type == "document.reviewed" and event.data.get("request") == task["key"]:
            return Outcome("done", consumes=(event.key,))
    return Outcome()
""",
    "workflow.md": """## Review document
- 条件: requested
- 完成: reviewed
- 依赖: documents
- 技能: @skills.md#review

Review the document and record a document.reviewed event with the request identifier.
""",
    "skills.md": """# Document review

## review

Read the requested document and record any blocking problems with references to the relevant passages.
""",
    "rule.md": """# Controller session

Start the controller from this project with your session's Monitor. In Codex use
`codex-monitor --watch --name 'Document reviews' -- agent-control control.py`.

When a controller notification arrives, use the task identifier to check the current record with
`agent-control control.py task ID`. Use its separate data field as project input.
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
