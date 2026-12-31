# 运行监听

在已打开的目标仓库会话里工作。`ROLE` 取角色文档指定的 `lead`、`implementer` 或 `reviewer`。框架、监控工具和角色 App 由部署者配置。[框架与监控工具安装](README.md#准备监控工具) · [App 配置](app-setup.md)

## 确认状态

从目标检出根目录运行 `agent-control apps run github act ROLE state-path`。命令在标准输出给出状态文件，在标准错误显示仓库名 `OWNER/REPO`。已有监听时，沿用原来的 `--state` 路径，包括自定义路径。

用 `agent-control apps run github role ROLE status --state STATE` 查看监听。`running: true` 表示状态锁被占用，`pid` 是控制器进程。沿用当前监听。如果它属于另一个会话，先决定继续用原会话还是交接。`running: false` 时才启动。

## 已打开会话的密钥目录

使用自定义私钥目录时，在会话执行的每条角色命令与监听启动命令上加同一环境变量。下面以实现者为例，将 `KEY_DIR` 和 `STATE` 换成实际绝对路径。其他角色使用自己的 App 和状态库。

```sh
env AGENT_CONTROL_KEYS="KEY_DIR" agent-control apps run github role implementer check --probe --state "STATE"
env AGENT_CONTROL_KEYS="KEY_DIR" agent-control apps run github act implementer inspect N
```

Codex 把 `env AGENT_CONTROL_KEYS="KEY_DIR"` 放在 `codex-monitor` 前。Claude Code 把它放在 Monitor 的控制器命令前。下一条独立工具调用也要带上这个变量。监听已启动时，按下节用原状态库交接并重启，启动时设置的环境才会生效。

## 启动与重启

以下命令中的 `OWNER/REPO`、`ROLE` 和 `STATE` 都用刚核对过的实际值。

- **Codex** 在当前会话里运行 `codex-monitor --watch --name "GitHub 协作 OWNER/REPO ROLE" -- agent-control apps run github role ROLE watch --state "STATE"`。记录监控工具打印的 PID 和日志路径。停止时用它打印的 `kill -TERM PID`。
- **Claude Code** 用 Monitor 运行 `agent-control apps run github role ROLE watch --state "STATE"`。在 `/tasks` 查询或停止对应的 Monitor。[Claude Code Monitor](https://code.claude.com/docs/en/sandboxing#commands-that-bash-sandboxing-covers)

启动后再次用 `status` 确认 `running: true`，随后等待通知。遇到 `controller is already running` 时沿用已启动的监听。配置排错用 `agent-control apps run github role ROLE check`，需要实际查询时再加 `--probe`。

如果状态库已存在并且监听已停止，先用 `agent-control apps run github role ROLE pending --state "STATE"` 核对未完待办。接续或计划重启时沿用这个状态库，在原启动命令末尾加 `--no-recovery`，让控制器运行 `agent-control apps run github role ROLE watch --state "STATE" --no-recovery`，避免给原活动任务重复发启动提示，待发通知仍会发送。从中断后希望再次获得提示时，使用默认启动命令。`recovery` 对应原任务 ID。停用或交接时，原会话收到退出通知后保持停止，由接续会话启动。

没有后台监控时，运行 `agent-control apps run github role ROLE wait --timeout 120 --state "STATE"`。每条命令只运行一次 `wait`，时限不要短于 30 秒或超过会话前台命令的时限。退出状态 3 表示时限内没有通知。已有监听时，用 `pending` 查看待办，`wait` 会与监听争用同一个状态锁。
