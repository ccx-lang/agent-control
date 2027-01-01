# 三个可运行的模拟应用

三个应用共用一个虚拟管理服务。它把模拟记录、操作结果和规范化事件写入 SQLite，
你可以用终端工具操作虚拟目标，也可以启动本地 HTTP 服务。
每个应用的 Python 适配器根据完整的虚拟目标记录判断当前可做的操作。控制器按各自的事件表将当前事件映射到流程步骤。通知中的 `message` 提供记录号，客服使用 `ticket` 字段，其余两个应用使用 `record`。三个应用都显式选用 `complete_when_absent`。当查询确认某个操作已结束，该操作就从应用的待办快照移除。

| 场景 | 事件表 | 推进的依据 |
| --- | --- | --- |
| [GitHub 协同开发](github.workflow.md) | [github.events.json](github.events.json) | CI 通过才派审核，同一头提交审核通过才派合并 |
| [客服](support.workflow.md) | [support.events.json](support.events.json) | 分流后回复，客户确认解决后才派结案 |
| [私人助理](personal.workflow.md) | [personal.events.json](personal.events.json) | 邮件、日程等按业务记录推进，定时工作到点才派发，购物和缴费须经所有者批准 |

## 一次跑完

在仓库根目录运行。演示会代替 Agent 和外部角色发出操作，验证通知中的事件、步骤和记录号，以及任务结束和回放。
每个场景在独立的临时状态中演示成功和拒绝两条路径。审核退回时不会派合并，客户不满意时工单保持开放，所有者拒绝时不会下单或缴费。
定时工作由下列回归测试控制查询时间，验证到点前等待、到点后只派发一次，以及记录操作后结束。

```sh
python3 -B examples/scenarios/run_demo.py
python3 -B examples/scenarios/run_demo.py personal
python3 -B -m unittest discover -s tests -p test_virtual_target.py -k scheduled_work
```

每个场景还提供一份脱离虚拟目标数据库的协议测试数据，包含拒绝、定时和查询故障。运行命令见[应用层测试指南](../../docs/application-testing.md#结果和持续集成)。

## 发布更新验收

[虚拟图书馆](books_publication.py)使用自己的发布记录提供规则和版本。用下面的命令运行两个角色，检查各自的部署副本、更新通知、拒绝无效配置和重启后的状态。演练用临时目录和合成的程序提交标识。

```sh
python3 -B -m unittest discover -s tests -p test_publication_updates.py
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

客服场景中，客服回复之后，由演示者以客户身份确认问题解决。控制器随后通知 Agent 结案。

```sh
python3 examples/scenarios/virtual_target.py act support ticket-100 confirm-resolution \
  --actor customer --data '{"confirmation":"confirmed"}'
```

如果虚拟目标的数据库无法读取，监听保留待办并在标准错误报告查询故障，`explain` 会显示不可用的来源。恢复原来的数据库后，监听根据最新记录继续处理。

## 虚拟服务接口

用 `virtual_target.py show SCENARIO` 看当前记录，用 `virtual_target.py events SCENARIO` 输出
框架格式的事件。可以把任意一行事件交给对应控制器的 `emit`。适配器默认也会按读取位置补采同一批
事件，重复投递沿用虚拟服务生成的事件标识。

若要将管理目标放在独立进程中，启动本地 HTTP 服务，并在控制器进程中设置
`AGENT_CONTROL_DEMO_URL=http://127.0.0.1:8770`。应用适配器会通过 HTTP 获取同样的状态和事件。
虚拟目标由 `seed` 初始化。数据库无法读取时，HTTP 查询返回 503。

```sh
python3 examples/scenarios/virtual_target.py serve --port 8770
```

| HTTP 操作 | 用途 |
| --- | --- |
| `POST /github/seed` | 为该场景登记模拟记录并产生初始事件 |
| `GET /github/snapshot?after=0` | 读取当前记录、指定位置之后的事件和下一个读取位置 |
| `POST /github/records/issue-18/actions/open-pr` | 提交操作，JSON 请求体为 `{"data":{"pull_request":42,"head":"demo-head"}}` |

操作、邮件内容、账单、审批和收据均来自虚拟服务。模拟参与者用于验证流程分支。
