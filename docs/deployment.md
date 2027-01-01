# 本地部署

先按[安装](../README.md#安装)配置框架，再在应用目录独立运行。一个应用通常包含 `control.py`、`workflow.md`、`events.json`、Skill、会话说明和离线用例。示例和自建应用均可放在独立目录或仓库。框架源码和它的虚拟环境无须复制进应用。

## 应用安装与更新

`agent-control apps list` 列出随工具包发布的应用名称、版本、用途和框架最低版本。框架版本不足时，应用安装会说明当前版本和所需版本。`agent-control apps install github` 把所选应用的默认配置和指南写到当前检出的 `.agent-control/github/`，并打印下一步。应用程序继续从 uv 工具环境载入。重复安装时会显示已有配置。

项目安装记录 `.installed.json` 保存应用名称、已安装版本和模板指纹，可以随配置提交。更新会保留仅由项目改过的文件，也会更新项目未改过的文件。项目和上游同时改过的文件会列为冲突。更新 GitHub 工具与配置的顺序，以及冲突合并方式，见[更新 GitHub 应用](../.agent-control/github/README.md#更新-github-应用)。

支持部署副本的应用用 `agent-control apps deploy APP` 从发布分支获取配置，用 `agent-control apps status APP` 查看生效目录、发布提交和配套的程序版本。默认数据目录为 `~/.local/share/agent-control/deployments/`，可用检出之外的 `XDG_DATA_HOME` 指定数据目录。框架按应用及目标隔离副本，启动时核对精确安装来源。普通模板安装和特意运行的离线用例继续读取维护检出的配置。 [GitHub 部署步骤](../.agent-control/github/README.md#部署发布版本)

本机程序与发布指定的版本不符且无法通过校验时，部署会报告配置错误、所需版本和安装命令。按错误提示安装指定版本，再运行部署校验。校验失败时原部署继续生效。

部署后，预览、离线测试及 `apps update`、`apps template` 默认使用目标项目的部署程序。指定角色运行预览或离线测试时，优先使用角色正在使用的部署。命令仍作用于当前检出，预览仍读取其中的未发布配置。转交到部署程序时，使用该安装自己的 Python 导入路径。准备升级时，使用候选程序加 `--use-invoked-program`，并在标准错误核对程序版本和完整提交。安装、更新及冲突提示中的后续命令会指向处理本次配置的程序。[GitHub 应用升级步骤](../.agent-control/github/README.md#更新-github-应用)

纳入 `apps/` 的应用在自己的目录内维护程序、`config/` 模板、指南和完整的离线测试数据，不从其他应用导入代码。其 `app.json` 声明与目录一致的 `name`、独立的 `version`、用途 `description`、框架最低版本 `requires_framework`、指南 `guide` 和安装后提示 `setup`。提示可用 `{program}` 引用本次调用的程序，路径由框架按 shell 命令转义。版本写成 `major.minor.patch`。模板发生变化时提升应用版本。这些应用可以从空检出安装后运行离线检查。学习用的独立例子放在 `examples/`。自己维护业务代码时，按 `init` 的约定维护控制器、流程和测试。

### 发布源接口

要让运行中的角色接收新版，请实现[应用发布协议](application-protocol.md#发布与运行中更新)，然后运行 `agent-control apps test-publication APP` 验收。可参考[虚拟场景的发布更新验收](../examples/scenarios/README.md#发布更新验收)。

## 先检查应用

从应用目录运行。首次试用建议为监听、核对、收发事件和诊断显式使用同一状态路径。换项目或换角色时分别选一个文件。

```sh
agent-control control.py check
agent-control control.py test
agent-control control.py check --probe --state ./review.sqlite3
```

`check` 检查配置，`test` 运行应用用例。`check --probe` 会读取实际查询源并预览通知，运行前先核对配置的目标。查询来源在事件表中用字符串引用步骤，把完成判断交给来源的状态函数。推送来源用包含 `step` 和 `done` 的对象。[事件表的两种写法](application-protocol.md#事件表与输入)

接受推送的起始应用见 [README](../README.md#在一个新项目里试用)，自定义查询源见[应用层测试指南](application-testing.md#替换外部输入)。

首次克隆、安装或查询遇到网络权限错误时，按所用客户端查看[会话权限](../.agent-control/github/permissions.md)。

## 在 Codex 会话接收通知

`codex-monitor` 在独立的公开仓库发布。它需要 Python 3.9 或以上及支持 `codex queue --resume` 的 Codex CLI。已登录的 Codex CLI 可用 `codex queue --help` 核对该选项。

```sh
git clone https://github.com/ccx-lang/codex-monitor.git
mkdir -p "$HOME/.local/bin"
install -m 755 codex-monitor/codex-monitor "$HOME/.local/bin/codex-monitor"
export PATH="$HOME/.local/bin:$PATH"
codex-monitor --help
```

在应用目录打开 Codex 会话，让它读 `rule.md`。会话运行监控时，单独请求批准下面这条命令在沙箱外执行。`codex-monitor` 调用的 `codex queue` 需要访问本机 Codex 会话数据库。在工作区沙箱中即使控制器可以打开项目状态库，投递也可能因无法打开 Codex 数据库而失败。[Codex 沙盒与审批](https://learn.chatgpt.com/docs/sandboxing)

```sh
codex-monitor --watch --name '项目待办' -- agent-control control.py watch --state ./review.sqlite3 --announce-ready
```

如果会话无法申请这条命令在沙箱外执行，由操作人员从应用目录的普通终端运行同一条命令，在 `--` 之前加 `--thread` 和目标会话的 ID。会话连接到显式指定的 App Server 时，同时加 `--remote` 和同一个地址。推送 HTTP 事件的应用可在控制器命令末尾加 `--listen 8765`。

`watch --announce-ready` 在取得状态锁、并完成本地入口的启动后，写出一行 `{"kind":"listener_ready","pid":12345}`，其中 `pid` 为控制器进程。启动监控后记下监控 PID 和日志路径。本回合最多用 10 秒检查启动输出中标为 `Monitor log` 的转送日志。确认本次 `listener_ready` 对应的 `Queued message` 后结束回合，等待通知。通知到达会话后，用同一状态文件的 `status` 核对控制器 PID，一致后报告就绪。

若转送日志出现 `codex queue exited with status`，在本回合报告具体错误、日志位置和恢复方法。遇到 `unable to open database file` 时，停止监控，按上文审批方式或从普通终端重启。显式指定的 App Server 无法连接时，核对服务是否运行，改用它实际监听的 `--remote` 地址。10 秒内未能确认入队时，在本回合说明投递尚未确认，并给出转送日志的位置。

处理监控工具的 `stdout` 通知时，从其中的 JSON 行取出 `step` 和 `task`。先读取对应的流程步骤和 Skill，再核对该任务。监控工具的 `exit` 和 `stopped` 消息用于排查进程状态。

关闭 Codex 终端窗口后，后台监控和控制器可能继续运行。先用启动时打印的 `kill -TERM PID` 停止监控，确认它已退出，再关闭 Codex 会话或 App Server。App Server 已关闭且监控仍在重试投递停止消息时，对同一个监控 PID 再发一次 `SIGTERM`，然后确认它已退出。工具在系统临时目录建独立的 `codex-monitor-*` 目录，启动时打印命令日志和转送日志路径。安装、转送及后台会话设置见 [codex-monitor 使用说明](https://github.com/ccx-lang/codex-monitor/blob/main/README.zh-CN.md)及 [Codex CLI 命令参考](https://learn.chatgpt.com/docs/cli/reference#codex-queue)。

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

用监听实际使用的状态文件执行以下命令。GitHub 角色的状态路径见[角色监听指南](../.agent-control/github/listener.md#确认状态)。

```sh
agent-control control.py status --state ./review.sqlite3
```

输出包含状态库的绝对路径 `state`、布尔值 `running` 和持锁进程的 `pid`，未知 PID 显示为 `null`。命令只读已有锁。即使锁文件仍然存在，只要锁已释放，`running` 就是 `false`。启动时遇到 `controller is already running`，沿用现有监听。

接管时先核对现有监控属于哪个会话。找不到原监控 PID 时，用 `ps -ww -p PID -o ppid=,command=` 查看 `status` 返回的控制器 PID 的父进程，再用 `ps -ww -p PPID -o pid=,command=` 核对该父进程是否为对应的 `codex-monitor`。控制器已经退出但监控仍在重试时，可用 `ps -ww -Ao pid=,command=` 找到启动参数里对应的仓库、角色及日志路径。确认接管后，只停止核对过的监控，用原状态库重启。

核对交接时先用 `pending` 读取原待办。需要会话接到恢复提示时，用原状态文件启动 `watch`。它向会话发送 `kind: recovery`，沿用原待办的 `task` ID。单次 `wait` 等待新通知，查找已经交付的待办用 `pending` 或 `task ID`。

会话已经知道哪些工作还在进行时，可以给 `watch` 加 `--no-recovery`。未交付的通知仍会发送。

| 看到的情况 | 检查命令或位置 |
| --- | --- |
| 启动报错 | `agent-control control.py check` 检查流程和事件映射。源有状态时再用 `check --probe` 看读取错误 |
| 已发事件但没有待办 | 让监听完成一次检查，再用 `agent-control control.py explain --state ./review.sqlite3` 看当前步骤的原因，将 `explain` 换成 `pending` 查看未完成任务 |
| 控制器在运行，Codex 会话没收到启动通知 | 查看监控工具打印的转送日志。若 `codex queue` 报 `unable to open database file`，停止该监控，再请求在沙箱外运行同一条启动命令，或从普通终端以 `--thread` 启动。若投递到了别的会话，核对会话 ID |
| 待办仍在进行 | 用 `agent-control control.py task ID --state ./review.sqlite3` 读取业务键，再核对完成事件或查询结果 |

## 更新与卸载

GitHub 应用按[更新 GitHub 应用](../.agent-control/github/README.md#更新-github-应用)维护。框架的固定提交安装和核对方法也可用于自建应用。[安装指定版本](../.agent-control/github/README.md#安装指定版本)

自建应用使用框架的新版本前，记录状态路径及 `pending` 中的未完成任务，停止监听并备份状态。用未固定提交的来源安装时，可更新工具包后用原路径启动，核对监听状态和原待办。

```sh
uv tool upgrade agent-control
agent-control --version
```

使用已安装的框架但自行维护应用程序时，应用的 Python 代码由其维护者更新。更新 `codex-monitor` 时，按该工具的安装说明操作。卸载用 `uv tool uninstall agent-control`，应用配置和状态库留在各自的目录。
