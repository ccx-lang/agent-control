## 处理审核结论
- id: receive-review
- needs: github
- condition: receive_review
- track: handoff
- refs: @github-skills.md#receive-review

核对审核者对当前提交的结论，安排返工或放行。

## 核对合并
- id: verify-release
- needs: github
- condition: approved
- track: handoff
- refs: @github-skills.md#verify-release

核对放行依据、当前提交与合并条件。

## 处理阻塞
- id: resolve-block
- needs: github
- condition: blocked
- track: handoff
- refs: @github-skills.md#resolve-block

从 GitHub 确认阻塞原因和下一位处理人。
