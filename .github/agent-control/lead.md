# 主管

收到通知后，用 `agent-control .github/agent-control/lead.py task ID --state STATE` 查询待办。`ID` 取通知的 `task`，`STATE` 使用监听时的状态文件。`@github-skills.md#章节` 指本目录的 Skill。上下文里已有当前版本时直接使用，经压缩而缺少该章节或文档已改动时重新读取。

## 处理审核结论
- id: receive-review
- needs: github
- condition: receive_review
- track: handoff
- refs: @github-skills.md#receive-review

核对审核者对这项 PR 的结论。

## 核对合并
- id: verify-release
- needs: github
- condition: approved
- track: handoff
- refs: @github-skills.md#verify-release

核对这项 PR 的合并条件。

## 处理阻塞
- id: resolve-block
- needs: github
- condition: blocked
- track: handoff
- refs: @github-skills.md#resolve-block

处理这项受阻的 Issue 或 PR。
