# 模拟应用会话规则

选择 `github.py`、`support.py` 或 `personal.py`。用 Monitor 启动对应控制器。
控制器与虚拟目标命令共用 `AGENT_CONTROL_DEMO_DB` 指向的同一份数据库。
在 Codex 中可以运行下列命令，将 `github.py` 和状态文件替换为本次选择的场景。

```sh
codex-monitor --watch --name "模拟 GitHub 协作" -- agent-control github.py --state ./github.sqlite3
```

收到 JSON 提示后，运行 `check` 字段中的命令。任务提示会查询待办，再使用任务中原样传来的 `@文件#章节`。
`backlog` 提示会运行 `explain`，查看对应事件源的积压情况。
如果对应章节已经在上下文中，直接遵守。
若缺少正文，使用文件工具自行读取该章节。任务的数据字段提供模拟目标的记录号和业务事实。

Agent 操作虚拟目标时使用本目录的 `python3 virtual_target.py` 命令。默认参与者是
`agent`。模拟 CI、模拟客户确认和模拟所有者批准由演示者另行操作。Agent 收到暂时没有
可执行步骤的结果时，可以结束回合并等待下一条通知。
