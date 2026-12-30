# 应用层测试指南

本指南在仓库根目录运行，使用 Python 3.9 或以上。字段定义见[应用层协议说明](application-protocol.md#测试数据版本-1)。

## 跑通起始项目

```sh
project=$(mktemp -d)
python3 -B -m agent_control init "$project"
python3 -B -m agent_control "$project/control.py" test
```

默认读取控制器目录下的 `conformance.json`。测试独立于监听。需要核对不同角色时，给出对应的数据文件。

```sh
(
  set -e
  for role in lead implementer reviewer; do
    AGENT_CONTROL_REPO=ccx-lang/agent-control python3 -B -m agent_control \
      ".github/agent-control/$role.py" test ".github/agent-control/$role.conformance.json"
  done
)
```

## 添加一个事件

沿用上面的 `$project`。增加归档步骤和事件映射，运行测试后会看到缺少归档事件的 `lifecycle` 用例。

```sh
python3 -B - "$project" <<'PY'
import json
from pathlib import Path
import sys

project = Path(sys.argv[1])
with (project / "workflow.md").open("a", encoding="utf-8") as file:
    file.write("\n## Archive document\n- id: archive\n- needs: documents\n")
table = project / "events.json"
routes = json.loads(table.read_text(encoding="utf-8"))
routes["documents"]["document.archive_requested"] = {
    "step": "@workflow.md#Archive document", "done": "document.archived",
}
table.write_text(json.dumps(routes, indent=2) + "\n", encoding="utf-8")
PY
python3 -B -m agent_control "$project/control.py" test
```

起始用例可作为形状参考。归档的状态、通知和完成事件仍需要明确列出。

```sh
python3 -B - "$project" <<'PY'
import json
from pathlib import Path
import sys

path = Path(sys.argv[1]) / "conformance.json"
suite = json.loads(path.read_text(encoding="utf-8"))
key = "archive-1"
initial = {"source": "documents", "step": "archive", "key": key, "state": "active",
           "blocked": False, "reason": "", "message": None}
notice = {"step": "@workflow.md#Archive document", "key": key, "kind": "new",
          "event": "document.archive_requested", "message": None, "origin": None}

def event(ident, kind):
    return {"version": 1, "source": "documents", "id": ident, "type": kind, "data": {"key": key}}

suite["cases"].append({"name": "归档文档", "moments": [
    {"at": 0, "queries": {}, "push": [event("archive-start", "document.archive_requested")],
     "expect": {"observations": [], "events": [], "tasks": [initial], "notices": [notice]}},
    {"at": 1, "queries": {}, "push": [event("archive-done", "document.archived")],
     "expect": {"observations": [], "events": [], "notices": [],
                "tasks": [{**initial, "state": "done", "reason": "matching completion event received"}]}},
]})
path.write_text(json.dumps(suite, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
python3 -B -m agent_control "$project/control.py" test
```

## 替换外部输入

下例用 `tickets.json` 作为管理目标。`collect` 和 `fixture` 共用 `snapshot` 转换，工作流通过事件表派发。由于每次成功读取都列出全部未完成事项，状态函数可以选用 `complete_when_absent`。

```sh
query_project=$(mktemp -d)
python3 -B - "$query_project" <<'PY'
import json
from pathlib import Path
import sys

project = Path(sys.argv[1])
(project / "control.py").write_text('''import json
from pathlib import Path
from agent_control import Controller, SourceResult, complete_when_absent

controller = Controller("tickets", event_table="events.json")

def snapshot(raw):
    if "error" in raw:
        raise OSError(raw["error"])
    return SourceResult(snapshot={key: {"event": "ticket.opened"} for key in raw["open"]})

def collect(cursor, now):
    return snapshot(json.loads(Path("tickets.json").read_text(encoding="utf-8")))

def fixture(raw, cursor, now):
    return snapshot(raw)

controller.source("tickets", collect, status=complete_when_absent, fixture=fixture)
''', encoding="utf-8")
(project / "workflow.md").write_text("## Reply\n- id: reply\n- needs: tickets\n", encoding="utf-8")
(project / "events.json").write_text('{"tickets":{"ticket.opened":"@workflow.md#Reply"}}', encoding="utf-8")
(project / "tickets.json").write_text('{"open":["t-1"]}', encoding="utf-8")

item = {"source": "tickets", "item": "t-1", "key": "t-1", "event": "ticket.opened", "message": None}
task = {"source": "tickets", "step": "reply", "key": "t-1", "state": "active",
        "blocked": False, "reason": "", "message": None}
notice = {"step": "@workflow.md#Reply", "key": "t-1", "kind": "new",
          "event": "ticket.opened", "message": None, "origin": None}

def moment(at, raw, observations, task, notices=(), error=None):
    return {"at": at, "queries": {"tickets": {"input": raw, "error": error}}, "push": [],
            "expect": {"observations": observations, "events": [], "tasks": [task], "notices": list(notices)}}

opened = {"open": ["t-1"]}
suite = {"version": 1, "cases": [{"name": "回复工单", "moments": [
    moment(0, opened, [item], task, [notice]),
    moment(1, opened, [item], task),
    moment(2, {"error": "unavailable"}, [], {**task, "blocked": True}, error="OSError: unavailable"),
    moment(3, {"open": []}, [], {**task, "state": "done", "reason": "item left the application's pending list"}),
]}]}
(project / "conformance.json").write_text(json.dumps(suite), encoding="utf-8")
PY
python3 -B -m agent_control "$query_project/control.py" test
```

上面的失败时刻检查应用如何解释替代输入。文件缺失、权限和远端故障需要用另一个测试覆盖实际读取。三个模拟场景的用例通过 `missing_target` 让 `fixture` 对临时目录中的缺失文件执行正式查询路径，不读取用户配置的目标。

仓库的 GitHub 适配器以 API 路径作为查询键，测试输入按路径提供虚拟响应。模拟 GitHub API 读取失败时，用例会给出这样的查询条目。

```json
{
  "input": {"issues?state=open&per_page=100": {"error": "fixture: GitHub unavailable"}},
  "error": "OSError: fixture: GitHub unavailable"
}
```

该响应让离线读取抛出 `OSError`。测试先核对应用实际抛出的异常，再验证已有待办保留并阻塞。应用把失败读成空快照时，测试会报告 `queries.github.error`，也会标明未覆盖的查询失败用例。

## 结果和持续集成

输出为逐行 JSON。用例行中的 `field` 指明第几个时刻及出错字段，有值可比较时列出 `expected` 和 `actual`。必测项行用 `requirement` 与 `target` 定位覆盖范围。最后一行的 `compliant` 是整体结论。

| 表现 | 常见原因 | 改法 |
| --- | --- | --- |
| `status: missing` | 新事件或失败路径未写用例 | 按 `target` 对应的要求补时刻并写清预期 |
| `tasks` 中的键变化 | 键错误地依赖查询时间或每次生成的随机值 | 使用同一轮业务工作可以复用的标识 |
| `tasks` 状态有差异 | 应用对缺少证据的情况提前结束了任务 | 核对来源状态函数和业务证据 |
| `notices` 有多余项 | 重复事件换了任务键，或已派发事项重新生成首次通知 | 核对业务键和事件去重标识 |
| `observations` 中的事件没有步骤 | 应用事件名与映射表对不上 | 在表中增加映射，或修正查询转换产生的事件名 |

持续集成直接运行 `test`，进程退出 `0` 代表达标，`4` 代表有失败或缺少数据，`2` 代表命令或控制器配置有误。[命令状态](design.md#命令)

```sh
(
  set -e
  for scenario in github support personal; do
    python3 -B -m agent_control "examples/scenarios/$scenario.py" \
      test "examples/scenarios/$scenario.conformance.json"
  done
)
```
