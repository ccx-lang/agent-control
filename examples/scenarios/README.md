# 三个可运行的模拟应用

三个应用共用一个虚拟管理服务。它把模拟记录、操作结果和规范化事件写入 SQLite，
每个应用只注册自己的事件源和业务判断。你可以用终端工具操作虚拟目标，也可以启动本地 HTTP 服务。
三个流程都用虚拟目标快照作为业务依据。客服场景用 [事件表](support.events.json) 映射查询结果中的当前事件，并选用 `complete_when_absent` 判断完成。另两个场景通过条件和跟踪回调判断，并用 `ctx.consume(event.key)` 确认唤醒事件。

| 场景 | 流程 | 推进的依据 |
| --- | --- | --- |
| [GitHub 协同开发](github.workflow.md) | Issue → 提交 PR → 审核 → 合并 | CI 通过才派审核，同一头提交审核通过才派合并 |
| [客服](support.workflow.md) | 工单分流 → 回复 → 结案 | 工单有回复后等待模拟客户确认，确认后才派结案 |
| [私人助理](personal.workflow.md) | 邮件、日程、购物、工作、生活、账单、保险、缴费 | 各类事项以虚拟记录为证据，购物和缴费等模拟所有者批准后才执行 |

## 一次跑完

在仓库根目录运行。这个演示会代替 Agent 和外部角色发出操作，验证每一步的通知、结束记录和回放。
三个应用各有独立的控制器状态，虚拟管理服务的模拟数据放在临时目录。

```sh
python3 -B examples/scenarios/run_demo.py
python3 -B examples/scenarios/run_demo.py personal
```

## 让真实会话接手

在仓库根目录运行下列命令，给虚拟目标和控制器选择不同的状态文件。
这里用 GitHub 场景，其余两个可将 `github` 替换为 `support` 或 `personal`。

```sh
export AGENT_CONTROL_DEMO_DB=/tmp/agent-control-demo-target.sqlite3
python3 examples/scenarios/virtual_target.py seed github
python3 -m agent_control examples/scenarios/github.py wait --timeout 2 --state /tmp/demo-github.sqlite3
```

开始持续监听时，将同一条控制器命令交给会话的 Monitor。具体会话约定见 [rule.md](rule.md)。
Agent 按通知的 `step` 找到流程步骤，再用该步骤的 `技能` 引用选择操作。模拟 CI、客户确认和所有者批准由演示者输入，随后控制器会
读取虚拟服务的新状态并继续推进。例如，在 PR 已创建后，可以这样模拟一次 CI 通过。

```sh
python3 examples/scenarios/virtual_target.py act github issue-18 record-ci \
  --actor ci --data '{"head":"demo-head","result":"passed"}'
```

## 虚拟服务接口

用 `virtual_target.py show SCENARIO` 看当前记录，用 `virtual_target.py events SCENARIO` 输出
框架格式的事件。可以把任意一行事件交给对应控制器的 `emit`。适配器默认也会按读取位置补采同一批
事件，重复投递沿用虚拟服务生成的事件标识。

若要将管理目标放在独立进程中，启动本地 HTTP 服务，并在控制器进程中设置
`AGENT_CONTROL_DEMO_URL=http://127.0.0.1:8770`。应用适配器会通过 HTTP 获取同样的状态和事件。

```sh
python3 examples/scenarios/virtual_target.py serve --port 8770
```

| HTTP 操作 | 用途 |
| --- | --- |
| `POST /github/seed` | 为该场景登记模拟记录并产生初始事件 |
| `GET /github/snapshot?after=0` | 读取当前记录、指定位置之后的事件和下一个读取位置 |
| `POST /github/records/issue-18/actions/open-pr` | 提交操作，JSON 请求体为 `{"data":{"pull_request":42,"head":"demo-head"}}` |

操作、邮件内容、账单、审批和收据均来自虚拟服务。模拟参与者用于验证流程分支。
