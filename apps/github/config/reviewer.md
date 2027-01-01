# 审核者

长期负责一个仓库的审核时，在目标检出按[运行监听](listener.md)选择 `ROLE=reviewer`，启动或接续本角色的监听。由主管[按 PR 派出](listener.md#按-pr-派出审核者)时，直接按交接的仓库、PR 编号、当前头提交和审核范围执行下方的审核步骤。临时审核会话只需调用审核者命令。

收到通知后，按 `message.repo` 选定检出和该监听的状态库。进入该检出后，按 `step` 引用定位本目录的流程步骤，再从该步骤的 `refs` 找到 Skill。流程步骤和 Skill 的当前版本已在上下文中时直接使用，缺少或已改动时重新读取。

用 `agent-control apps run github role reviewer task ID --state STATE` 查询待办。`ID` 取通知的 `task`，`STATE` 沿用该仓库监听的状态文件。确认待办的 `data.repo` 与通知一致，再按 Skill 执行。

启用[草稿放行](app-setup.md#草稿放行)时，收到待办后照常审核草稿，保持草稿状态直到主管放行。

## 审核 PR
- id: review-pr
- needs: github
- refs: @github-skills.md#review-pr

审核这项 PR 的当前版本。

### 比较同步前后的补丁

按[同步目标分支](github-skills.md#update-base)核对原批准和四个提交号后，在审核工作树对照变基前后两段补丁。此命令沿用本地 Git 命令的会话审批。

```sh
git --no-replace-objects range-diff OLD_BASE..OLD_HEAD NEW_BASE..NEW_HEAD
```

核对变化的配对提交及新增、移除的提交。未配对的提交分别查看原补丁和新补丁。结合目标分支的变动与新提交的实际差异，区分补丁上下文变化、补入的项目记录、冲突解决和业务改动。 [Git range-diff](https://git-scm.com/docs/git-range-diff)

## 查看新评论
- id: read-comment
- needs: github-comments
- condition: comment_candidates
- on: github.comment
- notify_only: true
- refs: @github-skills.md#read-comment

核对评论的位置和作者，按当前角色处理。继续原有工作。
