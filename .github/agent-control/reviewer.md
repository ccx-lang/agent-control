# 审核者

收到通知后，用 `agent-control .github/agent-control/reviewer.py task ID --state STATE` 查询待办。`ID` 取通知的 `task`，`STATE` 使用监听时的状态文件。`@github-skills.md#章节` 指本目录的 Skill。上下文里已有当前版本时直接使用，经压缩而缺少该章节或文档已改动时重新读取。

## 审核 PR
- id: review-pr
- needs: github
- condition: review
- track: handoff
- refs: @github-skills.md#review-pr

审核这项 PR 的当前版本。
