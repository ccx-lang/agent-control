# 模拟应用会话规则

从 `examples/scenarios/` 选择 `github.py`、`support.py` 或 `personal.py`。控制器与虚拟目标命令共用 `AGENT_CONTROL_DEMO_DB` 指向的同一份数据库。各场景用独立的控制器状态文件。先用 `agent-control github.py status --state ./github.sqlite3` 检查监听，已运行就沿用。其他场景使用各自的入口与状态文件。

Codex 用以下命令启动 GitHub 模拟场景。Claude Code 用 Monitor 运行 `agent-control github.py watch --state ./github.sqlite3`。另外两个场景使用相应的入口、状态文件和监控名。

```sh
codex-monitor --watch --name "模拟 GitHub 协作" -- agent-control github.py watch --state ./github.sqlite3
```

接续场景工作时用同一个入口和状态文件重启。计划重启前用 `pending` 核对待办，并给 `watch` 加 `--no-recovery`。

收到 JSON 提示后，按 `step` 指向的 `@文件#章节` 定位流程步骤，再从步骤的 `技能` 取得 Skill 引用。上下文里已有当前版本时直接使用，缺少章节或文档改动后按引用重新读取。
通知的 `message.record` 是模拟目标的记录号，客服场景使用 `message.ticket`。用 `agent-control github.py task ID --state ./github.sqlite3` 查询业务事实，`ID` 取通知的 `task`，入口和状态文件沿用监听设置。

Agent 操作虚拟目标时使用本目录的 `python3 virtual_target.py` 命令。默认参与者是
`agent`。模拟 CI、模拟客户确认和模拟所有者批准由演示者另行操作。Agent 收到暂时没有
可执行步骤的结果时，可以结束回合并等待下一条通知。
