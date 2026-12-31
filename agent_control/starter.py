"""Starter files for a project with an application-owned workflow."""


FILES = {
    "control.py": """import json
import sys

from agent_control import Controller

controller = Controller("reviewer", event_table="events.json")
# For a queried source you own, import complete_when_absent and opt in only if
# its snapshot lists every pending item. Otherwise provide your own status function.
# controller.source("documents", collect, status=complete_when_absent)


@controller.on_alert
def report(alert):
    # Send to your application's alert destination here.
    print(json.dumps(alert, ensure_ascii=False), file=sys.stderr)


""",
    "events.json": """{
  "documents": {
    "document.review_requested": {"step": "@workflow.md#Review document", "done": "document.reviewed"}
  }
}
""",
    "conformance.json": """{
  "version": 1,
  "cases": [
    {
      "name": "文档审核完整流程",
      "moments": [
        {
          "at": 0,
          "queries": {},
          "push": [{"version":1,"source":"documents","id":"unmatched","type":"document.reviewed","data":{"key":"other"}}],
          "expect": {
            "observations": [],
            "events": [],
            "tasks": [],
            "notices": []
          }
        },
        {
          "at": 1,
          "queries": {},
          "push": [{"version":1,"source":"documents","id":"request","type":"document.review_requested","data":{"key":"document-1","message":{"document":"fixture"},"path":"brief.md"}}],
          "expect": {
            "observations": [],
            "events": [],
            "tasks": [{"source":"documents","step":"review-document","key":"document-1","state":"active","blocked":false,"reason":"","message":{"document":"fixture"}}],
            "notices": [{"step":"@workflow.md#Review document","key":"document-1","kind":"new","event":"document.review_requested","message":{"document":"fixture"},"origin":null}]
          }
        },
        {
          "at": 2,
          "queries": {},
          "push": [{"version":1,"source":"documents","id":"request","type":"document.review_requested","data":{"key":"document-1","message":{"document":"fixture"},"path":"brief.md"}}],
          "expect": {
            "observations": [],
            "events": [],
            "tasks": [{"source":"documents","step":"review-document","key":"document-1","state":"active","blocked":false,"reason":"","message":{"document":"fixture"}}],
            "notices": []
          }
        },
        {
          "at": 3,
          "queries": {},
          "push": [{"version":1,"source":"documents","id":"done","type":"document.reviewed","data":{"key":"document-1"}}],
          "expect": {
            "observations": [],
            "events": [],
            "tasks": [{"source":"documents","step":"review-document","key":"document-1","state":"done","blocked":false,"reason":"matching completion event received","message":{"document":"fixture"}}],
            "notices": []
          }
        }
      ]
    }
  ]
}
""",
    "workflow.md": """## Review document
- 编号: review-document
- 依赖: documents
- 技能: @skills.md#review

Review the document.
""",
    "skills.md": """# Document review

## review

Read the requested document and record any blocking problems with references to the relevant passages.
Send a `document.reviewed` event with the original `data.key`.
""",
    "rule.md": """# Controller session

From this project directory, first use the [listener status check](https://github.com/ccx-lang/agent-control/blob/main/docs/deployment.md#检查监听状态) with `./review.sqlite3`. Reuse a running listener. Use the existing state path if this project already has one.

- Codex: install [codex-monitor](https://github.com/ccx-lang/codex-monitor#install), then run `codex-monitor --watch --name 'Document reviews' -- agent-control control.py watch --state ./review.sqlite3`.
- Claude Code: use Monitor to run `agent-control control.py watch --state ./review.sqlite3`.

When resuming this project's work, restart with the same state path. For a planned restart, check `pending` first and add `--no-recovery` to `agent-control`.

When a JSON notification arrives, follow its `step` reference to the workflow heading.
Read that step's `技能` (`refs`) setting to find the Skill. Reuse the current workflow step
and Skill if they are in context. Read either section again when it is missing or has changed.
Use the notice's `task` value as `ID` in `agent-control control.py task ID --state ./review.sqlite3` to read the
task's `data`. Reuse your listener's state path.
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
