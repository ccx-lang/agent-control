## 工单分流
- 编号: route-ticket
- 触发: support.opened
- 依赖: support
- 条件: request_route_ticket
- 完成: track_route_ticket
- 技能: @support-skills.md#route-ticket

阅读工单概要并选择负责队列。

## 回复工单
- 编号: reply-ticket
- 触发: support.route-ticket
- 依赖: support
- 条件: request_send_reply
- 完成: track_send_reply
- 技能: @support-skills.md#reply-ticket

在虚拟客服系统中记录处理建议和客户回复。

## 结案
- 编号: close-ticket
- 触发: support.confirm-resolution
- 依赖: support
- 条件: request_close_ticket
- 完成: track_close_ticket
- 技能: @support-skills.md#close-ticket

核对客户确认记录，保存结案摘要。
