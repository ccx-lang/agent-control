# 审核者

进入目标检出后，按[运行监听](listener.md)选择 `ROLE=reviewer` 并检查状态。首次用 Codex 的 `codex-monitor` 或 Claude Code 的 Monitor 启动 `reviewer` 角色控制器。已运行就沿用，接续职责时按同一说明用原状态库重启。

收到通知后，按 `message.repo` 选定检出和该监听的状态库。进入该检出后，按 `step` 引用定位本目录的流程步骤，再从该步骤的 `refs` 找到 Skill。流程步骤和 Skill 的当前版本已在上下文中时直接使用，缺少或已改动时重新读取。

用 `agent-control apps run github role reviewer task ID --state STATE` 查询待办。`ID` 取通知的 `task`，`STATE` 沿用该仓库监听的状态文件。确认待办的 `data.repo` 与通知一致，再按 Skill 执行。

启用[草稿放行](app-setup.md#草稿放行)时，收到待办后照常审核草稿，保持草稿状态直到主管放行。

## 审核 PR
- id: review-pr
- needs: github
- refs: @github-skills.md#review-pr

审核这项 PR 的当前版本。

## 查看新评论
- id: read-comment
- needs: github-comments
- condition: comment_candidates
- on: github.comment
- notify_only: true
- refs: @github-skills.md#read-comment

核对评论的位置和作者，按当前角色处理。继续原有工作。
