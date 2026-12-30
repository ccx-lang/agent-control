# Codex 与 Claude Code 会话权限

首次克隆前还没有项目配置。可从终端克隆和安装框架，或在当前会话里单独批准所需步骤。项目中的配置用于之后的 GitHub 协作。未经信任的目录里，Codex 的命令可能报 `Could not resolve host` 或连接失败，Claude Code 会提示工作区未经信任，随后要求确认 Bash 命令。用终端运行同一个 Git 命令也失败时，先核对远端和本机网络。

## 信任项目

先检查 `.codex/`、`.claude/` 和 `.github/agent-control/`，核对 Git `origin` 和要使用的角色。在检出根目录开启新会话，确认该目录的信任提示。Codex CLI 的无交互验证可在隔离环境中用 `codex exec --trust`，它会保存这次信任。Claude Code CLI 先在交互界面信任该目录，再使用 `claude -p` 或后台会话。跳过信任这一步时，两边都不会应用项目的允许授权。组织或用户有额外限制时，先核对客户端显示的生效政策。[Codex 项目配置](https://learn.chatgpt.com/docs/non-interactive-mode#permissions-and-safety) · [Claude Code 工作区信任](https://code.claude.com/docs/en/permissions#project-allow-rules-and-workspace-trust)

在每个角色的机器或操作系统账号中只安装该角色的 App 私钥，并给它独立的状态路径。信任目录授予沙箱范围内的操作能力。GitHub 能执行哪些操作仍取决于该 App 的私钥、安装范围和权限。三个角色在同一账号中共用的命令规则列出了全部角色入口；持有全部私钥的账号可以使用全部角色。需要隔离角色时，分别运行账号或环境，且不要在这些环境里导出个人 GitHub 令牌。[保存私钥](github-app-setup.md#保存私钥)

## Codex

[项目权限配置](../.codex/config.toml)使用 `agent-control-github` 权限配置和网络代理。它继承工作区沙箱，允许修改本检出内的 Git 元数据，以便提交和建立审核工作树。Git 配置文件和钩子目录保持只读。工作树的 Git 共同目录位于工作区之外时，使用独立检出，或由使用者单独授予共同目录所需权限。

| 网络目标 | 用途 |
| --- | --- |
| `github.com` | HTTPS 克隆、拉取和推送 |
| `api.github.com` | 获取 App 安装令牌，读取事项，执行角色操作 |
| `pypi.org`、`files.pythonhosted.org` | 从 PyPI 安装构建依赖 |

在支持命名权限配置与代理的 Codex 中使用。若客户端已通过 `--sandbox` 或其他生效层设置旧式 `sandbox_mode`，它会优先于这里的命名配置。用 `/permissions` 和 `/debug-config` 核对当前会话载入的配置。配合 HTTPS 使用，SSH 对 GitHub 的授权和传输方式另行处理。[Codex 权限配置](https://learn.chatgpt.com/docs/permissions)

[命令规则](../.codex/rules/agent-control.rules)要求直接执行 `gh`、`git push` 或用 `python3`、`python3 -B` 执行 `github_app.py` 时询问。规则按字面前缀匹配，其他调用形式仍受沙箱约束。日常工作用 [角色命令](github-collaboration.md#运行监听)和 [Skill](../.github/agent-control/github-skills.md)。它们在沙箱内运行，仍受文件和网络限制。Codex 的规则用于沙箱外审批，项目规则没有自动批准沙箱外执行的条目。范围内的其他普通命令也可能按沙箱规则执行；访问范围外的文件或目标时，由当前审批和沙箱政策处理。[Codex 命令规则](https://learn.chatgpt.com/docs/agent-configuration/rules)

```sh
codex execpolicy check --rules .codex/rules/agent-control.rules -- python3 .github/agent-control/act.py implementer claim 1
codex execpolicy check --rules .codex/rules/agent-control.rules -- git push origin main
```

第一条应显示无匹配规则，由沙箱处理。第二条应显示 `prompt`。转送长驻监听时，可由操作人在独立终端启动 `codex-monitor` 并指定会话。权限配置没有向工作区开放 Codex 的控制套接字。

## Claude Code

[项目设置](../.claude/settings.json)启用沙箱并禁止自动退回到沙箱外执行。沙箱不可用时会报错，Linux 上先检查 `bubblewrap` 和 `socat`。设置只预先批准具体的 Bash 命令前缀，Monitor 运行同样的监听命令。使用文档中的实际程序名和参数顺序。换写 `python3 -B`、把程序放进另一个包装器或增加不匹配的操作时，可能需要确认。

| 命令 | 用途 |
| --- | --- |
| `agent-control .github/agent-control/ROLE.py` 的 `check`、`watch`、`wait`、`pending`、`task` | 检查、监听和读取任务。用明确的角色和库路径 |
| `python3 .github/agent-control/act.py ROLE inspect` 或 `comment` | 用该角色的 App 读取事项或发表评论 |
| 主管的 `create`、`ready`、`block`、`unblock`、`cancel`、`return`、`release`、`merge` | 派发、处理阻塞、退回和合并，仍按 Skill 核对适用审批和验收条件 |
| 实现者的 `claim`、`open`、`submit`、`block`、`stop` | 领取、送审、报告阻塞和确认撤回 |
| 审核者的 `approve`、`request-changes` | 针对核对过的头提交给出结论 |
| `git pull --ff-only`、`git fetch origin …`、`git switch …`、`git add …`、`git commit …`、`git worktree add --detach …`、`git worktree remove …` | 更新、实现、提交及创建与清理审核工作树 |

Claude Code 用受项目信任控制的 `WebFetch(domain:…)` 规则允许与 Codex 表中相同的主机。这些规则同时供 Bash 沙箱的网络策略和 `WebFetch` 使用。其他目标仍要按会话政策确认。用 `/permissions` 和 `/sandbox` 核对生效规则。命令规则之外，Claude Code 自带的只读命令仍按已有策略处理。[Claude Code Bash 沙箱](https://code.claude.com/docs/en/sandbox-reference) · [命令规则](https://code.claude.com/docs/en/permissions#tool-specific-permission-rules)

`github_app.py ROLE COMMAND` 能运行任意后续命令，所以它未列入 Claude Code 的允许条目。需要读 GitHub 时，用 `act.py ROLE inspect`。仓库内的 Python 脚本可以被有写权限的会话编辑，允许一个命令形式只表示其进程在现有沙箱内运行。可写代码仍能在此范围内访问可读文件、使用已有角色凭据及访问允许域名。启动会话前要检查这些脚本，按角色和账号隔离凭据，并保留 GitHub 自身的权限和审核要求。浏览器确认、App 私钥操作、个人账号操作和发布仍按各自授权执行。

### macOS 上的 `gh` 证书错误

旧版 `gh` 可能在沙箱内报 `x509: OSStatus -26276`。本次验证换用了用 Go 1.27 构建的 `gh` 2.108.0，并在启动会话的终端把 `SSL_CERT_FILE` 指向本机可信的 CA 证书包。Go 1.27 支持在 macOS 上用此参数指定证书根，TLS 校验和沙箱继续生效。该路径由操作人选择，无须进仓库。[Go 证书库说明](https://pkg.go.dev/crypto/x509#SystemCertPool) · [Claude Code TLS 排错](https://code.claude.com/docs/en/sandbox-troubleshooting#gh-gcloud-or-terraform-fails-tls-verification-on-macos)

## 复用到自己的项目

复用 GitHub 协作时，把 `.codex/config.toml`、`.codex/rules/agent-control.rules`、`.claude/settings.json` 和本页随协作文件带到新仓库。项目已有配置时合并需要的条目，并核对生效的沙箱和运行命令。按需把 `.agent-control-state/`、`.agent-control-worktrees/` 加入项目忽略规则。这些共享文件不保存本机路径或个人设置。

普通 `init` 项目可在工作区内用 `emit`、`wait` 和显式 `--state ./review.sqlite3` 试用，所需操作都在本地。它不带 GitHub 网络和角色规则。自己的应用需要额外命令时，在 Claude Code 增加最窄的实际命令前缀，先验证正常和相邻的未列出命令。需要外部服务时，只给实际使用的域名，并保留沙箱。Codex 可扩展当前权限配置的文件或网络范围；用于普通沙箱内执行的命令无须添加沙箱外的允许规则。

## 验证范围

| 环境 | 实际结果 |
| --- | --- |
| Codex CLI 0.180.0，macOS | 真实会话里的静态检查和三角色命令可以执行，Git 提交和审核工作树在本地沙箱中验证。未列在权限配置里的网络目标被拒绝，直接改 Git 配置被拦截。未信任时未载入项目权限 |
| Claude Code 2.1.347，macOS | 真实会话受信任后可以拉取 Git 数据。三角色分别使用自己的 App，实际读取 Issue、查询待办，并验证了只适用于 PR 的命令在 Issue 上拒绝执行。原生 Monitor 启动实际监听，确认查到了 GitHub 状态。未列出的 Python 调用和未信任时的项目免确认命令被拦截 |

Codex 的 GitHub HTTPS 查询在本机因为 DNS 返回保留网段地址而被代理拒绝，报 `local/private network addresses are blocked`。尚需在返回公网地址的网络上核对该路径。此次角色试验只读取真实 GitHub 数据。GitHub 状态变更继续用离线用例验证，Claude Code 原生 Monitor 的长驻投递、Linux 和 Windows 尚未验证。
