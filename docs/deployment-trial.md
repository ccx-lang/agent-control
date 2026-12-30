# 第三方部署演练

演练从公开仓库地址开始。首个 Codex 0.180.0 会话使用独立工作目录、空白的会话环境、独立 Python 安装和 SQLite 状态。演练环境使用 macOS，框架基线为 [e907062](https://github.com/ccx-lang/agent-control/commit/e907062bfcc2466492cfefe1499b291dc3dcf371)。

独立会话编写的两个应用已发布到公开演练仓库。实现者 App 推送了清理后的源码和复现说明，提交包含 `push/`、`poll/` 和启动命令。[演练应用及复现说明](https://github.com/ccx-lang/agent-control-deploy/tree/a3873a8debaef4202688a5d91e5aa2a3dd0e61f5)

## 实际应用与维护

| 操作 | 实际结果与核对方法 |
| --- | --- |
| 独立安装 | 公共仓库克隆后，在独立的虚拟环境用 `python -m pip install .` 安装。离开框架源码目录后运行已安装的 `agent-control` |
| HTTP 推送应用 | 发布清单审核，HTTP 接收 `document.review_requested` 后派发。重启后仍可核对同一待办。审核按 Skill 写出结论，再发送相同业务键的 `document.reviewed`，任务为 `done`，`pending` 为空 |
| 查询应用 | 匿名读取 [PyPI 的 pip 元数据](https://pypi.org/pypi/pip/json)。把应用未核对的版本映射为待办。记录版本和所需 Python 版本后，使用新的查询结果确认任务完成 |
| 更新框架 | 在临时目录安装较早的公开提交 [eba43a3](https://github.com/ccx-lang/agent-control/commit/eba43a3fc0603ea6b31478bcabeb48cc2f377e75) 并派发，在保留 SQLite 的情况下安装 `e907062`。更新后仍可读取原待办并完成。两次安装均报告 `0.1.0`，所以记录提交，并用 `--force-reinstall` 切换已安装代码 |
| 诊断配置 | 把事件表的步骤引用改成不存在的 `#Missing`，`check` 报 `documents.document.review_requested: unknown step 'Missing'`。恢复实际标题后检查通过 |
| 卸载 | 从独立虚拟环境执行 `pip uninstall agent-control`，命令入口消失，应用与 SQLite 文件仍在，卸载前后文件校验一致。重新安装后原任务仍是 `done` |

## 真实会话通知

安装公开的 `codex-monitor` 后，开发者在同一会话内为两个应用开启监听，两个监听各自使用独立状态。协调进程在会话回合结束后发出本机 HTTP 请求，并把查询副本的一条核对标记暂时移出，模拟需要复核当时的 pip 版本。两条通知都通过独立的 Codex app-server 进入原会话，收件记录分别含以下事件和任务。会话按流程引用读到 Skill，处理后再用原状态库核对任务。

| 路径 | 会话收到的事件和任务 | 实际完成证据 |
| --- | --- | --- |
| HTTP 推送 | `document.review_requested`，`e5c4b7484072f40c836059d7` | 审核记录指出示例发布清单缺少回滚步骤。会话以原业务键回发完成事件，任务为 `done` |
| PyPI 查询 | `version.new`，`b38e422024676689cb57f035` | 会话独立核对 PyPI 的版本及 Python 要求，记录结果并恢复核对标记。控制器再次查询后任务为 `done` |

## 第二个开发者复验

另一个空白 Codex 会话用候选源码和修订说明重新安装框架。它没有查 Python 实现，自行验证了 HTTP 事件首次返回 201、重发返回 200、重启恢复同一任务和完成后待办清空。随后把虚拟客服服务作为独立 HTTP 查询目标，从分流一直推进到客户确认后结案，并从公开仓库安装了 `codex-monitor`。

复验暴露了三处说明不完整。文档审核示例引用了尚未创建的 `brief.md`，本机 HTTP 发送缺少可直接执行的示例，客服的模拟客户确认需要从用例推断动作和参数。现已补上示例文档的创建命令、HTTP 请求和客户确认命令。公开监控工具还会在系统临时目录写入自身的日志，已在部署说明中写明。

协调进程提供了隔离的 Codex app-server 地址，允许工具保留临时日志，并在会话回合结束后发送独立的 HTTP 请求。第二个会话收到 `document.review_requested`，核对任务 `588a58ef5f3f0db179c49d52`，阅读示例文档并提交完成事件。会话收件记录和 SQLite 均核对通过，任务为 `done`。

## 首次遇到的问题

| 步骤和优先级 | 预期 | 原始结果与证据 | 处理 |
| --- | --- | --- | --- |
| 安装通知工具 · 阻断会话投递 | 按 `init` 生成的 `rule.md` 找到并安装工具 | `codex-monitor --help` 返回 `command not found`，仓库里的命令前没有工具来源。首轮先完成应用和终端检查，终端 JSON 单独记录 | 在[本地部署](deployment.md#在-codex-会话接收通知)和 `rule.md` 加上公开安装入口 |
| 给已有 App 增加仓库 · 阻断 GitHub 写入 | 现有 App 可以增加演练仓库，知道从哪里配置 | 维护者最初找不到教程。组织管理员列出三个安装成功，沿用 `gh auth login` 调用增加仓库 API 返回 403。后来由组织 Owner 在网页增加仓库 | [#40 的手动教程](https://github.com/ccx-lang/agent-control/pull/40)列出网页步骤；演练随后验证三个角色的安装令牌只列出目标仓库 |
| 复制配置 · 有误写风险 | 从演练检出执行角色命令时目标是演练仓库 | 旧版本在未设置变量时选择正式仓库。维护者发现后暂停演练，赶在任何写入前修复 | [#42](https://github.com/ccx-lang/agent-control/pull/42)合并后重新核对 Git `origin`。三个角色均显示并读取演练仓库 |
| 创建标签 · 步骤依赖个人登录 | 已有主管 App 可以完成仓库初始化 | 原文要求维护者用个人 `gh` 登录。演练以主管 App 的安装令牌执行，六个 `status:` 标签均成功建于目标仓库 | [协作配置](github-collaboration.md#复用到其他仓库)改用主管 App |
| 判断安装权限 · 安装成功后仍需核对 | 一次核对能看到每个角色缺什么 | 三个角色都能列出同一演练仓库，但安装记录的权限并不都和文档清单一致，例如主管未返回 `checks`。公开仓库的读取成功仅证明本次请求可执行 | 保留已安装核对步骤，在[方案](deployment-proposal.md#可以自动化的-github-app-配置)列出权限级检查 |
| 配置查询过程 · 需要寻找示例 | 从推送演示过渡到查询写法 | 继续用推送的映射对象时，`check --probe` 报 `packages.version.new: expected a step and a distinct, nonempty done event`。查到查询示例后改用字符串引用 | [本地部署](deployment.md#先检查应用)指向两个映射形状及完整查询示例 |
| 更新与卸载 · 需要自己构造步骤 | 有跨版本且保留状态的操作指南 | 直接 `git pull --ff-only` 返回 `Already up to date`。为演练实际变更，开发者另建旧提交的安装和状态目录，再切换回新提交 | [本地部署](deployment.md#更新与卸载)补上重装、核对和保留数据的顺序 |
| 回放结论 · 有效范围容易被误读 | 回放可说明检查是否用到了业务快照 | 查询应用显示四次检查无差异。两次启动时的首轮检查都发生在首次查询返回前，记录 `unavailable sources: packages`，没有查询错误。随后读取到有效快照并核对到任务结束 | 按可比较的范围理解回放结果，查询失败行为另行验证 |
| 隔离环境诊断 · 未阻断 | Git 和后台命令正常运行 | macOS 的隔离环境报过 `xcrun_db` 缓存写入被拒和 `nice` 权限警告。克隆、创建环境和监听均成功；独立环境没有重负载队列，本轮仅运行轻量试验 | 保留原始错误分类，框架的完整回归由外层使用主机队列执行 |

## 未验证范围

- 未安装新 GitHub App。本次用已获安装权限的三个 App。首次创建流程仅阅读，Manifest 及追加仓库的 API 方案依据公开文档，待实现后再做完整验证。
- 未测试 Linux、Windows、跨机器运行、私有 GitHub 仓库或 Claude Code 的 Monitor。
- 未调整正式协作的权限、App 配置或数据。正式监听按 #42 的上线步骤独立刷新，演练使用自己的状态和目标仓库。
