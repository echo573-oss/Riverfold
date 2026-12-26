# Riverfold 居民基础能力继承审计报告

- **审计日期**：2026-12-26
- **代码基线**：`origin/main` @ `5c00dc2`（只读静态审计，未改动业务代码、数据库或工程规则）
- **复用前置档案与有效性核验**：
  - [退出维护与适配豁免清单](../docs/maintenance-exemptions.md)：已严格排除 24 项封存/退出维护功能（含 `F-63` 旧版实时语音通话、`F-65` 视频通话、`F-46` 群聊环境侦听、`F-38` 小厨房等）；保留现役普通语音消息、ASR、TTS、原生音频/视频输入核查。
  - [优化待办 §10–§11](../docs/optimization-backlog.md)：B4/B5 维持冻结（双核路线：`routes/chat.py::_run_private_reply` + `routes/chatroom.py::_reply_resident`），B7 按收益拆小批。§10 登记的新居民缺口在 `5c00dc2` 均仍有效；**新增增量**：自由组局与群成员管理（`group-chat-upgrade.js`）已合流，使原先隐藏的“扩员/纯新居民群聊前端按 `full` 渲染”成为现役实打实的界面错位；事务管家（`steward.py`）与窗口推理强度（`dcc1cb2` / `5c00dc2`）已落地。
  - [记忆系统现状与演进设想总览](../docs/memory-system-overview-and-roadmap.md)、[B6 交付说明](2026-12-23-chat-b6-resident-direct.md)、[居民管理交付说明](2026-12-24-residents-admin.md)：已核验其隐私隔离、双向金丝雀与成员表不变量在最新代码中继续生效。

---

## 一、核心结论（直答四个关键问题）

### 1. 新居民距离成熟居民的基础使用体验还差什么？
当前新居民单聊已经能稳定对话、发图、发语音消息/ASR、读短文档、切换窗口推理强度、星标收藏、流式中断与 WS 实时同步，但在**长期可用的基础聊天体验**上仍差 6 块拼图：
1. **记忆半闭环**：能记能召回，但**模型没被教过 `[MEMORY:...]`**、**没有后台自动定时整理**、**单聊前端没有手动整理入口**、**全系统没有记忆库查看/编辑/删除/溯源页面**、**没有日历压缩与向量索引缓存**。
2. **长对话退化**：新居民单聊的窗口目录（`window_toc`）**后台照常耗模型生成却永不注入上下文**；`scene_group_context` 缺少当前时间（`CTX_RUNTIME`），导致**提示缓存排布（`apply_prompt_cache_layout`）在无记忆/文档轮次间歇性短路**；会话工作记忆（`native_working_memory`）与主动深搜（`[MEMORY_SEARCH]`）100% 死路径；长文档下发 `[DOC_READ:...]` 却被静默吞掉。
3. **日常微交互断档**：新居民回复**禁止原位编辑**；单聊**无法在房内覆盖模型线路**（后端已通，前端无入口）；**无 TTS 语音输出与音色配置**；无联网搜索 / 读网页 / 共享帖子等基础信息获取能力（除非硬写成事务管家）。
4. **群聊体验与后端严重错位**：扩员群聊与纯新居民群聊前端恒定按 `crRoomAccess='full'` 渲染，露出大量失效或污染全局配置的旧两人控件，而**非匿名扩员群聊中岚和 Lumi 反而会丢失个人记忆召回与 `[MEMORY]` 写入**。
5. **跨端与移动体验缺口**：Android 离线缓存与悬浮窗完全排除新居民及扩员群聊；推送与红点虽已接入但借用“Lumi 私聊”槽位；窗口推理强度跨端修改缺 WS 广播。

### 2. 哪些差距是历史人为限制，哪些是真实的架构缺口？
- **纯历史人为限制 / 漏接（低成本可解）**：
  - 新居民单聊 `window_toc` 后台已生成却因 `if scene == scenes.GROUP` 漏注（`chatroom.py:2154`）。
  - 非匿名扩员群聊岚/Lumi 零个人记忆召回（同函数匿名分支已接好 `memory_audience.admit`，`chatroom.py:2137-2153`）。
  - 新居民显式记忆后端能写却没在提示词教 `[MEMORY:...]`；扩员群聊岚/Lumi `[MEMORY]` 被 `actor not in LEGACY_IDS` 丢弃（`routes/chatroom.py:6714`）。
  - `scene_group_context` 缺轻量时间 `CTX_RUNTIME` 引发缓存排布短路（`context_blocks.py:514-522`）。
  - 新居民回复禁止原位编辑（`chatroom.js:4053`、`routes/chatroom.py:4997`）；单聊缺房内换线入口（`PATCH /rooms/{id}/members/{id}` 已通用）；共享帖子 `xhs_share.py` 无身份硬编码却被 `if full` 挡住。
- **真实架构缺口（需先收口核心再放开）**：
  - **双库适配层锁死 `main` / `connor`**：`memory_store.store_table_and_scope()`（`memory_store.py:31-40`）硬编码两槽，一次性卡死了记忆库 CRUD/溯源、自动整理与日历压缩、主题记忆、召回统计（`RecallTrace`）、主动检索与会话工作记忆 6 个子系统。
  - **二元权限模型失真**：后端只有 `full_access` 一刀切，前端 `crRoomAccess` 只看 `connor_1v1`（`chatroom.js:4122`），既导致扩员/纯新居民群聊权限穿帮，又迫使“事务管家”这类职业能力以单例环境变量 + 9 处宿主胶水硬挂。
  - **Android 离线缓存与悬浮窗协议两槽硬编码**：`offline-chat.js:111` 写入丢失 `sender_id`、`OfflineChatStore.java:187` 读回把未知发送者冒名为 `aion`、`threads` 表缺 `members`；悬浮窗 5 处前后端写死 `aion`/`connor`。

### 3. 哪些能力可以通过统一核心实现一次性惠及所有居民？
1. **将 `memory_store` 从 `store ∈ {main, chatroom}` 泛化为按 `actor / scope` 寻址**（保持物理表 `memories` / `chatroom_memories` 不变）：一次收口即可让岚、Lumi 与全体新居民共用记忆库查看/改删/溯源、向量缓存索引、召回可观测性、自动整理/压缩调度，并为后续工作记忆与主动深搜铺平道路。
2. **将 `scene_group_context` + `full=False` 回复核补齐“基础聊天底座”**（轻量时间 `CTX_RUNTIME`、全场景 `window_toc` 注入、`[MEMORY]` 教学与非匿名扩员召回、`[DOC_READ]` 追读闭环）：一次性同时修复新居民单聊、扩员群聊、纯新居民群聊三大场景（且惠及扩员群里的岚和 Lumi）。
3. **把前后端的二元 `full_access` / `crRoomAccess` 拆成按场景与成员投影的轻量能力判定**（基础聊天 vs 原两人生活能力 vs 可选职业能力）：一次性消除纯新居民/扩员群聊全部错位控件，并为 `steward` 及未来职业居民提供干净的声明式挂载点。

### 4. 哪几项最值得优先施工（体验收益 × 长期减债最高）？
1. **P0｜修复 `scene_group_context` & `full=False` 四处现役断链 + 补新居民自动整理调度**（成本低，立竿见影消除失忆、浪费压缩费、长文档断链、缓存抖动与记忆不自动沉淀）。
2. **P0｜修复前端 `crRoomAccess` 群聊错位与单聊基础交互缺口**（群聊按实际在场成员收起旧两人专属控件与防全局配置污染；开放单聊房内换线、新居民回复编辑与单聊手动整理入口）。
3. **P1｜泛化 `memory_store` + `/memory` 记忆库页面支持按居民切换**（一次打通记忆查看、编辑、删除、溯源与向量快照加速，是新居民达到“成熟居民”体验的最大分水岭）。
4. **P1｜为 `full=False` 收口安全只读通用工具与职业能力边界**（先理顺联网/读网页/共享帖子/长文档的受控开放，再按需解耦事务管家的环境变量与宿主胶水）。

---

## 二、能力差异矩阵（基线：`origin/main` @ `5c00dc2`）

以下为历史审计快照；A/B 合流记录见 §六，C1～C4 当前状态和长期验收基线见 §九。

**成熟度分类标签**：`①完全共用`｜`②部分共用有差异`｜`③后端已有缺入口/调度`｜`④历史人为限制`｜`⑤重复实现/胶水特判`｜`⑥合理专属`

| 能力名称 | 岚私聊 | Lumi 私聊 | 新居民私聊（含扩员/纯新居民群联动） | 成熟度归类与复用情况 | 真实缺口（源码路径与关键符号） | 建议处置 | 施工成本 | 优先级 |
|---|---|---|---|---|---|---|---|---|
| **记忆物理存储与覆盖防重** | `memories`；覆盖键 `main` | `chatroom_memories (scope='connor')`；覆盖键 `second` | `chatroom_memories (scope=<uuid>)`；覆盖键 `resident:<uuid>`；群聊同机制 | `①完全共用`（覆盖/FTS/补向量）+ `②部分共用有差异`（双表） | 表结构与 `memory_coverage` / FTS 触发器（`database.py:1516`）/ 补向量（`memory_vectors.py:505`）已共用；缺口在上层 `memory_store.py:31-40` `store_table_and_scope` 锁死双库 | 保持双表不合表，泛化 `memory_store` 适配层 | 中 | P1 |
| **显式/主动记忆 `[MEMORY:...]`** | 教学+解析+落库+气泡反馈 | 教学+解析+落库+系统提示 | 单聊后端解析并原子落库（静默），**无提示词教学**；扩员群岚/Lumi `[MEMORY]` **静默丢弃** | `②部分共用有差异` + `⑤重复实现/胶水特判` | `capabilities.py:919` 仅经 `build_context_segments` 教学，`scene_group_context`（`chatroom.py:2062`）未注入；`routes/chatroom.py:6714` 仅 `actor not in LEGACY_IDS` 提取 `scene_notes` | 给 `scene_group_context` 补轻量记事指引，并修复扩员群岚/Lumi 落库 | 低 | P0 |
| **自动定时整理与日历压缩** | `_auto_digest_loop` + 日/周/月压缩 | `_connor_1v1_auto_digest_loop` + 日/周/月压缩 | **无自动 digest、无日历压缩**（扩员群中岚/Lumi 会被各自定时循环扫到，新居民不会） | `③后端已有缺入口/调度` + `④历史人为限制` | `resident_memory.py:217` `digest(actor, minimum=AUTO_MINIMUM)` 已完备但全仓无调度循环；`memory_compression.py:109,285` 硬编码 `scope='connor'` | 先接通新居民后台定时 `digest`；日历压缩随 `memory_store` 泛化再接 | 低（调度）/ 中（压缩） | P0（调度）/ P2（压缩） |
| **手动记忆整理** | 记忆库/接口（无门槛） | `/rooms/{id}/digest` & 记忆库 | 群聊已通「各自整理记忆」`/reflect-memories`；**单聊后端 `/digest` 已通但前端零入口** | 群聊 `①完全共用`；单聊 `③后端已有缺入口/调度` | `routes/chatroom.py:7018` `/digest` 已支持单聊新居民；前端 `triggerDigest()`（`chatroom.js:6553`）挂旧弹窗且 `openMemory()` 被 `data-full-access-only` 隐藏 | 单聊接入统一记忆库或房间设置提供整理按钮 | 低 | P0 |
| **记忆召回核心与向量缓存** | 混合排序+向量快照+浮现+原文证据+`RecallTrace` | 同左（`scope='connor'`） | 共用排序+FTS+`memory_audience` 强核对；**无向量快照/浮现/抽词/原文证据/`RecallTrace`**；**非匿名扩员群岚/Lumi 零召回** | `②部分共用有差异` + `⑤重复实现/胶水特判` | `chatroom.py:698` 非 `connor` 跳过 `MemoryVectorIndex`；`chatroom.py:2137-2153` 非匿名分支漏 `LEGACY_IDS`；`memory_observability.py:13` 锁双库 | 立修扩员群岚/Lumi 召回漏接；随 `memory_store` 补向量缓存与 `RecallTrace` | 低（修漏接）/ 中（缓存统计） | P0（漏接）/ P1（泛化） |
| **记忆库查看、改删与溯源** | `/memory?store=main` 完整支持 | `/memory?store=chatroom` 完整支持 | **全链路缺失**（单聊入口隐藏；群聊打开仅见 Lumi） | `④历史人为限制` | `memory_store.py:31,192`、`routes/memory_library.py:34`、`routes/chatroom.py:6986`、`static/memory.html:61` 全栈硬编码 `main`/`connor` | 泛化 `memory_store` 与 `/memory?actor=<id>`，一次覆盖所有居民 | 中 | P1 |
| **上下文构建与世界书用户资料** | 人设+世界书+能力+画像+`CTX_RUNTIME`+跨窗 | 同左（Lumi 人设） | `scene_group_context`：本人人设+本房记录；**无世界书用户资料**；**无 `CTX_RUNTIME`（缺当前时间）** | `⑥合理专属`（隔离感知/跨窗）+ 缺时间块断层 | `chatroom.py:1784` `_group_persona_prefix` 刻意不传 `user_persona`；`chatroom.py:2062-2165` 零 `CTX_RUNTIME` 导致时间感知与缓存排布双受损 | 补最小「当前时间」`CTX_RUNTIME` 块；世界书用户资料列为待决策项 | 低 | P0 |
| **提示缓存排布 (`apply_prompt_cache_layout`)** | 恒生效 | 恒生效 | **条件短路**：无记忆/文档/TOC 轮次直接跳过，前缀结构抖动 | `②部分共用有差异`（隐性退化） | `ai_providers.py:4226` 已调用，但 `context_blocks.py:514-522` 要求 `has_state_or_data`，`scene_group_context` 无 `state` 块 | 补上轻量 `CTX_RUNTIME` 时间块后自然根治 | 低 | P0 |
| **窗口目录滚动压缩 (`window_toc`)** | 生成+注入+`stream_with_fresh_toc` | 生成+注入+`stream_with_fresh_toc` | **单聊后台照常生成却永不注入**；群聊已注入但无 `stream_with_fresh_toc` 且不感知新居民摘要锚点 | 单聊 `③后端已有缺入口/调度`（漏接 Bug）；群聊 `②部分共用有差异` | `routes/chatroom.py:5222` 全房生成；`chatroom.py:2154` 写死 `if scene == scenes.GROUP`；`window_toc.py:3324` `_load_actor_digest_anchor` 只认原两人 | 放开单聊 `window_toc` 注入并接入成员在场校验与 `stream_with_fresh_toc` 评估 | 低 | P0 |
| **会话工作记忆 (`native_working_memory`)** | HTTP API / Vertex 完整生效 | 同左 | **单聊与扩员/纯新居民群 100% 死路径** | `④历史人为限制` | 四层卡点：`routes/chatroom.py:6528` `full=False` 置空 `toc_meta`；`native_working_memory.py:103` 空 `timeline` 短路；`:155-169` 硬编码 `aion/connor` + `scope='connor'`；未走 `memory_audience` | 随 `memory_store` 泛化后，补 `memory_audience` 校验再统一接入 | 中 | P2 |
| **主动深搜 (`[MEMORY_SEARCH]`)** | 完整支持（冷卡/原文/书房） | 完整支持 | 禁用；扩员/纯新居民群同样禁用 | `④历史人为限制` | `active_memory_search.py:352,406,569` 与 `memory_fts.py:783` 硬编码 `aion/connor` + `scope='connor'`（底层 `memory_audience` 已通用） | 随记忆适配层泛化后按需开放（仅搜本人可见范围） | 中 | P2 |
| **全局消息搜索 (`/api/search/messages`)** | `all` + `aion_private` | `all` + `connor_private` | `all` 可搜（标 `resident_private` 并正确跳转），缺独立来源筛选；群聊支持 `group` | `②部分共用有差异` | `routes/search.py:14,120-137` `VALID_SEARCH_SOURCES` 缺新居民单聊筛选枚举 | 低成本补 `resident_private` 筛选或保持 `all` 可搜 | 低 | P3 |
| **窗口模型线路切换** | 窗内 `#modelSelect` | 房间设置 `#setConnorModel` | **单聊仅全局 `/settings` 可改，房内无入口**；群聊成员列表支持覆盖；**纯新居民群错露 Aion/Connor 下拉框** | 单聊 `③后端已有缺入口/调度`；群聊 `⑤重复实现/胶水特判` | `routes/chatroom.py:4319` `PATCH /rooms/{id}/members/{id}` 未限群聊且 `resident_route()` 优先读 `stint.model`；扩员群走 `patch_room_settings:4604` 绕过 `require_scene_route` | 单聊房间设置复用成员线路覆写接口；群聊按在场成员收起旧下拉框并补校验 | 低 | P0 |
| **窗口推理强度与 `custom_openai`** | 按窗口生效；`custom_openai` 未接入 | 同左 | **已开放（`5c00dc2`）**；单聊/混合群/纯新居民群均透传至最终调用；`custom_openai` 全四类均未接入；群改成员不刷新档位 | `①完全共用`（非 `custom_openai`）+ 局部联动缺口 | `ai_providers.py:4255` 未含 `custom_openai`；`group-chat-upgrade.js:171-242` 增删改成员后未刷新 `resident_effort_routes`/`crModelEffort`；`routes/settings.py:509` 缺 WS 广播 | 顺手补群成员改动刷新档位与 WS 同步；`custom_openai` 单独评估不破存量默认 | 低 | P2 |
| **房间设置权限与文案隔离** | 独立设置页 | 完整房间设置 | 单聊基本干净（仅“跨窗口上下文”文案误导）；**扩员/纯新居民群按 `full` 错露旧两人控件并污染全局配置** | `⑤重复实现/胶水特判` | `chatroom.js:4122` `crRoomAccess` 仅查 `connor_1v1`；纯新居民群露出 Aion/Connor 模型、跨窗开关、亲密玩法、TTS（保存覆写全局）、环境侦听、`replyAion/ConnorBtn` | 拆分房间前端能力判定（`legacyScene` vs `direct` vs `group`），隐藏不适用控件 | 低 | P0 |
| **图片发送、读图与哨兵代看** | 全通 | 全通 | **全通**（单聊、扩员群、纯新居民群均可发图与非视觉哨兵代看） | `①完全共用` | 仅模型回复生图提取在 `full=False` 关闭（`routes/chatroom.py:6740`），无基础聊天缺口 | 保持现状 | 无 | — |
| **文档附件 (`.md`/`.txt`)** | 全文+`[DOC_READ]` 按需追读 | 同左 | 短文档全文可读；**超长文档下发 `[DOC_READ]` 后被静默剥离，追读断链**（扩员/纯新居民群同病） | `②部分共用有差异`（半截断链 Bug） | `chatroom.py:2125` 注入文档与 `[DOC_READ]` 提示（`document_attachments.py:512`），但 `routes/chatroom.py:6714` `full=False` 跳过 `_process_model_reply` | 在 `full=False` 放行只读安全的 `[DOC_READ]` 追读闭环 | 低 | P0 |
| **普通语音消息、ASR、原生音频/视频输入** | 全通（视频仅 `gemini`/`vertex` 及勾选 `custom_openai`） | 同左 | **全通**（录音、`/api/voice/transcribe`、`_process_voice_attachments`、模型原生音频/视频过滤完全一致） | `①完全共用` | `routes/chatroom.py:6562` 与 `ai_providers.py:4244` 对 `full=True/False` 一视同仁 | 保持现状 | 无 | — |
| **TTS 语音输出与重听** | 流式 TTS + 音色 + 重听 | 全局开关 + 双音色 + 重听 | **新居民完全无 TTS**（扩员群里岚/Lumi 仍发声，新居民静默；纯新居民群错露开关） | `④历史人为限制` + 数据模型缺音色字段 | `residents.py:72` `_ENTRY_FIELDS` 无音色；`routes/chatroom.py:588,6054` 与 `routes/settings.py:846` 硬限 `aion/connor`；`chatroom.js:4300` 硬限 🔊 | **已裁决**：所有居民均应支持语音输出与独立音色，后续独立立项（遵守 §五 `residents.json` 回退安全边界） | 中 | P2（独立立项） |
| **用户消息编辑/重发、重新生成、删除、收藏** | 全部支持 | 全部支持 | 普通新居民全部支持（管家禁用重发改原位编辑）；删消息后管家提醒不自动撤回 | `①完全共用`（除管家特例） | `routes/chatroom.py:5799,5913,4941,5013` 已泛化成员表与停用拦截 | 保持现状（管家删消息联动归入职业能力收尾） | 无 | — |
| **编辑 AI 回复** | 支持 | 支持 | **前后端双重禁止**（扩员群中仅岚/Lumi 可编辑，新居民不可） | `④历史人为限制` | `chatroom.js:4053` `crMsgMenuHtml` 与 `routes/chatroom.py:4997` 硬限 `sender in ("aion","connor")` | 直接放开为所有在房居民回复可原位编辑（保留成员署名校验） | 极低 | P0 |
| **分支聊天与消息评价 (`👍/👎`)** | 支持 | 仅 Lumi 单聊支持分支；支持评价 | 禁用（评价进人格演化，分支挂 Persona Lab） | `⑥合理专属` | `chatroom.js:4132`、`routes/chatroom.py:5046` 绑定原两人人格演化与实验室 | 保持现状 | 无 | — |
| **流式输出、中断与跨端 WS 同步** | 共享 `generation-control` + WS | 同左 + `/api/sync/changes` 补读 | **全通**（`resident_*` 流事件与匿名掩码完备）；推理强度修改全四类均缺 WS 广播 | `①完全共用` | `residents.py:163` + `generation-control.js:70` 全通；`routes/settings.py:509` 未广播 WS | 补推理强度变更广播（可选顺手项） | 低 | P3 |
| **Android 离线缓存** | 全量支持 | 全量支持（原两人房） | **完全关闭**（单聊、扩员群、纯新居民群均不写入离线库） | `⑤重复实现/胶水特判`（协议两槽硬编码） | 4 处阻塞：`offline-chat.js:111` 丢 `sender_id` 折为 `'消息'`；`OfflineChatStore.java:187` 未知发送者冒名 `aion`；`threads` 缺 `members`；离线无居民名字典 | 属真实协议演进项，待移动端统一存 `sender_id`/`sender_name`/`members` 后再开 | 中–高 | P2 |
| **消息通知与 Android 推送** | `CH_MESSAGE` + `chat` 桶 | `CH_LUMI_DM` + `lumi` 桶 | **回复与管家提醒均已接入**，但借用 `kind='lumi'` 与 `CH_LUMI_DM`（频道名“Lumi 私聊”）；主动消息/闹铃上游锁死原两人 | 回复 `②部分共用有差异`；主动消息 `⑥合理专属` | `ws.py:68-73` 已补登记名；`routes/message_notifications.py:32` 与 `AionPushService.java:3443` 按 `room_type='connor_1v1'` 归 Lumi 槽；`proactive_companionship.py`/`autonomy.py` 锁原两人 | 通知渠道文案/分桶去“Lumi”硬绑（低成本）；主动陪伴保持专属 | 低（分桶）/ 不动（主动） | P2 |
| **Android 悬浮聊天窗** | 支持 | 支持（原两人房） | **完全不支持**（单聊与扩员/纯新居民群均被跳过） | `⑤重复实现/胶水特判`（5 处写死两槽） | `routes/floating_chat.py:51,67` 借 `life_room_filter` 排除新居民且 `actors` 写死 4 键；`FloatingChatSession.java:57` 仅放行 `aion`/`connor`；`FloatingChatService.java:736` 不支持 SVG 首字头像 | 视使用频率排期，需前后端 + Android 联改 | 中 | P3 |
| **通用聊天工具（联网、读网页、MCP、共享帖子）** | 全部支持 | 全部支持 | **全关**（联网/读网页/MCP 仅事务管家以人工行首指令绕道；`xhs_share` 本无身份限制却被 `if full` 挡住） | `④历史人为限制`（只读信息类）+ `⑥合理专属`（有副作用 MCP/设备类） | `routes/chatroom.py:6590,6607,6690` 以单个 `if full` 一刀切拦死；`xhs_share.py:205` 无 actor 硬编码；`mcp_chat.py:38` 按 actor 查授权 | **已裁决**：联网搜索与网页阅读对所有居民默认可用，复用现有全局能力开关（不新增居民级授权）；有外部副作用工具保持独立权限边界 | 中 | P1 |
| **书房引用、阅读伴侣、`cacl` 认知旁路** | 全部支持 | 全部支持 | 禁用 | `⑥合理专属`（现阶段） | `study/chat_context.py:22`、`routes/book.py:70`、`cacl.py:114` 均深度绑定岚/Lumi 批注与个人知识/认知体系 | 保持现状，不纳入基础能力 | 无 | — |

---

## 三、扩员群聊与纯新居民群聊的联动受限专题

后端 `resident_runtime.full_access(roster, actor)` 已经把**新居民单聊、扩员群聊、纯新居民群聊**统一划归 `full=False` 隔离域，但前端与部分中间分支没有对齐，导致三类明显穿帮：

1. **前端 `crRoomAccess` 权限模型失真**（`static/chatroom.js:4115-4124`）：因为只检查 `room.type === 'connor_1v1'`，**所有扩员群聊和纯新居民群聊在页面上都按 `data-room-access="full"` 渲染**：
   - 房间设置错露 `#fieldAionModel`/`#fieldConnorModel`（纯新居民群两人皆不在场；扩员群走 `patch_room_settings` 第 4604 行还**绕过了 `require_scene_route()` 隔离线路校验**）、`#setIncludeCrossMessages`（可写库但后端永不生效）、亲密玩法（点击报 403）、语音开关与双音色（**保存会覆写全局 `chatroom_config.json` 污染其他房间**）、环境侦听、`#fieldReplyOrder` 旧两人选项。
   - 顶栏手动回复按钮 `#replyAionBtn`/`#replyConnorBtn`（`chatroom.js:3088`）未看 `current_speakers`，在纯新居民群点击必报错，且无新居民指定回复按钮。
   - 侧栏「记忆库/人设/私人空间/密语/钱包」与 `+` 菜单「猜拳/密语/转账/写信」全部错露。
2. **扩员群聊中岚和 Lumi 能力被“错杀”**：
   - 非匿名扩员群进入 `scene_group_context` 后，第 2147 行只写了 `if actor not in residents.LEGACY_IDS:`，导致岚和 Lumi **零个人记忆召回**（明明同函数匿名分支第 2137 行已经跑通了带 `memory_audience.admit` 的三方安全召回）。
   - `routes/chatroom.py:6714` 对 `full=False` 仅提取非原两人的 `[MEMORY:...]`，导致岚和 Lumi 在扩员群主动记事被静默丢弃。
3. **群聊实时联动缺口**：在群成员面板增删成员或改线路（`group-chat-upgrade.js:171-242`）不刷新 `resident_effort_routes`，也不重算 `#rowReasoningEffort` 的 302.AI / 普通档位显示。

---

## 四、「事务管家」作为可选职业能力的案例解剖

事务管家（`steward.py` 429 行 + `steward_tools.py` 101 行）是目前唯一落地的新居民“第 2 类可选职业能力”，极具样板价值：

- **值得保留和复用的优秀设计**：
  1. **不绕开隔离主核**：继续走 `connor_1v1`、`resident_scenes`、`scene_group_context` 与 `_reply_resident`，不因开放职业能力就打开 `full_access` 泄露全家隐私。
  2. **复用现役基础设施表与调度**：复用 `life_diary_jobs`（按 `scope="steward:<actor>"` 分区）、`schedules`（`type='steward'`）、`web_search.run_web_commands` 与 `mcp_client`（`Vault` + 路径白名单）。
  3. **最小信任边界**：不让模型自由调用工具，仅由人类当轮显式行首指令触发，写笔记与建提醒均经确定性校验（`_parse_time`）并留系统回执。
- **暴露的胶水与硬编码痛点（未来复制第二个职业居民会立刻失控）**：
  1. **单例环境变量**：`steward.actor()` 读单个 `AIONSHOME_STEWARD_ID`，无法给多个居民按角色赋予不同职业能力。
  2. **9 处宿主侵入胶水**：`routes/chatroom.py` 7 处（投影、原位编辑、入队、`record_only`、禁重发、前置 `prepare`、后置 `archive`），前端 `chatroom.js` 硬编码 `#stewardMode`，`life_diary.py:614` 把管家跑批硬绑在 `life_diary.enabled()` 上（关生活日记会静默停摆管家），`schedule.py`/`routes/schedule.py`/`schedule_history.py`/`homecoming/snapshot.py` 4 处靠 `type!='steward'` 反向黑名单过滤，`routes/message_notifications.py` 单开 `/steward` 端点。
  3. **删消息孤儿数据**：`DELETE /messages/{id}` 未调用管家清理钩子，已落 `schedules` 的提醒不会被撤回。
- **架构启示**：短期无需立刻重写管家（它现在跑得很稳），但**切忌再照搬 `steward` 的环境变量+散落 `if` 模式去写第二个职业能力**。后续扩展第 2 类能力时，应把“居民级声明能力位（如 `abilities` 或独立扩展配置）+ 房间级轻钩子（发送前准备/落库后归档）”作为最小收口点，同时遵守 `residents.json` 的回退安全边界（见 §五）。

---

## 五、归巢、按月归档与完整备份的安全边界核查

本轮仅核查现有守卫会否被后续能力开放破坏，不扩其功能范围：

1. **归巢（`aion-chat/homecoming/`）**：
   - **现状守卫**：导出侧靠 `scene_migration.deviating_rooms(db)`（`snapshot.py:335`）、`chatroom_memories.scope != 'connor'` 独立拒导（`:181`）、`schedules WHERE type!='steward'` + `schedule_actor`（`:357`）三道硬门禁拒绝半包导出；回传侧在 `_insert_message` 校验 `deviates`（`return_importer.py:390`）。
   - **后续施工必须守住的 4 条边界**：
     1. *记忆冷藏逃逸*：`snapshot.py:174` 先滤 `archive_state='active'` 再查 `scope!='connor'`，若未来开放新居民记忆库冷藏/归档功能，删房后冷卡会绕过 `:181` 守卫（应在改记忆库前确认守卫口径）。
     2. *回传缺少 `scope='connor'` 约束*：`return_importer.py:463,495` 按 `WHERE id=?` 改删 `chatroom_memories` 未限 `scope='connor'`，开放新居民记忆编辑/同表共存时须补行级作用域保护。
     3. *定时整理锚点禁碰旧锚点*：新居民自动整理必须只写 `memory_message_coverage (owner_id='resident:<uuid>')`，**严禁**写 `digest_anchor.json` 或 `chatroom_digest_anchors`。
     4. *工具与能力开关隔离*：新居民不得向 `schedules` 写非 `steward` 日程（且 `return_importer.py:506` `_insert_schedule` 目前缺 `deviates` 校验）；新居民专属开关不得混入 `settings.json["ai_prompt_capabilities"]`（该键会被 `snapshot.py:19` 原样导给离线手机端）。
2. **按月归档（`aion-chat/monthly_chat_archive.py`）**：
   - **现状守卫**：`deviating_rooms_sync(db)`（`:319`）校验全部 `group`/`connor_1v1` 房间的成员 stint 精确等于默认名单，否则抛 `AssertionError` 回滚。
   - **必须守住的边界**：**严禁新增 `chatroom_rooms.type` 新房型**（`scene_migration.py:317` 对 `LEGACY_ROSTERS` 之外的房型跳过偏离检查，会被 `:372` 误删空房）；另需知悉按月归档不检查删房后残留的新居民记忆/管家日程，也不重写 `window_reasoning_efforts` 等库外按 `room_id` 索引的配置。
3. **完整备份与回退守卫（`backup_service.py` / `restore_backup.py` / `rollback_guard.py`）**：
   - **现状覆盖**：`residents.json`（含快照前后字节一致性重读守卫 `backup_service.py:456-472`）、`chat.db`（含 `chatroom_memories`/`memory_message_coverage`/`schedules`）、`settings.json`、`group_room_options.json` 均已入包；`min_reader_schema=4` 三重回退门禁完好；`themes/` 位于 512 MB 预算靠后槽位存在截断提示风险；环境变量 `AIONSHOME_STEWARD_ID` 与外部 Obsidian 事务日记不在包内。
   - **最关键高危红线（开放 TTS 音色 / 居民能力配置前必看）**：`residents.py:72,87` 对 `residents.json` 实行**严格字段白名单 `_ENTRY_FIELDS`**，而 `rollback_guard.py` 与 `restore_backup.py` **只查 `chat.db` 的 `min_reader_schema`，不查 `residents.json` 版本**！未来若给 `residents.json` 加新字段（如音色、整理开关、能力位），旧代码会整份拒读并停用所有新居民——必须**同步提升 `SCHEMA_VERSION` + `min_reader_schema`**，或将扩展配置放在单独的 JSON 文件并同步加入 `backup_service.EXTRA_FILES` 与一致性校验。

---

## 六、分批收敛方案（2026-12-26 裁决收口）

| 批次 | 目标与包含项 | 核心收益与施工约束 |
|---|---|---|
| **第一小批（已合流 `main`：`bf46b1a`，2026-12-26）：保护现役体验的权限收口与扩员群召回修复** | **A. 扩员及纯新居民群聊的权限与设置收口（`9ef3d78`、`8b5be06`、`65e6cea`）**：对齐前端 `crRoomAccess` 与后端 `resident_runtime.legacy_scene()`（不另造房间分类规则）；群线路统一走群成员列表；收起旧顶部模型下拉框、全局 TTS / 回复顺序 / 跨窗 / 亲密 / 环境侦听与旧两人专属入口；后端非 `legacy_scene` 禁写全局 `chatroom_config.json` 并忽略旧客户端 `aion_model`/`connor_model`；非 `legacy_scene` 群聊不受全局 `reply_order="manual"` 阻断（覆盖三种发言模式及传统群回归）；成员/线路变动经统一入口 `crSyncRoomMembersState()` 按 `member_version` 与本房 mutation 序号防乱序回滚，并实时刷新推理强度档位且不依赖隐藏 DOM；传统群扩员时立即停止并释放环境侦听。<br>**B. 恢复岚和 Lumi 在非匿名扩员群聊中的安全记忆召回（`82787f9`）**：将 `_recall_anonymous_safe_memories` 泛化为 `_recall_scene_safe_memories` 并复用 `memory_audience.admit`，保留新居民单聊默认 6 条与扩员群/匿名 5 条上限及匿名语义，补齐正反双向回归测试（验证安全共享记忆正常召回，拦截私聊记忆、他人不可见历史与无精确来源旧记忆）。 | 已在独立 worktree 顺序施工、多轮复审收口并合流 `main`（未改库、未碰管家、未合并双核；部署需按需执行 `重启小家与QQ.bat`）。 |
| **后续 P0/P1 分批（按专题独立推进）** | 1. **上下文与文档追读**：补轻量当前时间 `CTX_RUNTIME`（稳住 `apply_prompt_cache_layout`）、放开新居民单聊 `window_toc` 注入、修复长文档 `[DOC_READ]` 追读（注意：现有 `_chatroom_document_read` 后续回复依赖限制 `full_access` 的 `_build_chatroom_followup_messages`，不得简单解除权限限制）；<br>2. **显式记忆与自动整理**：提示词补 `[MEMORY:...]` 教学、优先复用已支持三类居民的 `memory_store.insert_actor_memory`、按裁决复用现有小灯泡式记忆反馈、接通新居民自动定时 `resident_memory.digest` 与单聊手动整理/房内换线/AI 回复编辑；<br>3. **记忆库泛化**：泛化 `memory_store`（不合表）打通 `/memory` 多居民切换、向量快照与 `RecallTrace`；<br>4. **通用只读工具开放**：联网搜索与网页阅读复用现有全局能力开关向所有居民默认开放（不新增居民级授权）；有外部副作用工具保留独立权限边界；<br>5. **独立立项项**：全居民 TTS 语音输出与独立音色（遵守 §五 `residents.json` 回退安全边界）；独立公开基础档案（不共享原私密世界书）。 | 严控单批范围，避免混改；优先复用既有共享实现（`insert_actor_memory`、`memory_audience`、`resident_runtime`）。 |
| **中长期按需（P2–P3）** | 1. 泛化后接入 `native_working_memory`、日历压缩与 `[MEMORY_SEARCH]`；通知分桶去“Lumi”硬绑与推理强度 WS 广播；<br>2. **暂缓至基础能力稳定后统一适配**：Android 离线缓存（协议升级）与悬浮聊天窗；<br>3. 出现第二个职业居民需求时再解耦 `steward` 单例环境变量与宿主胶水。 | 待服务端基础能力跑稳后集中投入移动端与扩展能力。 |
| **保持现状 / 明确不施工** | - **保持专属**：分支聊天、消息评价（人格演化）、亲密玩法、钱包/转账、书房引用、阅读伴侣、`cacl`、生活日记（共享日记池）、主动陪伴/自主醒来；<br>- **不施工**：B4/B5 双核合并（已冻结）；物理合并 `memories` 与 `chatroom_memories`；24 项退出维护豁免项的新居民适配；归巢 v2 与按月归档的新居民格式扩展。 | 严守 ROI 与数据安全红线。 |

---

## 七、已确认的产品裁决与长期原则（2026-12-26 定稿，不再重复询问）

> **长期产品原则**：所有居民拥有同等成熟的基础聊天能力；私人记忆、职业能力及关系专属功能保持各自边界。

| 序号 | 裁决项 | 已确认结论 | 施工与架构约束 |
|---|---|---|---|
| 1 | **世界书用户资料** | 未来建立**独立公开基础档案**；原有私密世界书不自动共享给新居民。 | 原 `user_persona` 继续隔离；公开档案作为独立专题立项，不混入私密世界书。 |
| 2 | **TTS 语音输出与音色** | **所有居民均应支持语音输出与独立音色**，后续独立立项。 | 当前批次仅在扩员群收起全局 TTS 设置（岚/Lumi 仍沿用现有全局 TTS 发声）；独立立项时须守住 `residents.json` 白名单回退边界（§五）。 |
| 3 | **联网搜索与网页阅读** | **所有居民默认可用**，复用现有全局能力开关，不新增居民级授权机制。 | 有外部副作用的工具（如写笔记/MCP 写入、设备/外部动作）仍保留独立权限边界，不随只读搜索放开。 |
| 4 | **主动记忆反馈** | 复用现有**小灯泡式记忆提示**（`memory_record` 反馈样式）。 | 留待显式记忆专题批次实施，届时优先复用 `memory_store.insert_actor_memory` 并同步更新既有静默断言。 |
| 5 | **Android 离线缓存与悬浮窗** | **暂缓**，待居民基础能力稳定后统一适配。 | 不纳入近期批次，避免在服务端基础协议收敛前反复发版 APK。 |

---

## 八、低误报、可机械验证的工程守卫候选项（暂不实施）

不新增重型抽象，优先复用 `scripts/guard-check.py` 与 `-Profile fast` 定向守卫，以下 3 项具备明确收益且误报极低：

1. **后端新增窗口设置/基础聊天写口防两槽硬编码守卫（`guard-check.py` 扩展）**：
   - 现有 `guard-check.py` 已有 `resident` 欠账基线（`identity_branch` / `identity_default`）。建议在第二批收口 `routes/chatroom.py` 与 `routes/memory_library.py` 时，确保新增的通用聊天/记忆端点不再写入 `scope == 'connor'` 或 `sender in ('aion', 'connor')`（零新增违规自动由既有基线机制拦截，无需新规则引擎）。
2. **前端 `chatroom.html` 房间设置/消息菜单权限边界契约测试（已随第一小批落地于 `test_chatroom_resident_direct_ui.js`）**：
   - 在拆清 `data-full-access-only`（原两人专属）与通用房间设置后，用显式白名单断言：扩员/纯新居民群聊与新居民单聊**隐藏**全部原两人专属及全局污染控件，且**放行**窗口级基础设置（上下文条数、推理强度、线路覆盖、记忆入口）。成本仅十几行断言，每次改 `chatroom.html` 立即防回归。
3. **`residents.json` 结构与备份/回退一致性单测（挂现有 `test_resident_admin.py` / `test_backup_restore.py`）**：
   - 断言 `_ENTRY_FIELDS` 变更时测试强制提醒检查 `SCHEMA_VERSION` / `rollback_guard`，以及任何新增居民侧状态文件必须出现在 `backup_service.EXTRA_FILES` 中，从根源拦截“加字段击穿旧代码回退门禁”的静默事故。

---

*未验证项与审计局限说明：本次审计完全基于 `origin/main` @ `5c00dc2` 的静态源码阅读与调用链追踪，未运行全量测试、未启动线上服务或 Android APK 实机验证，也未连库检查本机 `aion-chat/data/chat.db` 中当前真实数据是否存在 `window_toc` 存量章节或管家历史提醒。*

## 九、第二小批 C：施工裁决与长期验收基线

从 `3e2e66b` 开独立 worktree，确认第一小批已完整合入。C1～C4 顺序施工、分项提交、联合验收，推送施工分支，不合并、不部署、不重启现役。复用既有守卫和隔离验收设施，静态改动同步版本。仅 C1～C4 补本轮证据；其他条目复用历史审计和测试，无证据则待核实；新发现的缺口只登记，不扩施工范围。

| 项目 | 正式施工与验收口径 | 本轮证据 |
|---|---|---|
| C1 AI 回复原位编辑 | 复用 `AIMessageEditor`、`update_message`、`Roster.require_author`、原同步与缓存失效机制。按发出时在场验证，保留已离开或停用者的合法署名。拒绝未知或不在场的作者、系统消息、未揭晓匿名回复；不重放模型或动作，不改署名和后续，不改管家记录原位编辑的边界。 | `test_ai_message_edit`、`test_chatroom_resident_direct_ui`、`test_resident_direct_browser`：历史作者、拒绝边界及真实页面编辑。 |
| C2 新居民私聊换线 | 房间设置经 `PATCH /rooms/{id}/members/{id}` 修改本窗口覆盖，空值恢复居民默认。复用线路准入与 `crSyncRoomMembersState`，验证切换、恢复、失败回滚、超时后只读核对、重开持久化、旧响应与跨端同步、推理档位和实际请求。仅用隔离实例、合成消息及已有线路额度，默认、覆盖、恢复各一次。不改凭据、计费设置或居民全局配置。 | `test_resident_direct`、`test_resident_direct_browser`；三次真实回复的请求线路为 MiniMax M4 → Codex-5.6-Sol → MiniMax M4；可观测返回标识为 `MiniMax-M4` → `gpt-5.6-sol` → `MiniMax-M4`（Codex 项为 App Server 返回，不推断底层内部模型）。 |
| C3 新居民手动整理 | 私聊仅是入口，`/rooms/{id}/digest` → `resident_memory.digest` 按居民分批，保留绑定线路、防重、来源覆盖和受众隔离，不承诺一次整理完。按 `residents[actor]` 的 `ok / processed / created` 反馈无新消息、完成无新增、完成且新增或失败。防重复点击和切房误反馈，不刷新 Lumi 记忆库。 | `test_resident_direct_browser`、`test_resident_direct_memory`、`test_resident_memory`。 |
| C4 聊天室长文本 | `maxlength="4000"` 随早期聊天室页面引入（`886874b`）。发送和编辑重发接口无对应长度限制，SQLite 正文不按 4000 字截断，因此移除输入框限制；岚私聊及提示词预算不变。 | `test_resident_direct_browser`：长中文、Emoji、多段输入、发送与复制；`test_resident_direct`：HTTP 发送、落库、编辑重发、历史回读。 |

**联合验收**：隔离实例的真实 HTTP 接口在桌面浏览器和「小家验收」Android WebView 都走通了设置换线与恢复、无新消息反馈、5200 个 UTF-16 单元的多段原文发送并回读、以及在消息菜单中原位编辑后刷新。浏览器自动化另覆盖整理结果分支、重复点击、切房、线路拒绝、换线超时（已落盘和未落盘）及旧 WebSocket 广播乱序；真机未测试系统剪贴板及多台设备同步。现有「跨窗口上下文（条）」标签在新居民私聊仍可能让人误会；这是旧文案，实际受众隔离不变，仍按 §二记录。

### 长期基线（常规居民）

**支持状态**是产品覆盖；**证据**独立记录，不把源码推断当作已验收。按实际影响选测岚私聊、Lumi 私聊、新居民私聊、扩员混合群及纯新居民群。不要求小修全跑、不以原两人的通过替代新居民。

| 类别 | 能力 | 支持状态 | 证据与关键入口 |
|---|---|---|---|
| 聊天 | 发送、流式输出、中断、失败处理、重新生成 | 已支持 | 既有自动化：`generation-control.js`、`test_resident_direct`、`test_resident_group`；失败专项的存量夹具问题不算通过。 |
| 聊天 | 用户消息编辑重发、删除、星标收藏 | 已支持 | 既有审计及测试：§二、`routes/chatroom.py`、`test_resident_direct`、`test_chatroom_starred_messages`；管家记录只做原位修改。 |
| 聊天 | AI 回复原位编辑、复制、长文本输入 | 已支持 | 本轮 C1/C4；`chatroom.js` 消息菜单与历史文本。 |
| 聊天 | Markdown 渲染、思考过程查看 | 已支持 | 既有源码和渲染测试：`chatroom-markdown.js`、`chatroom.js`；思考内容取决于线路是否提供。 |
| 聊天 | 历史翻页、定位、房内搜索 | 已支持 | 既有源码及分页测试：`message_paging.py`、两套聊天历史接口、`test_resident_direct`。 |
| 聊天 | 全屋搜索、按居民筛选 | 全屋搜索已支持；新居民筛选待补齐 | 既有审计：`routes/search.py`；低成本跟进，见待办 §10。 |
| 窗口 | 独立人格、默认线路、窗口线路覆盖 | 已支持 | 既有审计：`resident_runtime.py`、`resident_scenes.py`；换线本轮 C2。 |
| 窗口 | 推理强度 | 部分支持 | 既有审计 §二：部分线路不支持；本轮 C2 验证按线路切换档位。 |
| 窗口 | 字号、上下文条数 | 字号跨场景待核实；条数已支持 | 已有设置源码 `chatroom.js`、`patch_room_settings`；未补字号矩阵验证。 |
| 窗口 | 当前时间感知、提示词缓存 | 部分支持 | 既有审计 §二：`scene_group_context`、`apply_prompt_cache_layout`。 |
| 窗口 | 滚动压缩、窗口目录 | 部分支持 | 既有审计 §二：`window_toc`；单聊注入、群聊刷新与锚点另行实施。 |
| 窗口 | 跨端设置同步 | 部分支持 | A/B 成员同步及本轮 C2：`crSyncRoomMembersState`；不泛化为所有设置均已验证。 |
| 记忆 | 独立存储、安全召回 | 已支持 | 既有审计与 A/B 合流：`memory_store`、`memory_audience`、`resident_memory`；不等于跨窗共享。 |
| 记忆 | 手动整理 | 已支持 | 本轮 C3；群聊保留「各自整理记忆」。 |
| 记忆 | 自动整理、日历压缩 | 待补齐 | 既有审计：定时循环与 `memory_compression.py` 仅原有槽位。 |
| 记忆 | 主动记忆教学、小灯泡反馈 | 部分支持 | 既有审计：`capabilities.py`、`resident_memory.write_explicit`；教学和反馈独立专题。 |
| 记忆 | 记忆库查看、编辑、删除、溯源、主动深度检索 | 待补齐 | 既有审计：`routes/memory_library.py`、`memory_store`、`active_memory_search.py`。 |
| 附件 | 图片、普通语音消息、ASR | 已支持 | 既有审计：`routes/chatroom.py` 附件入口、转写和代看。 |
| 附件 | 原生音频、原生视频理解 | 受模型能力限制 | 既有审计：`_process_voice_attachments`、`ai_providers.py` 的能力过滤。 |
| 附件 | 文件、短文档阅读 | 已支持 | 既有审计：`document_attachments.py`；不意味着所有格式都可解析。 |
| 附件 | 长文档阅读、按需追读 | 部分支持 | 既有审计：`scene_group_context`、`_chatroom_document_read`。 |
| 附件 | TTS 输出、独立音色、语音重听 | 待补齐 | 既有审计 §二：`synthesize_message_tts_later`、`chatroom.js` 重听入口；另立专题。 |
| 信息 | 联网搜索、网页阅读、共享帖子理解 | 待补齐 | 既有审计：扩员上下文工具准入、`xhs_share`；搜索和读网页复用全局开关，不加居民授权。 |
| 边界 | 私密资料、跨窗历史、关系与职业能力 | 合理专属 | §七既有裁决，本批不改。 |
| 边界 | Android 离线缓存、悬浮窗 | 待补齐（暂缓） | §二、§七既有裁决；不把暂缓当成已完成。 |
