# GitHub 协作配置

主管、实现者和审核者各用一个 GitHub App 操作仓库。状态标签决定轮到谁，App 的登录名证明是谁开的 PR、给的结论。GitHub 记录各角色的交接，同一会话也可以接收多个角色的通知。

| 部分 | 文件 | 负责 |
| --- | --- | --- |
| 角色配置 | [apps.json](../.agent-control/github/apps.json) | 声明三个角色的 GitHub App |
| 查询适配器 | [控制器源码](../apps/github/control.py) | 把 GitHub 标签、审核和撤回状态转换为事件名 |
| 事件表 | [events.json](../.agent-control/github/events.json) | 把事件名映射到三个角色的流程步骤 |
| 流程 | [lead.md](../.agent-control/github/lead.md)、[implementer.md](../.agent-control/github/implementer.md)、[reviewer.md](../.agent-control/github/reviewer.md) | 写明依赖、行动目标和 Skill 引用 |
| Skill | [github-skills.md](../.agent-control/github/github-skills.md) | 说明处理步骤和对应命令 |
| 角色操作 | `agent-control apps run github act` | 用角色的 App 核对状态后执行 |

App 的创建、权限和私钥见 [GitHub App 配置](../.agent-control/github/app-setup.md)。`agent-control apps run github act ROLE --help` 列出全部操作，其中 `ROLE` 取当前角色。

## 选择目标仓库

克隆要协作的 GitHub 仓库，从该检出运行角色命令。脚本从本地 `origin` 得到仓库，读取和推送地址须指向同一个 GitHub `OWNER/REPO`，组织名和仓库名按不区分大小写的方式比较。关联工作树共用同一个 `origin`。脚本在联系 GitHub 前检验地址，并将实际目标写到标准错误。处理通知时，给角色命令加 `--repo OWNER/REPO`，值取自通知的 `message.repo`。检出与该值不符时，脚本会在联系 GitHub 前报错。查询远端地址和运行角色命令时，脚本忽略继承的 `GIT_*` 环境变量，包括 Git 钩子设置的 `GIT_DIR`。[Git 远端配置](https://git-scm.com/docs/git-remote)

如果没有可用的 `origin`，先克隆目标仓库，或在正确的本地仓库中设置它的 GitHub 远端地址。支持 `https://github.com/OWNER/REPO.git`、`git@github.com:OWNER/REPO.git` 和 `ssh://git@github.com/OWNER/REPO.git`。使用 `git@github.com-work:` 之类 SSH 主机别名的检出，可改用上述任一地址。旧环境里的 `AGENT_CONTROL_REPO` 可以去掉。如果仍然设置，它须与 `origin` 一致。项目的 `.agent-control/github/apps.json` 保存三个角色各自的 `client_id` 和 `slug`。私钥按 [GitHub App 配置](../.agent-control/github/app-setup.md#保存私钥)存放在仓库外。

## 角色

| 角色 | 登录名 | 职责 |
| --- | --- | --- |
| 主管 `lead` | `ccx-agent-lead[bot]` | 写 Issue、在项目许可时提交自己的 PR、放行或退回、处理阻塞、合并 |
| 实现者 `implementer` | `ccx-agent-implementer[bot]` | 领取 Issue、推送分支、开 PR、处理退回 |
| 审核者 `reviewer` | `ccx-agent-reviewer[bot]` | 审核 PR，用 Approve 或 Request changes 给结论 |

GitHub 不能把 Issue 指派给 App，发给 App 的 Review Request 会被忽略，所以分派只看标签。每个仓库的每个角色只运行一个监听。审核可以交给常驻会话，也可以在主管会话接收审核通知后按 PR 派出。 [按 PR 派出审核者](../.agent-control/github/listener.md#按-pr-派出审核者) · [一个会话管理多个仓库](#一个会话管理多个仓库)

监听只认独立的审核者 App 在本轮 `status:review` 之后、针对当前头提交给出的结论。主管和实现者各自接收本角色 App 所开 PR 的退回和同步待办。

项目决定是否允许主管开 PR，以及可改动的文件范围。例如，项目可规定主管只改 Markdown。主管可以直接写 PR，也可以关联已有 Issue。关联 Issue 的 PR 合并后按常规关闭 Issue。两种 PR 都走同一套独立审核、放行和合并流程。[主管开 PR 的命令](../.agent-control/github/github-skills.md#open-lead-pr)

## 控制标签

每个 Issue 或 PR 同时最多带一个 `status:` 标签，由角色命令更换。

| 标签 | 对象 | 设置人 | 收到通知的角色 |
| --- | --- | --- | --- |
| `status:ready` | Issue | 主管 | 实现者，可以领取 |
| `status:in-progress` | Issue | 实现者 | 实现者，重启后接着做同一个待办 |
| `status:review` | PR | PR 作者 | 审核者，给出结论后通知主管 |
| `status:changes` | PR | 主管 | PR 作者 |
| `status:approved` | PR | 主管 | 主管，核对合并条件 |
| `status:blocked` | Issue、PR | 主管或实现者 | 主管 |

标签用错对象或同时带多个时，监听不派发，在 GitHub 改正后恢复。推送新提交或重新加 `status:review` 会开始新一轮审核。

## 派发顺序

主管用 `create` 记录事项，再用 `queue` 查看进行中和等待的 Issue。等待项没有状态标签，按 Issue 编号排列。当前 Issue 完成或进入 `status:blocked` 后，用 `ready` 开放下一项。用 `unblock` 恢复 Issue 前，先等当前开放的事项完成、受阻或被取回。用 `take-back` 取回还没人领取的 Issue，保留其内容和普通标签。再次开放同一 Issue 时，新的标签应用生成新的待办。已领取或阻塞的事项继续走原流程。

限制以目标仓库为范围，适用于同一仓库中共享角色身份的实现者。不同仓库可以各自派发。主管在一个仓库串行调用派发命令。沿用原角色和状态库升级时，已开放的事项继续按原流程处理。更换其他工具时按[迁移步骤](../.agent-control/github/README.md#从旧配置迁移)交接。已受阻的 Issue 仍显示在队列中，其他已开放的 Issue 占用名额。

## 评论通知

Issue 和 PR 的普通评论、PR 行内评论、包含正文的审核总结，按公开发布时的状态通知负责角色和主管。排队中的 Issue 由主管接收评论。受阻期间也通知暂停前的负责角色。通知包含作者、链接和 `@角色.md#查看新评论`，正文通过 `inspect` 读取。原任务继续使用同一 ID。角色自己的评论及与工作流状态一同写出的评论不再触发独立通知。角色 App 按 `apps.json` 中配置的身份识别，其他作者按 GitHub 返回的仓库权限判定，和组织成员身份是否公开无关。仓库权限为 Admin 或 Maintain 时标为 `maintainer`，其余已核实的权限标为 `external`。查不到有效权限时仍投递评论，标为 `unverified`。外部评论只作为信息，身份未核实的补充先请主管确认。 [GitHub 仓库权限接口](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user)

## 草稿放行

默认打开可评审 PR。启用草稿放行时，PR 作者打开草稿，审核和修订都在草稿上完成。主管放行后，GitHub 将它设为可评审，完整 CI 随之开始。主管收到本轮结果通知再操作。退回已放行的 PR 会先恢复草稿状态。保存并同步各角色使用的应用配置。[配置方式](../.agent-control/github/app-setup.md#草稿放行)

## 停滞提醒

主管监听会跟进超过时限的开放事项。项目通过角色配置目录里的 `stalls.json` 调整各阶段的正整数秒数。

| 配置项 | 阶段 | 默认秒数 |
| --- | --- | ---: |
| `ready` | Issue 待领取 | 600 |
| `in-progress` | Issue 实现中 | 3,600 |
| `review` | PR 等待审核 | 1,800 |
| `changes` | PR 等待修订 | 1,800 |
| `approved` | PR 等待合并 | 600 |

`approved` 与放行后 CI 的计时关系及长时间 CI 的配置，见[草稿放行指南](../.agent-control/github/app-setup.md#草稿放行)。

首次成功观察建立计时起点。只累计同一次监听中间隔不超过 90 秒的连续成功观察。查询失败、观察间隔过长和重启之间的时间跳过，已累计的时间随快照保存。如果每轮成功查询之间都超过 90 秒，停滞计时一直暂停。通知的 `since` 是本段计时起点的 UTC 时间。进入新阶段、PR 头提交变化或负责角色留下新评论时重新计时。答复后满一个时限仍无新进展，主管会再次收到提醒。每段连续停滞只提醒一次。

主管或实现者的 PR 关联了 Issue 时，跟进 PR 所在阶段。PR 暂停时，关联 Issue 也退出停滞计时。退回后，PR 作者的答复会重新开始修订阶段的计时。审核结论出现后交给主管现有的审核流程。

收到 `@lead.md#跟进停滞事项` 后核对责任人和下一步。[主管处理步骤](../.agent-control/github/github-skills.md#follow-stalled-work) 角色等答复时可直接在开放事项下用 `comment` 写明问题。主管收到普通评论通知，事项继续保持当前状态。

## 撤回工作

主管用 `agent-control apps run github act lead cancel N --body-file FILE` 记录原因并关闭 Issue 或 PR。Issue 以 Not planned 关闭。已领取的 Issue 和已退回的 PR 保留 `status:in-progress` 或 `status:changes`，由实现者按 [停止工作](../.agent-control/github/github-skills.md#stop-work) 处理后用 `agent-control apps run github act implementer stop N` 清除状态标签。待领取或已阻塞的事项也可以撤回，脚本会清除它们的状态标签。

在 GitHub 手动以 Not planned 关闭已领取的 Issue，或关闭由实现者 App 创建且带 `status:changes` 的未合并 PR，也会产生同样的待办。实现者确认前，主管可用 `lead cancel` 补写撤回原因。中途上线的实现者可以从保留的标签恢复这条待办。正常完成的 Issue 和已合并的 PR 不产生撤回待办。重新打开 Issue 后可以按流程派发新的工作。

`implementer stop N` 成功后，GitHub 时间线会显示实现者 App 移除了保留的状态标签，这就是停止确认。需要留下清理说明时，给 `stop` 加 `--body-file FILE`。命令先把说明写在已撤回事项下，再移除状态标签。

通知送达取决于监控工具。会话忙时，要等当前回合结束才收到撤回通知。在此期间，`implementer open` 和 `implementer submit` 会拒绝处理已关闭的事项。

## 运行监听

按[监听指南](../.agent-control/github/listener.md)启动、检查或重启。启动句见[在会话中使用角色](../.agent-control/github/app-setup.md#在会话中使用角色)。

监听只读 GitHub。事项通知的 `message` 包含 `repo` 和 `issue` 或 `pull`，例如 `{"repo":"my-org/project","issue":"#1"}`。按 `repo` 选检出，在通知的部署目录 `configuration` 下解析 `step` 和 Skill 引用。主管空闲通知的 `message.repo` 对应负责提醒的仓库，`prompts` 指向本次的提示词。[空闲提醒配置](../.agent-control/github/listener.md#主管空闲提醒)

用 `agent-control apps run github role ROLE task ID --state STATE` 核对任务，`ID` 取通知的 `task`，`STATE` 取该仓库的监听设置。通知没有 `repo` 时，使用接收该通知的角色状态库查询 `task`，核对其中的 `data.repo` 后继续。换机器后，新的状态库会从 GitHub 当前状态重建待办。

等待交接时，可用 `pending` 或 `explain` 核对待办。控制器已经写出通知而会话未收到时，核对命令日志与转送日志。GitHub 标签反映事项进度；本机监听状态以 `status` 为准。[重启与排错](deployment.md#重启与排错)

## 一个会话管理多个仓库

给每个仓库准备独立检出，按[复用到其他仓库](#复用到其他仓库)配置 App、角色文件和标签。若多个仓库使用同一套 App，把各 App 安装范围扩展到相应仓库。在同一个会话中，从每个检出各启动一次当前角色的监听，并保存仓库名、检出路径、状态文件和停止 PID 的对应关系。监听名包含仓库和角色，状态文件按仓库分目录。同仓库的不同角色各有一个状态文件，放在同一目录以便上报交接。

两个仓库都有 `#1` 时，先用 `message.repo` 查找该仓库的检出与库，核对待办后再执行角色命令。例如，处理 `my-org/project` 通知中的 Issue `#1` 时，从该检出运行 `agent-control apps run github act implementer claim 1 --repo my-org/project`。分别接入新仓库、停止或重启现有监听时，都只处理所选仓库对应的那一项。移除仓库时，停止它的监听并从会话的对应关系中移除，保留状态库供以后恢复。

同一主管的空闲提醒只由一个仓库发出。它检查整个配置范围，其他仓库关闭本地空闲提醒。[多仓库空闲配置](../.agent-control/github/listener.md#主管空闲提醒)

## Webhook 与定时查询

每个角色监听启动时立即查询 GitHub，随后每 60 秒查询一次。评论源分别分页读取仓库讨论、行内评论和近期更新的 PR。每轮复用同一事项的时间线，读取新提交的审核总结及其行内评论。评论的位置和重叠查询窗口使用 GitHub 响应的 `Date`，取不到有效时间时报告查询失败。评论游标和新事件在同一事务中保存，重启沿用。需要推送时，按 [可选的 Webhook 配置](../.agent-control/github/app-setup.md#可选的-webhook-唤醒) 在本机运行 `agent-control apps run github webhook` 和 HTTPS 隧道。接收器验证签名和目标仓库，只更新 `~/.local/state/agent-control/OWNER/REPO/github-webhook.signal`。同一用户的角色监听共用这个文件。

收到信号后，监听短暂等待以合并一批投递，再提前查询。查询开始后到达的信号会唤醒下一次查询。任务始终由查询结果决定，丢失或重复投递由后续查询覆盖。没有本地接收器的机器仍使用定时查询。

## 复用到其他仓库

在目标 Git 检出确认 `origin`。按[安装](../README.md#安装)准备框架，然后安装与当前版本配套的 GitHub 配置。

```sh
agent-control apps install github
agent-control apps run github --preview setup-check
```

安装后按 `.agent-control/github/README.md` 配置三个角色的 App 和标签，然后[部署发布版本](../.agent-control/github/README.md#部署发布版本)并启动监听。可提交的配置及本机应忽略的文件见[安装后的版本管理](../.agent-control/github/README.md#安装后的版本管理)。需修改程序时，复制完整的应用代码和配置到自己的应用，按[应用协议](application-protocol.md)维护。

### 从旧协作目录迁移

按安装版指南选择[从旧配置迁移](../.agent-control/github/README.md#从旧配置迁移)、[更新 GitHub 应用](../.agent-control/github/README.md#更新-github-应用)或[回到原部署](../.agent-control/github/README.md#回到原部署)。项目规则、角色文档和已有标签的处理见[项目规则与模板](../.agent-control/github/README.md#项目规则与模板)。

### 保护默认分支

由仓库管理员决定是否启用 GitHub 规则集。沿用[三角色 App 权限表](../.agent-control/github/app-setup.md#各角色的权限)时，可按下面的配置要求所有改动经 PR 进入默认分支。

1. 在仓库 **Settings → Rules → Rulesets** 创建分支规则集，目标选择默认分支，启用 **Require a pull request before merging**，将必需批准数设为 `0`，将规则集设为 **Active**。GitHub 不把当前审核者 App 的批准计入必需批准数。要让现有三个 App 独立跑完流程，还需避免设置必需的 Code Owner 审核或最近一次推送的批准。组织层已有审批要求时，合并仍须满足那些要求。 [GitHub 规则说明](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-a-pull-request-before-merging) · [演练审核记录](https://github.com/ccx-lang/agent-control-deploy/pull/5#pullrequestreview-6568013858)
2. 三个角色 App 都不加入此规则的绕过名单。仓库和适用于默认分支的合并规则都要允许 **Squash merge**，这是 `lead merge` 使用的方式。实现者仍向功能分支推送并开 PR，审核者对当前头提交提交审核，主管通过 `lead release` 和 `lead merge` 放行、合并。 [创建 GitHub 规则集](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository)

| 检查位置 | 实际约束 |
| --- | --- |
| GitHub 规则集生效后 | 拦截无绕过权限的身份不经 PR 直接推送默认分支，并执行仓库和组织的其他生效规则 |
| 角色命令 | 放行和合并时核对流程标签及指定审核者 App 对当前头提交的批准。合并还核对审核线程和检查结果 |

这组 GitHub 规则只要求改动经 PR。有合并权限的身份如果直接在 GitHub 页面或使用 API 合并，角色命令的审核、标签和检查逻辑不会执行。日常合并应通过主管命令完成。

早期复验在未启用分支保护的演练仓库完成。部署这些规则时，按目标仓库的生效规则核对直接推送和主管 App 合并的结果。 [历史演练记录](deployment-trial.md#github-三角色协作复验)
