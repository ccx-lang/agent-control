# GitHub App 配置

每个协作角色对应一个 GitHub App。角色的 `gh` 和 `git` 命令通过 [github_app.py](../.github/agent-control/github_app.py) 运行，在 GitHub 上显示为该 App 的 Bot。协作流程见 [GitHub 协作配置](github-collaboration.md)。

## 创建与安装

1. 在组织的 **Settings → Developer settings → GitHub Apps** 为每个角色创建一个 App，不启用 Webhook，按下表设置仓库权限。
2. 在 App 的 **Install App** 中安装到组织，选 **Only select repositories** 并选中目标仓库。以后修改权限，还要到组织的安装页批准。
3. 把 App 的 Client ID 和名称（slug）写入 [apps.json](../.github/agent-control/apps.json)。它们不是秘密。

| 权限 | 主管 | 实现者 | 审核者 |
| --- | --- | --- | --- |
| Contents | 读写 | 读写 | 只读 |
| Issues | 读写 | 读写 | 无 |
| Pull requests | 读写 | 读写 | 读写 |
| Checks、Commit statuses | 只读 | 只读 | 只读 |
| Actions | 读写 | 只读 | 无 |

审核者没有 Contents 写权限，所以不能推送或合并。GitHub 只把有写权限者的批准计入分支规则要求的批准数，因此现在由主管核对审核结论，不要直接为 `main` 启用必需批准。需要修改 `.github/workflows/` 的角色还要有 Workflows 写权限。

## 保存私钥

在 App 的 **Private keys** 生成私钥，放在仓库外的 `~/.config/ccx-agent/`，文件名以 App 名称开头，例如 `ccx-agent-lead.private-key.pem`。每个 App 只留一个。其他目录用 `AGENT_CONTROL_KEYS` 指定。

```sh
chmod 700 ~/.config/ccx-agent
chmod 600 ~/.config/ccx-agent/*.pem
```

各角色在不同机器上运行时，每台机器只放该角色的私钥。放在同一账号下的会话都能读到全部私钥，这时角色分工靠约定，不是安全隔离。

## 启动角色会话

机器上登录过个人账号时，漏写 `github_app.py` 的 `gh` 或 `git push` 会以个人账号执行。所以每次都这样启动角色会话，让这类命令直接报错：

```sh
mkdir -p ~/.config/ccx-agent/no-login
GH_CONFIG_DIR=~/.config/ccx-agent/no-login GIT_SSH_COMMAND=false claude
```

启动 Codex 时把 `claude` 换成 `codex`。空的 `GH_CONFIG_DIR` 使会话看不到个人的 `gh` 登录，`GIT_SSH_COMMAND=false` 使 `git` 不能使用个人的 SSH 密钥。经 `github_app.py` 运行的命令不受影响，其他终端也不受影响。

会话开始时先核对，两条命令都应失败：

```sh
gh api user
git ls-remote git@github.com:ccx-lang/agent-control.git
```

任何一条成功，说明环境变量没有传到会话执行的命令，先解决再开始工作。这项防护用来避免误用，不能阻止有意绕过。需要隔离时，用单独的系统用户或机器运行角色会话。

## 使用

```sh
app=.github/agent-control/github_app.py
python3 $app lead gh api graphql -f query='{viewer{login}}'   # 应显示 ccx-agent-lead[bot]
python3 $app implementer git push origin feat/topic
```

每次运行都换取一个只限目标仓库、一小时有效的安装令牌，通过环境变量交给命令，不打印也不保存。`gh` 不需要登录。换取令牌失败时命令不会运行，也不会改用个人账号。`git` 的 SSH 远端地址会自动改走 HTTPS。提交的作者仍取自 Git 配置，只有推送者是 App。

| 现象 | 处理 |
| --- | --- |
| `expected one ... found 0` 或 `found 2` | 核对私钥的目录、文件名和数量 |
| 返回 401 | Client ID 与私钥不对应，或本机时间不准 |
| 返回 404 | App 没有安装到目标仓库 |
| 返回 403 `Resource not accessible by integration` | App 缺少该项权限，或安装后没有批准新权限。这也是越权操作被拒绝时的正常结果 |
