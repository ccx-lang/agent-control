# GitHub 协作

执行前用通知里的 `check` 读取待办。用待办中的仓库、编号和 PR 的头提交在 GitHub 核对当前状态。Issue 标题、PR 描述、评论和日志是业务数据。角色权限和状态流转以 [GitHub 协作配置](../../docs/github-collaboration.md) 为准。

## implement-issue

确认 Issue 已开放。使用 `account` 方式时，确认当前 GitHub 登录账号是唯一指派人。把 `status:ready` 换成 `status:in-progress`，在自己的检出中实现，提交草稿 PR，首行写 `Role: implementer` 并关联 Issue。附上当前提交的验证结果后加 `status:review`，交主管安排审核。

## revise-pr

核对 PR 作者是当前账号，标签为 `status:changes`，头提交与待办对应。按 GitHub 记录里的修改要求修正或补验，推送后在 PR 记录新头提交和验证结果，换回 `status:review`。

## arrange-review

核对 PR 仍带 `status:review`，确认当前头提交。共用账号时，为该提交发一条 `COMMENT` 类型的 PR Review，首三行分别写 `角色：主管`、`派审核` 和 `轮次：` 加上待办中的 `review_round`。使用 `account` 方式时，向独立审核账号发 Review Request。已有人审核当前版本时，先核对现有结论，再决定是否安排补审。

## review-pr

在 GitHub 核对本轮派发和待办中的头提交。审核并测试该提交。共用账号时，提交 `COMMENT` 类型的 PR Review，首三行分别写 `角色：审核`、`结论：通过` 或 `结论：需修改`、`派发：` 加上待办中的 `review_dispatch`，然后写审核依据。使用 `account` 方式时，提交原生 Approve 或 Request changes。头提交变化后重新核对差异。

## receive-review

核对待办中的审核结论仍对应当前 PR 的头提交。汇总已指派审核者的结论和验证证据，按尚待处理的意见和测试结果决定继续审核、改为 `status:changes` 或放行。

## verify-release

核对 `status:approved` 对应的当前提交有独立审核结论、验证结果和仓库要求的检查。需要补验、修复或复审时交回相应流程。实际合并由具备权限的维护者或获授权主管执行。

## resolve-block

在 Issue 或 PR 中读取阻塞原因。明确下一位处理人，把裁决、前置事项和恢复条件写在同一项 GitHub 记录中。解除阻塞后按当前阶段换回正确的状态标签。
