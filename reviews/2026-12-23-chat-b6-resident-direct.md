# B6 新居民独立私聊与记忆接入：交付说明与施工台账

- 日期：2026-12-23
- 分支：`kiro/chat-b6-resident-direct-d4ca3b9c`，从 `origin/main` @ `bdd6dae`（其下是备份恢复专项合并 `11f3735`）开出，用 `scripts/worktree.py` 建的独立工作树施工。
- 范围：新居民单聊（B6a）与单聊接入既有记忆机制（B6b）。没动岚的私聊核心（`routes/chat.py`）、数据库表结构、归巢协议、备份格式和真实数据；没做日记、信件、礼物、自主与委派；B4、B5 照旧冻结。没有合并 main，没有部署，没有重启现役小家。
- 依据：AGENTS.md、[B0](2026-12-22-chat-b0-safety-net.md)、[B1](2026-12-22-chat-b1-private-reply.md)、[B2](2026-12-23-chat-b2-lumi-direct.md)（第五节第 5 条、第六节第 3、5 条）、[B3](2026-12-22-chat-b3-room-sync.md) 的交付说明，[待办清单](../docs/optimization-backlog.md) 第 10、11 节（A+C 路线：岚保持独立私聊核心，新居民复用 B2 收敛后的房间回复核），[退出维护清单](../docs/maintenance-exemptions.md)。
- 证据目录：[2026-12-23-chat-b6-evidence/](2026-12-23-chat-b6-evidence/)。本说明即施工台账。

## 一、结论

1. 新居民有了自己的单聊窗口，用的就是 Lumi 单聊那一页。每位新居民用自己登记的人格、线路、窗口记录和记忆；回复走房间回复核 `_reply_resident` 的单聊场景，没有第二条回复流程。
2. 单聊里显式记下的事、按批整理出的记忆都进本人的记忆库（`chatroom_memories`，作用域是本人的规范 ID），覆盖照旧按 `resident:<ID>` 登记。单聊来源的记忆只带进只有主人和本人的房间，也就是本人自己的单聊；本人在群聊里见过的事，也能在本人单聊里想起；岚、Lumi 和别的居民都读不到。
3. 隐私：逐个排查了把“单聊房型”当成“Lumi 单聊”、把“不是 Lumi 单聊”当成“群聊”的写法，会泄漏或认错人的都改成按成员表判断，并用双向金丝雀和变异检查钉住（第四节）。
4. 岚私聊、Lumi 单聊和原群聊：三份金样（`test_chat_behavior_golden`、`test_private_reply_entries`、`test_resident_context`）的录制文件本分支没有改动，用例照常通过。
5. 生产现状：现役 `residents.json` 里没有新居民，合并后页面上看不到任何变化；入口只在登记了在住新居民后出现。
6. 验证（本轮实跑，见第六节）：定向回归 57 个 Python 模块、44 个 JS 文件；36 处变异全部与预期一致；`release-check` 在干净候选工作树上真实退出码 0。回归里的失败共 5 例：4 例在干净的 `bdd6dae` 上原样复现，1 例是 2 秒等待超时、单独复跑通过。

## 二、使用者能看到什么

有登记的在住新居民时：

- **入口**：聊天室侧栏的“+ 私聊”先弹出底部操作表，列出 Lumi 和各位新居民，选谁就开和谁的单聊；没有新居民时与原来一样直接开 Lumi 单聊。圆桌里新居民消息的“…”菜单多一项“私聊”，点了打开（或新建）和他的单聊。
- **窗口**：沿用 Lumi 单聊的页面、气泡与输入框。新居民按登记的名字显示，头像用皮肤里的同 ID 头像，没有时用名字首字。气泡、名字颜色与 Lumi 同一档。桌面与手机视口都核过。
- **能用**：发送、流式回复、停止（已说出的半截保留）、重新生成、编辑重发、上翻补读历史、上传附件、拍照、语音消息；提醒里显示居民名字，不露 ID。
- **不开放**：岚与 Lumi 的生活能力——猜拳、语音通话、密语、转账、写信、记忆库、人格、日记、玩具、钱包、实验室、模型与环境语音设置。页面上一律收起；直接调接口也显式拒绝（互动玩法、Lumi 记忆管理、评价、改 AI 回复、指定回复、AI 互聊；转账在页面发送前拦下，服务端也只给原两人记账），不会静默失效。
- **线路**：新居民只走本人登记或房间覆盖的接口线路；线路是命令行、未登记或不可用时这一轮显式失败，留下可重试的提示，不回退到任何默认线路。
- **记忆**：新居民在单聊里写出的 `[MEMORY:…]` 不在窗口里公布，悄悄记进本人记忆；整理照旧由房间的整理接口触发（新居民没有记忆管理界面，按要求本批不做）。

## 三、复用了什么、新增了什么

**直接复用**：
- 回复核 `routes/chatroom.py::_reply_resident`（B2 收敛后的房间回复核）：新居民单聊按 `scene=scenes.DIRECT` 进入，缩减范围的上下文仍由 `chatroom.py::scene_group_context` 构造。
- 成员表与在场区间（`resident_scenes`）、线路解析（`resident_runtime`）、受众核对（`memory_audience`）、新居民记忆（`resident_memory`）、记忆库与覆盖表（`chatroom_memories`、`memory_message_coverage`）。
- 前端：Lumi 单聊页面与全部组件、伴侣那一档样式、通用底部操作表 `.image-save-menu`、消息“…”菜单、生成控制 `generation-control.js`。

**新增结构**（都在既有模块里，没有新文件、新表、新服务）：

| 位置 | 新增 | 作用 |
| --- | --- | --- |
| `resident_scenes.py` | `_check_shape` 放宽为“主人 + 一位非原主槽居民”；`direct_partner`、`direct_room_sql`/`direct_room_filter`、`owns_direct`、`open_direct` | 单聊对象只看成员表；“某人的单聊房”只有这一种判断写法 |
| `residents.py` | `Directory.active()` | 列出在住居民 |
| `routes/chatroom.py` | `RoomCreate.resident`、`GET /api/chatroom/residents`、`/rooms` 的 `members` 投影、`_reply_direct`、`_require_legacy_scene` | 建单聊房、给页面列名字；`_reply_direct` 是唯一新胶水：按成员表取房里那位居民，Lumi 仍走 `_generate_connor_reply` 包装，新居民进 `_reply_resident` |
| `chatroom.py` | `_direct_note`；`scene_group_context(scene=…)` | 缩减范围按场景写说明：单聊只读这个单聊房 |
| `context_builder.py` | 单聊时间线来源从“只给原第二槽”改为“原主槽之外的居民同一条规则” | 每位居民只读自己在场的单聊 |
| `memory_audience.py` | `destination(db, room_id, reader)` | 只有主人与读者本人的房间（读者自己的单聊）也算原获准共享范围，单聊来源只带进这里 |
| `resident_memory.py` | `_pending` 一批只取一种场景，攒不够最低条数的场景不压住另一种 | 单聊与群聊不混批：混批整理出的群聊记忆会因带着单聊来源而回不到群聊 |
| `static/chatroom.js` 等 | 身份展示与房间权限的小函数（`crIsResident`、`crDirectPartner`、`crRoomAccess` 等）与选单聊对象的 `crPickDirectResident`；`resident_*` 事件按事件里的 `sender` 进同一个流式气泡；`data-full-access-only` 一个属性加一条 CSS 规则；`.resident` 加进伴侣档的 `:is(...)` | 页面按名字、头像显示新居民，按房间收起专属入口 |

**没有新增**：房型（单聊仍存 `connor_1v1`，兼容边界）、表结构、`SCHEMA_VERSION`、记忆存储或算法、回复流程、页面、JS/CSS 文件、样式体系、权限或插件框架、按居民写死的分支。

**否决的做法**：新房型 `resident_1v1`（要改房型枚举、触发器与迁移，还要给客户端加分支）；每位居民一个回复入口；为单聊另建记忆库；为新居民单聊另写页面或侧栏列表。

## 四、隐私：旁路排查与证据

**规则**：消息只给当时在场的人看；派生内容（记忆、原文、目录、检索、画像）要满足所有来源。单聊来源只带进只有主人和本人的房间，也就是本人的单聊。

**改了的旁路**（每条都有用例或变异编号，P/J 编号见 [mutation-b6-output.txt](2026-12-23-chat-b6-evidence/mutation-b6-output.txt)）：

| 旁路 | 原来的写法 | 现在 | 钉子 |
| --- | --- | --- | --- |
| 原两人的跨窗时间线 | 单聊来源只给原第二槽，按房型 | 按在场读本人的单聊 | 边路金丝雀；P7、P8 |
| 新居民记忆召回 | 只核群聊来源 | 单聊来源只进本人单聊 | 记忆用例；P9～P11 |
| 新居民整理 | 只整群聊 | 单聊与群聊分批 | 整理用例；P12、P13 |
| 悄悄话投递、日程回落、相机回落、哨兵记录与最后发言时间、Lumi 整理的存储房 | 取最近的任意单聊房 | 只取 Lumi 自己的单聊 | P24、P24b、P25；`test_resident_window_is_not_lumis_window` |
| Lumi 自动整理计时 | 任意单聊的消息都计时 | 只算 Lumi 自己的单聊与群聊 | P15 |
| 活跃窗口 | 任意单聊算 Lumi 的活跃窗口 | 只算她自己的单聊 | P14 |
| 正式私聊与分支（`chat_branching`） | 按房型列出、读取单聊 | 只认 Lumi 自己的单聊 | P19、P20 |
| 未来信随机回忆与原文展开 | 按房型抽单聊；Lumi 能展开任何单聊 | 只抽、只读本人在场的单聊 | P26、P27 |
| 人格演化、朋友圈上下文 | 按房型读单聊和群聊 | 按在场读（群聊部分顺带收紧：本人不在的扩员群聊也不读） | P22、P23 |
| 搜索 | “Lumi 私聊”筛选含所有单聊 | 只含 Lumi 的；别的居民的单聊标成“某某私聊” | P21 |
| 生活日记 | 聊天室里主人的话都记 | 有原两人之外居民的房间不记（日记会被岚与 Lumi 读到） | P18 |
| 提醒 | 只给原两人补名字 | 新居民补登记名字与房型 | P16 |
| 互动玩法 | 单聊都能开 | 有新居民的房间显式拒绝 | P17 |

**看过、没改的**（理由）：
- 按月归档、归巢 v2 快照：遇到成员偏离默认名单的房间整包拒绝，新居民单聊属于这一类（第七节）。
- 消息提醒的页面分类把所有单聊记为 Lumi 面：只决定点开后进聊天室页面的哪个视图，新居民单聊用的正是这个视图。
- 语音收藏、歌单：新居民没有语音与歌。
- 自主醒来、台球战报、购物回执、约会剧场、相机按活跃窗口挑房：挑房时已经用 `life_room_filter`/`life_room`（本人在场、没有其他居民），新居民单聊进不去。
- 厨房哨兵（F-38）、微信（F-88）：退出维护豁免。
- `cacl`、原生工作记忆、书房，以及 Lumi 单聊构造器、日程闹铃里的房型分支：只在原两人的完整权限路径上，新居民单聊走缩减范围，进不到这些分支。
- 画像受众 `profile_audience.chat_lane`、盯梢 `post_sentinel`：有原两人之外居民在场的消息原本就不归入任何受众。
- Lumi 的记忆管理接口、记忆压缩、近期想法、记忆库页面：都按 `scope='connor'` 取数。
- `get_connor_1v1_recent`：没有调用方，只顺手把取房改成 Lumi 自己的单聊。

**双向金丝雀**（`test_resident_direct_memory.py::DirectPrivacyCanaryTests`，每个窗口各放一条原文金丝雀和一条记忆金丝雀，小满的单聊最后说话）：
- 单聊 → 别处：小满单聊的原文与记忆不出现在圆桌四位、原群聊两位、Lumi 单聊、阿澈单聊的提示词里；也不出现在原两人的跨窗时间线、朋友圈上下文、哨兵记录、人格演化、原文受众、画像受众、Lumi 正式私聊与分支、搜索的“Lumi 私聊”和“群聊”筛选、Lumi 的整理输入、未来信随机回忆与原文展开、生活日记里。
- 别处 → 单聊：岚的私聊、Lumi 单聊、阿澈单聊、小满不在的原群聊、圆桌原文，以及岚、Lumi、阿澈的记忆，都不进小满的单聊提示词。
- 对照（防止用例空转）：小满在圆桌记下的事会带进他的单聊和圆桌；阿澈在自己单聊里带上自己的记忆；Lumi 单聊照常读到自己的记录。

**会话与工作记忆**：会话键是“房间:居民”；新居民只走接口线路，不起本机命令行热会话（`test_each_resident_answers_in_its_own_window`）。

## 五、没有复制前端的证据

- 没有新增页面、JS 或 CSS 文件。`chatroom.css` 里的 `.resident` 只出现在与伴侣同一条规则的 `:is(...)` 里，选择器优先级不变；专属入口只靠 `chatroom.html` 里 17 个 `data-full-access-only` 标记和一条 CSS 规则收起。`test_chatroom_resident_direct_ui.js` 钉住这两点。
- 浏览器用例 `test_resident_direct_browser.js`（390 与 1280 两个视口，合成房间与合成流事件）：从“+ 私聊”选对象、打开新居民单聊、发一句看流式气泡；新居民气泡与同页 Lumi 气泡的计算样式逐项一致（J5）；专属入口收起（J2～J4）；切回 Lumi 单聊入口与样式照旧。
- 原两人与用户的消息仍按原类名、头像、重听、拍一拍与分支入口渲染（`legacy senders render exactly as before`）。共用样式与脚本的其他页面（`chat.html` 等 6 个）只跟着更新了 `?v=`。
- 施工时在本机截了夜间与白天、390 与 1280 的截图核对过，截图不入库，复审可用浏览器用例复现。

## 六、测试与证据

**新增用例**（都加入 `-Profile fast`）：
- `test_resident_direct.py`（10 例）：单聊对象按登记与成员表；非法建房一律拒绝且不留残余（原主槽、停用、未登记、群聊带对象、加人、换对象、第二位居民）；两位居民各用各的人格、线路、窗口、会话键；Lumi 单聊仍走她的入口；完整生命周期与实时帧等于补读；线路不可用显式失败；动作标签不执行；Lumi 专属入口拒绝；活跃窗口与整理计时不算到 Lumi 头上。
- `test_resident_direct_memory.py`（10 例）：单聊显式记下、分场景整理、最低条数不互相压住、单聊整理按钮只整这位居民；第四节的双向金丝雀；Lumi 整理与未来信；归巢快照拒绝。
- `test_chatroom_resident_direct_ui.js`（8 例）与 `test_resident_direct_browser.js`（Playwright）。

**改写的既有用例**（没有放宽断言）：
- `test_room_direct_reply.py`：B2 的“新居民单聊尚未开放”边界用例按 B6 改成“新居民单聊走单聊场景”——同样直接构造成员表，现在断言走单聊说明、只读本房、不带全家感知。
- `test_chatroom_voice_connor_model.py`：房间替身改用 `scene_migration.default_roster`（回复核现在先按成员表派发单聊）。
- `test_chatroom_markdown_messages.js`：渲染块多载入消息菜单那一段（新的身份展示函数放在那里）。
- 夹具独立提交：`test_chatroom_starred_messages.js`、`test_chat_marginalia.js` 在干净的 `bdd6dae` 上就因 `currentRoom is not defined` 失败（8 例、1 例），只给夹具补 `currentRoom: null`。

**本轮实跑**（时间均为 2026-12-23，经 `scripts\run-tests.ps1 -Name` 定向运行或 `node --test` 逐文件运行）：

| 内容 | 结果 |
| --- | --- |
| 干净 `bdd6dae` 基线：13 个直接相关模块与金样 | 全部通过；金样 35 例：30 通过、5 期望失败（[baseline-bdd6dae.txt](2026-12-23-chat-b6-evidence/baseline-bdd6dae.txt)） |
| 最终代码：57 个 Python 模块（新增用例，加上导入或调用被改模块、读取 `routes/chatroom.py` 与相关静态源码的模块） | 730 例通过、3 例失败、14 例跳过或期望失败（[regression-b6.tsv](2026-12-23-chat-b6-evidence/regression-b6.tsv)）。3 例失败：`test_english_corner` 2 例是既有失败；`test_post_sentinel` 1 例是 2 秒等待超时（`test_background_luna_does_not_wait_for_busy_chat_slots`，不涉及本批改动），单独复跑 41 例全过 |
| 最终代码：44 个 JS 文件（读取被改静态文件的全部用例，含 4 个 Playwright） | 263 例通过、2 例失败，都是既有失败（[regression-b6-js.tsv](2026-12-23-chat-b6-evidence/regression-b6-js.tsv)） |
| B6a 提交边界：在 `dfb07ea` 的干净工作树上单独跑 | `test_resident_direct`、`test_room_direct_reply`、`test_resident_memory`、`test_resident_audience` 与 `test_chatroom_resident_direct_ui.js` 全部通过 |
| 变异检查 [mutation-b6.py](2026-12-23-chat-b6-evidence/mutation-b6.py) | 36 处全部与预期一致：34 处都被目标断言拦住，2 处只加注释的对照没有误报；用时 275 秒（[mutation-b6-output.txt](2026-12-23-chat-b6-evidence/mutation-b6-output.txt)） |
| `guard-check.py --staged`（每个提交前） | 0 处新增违规 |
| `release-check.py`：在候选提交 `a676769` 新开的干净工作树上运行（`git worktree add --detach` 后用 `scripts/worktree.py init` 初始化，工作区无改动），18:54～19:06，用时 728 秒 | 真实退出码 0。守卫、静态资源版本、私有路径与凭据三项通过；`-Profile fast`：主站 unittest 312 例通过、5 例期望失败，主站 pytest 33、node:test 69、会客室 pytest 49、Android JVM JUnit 504，全部通过，0 失败；`-Profile fast` 的清单已含本批新增的三份定向用例（`scripts/test-profiles.json`），快测对清单里的每个文件做零用例拦截（[release-check-a676769.txt](2026-12-23-chat-b6-evidence/release-check-a676769.txt)） |

**失败归因**：4 例失败都在干净的 `bdd6dae` 工作树上用同一用例、同一错误原样复现，不是本轮引入：
- `test_english_corner` 2 例（`test_enabled_nonzero_count_adds_one_natural_dynamic_name_reminder`、`test_enabled_zero_count_injects_nothing`）；
- `test_memory_mailbox_ui.js` 1 例（`isDesktopHome is not defined`）；
- `test_chatroom_video_attachment_ui.js` 1 例（`fileInput` 的 `accept` 属性断言）。

**变异检查**说明：在临时副本里逐处改坏一处、跑对应用例、再还原；要求是目标断言失败，导入错误或别的异常不算。施工中第一轮有 2 处不符：P16 的用例取字段时直接报 `KeyError`、P25 的用例场景里 Lumi 单聊恰好最后更新，两处都改了用例写法后复跑通过，没有改业务代码去迁就。

**直接采信、没有重跑的**：B0～B3 的交付证据；岚私聊核心本轮一行没动。

**没有验证的**：
- 安卓真机与 WebView（单聊页面走服务端资源，本地副本 `common.js`/`common.css`/`video-call.js` 没改）；
- 真实模型线路（全部用替身）；
- 真实数据与生产入口（现役没有登记新居民）；
- 全量测试（按规则没有跑）。

## 七、归巢兼容与上线前事项

- **最低读者版本**：第一次开出新居民单聊会把 `min_reader_schema` 提到 4（与加人、退出同一机制，`SCHEMA_VERSION` 不变）。从此不能再让结构版本 3 及更早的代码打开这份库：旧代码不认识这个标记，挡不住自己，而且会按房型把新居民单聊当成 Lumi 单聊。回退前照 [发布与回退](../docs/release-and-rollback.md) 先跑 `rollback_guard.py`；本轮同步改了那里的一句说明。
- **归巢 v2 与按月归档**：遇到新居民单聊（成员偏离默认名单）整包拒绝，不会把它当成 Lumi 单聊导出（`test_homecoming_snapshot_refuses_resident_direct_rooms`）。这与扩员群聊相同，是开放前的阻断项：要么归巢改成只导出岚与 Lumi、新居民不阻塞，要么接受开放后暂停归巢。
- **备份**：新居民单聊房、消息与记忆都是现有表里的行，随 `chat.db` 与 `residents.json` 一起备份，格式不变；本轮没有做恢复演练。
- **上线前还缺**：登记居民与线路的界面（现在要手写 `residents.json` 和模型线路）；新居民的记忆管理视图与定时整理；安卓真机与真实模型的核对。

## 八、给后续批次的障碍（只报告，没有动手）

- **按能力授权**：现在只有 `resident_runtime.full_access` 一个二元判断（原两人在只有原成员的房里才是完整权限）。新居民要开日记、信件或自主，得先有按能力逐项授权（B7 线路与能力解耦那一条）。
- **写死的原两人名单**：未来信（`SUPPORTED_SOURCE_PERSONAS`、采样只认 `aion`/`connor`）、自主醒来、人格演化（`EVOLUTION_ACTORS`）、语音音色、钱包与转账，都按原两人写死。
- **生活日记**：现在有原两人之外居民的房间整段不记。新居民要有日记，需要按受众分区的日记，而不是一份大家共读的日记。
- **扩员群聊的两处旁路**（本批排查时发现，不是单聊问题，没修）：哨兵的最近记录与最后发言时间取“最近更新的群聊房”、不核岚是否在场；未来信原文展开对群聊锚点不核读者在场。开放扩员群聊前改为按在场读取，已记入待办清单第 10 节。
- **记忆管理**：记忆库页面与管理接口只认 Lumi 的作用域，新居民的记忆没有查看、改删与溯源入口。

## 九、提交与复审入口

- **提交**（每个都可以单独 revert）：
  - `17cd79a`：B6a 后端与旁路收口；
  - `74f0e50`：两份页面用例的夹具（既有失败，独立提交）；
  - `dfb07ea`：B6a 前端与 `?v=`；
  - `051e341`：B6b 记忆接入与双向金丝雀；
  - `7f2d477`：定向用例纳入快速回归；
  - `eae63be`：受众规则的注释写准（只改注释）；
  - `a676769`：本说明与证据（候选提交，`release-check` 在这个提交上运行）；
  - 最后一个提交只补记 `release-check` 结果，没有改代码。
- **建议重点看**：
  - `resident_scenes._check_shape`、`open_direct` 与 `routes/chatroom.py::_reply_direct`：单聊对象只看成员表；
  - `memory_audience.destination` 的 `reader` 规则与 `resident_memory._pending` 的分场景批次。按“目的房现有成员”这条既有规则，群聊若只剩主人和本人，本人的单聊记忆也会带进去（与原两人房带私聊来源同理）；
  - 第四节旁路表是否漏了把单聊房型当成 Lumi 单聊的地方。`git grep -n "connor_1v1"` 剩下的，要么是房型常量、建房与迁移、浏览器作用域键名和离线工具，要么挑房时已按在场或 `life_room` 过滤，要么只在原两人的完整权限路径上，其余都在“看过、没改的”里列出；
  - 双向金丝雀的对照项是否足以说明召回没有空转。
- **复跑方式**（仓库根目录）：
  - `scripts\run-tests.ps1 -Name test_resident_direct`、`-Name test_resident_direct_memory`、`-Name test_room_direct_reply`；
  - `scripts\run-tests.ps1 -Suite js -Filter test_chatroom_resident_direct_ui`；浏览器用例 `-Profile browser`；
  - `.venv\Scripts\python.exe -B reviews\2026-12-23-chat-b6-evidence\mutation-b6.py`（浏览器那几处需要 `PLAYWRIGHT_PATH`）。

## 十、维护说明

- 判断“这是不是某位居民的单聊房”只用 `resident_scenes.direct_room_sql`/`direct_room_filter`/`owns_direct`，不要再按 `type='connor_1v1'` 推定是 Lumi。
- 新居民的能力差异写在 `_SceneRules`、`scene_group_context` 的场景分支和 `memory_audience` 里，不在回复核里按居民判断。
- 页面上原两人专属的新入口，加 `data-full-access-only` 即可在新居民单聊里收起；新居民的样式只往伴侣那一档的 `:is(...)` 里加。
- 回退：直接 `git revert` 对应提交，表结构没有变化。已经开过新居民单聊的库，最低读者版本不会随代码回退而降下来，见第七节。回退后运行 `重启小家与QQ.bat`，前端 `?v=` 跟着回退。
