# 实现者

收到通知后，用 `agent-control .github/agent-control/implementer.py task ID --state STATE` 查询待办。`ID` 取通知的 `task`，`STATE` 使用监听时的状态文件。`@github-skills.md#章节` 指本目录的 Skill。上下文里已有当前版本时直接使用，经压缩而缺少该章节或文档已改动时重新读取。

## 实现 Issue
- id: implement-issue
- needs: github
- condition: ready
- track: handoff
- refs: @github-skills.md#implement-issue

领取并实现这项 Issue。

## 修改 PR
- id: revise-pr
- needs: github
- condition: changes
- track: handoff
- refs: @github-skills.md#revise-pr

修正这项被退回的 PR。

## 停止工作
- id: stop-work
- needs: github
- condition: withdrawn
- track: handoff
- refs: @github-skills.md#stop-work

停止这项已撤回的工作并确认。
