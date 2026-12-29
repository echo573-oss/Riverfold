# 发布、回退与恢复

## 发版前后各核对一次

1. 在仓库根目录运行 `& .\.venv\Scripts\python.exe scripts\release-check.py`。四项都通过、退出码为 `0` 才算过门禁；环境缺失或没实际跑的检查也算失败。它检查当前工作区，凭据扫描另查暂存代码，不会发布或重启服务。
2. 在运行小家的电脑打开 [运行版本](http://localhost:8080/api/runtime-version)，记下 Git 提交号、实际库版本和静态清单版本。发版并按原流程重启后再打开，核对提交号与预期一致，库版本与 `db_schema_expected` 一致，静态资源有改动时确认清单版本已变化；最后刷新页面检查关键操作。

`git_commit` 是进程**启动时**记录的提交，不会随之后的 Git 操作改变。`git_tracked_changes_at_start: true` 表示启动时有已跟踪文件未提交，提交号不能完整代表运行代码。库版本是主库当前的 SQLite `user_version`；静态版本是服务当前提供的客户端清单，不代表手机已清掉旧缓存。任一来源读不到显示 `null`，接口返回 HTTP 503；库比代码新或旧时会显示两个不同的版本，不把它们写成一样。

## 只退代码，还是恢复数据？

| 情况 | 怎么做 |
| --- | --- |
| 只改了界面或逻辑，没有迁移库结构，也没有改变旧代码读取的数据格式 | 确认工作区干净，用 `git revert <要撤销的提交>` 新建回退提交。不要重置 Git，也不用恢复备份。过门禁后按原流程重启，核对版本和相关功能。 |
| 升级改了库结构或数据格式，旧代码不兼容；或无法确认兼容性 | **不要让旧代码直接打开新库。** 先找升级前与目标代码配套的备份，在临时目录确认可恢复；确认不兼容时，回退代码要和恢复这份备份一起做。没有可用备份，或不能接受丢失备份之后的新记录，先停在这里，优先修复当前版本。 |

## 回退或恢复前先核对兼容版本
主库除了 `user_version`，还记录“还能安全读取这份数据的最低代码结构版本”（`schema_meta.min_reader_schema`）。成员表回填只写与旧规则等价的成员，最低读者仍是 3，旧代码可读；一旦有人加入或离开聊天室，或开出第一间新居民单聊，最低读者升到 4，结构版本 3 及更早的代码打开这份库会把离开期间的消息给错人看或冒用成员身份。旧代码不认识这个标记，自己挡不住，所以选回退版本或恢复备份之前先在仓库根目录运行：
```powershell
& .\.venv\Scripts\python.exe scripts\rollback_guard.py --target <要回退到的提交> --db aion-chat\data\chat.db
& .\.venv\Scripts\python.exe scripts\rollback_guard.py --target <要回退到的提交> --bundle <备份包.zip>
```
退出码 `0` 才能继续；`2` 表示不兼容，只能改选不低于最低读者版本的代码，或在隔离副本上演练后另行决定，不要删新数据换绿灯。结构版本 4 起的代码启动时也会拒绝要求更新读者的库，恢复工具同样会拒绝这类备份。只读核对不打开聊天内容。

新居民只登记在数据目录的 `residents.json` 里，它与库里的成员、署名和新居民记忆成对：备份与恢复都带上它，缺了它引用新居民的房间会被拒绝。新居民的记忆（作用域为规范 ID）和 `resident:<ID>` 覆盖登记不改变最低读者版本，结构版本 4 起的读者只按原两人的作用域取数。
## 真要恢复时

1. 找到升级前的 `aion-chat/data/backups/aionshome-backup-*.zip`，对照日期与 `manifest.json`。先恢复到新的空临时目录，例如从仓库根目录运行（替换包路径）：

   ```powershell
   & .\.venv\Scripts\python.exe aion-chat\scripts\restore_backup.py --bundle 'D:\备份\升级前备份.zip' --target 'D:\Temp\aionshome-restore-check'
   ```

2. 核对工具输出的完整性、消息计数、辅助库校验结果和附件缺失提示，确认副本结构版本能配合目标代码。聊天库与同一份备份的 `digest_anchor.json` 必须成对，不能从不同日期拼；`backup_service.py` 会通过 SQLite 在线快照纳入受管辅助库（含 `album/album.sqlite3`、`repair-room/repair.sqlite3`、`theater_system_logs.db`、`taobao.sqlite3`、`visitor-lounge.sqlite3` 等）并排除专用凭据与密钥文件；但 `settings.json` 里的模型接口密钥、`mcp_servers.json` 可能带的令牌仍随包，备份包本身要按含密钥的私密文件保管。`restore_backup.py` 在改动目标目录前先校验包内数据库，坏库或复制失败时目标保持原样；替换时清理旧 `-wal`/`-shm`/`-journal` 副文件。
   - 输出出现“这份备份不完整”时，说明备份时有数据库快照失败或媒体超出 512 MB 预算、读取失败，`manifest.json` 的 `incomplete_reasons`、`skipped_dbs`、`media_omissions` 记有目录与个数；自动备份的任务状态记为“部分完成”。这类包不能当完整备份用。
   - 输出出现“目标目录现有文件保持原样”时，说明旧包没有这些库或状态文件，恢复后它们仍是恢复前的版本，不属于备份时间点。
   - 停服后一次只运行一个恢复任务。替换阶段出错会自动退回受管数据库、副文件和配置，不回退所有媒体；`pre-restore-*` 是另外留存的恢复前副本。如异常中断或回退失败留下 `.restore-pending`，主服务会拒绝启动、备份与再次原地恢复也会被拦截。请保留整个现场（含该目录），改用同一备份向新的空目录恢复并核对，再停服整套换入；不要直接删标记或把暂存的部分原件当作完整备份。独立会客室需另外保持停服。
3. **正式恢复前先确认会覆盖哪些数据及能接受丢失到哪个时间点。** 确认后按原流程停服务；备份包带会客室库时还要先停会客室（它是独立进程，一键关闭不会停它，工具检测到其端口在监听会拒绝恢复）。另外保留当前库、锚点和附件完整副本，再用同一工具恢复到明确指定的正式数据目录；不要使用 `--no-backup-current`，不要趁服务运行时覆盖数据库。恢复后启动小家，检查运行版本以及最近的聊天、记忆和附件。
4. **换机或灾备恢复**：备份包不含凭据和本机密钥，需另行保管并手动放回：NAS 凭据（Windows 凭据管理器）、`lounge_friends.json`、`lounge-context-bridge.key`、`study_coread_oauth*.json`、`xhs_lite_config.json`（小红书登录 cookie，缺失时小红书功能需重新登录配置）、`lan-devices.json` 与 `security_access/`（本机设备授权，换机后按原流程重新授权）、`repair-room/pairing-code.txt`、`AionsHome-Visitor-Lounge/.env`（会客室库里的加密字段只能用原 `.env` 的主密钥解开）；`form_vault.dpapi` 绑定原机 Windows 账户，换机后无法解密。外部 Obsidian 生活日记库由其自身备份。

门禁不读取已识别的私人附件、图片、日记和备份内容；不证明历史提交从未出现过凭据。依赖锁、离线安装和真机回归不在这里一并验收。
