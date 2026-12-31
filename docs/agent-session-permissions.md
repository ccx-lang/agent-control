# 会话权限

第一次克隆或安装时，可以从终端准备框架与目标检出，也可以在会话中批准所需的命令。角色的凭据、状态路径和网络策略由部署者配置。已有待办在重启时沿用原状态库。[角色监听指南](../.github/agent-control/listener.md)

## Codex

默认工作区沙箱内的命令不能联网。Git 克隆和拉取、从包索引安装框架、角色的 GitHub 操作及监听查询都会受影响。常见现象是 Git 报 `Could not resolve host`、pip 无法连接包索引，或监听的 GitHub 查询报连接失败。[Codex 沙箱](https://learn.chatgpt.com/docs/sandboxing)

需要减少逐条确认时，可在目标检出用 `codex --approve-for-me` 启动 CLI。桌面端可在权限菜单选择 **Approve for me**。工作区沙箱继续限制网络。需要联网的命令单独提出请求，由自动审核按会话意图与现行策略批准或拒绝。获准的命令可能在沙箱外运行，使用本机可用的文件和凭据。审核拒绝、需要人工决定或组织策略限制时，操作仍可能停下。三角色演练使用这一方式走完 GitHub 协作流程。[自动审核](https://learn.chatgpt.com/docs/sandboxing/auto-review) · [CLI 选项](https://learn.chatgpt.com/docs/cli/reference#global-flags) · [三角色演练](deployment-trial.md#github-三角色协作复验)

自行放行命令前检查程序、参数和它能调用的脚本。在沙箱内开放域名后，能访问该域名的程序也可能使用本机已有凭据。直接运行 `gh` 或 `git push` 使用本机配置的凭据，如果已登录个人 GitHub 账号，就会以个人身份操作。日常角色操作通过 `act.py` 使用对应 App。启用受管网络代理的环境如果把 GitHub 解析到 `198.18.0.0/15` 等保留地址，请求可能报 `local/private network addresses are blocked` 或 CONNECT 403，即使域名已获准。由部署者按本机 DNS 和组织网络策略处理。[角色凭据](github-app-setup.md#直接使用-app-身份)

### 可选的命令放行

部署者可将 [Codex 规则示例](../.github/agent-control/codex.example.rules)复制到 `.codex/rules/agent-control.local.rules`，修改副本里的 `repository` 和 `role`，并从受信任的目标检出重开会话。一个副本选择一个角色。示例匹配该角色的 `act.py`、控制器及明确的监控启动命令。通用 App 包装器 `github_app.py`、`gh` 和 `git push` 仍走正常审批。停用时移出该规则文件并重开会话。[Codex 命令规则](https://learn.chatgpt.com/docs/agent-configuration/rules)

这里放行的是命令。匹配的请求在沙箱外执行，免逐条询问，并能使用宿主机网络。直接配置网络权限则是扩大沙箱内可访问的网络范围。公开 Issue 中的文字可能诱导会话改写可写的 `act.py`，再以已放行的命令运行它。仅在可信检出选用此示例。需要人工判断时，沿用常规审批。

复制前可核对下列两条，分别应匹配 `allow` 和返回空的 `matchedRules`。改了角色后，检查相应角色的命令。

```sh
codex execpolicy check --rules .github/agent-control/codex.example.rules -- python3 .github/agent-control/act.py implementer inspect 1
codex execpolicy check --rules .github/agent-control/codex.example.rules -- git push origin main
```

## Claude Code

[Claude Code 设置示例](../.github/agent-control/claude-settings.example.json)由部署者选用。启用前检查角色脚本、安装适用的沙箱依赖，并确认沙箱内 GitHub HTTPS 可用。Linux 需要 `bubblewrap` 和 `socat`。macOS 的旧版 `gh` 可能报 `x509: OSStatus -26276`。此前用 `gh` 2.108.0 和指向可信 CA 证书包的 `SSL_CERT_FILE` 验证成功。[TLS 排错](https://code.claude.com/docs/en/sandbox-troubleshooting#gh-gcloud-or-terraform-fails-tls-verification-on-macos)

可先在目标检出用 `claude --settings .github/agent-control/claude-settings.example.json` 试用一次。要在本机持续使用，将示例复制到 `.claude/settings.local.json`，已有该文件时合并所需条目，并把本地设置排除在提交之外。用 `/permissions` 和 `/sandbox` 核对生效设置。停用时重开会话并省略 `--settings`，或从本地设置移除本次添加的条目。[设置作用域](https://code.claude.com/docs/en/settings#settings-files-and-who-they-affect) · [Bash 沙箱](https://code.claude.com/docs/en/sandbox-reference)

| 允许项 | 用途 |
| --- | --- |
| 各角色的 `state-path`、`status`、`check`、`watch`、`wait`、`pending`、`task` | 查找原状态库、确认监听、排错和查看待办。Monitor 执行同一条 `watch` 命令 |
| 各角色的 `act.py` 工作流命令 | 用相应 App 读取事项、发表评论及执行该角色的流程操作。按 Skill 中的程序名和参数顺序运行 |
| `git pull --ff-only`、`git fetch origin …`、`git switch …`、`git add …`、`git commit …`、`git worktree add --detach …`、`git worktree remove …` | 同步检出、提交改动、创建和清理审核工作树 |
| `github.com`、`api.github.com`、`pypi.org`、`files.pythonhosted.org` | GitHub HTTPS 读写和依赖下载，使用 `WebFetch(domain:…)` 配置 |
| `~/.local/state/agent-control` | 在检出目录之外写入角色状态。同一系统账号的角色共用此目录的写权限 |

清单包含三个角色的入口。让每个运行账号只持有该角色所需的 App 私钥。可编辑的脚本仍能在沙箱允许的范围内使用凭据和网络。放行的 Git 命令可执行已有钩子，`git fetch` 的参数也可能启动其他程序。启用前一并检查。通用的 `github_app.py ROLE COMMAND` 由部署者从终端使用。`agent-control … cancel` 会结束本地待办，留给当前会话的审批策略。它和主管撤回 GitHub 事项的 `act.py` 动作各有用途。

普通 `init` 应用可用工作区内的状态文件、本地 `emit` 和 `wait` 完成试用，无须复制 GitHub 角色配置。应用需要联网或访问目录外的状态文件时，部署者按所用客户端配置。
