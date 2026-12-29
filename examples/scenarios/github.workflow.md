## 实现 Issue
- 编号: implement-issue
- 触发: github.opened
- 依赖: github
- 条件: request_open_pr
- 完成: track_open_pr
- 技能: @github-skills.md#implement-issue

处理待办 Issue，在虚拟目标中登记草稿 PR 和头提交。

## 审核 PR
- 编号: review-pr
- 触发: github.record-ci
- 依赖: github
- 条件: request_review_pr
- 完成: track_review_pr
- 技能: @github-skills.md#pr-review

核对测试通过的头提交并登记审核结果。

## 合并 PR
- 编号: merge-pr
- 触发: github.review-pr
- 依赖: github
- 条件: request_merge_pr
- 完成: track_merge_pr
- 技能: @github-skills.md#merge-pr

对照已通过审核的提交，在虚拟目标中登记合并记录。
