## 实现 Issue
- id: implement-issue
- needs: github
- condition: ready
- track: handoff
- refs: @github-skills.md#implement-issue

领取并实现待办中的 Issue，`N` 是它的编号。

1. 领取，或确认是自己已领取的：`python3 .github/agent-control/act.py implementer claim N`
2. 在功能分支上实现、测试并提交。
3. 推送并开 PR：`python3 .github/agent-control/act.py implementer open N --base 目标分支 --title 标题 --body-file FILE`
4. 需要主管决定才能继续时，写明问题和建议：`python3 .github/agent-control/act.py implementer block N --body-file FILE`

## 修改 PR
- id: revise-pr
- needs: github
- condition: changes
- track: handoff
- refs: @github-skills.md#revise-pr

处理待办中被退回的 PR，`N` 是它的编号。

1. 在 PR 的分支上按审核意见和主管的要求修正、测试并提交。
2. 推送并再次送审：`python3 .github/agent-control/act.py implementer submit N --body-file FILE`
3. 需要主管决定才能继续时，写明问题和建议：`python3 .github/agent-control/act.py implementer block N --body-file FILE`

## 停止工作
- id: stop-work
- needs: github
- condition: withdrawn
- track: handoff
- refs: @github-skills.md#stop-work

停止待办中已撤回的 Issue 或 PR 的工作。核对并清理后确认，`N` 是事项编号。

- 确认已停止：`python3 .github/agent-control/act.py implementer stop N`
