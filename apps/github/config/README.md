# GitHub 协作

先在目标 Git 检出核对 `origin`，然后运行离线验收。

```sh
agent-control apps run github test
```

在 `apps.json` 填写自己的三角色 GitHub App 的 slug 和 Client ID，将 App 安装到目标仓库，并放置对应私钥。按[GitHub App 配置](https://github.com/ccx-lang/agent-control/blob/main/docs/github-app-setup.md)核对权限和仓库安装范围。私钥和 Webhook 密钥由部署者管理。默认目录为 `~/.config/github-app-priv-key/`，既有部署可以通过 `AGENT_CONTROL_KEYS` 继续使用原目录。

角色流程和 Skill 位于本目录。打开目标仓库的 Agent 会话，按[运行监听](listener.md)启动自己的角色。计划接续旧会话时，沿用同一状态文件。

## 安装及权限检查

按三个角色需要的权限创建 App。三个 App 的 slug 和 Client ID 填入同一个 `apps.json`，各运行账号只持有所需角色的私钥。用管理员或主管 App 在仓库创建 `labels.json` 中定义的标签。首次验证从目标检出执行以下命令，将 `implementer` 换成实际角色。

```sh
agent-control apps run github act implementer state-path
agent-control apps run github role implementer check --probe
```

默认保留会话审批。若需要为状态检查减少确认，可参考同目录的 `codex-example.rules` 和 `claude-code-example.json`。用 `uv tool dir` 找到工具目录，在规则中写明安装解释器的绝对路径并指定一个角色。解释器使用 `-I` 以限制来自当前目录与 Python 环境变量的模块加载。该工具环境和依赖可执行文件应放在会话不可写的位置。项目不应默认启用放行规则。

`--body-file` 和 `--comments` 会读取本地文件并把内容发到 GitHub。安装版限定为检出内的普通文件，正文也可经标准输入送出。即使已隔离代码，检出内的敏感文件或标准输入仍可能泄露。对发布、Git 写入、文件参数和外部查询保留审批。Webhook 密钥只用来接受和验证 GitHub 的唤醒信号，由部署者指定。
