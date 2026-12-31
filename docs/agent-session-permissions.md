# 会话权限

第一次克隆或安装时，可以从终端准备框架与目标检出，也可以在会话中批准所需的命令。角色的凭据、状态路径和网络策略由部署者配置。已有待办在重启时沿用原状态库。[角色监听指南](../.github/agent-control/listener.md)

## Codex

默认工作区沙箱内的命令不能联网。Git 克隆和拉取、从包索引安装框架、角色的 GitHub 操作及监听查询都会受影响。常见现象是 Git 报 `Could not resolve host`、pip 无法连接包索引，或监听的 GitHub 查询报连接失败。项目不提供 Codex 权限规则和网络配置。[Codex 沙箱](https://learn.chatgpt.com/docs/sandboxing)

需要减少逐条确认时，可在目标检出用 `codex --approve-for-me` 启动 CLI。桌面端可在权限菜单选择 **Approve for me**。工作区沙箱继续限制网络。需要联网的命令单独提出请求，由自动审核按会话意图与现行策略批准或拒绝。获准的命令可能在沙箱外运行，使用本机可用的文件和凭据。审核拒绝、需要人工决定或组织策略限制时，操作仍可能停下。三角色演练使用这一方式走完 GitHub 协作流程。[自动审核](https://learn.chatgpt.com/docs/sandboxing/auto-review) · [CLI 选项](https://learn.chatgpt.com/docs/cli/reference#global-flags) · [三角色演练](deployment-trial.md#github-三角色协作复验)

自行放行命令前检查程序、参数和它能调用的脚本。在沙箱内开放域名后，能访问该域名的程序也可能使用本机已有凭据。直接运行 `gh` 或 `git push` 使用本机配置的凭据，如果已登录个人 GitHub 账号，就会以个人身份操作。日常角色操作通过 `act.py` 使用对应 App。启用受管网络代理的环境如果把 GitHub 解析到 `198.18.0.0/15` 等保留地址，请求可能报 `local/private network addresses are blocked` 或 CONNECT 403，即使域名已获准。由部署者按本机 DNS 和组织网络策略处理。[角色凭据](github-app-setup.md#直接使用-app-身份)

## Claude Code

从目标检出打开会话。检查 [`.claude/settings.json`](../.claude/settings.json) 与 `.github/agent-control/` 后接受工作区信任提示，项目的允许条目才生效。可用 `/permissions` 和 `/sandbox` 检查生效的规则。项目启用 Bash 沙箱，沙箱不可用时会报错。在 Linux 上检查 `bubblewrap` 和 `socat` 是否已安装。[工作区信任](https://code.claude.com/docs/en/permissions#project-allow-rules-and-workspace-trust) · [Bash 沙箱](https://code.claude.com/docs/en/sandbox-reference)

| 允许项 | 用途 |
| --- | --- |
| 各角色的 `state-path`、`status`、`check`、`watch`、`wait`、`pending`、`task` | 查找原状态库、确认监听、排错和查看待办。Monitor 执行同一条 `watch` 命令 |
| 各角色的 `act.py` 工作流命令 | 用相应 App 读取事项、发表评论及执行该角色的流程操作。按 Skill 中的程序名和参数顺序运行 |
| `git pull --ff-only`、`git fetch origin …`、`git switch …`、`git add …`、`git commit …`、`git worktree add --detach …`、`git worktree remove …` | 同步检出、提交改动、创建和清理审核工作树 |
| `github.com`、`api.github.com`、`pypi.org`、`files.pythonhosted.org` | GitHub HTTPS 读写和依赖下载，使用 `WebFetch(domain:…)` 配置 |
| `~/.local/state/agent-control` | 在检出目录之外写入角色状态。同一系统账号的角色共用此目录的写权限 |

放行清单包含三个角色的入口。让每个运行账号只持有它所需角色的 App 私钥。可编辑的脚本仍能在沙箱允许的范围内使用凭据和网络，启动前要检查脚本。通用的 `github_app.py ROLE COMMAND` 能执行任意后续命令，因此单独由部署者从终端使用。参数与清单不匹配时，由当前 Claude Code 策略决定是否询问或拒绝。

macOS 上若旧版 `gh` 在沙箱内出现 `x509: OSStatus -26276`，检查客户端版本和 CA 证书配置。此前在 `gh` 2.108.0 用 `SSL_CERT_FILE` 指定可信证书包后通过验证。[Claude Code TLS 排错](https://code.claude.com/docs/en/sandbox-troubleshooting#gh-gcloud-or-terraform-fails-tls-verification-on-macos)

## 复用到自己的项目

使用 Claude Code 时，可从选定的框架版本复制 `.claude/settings.json`。已有同名文件时，将所需角色条目、网络目标和状态目录写入合并后的配置，再核对生效规则。审核使用 `.agent-control-worktrees/` 时，可把它加入目标仓库的忽略文件。新增命令时，为实际入口添加尽量具体的前缀，并测试相邻的未列命令。

目标检出还没有 `.claude/settings.json` 时，可以从当前指定的框架检出复制。把 `framework_checkout` 改为实际路径。

```sh
framework_checkout=../agent-control
git -C "$framework_checkout" archive HEAD .claude/settings.json | tar -xf -
```

普通 `init` 应用可用工作区内的状态文件、本地 `emit` 和 `wait` 完成试用，无须复制 GitHub 角色配置。应用需要联网或访问目录外的状态文件时，部署者按所用客户端配置。
