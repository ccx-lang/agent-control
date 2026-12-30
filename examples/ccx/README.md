# CCX 迁移示例

`legacy_events.py` 原样取自 CCX 的 `tools/collaboration_events.py`，基线为合并 PR #250 的
`042510f249f37a82f196d3ba3339bd61ed00faa6`。许可证见项目根目录。

`control.py` 复用基线的 GitHub 分页和角色签名判断。它为当前审核轮次和尚未获得结论的头提交产生
`pr.review_requested`，[事件表](events.json) 将该事件映射到「派审核」。通知的 `message.pull` 给出 PR 编号。
查询源的状态函数确认当前审核轮次的结论。审核撤回、PR 关闭或审核轮次与头提交变化时，旧待办取消。

从项目根目录运行静态检查。

```sh
python3 -m agent_control examples/ccx/control.py check
```

使用 `check --probe` 才会实际通过 `gh` 读取 GitHub。默认读取 `ccx-lang/ccx`，
可通过 `CCX_REPO` 选择另一个仓库。验证迁移时先使用预览，再以原工具为对照观察输出。

适配器读取 GitHub 的 [Issue 事件](https://docs.github.com/en/rest/issues/events#list-issue-events) 和
[PR 审核记录](https://docs.github.com/en/rest/pulls/reviews#list-reviews-for-a-pull-request)。
