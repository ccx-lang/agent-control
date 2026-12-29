# 模拟 GitHub 协同开发

## implement-issue

从任务数据取出 Issue 和仓库。用虚拟目标的 `open-pr` 记录本次实现的 PR 编号和头提交。

```sh
python3 virtual_target.py act github issue-18 open-pr --data '{"pull_request":42,"head":"demo-head"}'
```

## pr-review

核对待办里的 CI 结果与头提交。把审核结论记录到同一提交，`verdict` 填
`approved` 或 `changes_requested`。

```sh
python3 virtual_target.py act github issue-18 review-pr --data '{"head":"demo-head","verdict":"approved"}'
```

## merge-pr

对照已通过的审核和提交，再记录虚拟合并结果。

```sh
python3 virtual_target.py act github issue-18 merge-pr --data '{"head":"demo-head","merge_commit":"demo-merge"}'
```
