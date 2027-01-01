# GitHub 协作

安装后，从目标 Git 检出运行配置检查。第一次运行会列出要补的设置。

```sh
agent-control apps run github setup-check
```

各角色分开部署时，改用 `agent-control apps run github setup-check --role implementer`，并将 `implementer` 换成本机角色。三角色共用的 `apps.json` 仍需填完整。[检查配置](app-setup.md#检查配置)

在 `apps.json` 填写自己的三角色 GitHub App 的 slug 和 Client ID，将 App 安装到目标仓库，并放置对应私钥。按[GitHub App 配置](app-setup.md)核对权限和仓库安装范围。私钥和 Webhook 密钥由部署者管理。默认目录为 `~/.config/github-app-priv-key/`，既有部署可以通过 `AGENT_CONTROL_KEYS` 继续使用原目录。

角色流程和 Skill 位于本目录。主管用 `create` 将 Issue 放入队列，用 `ready` 开放下一项。打开目标仓库的 Agent 会话，按[运行监听](listener.md)启动自己的角色。接手现有部署时按[迁移步骤](#从旧配置迁移)选择状态文件。

## 安装后的版本管理

提交安装命令生成的完整 `.agent-control/github/` 配置，包括角色流程、Skill、离线用例、`labels.json`、`events.json`、`apps.json`、`drafts.json`、`stalls.json`、`idle.json`、`idle-prompts.md` 和 `.installed.json`。安装记录用于合并模板更新，`apps.json` 只保存 App 的 slug 和 Client ID。

分支检出、状态库和会话本地规则留在本机。可把下面的条目加到项目的 `.gitignore`。

```gitignore
.agent-control-worktrees/
*.sqlite3
*.sqlite3-wal
*.sqlite3-shm
/.claude/settings.local.json
/.codex/rules/agent-control.local.rules
```

私钥和 Webhook 密钥保存在仓库外。按 [已打开会话的密钥目录](listener.md#已打开会话的密钥目录)设置运行环境。

## 项目规则与模板

目标仓库的 `AGENTS.md` 规定该项目的目标分支、送审前检查和审核要求，项目规则优先于通用模板。要改变各角色何时做什么，修改本目录的 `lead.md`、`implementer.md`、`reviewer.md` 和 `events.json`。处理做法放在 `github-skills.md`，也可引用本项目已有的 Skill。

已有角色文档可以保留，在本目录的角色流程中合入其规则或链接到它们。接续已有状态库时保留活跃流程的步骤编号、标题和引用。仓库普通标签继续使用。在 `labels.json` 保留应用要求的六个 `status:` 名称和含义，可采用仓库现有的颜色及描述。接入时先由主管核对旧状态标签如何对应这些状态。[标签设置](app-setup.md#创建仓库标签)

首次安装遇到已有的同名文件时，先备份到其他目录，再生成带有 `.installed.json` 的普通配置文件并合入项目内容。已有安装记录时用 `apps update github`，项目和模板同时改过的文件按[更新 GitHub 应用](#更新-github-应用)合并。

## 安装及权限检查

按三个角色需要的权限创建 App。三个 App 的 slug 和 Client ID 填入同一个 `apps.json`，各运行账号只持有所需角色的私钥。按[创建仓库标签](app-setup.md#创建仓库标签)配置标签。配置检查后，可运行离线验收和预览实际查询，将 `implementer` 换成实际角色。

```sh
agent-control apps run github test
agent-control apps run github act implementer state-path
agent-control apps run github role implementer check --probe
```

默认保留会话审批。若需要为状态检查减少确认，可参考同目录的 `codex-example.rules` 和 `claude-code-example.json`。用 `uv tool dir` 找到工具目录，在规则中写明安装解释器的绝对路径并指定一个角色。解释器使用 `-I` 以限制来自当前目录与 Python 环境变量的模块加载。该工具环境和依赖可执行文件应放在会话不可写的位置。项目不应默认启用放行规则。

[正文](github-skills.md#正文文件)和 `--comments` 指定的行内意见会发到 GitHub。即使已隔离代码，检出内的敏感文件或标准输入仍可能泄露。对发布、Git 写入、文件参数和外部查询保留审批。Webhook 密钥只用来接受和验证 GitHub 的唤醒信号，由部署者指定。

## 选择目标仓库

从目标检出根目录运行。Git 的 `origin` 读取和推送地址要指向同一个 GitHub 仓库。支持 `https://github.com/OWNER/REPO.git` 及 GitHub 的标准 SSH 地址。

## 在放行后运行完整 CI

项目可以启用 `drafts.json`，让 PR 在审核和修订期间保持草稿。默认沿用直接打开 PR 的方式。配置 GitHub Actions、目标分支必需检查和超时见[草稿放行](app-setup.md#草稿放行)。

## 准备监控工具

Codex 会话需要公开的 [codex-monitor](https://github.com/ccx-lang/codex-monitor) 和支持队列投递的 Codex CLI。按该工具的指南安装，并确认 `codex-monitor --help` 可用。Claude Code 可用原生 Monitor。也可按[监听指南](listener.md)前台等待。

## 从旧配置迁移

1. 清点开放的 Issue、PR、当前头提交和未完成工作，记录原工具版本、启动命令、角色、会话、状态文件和 Webhook 设置。用原工具核对未完成待办。切换会话时同时核对原监控的转送日志。停旧工具前，维护者可先建 App 和仓库标签，在独立工作树准备 `.agent-control/github/`，按仓库现有流程开 PR，经审核由有权限的维护者合入目标分支。切换事项的状态标签等旧工具退出后再处理。
2. 停止同一目标仓库的全部旧监听及相应 Webhook 接收器，确认退出后[备份配置和状态](#备份状态)。同一仓库始终只运行一种协作工具。
3. 在目标检出使用已合入的配置。仍需首次生成时，运行 `agent-control apps install github`，按[项目规则与模板](#项目规则与模板)合入已有流程、标签和 App 配置。旧协作目录或链接形式的安装目录先移到备份位置。已有安装记录时按[更新 GitHub 应用](#更新-github-应用)处理。继续使用原有 App 时沿用密钥。接续 Webhook 时按[接收器说明](app-setup.md#可选的-webhook-唤醒)配置原端口和转送地址。
4. 从其他工具接手时，在启动新监听前移除原流程管理事项上的旧 `status:` 派发标签。让旧账号已领取且要交接的 Issue 回到队列，由主管逐项开放后重新领取。旧账号创建的 PR 由原作者或维护者收尾，需纳入新流程时按[替代 PR 的做法](#从其他工具接手)处理。按下方选择状态文件。从目标检出运行 `agent-control apps run github setup-check`，各角色按[启动与重启](listener.md#启动与重启)确认就绪并用 `pending` 核对待办。

### 备份状态

将配置和状态备份到仓库外。原工具有自己的备份方法时按它的说明处理。备份 SQLite 时，可在新建的备份目录执行 `sqlite3 "$STATE" '.backup lead.sqlite3'`。将 `STATE` 设为原库的绝对路径，每个角色使用各自的备份文件名。

### 从早期 agent-control 接续

使用原角色状态库的绝对路径。相同角色和原流程的待办与查询进度留在库中。应用按[计划重启的方式](listener.md#启动与重启)使用 `--no-recovery` 接续，待发通知照常发送。

### 从其他工具接手

- 为每个角色使用新的状态库，单独归档原工具的状态。主管按清点记录核对未完成工作，人工交接任务 ID 和执行进度。
- 其他账号开的 PR 无法通过实现者 App 的 `submit` 或 `submit-update` 接续。可在切换前用旧工具收尾，或切换后由原作者和维护者手工处理。若要纳入新流程，把原改动带到新的功能分支，由实现者 App 开替代 PR，链接原 PR 和讨论，再由当前审核者 App 审核。主管核对替代关系后安排收尾。
- 新库以评论源首次成功查询的时间为起点。用 `act ROLE inspect N` 查看对应事项的讨论和审核，人工交接首次成功查询前仍未处理的评论。

## 安装指定版本

使用 uv 安装，先将命令中的 `COMMIT` 改为要部署的完整 Git 提交号。替换运行中的版本前按[更新步骤](#更新-github-应用)停监听。

```sh
uv tool install --reinstall 'git+https://github.com/ccx-lang/agent-control@COMMIT'
agent-control --version
agent-control apps list
"$(uv tool dir)/agent-control/bin/python" -c 'from importlib.metadata import distribution; print(distribution("agent-control").read_text("direct_url.json"))'
```

`agent-control --version` 显示框架版本，`apps list` 显示工具包内的 GitHub 应用版本，项目 `.agent-control/github/.installed.json` 记录当前模板版本。从 Git 安装时，最后一条命令输出的 `vcs_info.commit_id` 是实际安装的提交。版本号相同的提交也用它区分。切换或回退前记录该提交。 [uv 命令说明](https://docs.astral.sh/uv/reference/cli/#uv-tool-install)

## 更新 GitHub 应用

1. 记下当前工具提交、每个受影响仓库的角色、状态路径及 `pending`。按[启动与重启](listener.md#启动与重启)停止所有使用该工具环境的监听及相应 Webhook 接收器。确认退出后[备份配置和状态](#备份状态)，配置备份中包含 `.installed.json`。
2. 按[安装指定版本](#安装指定版本)切换工具包，并核对工具版本。从各目标检出运行 `agent-control apps update github`。如果工具按未固定提交的来源安装，也可用 `uv tool upgrade agent-control`。
3. 如有冲突，导出新版模板并把需要的内容合入项目文件，再明确确认合并。以下以 `github-skills.md` 为例，多文件分别指定 `--accept-merged`。运行 `agent-control apps run github setup-check` 和 `agent-control apps run github test` 做启动前检查。

   ```sh
   agent-control apps template github github-skills.md > github-skills.incoming.md
   # 将需要的内容合入 .agent-control/github/github-skills.md 后执行
   agent-control apps update github --accept-merged github-skills.md
   ```

4. 启动相应 Webhook 接收器，用原绝对状态路径按[计划重启](listener.md#启动与重启)接续监听，核对就绪状态和未完成待办。

## 回到原部署

先记录新部署尚未完成的工作，停止该仓库的新监听和 Webhook 接收器，确认退出并保留新配置与状态。回到早期 agent-control 时，若多个仓库共用这个工具环境，先按[更新步骤](#更新-github-应用)停止该环境的监听及接收器。用[安装指定版本](#安装指定版本)重装原提交，并使用与它配套的配置和 `.installed.json` 备份。模板更新命令只支持向前更新。恢复从旧工具切换前的部署时，用原工具版本、配置、状态和启动命令。

恢复原状态库或切换前的一致性备份。新工具运行期间发布的评论、标签、PR 和提交仍在 GitHub。对新 App 创建的 PR，核对原工具能否按该作者身份和当前草稿状态接续。不能接续的由维护者手工处理，按原流程决定保留草稿或重新送审。已合入目标分支的安装配置若需撤回，通过仓库现有 PR 流程处理。按当前远端状态核对交接清单，启动原接收器和监听，用原工具确认未完成待办。将新库保留下来供后续重新接续。

## 使用内容过滤器的仓库

安装版推送使用独立的 Git 配置，并跳过检出的钩子。它不会运行 Git LFS 上传或项目的内容过滤器。使用这些工具的仓库请由维护者按照仓库已有的推送流程处理。文件时间刷新后，隔离检查可能把经过过滤的文件报告为未提交的修改。
