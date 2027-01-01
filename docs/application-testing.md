# 应用层测试指南

本指南在仓库根目录运行，使用 Python 3.9 或以上。字段定义见[应用层协议说明](application-protocol.md#测试数据版本-1)。

## 跑通起始项目

```sh
project=$(mktemp -d)
python3 -B -m agent_control init "$project"
python3 -B -m agent_control "$project/control.py" test
```

`test` 默认读取控制器所在目录里的 `conformance.json`。显式传入用例时，相对路径从当前工作目录解析。应用自己的启动脚本若先切换到应用目录，应按它切换后的目录传参。测试独立于监听。

从装好 GitHub 应用的目标检出运行 `agent-control apps run github test`。它会核对三角色用例。角色数据使用合成输入和身份，离线验收无需 GitHub 凭据。

已有部署的仓库默认用部署程序运行用例。开发新程序或准备升级时，用 `python3 -B -m agent_control apps run github --use-invoked-program --preview test` 验证当前检出的程序和配置。标准错误会显示本次实际使用的版本。

新增 GitHub 测试时，在用例输入里写清影响预期的模拟设置。主管的 `github` 查询可用 `input.stalls` 指定模拟停滞时限，键为完整状态标签，例如 `{"status:changes": 1800}`。空对象用于不涉及停滞的用例。`input.verify_project_stalls` 核对项目实际时限的前一秒与到期边界。空闲用例可用 `fixture_prompts: true` 选择内置的合成提示词，用 `interval_seconds` 指定模拟间隔。草稿放行用例用 `draft_start_timeout` 指定场景的等待时限。

有独立发布源的应用再运行 `agent-control apps test-publication APP`。该命令用应用提供的离线来源发布一份更新，核对实际切换、通知和重启去重。夹具定义见[应用发布协议](application-protocol.md#发布与运行中更新)。

旧协作目录也可以独立运行各角色控制器的 `test`，传入对应的 `ROLE.conformance.json`。相对路径从运行命令的工作目录解析。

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

## 审核和清理工作树

在独立审核工作树对照验收条件选择检查，先从文档指定的目录逐字执行示例命令。仓库或事项要求的检查都要完成。额外检查仍在排队时，在送审或审核说明中准确记录已执行的命令和还未执行的检查。

测试用的虚拟环境和状态文件优先放到工作树外的临时目录。删除审核工作树前，从主检出把 `DIR` 换成审核工作树路径，执行 `git -C DIR status --short --ignored`。逐一核对和移除本次测试创建的文件，再执行 `git worktree remove DIR`。遇到其他改动先保留并确认归属。

## 用变异测试检查用例

变异测试让 Cosmic Ray 逐次改变一处应用代码，并运行原来的测试。未改动的代码须先通过同一条测试命令。默认报告列出存活变体的差异，并分别统计测试识别、超时、存活和其他未完成结果。`Detected by tests` 统计测试命令在时限内以非零状态结束的变体。`Timed out` 单独计数。用 `--json` 导出原始结果时，Cosmic Ray 会用 `test_outcome` 为 `killed`、`output` 为 `timeout` 标记超时。

运行前准备 Python 3.9 或以上，并安装 `uv`，确认终端能运行 `python3` 和 `uv`。首次运行由 `uv` 下载固定版本的 Cosmic Ray，并在仓库外缓存。源码副本和会话数据库放在临时目录，命令完成后自动清理。副本保留指向项目内部的相对链接，应用和测试引用同一份源码。原检出和运行中的监听不受影响。[uv 安装指南](https://docs.astral.sh/uv/getting-started/installation/)

在本仓库根目录运行下面的命令。默认在三个 GitHub 角色的离线协议用例之后运行 GitHub 配置和查询唤醒单元测试。指定 `--data-only` 可单独衡量协议用例。[Cosmic Ray 教程](https://cosmic-ray.readthedocs.io/en/latest/tutorials/intro/)

```sh
python3 -B tools/mutation_check.py
```

检查其他应用时，从该应用根目录调用同一个脚本。用 `--module` 选择应用代码，用 `--test-command` 给出在该目录可以运行的离线测试命令。只传应用实现文件或包，预期和测试代码留在变异范围之外。例如检查本仓库的私人助理。

```sh
python3 -B tools/mutation_check.py \
  --module examples/scenarios/personal.py \
  --test-command 'python3 -B -m agent_control examples/scenarios/personal.py test examples/scenarios/personal.conformance.json'
```

查看存活变体的位置和差异，先确定它会改变什么可观察结果。若它会漏派、错派、提前结束或留下待办，补一条能让结果产生分歧的原始输入和预期。读取、身份和外部失败等无法由离线输入表达的行为，用独立测试覆盖。如果对于应用支持的值两种写法等价，记录等价的理由。若变化只影响可调参数，先核对它是否属于明确的行为约定。比较补测前后时使用相同范围、测试命令以及每条测试的时限。可用 `--json` 逐行导出完整结果，审核时报告发现数、剩余变体的性质和未验证的范围。
