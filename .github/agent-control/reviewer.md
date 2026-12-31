# 审核者

进入目标检出后，先按[运行监听](../../docs/github-collaboration.md#运行监听)选择 `role=reviewer` 并检查状态。首次用 Codex 的 `codex-monitor` 或 Claude Code 的 Monitor 启动 `reviewer.py`。已运行就沿用，接续职责时按同一说明用原状态库重启。

收到通知后，按 `message.repo` 选定检出和该监听的状态库。进入该检出后，按 `step` 引用定位本目录的流程步骤，再从该步骤的 `refs` 找到 Skill。流程步骤和 Skill 的当前版本已在上下文中时直接使用，缺少或已改动时重新读取。

用 `agent-control .github/agent-control/reviewer.py task ID --state STATE` 查询待办。`ID` 取通知的 `task`，`STATE` 沿用该仓库监听的状态文件。确认待办的 `data.repo` 与通知一致，再按 Skill 执行。

## 审核 PR
- id: review-pr
- needs: github
- refs: @github-skills.md#review-pr

审核这项 PR 的当前版本。
