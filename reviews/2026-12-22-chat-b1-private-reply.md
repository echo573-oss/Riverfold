# B1 岚私聊三条回复流水线收敛：交付说明与施工台账

- 日期：2026-12-22
- 分支：`kiro/chat-b1-private-reply-d286c54f`，独立工作树，从 `origin/main` @ `1aac3eb`（含 B0 合并）开出。
- 范围：`aion-chat/routes/chat.py` 的私聊发送、编辑重发、重新生成，以及对应测试资产。没有动房间回复核心、前端、数据库表结构和真实数据；没有合并 main，没有部署。
- 并行：B3 在自己的工作树施工，本分支没有碰它。B3 已推送，与本分支试合并无冲突（见第七节）。
- 本说明即施工台账。缺陷与待裁决的权威登记在 `test_chat_behavior_golden.py` 的 `KNOWN_DEFECTS` / `PENDING`。

## 一、结论

1. 三条流水线已经收成一个回复核心。三个入口只保留各自的前置处理，把本轮参数填进 `_PrivateTurn`，交给 `_reply_private`。拼上下文、流式生成、标签与工具、落库、跨设备同步和后续副作用都只剩一份。
2. 收敛本身没有改变行为。B0 行为金样和模型输入金样逐字不变。新补的接线金样只有一处变化：编辑重发里“转账入账”与“厨房、小组件收尾”的先后顺序改成和另外两个入口一样。这两步互不依赖，用户看不出差别。
3. 修好了 K5、K7、K8、K11 和 P1，每项单独提交。K6 没有按 B0 的原目标去修，改登记为待裁决 P4，理由见第三节。另外新发现一个缺陷 K16，只登记，不在本轮修。
4. `routes/chat.py` 从 5542 行减到 4445 行。私聊回复相关代码从 2264 行减到 1132 行：入口 230 行，核心 902 行。标签处理器、流式消费和回复落库的调用点从各 3 处变成 1 处；应用监督和 MCP 原来就只有 2 处，现在也是 1 处。
5. 具备独立复审条件（第八节）。

## 二、怎么收敛的，剩下哪些合理差异

**结构**（都在 `routes/chat.py`，按模块全局名调用协作函数）：

- 共享回复核心留在 `routes/chat.py`，不拆新模块。已有测试按 `routes.chat.X` 打桩（B0 统计为 17 个文件），留在原处这些测试一个都不用改。
- `_load_private_timeline`：读会话线路，按会话开关合并私聊、群聊和开门聊天的时间线，并渲染出来。三个入口共用。
- `_build_private_reply_prompt`：拼人设、上下文段、时间线读法说明、召回、背景记忆与窗口目录、相关记忆，返回 `_PrivatePrompt`。
- `_reply_private`：登记工作记忆、取消事件、TTS、猜拳回合，起后台任务，转发 SSE。
- `_run_private_reply`：原来三份 `_bg_generate` 的那一份。
- 剧场场外求助拆成 `_load_theater_assist` 和 `_apply_theater_assist_commands`，只由发送带进来。
- 核心里没有“是哪个入口”的判断。入口差异只通过 `_PrivateTurn` 的字段进来，每个字段都写了谁用、为什么。

**做法**：以发送路径为底本，用脚本逐条做计数替换生成核心，每条替换都断言命中次数，没有手抄。剧场玩法说明里有多行字符串，这段保持原缩进原样搬过去。

**保留的入口差异**（都已写成 `_PrivateTurn` 字段，并有测试钉住）：

| 差异 | 发送 | 编辑重发 | 重新生成 |
| --- | --- | --- | --- |
| 前置处理 | 去重、写用户消息、猜拳邀请、活跃窗口、巡逻计时、用户转账 | 改原消息、删后续、活跃窗口、巡逻计时（K8 补上）、目录通知 | 无；客户端先删旧回复（S5），不记活跃窗口、不推迟巡逻（S2） |
| 回应哪条消息与三种文本 | 本次消息正文 | 改后的正文 | 从时间线反推：原文、请求文本、检索文本三种取法不变 |
| 找不到私聊触发消息时 | — | — | 不做上下文缓存、分享帖子和 MCP 预读 |
| 快速模式 | 有 | 没有（S1） | 有（查询参数） |
| 工作记忆从头记 | 否 | 是 | 是 |
| 剧场场外求助、通话运行时块、按播放节奏推流、猜拳回合号 | 有 | 无 | 无 |
| 应用监督指令 | 下发 | 下发 | 不下发（P4） |

## 三、缺陷与差异处理

| 编号 | 处理 | 提交 |
| --- | --- | --- |
| K8 编辑重发不重置巡逻计时 | 已修。编辑重发也是主人在发消息；重新生成仍不重置 | `d0d7ba8` |
| K7 编辑重发下发了监督指令，日志记“未产生” | 已修。原用例用的 `[COME_HOME:…]` 系统日志根本不认，修好也翻不过来，所以私聊金样新增锁应用指令的三入口场景来验收 | `6832fea` |
| K16（新）日志识别式只认 `APP_LOCK/UNSUPERVISE/REMIND_APP` | 只登记，加了期望失败用例。现行的 `COME_HOME`、`LOOK_AT_ME`、`DEVICE_*`、`APP_UNLOCK`、`APP_TEMP_UNLOCK` 照常下发，但不进日志。`text_command_logging` 是三个聊天面共用的，修它会改房间金样，建议作为独立小修 | `6832fea` |
| K6 重新生成丢弃应用监督指令 | 没有翻转，改登记为待裁决 P4。应用监督直接作用在手机上（锁应用、锁设备、回家提醒），没有确认环节，也没有按请求去重；旧回复的指令已经下发过，重新生成照发就是重复执行。安全的重试语义定下来之前保持不下发，代码里写成显式参数 `issue_app_supervision=False` | `14de157`、`330896b` |
| K11 重新生成不预读 MCP | 已修。读取是只读的；写入只生成待确认提案，同一条消息的提案按请求去重（`test_mcp_approvals` 已覆盖），重新生成不会多出第二份。找不到私聊触发消息时不预读 | `d4a7dc3` |
| K5 回复提交失败，客户端收不到提示 | 已修。回复和兜底保存都没能落库时，补发 `stream_error`「回复没有保存成功，可重试。」，沿用客户端现有的失败处理；兜底存上了或回复已经落库时不提示 | `a7111ff` |
| P1 完全空的回复 | 按本轮给的方向处理：没有正文，这一轮也没有工具执行、厨房菜单或库存查询时，与连接中断一样存下「[本次没有成功返回回复，可重试。]」并发 `stream_error`。只有动作标签的回复不算空回复，照常保存执行（新增 `send-action-only` 场景钉住）。空回复本身什么都没执行，重新生成不会重复动作。P1 移出待裁决 | `8cc37c3` |

O1、P2、P3、S1～S6、H1～H4 都照原样保留，金样逐字没变。

## 四、测试与证据

**补在收敛之前的定向测试**：新增 `test_private_reply_entries.py` 和接线金样，在没改动的代码上录制，并加进 `-Profile fast`。

- 方法：标签处理器和工具二次回复换成记录替身，只录“谁被调用、带了什么来源参数、模型收到哪些入口相关输入”，以及同一条时间线上的广播帧。
- 覆盖 B0 列为“没覆盖”的部分：剧场（规则原文逐字录下）、快速模式、MCP、通话、猜拳回合；玩具、手环、抱枕、HOME、瑞幸、微信、会客厅、未来信、日程、小组件、生图、生歌、文档、地点、动态、摄像头的接线；三个入口的命令行状态转发和后处理出错兜底。
- 收敛之后另加一条断言：去掉入口前置调用后，三个入口的接线形状相同，只差登记过的 P4。

**本轮实跑**（都经 `scripts\run-tests.ps1`，按模块定向跑）：

- `-Name test_chat_behavior_golden`：35 个用例，24 个通过，11 个期望失败，0 个失败。B0 交付时是 33 个：19 个通过，14 个期望失败。
- `-Name test_private_reply_entries`：9/9 通过。
- `-Name test_resident_context`：1/1 通过。私聊三帧逐字不变，重构后和 K11 之后各跑了一次。
- 直接 import `routes.chat` 的 64 个测试文件，在重构提交上逐个跑过，其中 4 个是 pytest 用例，按 pytest 跑。K5、P1 之后，又重跑了直接驱动三个私聊入口的 8 个文件，全部通过。汇总在 `reviews/2026-12-22-chat-b1-evidence/targeted-tests.txt`。
- 64 个文件里有 5 个有失败，都在没改动的基线 `1aac3eb` 上用同一个用例、同一个错误复现，是既有失败，不是本次引入：
  - `test_codex_verbosity_settings`：替身不接受 `include_audio`；
  - `test_memory_search_evidence`：测试库缺 `sync_events` 表；
  - `test_prompt_optimizations`：私聊记忆检索的时间线说明；
  - `test_relay_provider_errors`：多出 `stream_options`；
  - `test_svakom_ai`（pytest）：广播计数。
- 还跑了只读源码、不 import 的相关测试：`test_phone_camera_alert_audio`、`test_schedule_wechat_bridge`、`test_system_message_roles`、`test_widget_control` 等，都通过。
- 变异检查 `reviews/2026-12-22-chat-b1-evidence/mutation-b1.py`：16/16 与预期一致。结果在同目录 `mutation-b1-output.txt`。
  - B0 的 M1～M5、M10 换成单一核心上的等价锚点，全部拦住；
  - 本轮新增 9 处（P4、工作记忆重置、剧场只走发送、K5、K7、K8、K11、P1 两条边界）全部拦住；
  - 只加注释的对照没有被误报。
- 守卫：每次提交前对改动文件跑 `guard-check.py --paths`，0 处新增违规，命中的 7 条历史欠账都不在本次改动范围。
- `release-check.py`：退出码不是 0，不能当作通过。守卫和私有路径与凭据两项通过。其余几项逐一核对过，都不是本分支引入的：
  - **静态资源版本**：列出的都是本分支没动过的文件。原因是新开工作树按 `core.autocrlf=true` 用 CRLF 检出，`git ls-files --eol` 显示 `i/lf w/crlf`，`?v=` 是按 LF 内容算的。本分支对 `static/` 与 `AionApp/` 零改动。
  - **快测里的主站 unittest**：267 个用例里有 1 个失败，`test_active_memory_recall` 的 `test_aion_group_context_recalls_only_main_memory`（`IdentityError`）。单独跑这个文件是通过的。把同一份清单在同一进程里用同一运行器跑基线 `1aac3eb`，是同样 1 个错误（256 个用例），是跨模块状态泄漏造成的既有问题。
  - **快测其余部分**：主站 pytest 32 个、node:test 60 个都通过。会客室环境缺失；Android JUnit 的 Gradle 解析依赖失败，属于本机环境，与本分支无关。

**改写的源码计数测试**（与重构同一提交，`330896b`）：原来按副本数量检查，改成针对单一核心的等价或更严格检查，没有放宽断言。

- `test_reply_postprocess_safety`：三个入口都交给核心、入口不再自带生成、全文件只有一处后台生成、它出错时兜底存正文；
- `test_chat_stream_safety`：按文件计数，私聊 1 个、房间 3 个；
- `test_system_logs`：3 处 `_PrivateTurn` 都带 temperature，核心原样转给模型线路；
- `test_miband_ai_commands`、`test_widget_control`：核心里恰好一次，小组件还要在可见文本清洗之前。

三个入口各自真的走到这些步骤，由接线金样直接跑出来验证。

**直接采信、没有重跑的**：B0 交付证据，第二批的定向回归和变异记录。

**没有运行的**：全量测试、前端与安卓测试（没有改它们）、真实页面与真机、真实模型。

## 五、有意的行为变化

1. 编辑重发会推迟哨兵巡逻（K8）。
2. 编辑重发下发的应用监督指令会记进系统日志（K7）。
3. 重新生成会像发送一样预读 MCP（K11）。这会多一次选工具的模型调用，和发送时相同。
4. 回复没能落库时，客户端会看到失败提示（K5）。
5. 完全空的回复显示为失败提示，可以重新生成；以前是一条被页面隐藏的空消息（P1）。
6. 编辑重发里转账入账与厨房、小组件收尾的先后顺序和另外两个入口一致（不可见）。

不需要动数据库。生效要运行 `重启小家与QQ.bat` 换进程。前端文件没有改，不用 bump `?v=`。

## 六、遗留风险、待登记问题与未验证事项

- **P4，需要产品规则**：重新生成时，应用监督指令要不要下发、怎样安全重试。可选的一种做法：同一条主人消息已经下发过监督指令，就不再发；没下发过才发。但锁和解锁方向相反时，这种做法也说不清，所以没有实现。
- **O1 的延伸，需要产品规则**：重新生成和编辑重发会重新执行新回复里的所有动作标签。其中玩具、手环、抱枕、HOME、瑞幸下单、微信消息、转账属于设备控制或外部写入，可能重复执行，目前只有应用监督不重复。要不要统一成“重新生成不重复执行有副作用的动作”，需要另定规则。本轮没有改变它。
- **K16**：见第三节，建议独立小修，同时重录三面金样里带这类指令的场景。
- **空回复判定的保守边界**：只要这一轮有工具执行记录（包括回复前的 MCP 预读），就不算空回复，按原来的方式保存。宁可少判，不会把有动作的回复当成空回复。
- **没验证**：真实模型线路（Codex/Antigravity CLI 的热会话复用只在替身线路上核对过）、真实设备与安卓端、真实页面。剧场页的 `theater_update` 消费方没有测试，本轮只钉住了服务端事件。
- **待办清单**：上面这些没有写进 `docs/optimization-backlog.md`，按规则需要你同意后再登记。

## 七、与 B3 和最新 main 的交集

- 交付时 `origin/main` 已经前进到 `de2a974`（DTMaaS 线路与模型选项），和本分支没有共同改动的文件。
- 在临时工作树里把它合进本分支试了一次，没有冲突。合并后跑了 6 个测试文件，都通过：
  - `test_chat_behavior_golden`、`test_private_reply_entries`、`test_resident_context`；
  - `test_dtmaas_models`、`test_private_sync`、`test_chat_regenerate`。
- B3 在本分支推送前推送了 `origin/kiro/chat-b3-room-sync-5c8c9a96` @ `65b337f`，包含两个提交，修 K1～K3。
- 两边共同改到的文件只有三个：`test_chat_behavior_golden.py`、`test_chat_behavior_golden.json`、`scripts/test-profiles.json`。
  - B3 没有改金样的 `private` 一面。本分支没有改 `lumi`、`group` 两面，用脚本核对过逐字没变。
  - 本分支没有改 `routes/chatroom.py`，也没有改 B3 动到的任何业务模块。
- 本分支与 B3 试合并：`git merge-tree` 无冲突。在临时工作树里实际合并后，跑了 8 个测试文件，全部通过：
  - `test_chat_behavior_golden`、`test_private_reply_entries`、`test_resident_context`、`test_private_sync`；
  - `test_room_sync`、`test_chat_stream_safety`、`test_reply_postprocess_safety`、`test_guard_check`。
- 合并后的登记：缺陷剩 K4、K9、K10、K16，待裁决剩 P2、P3、P4，期望失败 6 个；快测清单同时包含两边新增的测试。
- B1、B3 先后进 main 都可以。后合进去的一方合并后重跑上面这 8 个文件。
- 本分支没有改共享模块的接口：`text_command_logging`、`generation_control`、`private_messages`、`sync_log`、`room_messages` 都没有动。
- `test_chat_stream_safety.py` 现在按文件计数，房间是 3 个。B2 合并 Lumi 单聊时要把这个数字改掉。

## 八、独立复审条件

- 复审入口：
  - 重构提交 `330896b`。它由脚本生成，脚本思路见第二节，核心是按发送路径逐条计数替换；
  - 修复提交 `d0d7ba8`、`6832fea`、`d4a7dc3`、`a7111ff`、`8cc37c3`，每项单独一个，可以单独回退。
- 建议重点看：
  - `_PrivateTurn` 的字段是否覆盖了全部入口差异；
  - P4 的处理是否接受；
  - P1 空回复判定的边界；
  - 接线金样有没有遗漏的接线。
- 复跑方式：
  - `scripts\run-tests.ps1 -Name test_private_reply_entries`；
  - `-Name test_chat_behavior_golden`；
  - `-Name test_resident_context`；
  - 变异检查 `reviews\2026-12-22-chat-b1-evidence\mutation-b1.py`。

## 九、维护说明

- **重录接线金样**：只在接线变化已经获批时重录。在 `aion-chat` 目录运行 `python -B test_private_reply_entries.py --update-golden`。
- **只重录 B0 金样的私聊一面**：用 B0 模块的 `capture private` 录一面，再替换 JSON 里的 `private` 键，房间两面保持不动。
- **以后给私聊加回复步骤**：只改 `_run_private_reply` 或 `_build_private_reply_prompt`。如果某个入口确实要不同，就在 `_PrivateTurn` 加字段并写明原因，不要在核心里判断入口。接线金样的同链断言会拦住入口之间新出现的差异。
