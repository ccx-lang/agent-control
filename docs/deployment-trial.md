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

## GitHub 三角色协作复验

主管协调三个全新的 Codex 会话，按公开文档从 `23208a2` 安装框架。主管、实现者和审核者各用自己的 App、检出、状态库和监听。三个会话都用 `--approve-for-me` 启动，开场交代了监听及演练场景。会话运行在同一台 macOS 机器和同一系统账号下。角色可执行的动作与实际 GitHub 操作均按演练仓库核对。[演练任务与交接记录](https://github.com/ccx-lang/agent-control/issues/44#issuecomment-8238727364)

- 首次部署。六个标签已存在，主管 App 把三角色配置和标签定义随 `43edf7d` 提交直接推到 `main`。这是本轮唯一直接推送到 `main` 的提交。此前独立应用演练的 `a3873a8` 已在 `main`。[首次协作部署提交](https://github.com/ccx-lang/agent-control-deploy/commit/43edf7dfffeb3a6dbbce1957ded3856c5fcbaa92)
- 查询示例。Issue #1 经过领取、暂停和恢复。实现者按演练安排在首版 README 中留了一条路径错误，审核者事先不知情。审核者独立运行命令，复现退出 4 与 `poll/poll/conformance.json`，针对 `a4288c6` 要求修改。实现者改用 `./run poll test`，审核者用 `e907062` 和 `23208a2` 从根目录逐字复验并批准 `529cccc`。主管合并为 `e4d3be6`，关闭 #1 并删除功能分支。[Issue #1](https://github.com/ccx-lang/agent-control-deploy/issues/1) · [退回](https://github.com/ccx-lang/agent-control-deploy/pull/2#pullrequestreview-6567765450) · [复审](https://github.com/ccx-lang/agent-control-deploy/pull/2#pullrequestreview-6567806949)
- 撤回。Issue #3 的最小 HTTP 原型已完成，进程和临时状态均已清理。主管恢复已领取状态，8 秒后按 Not planned 关闭。实现者收到通知，清理本地原型和分支，通过 `stop` 清除保留的标签。Issue 正文已预告撤回，撤回时会话正在等待，执行中的工作被撤回仍待验证。 [Issue #3](https://github.com/ccx-lang/agent-control-deploy/issues/3) · [停止交接](https://github.com/ccx-lang/agent-control-deploy/issues/4#issuecomment-8238476320)
- 推送示例。Issue #4 增加了按业务键分别完成两个待办的离线用例。审核者用同两版框架运行推送和查询用例，核对错误键与顺序完成，批准 `a7f6514`。主管合并为 `814ba86`，关闭 #4 并删除功能分支。演练结束时三个 Issue 已关闭，相关状态标签已清理，仓库只剩 `main`。 [Issue #4](https://github.com/ccx-lang/agent-control-deploy/issues/4) · [PR #5 审核](https://github.com/ccx-lang/agent-control-deploy/pull/5#pullrequestreview-6568013858) · [分支列表](https://github.com/ccx-lang/agent-control-deploy/branches)

### 通知与 GitHub 结果

会话收件记录和监听日志共核对 17 条工作流通知，主管 8 条、实现者 6 条、审核者 3 条。主管在 #1 暂停期间重启并沿用原状态库。重启后仍是同一个活动待办，按设计发出一条 `recovery`。#1 从暂停恢复也继续使用原实现者待办。核对范围内没有其他重发或遗漏。开场部署、发起 Issue 及维护者介入有人工安排，以下记录从角色收到通知开始。

| 角色 | 事件 | 任务 | 对应事项与处理 |
| --- | --- | --- | --- |
| 实现者 | `issue.ready` | `85e97007588c78970c78d21a` | [#1](https://github.com/ccx-lang/agent-control-deploy/issues/1)，领取并报告暂停 |
| 主管 | `issue.blocked` | `7e043df64a97b08d582da70e` | [#1](https://github.com/ccx-lang/agent-control-deploy/issues/1)，核对暂停原因 |
| 主管 | `issue.blocked`（`recovery`） | `7e043df64a97b08d582da70e` | [#1](https://github.com/ccx-lang/agent-control-deploy/issues/1#issuecomment-8237228492)，重启后再次核对，恢复操作已执行 |
| 实现者 | `issue.in-progress`（`resumed`） | `85e97007588c78970c78d21a` | [#1 → PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2)，继续实现并送审 |
| 审核者 | `pull.review` | `8a21bdef6f6924fc37489b2c` | [PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2#pullrequestreview-6567765450)，退回 `a4288c6` |
| 主管 | `pull.reviewed` | `f9c48fc2e7e70b449304d775` | [PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2#issuecomment-8237881646)，按审核结论退回 |
| 实现者 | `pull.changes` | `d8d1421f5b3c113b0e0ef895` | [PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2#issuecomment-8237933431)，提交 `529cccc` 并重新送审 |
| 审核者 | `pull.review` | `14f1b34aad5c8cdbd00b9b90` | [PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2#pullrequestreview-6567806949)，批准 `529cccc` |
| 主管 | `pull.reviewed` | `d8026cd640249d59645de47e` | [PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2)，复验并放行 |
| 主管 | `pull.approved` | `5338770c81f2746da3cacf9f` | [PR #2](https://github.com/ccx-lang/agent-control-deploy/pull/2)，核对后合并 `e4d3be6` |
| 实现者 | `issue.ready` | `b208c6e8872b31f6cad92a28` | [#3](https://github.com/ccx-lang/agent-control-deploy/issues/3#issuecomment-8238137809)，领取并暂停 HTTP 原型 |
| 主管 | `issue.blocked` | `80e9d32da4fefe854abbb008` | [#3](https://github.com/ccx-lang/agent-control-deploy/issues/3#issuecomment-8238178060)，恢复后撤回 |
| 实现者 | `item.withdrawn` | `a3b1687ea9db85b0fa426de9` | [#3](https://github.com/ccx-lang/agent-control-deploy/issues/3)，停止、清理并确认 |
| 实现者 | `issue.ready` | `1038a06702e1c870c9e117c2` | [#4 → PR #5](https://github.com/ccx-lang/agent-control-deploy/pull/5)，完成撤回交接后领取并送审 |
| 审核者 | `pull.review` | `2ddc23d84ff855d3cefe2b0c` | [PR #5](https://github.com/ccx-lang/agent-control-deploy/pull/5#pullrequestreview-6568013858)，批准 `a7f6514` |
| 主管 | `pull.reviewed` | `5967f51c30fcd756541682d3` | [PR #5](https://github.com/ccx-lang/agent-control-deploy/pull/5)，复验并放行 |
| 主管 | `pull.approved` | `8b2feaf47108477c1d849df1` | [PR #5](https://github.com/ccx-lang/agent-control-deploy/pull/5)，核对后合并 `814ba86` |

### 本轮遇到的问题

| 步骤 | 原始结果与证据 | 文档处理或待办 |
| --- | --- | --- |
| 克隆、安装、进程核对 | Codex 沙箱中 Git 无法解析 GitHub，构建依赖下载失败，`ps` 返回 `operation not permitted`。会话通过单独批准继续。回环 HTTP 原型也需要单独许可 | [部署前准备](github-collaboration.md#复用到其他仓库)写明首次克隆与安装的权限先决条件。项目级常规权限由 [#45](https://github.com/ccx-lang/agent-control/issues/45)验证 |
| 把配置复制到新仓库 | 目标检出已有 `origin`，但还没有 App 脚本和标签定义。主管从公开框架检出临时复制配置并核对目标后才执行角色命令 | [复用到其他仓库](github-collaboration.md#复用到其他仓库)明确先准备两份检出并复制文件，再核对 App 和初始化标签。安装助手仍在[提案](deployment-proposal.md#可以自动化的-github-app-配置) |
| 从目标检出验证角色 | 裸 `test` 查找 `.github/agent-control/conformance.json`，退出 4。角色测试分别通过；示例自身的 `run` 则先切换应用目录，重复传入目录导致首次审核退回 | [离线测试命令](application-testing.md#跑通起始项目)明确路径相对控制器目录还是仓库根目录，并给出目标检出可直接执行的角色命令。 [PR #2 的行内意见](https://github.com/ccx-lang/agent-control-deploy/pull/2#discussion_r5104109163) |
| 强制审核后才合并 | 演练时 `main` 未加 GitHub 分支保护。两次合并经过脚本检查。GitHub 返回 PR #5 的审核者没有推送权限，其批准不能满足必需批准数 | [保护默认分支](github-collaboration.md#保护默认分支)给出只要求经 PR 并保留 App 审核的配置。启用后的直接推送拦截和合并待验证。 [PR #5 审核](https://github.com/ccx-lang/agent-control-deploy/pull/5#pullrequestreview-6568013858) |
| 等待非必需变异检查 | 实现者把额外变异检查作为送审前置条件，排队约 20 分钟，实际未执行。维护者确认超出本项验收范围后，才停止排队并开 PR | [审核和清理工作树](application-testing.md#审核和清理工作树)说明按验收选择检查，在送审说明中记录实际结果 |
| 撤回后的停止确认 | `act.py implementer comment 3` 退出 1，报告事项已关闭。`stop` 已清标签。#4 要求在已关闭的 #3 留言，实现者等了约 10 分钟，维护者改为认可 `stop` 并在 #4 记交接 | [撤回工作](github-collaboration.md#撤回工作)明确以清标签确认停止，需要补充文字时使用仍开放的交接事项。程序内的文字确认和角色等待状态还有待设计。 [交接评论](https://github.com/ccx-lang/agent-control-deploy/issues/4#issuecomment-8238476320) |
| 清理审核工作树 | 首次 `git worktree remove` 退出 128。审核者核对并删除自己生成的 `.venv` 链接和空 `state/` 后重试成功 | [审核和清理工作树](application-testing.md#审核和清理工作树)补上定位和清理步骤 |
| 启动和识别监听 | 开场另行告诉每个会话如何启动。通知中的 `#N` 需要结合监听目标和 `task` 确认仓库。GitHub 标签无法区分空闲与停住的会话，前述两次等待均靠维护者介入恢复 | [运行监听](github-collaboration.md#运行监听)补充本地排错；角色启动入口、仓库标识分别见 [#47](https://github.com/ccx-lang/agent-control/issues/47)、[#46](https://github.com/ccx-lang/agent-control/issues/46)，等待状态列入[部署提案](deployment-proposal.md#可选的辅助命令) |

## 未验证范围

- 未安装新 GitHub App。本次用已获安装权限的三个 App。首次创建流程仅阅读，Manifest 及追加仓库的 API 方案依据公开文档，待实现后再做完整验证。
- 未验证实现者正在执行任务时收到撤回通知并停止。本次撤回发生时，实现者正在等待主管决定。
- 未测试 Linux、Windows、跨机器运行、私有 GitHub 仓库或 Claude Code 的 Monitor。
- 演练记录只涉及 `ccx-lang/agent-control-deploy` 的角色待办和改动。正式仓库另有自己的监听和状态，演练期间没有共用这两项，也未对正式仓库做权限变更。
