# 群聊体验升级独立复审（2026-12-24）

- 施工分支：`feat/group-chat-upgrade-20261224` @ `579ec70`（基于 `origin/main` @ `fb2229d`，无分叉）
- 复审分支：`kiro/group-chat-review-20261224`（独立 worktree，未动主工作区与真实数据，未重启现役服务）
- 证据目录：[2026-12-24-group-chat-review-evidence/](2026-12-24-group-chat-review-evidence/)

## 发现并修复的问题

| # | 问题（修复前均已复现） | 修复 | 回归 |
| --- | --- | --- | --- |
| D1 | 匿名期间回复完成帧里嵌套的 `message` 带真实 sender（掩码只认 seq，实时消息还没回读 seq） | 无 seq 时按写入时间与匿名开始时间判定；附件里的 sender 与提醒署名一并换成代号 | `test_sse_ws_and_replay_frames_use_anonymous_projection` |
| D2 | WebSocket 实时帧与 `/api/sync/changes` 补读带真实 sender（含 `sender_name` 提醒署名） | `ws.ConnectionManager.broadcast` 与补读接口统一经 `group_anonymous.mask_outbound_event` 出口掩码；库与补读日志仍存真实署名；匿名前旧消息的更新保持真名 | 同上（真实 ConnectionManager + 假套接字） |
| D3 | 前端只认 UUID 形态的 `resident_*` 发言人，匿名流事件整段丢弃，页面靠带真名的实时帧补出消息 | `handleSSE` 认可 `anon:代号` | `anonymous resident_* stream events are rendered…`（JS） |
| D4 | 开启匿名的系统提示写着“你的代号：匿名X”，且作为系统事件进了每位居民的上下文，直接点出主人 | 提示只讲规则，主人代号只在本人横幅/提示里出现 | `test_model_context_does_not_single_out_owner_alias_or_failed_names` |
| D5 | 匿名期间回复失败提示写“岚 本次回复失败：线路报错…”，进界面与后面居民的上下文 | 匿名期间只写代号与通用提示，原因只进服务端日志 | 同上 |
| D6 | 正在回复时可开启匿名，输入提示已显示真名，代号与真人对上；重复开启会重复发提示 | 有进行中的回复或已在匿名中时返回 409 | `test_start_is_rejected_while_…` |
| D7 | 群聊设置里的开启/揭晓匿名、邀请/移出成员、改房内线路、各自整理记忆在真实页面上点了没反应（`currentRoom` 是脚本级 `let`，读 `window.currentRoom` 恒为空） | `chatroom.js` 导出 `crGetCurrentRoom()` / `crGetChatroomModels()` 取值函数 | `settings actions read the live room…`（JS） |
| D8 | 整理进度是房间级单一锚点：只重试部分居民、按最近条数整理都会推进锚点，其他居民未整理的消息被永久越过 | 改为每位居民各自的进度（旧房间缺省沿用房间锚点）；只有本人按“上次整理以来”成功才前移本人进度 | `test_subset_retry_and_recent_scope_…`、`test_each_resident_keeps_own_progress_…` |
| D9 | 等模型期间别的通道覆盖了其中几条来源，整批被判“已整理”跳过却仍推进锚点，剩余来源永久遗漏 | 写入事务里剔除新覆盖的来源与引用它们的卡片，其余照常写入登记 | `test_sources_covered_while_waiting_…` |
| D10 | 未揭晓的匿名发言被拿去整理并登记覆盖，揭晓后无法按真实身份沉淀；回复失败提示也被当成对话整理 | 匿名进行中的发言不进整理范围，揭晓后再整理；失败提示不送整理 | `test_unrevealed_anonymous_messages_wait_until_reveal` |
| D11 | 群聊设置文件读不懂时按空处理，下一次保存覆盖掉其他房间设置 | 先原样保留副本 `group_room_options.json.unreadable-*` | `test_unreadable_store_is_preserved_…` |
| D12 | 建房/改房时档位填错，房间已建好或已改一半才报 400 | 先核对再写 | — |
| D13 | 新建群聊、整理记忆弹窗里的输入框与下拉是浏览器默认白底样式（深色主题刺眼），关闭按钮为裸按钮；成员名含单引号时内联事件会坏 | 沿用房间设置面板的控件样式与主题变量；成员操作改读 data 属性 | 浏览器走查截图 |

另：`test_chatroom_resident_direct_ui.js` 的替身补上 `crIsAnonymousSender`（`handleSSE` 的新依赖）；施工方 `test_group_chat_upgrade.py` 里“匿名期间整理保留代号”的断言按 D10 改为“揭晓前不整理、揭晓后按真名整理”，未放宽任何安全断言。

## 验证

- 新增回归：`test_group_chat_review_regressions.py`（9 条）、`test_group_chat_upgrade_ui.js` 新增 2 条。修复撤回时首批 7 条后端用例全部失败（单独撤回 `ws.py` 时 WebSocket 断言也失败），前端 2 条各自失败；后补的整理一致性用例中，“等模型期间来源被覆盖”一条在只撤回 D9 修复时失败；“各自进度”一条依赖新进度接口，未单独做撤回对照（同类场景由已对照的锚点用例覆盖）。
- 定向回归（`run-tests.ps1 -Suite all -Filter …`，与群聊、居民、同步、上下文、目录、备份、热会话直接相关的 18 组）：unittest 全部通过。非本轮引入的失败已在 `origin/main` 干净 worktree 上复现：`test_chatroom_mobile_focus`、`test_chatroom_refresh_order.js`（3）、`test_chatroom_reply_failure_ui.js`、`test_chatroom_video_attachment_ui.js`；`test_generation_control.js` 为零用例裸脚本。
- 真实模型烟测（[real-smoke.py](2026-12-24-group-chat-review-evidence/real-smoke.py) → [real-smoke.json](2026-12-24-group-chat-review-evidence/real-smoke.json)）：MiniMax M4（普通 API）+ Codex-5.6-Sol（Codex App Server），共 8 次模型调用。匿名轮两条线路均为一次性会话、Codex 每轮新线程；模型输入只用代号、不点出主人代号、对方匿名发言只挂在代号下；SSE 与 WebSocket 出口零泄露；揭晓后恢复真名且居民能看到揭晓结果。独立作答两位均看到问题、看不到对方答案，作答期间零流式片段，统一公开落库。
- `test_resident_*_browser.js` 在机器满载（同时跑烟测与走查服务）时两次页面加载超 6 秒失败，空闲时经 `run-tests.ps1` 复跑 4/4 通过，`origin/main` 同样 4/4。
- 真实浏览器走查（[browser-server.py](2026-12-24-group-chat-review-evidence/browser-server.py) 隔离服务 + 替身流式回复，[browser-walkthrough.js](2026-12-24-group-chat-review-evidence/browser-walkthrough.js)）：桌面 1366 浅色、手机 390 深色。自由组局 → 全员发言 → 开启匿名 → [PASS] 略过 → 失败 → 刷新 → 揭晓 → 独立作答长内容 → 整理预览，两视口均无页面报错、无原生弹窗、无横向溢出、匿名期间界面零真名、WebSocket 零真名帧，刷新后横幅保持，Esc 可关弹窗。

## 剩余风险与限制

- 系统日志（后台诊断）保留真实身份、模型与提示词，按产品决定不遮挡。
- 匿名前的历史以真名出现在居民上下文里，口头禅等风格可被识别——属于允许的“凭风格猜测”。
- 岚与 Lumi 的消息 ID 末位仍是固定字母，开发者工具里可见；界面与模型上下文不显示 ID。
- 匿名讨论走隔离陪伴范围：岚/Lumi 在匿名中只能用已通过隔离核验的陪伴线路，否则那一位本轮失败（失败提示只显示代号）。
- 独立作答不执行工具指令；准备阶段就异常的那一位，失败提示会在统一公开前先出现。
- 已离开或停用的居民保留各自整理进度，但不在场时不参与整理。
- 并行的 CSS 收敛工作树（未提交）与本分支都改了 `chatroom.html` 样式表引用相邻行，合入时需保留两边的 `<link>`。
