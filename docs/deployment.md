# 本地部署

先按[安装](../README.md#安装)配置框架，再在应用目录独立运行。一个应用通常包含 `control.py`、`workflow.md`、`events.json`、Skill、会话说明和离线用例。示例和自建应用均可放在独立目录或仓库。框架源码和它的虚拟环境无须复制进应用。

## 先检查应用

从应用目录运行。首次试用建议为监听、核对、收发事件和诊断显式使用同一状态路径。换项目或换角色时分别选一个文件。

```sh
agent-control control.py check
agent-control control.py test
agent-control control.py check --probe --state ./review.sqlite3
```

`check` 检查配置，`test` 运行应用用例。`check --probe` 会读取实际查询源并预览通知，运行前先核对配置的目标。查询来源在事件表中用字符串引用步骤，把完成判断交给来源的状态函数。推送来源用包含 `step` 和 `done` 的对象。[事件表的两种写法](application-protocol.md#事件表与输入)

接受推送的起始应用见 [README](../README.md#在一个新项目里试用)，自定义查询源见[应用层测试指南](application-testing.md#替换外部输入)。

## 在 Codex 会话接收通知

`codex-monitor` 在独立的公开仓库发布。它需要 Python 3.9 或以上及支持 `codex queue --resume` 的 Codex CLI。已登录的 Codex CLI 可用 `codex queue --help` 核对该选项。

```sh
git clone https://github.com/ccx-lang/codex-monitor.git
mkdir -p "$HOME/.local/bin"
install -m 755 codex-monitor/codex-monitor "$HOME/.local/bin/codex-monitor"
export PATH="$HOME/.local/bin:$PATH"
codex-monitor --help
```

在应用目录打开 Codex 会话，让它读 `rule.md` 并运行监听。示例用独立的状态路径，推送 HTTP 事件的应用可在末尾加 `--listen 8765`。

```sh
codex-monitor --watch --name '项目待办' -- agent-control control.py --state ./review.sqlite3
```

从另一个终端启动监控时，用 `--thread` 指定目标 Codex 会话。会话忙时，消息排队等当前回合结束。收到通知后，按 `step` 读取流程步骤和 Skill，再用 `task` 字段核对任务。用启动时打印的 `kill -TERM PID` 停止监控。工具在系统临时目录建独立的 `codex-monitor-*` 目录，启动时打印命令日志和转送日志路径。安装、转送及后台会话设置见 [codex-monitor 使用说明](https://github.com/ccx-lang/codex-monitor/blob/main/README.zh-CN.md)及 [Codex CLI 命令参考](https://learn.chatgpt.com/docs/cli/reference#codex-queue)。

Claude Code 可让 Monitor 直接运行 `agent-control control.py --state ./review.sqlite3`。没有监控工具时，可由会话直接运行一次 `agent-control control.py wait --timeout 30 --state ./review.sqlite3`。它会等下一条通知或超时返回 3。

对文档审核示例，以 `--listen 8765` 启动后，可从本机另一个终端向它发送以下请求。后续审核使用新的事件 ID 和业务键。

```sh
curl -fsS -H 'Content-Type: application/json' --data-binary \
  '{"version":1,"source":"documents","id":"req-http-1","type":"document.review_requested","data":{"key":"review-http-1","path":"brief.md"}}' \
  http://127.0.0.1:8765/events
```

审核完成后向同一监听发送完成事件，沿用 `data.key`，并为完成事件使用自己的 `id`。监听下一轮检查后，用 `agent-control control.py task ID --state ./review.sqlite3` 核对任务是否为 `done`，其中 `ID` 取通知中的 `task`。

```sh
curl -fsS -H 'Content-Type: application/json' --data-binary \
  '{"version":1,"source":"documents","id":"done-http-1","type":"document.reviewed","data":{"key":"review-http-1"}}' \
  http://127.0.0.1:8765/events
```

## 重启与排错

继续处理应用待办时，用同一命令和同一 `--state` 路径重启。状态库保留已读取事件、待办和查询进度。默认状态位置取决于 Git 检出和角色，跨目录、跨机器部署时先确认要继续使用哪个状态库。[默认路径和恢复约定](architecture.md#存储与进程边界)

### 检查监听状态

用监听实际使用的状态文件执行以下检查。首行的 `./review.sqlite3` 是文档审核示例，GitHub 角色使用[运行监听](github-collaboration.md#运行监听)确认的路径。命令只检查已有锁，输出 `running PID` 或 `stopped`。锁文件可能在停止后仍然存在，是否持锁才表示有没有进程运行。启动时遇到 `controller is already running`，沿用现有监听。

```sh
python3 -B - ./review.sqlite3 <<'PY'
import fcntl
from pathlib import Path
import sys

lock = Path(sys.argv[1]).resolve().with_suffix(".lock")
try:
    file = lock.open()
except FileNotFoundError:
    print("stopped")
else:
    with file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            print("running", file.read().strip() or "unknown")
        else:
            print("stopped")
PY
```

核对交接时先用 `pending` 读取原待办。计划重启可给 `watch` 加 `--no-recovery`，避免补发已知活动任务的恢复提示。未交付的通知仍会发送。默认重启则会生成 `recovery`，对应的 `task` ID 与原待办相同。

| 看到的情况 | 检查命令或位置 |
| --- | --- |
| 启动报错 | `agent-control control.py check` 检查流程和事件映射。源有状态时再用 `check --probe` 看读取错误 |
| 已发事件但没有待办 | 让监听完成一次检查，再用 `agent-control control.py explain --state ./review.sqlite3` 看当前步骤的原因，将 `explain` 换成 `pending` 查看未完成任务 |
| 监控日志有 JSON，Codex 会话没有收到 | 核对会话和监控的诊断日志，确认 Codex CLI 支持队列及目标会话可用 |
| 待办仍在进行 | 用 `agent-control control.py task ID --state ./review.sqlite3` 读取业务键，再核对完成事件或查询结果 |

## 更新与卸载

先停止本应用的监听，保留应用目录和状态文件。回到框架源码目录更新。从选定提交导出一份干净的源码再安装，已有检出的 `build/` 有可能含其他版本的模块。固定版本或回退时，将 `revision` 改为目标提交。

```sh
git pull --ff-only
revision=$(git rev-parse HEAD)
install_source=$(mktemp -d)
git archive "$revision" | tar -x -C "$install_source"
"$HOME/.local/share/agent-control/venv/bin/python" -m pip install --force-reinstall "$install_source"
```

记录 `revision` 便于核对安装的代码。安装完成后可删除临时导出目录。在应用目录运行 `check` 和 `test` 后，用原状态文件重启监听。更新 `codex-monitor` 时，在它自己的检出中更新，再按上面的安装步骤复制可执行文件。

卸载前先停止使用该安装的监听，并决定是否要保留应用配置和状态。以下只卸载虚拟环境里的框架包。

```sh
"$HOME/.local/share/agent-control/venv/bin/python" -m pip uninstall agent-control
```

应用目录、状态库、App 私钥和 Codex 会话各自保留。确认不再需要时可以单独归档或移除。若该安装的 `codex-monitor` 也无人使用，可移除安装目录下的 `codex-monitor` 文件。
