# GitHub 协作配置

主管、实现者和审核者各用一个 GitHub App 操作仓库。状态标签决定轮到谁，App 的登录名证明是谁开的 PR、给的结论。各角色在自己的会话里运行监听，只通过 GitHub 交接。

| 部分 | 文件 | 负责 |
| --- | --- | --- |
| 角色配置 | [apps.json](../.github/agent-control/apps.json) | 声明三个角色的 GitHub App |
| 查询适配器 | [control.py](../.github/agent-control/control.py) | 把 GitHub 标签、审核和撤回状态转换为事件名 |
| 事件表 | [events.json](../.github/agent-control/events.json) | 把事件名映射到三个角色的流程步骤 |
| 流程 | [lead.md](../.github/agent-control/lead.md)、[implementer.md](../.github/agent-control/implementer.md)、[reviewer.md](../.github/agent-control/reviewer.md) | 写明依赖、行动目标和 Skill 引用 |
| Skill | [github-skills.md](../.github/agent-control/github-skills.md) | 说明处理步骤和对应命令 |
| 操作脚本 | [act.py](../.github/agent-control/act.py) | 用角色的身份核对并执行，拒绝不符合流程的操作 |

App 的创建、权限和私钥见 [GitHub App 配置](github-app-setup.md)。`python3 .github/agent-control/act.py --help` 列出全部操作。

## 选择目标仓库

克隆要协作的 GitHub 仓库，从该检出运行角色命令。脚本从本地 `origin` 得到仓库，读取和推送地址须指向同一个 GitHub `OWNER/REPO`，组织名和仓库名按不区分大小写的方式比较。关联工作树共用同一个 `origin`。脚本在联系 GitHub 前检验地址，并将实际目标写到标准错误。处理通知时，给 `act.py` 加 `--repo OWNER/REPO`，值取自通知的 `message.repo`。检出与该值不符时，脚本会在联系 GitHub 前报错。查询远端地址和运行角色命令时，脚本忽略继承的 `GIT_*` 环境变量，包括 Git 钩子设置的 `GIT_DIR`。[Git 远端配置](https://git-scm.com/docs/git-remote)

如果没有可用的 `origin`，先克隆目标仓库，或在正确的本地仓库中设置它的 GitHub 远端地址。支持 `https://github.com/OWNER/REPO.git`、`git@github.com:OWNER/REPO.git` 和 `ssh://git@github.com/OWNER/REPO.git`。使用 `git@github.com-work:` 之类 SSH 主机别名的检出，可改用上述任一地址。旧环境里的 `AGENT_CONTROL_REPO` 可以去掉。如果仍然设置，它须与 `origin` 一致。项目的 `.github/agent-control/apps.json` 保存三个角色各自的 `client_id` 和 `slug`。私钥按 [GitHub App 配置](github-app-setup.md#保存私钥)存放在仓库外。

## 角色

| 角色 | 登录名 | 职责 |
| --- | --- | --- |
| 主管 `lead` | `ccx-agent-lead[bot]` | 写 Issue、放行或退回、处理阻塞、合并 |
| 实现者 `implementer` | `ccx-agent-implementer[bot]` | 领取 Issue、推送分支、开 PR、处理退回 |
| 审核者 `reviewer` | `ccx-agent-reviewer[bot]` | 审核 PR，用 Approve 或 Request changes 给结论 |

GitHub 不能把 Issue 指派给 App，发给 App 的 Review Request 会被忽略，所以分派只看标签。一个仓库的每个角色由一个会话负责。同一个会话可以负责多个仓库的同一角色。[一个会话管理多个仓库](#一个会话管理多个仓库)

监听只认审核者 App 在本轮 `status:review` 之后、针对当前头提交给出的结论。其他账号的审核不会触发放行，实现者也只收到自己 App 所开 PR 的退回。

## 控制标签

每个 Issue 或 PR 同时最多带一个 `status:` 标签，由 `act.py` 更换。

| 标签 | 对象 | 设置人 | 收到通知的角色 |
| --- | --- | --- | --- |
| `status:ready` | Issue | 主管 | 实现者，可以领取 |
| `status:in-progress` | Issue | 实现者 | 实现者，重启后接着做同一个待办 |
| `status:review` | PR | 实现者 | 审核者；给出结论后通知主管 |
| `status:changes` | PR | 主管 | 实现者 |
| `status:approved` | PR | 主管 | 主管，核对合并条件 |
| `status:blocked` | Issue、PR | 主管或实现者 | 主管 |

标签用错对象或同时带多个时，监听不派发，在 GitHub 改正后恢复。推送新提交或重新加 `status:review` 会开始新一轮审核。

## 撤回工作

主管用 `python3 .github/agent-control/act.py lead cancel N --body-file FILE` 记录原因并关闭 Issue 或 PR。Issue 以 Not planned 关闭。已领取的 Issue 和已退回的 PR 保留 `status:in-progress` 或 `status:changes`，由实现者按 [停止工作](../.github/agent-control/github-skills.md#stop-work) 处理后用 `act.py implementer stop N` 清除状态标签。待领取或已阻塞的事项也可以撤回，脚本会清除它们的状态标签。

在 GitHub 手动以 Not planned 关闭已领取的 Issue，或关闭由实现者 App 创建且带 `status:changes` 的未合并 PR，也会产生同样的待办。实现者确认前，主管可用 `lead cancel` 补写撤回原因。中途上线的实现者可以从保留的标签恢复这条待办。正常完成的 Issue 和已合并的 PR 不产生撤回待办。重新打开 Issue 后可以按流程派发新的工作。

`implementer stop N` 成功后，GitHub 时间线会显示实现者 App 移除了保留的状态标签，这就是停止确认。通用 `comment` 命令会拒绝已关闭的事项。交接需要补充清理说明时，与主管约定把文字写在仍开放的关联事项，并引用原事项。

通知送达取决于监控工具。会话忙时，要等当前回合结束才收到撤回通知。在此期间，`act.py implementer open` 和 `act.py implementer submit` 会拒绝处理已关闭的事项。

## 运行监听

在已打开的目标仓库会话中启动监听。使用者负责安装框架、配置角色 App 和授予本机所需权限。Codex 另需安装通知工具。以下从目标检出的根目录执行，`role` 取角色文档指定的值。[会话启动句](github-app-setup.md#在会话中使用角色) · [工具安装](deployment.md#在-codex-会话接收通知)

```sh
role=implementer   # 用角色文档指定的 lead、implementer 或 reviewer
control=".github/agent-control/$role.py"
repo=$(python3 -B - <<'PY'
import sys
sys.path.insert(0, ".github/agent-control")
from github_app import REPO
print(REPO)
PY
)
state="$HOME/.local/state/agent-control/$repo/$role.sqlite3"
printf 'repo=%s\ncontrol=%s\nstate=%s\n' "$repo" "$control" "$state"
agent-control "$control" check
```

已有监听以原来的 `--state` 路径为准。分开调用 shell 工具时，把后续命令里的变量换成已确认的仓库、入口和状态路径。[检查监听状态](deployment.md#检查监听状态)显示 `running` 时，沿用已启动的监听。若它属于另一个会话，先确认是继续用原会话，还是停止后迁移。显示 `stopped` 且状态文件已存在时，先运行 `agent-control "$control" pending --state "$state"` 核对原待办，再给启动命令中的 `agent-control` 加 `--no-recovery`。第一次启动时按当前客户端执行下列任一方式。

- **Codex** 在会话内执行下面的命令。记录它打印的 PID 和日志路径。需要停止时用工具打印的 `kill -TERM PID`。
- **Claude Code** 用 Monitor 运行 `agent-control "$control" watch --state "$state"`，将变量换成实际值。在 `/tasks` 查询或停止对应的 Monitor。[Claude Code Monitor](https://code.claude.com/docs/en/sandboxing#commands-that-bash-sandboxing-covers)

```sh
codex-monitor --watch --name "GitHub 协作 $repo $role" -- \
  agent-control "$control" watch --state "$state"
```

启动后用同一个状态路径再次核对监听状态。确认运行后等待通知，遇到异常时再查日志。没有后台监控时，每次可运行 `agent-control "$control" wait --timeout 120 --state "$state"`。退出状态 3 表示到时限仍没有通知。一次查询需要数秒，时限应短于会话前台命令的时限。已启动监听时，用 `pending` 查看状态，`wait` 会和监听竞争同一把锁。

监听只读 GitHub。会话开始时用 `pending` 查看未完成的待办。每条通知的 `message` 包含 `repo` 和 `issue` 或 `pull`，例如 `{"repo":"my-org/project","issue":"#1"}`。先按 `repo` 选检出，再从 `step` 定位该检出 `.github/agent-control/` 中的流程步骤和 Skill。用 `agent-control "$control" task ID --state "$state"` 核对任务，`ID` 取通知的 `task`，状态路径取该仓库的监听设置。旧通知没有 `repo` 时，用原监听的控制器及状态库查询 `task`，核对其中的 `data.repo` 后继续。换机器后，新的状态库会从 GitHub 当前状态重建待办。

计划重启时，先用 `pending` 核对原待办。停止原监听并确认状态为 `stopped`，需要更新时按[更新框架](deployment.md#更新与卸载)操作。沿用同一检出、角色和状态库，用上面的启动命令，给 `agent-control` 加 `--no-recovery`。已在 `pending` 中看过的活动任务不会再收到启动恢复提示，未交付通知仍会发送。停用或交接时，原会话收到停止通知后保持停止，由接续会话启动。希望从中断后收到原任务提示时，使用默认启动命令。`recovery` 携带原任务 ID，查同一任务即可续做。

等待交接时，先核对 GitHub 标签，再用对应角色和原状态路径运行 `pending` 或 `explain`。有待办但会话没收到消息时，分别核对控制器命令日志和转送日志。GitHub 标签表示事项状态，不能用来确认某个会话仍在线或何时能继续处理。[重启与排错](deployment.md#重启与排错)

## 一个会话管理多个仓库

给每个仓库准备独立检出，按[复用到其他仓库](#复用到其他仓库)配置 App、角色文件和标签。若多个仓库使用同一套 App，把各 App 安装范围扩展到相应仓库。在同一个会话中，从每个检出各启动一次当前角色的监听，并保存仓库名、检出路径、状态文件和停止 PID 的对应关系。监听名包含仓库和角色，状态文件按仓库分目录。同仓库的不同角色各有一个状态文件，放在同一目录以便上报交接。

两个仓库都有 `#1` 时，先用 `message.repo` 查找该仓库的检出与库，核对待办后再执行 `act.py`。例如，处理 `my-org/project` 通知中的 Issue `#1` 时，从该检出运行 `python3 .github/agent-control/act.py implementer claim 1 --repo my-org/project`。分别接入新仓库、停止或重启现有监听时，都只处理所选仓库对应的那一项。移除仓库时，停止它的监听并从会话的对应关系中移除，保留状态库供以后恢复。

## Webhook 与定时查询

每个角色监听启动时立即查询 GitHub，随后每 60 秒查询一次。需要推送时，按 [可选的 Webhook 配置](github-app-setup.md#可选的-webhook-唤醒) 在本机额外运行 `webhook.py` 和 HTTPS 隧道。接收器验证签名和目标仓库，只更新 `~/.local/state/agent-control/OWNER/REPO/github-webhook.signal`。同一用户的角色监听共用这个文件。

收到信号后，监听短暂等待以合并一批投递，再提前查询。查询开始后到达的信号会唤醒下一次查询。任务始终由查询结果决定，丢失或重复投递由后续查询覆盖。没有本地接收器的机器仍使用定时查询。

## 复用到其他仓库

首次部署需要框架源码和目标仓库两份检出。按[安装](../README.md#安装)安装框架，再按[本地部署](deployment.md#在-codex-会话接收通知)准备通知工具。如果会话对 GitHub 或包索引的访问被沙箱拒绝，由操作人先在终端准备，或逐次批准明确的克隆和安装命令。角色会话以后从目标检出启动。

1. 在目标检出确认 `origin` 的读取与推送地址。将 `framework_checkout` 改成完整框架检出的路径，从选定的框架提交复制配置。在已有同名文件的仓库先核对并合并改动。Skill 按目标仓库的 `AGENTS.md` 工作，并引用 `docs/application-testing.md`。目标仓库缺少测试指南时，复制该文件并核对相对链接，或把 Skill 中的链接改到所用框架版本的公开文档。从会话引用角色指南时，也要使用实际存在的文档路径或公开链接。[协作配置](https://github.com/ccx-lang/agent-control/blob/main/docs/github-collaboration.md) · [App 配置](https://github.com/ccx-lang/agent-control/blob/main/docs/github-app-setup.md)

   ```sh
   git remote get-url origin
   git remote get-url --push origin
   framework_checkout=../agent-control
   git -C "$framework_checkout" archive HEAD .github/labels.json .github/agent-control | tar -xf -
   ```

2. 将三个 App 安装到目标仓库，换用其他 App 时修改 `apps.json` 的角色项。配置复制完成后，才能在目标检出用[检查配置](github-app-setup.md#检查配置)确认安装和私钥有效。用[角色离线测试](application-testing.md#跑通起始项目)核对每个角色的用例。
3. 用主管 App 创建标签。以下命令从当前检出的 `origin` 读取并显示目标，使用主管 App 的安装令牌创建标签。该 App 需要 Issues 写权限。

```sh
python3 -B - <<'PY'
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(".github/agent-control").resolve()))
from github_app import REPO, environment, verify_checkout

verify_checkout(Path.cwd())
print(f"GitHub repository: {REPO} (lead)", file=sys.stderr, flush=True)
app_environment = environment("lead")
for label in json.loads(Path(".github/labels.json").read_text(encoding="utf-8")):
    subprocess.run(["gh", "label", "create", label["name"], "--repo", REPO, "--force",
                    "--color", label["color"], "--description", label["description"]],
                   env=app_environment, timeout=30, check=True)
PY
```

4. 按目标仓库的贡献流程将配置发布到默认分支。已经有审核流程的仓库按现有流程送审。需要首次引入协作配置时，由维护者记录初始化提交。三个角色更新到同一份已发布配置后，各自从目标检出[运行监听](#运行监听)。

### 保护默认分支

由仓库管理员决定是否启用 GitHub 规则集。沿用[三角色 App 权限表](github-app-setup.md#各角色的权限)时，可按下面的配置要求所有改动经 PR 进入默认分支。

1. 在仓库 **Settings → Rules → Rulesets** 创建分支规则集，目标选择默认分支，启用 **Require a pull request before merging**，将必需批准数设为 `0`，将规则集设为 **Active**。GitHub 不把当前审核者 App 的批准计入必需批准数。要让现有三个 App 独立跑完流程，还需避免设置必需的 Code Owner 审核或最近一次推送的批准。组织层已有审批要求时，合并仍须满足那些要求。 [GitHub 规则说明](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-a-pull-request-before-merging) · [演练审核记录](https://github.com/ccx-lang/agent-control-deploy/pull/5#pullrequestreview-6568013858)
2. 三个角色 App 都不加入此规则的绕过名单。仓库和适用于默认分支的合并规则都要允许 **Squash merge**，这是 `act.py lead merge` 使用的方式。实现者仍向功能分支推送并开 PR，审核者对当前头提交提交审核，主管通过 `act.py lead release` 和 `act.py lead merge` 放行、合并。 [创建 GitHub 规则集](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository)

| 检查位置 | 实际约束 |
| --- | --- |
| GitHub 规则集生效后 | 拦截无绕过权限的身份不经 PR 直接推送默认分支，并执行仓库和组织的其他生效规则 |
| `act.py` | 放行和合并时核对流程标签及指定审核者 App 对当前头提交的批准。合并还核对审核线程和检查结果 |

这组 GitHub 规则只要求改动经 PR。有合并权限的身份如果直接在 GitHub 页面或使用 API 合并，`act.py` 的审核、标签和检查逻辑不会执行。日常合并应通过主管命令完成。

三角色的实际合并已在未启用分支保护的演练仓库验证。上述规则集依据 GitHub 文档整理，尚未在启用后验证直接推送被拒与主管 App 完成合并。管理员可以在获准的测试仓库用三个现有角色核对这两项。 [演练记录](deployment-trial.md#github-三角色协作复验)
