## 审核 PR
- id: review-pr
- needs: github
- condition: review
- track: handoff
- refs: @github-skills.md#review-pr

审核待办中的 PR，`N` 是它的编号，`SHA` 是待办中的头提交 `head`。

- 通过：`python3 .github/agent-control/act.py reviewer approve N --head SHA --body-file FILE`
- 需修改：`python3 .github/agent-control/act.py reviewer request-changes N --head SHA --body-file FILE --comments COMMENTS.json`
