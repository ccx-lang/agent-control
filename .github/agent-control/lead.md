## 处理审核结论
- id: receive-review
- needs: github
- condition: receive_review
- track: handoff
- refs: @github-skills.md#receive-review

核对审核者对待办中 PR 的结论，`N` 是它的编号。

- 放行：`python3 .github/agent-control/act.py lead release N`
- 退回修改：`python3 .github/agent-control/act.py lead return N --body-file FILE`

## 核对合并
- id: verify-release
- needs: github
- condition: approved
- track: handoff
- refs: @github-skills.md#verify-release

核对待办中已放行的 PR，`N` 是它的编号。

- 合并并收尾：`python3 .github/agent-control/act.py lead merge N --body-file FILE`
- 还需修改：`python3 .github/agent-control/act.py lead return N --body-file FILE`

## 处理阻塞
- id: resolve-block
- needs: github
- condition: blocked
- track: handoff
- refs: @github-skills.md#resolve-block

处理待办中受阻的 Issue 或 PR，`N` 是它的编号。

- 恢复工作：`python3 .github/agent-control/act.py lead unblock N --to STATUS --body-file FILE`
- 撤回事项：`python3 .github/agent-control/act.py lead cancel N --body-file FILE`
