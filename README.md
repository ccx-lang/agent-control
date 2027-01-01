# Programmable Agent Control Model

写好 Markdown 流程和 Skill，填写 `events.json`，再运行控制器。通过 HTTP 或命令行发送事件的项目可以直接使用 `init` 生成的 `control.py`。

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
| 程序控制 | 判断何时派发、是否完成 | `events.json` 的映射，或 `control.py` 的条件和跟踪函数 |
| 工作流程 | 编排步骤、依赖、名额和提醒 | `workflow.md` |
| 工作能力 | 说明每一步怎么做 | Skill，用 `@文件#章节` 引用 |

Loop 让工作持续推进，Workflow 规定步骤，Skill 提供做法。事件映射把三者连起来，复杂的业务规则可由应用编写。
框架处理事件去重、任务记录、重启恢复、提醒和回放。
[设计思想](docs/design-rationale.md)

## 安装

需要 macOS 或 Linux，并安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)。安装后的命令由 uv 放入用户可执行目录。首次使用时可用 `uv tool update-shell` 将这个目录加入终端的 `PATH`，无需激活虚拟环境。

```sh
uv tool install git+https://github.com/ccx-lang/agent-control
agent-control --version
```

源码检出仍可运行 `python3 -m agent_control`。固定提交的安装和各应用的更新顺序见[更新与卸载](docs/deployment.md#更新与卸载)。

## 安装现成应用

从目标项目目录执行以下命令，安装包会列出应用名称、版本和框架最低版本，并写出对应的项目配置和同版本指南。

```sh
agent-control apps list
agent-control apps install github
agent-control apps run github --preview setup-check
```

`apps/` 用于分发带完整指南和测试资料的应用。`examples/` 用于学习，`init` 用于创建自己的应用。[应用安装与更新](docs/deployment.md#应用安装与更新)

- [`apps/github/`](apps/github/) 保存 GitHub 应用的源码和安装模板。
- [`.agent-control/github/`](.agent-control/github/) 保存本仓库维护和发布的配置。通过 `agent-control apps update github` 更新模板，经审核合入发布分支，再部署到角色的运行环境。

## 在一个新项目里试用

`init` 生成一个独立的文档审核示例。进入生成的目录，准备一份示例文档并检查流程。

```sh
project=$(mktemp -d)
agent-control init "$project"
cd "$project"
printf '%s\n' '# 发布清单' '版本已核对，待补充回滚步骤。' > brief.md
agent-control control.py check
```

`events.json` 让 `documents` 源的 `document.review_requested` 事件派发审核，并在收到相同 `data.key` 的 `document.reviewed` 时完成待办。`workflow.md` 用 `@skills.md#review` 引用审核方法。已有会话按 `rule.md` 启动监听。

也可以先在终端走完一轮。以下命令使用独立的 SQLite 文件，便于直接查看行为。

```sh
agent-control control.py emit --state ./review.sqlite3 <<'JSON'
{"version":1,"source":"documents","id":"req-42","type":"document.review_requested","data":{"key":"review-42","path":"brief.md"}}
JSON
agent-control control.py wait --state ./review.sqlite3 --timeout 2
agent-control control.py pending --state ./review.sqlite3
```

`wait` 输出一行 JSON。`step` 指向流程步骤，步骤的 `技能` 或 `refs` 再指向具体做法。Agent 复用上下文里的当前内容，缺少或发现文档更新时按引用读取。用 `agent-control control.py task ID --state ./review.sqlite3` 查看任务状态和数据，`ID` 取通知的 `task`。
[通知字段](docs/architecture.md#通知与会话协议)

模拟应用取得审核结果，再检查待办是否结束。

```sh
agent-control control.py emit --state ./review.sqlite3 <<'JSON'
{"version":1,"source":"documents","id":"result-42","type":"document.reviewed","data":{"key":"review-42"}}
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

1. 在 `workflow.md` 为每一步声明稳定编号和来源依赖，用 `@文件#章节` 引用处理方法。
2. 在 `events.json` 里将某个源的事件映射到流程步骤。推送来源的条目同时给出完成事件。
3. 用 `check` 检查配置，再用 `test` 运行填写好的离线用例。用 `check --probe` 查询来源并预览待办，用 `explain` 和 `replay` 检查规则效果。

接入 GitHub 一类需要主动查询的管理目标时，在 `control.py` 注册查询适配器及该来源共用的状态函数。对派发或跟踪有专门规则的步骤，可用 `@controller.condition` 和 `@controller.track` 编写判断。[事件映射与应用接口](docs/design.md#eventsjson)

框架统一处理持久接收、游标、去重、挂起待办、提醒和短通知。

## 三个模拟应用

[运行模拟场景](examples/scenarios/README.md)可以试用 GitHub 协同开发、客服工单和私人助理。
三个应用独立定义流程，共用同一个可通过命令行或本地 HTTP 访问的虚拟管理目标。

## 架构与验证

[程序架构](docs/architecture.md)包含运行时序、事件协议、存储与恢复策略。
[应用层协议说明](docs/application-protocol.md)列出应用接口和测试数据标准。
[应用层测试指南](docs/application-testing.md)说明怎样从 `init` 开始编写和运行用例。
[设计思想](docs/design-rationale.md)解释 Loop、Workflow 和 Skill 的分工。
[GitHub 协作配置](docs/github-collaboration.md)说明本仓库的角色、控制标签、监听和复用方法。
[GitHub App 配置](apps/github/config/app-setup.md)说明各角色的 App 权限、私钥和使用方法。
[本地部署](docs/deployment.md)说明 Codex 通知工具的安装、监听恢复和维护命令。
[会话权限](apps/github/config/permissions.md)说明联网审批及 Codex 和 Claude Code 的可选放行示例。
[第三方部署演练](docs/deployment-trial.md)和[安装与目录方案](docs/deployment-proposal.md)保留早期试用和设计讨论。当前操作见[本地部署](docs/deployment.md)。

本地回归覆盖独立项目接入、事件重发、恢复未写出的提示、来源失败、提醒与上报以及回放。
生产接入还需要验证实际监控转送、会话按引用读取，以及具体业务回调。

```sh
python3 -B -m unittest discover -s tests -v
```
