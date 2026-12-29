# 模拟客服处理

## route-ticket

从工单的 `category` 判断负责队列。访问问题可以进入 `account-access` 队列。

```sh
python3 virtual_target.py act support ticket-100 route-ticket --data '{"queue":"account-access"}'
```

## reply-ticket

根据工单内容写一条可执行的回复，并请客户确认是否恢复。回复进入虚拟工单的处理记录。

```sh
python3 virtual_target.py act support ticket-100 send-reply --data '{"reply":"请刷新工作区权限后重试，恢复后请确认。"}'
```

## close-ticket

确认工单已有模拟客户的解决确认，整理结案摘要。

```sh
python3 virtual_target.py act support ticket-100 close-ticket --data '{"summary":"客户已确认工作区访问恢复。"}'
```
