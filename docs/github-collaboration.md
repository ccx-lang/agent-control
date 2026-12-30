# GitHub 协作配置

本仓库默认沿用 CCX 的共用账号协作方式。不同电脑上的主管、实现者和审核者各自运行 Agent 会话，用 GitHub 状态标签和带角色签名的 PR Review 交接。各机器保留自己的 SQLite 状态库，交接结果以 GitHub 为准。 [CCX 协作约定](https://github.com/ccx-lang/ccx/blob/main/docs/collaboration/README.md)

## 控制标签

每个 Issue 或 PR 同时最多使用一个 `status:` 标签。换状态时移除旧标签。常规分类标签可以并存。

| 标签 | 对象 | 设置人 | 下一位处理人及含义 |
| --- | --- | --- | --- |
| `status:ready` | Issue | 主管 | 实现者接手后换为 `status:in-progress` |
| `status:in-progress` | Issue | 实现者 | 原实现者继续工作。重新上线时可恢复同一个待办 |
| `status:review` | PR | 实现者 | 主管核对范围和测试证据，再为当前头提交派发审核 |
| `status:changes` | PR | 主管 | PR 作者处理修改、补验或主分支同步，再发起新一轮审核 |
| `status:approved` | PR | 主管 | 已放行，等待具备权限的人核对当前提交和合并条件 |
| `status:blocked` | Issue、PR | 主管或实现者 | 主管核对原因和下一位处理人。评论写明恢复条件 |

对象与标签类型不匹配或同时带多个 `status:` 标签时，先在 GitHub 修正标签。返工 PR 归作者处理，正文首行写 `Role: implementer` 或 `角色：实现`。

## 跨电脑交接

1. 主管、实现者和审核者在各自电脑用 `gh` 登录同一个 GitHub 账号。通过 `AGENT_CONTROL_ROLE` 选择各自的角色。一个仓库的每个角色只运行一个活跃会话。
2. 主管在 Issue 写明范围和验收条件，加 `status:ready`。实现者在自己的检出开始工作，换为 `status:in-progress`，创建关联 Issue 的草稿 PR。
3. 实现者在 PR 上记录头提交和当前测试结果，加 `status:review`。主管按下方格式为该头提交提交一条派发审核的 PR Review。审核会话读到这条 Review 后接手。可用 Codex 多 Agent 并行核对测试和行为，结果注明 PR、头提交、命令和结论。
4. 审核者为同一提交和派发提交审核结论。主管收到待办后核对结论，换为 `status:changes` 或 `status:approved`。头提交变化后需要新的派发和审核。审核同一头提交时，主管也可以提交新的派发以开始下一轮。
5. 当前仓库按 [AGENTS.md](../AGENTS.md#测试) 记录 Python 3.9 和当前版本的单测及演示结果。维护者或获授权的主管核对这些结果、GitHub 已启用的检查及审核结论后合并。共用账号下的审核评论用于流程交接，GitHub 要求的批准仍须由具备资格的独立账号提交。

共用账号时，派发 Review 的首三行依次是 `角色：主管`、`派审核`、`轮次：` 加待办中的 `review_round`。结论 Review 的首三行依次是 `角色：审核`、`结论：通过` 或 `结论：需修改`、`派发：` 加待办中的 `review_dispatch`。后续行写依据。两个编号把审核绑定到当前标签和具体派发，即使两轮发生在同一秒，也能区分。

提交 Review 时，`body` 指向包含角色签名和说明的文本文件，`head` 是已核对的提交 SHA。

```sh
gh api --method POST "repos/$AGENT_CONTROL_REPO/pulls/$pr/reviews" \
  -f event=COMMENT -f "commit_id=$head" -F "body=@$body"
```

如果每位参与者都有独立的 GitHub 账号，各机器统一设置 `AGENT_CONTROL_HANDOFF=account`。主管在开放 Issue 前唯一指派一个实现者，用 GitHub Review Request 指定审核者。审核者对当前提交提交原生的 Approve 或 Request changes。换负责人时先撤回旧指派，再指派新负责人。两种方式共用相同的控制标签。

## 运行监听

在各自的检出安装本项目的 `agent-control` 命令入口。用 `gh api user --jq .login` 确认当前 GitHub 登录账号。选择与自己任务相符的角色。

```sh
export AGENT_CONTROL_REPO=ccx-lang/agent-control
export AGENT_CONTROL_ROLE=implementer   # lead、implementer 或 reviewer
export AGENT_CONTROL_HANDOFF=shared     # 各自使用独立账号时设为 account
login="$(gh api user --jq .login)"
state="$HOME/.local/state/agent-control/$AGENT_CONTROL_REPO/$login-$AGENT_CONTROL_ROLE-$AGENT_CONTROL_HANDOFF.sqlite3"

agent-control .github/agent-control/control.py check
agent-control .github/agent-control/control.py check --probe --state "$state"
agent-control .github/agent-control/control.py pending --state "$state"

codex-monitor --watch --name "GitHub 协作 $AGENT_CONTROL_ROLE" -- \
  agent-control .github/agent-control/control.py --state "$state"
```

换机器时使用相同的 GitHub 登录账号和角色，先停止自己的旧监听，再启动新监听。新状态库会从 GitHub 当前状态重建待办。历史回放和发送记录仍留在原机器。对没有后台监控的会话可以用 `agent-control .github/agent-control/control.py wait --timeout 120 --state "$state"`。

监听只分页读取 GitHub。共用账号方式只识别该账号署名、对应当前头提交且在本轮 `status:review` 后提交的审核记录。重新派发以最新的派发记录为准。独立账号方式根据标签、指派和审核请求识别轮次。通知里的 `@github-skills.md#章节` 相对于 [.github/agent-control](../.github/agent-control/) 解析。收到通知后，先运行其中的核对命令，再与 GitHub 当前状态核对。修改标签、评论、开 PR 和合并由处理该待办的会话操作。

## 复用到其他仓库

复制本页、[.github/labels.json](../.github/labels.json) 和 [.github/agent-control](../.github/agent-control/)，保留相对目录。用目标仓库的维护账号执行以下命令，只应用清单中的六个标签。启动监听时设置 `AGENT_CONTROL_REPO`，再按目标仓库的规则调整本页和 Skill 中的角色权限及测试门禁。

```sh
repo=ccx-lang/agent-control   # 复用时替换为目标 OWNER/REPO
python3 -B - "$repo" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

for label in json.loads(Path(".github/labels.json").read_text(encoding="utf-8")):
    subprocess.run(
        ["gh", "label", "create", label["name"], "--repo", sys.argv[1], "--force",
         "--color", label["color"], "--description", label["description"]],
        check=True,
    )
PY
gh label list --repo "$repo" --search 'status:' --json name,color,description
```

采集接口见 [GitHub Issue 事件](https://docs.github.com/en/rest/issues/events#list-issue-events)和 [PR 列表](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests)。标签同步命令见 [GitHub CLI 手册](https://cli.github.com/manual/gh_label_create)。
