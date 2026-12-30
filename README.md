# Programmable Agent Control Model

**可编程 Agent 控制模型：程序决定什么时候做、做什么、满足什么条件才做，Agent 负责推理和执行。**

`agent-control` 是这个模型的工具库。它用事件和提示词驱动已经打开的 Agent 会话，
执行结果又成为新的事件，由程序决定下一步。

```text
外部事件、状态 ──▶ 程序判断 ──▶ 提示词 ──▶ 已打开的 Agent 会话
      ▲                                          │
      └────────────── 执行结果 ◀─────────────────┘
```

| 组成 | 作用 | 写在哪里 |
| --- | --- | --- |
| 事件感知 | 接收或查询外部事件和状态 | `control.py` 的事件源 |
| 程序控制 | 判断何时派发、是否完成 | `control.py` 的条件和跟踪函数 |
| 工作流程 | 编排步骤、依赖、名额和提醒 | `workflow.md` |
| 工作能力 | 说明每一步怎么做 | Skill，用 `@文件#章节` 引用 |

Loop 让工作持续推进，Workflow 规定步骤，Skill 提供做法。这个模型用可编程的条件把三者连起来。
框架处理事件去重、任务记录、重启恢复、提醒和回放。业务判断由应用编写，也可以让 Agent 按项目需要改造。
[设计思想](docs/design-rationale.md)

## 安装

需要 macOS 或 Linux，以及 Python 3.9 或以上，没有其他依赖。在仓库目录中安装命令入口：

```sh
git clone https://github.com/ccx-lang/agent-control.git
cd agent-control
python3 -m pip install .
```

也可以不安装，在仓库目录中直接运行 `python3 -m agent_control`。

## 在一个新项目里试用

`init` 生成一个独立的文档审核示例。进入生成的目录后检查流程。

```sh
agent-control init /tmp/review-demo
cd /tmp/review-demo
agent-control control.py check
```

项目由 `control.py`、`workflow.md`、`rule.md` 和 `skills.md` 组成。
`control.py` 注册名为 `documents` 的事件源，并判断何时安排审核、何时确认完成。
`workflow.md` 将这些判断和 `@skills.md#review` 连起来。已有会话按 `rule.md` 启动监听。

也可以先在终端走完一轮。以下命令使用独立的 SQLite 文件，便于直接查看行为。

```sh
agent-control control.py emit --state ./review.sqlite3 <<'JSON'
{"version":1,"source":"documents","id":"req-42","type":"document.review_requested","data":{"path":"brief.md"}}
JSON
agent-control control.py wait --state ./review.sqlite3 --timeout 2
agent-control control.py pending --state ./review.sqlite3
```

`wait` 输出一行 JSON，其中 `task` 是任务 ID，`references` 是所需引用。用 `agent-control control.py task ID --state ./review.sqlite3` 查看任务状态和数据，`ID` 取通知的 `task`。Agent 已经掌握所指章节时直接使用，缺少时自行查阅项目文档。
[通知字段](docs/architecture.md#通知与会话协议)

模拟应用取得审核结果，再检查待办是否结束。

```sh
agent-control control.py emit --state ./review.sqlite3 <<'JSON'
{"version":1,"source":"documents","id":"result-42","type":"document.reviewed","data":{"request":"req-42"}}
JSON
agent-control control.py wait --state ./review.sqlite3 --timeout 1
agent-control control.py pending --state ./review.sqlite3
agent-control control.py replay --state ./review.sqlite3
```

完成检查可能没有新提示，此时 `wait` 到期后返回 3，`pending` 显示空列表。持续监听时用项目
`rule.md` 所示的命令。复用演示数据库时，给监听命令加上同一个 `--state`。显式添加 `--listen 8765` 后，本机发送方也可以向
`http://127.0.0.1:8765/events` 提交同一事件 JSON。事件先持久保存再返回确认，重复发送保留同一份记录。
[HTTP 接收约定](docs/architecture.md#事件协议和监听接口)

## 接入自己的应用

1. 在 `control.py` 注册接收事件的来源，或注册返回 `SourceResult` 的查询函数。框架提供定时和命令适配器。
2. 使用 `@controller.condition` 产生带稳定业务键的 `Candidate`。使用 `@controller.track` 返回 `Outcome`，
   按你的业务记录明确区分完成、取消、暂缓、待处理和证据不足。
3. 在 `workflow.md` 为每一步声明稳定编号和来源依赖，用 `@文件#章节` 引用处理方法或角色规则。
4. 用 `check` 检查注册与格式。用 `check --probe` 显式查询来源并预览待办，
   用 `explain` 和 `replay` 检查时间、依赖和规则变动的影响。

第三方应用用这些入口即可接入。需要声明的是各类事件对应的业务键、来源依赖和结束证据。
框架统一处理持久接收、游标、去重、挂起待办、提醒和短通知。
[流程格式与升级方式](docs/design.md#workflowmd)

## 三个模拟应用

[运行模拟场景](examples/scenarios/README.md)可以试用 GitHub 协同开发、客服工单和私人助理。
三个应用独立定义流程，共用同一个可通过命令行或本地 HTTP 访问的虚拟管理目标。

## 架构与验证

[程序架构](docs/architecture.md)包含运行时序、事件协议、存储与恢复策略。
[设计思想](docs/design-rationale.md)解释 Loop、Workflow 和 Skill 的分工。
[GitHub 协作配置](docs/github-collaboration.md)说明本仓库的角色、控制标签、监听和复用方法。
[GitHub App 配置](docs/github-app-setup.md)说明各角色的 App 权限、私钥和使用方法。

本地回归覆盖独立项目接入、事件重发、恢复未写出的提示、来源失败、提醒与上报以及回放。
生产接入还需要验证实际监控转送、会话按引用读取，以及具体业务回调。

```sh
python3 -B -m unittest discover -s tests -v
```
