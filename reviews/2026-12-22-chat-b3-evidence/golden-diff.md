# B3 重录金样：与 B0 金样逐场景比较

比较方法：在 B3 代码上重新录制三面轨迹，套用同一份遮罩后，与 `1aac3eb`（B0 合并提交）里的金样逐场景比较，列出变化的字段路径。录制两次：第一次在规范化更正之前，第二次在之后；下表合并两次结果。

| 面 | 场景 | 变化 | 原因 |
| --- | --- | --- | --- |
| 岚私聊 | 全部 25 个 | 无 | 私聊代码未改，逐字一致 |
| Lumi 单聊 | `fault-sync` | 新进金样（原先整场排除） | K1 转正：请求 500，无帧，库无变化，未调用模型 |
| Lumi 单聊 | `fault-sync-reply` | 新增 | 只让回复的补读登记失败：用户消息照常带游标；回复与失败提示都没落库；`connor_failed` 不带 `message` |
| Lumi 单聊 | `send-stop` | `db.sync_events` 多一条 | K2：半截回复（`interrupted`）同事务登记，只补读 |
| Lumi 单聊 | `send-duplicate` | `db.sync_events` 少一条；确认帧 `duplicate: true`、`sync_seq: null` | K3 |
| Lumi 单聊 | `pet-unavailable` | `chatroom_message_seq` 计数值、`message_ingress_dedupe` 清掉的旧登记 | K1 连带：前一场景 `fault-sync` 整体回滚，计数少 2、去重表里没有它的登记。行为不变 |
| Lumi 单聊 | `edit-tags` | 补读载荷里消息自身 `seq` 的换算值 | 规范化更正：列里存的 JSON 原先按补读表的基线换算嵌套的 `seq`，改为按消息表，与实时帧同一基线。行为不变 |
| 原两人群聊 | `fault-sync` | 新进金样 | K1 转正 |
| 原两人群聊 | `fault-sync-reply` | 新增 | 先回复的甲登记失败、失败提示也写不进去（`aion_failed` 不带 `message`）；乙照常回复并带游标落库 |
| 原两人群聊 | `send-stop` | `db.sync_events` 多一条 | K2 |
| 原两人群聊 | `pet-unavailable` | 同 Lumi 单聊 | K1 连带 |
| 原两人群聊 | `edit-pair` | 同 `edit-tags` | 规范化更正 |

其余场景（Lumi 单聊 12 个、原两人群聊 6 个）逐字不变。场景数：岚私聊 25、Lumi 单聊 18、原两人群聊 11。
