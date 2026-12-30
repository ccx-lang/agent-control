## 安排审核
- id: arrange-review
- needs: github
- condition: review
- track: handoff
- refs: @github-skills.md#arrange-review

核对当前 PR 的头提交，并在 GitHub 上派发审核。

## 处理审核结论
- id: receive-review
- needs: github
- condition: receive_review
- track: handoff
- refs: @github-skills.md#receive-review

核对 GitHub 上针对当前提交的结论，安排返工、继续审核或放行。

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
