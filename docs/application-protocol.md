# 应用层协议说明

| 工作 | 框架 | 应用 |
| --- | --- | --- |
| 派发 | 根据事件表找到步骤，用步骤、来源和任务键区分待办 | 报告当前事件、稳定的任务键和业务数据 |
| 跟踪 | 执行、保存应用给出的状态，维护计时和通知 | 查询来源提供状态函数，推送来源在表中指定完成事件 |
| 验证 | 定义数据格式和必测项，以真实决策代码运行测试 | 提供脱离外部服务的输入及逐时刻预期 |

查询源可用 `accept_push=False` 声明只接受回调采集的事件。HTTP、`emit` 和离线用例的推送部分会拒绝向这种来源注入事件。查询返回的事件仍按同一协议持久化。

## 事件表与输入

`Controller(..., event_table="events.json")` 读取与流程文件同目录的 JSON 对象。第一层键是来源名，第二层键是非空事件名。查询条目的值是 `@流程文件#步骤标题`。推送条目的值包含 `step`（同样的引用）和 `done`（不同于开始事件的完成事件名）。同一表可用于多个角色，每个角色使用指向本角色流程的条目。

```json
{
  "tickets": {"ticket.opened": "@workflow.md#回复工单"},
  "documents": {"document.review_requested": {"step": "@workflow.md#审核文档", "done": "document.reviewed"}}
}
```

推送沿用[事件协议](architecture.md#事件协议和监听接口)。`data.key` 是非空字符串。同一任务的开始和完成事件共用它，新一轮用新键。规范化事件的 `id` 用于去重，修正坏事件后用新 ID 重发。`data.message` 可选，其余 `data` 字段作为任务数据。同一个键收到多条有效开始事件时，保留最后到达的数据。先收到完成事件不会单独创建任务。已结束的键再次收到开始事件时，可用 `explain` 查看跳过的原因。不符合映射要求的事件只影响该事件，标准错误与该次 `explain` 会指出来源、事件 ID 和原因。

查询函数 `collect(cursor, now)` 返回 `SourceResult`。`cursor` 是上次提交的读取位置，`now` 是框架提供的秒数。表驱动来源的 `snapshot` 是以事项标识为键的 JSON 对象，各记录的字段如下。

| 字段 | 类型与约定 |
| --- | --- |
| `event` | 当前事件名。省略或用 `null` 时，该记录只供状态判断 |
| `key` | 非空字符串，默认使用事项标识。同一阶段内保持稳定，同一来源的快照内唯一 |
| `data` | 业务数据对象，默认为 `{}` |
| `message` | 可选 JSON 对象，字段由应用定义，如 `{"issue": "#24"}` |

`message` 序列化后最多 500 个字符，使用框架的 JSON 编码方式计数，框架保留原字段。外部标题、正文、评论和日志放在业务数据，使用 `task ID` 读取。任务通知的字段与引用链见[会话协议](architecture.md#通知与会话协议)。

应用可以设置 `Controller(..., notice_message=函数)`，在输出通知时用已保存的任务 `data` 生成简短消息。这便于使用旧任务已有的数据补齐新通知字段，普通任务、恢复、跨角色上报和离线通知测试都使用相同规则。函数应为纯函数，返回符合上述约束的 JSON 对象或 `None`。跨角色上报由接收方应用从原任务数据生成消息，同一部署的角色需使用相同的数据约定。格式化失败会保留待发通知并写入标准错误。

同一来源和任务键持续映射到同一步时，框架续用待办。

## 条件回调选择提示词

用 `Controller(..., prompt_file="prompts.md")` 声明工作流同目录的提示词文件。每条提示词使用一个唯一的二级标题，标题下写正文。配置检查、离线测试和部署会检查文件、重复标题和空章节。应用条件用 `controller.prompt_refs` 取得按文件顺序排列的引用，选中后通过 `Candidate(..., prompts=引用)` 返回。[引用匹配规则](design.md#处理步骤与-skill)

通知用独立的可选 `prompts` 字段传递一个 `@文件#章节` 引用，Agent 按引用读取正文。应用须从自己声明的引用中选择，任务数据和外部事件只提供业务输入。若条件派发需要标明事件，可以填写 `Candidate(..., event=事件类型)`，该类型须声明在步骤的触发项中，同时消费至少一条对应事件。

## 状态函数与离线输入

用 `controller.source("tickets", collect, status=task_status, fixture=fixture)` 注册查询来源。`task_status(task, snapshot)` 接收该来源的待办记录与最近一次成功的查询快照，只根据输入返回 `Outcome`。待办的 `key` 为业务键，`route_item` 为事项标识，`event` 为关联事件，后两个字段在旧记录中可能缺失。`Outcome.detail` 是供核对的一句说明，`progress` 可携带可序列化的进展证据。来源状态函数的输入没有事件队列。

| 状态 | 应用使用时机 | 框架行为 |
| --- | --- | --- |
| `pending` | 还有工作或在等待结果 | 保留待办，继续适用的提醒计时 |
| `hold` | 已知暂时无法推进 | 暂缓，暂停计时 |
| `unknown` | 证据不足 | 保留并阻塞，暂停计时 |
| `done` | 业务证据表明工作结束 | 保存完成状态 |
| `cancelled` | 业务证据表明工作已经撤回 | 保存取消状态 |

无返回值、非法状态、回调异常或查询失败时，待办保留，原因通过 `explain` 查看。事项缺失与事件改变本身不表示完成。应用拥有覆盖所有待办事项的快照时，可选用 `status=complete_when_absent`。

离线函数 `fixture(input, cursor, now)` 接收测试文件中的输入，按 `collect` 的约定返回 `SourceResult` 或抛出查询错误。它可以把替代输入交给同一解释函数，也可以像三个模拟场景一样，用隔离的临时目标执行实际读取路径。工具只调用注册的 `fixture`，不会替应用发起真实查询或启动监听，也不打开状态数据库。只接收推送的来源无需 `fixture`。用替代输入测试时，应用还需单独验证真实读取失败能否传到框架，例如文件缺失、权限错误和服务不可达。

## 测试数据版本 1

一个文件用于一个控制器角色。所有字段均必填，额外字段报错。时刻编号从 1 开始。没有列表内容时写 `[]`，没有查询时写 `{"queries": {}}` 中的空对象，没有可选值时写 `null`。输入对象中的业务字段按应用的离线函数约定填写。

| 对象 | 必填字段 | 类型与含义 |
| --- | --- | --- |
| `suite` | `version`, `cases` | 整数 `1` 和用例数组 |
| `case` | `name`, `moments` | 唯一的非空名称和至少一个时刻 |
| `moment` | `at`, `queries`, `push`, `expect` | 非负有限秒数，按时间排序。查询按来源命名，推送为规范化事件数组，`expect` 为当轮预期 |
| `query` | `input`, `error` | 原始替代输入和预期查询错误。成功时 `error` 为 `null`，失败时填 `异常类名: 错误消息` |
| `expect` | `observations`, `events`, `tasks`, `notices` | 有事件名的查询事项、查询产生的规范化事件、全部任务、当轮通知四个数组 |
| `observations` | `source`, `item`, `key`, `event`, `message` | 来源、事项标识、任务键、事件名及消息。按来源和事项标识排序 |
| `tasks` | `source`, `step`, `key`, `state`, `blocked`, `reason`, `message` | 来源、步骤编号、任务键、状态、是否阻塞、说明、消息。按来源、步骤编号、键排序，回调任务的来源填 `null` |
| `notices` | `step`, `key`, `kind`, `event`, `message`, `origin` | 按写出顺序填写步骤引用、任务键、通知种类及可选值。首次通知的 `kind` 填 `new`，有提示词时另填 `prompts` 引用 |

查询来源收到的 `push` 可以只用于唤醒。该来源需要在事件表中声明的是查询快照的派发事件。

`tasks.state` 比较已保存的任务状态，取 `waiting`、`active`、`hold`、`done`、`cancelled` 或 `notified`。`pending` 和 `unknown` 是应用的判断结果；未知时用 `blocked` 核对任务仍被保留。`reason` 为空时填 `""`。

| 必测项 | 为什么需要 |
| --- | --- |
| `step_lifecycle` | 每个步骤都须实际派发一次，再让同一任务完成、取消或结束于仅通知。目标是步骤编号，也适用于使用条件函数的步骤 |
| `lifecycle` | 每个映射事件需要一次实际派发，以及同一任务随后完成、取消或仅通知的证据 |
| `repeat` | 至少验证一次有任务记录时重复相同输入，确认会话只收到一次新任务通知 |
| `query_failure` | 每个参与可跟踪步骤的查询来源须提供会使 `fixture` 抛出预期异常的输入，确认已有任务保留并阻塞 |
| `orphan_done` | 每个推送映射来源须验证一条没有对应任务的完成事件，确认它不会创建待办 |

标准按测试数据 `version` 识别。新增必填字段、改变字段含义或增删必测项属于不兼容变更，需要新的版本。运行步骤见[应用层测试指南](application-testing.md)。

## 发布与运行中更新

随包应用通过 `entry.publication(project)` 返回发布源。来源声明稳定的 `target` 和 Git 源 `url`。用 `latest(branch=None)` 查询默认发布分支，传入分支时查询指定的正式发布分支，返回 `(branch, commit)`。用 `read(app, branch)` 返回 `(branch, commit, files, skipped)`，其中 `files` 将相对文件名映射到字节，`skipped` 列出略过的文件。提交标识使用完整的 40 位或 64 位小写十六进制。暂时无法访问发布时抛出 `PublicationUnavailable`。框架会重试查询，业务通知照常写出。

Git 来源按部署记录中的分支查询。使用 `publication` 运行声明的应用，可以实现 `program_identity(commit, branch)`，返回程序输入的稳定指纹。无法从发布分支验证提交时可返回 `None`。框架在程序来源、框架版本和程序指纹一致时沿用已有安装。角色按通知手动安装后，如果发布分支已推进，启动时用最新发布记录校验已安装程序。程序等价时接续，版本确实不符时提示安装最新发布要求的提交。Git 来源比较运行代码及打包输入，略过文档、配置模板和应用清单中的说明及版本字段。模板版本有变化时，部署状态的 `configuration_version` 会记录发布的模板版本，`app_version` 记录仍在运行的程序版本。应用指定固定运行提交时，以该精确提交为准。配置内容和有效安装均相同时只更新发布记录。

正式入口用 `run_published_role(deployment, source, role, version, validate, invoke, store)` 管理切换。`validate(directory)` 只读检查候选配置和引用。`invoke(record, updates, resumed)` 从 `record["configuration"]` 加载角色，沿用同一个 `store`，并把 `updates` 传给 `run`。首次调用按原参数选择 `watch` 或一次性的 `wait`。后续在 `resumed` 为真时，`watch` 继续运行并关闭重复恢复提示。`wait` 传入 `once=True`，有时限时传入初次调用的单调时钟 `deadline`，恢复调用沿用剩余时间。

安装和校验由后台任务处理。通用入口负责在安全点切换、沿用状态库、处理切换失败及重新调用角色。需要替换进程时，应用可提供 `restart(launcher)`。参数为新程序的绝对路径，配置更新时为 `None`。可选的 `install(record, stage, lifetime)` 使用目标自己的工具目录，框架通过 `lifetime` 保护安装直到切换完成。可选的 `report(commit, running)` 将实际版本报告给共享管理目标。

停机后启动或手动部署后，框架也从角色上次实际加载的配置计算变化。`deployment_update.message.files` 是从上一份配置到当前配置的完整清单，包含新增、更改和删除的文件。已收到相同文件清单时无需再发。切换前收到的清单有遗漏时，随后用同一任务标识送达完整清单。更新任务已完成时，`configuration` 指向当前实际使用的配置。 [存储和切换顺序](architecture.md#应用部署与运行版本)

发布符合性检查另用 `agent-control apps test-publication APP`，原有业务用例格式仍为版本 1。实现 `entry.publication_fixture(directory)`，在给定临时目录提供 `(source, publish, validate)`。夹具使用实际发布适配器的离线来源。`publish()` 推进同一个分支到配置有改动且运行版本相同的提交，返回变化的文件名列表。`validate` 执行应用真实的配置校验。检查用正式运行入口验证新版本已切换、只发一条带正确文件名的通知、下次启动完成待办并且不重复通知。未提供夹具或未接上发布切换时，命令会失败。
