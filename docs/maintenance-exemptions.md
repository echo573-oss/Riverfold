# 退出维护与适配豁免清单（单一权威来源）

> **定位**：本文是 Riverfold（小家）24 项退出维护功能的**唯一权威豁免清单**，不在其他文档中重复维护名单。
> **治理原则**：产品层面退出维护，**不等于工程层面必须物理拆除**。不再开展专项功能拆卸、封存、解耦及退出维护功能的专项漏洞修复工程；目标仅是缩小后续 Agent 的阅读、施工、适配与测试责任范围，降低架构演进与模型额度成本。
> **维护方式**：不要求每次施工逐项核对或汇报本清单，也不要求定期重新审计；**仅在改动触及共享边界、发生实际门禁阻塞或功能重新启用时更新**。

---

## 一、可追溯基线与依据

- **源码基线**：`main` @ `f4dc5ba3b0defe604bf27475702512f176131d25`（评估时 B2 分支 `kiro/chat-b2-lumi-direct-21dc5e97` 处于 `4fbe20d`–`499dd89`，尚未合并）。
- **上游调查与裁决档案**（不在此重复展开细节）：
  - 仓库内可拆卸性评估：`reviews/2026-12-23-feature-asset-census-and-removability.md`（未入库本地只读报告，若缺失不影响本清单独立生效）。
  - 外部 Vault 施工资料目录：`Riverfold-完整功能资产总账-20261223.md`、`Riverfold-第二轮功能去留裁决清单-20261223.md`、`Riverfold-24项封存功能成本收益评估-20261223.md`。

---

## 二、24 项退出维护与适配豁免清单

> **处置口径说明**：「工程处置」仅为推荐的最小动作记录（A 原地冻结 / B 最小停用 / C 局部解耦 / E 随替代功能自然淘汰），**不代表立即开工拆除**。本清单不改变原有产品去留裁决。

### 1. 第一轮裁决封存（11 项）

| ID | 功能名称 | 主要代码范围 | 工程处置 | 豁免边界 / 必须保留的依赖与数据 |
| --- | --- | --- | --- | --- |
| `F-31` | 奥罗斯财团（基金） | `fund.py`、`routes/fund.py`、`static/fund.html`、`fund_scheduler` | B 最小停用 | 保留 `fund_holdings` 表与 `vendor/` 离线包（不移出 Git）；后续可顺手将默认 `enabled` 改为 `False` |
| `F-32` | 奥罗斯幽林 | `ghost_forest.py`、`routes/ghost_forest.py`、`static/ghost-forest.html`、`routes/chat.py` 场外求助钩子 | C 局部解耦 | 仅豁免游戏自身；`chat.py` 场外求助钩子待 B4/B5 重构私聊分发时顺手摘除；保留 `data/ghost_forest/` |
| `F-33` | 逛淘宝 | `taobao_*.py`、`taobao_native_mcp.py`、`routes/taobao.py`、`static/taobao*` | B 最小停用 | 保留共享 `mcp_client`、`taobao.sqlite3` 及历史聊天心愿袋卡片只读渲染（`static/taobao-card.*`） |
| `F-34` | 心语 | `routes/heart_whispers.py`、`static/heart-whispers.html` | A 原地冻结 | 保留 `heart_whispers` 表与现有级联删除，不专门拆表 |
| `F-35` | 填表资料保险库 | `form_vault.py`、`routes/form_vault.py`、`static/form-vault.*` | A 原地冻结 | 保留共享 `local_http`、`pywin32` 与本机 DPAPI 文件 |
| `F-36` | 桌宠 | `static/pet.html`、`AionPet/` | B 最小停用 | 保留 `ws.py` 基础能力；B0 K9（群聊 `pet_enabled` 守卫）不作专项修复，若触及顺手补即可 |
| `F-37` | QQ 群聊 | `qq_social/`、`qq_social_process.py`、`routes/qq_social.py`、`static/qq-social.*` | B 最小停用 | 保留共享 `websockets` 与 `data/qq_social/`；日常通过 `qq_social_autostart=False` 停用 |
| `F-38` | 小厨房 | `kitchen*.py`、`routes/kitchen.py`、`static/kitchen*` | C 局部解耦 | **严禁触碰 `post_sentinel` 本体**；维持 `kitchen.enabled()=False`，B5 命令注册时跳过；保留 `kitchen_*` 表 |
| `F-39` | 智能家居 | `home_assistant_events.py`、`mcp_servers/home_assistant_server.py`、`routes/chat.py` `_process_home_commands` | B 最小停用 | 保留共享 `mcp_client`、`websockets`；若改动涉及 `[HOME:]` 执行点，不得移除或绕过关闭状态安全约束（注：当前 `_process_home_commands` 缺执行点开关校验，列为已知边界风险，不在本轮修代码） |
| `F-40` | 瑞幸下单 | `luckin.py`、`settings.html` 对应区段 | A 原地冻结 | 保留共享 `mcp_client`；维持 `luckin_mcp_enabled=False` |
| `F-41` | 小米手环相关功能 | `band_commands.py`、`routes/band_commands.py`、`AionApp/.../miband/*`、`AionMiBandBleBridge.java` | B 最小停用 | **严禁连带豁免或破坏** `/health` 页面、手机步数追踪（`StepCounterTracker`）、经期与体重记录（`health_period_entries`/`health_weight_entries`）；注：`enqueue_band_vibration` 当前缺函数内开关校验 |

### 2. 第二轮裁决封存（12 项）

| ID | 功能名称 | 主要代码范围 | 工程处置 | 豁免边界 / 必须保留的依赖与数据 |
| --- | --- | --- | --- | --- |
| `F-104` | 智能戒指 | `AionApp/.../AionRingBleBridge.java`、`RingHealthSnapshot.java`、`RingSyncSchedule.java` 及 `health_ring_*` 逻辑 | B 最小停用 | **必须保留** `/health`、手机步数追踪、经期/体重记录及 `AionPushService` 主体 |
| `F-46` | 群聊环境侦听 | `chatroom.py` / `routes/chatroom.py` / `chatroom.js` 内 `ambient` 侦听分支 | A 原地冻结 | **必须保留** 共享 `asr.py`、`post_sentinel` 与 `chatroom` 聊天主核 |
| `F-65` | 视频通话 | `static/video-call.js`（含 Android 本地副本）、`AionApp/.../VideoBridge.java` | B 最小停用 | 维持 `video_call_enabled=False`；**注意 `static/video-call.js` 属 Android 本地副本，不主动改动即可，避免误刷漂移** |
| `F-66` | 免费语音试听页 | `static/tts-test.{html,css,js}` | A 原地冻结 | 保留共享 `/api/tts` 与 `tts.py` |
| `F-68` | SOSEXY 密语设备 | `toy_profiles.py`（`sosexy` 分支）、`static/toy-sosexy.*`、`static/whisper.html` | A 原地冻结 | **必须保留** 亲密玩法卡（`intimacy_skill.py`）与 `BleBridge` 公共层 |
| `F-69` | ANKNI MX 密语设备 | `ankni_ai.py`、`static/toy-ankni*`、`AionApp/.../Ankni*.java` | A 原地冻结 | **必须保留** 亲密玩法卡 |
| `F-70` | SVAKOM 密语设备 | `svakom_ai.py`、`static/toy-svakom*`、`AionApp/.../Svakom*.java` | A 原地冻结 | **必须保留** 亲密玩法卡；`test_svakom_ai.py` 既有基线失败不阻塞正常施工 |
| `F-71` | 拍拍抱枕／爱的抱抱 | `hug_pillow_commands.py`、`static/hug*`、`AionApp/.../infrared/*` | B 最小停用 | **必须保留** 亲密玩法卡；注：`process_hug_pillow_commands` 当前缺函数内开关校验 |
| `F-85` | 应用监管与屏幕监督 | `app_supervision*.py`、`phone_screen.py`、`routes/app_supervision.py`、`routes/phone_screen.py`、`static/app-supervision*` | B 最小停用 | **严禁拆除或破坏** `AionAccessibilityService`、`AppSupervisionRuntime`（被**归巢**与**悬浮聊天窗**直接引用）及手机通知、摄像头、日程闹铃 |
| `F-88` | 微信桥接与主动微信提醒 | `wechat_*.py`、`openclaw_weixin.py`、`routes/wechat.py` | B 最小停用 | 保留共享 `cryptography`、`schedule` 与 `main.py` 停机框架；注：`process_wechat_outbound_commands` 当前缺函数内开关校验 |
| `F-101` | Seeky 独立宠物聊天 | `routes/seeky.py`（独立聊天部分；旧记忆整理本已封存） | A 原地冻结 | **必须保留** 心树（`routes/hearttree.py`）、共享前端 `static/seeky.*` 与 `seeky_messages` 历史记录 |
| `F-102` | SIWC 本机中转 | `scripts/start-siwc-sidecar.ps1`、`routes/settings.py`（SIWC 检测段） | B 最小停用 | **必须保留** 本机 OpenAI 转发桥（`routes/openai_bridge.py`）与其余居民模型线路；日常通过 `siwc_autostart=False` 停用，不改启停脚本 |

### 3. 封存待重建（1 项）

| ID | 功能名称 | 主要代码范围 | 工程处置 | 豁免边界 / 必须保留的依赖与数据 |
| --- | --- | --- | --- | --- |
| `F-63` | 旧版实时语音通话与 PC 唤醒 | `voice.py`、`routes/voice.py`（仅 `/status`、`/toggle`、`/ai-speaking`、`/cam-check-start`、`/interrupt`）、`voice_call_context.py`、`static/voice-call*`、`static/voice-tide.png` | E 随替代功能自然淘汰 | 保留未来真正全双工语音产品方向，旧实现待重建时统一淘汰（含独有 `sounddevice`/`webrtcvad-wheels`）；**严禁豁免或破坏**普通语音消息、通用 ASR（`asr.py`、`/remote-asr`、`/transcribe`）、TTS（`tts.py`/`elevenlabs_tts.py`/`tts_directives.py`/`tts_live_audio.py`/`expressive_voice`）、Astra 原生音频输入、录音播放及历史语音资产（`LocalAsr*`/`AudioBridge`/`BackgroundTts*`/`OfflineVoice*`/`voice_keepsakes/`） |

---

## 三、默认施工豁免

对上表 24 项功能的**专属实现**，后续 Agent 默认：

1. 无须主动阅读和分析其专属实现，除非与当前任务存在直接依赖。
2. 无须开展专属功能审计、Bug 修复、性能优化及技术债治理。
3. 无须适配新的公共接口、居民体系、模型线路、前端组件和交互规范。
4. 无须完整迁入新架构或维持旧功能的向后兼容。
5. 无须主动验证其专属业务行为及修复专属测试失败。
6. 无须专门拆除、封存或解耦。
7. 其专属功能退化、不可用或专属测试失败，原则上不构成正常施工的验收阻塞项。

若正常施工自然形成低成本清理或补守卫机会，可顺手处理，但**不得因此扩大施工范围**。

---

## 四、不可豁免边界（硬底线）

豁免仅限功能专属实现，**不延伸至共享基础设施**。任何施工仍须保证：

1. 现役保留功能正常运行（含上表明确标注必须保留的关联功能与共享依赖）。
2. 应用正常构建、启动及部署（退出维护功能失效不得拖垮主服务启动或 `Android` 构建）。
3. 历史数据、居民记忆及必要的备份恢复机制完整（不删表、不删情感资产/历史记录、不破坏 `backup_service.py` 与 `rollback_guard.py`）。
4. 不引入新的严重安全问题或有害外部副作用（涉及外部设备/消息/监控/本机访问边界的改动，必须确认停用态不会被误触发）。

仅当当前改动触及上述 4 条边界时，才按需分析对应的豁免功能；无须在每次施工前重复普查全部 24 项。

---

## 五、与现有测试门禁及验收规则的冲突核查（仅记录，本轮不改门禁）

| 位置 | 属于快测/门禁？ | 具体冲突点 | 最小调整建议（仅在实际阻塞时执行） |
| --- | --- | --- | --- |
| `aion-chat/test_chat_behavior_golden.py` | 是（`-Profile fast`） | 直接断言并录入 `app_supervision`（L474/575/733/1155/1185/1229）、`pet`/`pet_command`（L471/522/540/1206 与 `K9` L887/1165/1169）、`video_call`（`S3` L914/1249）、`K16`（L892）及 `ws._offer_wechat_mode_event`（L713） | 未来因停止适配阻塞门禁时，仅迁出对应豁免场景或改为断言“关闭时不执行”；**保留其余共享金样** |
| `aion-chat/test_private_reply_entries.py` | 是（`-Profile fast`） | 接线金样直接 `import`/桩测 `ankni_ai`、`svakom_ai`、`ghost_forest`、`hug_pillow_commands`、`band_commands`、`kitchen`、`home`、`wechat`、`app_supervision`、`video_call`、`voice_call`、`pet`（L151-160、L276-493、L556-561） | 未来 B4/B5 调整私聊主核或顺手摘钩子时，按改动点同步更新桩列表；**不得整体豁免该共享测试** |
| `aion-chat/test_private_sync_regressions.py`、`test_resident_life_rooms.py`、`test_room_sync.py` | 是（`-Profile fast`） | 借用豁免模块作为**共享不变量**夹具：`kitchen_sentinel`（`test_private_sync_regressions.py:150-212`）、`with_band_vibration_attachment`/`kitchen_notices`（`test_resident_life_rooms.py:150,212`）、`taobao_notifications.py`/`kitchen_notices.py`/`svakom_ai.py` 白名单（`test_room_sync.py:315-316`） | **不得豁免**。仅当豁免功能失效导致夹具无法运行时，将夹具替换为保留功能或合成桩以继续守住同事务/隔离不变量 |
| `aion-chat/static` / `test_system_logs.js` | 是（`-Profile fast`） | L467-468、L557 用 `kitchen_chat.stream_with_kitchen` 作日志分类样例字符串 | 风险极低，仅纯字符串样例；删改分类规则时按需替换为通用样例 |
| `scripts/guard-check.py` 与 `scripts/release-check.py` | 是（提交/发布门禁） | 扫描范围覆盖全仓（`guard-baseline.json` 中 57 条历史欠账属本清单 24 项） | **无冲突，保持原标准**：不主动改豁免文件即不新增违规；凭据/私有路径/静态 `?v=` 属不可豁免安全边界 |
| `docs/release-and-rollback.md`、`reviews/BRIEF-TEMPLATE.md` | 验收文档 | 未显式提及退出维护豁免范围（`BRIEF-TEMPLATE.md` 已引用 `AGENTS.md`） | 无需单改模板；在 `AGENTS.md` 写入引用后施工与复审统一适用本文 |
| `docs/optimization-backlog.md` §11 | 跟进记录 | 仍登记了 `test_svakom_ai.py`（`F-70`）、`K9`（`F-36`）、`K16`（`F-85`）等旧项 | 无需复制名单；按本文默认豁免原则处理（不作专项修复） |

> **红线重申**：共享测试不得整体豁免，不得以豁免名义掩盖现役功能回归。
