# Riverfold 数据备份与恢复安全专项收口：验收回执

- **日期**：2026-12-23
- **分支与工作树**：`fix/backup-restore-safety-20261223`（自最新 `main` @ `2255612` 开出，独立 worktree `D:\AionsHome-wt\backup-safety-20261223`）
- **范围与边界**：仅处理真实数据备份与恢复安全缺陷，以及架构施工台账（B4/B5 冻结与 B7 按收益拆分原则）登记；**未修改**聊天业务核心、B6、数据库 schema、既有备份包 `format: 1` 格式、归巢（homecoming）协议、静态资源及现役 `aion-chat/data/` 真实数据。未合并 `main`，未部署，未重启现役服务。

---

## 一、核心结论

1. **四个起点盲区已全部逐项核实并闭环修复（双向覆盖备份与恢复）**：
   - **`album/album.sqlite3`**：此前随 `album/` 走目录裸拷，既无在线一致性保证、无 `manifest.json` SHA-256，也受媒体预算截断风险；现已纳入 `EXTRA_DBS` 走 SQLite `Connection.backup()` 在线快照，且 `_add_dir` 强制跳过受管库及其 `-wal`/`-shm`/`-journal` 副文件，杜绝同路径重复入包覆盖在线快照。
   - **`repair-room/repair.sqlite3`（WAL 模式）**：此前完全漏备；现已纳入 `EXTRA_DBS`（`timeout=15` 的 SQLite 在线快照可完整折叠未刷盘 WAL 帧），同步纳入附件目录 `repair-room/files`，同时显式隔离不纳入 `pairing-code.txt`、`codex-home/`、`worker.lock`、`worker.log` 与 `incoming/`。
   - **`theater_system_logs.db`**：属保留功能（小剧场 C 级）的有界 SQLite 日志库（单窗上限 100 条、总量上限 2000 条、已剥离媒体与生成正文，体量可控），与 `system_logs.db` 同口径纳入 `EXTRA_DBS`。
   - **`theater_lorebooks.json`、`theater_presets.json`**：属保留功能用户高价值资产（此前仅备 `theater_personas.json`，形成“半套备份”），现已全部纳入 `EXTRA_FILES`。
2. **举一反三发现并同步收口的同类数据安全隐患**：
   - **备份/恢复清单漂移（既有真实缺陷）**：`restore_backup.py` 的 `_DB_FILENAMES` 与 `STATE_FILES` 此前手工复制，已遗漏 `agent_delegation/delegation.sqlite3` 与 `agent_delegation/config.json`；现已改为单一权威来源，直接引用 `backup_service.EXTRA_DBS` / `EXTRA_FILES`。
   - **恢复前 `pre-restore-*` 丢失 WAL 风险**：`restore_backup.py::backup_current()` 原先对库文件直接 `shutil.copy2`，在 WAL 模式下会丢失未 checkpoint 的 `-wal` 事务；现改为对有效 SQLite 库优先走 `_snapshot_database` 在线快照，坏库或非 SQLite 占位文件才回退原样复制并附带副文件。
   - **残留副文件与损坏辅助库风险**：恢复覆盖库文件后统一清理目标路径残留的 `-wal` / `-shm` / `-journal`；`verify_bundle()` 新增同名重复成员拦截；`restore()` 新增主库与所有已恢复 `EXTRA_DBS` 的只读完整性校验（`mode=ro&immutable=1` + `PRAGMA quick_check`，不产生多余副文件）；可选库快照失败时写入 `manifest["skipped_dbs"]` 并在恢复侧提示。
   - **小剧场与保留功能其余漏备资产**：补齐 `theater_director_notes.json`、`theater_user_personas.json`、`theater_rp_settings.json`、`theater_avatars/`、`widget_control_state.json`、`xhs_lite_config.json`、`spicy_board_games.json`、`gift_thumbnails/`、`english_corner_audio/`、`cacl/`、`billiards/`、`screenshots/`（此前已在 `backup_attachments._ROUTES` 统计覆盖率却漏在 `EXTRA_DIRS`）及低优先级 `music_station/`（置于 `EXTRA_DIRS` 末尾，受 512 MB 预算约束，绝不挤占核心聊天与相册媒体）。
   - **独立旁路库与历史数据留存**：`visitor-lounge.sqlite3`（保留功能 C 级，位于 `AionsHome-Visitor-Lounge/data/`）沿用 `connor_uploads` 同款安全路径路由，正式布局读写旁路库、隔离测试/恢复绝不触碰正式库；`taobao.sqlite3`（`F-33` 虽退出维护但明确要求保留历史库）纳入 `EXTRA_DBS` 满足历史留存要求，不恢复其功能维护。
   - **凭据与密钥隔离红线**：核查后明确**不纳入** `lounge_friends.json`（含 `visitor_key` 密钥）、`study_coread_oauth*.json`（OAuth 凭据）、`lounge-context-bridge.key`（桥接密钥）、`form_vault.dpapi`（`F-35` 豁免且为本机 DPAPI 密文）、`lan-devices.json`、`security_access/`、`repair-room/pairing-code.txt`、`repair-room/codex-home/`。
3. **架构施工台账更新**：已在 [docs/optimization-backlog.md](../docs/optimization-backlog.md) §11 登记 **B4、B5 正式冻结决策** 与 **B7 按收益拆分原则**（并明确 B6 独立边界），同时更新了已关闭事项表与 [docs/release-and-rollback.md](../docs/release-and-rollback.md)。

---

## 二、全量持久化数据复核与处置清单（含保留/封存裁决）

| 数据对象 | 所属功能与去留状态 | 核查结论 | 本批处置 |
| --- | --- | --- | --- |
| `album/album.sqlite3` | 相册（保留 C） | 原随 `album/` 裸拷，无快照一致性与 sha256，且受预算截断 | **纳入 `EXTRA_DBS` + `_add_dir` 跳过受管库与副文件** |
| `repair-room/repair.sqlite3` + `files/` | 维修室（保留 B） | WAL 模式库与附件全漏备；同目录含敏感 `pairing-code.txt` 与 `codex-home/` | **库进 `EXTRA_DBS`，仅 `repair-room/files` 进 `EXTRA_DIRS`，敏感文件排除** |
| `theater_system_logs.db` | 小剧场（保留 C） | 有界请求日志库（100/窗、总量 2000，已剥媒体），漏备 | **纳入 `EXTRA_DBS`** |
| `theater_lorebooks.json`、`theater_presets.json`、`theater_director_notes.json`、`theater_user_personas.json`、`theater_rp_settings.json`、`theater_avatars/` | 小剧场（保留 C） | 原仅备 `theater_personas.json`，属半套备份 | **全套纳入 `EXTRA_FILES` / `EXTRA_DIRS`** |
| `visitor-lounge.sqlite3` | 访客会客室（保留 C） | 位于 `AionsHome-Visitor-Lounge/data/`，漏备 | **纳入 `EXTRA_DBS`，按 `connor_uploads` 同模式区分正式/隔离路径** |
| `taobao.sqlite3` | 逛淘宝（`F-33` 豁免） | 退出维护但明确要求保留历史库（36 KB） | **纳入 `EXTRA_DBS` 仅作历史数据保护，不恢复功能维护** |
| `agent_delegation/delegation.sqlite3` + `config.json` | 委托外部 Agent（保留 C） | 备份清单已有，但 `restore_backup.py` 漏登 | **单一来源收口后自动补齐恢复前备份、锁检查、副文件清理与校验** |
| `screenshots/` | 监控截屏（保留 C） | `backup_attachments._ROUTES` 已统计覆盖率，但 `EXTRA_DIRS` 漏登 | **纳入 `EXTRA_DIRS`** |
| `widget_control_state.json`、`xhs_lite_config.json`、`spicy_board_games.json`、`gift_thumbnails/`、`english_corner_audio/`、`cacl/`、`billiards/` | 保留功能（B/C） | 无凭据的小体量用户状态或情感素材，漏备 | **分别纳入 `EXTRA_FILES` / `EXTRA_DIRS`** |
| `music_station/` | 点歌台（保留 B） | 含用户本地上传音频（63 MB） | **置于 `EXTRA_DIRS` 末尾（最低预算优先级）** |
| `lounge_friends.json`、`study_coread_oauth*.json`、`lounge-context-bridge.key`、`form_vault.dpapi`、`lan-devices.json`、`security_access/`、`repair-room/pairing-code.txt` | 凭据/密钥/鉴权（含 `F-35`） | 含敏感密钥、OAuth、DPAPI 或设备鉴权信息 | **明确排除，严禁入明文备份包** |
| `fund_config/cache.json`、`home_assistant_*.json`、`ghost_forest/`、`qq_social/media/`、`phone_screens/` | 封存功能（`F-31`/`F-32`/`F-37`/`F-39`/`F-85`） | 退出维护、空目录/缓存或含潜在凭据；`chat.db` 表与 `qq_social/social.db` 照常留存 | **不恢复维护，不新增冗余备份项** |
| `memory-sky/data/sky.json`、各类 `*_tts_cache`、`chat_thumbnails`、`amap_usage.json`、`antigravity_models.json`、`automatic_task_status.json`、`table_*.json` | 派生视图/可再生缓存/旧落盘回退 | 非权威源或已迁入 `chat.db`（`table_games` 写口已进主库） | **不纳入，避免无意义膨胀** |
| `AIONSHOME_LIFE_DIARY_ROOT` 外部 Obsidian 目录 | 生活日记（保留 B） | 位于仓库与 `DATA_DIR` 外部的独立笔记库 | **不在本机 `backup_service` 职责边界内（由外部笔记库自身备份）** |

---

## 三、改动文件明细

- [aion-chat/backup_attachments.py](../aion-chat/backup_attachments.py)：新增 `VISITOR_LOUNGE_DB` 与 `visitor_lounge_db_path()` 路径路由（正式布局走 `AionsHome-Visitor-Lounge/data/`，隔离恢复/测试走目标目录内），同步规范 `connor_uploads_dir()` 路径解析。
- [aion-chat/backup_service.py](../aion-chat/backup_service.py)：补齐 `EXTRA_DBS` / `EXTRA_FILES` / `EXTRA_DIRS`；`_snapshot_database` 连接超时提升至 15s；新增 `_extra_db_source_path()` 与 `_managed_db_arcnames()`，`_add_dir()` 自动跳过受管库及 `-wal`/`-shm`/`-journal` 副文件；可选库快照失败写入 `manifest["skipped_dbs"]`。
- [aion-chat/scripts/restore_backup.py](../aion-chat/scripts/restore_backup.py)：`STATE_FILES` 与 `_DB_FILENAMES` 直接复用 `backup_service.EXTRA_FILES` / `EXTRA_DBS`；`backup_current()` 对 SQLite 库改用在线快照（保留未刷盘 WAL，坏库/占位字节回退原样复制）；`verify_bundle()` 拦截同名重复成员；`_find_locked_db_files()` 与 `extract_bundle()` 统一覆盖 `-wal`/`-shm`/`-journal` 与旁路库路径；`restore()` 增加主库与所有已恢复 `EXTRA_DBS` 的 `mode=ro&immutable=1` + `PRAGMA quick_check` 完整性校验及 `skipped_dbs` 告警输出。
- [aion-chat/test_backup_service.py](../aion-chat/test_backup_service.py)：新增 `BackupRestoreSafetyTests`（8 项双向回归用例，全在隔离临时目录执行）。
- [docs/optimization-backlog.md](../docs/optimization-backlog.md)：更新已关闭事项表，并在 §11 正式登记 B4/B5 冻结决策与 B7 按收益拆分原则。
- [docs/release-and-rollback.md](../docs/release-and-rollback.md)：同步备份范围与恢复后辅助库校验说明。

---

## 四、实际验证范围与门禁结果

> 以下全部在独立 worktree 的隔离临时目录执行，未触碰 `aion-chat/data/` 真实用户数据。

- **定向回归（`scripts/run-tests.ps1 -Name ...`，共 5 个模块、95 例通过、0 失败、0 跳过）**：
  - `test_backup_service`：**54 通过、0 失败、0 跳过**（13.28s；含原有 46 例 + 新增 `BackupRestoreSafetyTests` 8 例双向备份/恢复安全回归）
  - `test_agent_delegation`：**10 通过、0 失败、0 跳过**（6.22s）
  - `test_automatic_task_status`：**5 通过、0 失败、0 跳过**（2.88s）
  - `test_future_letters_integration`：**12 通过、0 失败、0 跳过**（27.51s）
  - `test_scene_migration`：**14 通过、0 失败、0 跳过**（51.89s；覆盖备份切点 `BackupCutPointTests` 与 `rollback_guard`）
- **独立命令行端到端冒烟（临时目录子进程实跑）**：
  - `backup_service.create_snapshot()` 生成含 `chat.db`、`album/album.sqlite3`、WAL 模式 `repair-room/repair.sqlite3` 与 `theater_lorebooks.json` 的备份包；
  - `scripts/rollback_guard.py --target HEAD --bundle <zip>` 退出码 `0`（确认 `format: 1` 与最低读者校验兼容）；
  - `aion-chat/scripts/restore_backup.py --bundle <zip> --target <tmp> --no-backup-current` 退出码 `0`，输出 `已校验辅助数据库（2 个）：album/album.sqlite3, repair-room/repair.sqlite3`，且目标目录无残留 `-wal` 文件；当 `--target` 指向当前运行中服务的数据目录时，8080 端口守卫正确拦截（退出码 `1`）。
- **工程门禁**：
  - `scripts/guard-check.py --staged`：两笔提交均通过（0 处新增违规，无私有路径/凭据/裸连违规）。

---

## 五、未验证事项与剩余风险

1. **未对现役 `aion-chat/data/` 执行真机备份/恢复演练与 NAS WebDAV 上传/取回实测**：遵守不碰真实用户数据红线，首份正式新包的实际体积、预算命中情况与 NAS 同步结果需合入重启后按常规备份周期核对。
2. **未运行全量测试或 `release-check.py` 跨子系统快测套件**：本批未修改聊天业务核心、前端静态资源、会客室业务代码与 Android 代码，仅覆盖了全仓所有引用 `backup_service`/`restore_backup`/`backup_attachments` 的 5 个测试模块、CLI 端到端冒烟及 `guard-check.py --staged`。
3. **`MAX_BUNDLE_BYTES`（512 MB）预算边界风险**：新增的 `music_station/` 已放在 `EXTRA_DIRS` 末尾以保护高优先级聊天与相册附件；若未来 `uploads/`、`album/`、`voice_keepsakes/` 持续增长导致接近 512 MB，尾部低优先级目录会被预算截断（但所有 `EXTRA_DBS` 与 `EXTRA_FILES` 不受媒体预算限制，始终保证入包）。
4. **凭据/外部资产边界**：`lounge_friends.json`（含 `visitor_key`）、`study_coread_oauth*.json`、`form_vault.dpapi`、Windows 凭据管理器中的 NAS 凭据及外部 Obsidian 日记库均不在明文 zip 备份包内，换机或灾备恢复后需按原配置重新导入或单独保管。
5. **`digest_anchor.json` 非原子写与 SQLite 日志模式现状**：本批按边界未改动聊天写路径与 `db_connection.py`（维持 `journal_mode=delete` 红线），相关长期评估仍留存 `docs/optimization-backlog.md` §3。

---

## 六、合流前独立复审（2026-12-23）

复审对象 `b230b4d`、`befe847`（基线 `2255612`，`main` 未前进）。清单单一来源、受管库不被目录裸拷、恢复前 WAL 安全备份、副文件清理与重复成员拦截均核实成立。以下问题已在复审提交中修复，上文第二节表格中 `xhs_lite_config.json` 的处置以本节为准。

| 问题 | 影响 | 修复 |
| --- | --- | --- |
| `xhs_lite_config.json` 被新加入 `EXTRA_FILES`，但它存有小红书登录 `cookie` 与 `target_xsec_token` | 与本批“凭据不入明文包”的约束相反，新包会把登录态带到本地和 NAS | 撤出清单，测试改为断言不入包；换机影响写入恢复文档 |
| 媒体超出 512 MB 预算或读取失败时 `_add_dir` 静默跳过，预算用尽后直接 `break` 不再看后续目录；可选库快照失败只写 `skipped_dbs`，结果仍报“备份完成”、任务状态记成功 | 不完整的包与完整包无法区分 | manifest 新增 `media_budget`、`media_omissions`（按目录记个数与字节）、`incomplete_reasons`；`SnapshotResult.warnings` 进摘要；自动备份记 `partial`；恢复时提示“这份备份不完整” |
| 包内库完整性校验在覆盖目标之后才做；复制直接写目标文件 | 坏包或中途复制失败时，目标已被部分覆盖却返回失败；配合 `--no-backup-current` 无法回退 | 覆盖前在临时目录校验 manifest 登记的库（坏了整体拒绝）；先把全部文件复制为目标旁临时文件，失败即清理并报“目标目录未改动”，全部就绪后逐个 `os.replace`，旧副文件在替换前一刻清掉 |
| 恢复会写正式会客室库，但只检查 8080 端口；会客室是独立进程（8001/8002），一键关闭不会停它 | 会客室空闲无句柄时，运行中的会客室库被直接替换 | 包内有会客室库且目标为正式目录时，按会客室 `config/visitor-lounge.toml` 端口检测，在监听则拒绝 |
| 旧 `format: 1` 包缺新增受管库与状态文件时，目标现有文件原样保留但无任何提示；旧包随目录裸拷的 `album/album.sqlite3` 不做校验 | 恢复结果混入不属于备份时间点的文件，使用者看不出来 | 恢复输出列出“备份包未包含、目标现有文件保持原样”的项；未登记的旧版裸拷库校验不过只警告，不阻断主库恢复 |

台账：`B4/B5` 冻结与 `B7` 按收益拆分的登记与 B2 回执结论一致；补记了原挂靠 B4/B5 的顺手项（豁免清单 `F-32` 场外求助钩子、Codex 工作区能力按身份判断）改按 B7 小批评估，`maintenance-exemptions.md` 原文待用户确认后同步。非阻断项（`settings.json` 等混合配置内的接口密钥随包、回退旧恢复工具读新包、单文件写包中途失败的半截条目）登记在 `docs/optimization-backlog.md` §12。
