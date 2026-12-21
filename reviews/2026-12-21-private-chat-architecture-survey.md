# Riverfold 私聊架构复用程度调查与新居民私聊接入评估

- 日期：2026-12-21
- 性质：轻量只读调查。未改代码，未跑任何测试，未碰 `data/`。
- 源码基线：`kiro/residents-phase2-73f48c03` @ `f67ec01`（独立工作树）。下文行号均指这个版本。
- 复用的已有成果：Carbon 第二批复审（`reviews/2026-12-21-residents-phase2-independent-audit.md`）、Opus 架构可行性研究（arch-lab `19-resident-architecture-feasibility/kiro-opus5.5-20261219-e7f8ba27/REPORT.md` 与 `raw/findings-S3.md`）。Opus 的调用链勘察基于第一批之前的 main，本报告只在 `f67ec01` 上复核它与现状的差异，不重复整条链路。
- 状态（2026-12-21 第二批复验后补注）：下文推荐的 A′ 只作阶段性施工参考，回复核心的最终架构尚未裁决。
- 证据标注：**【统计】** 用 AST/difflib 脚本对源码做的只读统计；**【阅读】** 源码阅读；**【推断】** 未运行验证的推断。

---

## 一、结论先行

1. **群聊已经按场景统一，私聊仍按居民分裂。** 第二批把岚和 Lumi 的群聊回复收成了一个 `_reply_resident`，新居民也走它。私聊则有两套业务实现：岚在 `routes/chat.py`（而且同一流水线复制了三份），Lumi 在 `routes/chatroom.py` 的 `_generate_connor_reply`（它本身是 `_reply_resident` 的一份近似副本）。
2. **叶子层基础设施大多已共享，重复集中在“编排胶水”。** 两个路由文件共同引用 87 个模块（流式传输、流安全、生成控制、去重、分页、同步日志、TTS、厨房、书房、工作记忆、几乎所有标签处理器）。重复的是把这些零件串起来的那层：上下文拼装、标签分发、工具二次回复、落库与广播、前端页面。
3. **今天改一个通用回复流程，后端要改 5 处，前端 2 处。** 历史提交可以印证：书房引用、原生工作记忆、小红书分享这三个功能上线时，各自在 `chat.py` 和 `chatroom.py` 里各加了 3 处。三份私聊副本之间已经出现疑似漂移。
4. **“按场景而非居民划分”的方向是对的，但私聊和群聊不该是两套引擎。** 源码表明，房间里的单聊回复和群聊回复只差上下文构造器和派发方式。更准确的目标是：**一个回合核心 + 私聊/群聊两种场景策略 + 能力授权 + 存储载体适配**。数据库表和 API 不必统一。
5. **推荐方案 A′：新居民私聊走房间单聊，由 `_reply_resident` 驱动，同一次改动把 Lumi 的单聊也并进 `_reply_resident`。** 岚的私聊本次不动。这样施工量与原方案 A 接近，房间侧反而少一份副本，并且不新增任何引擎。
6. **不建议本次把岚并进来**（方案 B 或完整方案 C）。岚的私聊三份副本合计约 2,100 行编排代码，含 78 处 `"aion"` 字面量，`messages`/`conversations` 与 65 个文件耦合（含 Android 离线、归巢、QQ/微信）。代价和风险远超第三批目标。合并三份私聊副本值得做，但应作为独立分支，按触发条件启动。

---

## 二、现状：三条私聊路径

| | 岚的私聊 | Lumi 的私聊 | 新居民（尚无私聊） |
| --- | --- | --- | --- |
| 载体 | `conversations` + `messages(role)` | `chatroom_rooms(type='connor_1v1')` + `chatroom_messages(sender)` | 只有群聊；`resident_scenes.KINDS = (GROUP, DIRECT)`，`DIRECT = "connor_1v1"`（`resident_scenes.py:19-20`） |
| 入口 | `routes/chat.py`：`send_message` L2571、`edit_resend_message` L1869、`regenerate_message` L4855 | `routes/chatroom.py`：`send_message` L4789、`edit_resend_chatroom_message` L5132，按 `room_type == "connor_1v1"` 分派（L4897 / L5207 / L5301） | — |
| 回复编排 | 三份各自内嵌的 `_bg_generate`（L2879 548 行 / L2074 482 行 / L5040 491 行） | `_generate_connor_reply` L5340（189 行） | 群聊里走 `_reply_resident` L5758（232 行）的缩减分支 |

### 2.1 共享与独立对照表（交付 1）

图例：**共享** 指同一份实现；**配置差异** 指同一份实现靠参数或绑定区分；**独立** 指各写一份；**副本** 指复制粘贴后各自演化。

| 环节 | 岚私聊 | Lumi 私聊 | 判断 | 依据 |
| --- | --- | --- | --- | --- |
| 消息写入 | `private_messages.insert_private_message`，同步事件与消息**同一事务**写入（`private_messages.py`，`sync_log.require_private_cursor` 强制） | `_save_msg` L4505：先提交消息，再由 `broadcast_synced` 另开事务登记同步事件（约 L4612） | **独立，保证强度不同** | 【阅读】私聊同步重构 `4625175` 只覆盖私聊表 |
| 同步日志/补读 | `sync_log.append_sync_event` | 同一函数 | **共享** | `sync_log.py` 事件表同时登记 `msg_*` 与 `chatroom_msg_*` |
| 去重、分页、定位 | `message_dedup`、`message_paging` | 同上 | **共享** | 【统计】两文件共同导入 |
| 编辑/重发/重生/星标/反馈 API | `/api/messages/{id}/…`、`/api/conversations/{id}/…` | `/api/chatroom/messages/{id}/…` | **独立（并行两套端点）** | 【统计】两文件路由表 |
| 时间线读取 | `fetch_merged_timeline("aion")` → `messages` | `fetch_merged_timeline("connor", connor_room_id=…)` → `history_filter(who, DIRECT)` | **共享函数 + 居民分支** | `context_builder.py:1001-1035`：`if who == "aion"` / `elif who == "connor"`，新居民无私聊来源 |
| 人格加载 | 世界书 `ai_persona` + 系统提示 | `_read_connor_persona()`；新居民读目录人格 | **配置差异** | `residents.persona_source`（`residents.py` 末段） |
| 上下文拼装 | 三份副本各自内联：时间线 1922/2665/4859、人格 1935/2681/4883、记忆召回 1996/2795/4960、背景与目录 2015/2824/4987 | `build_connor_1v1_context`（`chatroom.py` L2095，193 行） | **副本 ×3 + 独立 ×1** | 【统计】；零件 `build_context_segments`、`build_memory_blocks`、`render_merged_timeline` 共享 |
| 记忆召回 | 主库 `memories`，`recall_memories` | `chatroom_memories scope='connor'`，`recall_chatroom_memories`；两者都经 `build_memory_blocks` | **共享召回框架 + 存储绑定** | `memory_store.owner_binding`（L52） |
| 记忆整理 | 主库整理 | `digest_chatroom`（`chatroom.py` L1109，447 行）+ `connor_1v1` 自动整理 | **独立**；新居民又有 `resident_memory.digest` | Carbon M-02 已记录新居民整理缺字段，属于并行实现的漂移 |
| 模型与 Harness | `stream_ai(model_key…)`，热会话键 `_conv_id` | `_stream_connor_model` / `route.stream`，热会话键 `_room_log` | **共享底层** | Opus S3 §0.9：`ai_providers`、`codex_app_server` 等居民字面量为 0 |
| 流式消费 | `_consume_chat_realtime_stream` L672 | `_consume_chatroom_realtime_stream` L277 | **两个薄包装，同一核心** | 都调用 `realtime_stream_transport.consume_realtime_transport` |
| 停止/生成控制 | `@cancellable("private", …)` | `@cancellable` + `GenerationQueue` | **共享** | `generation_control.py`：按事件 `sender` 识别发言者（L187-199），已认 `resident_` 前缀（L25） |
| 失败与重试 | `resolve_stream_failure`、`save_cancelled_replies` | 同上 + `_save_chatroom_reply_failure` | **共享零件，各自胶水** | 【统计】 |
| 标签与动作 | 每份 `_bg_generate` 内联一遍：`process_delegation_commands`、`process_pat_commands`、`handle_lounge_visit_commands`、`process_widget_control_commands` 等各 3 处 | 集中在 `_process_chatroom_commands`（L951，538 行） | **两套分发器（私聊内还 ×3）**，具体处理器共享 | 【统计】 |
| 工具二次回复 | `perform_*` 6 个（L3909-4732） | `_chatroom_*` 7 个（L1751-2603） | **独立（成对并行）** | 【统计】 |
| 回复落库后副作用 | 内联：`window_toc.schedule_check`、音乐、动态、`emit_chat_debug` 等 | `_fire_chatroom_followups`、`_emit_chatroom_debug` | **独立** | 【阅读】 |
| 前端 | `chat.js`（340 KB） | `chatroom.js`（385 KB）里的 `connor_1v1` 分支（22 处） | **独立主脚本，约 50 个共享辅助脚本** | 【统计】两页共同加载约 50 个脚本；36 个同名函数各写一份；`chat.js` 中 23% 的有效行（1,063/4,608）逐字出现在 `chatroom.js` |

### 2.2 副本相似度【统计】

- 岚私聊三份 `_bg_generate`，去掉注释和空行后逐行比较：发送 vs 编辑重发 434/440 行相同，发送 vs 重新生成 405/431 行相同。外层函数 568/618、532/588 行相同。
- Lumi 单聊 `_generate_connor_reply` vs 群聊 `_reply_resident`，替换掉居民名后：171 行中 98 行逐字相同。其余差异主要是 `_reply_resident` 多出的成员版本校验、能力分级和悄悄话处理。

### 2.3 改一个通用聊天功能要改几处

| 改动类型 | 后端 | 前端 | 说明 |
| --- | --- | --- | --- |
| 回复流程（新的流式阶段、上下文注入、工作记忆） | **5**：`chat.py` 三份 + `_generate_connor_reply` + `_reply_resident` | 视情况 0~2 | 第二批之前是 6 处 |
| 新增一个回复内动作标签 | **4**：`chat.py` 三份 + `_process_chatroom_commands` | 2（`chat.js`、`chatroom.js` 渲染） | 处理器本体只写一次 |
| 新增一种工具二次回复 | **2 个新函数 + 4 处登记** | 0~2 | `perform_*` 与 `_chatroom_*` 成对 |
| 上下文拼装层面的改动 | **最多 6**：私聊三份 + `_group_context` + `build_connor_1v1_context` + `scene_group_context` | 0 | 若能放进 `build_context_segments` 则只需 1 处 |
| 消息存储或同步语义 | 2（两种表、两种事务保证） | 2 | |
| 停止、生成控制 | 1 | 1（`generation-control.js` 共享） | 已共享 |

历史印证【统计】：`a9b6fd4`（2026-12-08 书房引用）、`4bd82a0`（2026-12-13 原生工作记忆）、`665f5af`（2026-12-03 小红书分享）都在 `chat.py` 里加了 3 处、在 `chatroom.py` 里加了 3 处。

### 2.4 已出现的漂移迹象【阅读，用意未验证】

- 编辑重发的 `cacl.turn(...)` 只传 `body.whisper_mode`，发送路径传的是 `body.whisper_mode or body.fast_mode`。
- 剧情数值更新（theater stat）和应用监督命令只在发送路径里有，编辑重发和重新生成没有。这可能是有意为之，但代码里看不出来。
- Lumi 单聊会执行玩具命令（`_process_chatroom_commands` L1403 不区分房型），但落库时不附 `_toy_attachments_from_triggered`；群聊会附。单聊也没有 `check_wake_delivery` 和成员版本复核。

这些差异说明副本之间已经开始各自演化。每改一处都要人工记住另外几处，这就是实际的维护成本。

---

## 三、“按业务场景划分”方向的判断

**方向成立，但要再细一层。** 用户提出的模型是“所有居民共享一套私聊逻辑、共享一套群聊逻辑，底层共享基础设施，差异靠能力授权”。对照源码：

1. **群聊已经做到了。** `_reply_resident` 服务岚、Lumi 和新居民；差异由 `resident_runtime.full_access` 决定（`resident_runtime.py:32`），线路由 `_reply_route` 决定，存储由 `memory_store.owner_binding` 决定。这正是“按场景共享、按授权区分”。
2. **私聊和群聊在回合层几乎相同。** `_generate_connor_reply` 与 `_reply_resident` 相同的部分是：准备上下文 → 选线路 → 流式输出 → 剥离并执行标签 → 厨房收尾 → 落库 → TTS → 后续动作。真正不同的只有四点：
   - 派发：私聊固定一人回复；群聊有点名、轮换、AI 互聊。
   - 上下文策略：私聊说明、是否混入群聊和开门聊天；群聊说明、成员名单。
   - 可见性：群聊按成员在场区间过滤。
   - 少量场景专属能力：悄悄话从群聊发往私聊。
   所以“两套业务逻辑”在实现上应该是**两种场景策略共用一个回合核心**，而不是两套引擎。否则会把今天 `_generate_connor_reply` 与 `_reply_resident` 的重复固化下来。
3. **存储载体不必统一。** 岚用 `messages`，其他居民用 `chatroom_messages`，这本身不是问题。问题在业务代码知道“谁住哪张表”。Opus 研究已经给出原则：差异只留在存储绑定里。`memory_store.owner_binding` 和 `residents.persona_source` 是现成的例子。
4. **岚的私聊是这个模型里唯一的大缺口。** 它既是按居民划分的（只服务岚），又在内部复制了三份。要让岚也共享私聊逻辑，前提是先把三份收成一份，再把回合核心抽成与载体无关的形态。这两步都不依赖新居民需求。

**是否值得在当前居民工程里完成：**

| 部分 | 现在完成？ | 理由 |
| --- | --- | --- |
| 群聊统一 | 已完成 | 第二批 |
| 非岚居民的私聊统一（Lumi + 新居民共用 `_reply_resident`） | **是** | 新居民私聊本来就要动这三个派发点，顺手并入 Lumi 的成本小，还少一份副本 |
| 岚私聊三份收成一份 | 否，独立分支 | 收益真实，但与居民无关；`chat.py` 属于巨型文件，要单独做小步提交和金样对照 |
| 岚与房间共享回合核心 | 否，长期目标 | 需要先统一两套标签分发器和工具二次回复，工作量以周计 |
| 统一表或 API | 不做 | 没有对应收益 |

---

## 四、方案比较（交付 2）

### 方案 A（Carbon 原提议）：新增 `resident_1v1`，复用 `_reply_resident` 与 `resident_memory`，岚和 Lumi 不动

- **施工量**：小到中。`resident_scenes.KINDS` 加房型与 `_check_shape`；建房同事务写成员；三个派发点（L4897 / L5207 / L5301）加新分支；`scene_group_context` 按单聊换说明；`_merged_timeline_sources` 给新居民加私聊来源（L1018 的 `elif who == "connor"` 改为按 `DIRECT` 类房型）；`resident_memory._pending/_visible` 放开 `GROUP` 限定；前端 `chatroom.js` 的 22 个 `connor_1v1` 分支要按“单聊房型”判断，并消费 `resident_*` 事件（目前消费数为 0）。
- **回归风险**：对岚为零；对 Lumi 低。
- **重复实现**：不新增引擎，但房间里会**同时存在两条单聊路径**：Lumi 走 `_generate_connor_reply` + `build_connor_1v1_context`，新居民走 `_reply_resident` + `scene_group_context`。
- **长期成本**：通用回复流程仍是 5 处。以后给新居民开放生活功能时，在 `_reply_resident` 里开；但 Lumi 单聊是另一份代码，同一能力要再核一遍。
- **隐患**：新增房型会撞上现有“不是 `connor_1v1` 就当群聊”的写法。单行模式就搜到 18 处，例如 `routes/chatroom.py:1949` 的 `profile_audience='connor' if … == 'connor_1v1' else 'group'`。新居民的私聊会被当成 `'group'` 受众送进双人共享画像，这正是 Carbon B-01 那类泄漏。其余见 `routes/search.py:87`、`chat_branching.py:253/366`、`routes/song_library.py:55`、`persona_evolution.py:542`、`date_theater.py:633/715`。不先处理这些，开放即泄漏。

**A 会不会形成长期并行的多套引擎？** A 本身不新增引擎，但会把现有的三套固化下来：岚的私聊引擎、房间回复核心，以及 Lumi 单聊那份近似副本。需要重复维护的是：回复流程（3+1+1）、标签分发（3+1）、工具二次回复（6 对 7）、上下文拼装、两套消息写入保证、两套前端。将来收敛的难度不会因为 A 变大，前提是新居民私聊严格走 `_reply_resident`、不长出第四份。但 Lumi 那份副本留着，就没有自然的删除时机。

### 方案 A′（推荐）：A + 同一改动把 Lumi 单聊并入 `_reply_resident`

- **在 A 之外多做**：
  - `_reply_resident` 按场景选上下文构造器：完整权限的单聊用 `build_connor_1v1_context`，群聊用 `_group_context`，缩减权限的单聊和群聊都用 `scene_group_context`，只换场景说明。
  - `_generate_connor_reply` 改为几行薄包装，与第二批对 `_reply_aion`/`_reply_connor` 的处理相同。5 个测试文件直接引用它（连同 `build_connor_1v1_context` 共 12 个），保留旧名。
  - 把 Lumi 单聊与群聊的有意差异写成显式的场景参数：单聊不发悄悄话、书房受众取法不同、浏览器上下文取 `private`。玩具附件、唤醒投递复核、成员版本复核这三项要逐项确认是漂移还是有意。
- **施工量**：比 A 多 1~2 个工作日。
- **回归风险**：Lumi 单聊中等偏低。模型输入有金样帧 `d:connor` 逐字保护（`test_resident_context.golden.json` 第 4 帧）；副作用差异需补定向测试。
- **重复实现**：房间侧回复核心从 2 份降到 1 份。通用回复流程从 5 处降到 4 处，岚的三份是剩下的主要来源。
- **扩展成本**：给任一非岚居民开放一项生活功能，只改 `resident_runtime` 的准入和该功能处理器的身份参数，只有一处。

### 方案 B：新居民直接进岚的私聊体系

- **施工量**：大。`conversations` 要加居民列（表结构变更，属先问清单）；三份副本、78 处 `"aion"` 字面量要参数化；私聊流水线要能把记忆写进 `chatroom_memories scope=<id>`（岚写的是主库）；`_merged_timeline_sources`、`native_working_memory._key`、热会话键都假设私聊就是岚；约 30 种标签要在三份副本里各加一遍能力门控；`chat.js` 要能识别居民。另有 65 个文件读写 `messages`/`conversations`，含 Android 离线、归巢、QQ/微信桥接。
- **回归风险**：高，而且落在最常用的岚私聊上。
- **好处**：新居民能用岚那套更丰富的私聊页。但当前产品只要求独立私聊和记忆，用不上这些。
- **结论**：不推荐。它把新居民塞进重复最严重的地方，放大了三份副本的成本。

### 方案 C：现在就提取公共聊天核心，让岚和房间共享

- **施工量**：先把 `chat.py` 三份收成一份（约 2,100 行编排代码），再抽出与载体无关的回合核心，再统一两套标签分发（`chat.py` 内联 vs `_process_chatroom_commands` 538 行）和 6 对 7 的工具二次回复。估计 3~6 周。
- **回归风险**：高。涉及四个巨型文件，正好碰上“巨型文件不做一次性重写”的红线，只能拆成很多小步。
- **长期成本**：最低，通用改动降到 1~2 处。
- **结论**：作为长期目标是对的，作为第三批的前置条件不合适。第一步（三份收一份）可以单独立项，见第六节。

### 方案比较总表

| | 施工量 | 岚回归风险 | Lumi 回归风险 | 房间回复核心份数 | 通用回复流程改动点 | 开放一项生活功能 | 未来收敛难度 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A | 小~中 | 无 | 低 | 2 | 5 | 新居民 1 处，Lumi 单聊另核 | 不变，但 Lumi 副本没有删除时机 |
| **A′** | **小~中（比 A 多 1~2 天）** | **无** | **中偏低（有金样保护）** | **1** | **4** | **1 处** | **降低** |
| B | 大（2~4 周） | 高 | 无 | 2 | 5（新居民进入私聊三份副本） | 私聊三份各 1 处 | 变难 |
| C | 很大（3~6 周） | 高 | 中 | 1 | 1~2 | 1 处 | 一次性解决 |

---

## 五、推荐方案与理由（交付 3）

**推荐 A′，把方向定为“一个回合核心 + 场景策略 + 能力授权 + 载体适配”，分两条线推进。**

1. **本次（第三批）**：新居民私聊走房间单聊，由 `_reply_resident` 驱动；同一改动把 Lumi 单聊并进来；先把单聊房型判断收成一个函数。岚的私聊不动。
2. **独立分支（不进第三批）**：在 `chat.py` 内把三份私聊流水线收成一份，由现有三帧私聊金样逐字保护。
3. **长期**：有了单份私聊流水线之后，再评估岚与房间是否共享回合核心。触发条件写在第七节。

理由：

- 它满足“功能权限不同，不应导致聊天核心分裂”。新居民和 Lumi 在同一个回合核心里，只是授权不同。
- 它没有为未来需求建框架。能力授权暂时仍用现有的 `full_access` 二元判断，等第一项生活功能真的向新居民开放时再细化。
- 它把重复往下降，而不是只做到“不再增加”。Lumi 那份副本有了明确的删除时机，就是这次。
- 它不碰岚的主用路径、`messages` 表和私聊同步保证，避开风险最集中的地方。
- 它对未来收敛没有锁死：岚私聊收成一份以后，要对接的是一个已经服务所有其他居民和场景的回合核心，而不是两三套。

---

## 六、现在做什么，什么可以延期（交付 4）

### 值得现在完成（第三批内）

1. **单聊房型判断收成一个函数**，例如 `scenes.is_direct(room_type)`，覆盖 `connor_1v1` 与新房型。把 18 处“非单聊即群聊”的写法里会被新房型走到的改掉，至少包括 `routes/chatroom.py:1949`（受众）、`routes/search.py:87`、`chat_branching.py`、`persona_evolution.py`、`routes/song_library.py`。其余改为遇到未知房型就拒绝。这一项是隐私前提，与 Carbon B-01 同级。
2. **Lumi 单聊并入 `_reply_resident`**，`_generate_connor_reply` 保留为薄包装。逐项核对 2.4 节列出的三处差异，有意的写成场景参数，漂移的修掉。
3. **新居民私聊**按 A 的后端清单接入。另外，`_merged_timeline_sources` 的私聊来源改为“岚读 `messages`，其他居民按单聊房型读房间”，不再写 `elif who == "connor"`。
4. **前端只在 `chatroom.js` 的单聊界面上做通用化**：用成员投影取名字和头像，消费 `resident_*` 事件，把 `connor_1v1` 判断换成单聊判断。不新开页面，不动 `chat.js`。
5. **一条防漂移守卫**（见第七节第 1 条），成本很低。

### 可以安全延期

| 事项 | 为什么能等 | 什么时候必须做 |
| --- | --- | --- |
| `chat.py` 三份私聊收成一份 | 不影响新居民；靠守卫防止继续漂移 | 下一次要改私聊回复流程时先做，或守卫报出非白名单差异时 |
| 房间消息写入改为与同步事件同一事务 | Lumi 和群聊一直这样运行，未见丢失报告【推断】 | 安卓端开始依赖房间消息补读，或出现补读丢消息 |
| 两套标签分发器、两套工具二次回复合并 | 处理器本体已共享，重复的是登记与胶水 | 岚私聊收成一份之后，再评估是否共享回合核心 |
| Lumi 与新居民记忆整理合并（`digest_chatroom` vs `resident_memory.digest`） | 新居民当前只需显式记下与批次整理 | 给新居民开放背景浮现或时间意图召回时；先修 Carbon M-02 |
| 细粒度能力授权（按居民按功能） | 当前只有“完整/缩减”两档需求 | 第一项生活功能向某位新居民开放时，把 `full_access` 换成按功能查询，只在 `resident_runtime` 一处实现 |
| `chat.js` 与 `chatroom.js` 合并 | 新居民不用岚的页面 | 不设期限；只在同类功能再次两边各写一遍时，顺手抽进共享脚本 |
| 统一 `messages` 与 `chatroom_messages`，或私聊与房间 API | 没有对应收益 | 不做，除非出现 Opus 研究列出的物理合并触发条件 |

---

## 七、怎样避免过渡方案变成永久技术债（交付 5）

1. **私聊三份副本加防漂移守卫。** 在 `scripts/guard-check.py` 里用 AST 比较三份 `_bg_generate` 调用的处理器集合（`process_*`、`handle_*`、`finish_*`、`cacl.*` 等）。不一致就报错；有意的差异（剧情数值、应用监督）登记白名单并注明原因。守卫不要求合并，只让新差异必须显式登记。
2. **房间回复核心只允许一个。** 守卫规定 `routes/chatroom.py` 里只有 `_reply_resident` 能调用 `_consume_chatroom_realtime_stream` 或 `route.stream`，工具二次回复函数登记白名单。这样就不会再长出 `_generate_resident_1v1_reply` 一类的第四份。
3. **`connor_1v1` 字面量只减不增。** 当前非测试文件里有 43 个含这个字面量。把它记入 `guard-baseline.json` 欠账，新代码一律用单聊判断函数。
4. **薄包装写明删除条件。** `_generate_connor_reply`、`_reply_aion`、`_reply_connor` 的包装注释里写清楚：引用它们的测试迁完之后删除，并在 `docs/optimization-backlog.md` 登记一条带触发条件的待办（需用户同意后再改文档）。
5. **收敛进度用数字衡量。** 三个可以机械统计的指标：房间回复核心份数（目标 1）、私聊流水线份数（目标 1）、通用回复流程改动点（今天 5，A′ 之后 4，私聊收成一份之后 2）。每批收尾报告里写一次。
6. **能力授权只有一个出口。** 新居民能用什么，只由 `resident_runtime` 决定。回合核心里不允许新增 `actor in LEGACY_IDS` 一类的判断。现有两处（`scene_notes`、`codex_workspace`）作为存量登记。

---

## 八、证据与局限

- **实际做了什么**：在 `f67ec01` 上只读运行 Python AST/difflib 统计脚本，统计函数规模、副本相似度、调用点归属和两路由文件的共同导入；统计前端两主脚本的同名函数与逐字重复行；用 `git log -S` 查了 4 个跨通道功能的首次提交。没有跑任何测试，没有调用模型，没有读写 `data/`。
- **没有验证的部分**：
  - 2.4 节的差异是漂移还是有意，没有运行验证；
  - 房间消息“先提交后登记同步事件”在实际运行中是否丢过事件；
  - A′ 的工作日估计是基于阅读的推断；
  - 18 处房型分支只用单行正则搜索，多行写法可能还有遗漏，施工时应以单聊判断函数替换后的测试为准。
- **复用而未重复的内容**：岚私聊完整调用链见 Opus `raw/findings-S3.md` §1.1（行号是旧版，函数和结构仍然成立）；第二批缺陷 B-01、B-02、M-01~M-03 见 Carbon 复审，本报告的推荐以先修这些缺陷为前提。
