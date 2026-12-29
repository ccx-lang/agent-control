# 模拟私人助理

每项操作使用 `python3 virtual_target.py act personal 记录号 操作 --data 'JSON'`。
记录号和相关事实来自当前待办。购物下单和缴费需要虚拟目标里已有所有者的批准记录。

## email

用 `draft-reply` 保存邮件草稿，数据写成 `{"draft":"回复内容"}`。

## calendar

核对事件时长，用 `reserve-slot` 保存预定时段，数据字段为 `slot`。

## shopping

对照任务数据里的物品和预算，用 `prepare-cart` 保存 `item` 与 `quoted_total`。

## order

核对虚拟所有者已批准。用 `place-order` 提交空数据对象，由虚拟目标生成订单号。

## work

用 `record-plan` 保存明确的下一步，数据字段为 `next_action`。

## life

用 `set-reminder` 保存具体提醒时间，数据字段为 `reminder_time`。

## bill

对照模拟账单信息，用 `verify-bill` 记录 `checked_amount` 和 `result`。
结果可为 `matched` 或 `needs_attention`。

## insurance

用 `record-checklist` 保存资料中的 `renewal_date` 和需整理的 `documents`。

## prepare-payment

对照已核对的模拟缴费记录，用 `prepare-payment` 保存 `payee` 和 `amount`，
等待虚拟所有者批准。

## pay

核对虚拟所有者的批准。用 `pay` 提交空数据对象，由虚拟目标生成模拟收据。
