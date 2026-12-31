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

From this project directory, run `agent-control control.py status --state ./review.sqlite3` first. Reuse a running listener. Use the existing state path if this project already has one.

- Codex: install [codex-monitor](https://github.com/ccx-lang/codex-monitor#install). Request approval to run this specific monitor command outside the workspace sandbox, so its `codex queue` can access the local Codex session database. Run `codex-monitor --watch --name 'Document reviews' -- agent-control control.py watch --state ./review.sqlite3 --announce-ready`. If approval is unavailable, have the operator run the same command from this project's directory in a regular terminal with `--thread` and the target session ID before the separator.
- Claude Code: use Monitor to run `agent-control control.py watch --state ./review.sqlite3`.

If Codex uses an explicit App Server address, give that address to `codex-monitor --remote` before `--`.

Record the monitor PID and log paths. In this turn, check the printed `Monitor log` for up to 10 seconds. Once it shows `Queued message` for this launch's `listener_ready`, end the turn to receive the notification. Report readiness after the notification reaches this session and its PID matches `status`.

If the log shows `codex queue exited with status`, report the underlying error, log path, and recovery in this turn. For `unable to open database file`, stop the monitor and restart it with approval outside the sandbox or from a regular terminal. If the connection to an explicit App Server address fails, verify the server is running and use its correct address with `--remote`. If queueing is still unconfirmed after 10 seconds, report that and give the log path before ending the turn.

The monitor can remain active after closing the Codex terminal. Stop it using the printed PID before closing the session. If its PID was lost, use `status` to identify the controller and check that its parent is the matching monitor before stopping it. Confirm the monitor exited before taking over the same state file.

To resume open tasks, restart `watch` with the same state path and use the recovery notices to look up their original task IDs. If the session already knows its pending work, check `pending` and add `--no-recovery` to `watch`.

When a task notification arrives, follow its `step` reference to the workflow heading.
With `codex-monitor`, task notices are JSON lines in `stdout` messages. Use `exit` and `stopped` messages to check the monitor's status.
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
