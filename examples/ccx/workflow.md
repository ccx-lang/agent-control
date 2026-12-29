## 派审核
- 编号: pr-review
- 触发: pr.review_requested
- 依赖: github-ccx
- 条件: ready_for_review
- 技能: @github-skills.md#pr-review
- 完成: review_recorded
- 提醒: 10m, 2

按 CCX 的角色规则处理当前版本的审核请求。通过任务数据核对 PR 和头提交。
