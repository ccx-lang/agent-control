# CCX 迁移示例

`legacy_events.py` 原样取自 CCX 的 `tools/collaboration_events.py`，基线为合并 PR #250 的
`042510f249f37a82f196d3ba3339bd61ed00faa6`。许可证见项目根目录。

`control.py` 复用基线的 GitHub 分页和角色签名判断。它示范一个主管审核步骤，围绕对应 PR 的
审核轮次和头提交登记待办。流程和完成判断留在本目录，通用事件处理由 `agent_control` 承担。

从项目根目录运行静态检查。

```sh
python3 -m agent_control examples/ccx/control.py check
```

使用 `check --probe` 才会实际通过 `gh` 读取 GitHub。默认读取 `ccx-lang/ccx`，
可通过 `CCX_REPO` 选择另一个仓库。验证迁移时先使用预览，再以原工具为对照观察输出。

适配器读取 GitHub 的 [Issue 事件](https://docs.github.com/en/rest/issues/events#list-issue-events) 和
[PR 审核记录](https://docs.github.com/en/rest/pulls/reviews#list-reviews-for-a-pull-request)。
