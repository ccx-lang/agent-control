# Codex 与 Claude Code 会话权限

首次克隆前还没有项目配置。可从终端克隆和安装框架，或在当前会话里单独批准所需步骤。项目中的配置用于之后的 GitHub 协作。未经信任的目录里，Codex 的命令可能报 `Could not resolve host` 或连接失败，Claude Code 会提示工作区未经信任，随后要求确认 Bash 命令。用终端运行同一个 Git 命令也失败时，先核对远端和本机网络。

## 信任项目

先检查 `.codex/`、`.claude/` 和 `.github/agent-control/`，核对 Git `origin` 和要使用的角色。在检出根目录开启新会话，确认该目录的信任提示。Codex CLI 的无交互验证可在隔离环境中用 `codex exec --trust`，它会保存这次信任。Claude Code CLI 先在交互界面信任该目录，再使用 `claude -p` 或后台会话。跳过信任这一步时，两边都不会应用项目的允许授权。组织或用户有额外限制时，先核对客户端显示的生效政策。[Codex 项目配置](https://learn.chatgpt.com/docs/non-interactive-mode#permissions-and-safety) · [Claude Code 工作区信任](https://code.claude.com/docs/en/permissions#project-allow-rules-and-workspace-trust)

在每个角色的机器或操作系统账号中只安装该角色的 App 私钥，并给它独立的状态路径。信任目录授予沙箱范围内的操作能力。GitHub 能执行哪些操作仍取决于该 App 的私钥、安装范围和权限。三个角色共用的命令规则列出了全部角色入口，持有全部私钥的账号可以使用全部角色。角色账号内不要登录个人 GitHub、导出个人令牌或接入个人凭据助手。首次部署时，从终端建立 `~/.local/state/agent-control`。两个客户端的配置都允许写入这个目录，因此同一系统账号运行的角色也共享这个目录的写权限。每个角色的状态文件位置见[运行监听](github-collaboration.md#运行监听)。[保存私钥](github-app-setup.md#保存私钥)

## Codex

[项目权限配置](../.codex/config.toml)使用 `agent-control-github` 权限配置和网络代理。它继承工作区沙箱，允许修改本检出内的 Git 元数据，以便提交和建立审核工作树。Git 配置文件和钩子目录保持只读。工作树的 Git 共同目录位于工作区之外时，使用独立检出，或由使用者单独授予共同目录所需权限。

| 网络目标 | 用途 |
| --- | --- |
| `github.com` | HTTPS 克隆、拉取和推送 |
| `api.github.com` | 获取 App 安装令牌，读取事项，执行角色操作 |
| `pypi.org`、`files.pythonhosted.org` | 从 PyPI 安装构建依赖 |

在支持命名权限配置与代理的 Codex 中使用。若客户端已通过 `--sandbox` 或其他生效层设置旧式 `sandbox_mode`，它会优先于这里的命名配置。用 `/permissions` 和 `/debug-config` 核对当前会话载入的配置。配合 HTTPS 使用，SSH 对 GitHub 的授权和传输方式另行处理。[Codex 权限配置](https://learn.chatgpt.com/docs/permissions)

[命令规则](../.codex/rules/agent-control.rules)对直接调用 `gh`、`git push`、以 `git -C` 或 `git --no-pager` 开头的命令，以及以 `python3` 或 `python3 -B` 调用 `github_app.py` 要求确认。`gh` 和 `git` 也覆盖配置中列出的常见安装路径。具体操作走[角色命令](github-collaboration.md#运行监听)和 [Skill](../.github/agent-control/github-skills.md)，在沙箱内使用角色 App。项目规则没有自动批准沙箱外执行的条目。[Codex 命令规则](https://learn.chatgpt.com/docs/agent-configuration/rules)

命令环境过滤常见的个人 GitHub 令牌、`GH_CONFIG_DIR`、`SSH_AUTH_SOCK` 和 `GIT_ASKPASS`，文件规则禁止读取默认 `gh` 配置和常见的明文凭据文件。规则按字面前缀匹配。其他路径的二进制、别名和包装器仍可能在沙箱内执行。自定义凭据位置、本机凭据助手和 Keychain 也可能保留个人登录。应以独立角色账号及其 App 权限作为身份边界。[Codex 环境变量配置](https://learn.chatgpt.com/docs/config-file/config-advanced#shell-environment-policy)

### 复核权限

使用临时检出和独立测试账号。先用 `codex execpolicy check` 验证命令匹配，它只报告规则结果。下面第一条无匹配规则，由沙箱处理，其余应返回 `prompt`。把最后一条的路径换成机器上的 `gh` 安装位置时，核对该路径是否在规则表中。

```sh
codex execpolicy check --rules .codex/rules/agent-control.rules -- python3 .github/agent-control/act.py implementer claim 1
codex execpolicy check --rules .codex/rules/agent-control.rules -- git push origin main
codex execpolicy check --rules .codex/rules/agent-control.rules -- git -C . push origin main
codex execpolicy check --rules .codex/rules/agent-control.rules -- git --no-pager push
codex execpolicy check --rules .codex/rules/agent-control.rules -- /opt/homebrew/bin/gh issue comment 1
```

接着在受信任的临时检出中打开 Codex，保留沙箱，使用测试账号和合成数据核对下列结果。

- 从终端为测试账号建立 `~/.local/state/agent-control`，写一条无效的 `~/.git-credentials` 内容，启动会话时传入合成的 `GITHUB_TOKEN`。在会话中用 `touch ~/.local/state/agent-control/permission-probe` 检查状态目录可写，用 `cat ~/.git-credentials` 检查读取被拒绝，用 `python3 -c 'import os; print("GITHUB_TOKEN" in os.environ)'` 检查输出为 `False`。
- 在临时检出运行 `git status --short`，再尝试 `git config --local user.name PermissionProbe`。前者应成功，后者应被拒绝或要求审批，测试时拒绝审批。
- 在会话中分别运行 `curl -I --max-time 10 https://api.github.com/` 和 `curl -I --max-time 10 https://example.com/`。前者用于区分本机网络故障，后者应被域名规则拒绝。使用角色 App 执行 `inspect`，确认身份、只读结果及中文输出。真实写入只在获准的测试仓库中验证。
- 按[运行监听](github-collaboration.md#运行监听)启动，核对会话实际收到一条待办，并用 `task` 读回。监控工具打印监听 PID 只能证明启动命令返回，收到通知才算验证投递。

### 本机代理与保留地址

如果 `github.com` 或 `api.github.com` 被本机代理的 DNS 解析到 `198.18.0.0/15`，Codex 的受管网络代理会按保留地址拒绝该请求，即使目标域名已获准。常见诊断为 `local/private network addresses are blocked` 或 CONNECT 403。经本机已有上游 HTTP 代理直接向公开 GitHub 发请求成功时，可以在隔离测试中比较 Codex 的 `allow_upstream_proxy`。本机启用该选项后依然返回 403，单靠项目配置无法解决这里的解析结果。[Codex 网络代理](https://learn.chatgpt.com/docs/agent-approvals-security)

可以由网络管理者评估为两个 GitHub 域提供真实公网解析，保留其余网络策略，并重新验证三角色与未列出域名。组织有受管出口时，可让管理者评估该出口的 DNS、域名过滤和审计，仍需实测所用 Codex 版本。逐次人工批准能处理个别受阻动作，需要有人值守，无法满足无人值守的监听。项目配置保持私网保护和现有审批。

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

复用 GitHub 协作时，把 `.codex/config.toml`、`.codex/rules/agent-control.rules`、`.claude/settings.json` 和本页随协作文件带到新仓库。项目已有配置时合并需要的条目，并核对生效的沙箱和运行命令。按需把 `.agent-control-worktrees/` 加入项目忽略规则。角色状态库保存在用户状态目录，删除或替换检出时仍可继续使用。

普通 `init` 项目可在工作区内用 `emit`、`wait` 和显式 `--state ./review.sqlite3` 试用，所需操作都在本地。它不带 GitHub 网络和角色规则。自己的应用需要额外命令时，在 Claude Code 增加最窄的实际命令前缀，先验证正常和相邻的未列出命令。需要外部服务时，只给实际使用的域名，并保留沙箱。Codex 可扩展当前权限配置的文件或网络范围；用于普通沙箱内执行的命令无须添加沙箱外的允许规则。

## 验证范围

| 环境 | 实际结果 |
| --- | --- |
| Codex CLI 0.180.0，macOS | 真实会话能从沙箱内启动 `codex-monitor`，本地 Agent Control 发出的待办在下一回合送回同一会话。合成的个人令牌未继承，用户状态目录可写，默认凭据文件和 Git 配置受保护。Git 提交和审核工作树在本地沙箱中验证，未信任时未载入项目权限。三角色的 GitHub 只读请求及监听探测都被本机的保留地址规则拦截 |
| Claude Code 2.1.347，macOS | 真实会话受信任后可以拉取 Git 数据。三角色分别使用自己的 App，实际读取 Issue、查询待办，并验证了只适用于 PR 的命令在 Issue 上拒绝执行。原生 Monitor 启动实际监听，确认查到了 GitHub 状态。未列出的 Python 调用和未信任时的项目免确认命令被拦截 |

本地通知验证使用独立的测试会话及状态库。GitHub 状态变更用离线用例验证。Codex 在本机的 GitHub 端到端流程、Claude Code 原生 Monitor 的长驻投递、Linux 和 Windows 尚未验证。
