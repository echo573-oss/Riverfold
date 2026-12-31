# Riverfold（小家 / 历史名 AionsHome）运行约定与架构边界说明

> 本文承接 [AGENTS.md](../AGENTS.md) 中分流出的详细运行背景与架构细节。工程硬红线、先问清单、测试与提交流程以根目录 `AGENTS.md` 为准。

---

## 按需开关与启停隔离

- **自主醒来监控与上下文开关**：`autonomy_actor_configs.monitor_enabled`（默认 1）与 `device_context_enabled`（默认 1）走 `PUT /api/idle-autonomy/{actor}/config`。此路径**不查 `cam_check` 能力开关**；关掉 `monitor_enabled` 时不得再插入监控卡片，且**严禁广播 `monitor_alert`**（否则会触发假提醒和响铃）。桌面截图另受 `cam_config.json` 的 `capture_desktop_when_screen_off`（默认 0，依赖 `pc_display_tracker.should_capture_screen()`）控制。
- **QQ 与 SIWC 按需启动**：`settings.json` 的 `qq_social_autostart` 与 `siwc_autostart`（默认均 1）；关闭 `qq_social_autostart` 不影响在页面手动点击连接，`restart-home-qq.ps1` 不再碰 QQ 端口（18788/8788）。

## 上下文通道、CLI 线路与会话缓存

- **统一上下文三通道（`context_blocks.py`）**：分指令（system）、状态（`CTX_RUNTIME` 等 user + 状态标注）、资料（`CTX_MEMORY` / `CTX_EXTERNAL` 等 user + 资料标注）。新增或接入线路一律复用 `context_blocks.py` 与 `build_persona_prefix()`，禁止再拼 `"user(配置)+assistant(收到)"` 伪对话。娱乐室直连界面需用 `routes/playground._sanitize_messages()` 剥掉 `_ctx` / `_timeline_sender` 等内部键。
- **【铁律】`CTX_TRANSCRIPT` 只属唯一一条读法说明**：具体历史消息**绝对不要**设 `_ctx=CTX_TRANSCRIPT`，否则 `_build_cli_prompt()` 只留最后一条 `transcript_note` 并丢掉整段对话历史！历史消息说话人只写 `_timeline_sender`。读法说明必须紧跟对话段第一块（`render_transcript_note()`），不能退回指令区。
- **`_timeline_sender` 口径**：真人固定 `"user"`，AI 侧 `"assistant"` / `"aion"` / `"connor"` 并存，读取方统一用 `== "user"` 判真人；`context_blocks._normalize_timeline_sender()` 已将 `"assistant"` 归一化为 `"aion"`，保证指纹一致。
- **CLI 热会话隔离（`ai_providers._should_use_persistent_cli_session()`）**：只让带 `_conv_id` / `_room_log` / `_room_id` 的主聊天复用 CLI 持久化进程与慢变去重（`session_context_dedup`）；自主醒来（`_ephemeral_session: True`）、匿名后台与带 `_parent_log_id` 的工具二次回复走一次性干净进程，避免通过 `instructions_changed` / `overlap_miss` 顶掉主聊天缓存。纯标签轮次后的新落库二次回复在热会话续写时会完整保留进增量。
- **主私聊 vs 聊天室关键差异与坑**：
  - CLI 单次 stdin 注入需连续同角色合并；AGY 图片提示必须像自然对话，不能用 `[图片附件]` 机械前缀否则必触发冗余思考，且 Windows 路径须转正斜杠；AGY 的 agent 禁用了真实工具，仅能用文本协议指令；Gemini 安全过滤报错会进上下文占篇幅，Codex 无此环；
  - `with_current_device_context(..., existing_context=state)` 调用时必须传入已有通道去重，否则聊天室会注入两遍设备状态；
  - `routes/chatroom.py::_resolve_connor_model()` 顺序为：请求参数 → `chatroom_config.json::connor_model` → 首个 `codex_cli` 模型（共用 `config.MODELS` 池）；
  - `agy.exe` 推理不走 `HTTP(S)_PROXY`，遇到地区不支持需开 Clash Verge **TUN（服务模式）**；进程内所有 AGY 调用共用 `_requests` 串行队列（支持前台高优先级插队），心树一次跑满 Opus 多轮期间聊天室 Lumi 仍需等当前轮收尾。

## 记忆、日记与压缩链路

- **双 digest 锚点**：主私聊在 `data/digest_anchor.json`（JSON 非原子写，读取失败若返回 `0.0` 会导致全量 messages 重总结；备份必须与 `chat.db` 成对），聊天室在 `chatroom_digest_anchors` 表。
- **记忆四写入路径与覆盖去重**：自动 digest（私聊 `main._auto_digest_loop` / 聊天室 `chatroom._connor_1v1_auto_digest_loop` 门槛 ≥40 条）、手动总结（`manual_digest` 无门槛 vs `digest_chatroom` 硬编码 ≥40）、显式 `[MEMORY:...]`（`memory_write_policy.py` 分类）。跨通道防重用 `memory_coverage.py` 按来源消息 ID 整轮登记与过滤（不要用向量相似度判重，实测不可分）；`homecoming_summary_coverage` 表仅在归巢回传后才创建，此前 fail-open。
- **日历三级压缩与 Seeky 封存**：使用 `memory_compression.py`（stage0→日→周→月，旧原料标 `archive_state='cold'` 保留溯源）。**Seeky「记忆整理」（`static/seeky.html` 禁用按钮及 `routes/seeky.py` 旧逻辑）口径不匹配且会硬删数据，继续保持封存不动**。
- **记忆治理模块化拆分、过期替代与离线标尺**：记忆检索核已从 `memory.py` 渐进拆分出 `memory_vectors.py`（模型指纹、基于 SQLite 触发器代际的向量矩阵缓存、缺失待补表与有界补算）、`memory_ranking.py`（RRF 融合、超时词法降级、时间意图加权、FTS 寒暄防噪与去重）及 `memory_fts.py`（零依赖 CJK bigram FTS5 与分块后台预热）；长期记忆替代关系（`superseded_by`）直接复用 `archive_state='cold'`，命中已替代冷记忆时由 `active_memory_search.py` 沿替代链标注「已过期旧事实」并附最新替代事实；零 LLM 离线评测标尺见 `aion-chat/eval_memory_ruler.py`，综合回归见 `aion-chat/test_memory_governance.py`。
- **共同叙事书页（`narrative/`）**：《河》（岚）与《记忆星云》（Lumi）共用存储、续写、目录与闲时翻看实现，按 `narrative/works.py` 分表（`river_*` / `nebula_*`）并各自绑定居民、素材范围、记忆库、模型线路与进度；书稿只存 `chat.db`，星空由书稿实时换算，不双写。续写进度只走过连续评估完的原文，模型失败、输出无效或任一素材来源读失败都不推进。用法与切换记录见 `aion-chat/docs/narrative-books.md`。
- **生活日记（`life_diary.py` / `life_diary_format.py`）**：能力开关 `life_diary` 默认关，写入 `D:\obvault\DiaryInbox\YYYY-MM\YYYY-MM-DD.md`。定位与 `post_sentinel` 互补，**禁止合并**；写文件只改允许的 frontmatter 白名单，其余章节和手写内容原样保留并原子替换；测试严禁碰真实 `D:\obvault`（用 `AIONSHOME_LIFE_DIARY_ROOT` 指向临时目录）。

## 安全限制、前端共享契约与独立功能

- **本机 HTTP 校验（`local_http.py::require_local_request`）**：浏览器接管、MCP 审批、表单保险库、playground 工具执行、系统日志长期归档等接口只允许本机回环请求；写操作强校验 `Origin == scheme://Host` 且拒绝缺 Origin 的 POST 与 `cross-site` / `same-site`（不信任 `X-Forwarded-For`）。用 `TestClient` 测试须设 `base_url='http://localhost:8080', client=('127.0.0.1', 50000)` 并带 `Origin`。
- **前端共有契约**：私聊与聊天室共用 `chatroom-markdown.js::splitUserBubbleParts()`（单换行也拆段），改动时须同时跑 `test_private_chat_markdown_messages.js`、`test_chatroom_markdown_messages.js`、`test_inner_monologue_bracket_fallback.js`；系统日志收起/复制按钮类分开绑定；一次跳转参数通过 `consumeLaunchQueryParams()` 消费后立即清地址栏；`test_system_logs.js` 直接用源码字符边界切 `vm` 沙盒跑测试（私聊 `// ── 系统日志 ──`..`// ── 星标消息 ──`，聊天室 `function crHandleDebug(`..`async function fetchChatroomModels()`），扩展日志代码不能越界依赖未注入全局变量。
- **共读室与棋盘室**：`spicy_board` 通过外部 sidecar 运行（不 vendor）；`/reading` 现为共读室入口，本机局域网/公网地址只放在 `data/coread_door.json` 或环境变量，**严禁写进仓库**；两模块均按「路由装好才向 `asset_manifest` 登记资源（`enable_*_assets()`）」接入。
- **心树 `hearttree`（`/hearttree` & `/api/hearttree`）**：前端复用重写后的 `static/seeky.*`，数据使用三张独立表（`hearttree_threads`、`hearttree_messages`、`hearttree_configs`，与 `memories` 彻底隔离）。HTTP 读/聊接口服务端写死 `owner='user'`，岚/Lumi 仅由服务端内部 `hearttree_visit()` 写入；入口「上次摘要卡」与「未完结清单」（`unfinished_threads(..., exclude_thread_id=...)`）各自独立且常驻 `previous_thread` 回上一棵树。知主动出口是「选中预填、本人改写后永远新建另存」（`private_note`→`private`/`diary`/`locked`，知非 private 笔记须显式传 `readers`，缺暗号 422）；AI 自主每次最多 20 轮、自挑 0–3 篇房间笔记后自己转写注入（不含暗号页），收尾可返回 `takeaway` 数组支持多出口（含 `private_chat`、`locked` 缺暗号兜底退回私人页），自改调子提示词受 `prompt_updated_at` 3 天冷却与局部合并约束，回归见 `test_hearttree.py`。
