# AionsHome 长期优化待办清单

记录排查过但属于中长期架构演进、或依赖特定前置条件（例如先换完壁纸、先积累满 90 天数据）再动手的优化项目，避免在 [AGENTS.md](../AGENTS.md) 里混入需求池占用工程规则篇幅。除非用户明确点名开工，编码 Agent 不要顺手执行本清单里的项目。

---

## 已关闭事项与复查条件（2026-12-03）

接续优化时先查本节；没有触发复查条件，就沿用已有证据，只查这次的新问题。按流程运行发布门禁不算重做审计。表中区分代码已落地、已亲测和实测来源待补；找不到报告时补出处，不为补档重跑，也不把旧结果当作当前状态。

| 事项 | 已有结论与证据 | 何时复查 |
| --- | --- | --- |
| 备份恢复与聊天室附件 | 12 月 1 日在临时目录从本地备份恢复，主库、摘要锚点和两个月度日志分片验过；当时发现 37 个聊天室附件没进包，随后只读确认原件都在。`9230ca9` 修复打包、还原路径与缺失统计，15 项定向测试通过。2026-12-23 数据备份与恢复安全专项收口（见 [验收回执](../reviews/2026-12-23-backup-restore-safety.md)）：将 `album/album.sqlite3`、`repair-room/repair.sqlite3`（WAL）、`theater_system_logs.db`、`taobao.sqlite3`（历史数据留存）及 `visitor-lounge.sqlite3` 纳入 `EXTRA_DBS` 在线快照并禁止目录裸拷重复入包；补齐小剧场词库/预设/导演便签/玩家马甲/RP 设置/头像及保留附件目录，显式排除凭据/密钥/OAuth/DPAPI；统一 `restore_backup.py` 与 `backup_service.py` 清单，补齐 WAL 安全 `pre-restore-*` 备份、残留 `-wal/-shm/-journal` 清理、重复成员拦截与辅助库恢复后只读完整性校验（均在隔离临时目录双向验证）。合流前独立复审另行修复：撤出含小红书登录 cookie 的 `xhs_lite_config.json`；媒体超预算/读取失败与可选库快照失败写入 manifest `incomplete_reasons` 并把自动备份记为“部分完成”；恢复改为覆盖前校验包内库、两阶段原子替换（坏包或复制失败时目标不动）；带会客室库的正式恢复要求会客室已停；旧包缺的受管项明确列出“保持原样”。首份正式新包与真实 NAS 上传/恢复实测仍需上线后按需核对，不拿测试样本代替线上证据。 | 备份范围、附件存放位置或恢复脚本变了，或新包报缺失。只复查受影响的一段。 |
| 主站访问边界 | 用户确认核对已收尾；代码入口见 [home_authorization.py](../aion-chat/home_authorization.py)，配对表单修复见 `686cb55`。各入口实测矩阵出处待补；不从代码推断本机、家庭局域网、Tailscale 或 Cloudflare 的实际配置。 | 防火墙、组网、隧道、配对或鉴权规则变了，或用户报告异常访问。只查变化的入口。 |
| WebDAV 备份传输 | `925fc44` 已移除不安全回退；代码与回归在 [backup_service.py](../aion-chat/backup_service.py)、[test_backup_service.py](../aion-chat/test_backup_service.py)。真实配置下的上传、取回实测出处待补，不能用本地备份成功代替。 | NAS 端点、证书、代理或凭据变了，或远端备份报错。按需先用非敏感样包核对。 |
| 发布与回滚 | `f2ac95b` 增加运行版本核对；[发布、回退与恢复](release-and-rollback.md) 是现行操作入口，区分代码回退和数据恢复。源码和操作流程已落地；旧库升版、线上数据恢复不在已验范围。 | 启停方式、预览隔离、版本识别或 schema 边界变化；正常发版只按既有流程核对，不另开审计。 |
| 快测分层与本地发布门禁 | `3b3befa` 加入快、慢、浏览器分流；`88ef77f` 收口后一次 `-Profile fast` 实测 **712 通过、0 失败、0 跳过**。`f2ac95b` 加入 [本地发布门禁](../scripts/release-check.py)。历史通过仅适用于当时的检出和环境；不等于全量、Playwright 或真机回归已经通过。 | 日常按改动范围跑定向测试；发布按现行文档跑门禁。只有框架、分组、依赖或运行环境变动，或结果漂移，才回查相应部分。 |
| 聊天与语音体检 | 用户确认首响、首播体检已做完。私聊正文和 Android 首播计时见 `a7dc96b`，Kiro 会话就绪与首段正文拆分见 `07ca2fb`。实测样本和瓶颈结论出处待补，不把加了计时点当成速度改善的证据。 | 常用模型、设备或语音链路变化，或同一种卡顿再次出现。复用已有计时，只量受影响的路径。 |

---

## 待规划 / 长期优化项目

### 1. 图片 / 壁纸 / 静态资源加载体系（等你换完背景后开工）
- **现状**：`public/` 约 85.8 MB、`aion-chat/static/` 约 10.0 MB，PC 与 Android WebView 均需拉取。
- **规划方向**：
  - 优先做成随上传/换图自动生效的机制（例如后台或上传时自动生成缩略图 / WebP 版本，列表与背景先用轻量版、原图按需加载），避免每次手动换图都要重复压一遍。
  - 先用真机/本地实测 Android 端冷启动与二次打开各自实际下载了哪些资源，再决定是否要调整资源打包或服务端缓存边界（改动前禁止直接破坏现有的 `/static/*` 与 `test_asset_manifest.py` 校验机制）。
- **关联位置**：[aion-chat/static/](../aion-chat/static/)、[aion-chat/asset_manifest.py](../aion-chat/asset_manifest.py)、[aion-chat/test_asset_manifest.py](../aion-chat/test_asset_manifest.py)、[public/](../public/)。

### 2. 长会话前端“虚拟列表 / DOM 回收”
- **现状**：私聊流式吐字已有逐帧合批，但单一会话往上翻加载上百上千条历史消息（含图片、Markdown 拆段气泡、语音与卡片）后，页面 DOM 节点持续累积，手机 WebView 滚动与重绘仍会逐渐变沉。
- **规划方向**：给私聊与聊天室列表引入可视区外消息折叠 / 轻量虚拟滚动回收，保持千条级会话的滚动与切换轻快。
- **关联位置**：[aion-chat/static/chat.js](../aion-chat/static/chat.js)、[aion-chat/static/chatroom.js](../aion-chat/static/chatroom.js)。

### 3. SQLite 并发模式评估（WAL）与状态锚点收拢
- **现状**：[aion-chat/db_connection.py](../aion-chat/db_connection.py) 当前保持 `journal_mode=delete`（靠 15 秒 `busy_timeout` 排队写入），同时 [aion-chat/main.py](../aion-chat/main.py) 常驻 10+ 后台循环；主私聊总结锚点仍在独立 JSON 文件 `digest_anchor.json`（非原子写与备份成对约束见 [aion-chat/backup_service.py](../aion-chat/backup_service.py)）。
- **前置门禁**：切 WAL 前必须在 `chat.db` 副本上完成并发读写压力测试、在线 `Connection.backup()` 快照校验与进程强杀恢复验证；未充分验证前禁止直接改生产日志模式。同时评估把主私聊锚点迁入 SQLite 事务、逐步由 [aion-chat/database.py](../aion-chat/database.py) 的 `SCHEMA_VERSION` 管理表迁移。

### 4. AGY CLI 前后台物理隔离（真正并发）
- **现状**：[aion-chat/antigravity_cli.py](../aion-chat/antigravity_cli.py) 已支持前台聊天高优先级插队，但服务进程内仍通过 `_requests` 保持单路串行；若自主行动进心树跑 Opus（最多可达 20 轮），当前正在执行的那一轮完成前，聊天室 Lumi 仍需要等待。
- **规划方向**：若后续实际使用中频繁感到被心树或后台任务拖慢，再评估拆出独立的后台 AGY 工作区与进程池，从根本上消除前后台相互等待。

### 5. 核心大文件渐进式拆分与旧备份清理
- **现状**：前端 [chatroom.js](../aion-chat/static/chatroom.js)（约 357 KB）、[chat.js](../aion-chat/static/chat.js)（约 302 KB），后端 [routes/chatroom.py](../aion-chat/routes/chatroom.py)（约 241 KB）、[routes/chat.py](../aion-chat/routes/chat.py)（约 235 KB），以及 [window_toc.py](../aion-chat/window_toc.py)、[autonomy.py](../aion-chat/autonomy.py)、[ai_providers.py](../aion-chat/ai_providers.py)、[memory.py](../aion-chat/memory.py) 均在 100 KB 以上；同时仓库中仍残留 `aion-chat/_ondemand_tts_backup/` 旧版本备份。
- **规划方向**：不一次推倒重来，按清晰边界渐进拆分（例如抽离私聊/聊天室共用的流式渲染、SSE 消费者与系统日志渲染逻辑，注意兼顾测试切片边界），并确认无引用后清理 `_ondemand_tts_backup/`。

### 6. 更广的耗时观测（按需，不重开首响和首播体检）
- **现状**：首响、首播这轮体检已归档，见上节。系统日志已有 CLI 会话复用率、缓存命中和工具耗时。
- **规划方向**：只有遇到现有字段解释不了的持续卡顿，再按故障补上必要的排队、后台任务或召回耗时；不为补齐指标先做大面板。
- **关联位置**：[aion-chat/reply_timing.py](../aion-chat/reply_timing.py)、[aion-chat/system_logs.py](../aion-chat/system_logs.py)。

### 8. 长期记忆周 / 月压缩实战调优（数据满 90 天后）
- **现状**：[aion-chat/memory_compression.py](../aion-chat/memory_compression.py) 的日历三级阶梯已上线运行，日记忆压缩已开始累积产物，但最早数据尚未跨过 90 天 / 365 天门槛，周压缩与月压缩尚未进入实战验证期。
- **规划方向**：待首批周压缩（90 天）实际触发并产出后，抽查压缩质量与后续向量召回准确度，再微调提示词、重要性衰减与冷热分层权重。

### 9. 主题记忆整理、个人思想发展史与 Obsidian 笔记接入
- **定稿设计**：已完成与 Codex 双盲对审后的完整蓝图（共享适配底座 `memory_store.py` + 5 张独立共享新表 + 日历压缩顺手分流留锚点 + 历史旧卡只读回溯 + 个人思想脉络与自然召回），详见 [memory-topics-and-thought-graph-design.md](memory-topics-and-thought-graph-design.md)。
- **Obsidian 后续待办**：第一阶段暂不接 Obsidian 笔记同步，待小家内主题与思想脉络跑稳后再按 [obsidian-thought-graph-backlog.md](obsidian-thought-graph-backlog.md) 分两期接入（手选段落导出/导入 → 白名单只读增量索引 + 可选收件箱导出），绝不改写已有手写笔记。

### 10. 居民通用化第二批收尾与第三批前置清单
- **第二批现状（已合入 `main`：`42a522c`；部署状态以运行版本为准）**：2A 成员表、最低读者闸门与兼容演练；2B 居民登记文件、线路、扩员房准入与点名轮换；2C 覆盖编码已收口到 `memory_store`（删除 `residents.COVERAGE`），新居民显式记下与来源批次整理、带进房间前的来源核对。撤权与非成员写入由库内触发器拦截，补足 `room_write` 静态守卫只比行号的局限。复审问题与第三批前提核查的修复见 [复审修复报告与 B0 交接](../reviews/2026-12-21-residents-phase2-fix-report.md)。
- **居民开放进度与遗留事项**：
  - 设置页可登记居民、配置线路并入住；聊天室支持“+ 私聊”和自由组局。
  - 扩员房里原两人与新居民按同一套准入（`resident_runtime.require_companion_route`）走接口线路或已隔离的 Codex / AGY ACP / Kiro ACP 陪伴线路，隐藏旧 AGY CLI、废弃与未知线路显式失败（见 [陪伴线路准入复审台账](../reviews/2026-12-24-companion-route-review.md)）：仍需要给房间指定线路的入口与默认值。
  - 归巢 v2 遇到成员偏离或新居民记忆仍整包拒绝，按月归档拒绝非默认名单；不再作为入住前提。
  - 原两人无精确来源的记忆写口补来源：否则有人缺席过之后，这类记忆不再带进另一人在场的房间。
  - 新居民单聊：B6 已按 A+C 路线完成复审并合流（复用房间回复核与 Lumi 单聊页面，见 [B6 交付说明](../reviews/2026-12-23-chat-b6-resident-direct.md)）；默认允许入住，部署端可设 `AIONSHOME_RESIDENT_ADMISSION=0` 暂停入住。记忆管理及 Android 离线/悬浮适配仍待完善。
  - 扩员群聊的两处旁路（已随 B6 复审独立修复并补齐反例测试）：哨兵群聊读取与最后发言时间（`camera.py`）和未来信群聊原文展开（`future_letters/aionshome_adapter.py`）已改为按 `resident_scenes.history_filter` 核对读者在场。
  - 退群再重进的本房历史：现按读者规则，Lumi 缺席期间主人对岚说的话，Lumi 重进后读不到，但岚在该房的时间线、召回与目录里仍保留，可能在 Lumi 在场时提及；开放退群、重进入口前与产品确认是否维持。
  - 主动醒来正文附带的拍一拍、作品、委派提示走各自写口，只核成员身份；开放成员变更时与正文写入一起在写事务里核对。
  - 新居民的定时整理、记忆管理视图（列表、改删、溯源）尚未提供，目前只能用房间“整理”接口触发整理（新居民单聊页面收起了记忆库入口）。界面成员投影已随 B6 提供（`/api/chatroom/rooms` 的 `members`）。
  - **居民基础能力继承审计与已确认产品裁决（2026-12-26，不再重复询问，完整矩阵见 [居民基础能力继承审计报告](../reviews/2026-12-26-resident-capability-inheritance-audit.md)）**：
    - **长期产品原则**：所有居民拥有同等成熟的基础聊天能力，私人记忆、职业能力及关系专属功能保持各自边界。
    - **五项已确认裁决**：① 世界书：未来建立独立公开基础档案，原有私密世界书不自动共享；② TTS：所有居民均应支持语音输出与独立音色，后续独立立项（注意 `residents.json` 白名单回退边界）；③ 联网搜索与网页阅读：所有居民默认可用，复用现有全局能力开关、不新增居民级授权，有外部副作用的工具保留独立权限边界；④ 主动记忆反馈：复用现有小灯泡式记忆提示；⑤ Android 离线缓存与悬浮窗：暂缓，待居民基础能力稳定后统一适配。
    - **近期分批衔接**：第一小批（A 扩员及纯新居民群聊权限/设置/`manual` 模式/统一状态同步/扩员即停环境侦听与推理强度回归守卫；B 恢复岚和 Lumi 在非匿名扩员群聊中的安全记忆召回）已完成复审并合流 `main`（`bf46b1a`，含施工提交 `9ef3d78`、`82787f9`、`8b5be06`、`65e6cea`）；后续批次分步推进上下文与长文档追读（`_chatroom_document_read` 依赖 `_build_chatroom_followup_messages`，不得简单解除 `full_access` 限制）、显式记忆（优先复用 `memory_store.insert_actor_memory`）、自动整理、记忆库泛化与通用只读工具开放。
    - **第二小批 C**：AI 回复原位编辑、新居民单聊窗口换线与手动整理、聊天室长文本四项已合入 `main`（`1c3b507`；新居民单聊滚动压缩与章节目录 S1.5 另见 `35346e7`），部署状态以运行版本为准。正式施工口径、长期验收清单与证据见[审计报告 §九](../reviews/2026-12-26-resident-capability-inheritance-audit.md#九第二小批-c施工裁决与长期验收基线)。
- **非阻断跟进项**：
  - **全屋搜索按居民筛选**：新居民私聊已能从「全部」搜到，但 `routes/search.py` 的 `VALID_SEARCH_SOURCES` 尚无新居民筛选；后续在现有筛选上补齐，不改房间可见性。
  - **前端两槽转账校验（第三批替换）**：[chatroom.js](../aion-chat/static/chatroom.js) 的 `crTransferProblem` 暂复刻了两槽收款人规则（后端已独立核验），第三批改造通用居民界面时替换。
  - **测试超时孙进程硬隔离（R3 后续按需）**：`test-runner-python.py` 单用例超时当前用 `psutil` 尽力终止派生子进程，`release-check.py` 与 `cli_delegate.py` 超时已改为 `taskkill /PID ... /T /F` 清理进程树；如后续仍遇到 Node / Playwright / Gradle 孙进程残留，再评估引入 Windows Job Object 硬隔离。

### 11. 聊天回复核心与房间同步收敛（B1 / B2 / B3 遗留与架构路线裁决）
- **已完成交付**：B3（房间消息写入与补读事件同事务，修复 K1～K3）、B1（岚私聊三入口收敛为单一回复核心，修复 K5/K7/K8/K11 并落地 P1 空回复按失败处理）与 B2（Lumi 单聊并入房间回复核 `_reply_resident`，修复 K4/K12，新增 `test_room_direct_reply.py` 及单一回复核守护）均已独立复审并合流进 `main`，通用回复流程改动点已收敛为 2 处（`routes/chat.py::_run_private_reply` 与 `routes/chatroom.py::_reply_resident`）。
- **架构路线裁决登记（2026-12-23，后续 Agent 必须遵守，避免沿旧计划无必要重构）**：
  - **B4、B5 正式冻结**：B1/B2 已将回复编排收口为双核（岚私聊核与房间回复核），主要标签处理器本体已经共享；继续推进 B4（抽出载体无关统一核心）与 B5（全量统一标签分发与二次回复，预估 30～48 人日）投入高、风险集中在最高频的岚私聊且边际收益显著低于 B1/B2。**正式冻结 B4 与 B5**，维持当前双核并按需局部共享；后续 Agent 不得沿旧 B4/B5 计划自行开工重构。
  - **B7 按收益拆分原则**：不将 B7 作为整包大重构或机械清零历史欠账工程推进，改为**按实际收益与触发条件拆分为独立小批**——仅当具体子项（例如线路与能力解耦、高收益去身份化改造或已验证的运行痛点）具备明确业务价值且收益高于改动风险时单独评估立项；低收益的存量欠账清理与纯形式统一不主动开工。
  - **B6 边界维持独立**：新居民单聊（B6）按独立专题另行评估与立项，不在数据安全或基础设施小修批次中顺手介入。
  - **原挂靠 B4/B5 的顺手项改按 B7 小批评估**：[maintenance-exemptions.md](maintenance-exemptions.md) `F-32` 写的“`chat.py` 场外求助钩子待 B4/B5 重构私聊分发时顺手摘除”已随冻结失去触发条件，改为有低成本清理机会或 B7 小批时摘除（豁免清单原文待用户确认后同步）；B2 回执所列“Codex 工作区能力按身份判断，留给 B4 或 B7”只留 B7 线路与能力解耦一条路径（见下文 B2 跟进项）。
- **产品规则与策略待办（已确认不扩大本轮范围）**：
  - **P4（岚私聊重新生成不下发应用监督指令）**：当前保持现状（[routes/chat.py](../aion-chat/routes/chat.py) `issue_app_supervision=False`，指令文字照常清洗、日志记跳过），后续如需支持安全重试需先定义幂等规则。
  - **重发 / 重新生成时的有副作用动作重复执行策略（O1 延伸）**：当前除私聊重新生成的应用监督外，编辑重发与重新生成仍会重新执行新回复里的设备控制与外部写入动作（玩具、手环、抱枕、HOME、瑞幸下单、微信消息、转账等）；是否统一收敛为“重新生成不重复执行有副作用动作”作为独立产品与工程待办。
- **独立小修（非阻断）**：
  - **K16（系统日志应用监督识别缺口）**：共享模块 `text_command_logging` 目前只识别 `APP_LOCK` / `UNSUPERVISE` / `REMIND_APP`，现行的 `COME_HOME`、`LOOK_AT_ME`、`DEVICE_*`、`APP_UNLOCK`、`APP_TEMP_UNLOCK` 照常下发却不记入系统日志（私聊与房间共用，修时同步重录三面金样对应场景）。
  - **B0 已登记独立小修**：K9（房间桌宠未开仍广播 `pet_command`）、K10（原两人房间记忆缺来源起止时间）、K13（房间提示词视频电话开关未关）、K14（群聊岚召回未传 `worldbook_persona`）、K15（房间构造上下文未传线路键导致文档按 64k 估算）。
  - **B3 房间写口存量欠账与次要差异**（受 [test_room_sync.py](../aion-chat/test_room_sync.py) 只减不增基线约束）：
    - [repair_routes.py](../aion-chat/repair_routes.py) 维修成果回传仍走 `broadcast_after_commit`（提交后另开事务补登记补读事件），后续改为同步连接在附加主库的同一事务内登记。
    - [rps.py](../aion-chat/rps.py)（`attach_to_message`）与 `wish_pool.py` 在房间改消息附件时不发 `chatroom_msg_updated`（私聊会发，房间其他设备需刷新可见），后续单独对齐私聊。
    - `chatroom_image_retry.init_storage` 启动恢复重试按钮不登记事件（影响极小）；`proactive_companionship.py` 与 `expressive_voice.py` 广播时二次写库待存量写口全部迁完后清理。
    - 房间小动画卡片更新帧仅带 `id`/`room_id`/`attachments`（私聊回读整行）；房间编辑重发更新帧里的消息自身 `seq` 仍为改发前旧值（前端不读）；房间回复失败提示直接展示底层异常原文。
- **门禁与基线测试漂移清理（非 B1/B3 引入；2026-12-22 基础设施整改更新）**：
  - **已解决（本轮整改）**：
    - [test_active_memory_recall.py](../aion-chat/test_active_memory_recall.py) 改用独立临时库并建 `room1`，修复与前置 `test_message_paging_cursor.py` 同进程连跑时的 `IdentityError` 污染。
    - 纠偏并根治静态资源 `?v=` 跨平台/CRLF 误报：主工作区实测混合 229 个 CRLF、73 个 LF、9 个 mixed，此前 224 个声明哈希中 170 个只匹配 CRLF、54 个两边匹配（导致 60 个 LF/mixed 文件在 `core.autocrlf=true` 的新工作树报哈希不一致，而非 B1 报告所写的“全按 LF 算”）。已改为 [bump-static-versions.py](../scripts/bump-static-versions.py) 统一按 LF 规范化计算哈希并保留原文件换行符，同步更新 66 个静态引用文件。
    - 新增 [worktree.py](../scripts/worktree.py) 统一管理独立工作树创建、环境初始化（`.venv` / 会客室 `.venv` Junction、`local.properties`、`sherpa-onnx-1.13.8.aar` 硬链接或复制）、状态查看与先摘联接的安全清理；修复 `cli_delegate.py` 清理含 NTFS Junction 工作树时的误删风险；`run-tests.ps1` Android 预检新增 AAR 缺失检测。
    - 零用例拦截、UTF-16/UTF-8 BOM 解码、报告 Git 元信息与心跳清理、`guard-check.py` / `release-check.py` 失败拒假绿及统一凭据扫描已加固。
    - 已修复 3 处纯夹具漂移：`test_chatroom_reply_failure_ui.js`（补 `currentRoom`）、`test_codex_verbosity_settings.py`（替身补 `include_audio`）、`test_memory_search_evidence.py`（测试库补 `ensure_sync_events`）。
    - 2026-12-30 测试降本养护收口：`test_chatroom_reply_failure_ui.js` 三例（文本域 `dataset`、离线缓存判定、`currentRoom`）、`test_chatroom_refresh_order.js` 三例、`test_prompt_optimizations.py`（替身补受众参数并断言续搜受众）、`test_relay_provider_errors.py`（期望载荷补流式用量字段）、`test_chatroom_mobile_focus.py`、`test_chatroom_video_attachment_ui.js`（附件类型不再依赖排列，迁入 `node:test`）与 `test_retained_pages.js` 的已读检查替身均已修复，原行为断言保留；`test_idle_autonomy_actions.py` 三例已由 `68a9a52` 修复（现 25 例通过）。`test_retained_pages.js` 的家庭动态静默刷新跳顶为已接受现状，保留失败。
    - 私聊启动测试改为正式页面真浏览器验证（`test_chat_initial_conversation_browser.js`，属 `-Profile browser`）；同类旧 VM 夹具测试不整批迁移，下次因业务改动要大补夹具时再按此方式逐个替换。
    - `release-check.py` 暂存区 UTF-16 BOM 凭据缺口已解决：与 `guard-check.py::decode_source_text` 共用解码。
  - **B2 独立复审登记的非阻断跟进项（不阻断合流，后续按需处理）**：
    - `routes/chatroom.py` 中 `codex_workspace = actor == residents.COMPANION` 仍按身份而非线路属性/能力授权判断，后续在线路与能力解耦时一并收敛；
    - `scripts/guard-baseline.json` 残留 1 条已删除的旧 `_generate_connor_reply` 副本对应的失效 `identity_branch` 欠账记录（实测命中欠账已从 589 降至 588），后续整理基线时顺手清理；
    - `test_room_direct_reply.py::SingleReplyCoreTests` 当前运行于 `-Profile fast` 并检查 5 个高层管线辅助函数，未在 `guard-check.py --staged` 中拦截新增函数直接调用 `stream_ai`/`_stream_connor_model`，后续按需补强；`test_chat_stream_safety.py` 夹具 `env` 中残留未用的 `'room'` 与 `'connor_messages'` 键可顺手清理。
  - **剩余已知基线失败与存量 JS 测试格式待迁（未改断言，待对应业务域核实）**：
    - `test_svakom_ai.py::test_real_private_and_group_prompt_assembly`（断言 `svakom_ai.manager.broadcast` 被调用 3 次，实测 0 次，需排查广播入口迁移或真回归）。
    - 存量 `slow`/`browser` 组中另有 32 个 `test_*.js` 为顶层裸 `assert` 脚本（未包入 `node:test`，Node 24 不发文件级 `test:summary` 却会伪造一条全局 pass）；`fast` 组的 `test_inner_monologue_bracket_fallback.js` 与 `test_chatroom_video_attachment_ui.js` 已迁入 `node:test`，其余 32 个待按域分批迁移后再为 `slow`/`browser` 开启逐文件 `empty_targets` 校验。
  - **独立复审登记的非阻断基础设施跟进项（仅登记延期，本轮不扩大范围）**：
    - `guard-baseline.json` 当前共 **598** 条历史欠账（无重复；仅统计，不启动整改）：`resident` **589**（`identity_branch` 241、`member_list` 167、`memory_sql` 127、`identity_default` 40、`private_write` 14）、`bare_sqlite_db_path` **6**（`activity.py`、`camera.py`、`system_logs.py`、`system_logs_archive.py`、`test_date_theater.py`、`test_memory_governance.py`）、`private_info_leak` **3**（`LauncherActivity.java`、`reviews/BRIEF-TEMPLATE.md`、`aion-chat/docs/history/android.md`）。
    - `scripts/cli_delegate.py` 目前仅在 `cleanup_worktree` 复用 `worktree.py`；创建 worktree 仍直接走 `git worktree add --detach` 未自动调用 `init_worktree`（外部 CLI 当前靠 prompt 传入主仓库 Python，后续可按需接入以便在 worktree 内直跑 `run-tests.ps1`）。
    - `scripts/worktree.py` 细节加固：`remove_worktree` 先摘联接再跑 `git worktree remove`（若移除因锁失败，需手动再跑 `init`）；`detach_reparse_points` 遇到 `os.scandir` `OSError` 会跳过；共享 `.venv` Junction 下在 worktree 内执行 `pip install` 会改动主仓库依赖。
    - `scripts/guard-check.py`：`load_baseline` 允许缺少 `debt` 键的 JSON 对象（默认视作 `[]`）；`check_static_versions` 在 `bump-static-versions.py` 缺失时静默返回 `[]`；`scripts/bump-static-versions.py::run_git` 异常仍静默回退为空串。
    - `scripts/run-tests.ps1`：`Get-UnitValidityFingerprint` 未显式写入 `RequireEachTarget` 字段（脚本本身变更会触发 `sharedHash` 失效，且清单校验已约束套件结构）。
    - `mainUnittest`（24 个文件）实测单跑总耗时约 ~750s（最慢 5 项：`test_room_sync` 106s、`test_private_sync_regressions` 85s、`test_scene_migration` 82s、`test_chat_behavior_golden` 80s、`test_residents` 78s）；本轮已通过调低默认自动分片阈值（15/12）并放宽 `release-check.py` 外层超时至 1800s 解除误超时，后续按需优化慢测夹具或分层。2026-12-30 起居民群聊（`GroupBase`）与单聊/管家（`_DirectCase`）派生用例复用 `sync_test_db.SyncDbSeed` 空库底稿，同机代表性四文件中位 140s→64s；`test_room_direct_reply.py` 仍每例真建库（8 例约 41s），是同法下一个候选。
    - `scripts/guard-check.py` 对 `说明&教程/微信接入部署教程.md:139` 的占位符 `Users\你的用户名` 存在既有误报（`release-check.py` 不扫 `.md` 故不受影响），后续可将中文占位词加入 `PLACEHOLDER_USER_NAMES`。

### 12. 备份包的密钥边界与旧恢复工具兼容（2026-12-23 备份恢复专项复审登记，非阻断）
- **混合配置里的密钥仍随包明文入备份**：`settings.json`（`deepseek_key`、`minimax_tts_key`、`sentinel_api_key` 等）与 `mcp_servers.json`（可能带令牌）历来在 `EXTRA_FILES` 里，本地和 NAS 备份包都含这些密钥。直接撤出会让恢复后丢配置；可选方向是把密钥字段迁到 Windows 凭据管理器或环境变量，或对备份包整体加密。需先与用户确认取舍，不在小修批次里改。
- **回退到本专项之前的恢复工具读新包**：旧版 `restore_backup.py` 不认识新增受管库，替换这些库时不清旧 `-wal`/`-journal`，并把 `visitor-lounge.sqlite3` 解到数据目录根下。代码回退后要恢复新包时，应先用新版工具恢复到临时目录再人工搬运。
- **单个媒体文件写入压缩包中途失败**：`_add_dir` 会计入 `media_omissions`，但 zip 内可能留下该文件的半截条目（不在 manifest 的 sha256 清单里，恢复时照常解出）。目前只在磁盘或读取故障时出现，按需再改为失败即重建包。
- **2026-12-29 备份恢复复审延期项**（按需处理，不阻断本批）：
  - D1 旧包缺名册或群聊设置时仍拒绝混用目标文件。确需原地恢复旧版本时，评估对确认当时不存在的身份文件先归档再移除，验证可回退；不适用于锚点。
  - D2 无有效锚点的包恢复到空目录时，提示应说明进度从零开始，早期覆盖登记不全可能导致重复整理。
  - D3 `init_db` 拦截前，模块导入可能补建默认设置或委托库；后续评估把检查提前到这些写入之前。
  - D4 身份文件变化导致自动备份失败时，具体原因只见控制台；下次调整任务状态时考虑展示可重试原因。

### 13. 其他页面的长连接与断线补读（2026-12-30 年末养护 C1 登记，非阻断）
- **公共连接沿用旧写法**：私聊、聊天室已在 C1 修好（连接中不重复新建、旧连接回调不干扰、补读缺口补上前实时事件不推进游标、补读进行中又重连时结束后再补一次）。`common.js` 的 `connectCommonWS` / `reconcileCommonSync`（记忆库、动态等页面在用）仍是旧写法：重复调用会多开连接，实时事件随到随推游标，补读进行中重连只复用旧请求。这些页面没有前台恢复提前重连的入口，本批未复现可见问题；以后给它们加前台恢复，或出现漏更新时，照私聊的写法收口，回归可仿 `test_ws_resume_sync_browser.js`。
- **服务端要求整体重读（`reset_required`）时**：私聊和聊天室都保留正在看的历史切片，只按最新一页合并。断线太久、事件日志已清理时，切片里不在最新一页的消息若被改或删，要回到最新或重进会话才能看到。这种情况很少，暂不另做按范围重读。

---

## 最近已完成的一批性能与稳定性基线（2026-11 归档记录）

以下项目已完成并提交至本地 `main`，不再列入待办：
- `83ab2da` — AGY CLI 串行队列增加前台聊天高优先级插队调度
- `de1a4de` — 高频 HTTP 模型与语音请求复用共享连接池
- `74a8bde` — NumPy 向量化加速记忆余弦召回与主动搜索
- `1e27b89` — 向量查询增加短时内存缓存与并发请求合并
- `da9f227` — WebSocket 并发广播超时隔离与断连清理
- `f391f0b` — 流式模型多模态附件编码移出主事件循环
- `629b962` — 定位、基金与 MCP 配置文件统一改为原子替换写入
- `3513d08` — 每轮聊天上下文片段并行加载与 `recent_thoughts` 热路径只读化
- `fab60dc` — 私聊流式输出与 `scrollBottom()` 逐帧 `requestAnimationFrame` 合批
- `f52ea19` — 隔离后台自主思考与工具二次调用保护 CLI 热会话，并将位置与健康信息纳入慢变去重
- `a088660` — 新增 `/api/system-logs/cache-stats` 并在私聊/聊天室系统日志展示复用率与缓存命中百分比
