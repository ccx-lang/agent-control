# GitHub 协作配置

主管、实现者和审核者各用一个 GitHub App 操作仓库。状态标签决定轮到谁，App 的登录名证明是谁开的 PR、给的结论。各角色在自己的会话里运行监听，只通过 GitHub 交接。

App 的创建、权限和私钥见 [GitHub App 配置](github-app-setup.md)，每一步的做法见 [Skill](../.github/agent-control/github-skills.md)。

## 角色

| 角色 | 登录名 | 职责 |
| --- | --- | --- |
| 主管 `lead` | `ccx-agent-lead[bot]` | 写 Issue、放行或退回、处理阻塞、合并 |
| 实现者 `implementer` | `ccx-agent-implementer[bot]` | 领取 Issue、推送分支、开 PR、处理退回 |
| 审核者 `reviewer` | `ccx-agent-reviewer[bot]` | 审核 PR，用 Approve 或 Request changes 给结论 |

GitHub 不能把 Issue 指派给 App，发给 App 的 Review Request 会被忽略，所以分派只看标签。每个角色同时只运行一个会话。

监听只认审核者 App 在本轮 `status:review` 之后、针对当前头提交给出的结论。其他账号的审核不会触发放行，实现者也只收到自己 App 所开 PR 的退回。

## 控制标签

每个 Issue 或 PR 同时最多带一个 `status:` 标签，换状态时移除旧标签。

| 标签 | 对象 | 设置人 | 收到通知的角色 |
| --- | --- | --- | --- |
| `status:ready` | Issue | 主管 | 实现者，可以领取 |
| `status:in-progress` | Issue | 实现者 | 实现者，重启后接着做同一个待办 |
| `status:review` | PR | 实现者 | 审核者；给出结论后通知主管 |
| `status:changes` | PR | 主管 | 实现者 |
| `status:approved` | PR | 主管 | 主管，核对合并条件 |
| `status:blocked` | Issue、PR | 主管或实现者 | 主管 |

标签用错对象或同时带多个时，监听不派发，在 GitHub 改正后恢复。推送新提交或重新加 `status:review` 会开始新一轮审核。

## 运行监听

先按[启动角色会话](github-app-setup.md#启动角色会话)打开会话并核对，确认不会用到个人账号。在自己的检出中安装 `agent-control`，再运行自己角色的入口 `lead.py`、`implementer.py` 或 `reviewer.py`：

```sh
role=implementer   # lead、implementer 或 reviewer
control=.github/agent-control/$role.py
state="$HOME/.local/state/agent-control/ccx-lang/agent-control/$role.sqlite3"

agent-control "$control" check --probe --state "$state"

codex-monitor --watch --name "GitHub 协作 $role" -- \
  agent-control "$control" --state "$state"
```

Claude Code 用 Monitor 运行最后一行的 `agent-control` 命令。没有后台监控时，反复运行 `agent-control "$control" wait --timeout 120 --state "$state"`，退出状态 3 表示到时限仍没有通知。一次采集需要数秒，时限不要短于 30 秒，也不要超过会话前台命令的时限。通知里的 `@github-skills.md#章节` 指 `.github/agent-control/` 下的文件。

监听只读 GitHub。会话开始时用 `pending` 查看未完成的待办。换机器后，新的状态库会从 GitHub 当前状态重建待办。

## 复用到其他仓库

1. 复制 [.github/labels.json](../.github/labels.json)、[.github/agent-control](../.github/agent-control/) 和本页。
2. 把 App 安装到目标仓库。换用其他 App 时修改 `apps.json`。
3. 设置 `AGENT_CONTROL_REPO=OWNER/REPO`，用维护者的 `gh` 登录创建标签：

```sh
python3 -B - "$AGENT_CONTROL_REPO" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

for label in json.loads(Path(".github/labels.json").read_text(encoding="utf-8")):
    subprocess.run(["gh", "label", "create", label["name"], "--repo", sys.argv[1], "--force",
                    "--color", label["color"], "--description", label["description"]], check=True)
PY
```
