# B3 房间消息写入与补读事件同事务：交付说明与施工台账

- 日期：2026-12-22
- 分支：`kiro/chat-b3-room-sync-5c8c9a96`，从 `origin/main` @ `1aac3eb`（B0 合并提交）开出，独立工作树施工。
- 依据：[B0 交付说明](2026-12-22-chat-b0-safety-net.md) 第七节、`test_chat_behavior_golden.py` 与金样、[私聊架构调查](2026-12-21-private-chat-architecture-survey.md)、[第二批修复报告](2026-12-21-residents-phase2-fix-report.md) 第六节的安全不变量。
- 边界：没有合并 main，没有部署，没有碰真实数据，没有改表结构。没有做记忆写入重构、Lumi 单聊合并（B2）、岚私聊收敛（B1）或新居民功能。
- 证据目录：[2026-12-22-chat-b3-evidence/](2026-12-22-chat-b3-evidence/)

## 一、结论

1. 房间消息的新建、更新、删除，现在与补读事件在同一个写事务里提交，提交成功后才广播。新增存储边界 `room_messages.py`，与私聊的 `private_messages.py` 对称；`routes/chatroom.py` 里已经没有直接写聊天室消息表的语句。
2. K1～K3 已修复。三组期望失败用例转成了正常的行为测试，金样已重录。岚私聊金样逐字不变；房间两面的变化只出现在 K1～K3 的场景和两处连带字段上，明细见 [golden-diff.md](2026-12-22-chat-b3-evidence/golden-diff.md)。
3. 写库失败不再静默：主人消息写不进去时，发送请求失败（与私聊相同）；回复和失败提示都写不进去时，客户端仍收到失败事件，并在本地留一条提示。群聊里另一位照常回复。
4. 加了运行时守卫：房间消息的广播必须带写事务里登记的游标，重复确认显式带空游标。只剩维修室一处存量写口，显式走“提交后补登记”的出口，记为欠账。
5. 验证结果：
   - 新增 `test_room_sync`（17 例）；金样里新增“实时帧等于补读”不变量和两组回复登记失败场景。
   - 定向回归跑了 84 个 Python 模块、1035 例，新增失败为 0；3 例失败在基线上同样失败。
   - 12 处变异全部被目标断言拦住，1 处无害改动没有被误报。
6. 没有需要你拍板的产品问题。第七节列了几项欠账，可以以后单独做。

## 二、事务边界

**存储边界**（`room_messages.py`，只在调用方事务里写，不提交、不广播）：

- `insert_room_message`、`update_room_message`、`delete_room_message` 写 `chatroom_messages`，并在同一事务里登记 `chatroom_msg_created/updated/deleted`；`room_event` 只登记（用于自带专用 SQL 的写口）。
- 载荷就是调用方交给客户端的那条消息，不另行回读。实时帧和补读事件用的是同一份数据，各写口的帧字段与改动前一致。
- 写入行数不是 1 时报错：触发器吞掉写入或吞掉登记，都不会留下幻影补读或没有游标的消息。

**写口的统一顺序**：`BEGIN IMMEDIATE` → 核对 → 写消息并登记事件 → 提交 → 广播事务里返回的事件。提交失败直接抛出，不广播。

**多事件操作**：
- 编辑重发：同一事务里先登记改发，再按原顺序登记删除后续消息；提交后照同一顺序广播。
- 重新生成：删除目标及其后消息，逐条登记。
- 任何一条登记失败，整批回滚，客户端什么也收不到，库保持原样。

**停止半截**：与私聊一样，在同一事务里登记 `chatroom_msg_created`，只用于补读；实时端仍只收 `generation_stopped`。

**重复发送**：与私聊同一语义，只确认重发，不登记新事件；确认帧带 `duplicate: true` 和 `sync_seq: null`。

**回复整理**：原两人的房间回复写入前先过 `room_reply.prepare_room_reply`（与私聊的 `prepare_private_reply` 对称）。它做两件事：投影主动语音卡片，取出 `[NEXT_CHAT]` 决定。这两步以前在广播时另写一次库，补读事件登记在第二次写入之前，载荷和库对不上。现在决定随广播交给主动陪伴，提交内容、补读和实时帧是同一份。`<autonomy_state>` 维持原样：库里保留，补读与实时帧各自清洗。

**第二批的安全核对全部保留，并且更严**：成员在场与成员版本（`check_room`）、生活房与扩员房改投（`require_life_room`）、唤醒投递（`check_wake_delivery`）、撤权触发器都在同一个写事务里执行。以前普通消息的核对发生在隐式事务开始之前，生成期间成员变化仍可能夹进来；星标与评价也不在写事务里读改写。现在都改为 `BEGIN IMMEDIATE` 之后再核对。撤权与成员变化照旧抛 `IdentityError`，失败提示路径不吞它。

**守卫**：
- 运行时：`sync_log.require_message_cursor` 取代 `require_private_cursor`，私聊与房间消息事件都必须带 `sync_seq` 键。`ws.manager.broadcast` 和 `broadcast_synced(seq=None)` 都会校验。存量写口只能显式调用 `sync_events.broadcast_after_commit`。
- 静态：
  - `guard-check.py` 新增 `room_broadcast` 规则，零容忍、不可记欠账，拦截不带游标的房间消息广播；`room_write` 规则同时认 `insert_room_message` 调用，要求同一函数里先核对房间。
  - `test_room_sync` 核对三件事：直接写聊天室消息表的文件只减不增；`broadcast_after_commit` 只有维修室在用；`routes/chatroom.py` 里没有直接写库的语句。

## 三、写口盘点与处理

盘点方法：用 AST 扫描全部非测试文件。范围包括写 `chatroom_messages` 的 SQL（含 `INSERT … INTO {table}` 一类动态拼装）和 `chatroom_msg_*` 事件的构造点。“已同事务”表示原先就在写事务里登记，直接复用、不改。

| 写口 | 原状 | 处理 |
| --- | --- | --- |
| `routes/chatroom.py` 的 `_save_msg`（主人消息、回复、失败提示、生图结果；生活功能、微信、愿望、斗地主也经它写入） | 先提交，再由 `broadcast_synced` 另开事务登记（K1） | 迁入存储边界；先 `BEGIN IMMEDIATE` 再核对；回复先整理 |
| 同上：重复发送确认 | 另登记一条事件、推进游标（K3） | 空游标确认，带 `duplicate` |
| 同上：系统提示、监控截图追加、记忆检索状态、生图重试（运行中、终态） | 先提交后登记 | 迁入存储边界 |
| 同上：删除、改 AI 回复、星标、评价 | 先提交后登记；星标不在写事务里读改写 | 迁入存储边界；星标与评价改为 `BEGIN IMMEDIATE` |
| 同上：编辑重发、重新生成 | 一次提交，事件逐个另登记 | 同事务按顺序登记，提交后同序广播 |
| `cancelled_reply.py` 房间半截 | 不登记（K2） | 同事务登记，只补读 |
| `lounge_visit_status.py` 串门状态的建、删、降级 | 先提交后登记 | 迁入存储边界；`create_chatroom_status` 改为返回事件（与私聊同形），`routes/chatroom.py`、`autonomy.py` 调用方同步 |
| `schedule.py` 的 `_save_to_chatroom`（日程、相机、位置共用）与 `_chatroom_sys_msg` | 写事务里核对生活房，提交后靠 `manager.broadcast` 补登记 | 同事务登记；回复先整理，`[NEXT_CHAT]` 决定随广播传递 |
| `pat_commands.insert_pat_message`、`rps._event`、未来信封存提示 | 在调用方事务里写，返回不带游标的事件 | 改用 `insert_room_message` |
| `svakom_ai` 指令提示、`routes/date_theater` 约会同步 | 同事务写消息，房间分支不登记 | 改用 `room_event` 同事务登记 |
| `kitchen._attach_record_marker`、`routes/web_cards`、`expressive_voice._save_clip` | 更新后返回不带游标的事件 | 改用 `update_room_message` |
| `billiards/reports`、`kitchen_notices`、`homecoming/return_importer`、`compositions`、`game_invites`、`taobao_notifications` | 已同事务 | 复用，不改 |
| `repair_routes` 维修成果 | 维修库的同步连接附加主库写入，提交后补登记 | **欠账**：改为显式调用 `broadcast_after_commit`，行为不变 |
| `rps.attach_to_message`、`wish_pool` 愿望卡状态 | 改附件，不发任何事件（私聊会发更新） | **欠账**，见第七节 |
| `chatroom_image_retry.init_storage` | 启动时把中断的重试恢复成按钮，不发事件 | **欠账**，见第七节 |
| `proactive_companionship` 清理 `[NEXT_CHAT]`、`expressive_voice.prepare_message` 投影语音 | 广播时二次写库 | 迁移后的写口已在写入前整理，这两处只剩存量写口会触发，保留 |
| `resident_scenes.resequence`、`scene_migration`、`monthly_chat_archive`、`eval_memory_ruler` | 序号列、迁移、离线工具、评测临时库 | 不当作消息事件，列入白名单 |

## 四、有意改变的客户端可见行为

1. 房间消息的补读登记失败时，消息不再落库：
   - 主人消息：发送请求失败，生产环境返回 500，网页提示“发送失败”，与私聊相同。
   - 回复：回复和失败提示都写不进去时，SSE 仍发 `<发言者>_failed` 或 `error`，`message` 为空，客户端走已有的本地失败提示。
   - 群聊里先回复的那位失败，另一位照常回复。
2. 重复发送的确认帧带 `duplicate: true` 和 `sync_seq: null`。原先不带 `duplicate`，却带一个新游标。厨房、盯梢、生活日记的入队钩子按 `duplicate` 跳过重复确认，私聊早已如此。
3. 停止生成留下的房间半截，重连补读时可以看到，与私聊相同。
4. 原两人房间回复的 SSE 完成事件里，消息正文不再带 `[NEXT_CHAT]` 标记。客户端本来就会滤掉这个标记，页面上看不出区别。
5. 其余帧的事件名、字段和顺序都不变。金样只在 [golden-diff.md](2026-12-22-chat-b3-evidence/golden-diff.md) 列出的场景里变化。

## 五、K1～K3 验收与金样

- **K1**：`fault-sync` 两面转进金样，表现为请求 500、无帧、库无变化、没有调用模型。另外新增 `fault-sync-reply` 两面，只让回复的登记失败：没有落下不带游标的消息，客户端收到不带消息的失败事件，群聊另一位照常回复。用例：`RoomSyncTests.test_K1_room_message_and_cursor_commit_together`、`test_K1_reply_sync_failure_is_reported_without_a_bare_row`。
- **K2**：两面的 `send-stop`，停止时返回的半截在补读里逐字可见（`test_K2_stopped_partial_is_replayable`）。
- **K3**：确认帧游标为空、带 `duplicate`，主人消息只登记一次（`test_K3_room_duplicate_send_does_not_advance_the_cursor`）。
- **重复确认帧的豁免收窄**：`test_room_message_frames_carry_a_cursor` 去掉了按场景跳过 K1～K3 的写法，改成只豁免带 `duplicate` 的 `chatroom_msg_created`。被豁免的帧游标必须为空，确认的还必须是本场景里已经带游标广播过的那条消息；其他帧没有任何豁免。
- **新不变量**：`test_room_frames_match_their_replay_rows` 要求每个带游标的房间消息帧，在同一场景登记的补读事件里都有同号、同类型、同载荷的一条。`sender_name`、`room_type` 是实时投递时补的提醒展示字段，补读里本来就没有，比较时去掉。
- **规范化更正**：金样录制原先把补读载荷里嵌套消息的 `seq` 按补读表的基线换算，与实时帧不在同一基线。现在改为按消息表换算，只影响 `edit-tags`、`edit-pair` 两个场景的一个字段，行为没有变。
- **夹具**：
  - 按 B0 的开列，`test_chatroom_stream_safety`（3 例）、`test_active_memory_search_chatroom`（2 例）、`test_chatroom_image_retry` 补了补读事件表；`test_chatroom_wechat_system_display` 的假库换成带启动迁移的真库，断言改为读库里存的附件，口径不变。
  - 另有 4 个随契约调整：
    - `test_elevenlabs_voice`：房间消息补上 `room_id`；
    - `test_lounge_visit_status`：替身按新的返回形状；
    - `test_repair_room`：替身改到显式欠账出口；
    - `test_window_toc`：生图重试改用点击时登记的事件。
  - 断言都没有放宽。

## 六、测试证据

**直接采信、没有重跑**：B0 的变异 M1～M5、M10 与私聊金样。理由是岚私聊代码没改，私聊金样重录后逐字一致。第二批的定向回归与探针记录也照此采信。

**本轮实跑**（仓库根目录，均为 `scripts\run-tests.ps1` 定向调用）：
- **定向回归**：
  - 范围按测试影响分析选定，依据导入、源码文本切片、改动函数名与替身目标，共 83 个模块，另加金样模块单独跑。对每个模块调用 `-Name <模块>`；没有 unittest 用例的模块改用 `-Suite pytest -Filter <模块>`。
  - 结果：84 个模块、1035 例；失败 2 例、报错 1 例，都与基线 `1aac3eb` 上的同一用例相同；跳过 9 例；金样另有 9 个期望失败（K4～K10）。
  - 逐模块结果见 [regression-b3.tsv](2026-12-22-chat-b3-evidence/regression-b3.tsv)。
- **前端**：`-Suite js -Filter`，3 个文件、19 例。
  - `test_chatroom_refresh_order` 7 例全过。
  - `test_native_message_sync` 3 例全过，新增 1 例覆盖重复确认的空游标。
  - `test_chatroom_reply_failure_ui` 9 例中 8 例通过，新增的 1 例覆盖“失败事件不带消息时本地留提示”；失败的 1 例在基线上同样失败，见第七节。
- **变异**：[mutation-b3.py](2026-12-22-chat-b3-evidence/mutation-b3.py) 在临时副本里逐处改坏后运行目标用例，12 处变异都由目标断言拦住，1 处只加注释的对照没有被误报，用时约 200 秒，输出见 [mutation-b3-output.txt](2026-12-22-chat-b3-evidence/mutation-b3-output.txt)。
  - M7、M8：B0 里对应“房间消息不登记补读”“编辑重发删后续不通知”的两处变异，按新写法改坏同一行为。
  - M6、M9：在重录后的金样上复核。
  - M11～M18：K1～K3 回退、事件顺序、失败静默、写入前不整理、运行时守卫、路由直写。
- **守卫**：施工中对全部改动文件跑 `guard-check.py --paths`，两次提交前再对暂存区跑 `--staged`，都是 0 处新增违规。

**已知基线失败**（基线 `1aac3eb` 上逐条相同，不是本轮引入）：
- `test_svakom_ai::test_real_private_and_group_prompt_assembly`
- `test_memory_search_evidence` 的 `test_reply_routes_can_continue_search_and_save_only_final_answer`
- `test_prompt_optimizations` 的 `test_private_memory_search_uses_transcript_note_and_labeled_timeline`
- `test_chatroom_reply_failure_ui.js` 的“failed AI message retains regenerate/delete actions”

**没有运行**：全量测试、`-Profile fast`、`release-check.py`、Playwright、安卓 JVM 与真机、真实页面、真实模型。快测里与本轮相关的模块已在定向回归里跑过。

## 七、遗留问题

**存量欠账**（由 `test_room_sync` 的只减不增基线守着）：
1. 维修成果仍是提交后另开事务登记。修法是给同步连接加一个登记函数，在附加主库的同一事务里写补读事件，需要动维修库的写入流程，留给单独小修。
2. 猜拳邀请附件追加（`rps.attach_to_message`）和愿望卡状态（`wish_pool`）在房间里改了消息却不发任何事件。私聊在这两处会发更新，所以房间的其他设备要等刷新才能看到。补上的话会多一条 `chatroom_msg_updated` 帧，页面会立刻重绘那条消息。建议单独提交，与私聊对齐。
3. 启动时把中断的生图重试恢复成按钮，没有登记事件。启动期间没有在线客户端，影响很小。
4. 广播时二次写库的两处（`[NEXT_CHAT]` 清理、语音卡片投影）只剩存量写口会走，例如归巢导入。等这些写口都改成写入前整理后可以删掉。

**本轮发现、没有改的存量问题**（改了会变帧，不属于 B3）：
5. 房间里小动画卡片的更新帧只带 `id`、`room_id` 和附件，客户端按整条替换，实时视图可能暂时没有正文，刷新后正常。私聊回读整行，没有这个问题。
6. 编辑重发的更新帧里，消息自身的 `seq` 还是改发前的值。客户端不读这个字段。
7. 回复失败提示把原始错误文字直接展示出来，例如“本次回复失败：database is locked”。这是所有回复异常的存量写法，改文案属于界面取舍。
8. `test_chatroom_reply_failure_ui.js` 有一例在基线上就失败：分支聊天入口给消息菜单加了 `currentRoom`，测试夹具没有跟上。修法是一行夹具补丁。

## 八、B2 开工建议

- 先把 B3 合入 main，B2 从合并后的 main 开工。原因是 B3 重录了 Lumi 单聊金样，新增了 `fault-sync-reply`，`fault-sync`、`send-stop`、`send-duplicate` 也变了，B2 必须以新金样为基线。
- B2 把 Lumi 单聊并进 `_reply_resident` 时：
  - 要保住 `fault-sync-reply` 的语义：失败事件不带消息时照常发出，撤权与成员变化仍向上抛；
  - 写口一律经 `_save_msg` 和存储边界，不要新增直写，`room_broadcast`、`room_write` 两条守卫和 `test_room_sync` 会拦住。
- B2 的验收在 B0 原有条件之外再加两条：
  - `RoomSyncTests` 与“实时帧等于补读”保持通过；
  - 变异 M6、M9 仍被拦住（本轮已在新金样上复核过一次）。
- 顺序不变：B3 → B2 → B1。第七节第 2 条可以在 B2 之前或之后单独做，不阻塞。

## 九、进度与中断恢复

全部完成：

- [x] 存储边界与回复整理
- [x] 运行时与静态守卫
- [x] 全部写口迁移或登记欠账
- [x] 失败反馈
- [x] 夹具
- [x] `test_room_sync`，已加入 `-Profile fast`
- [x] 金样转正与重录
- [x] 变异
- [x] 定向回归与前端
- [x] 守卫
- [x] 提交与推送

回退：直接 `git revert` 本分支的代码提交即可，表结构没有变化。回退后运行 `重启小家与QQ.bat`，本轮没有改静态资源，不涉及 `?v=`。
