# AGENTS.md — Riverfold（小家 / 历史名 AionsHome）工程协作说明

面向在本仓库改代码的 Agent，人也可以读。

## 项目身份与工作环境

- 正式名称：Riverfold
- 中文名称：小家
- 历史名称：AionsHome
- GitHub 仓库：以当前 Git remote 为准（`upstream` 保留原项目）。
- 现役小家：`D:\AionsHome`
- 架构实验室：`D:\AionsHome-arch-lab`
- 兼容边界：本地目录名（`D:\AionsHome`）、子目录名（`aion-chat/`、`AionApp/`、`AionsHome-Visitor-Lounge/`）、数据库名（`chat.db`）、环境变量前缀（`AIONSHOME_*`）、内部模块标识与 API 路径保持不变，勿擅自批量重命名。

## 架构路线 B（2026-12-18）

保留现役产品，在独立 worktree 和短期分支逐域替换底层；暂停新家完整等价迁移。架构实验室和 6A 提供经过验证的约束、故障样例，不另养一套产品或权威数据。先复用现役正确实现，保留客户端契约；每片以隔离合成数据验证正常、失败和重放，接管后删除被替代路径并用测试防回退，不长期双写。未经授权不接生产、合并或部署。

## 这份文件的边界

- 只讲**工程约定**：职责边界、怎么跑、怎么改、哪里别动、核心红线与协作流程。
- 详细运行背景与模块架构说明见 [docs/architecture-notes.md](docs/architecture-notes.md)；用户可见功能用法见 `aion-chat/README.md` 与 `aion-chat/docs/`。
- `aion-chat/GEMINI.md` 是给 Gemini CLI 的人设与行为规则（保持角色扮演），**不是**给编码 Agent 的工程指令。做代码改动时不要切换到角色扮演。
- 长期/后期优化待办清单见 [docs/optimization-backlog.md](docs/optimization-backlog.md)，不在本文件堆叠需求池；除非用户明确要求，不要擅自开工远期项目。
- **文档最小化与单一权威来源**：同一规则或事实只保留一个权威来源，能用代码、类型或测试保证的不再另建平行规范文档，不为普通小改动额外生成报告文件。

## 角色与决策边界（先问清单 vs 直接做）

- **先问清单（涉及以下动作必须先停下来向用户确认）**：
  - 动 `aion-chat/data/` 真实数据或修改 `chat.db` 表结构；
  - 停服或修改启停脚本（`*.bat`、`scripts/stop-*.ps1`、`restart-home-qq.ps1`）；
  - 修改 `AGENTS.md` 等全局工程规则文件；
  - 更改页面整体视觉风格或主视觉方向（先出 2~3 版样稿给用户挑，细节配色/间距/修样式直接做）；
  - 跑任一套件的全量测试（包括不带有效过滤条件的 `run-tests.ps1` 或三套件全量回归）；
  - 任何对外发送消息（QQ / 外部接口 / 公开平台）；
  - 新增或修改密钥、凭据、权限、付费接口配置。
- **直接做清单（清单之外且目标明确时一路做到位）**：
  - 纯技术实现选型、明确需求的开发与修 Bug、补增量单测、跑 `scripts/guard-check.py`、顺手更新 `?v=`、按路径显式 `git commit` 并在排查私人信息后推送当前分支。
  - 不中途反问“要不要继续”，不把纯技术细节丢给用户选；做到可验证结果再一次性汇报。
  - 只做目标需要的，不顺手加多余功能、无依据的开关/兜底或冗余说明文字（已有真实数据、数据库与静态资源缓存兼容边界除外）。
  - **工程基础设施小改（受先问清单约束）**：施工中遇到重复性阻力、测试/环境/工具缺陷或易复发错误时，优先做低成本、可复用的治本小改而非临时绕行。仅当范围明确、风险低、收益明显且不影响当前交付时可直接实施，须**独立提交、独立验证**，严禁削弱测试、门禁或安全约束；若涉及大范围、跨模块、收益不确定或会明显拖慢当前任务，不顺手开工，改记入 `docs/optimization-backlog.md`（含问题、证据与建议）留待决策。
- **汇报与文案约定**：
  - 汇报用大白话、先给结论，默认包含：**做成什么变化（使用者能看到什么）→ 需不需要运行 `重启小家与QQ.bat` / 怎么试 → 增量测试与质检结果 → 分支、Commit ID、推送及部署状态**；不主动贴冗长命令、排查过程和文件名堆砌，用户追问再展开。
  - 聊方案和取舍时先给明确推荐，只讲对日常体验、进度、成本和风险的影响。
  - 界面文案、提示与更新日志写给日常使用者看，不堆内部实现术语和多余次要标签。

## 项目地图

| 位置 | 作用 |
| --- | --- |
| `aion-chat/` | 主服务：FastAPI + SQLite + WebSocket，端口 8080 |
| `aion-chat/routes/` | HTTP / WS 路由（约 87 个模块） |
| `aion-chat/static/` | 前端页面，原生 JS，无框架、无打包步骤 |
| `AionApp/` | Android WebView 外壳（Java） |
| `AionsHome-Visitor-Lounge/` | 独立的访客会客厅服务，有自己的 `pyproject.toml` 与 `tests/` |
| `AionPet/` | 桌宠素材与 manifest |
| `public/` | 公共静态素材，约 86 MB |
| `vendor/` | 离线安装用的 wheel 包，离线安装脚本依赖它 |
| `scripts/` | 运维与质检脚本 |

## 环境与启停

- Python 3.11，虚拟环境在 `.venv/`（**不在仓库内**，需先跑 `一键安装环境.bat`）。
- 启动：`一键启动.bat`；停止：`一键关闭AionsHome.bat` 或 `scripts/stop-aionshome.ps1`；地址：`http://localhost:8080`。
- **⚠️ 改完代码要用 `重启小家与QQ.bat` 才会真正换进程**：`一键启动.bat` 走 `restart-home-qq.ps1 -StartOnly`，8080 已在监听时**既不杀旧进程也不启新进程**（症状：新能力开关报 `unknown capability`，新路由 404）。换完进程后核对 `GET /api/capabilities` 与进程 `CreationDate`。
- 不要直接在终端跑 `restart-home-qq.ps1`（`Start-Process -RedirectStandardOutput` 会让父进程挂住不退出），用 `.bat` 走正常路径。

## 测试

### 施工策略：默认增量，跑全量前先跟用户确认

- **大改动收尾或发版前**：在仓库根目录运行 `& .\.venv\Scripts\python.exe scripts\release-check.py`，一次查守卫、静态版本、私有路径及凭据，并运行 `-Profile fast`。以退出码 `0` 为通过；失败、缺环境或未执行都不能放行。这不是全量测试，也不会推送或重启。[运行版本与回退说明](docs/release-and-rollback.md)。
- **改哪里就只跑哪里**：优先跑被改模块自己的单测 + 直接相关的回归测试（`-Name test_xxx` 最快；跨模块改动要跑遍直接 `import` 它的模块测试）。
- **发现问题再扩范围**：定位到问题后再扩大到受影响的上游 / 下游。
- **禁止擅自跑全量**：日常执行 `scripts/run-tests.ps1` 必须带有效的 `-Name` 或 `-Filter`，只跑直接相关的测试。仅在用户明确授权后才跑全量。**“要提交了”不算理由**，提交前验收是核对 diff、文件名与跑 `scripts/guard-check.py`，不是重跑全量测试。
- **测试证据复用（写完即测，不无故重跑）**：具备可信证据且经 `git diff` 与依赖关系确认被测代码、依赖、测试条件及运行环境无实质变化的结果，默认直接采信；不因换 Agent、开新会话、进复审或无关文件变更而自动重跑。仅在相关代码变更、涉及关键安全边界、证据不足、测试存在非确定性或出现新风险时定向补跑；耗时测试启动前须确认能提供尚未获得的验证价值，无新增价值不执行。
- **多 Agent 并行期间避开全量测试**：主工作区会被其它会话 / 工作树同时写入，前端断言容易受别人未提交改动干扰。排查失败先在干净 worktree 上对比 `HEAD` 复现归因。

- **默认精简输出、统一 UTF-8**：优先用测试脚本，它会设好 `PYTHONIOENCODING=utf-8` 和 PowerShell 的 UTF-8 输出编码，只保留套件汇总与简短失败信息。pytest 默认用 `-q --tb=short --disable-warnings`；排障需要完整日志时才加 `-VerboseOutput`。必须绕过脚本直跑 Python 测试时，先设 `$env:PYTHONIOENCODING='utf-8'`，并保留精简输出和测试数据隔离。
- **如实汇报结果与证据诚实**：最终报告须区分**直接采信的既有证据、本轮新增实跑结果、源码阅读与尚未验证事项**；交付时用 1～2 句话说明本轮实际运行的测试命令（长命令可略去固定启动前缀）和实际通过、失败数量，有跳过、未匹配到用例或未运行的范围须明确指出，不得把计划或未验证推断报成已完成。质检通过不等于业务测试通过，**严禁通过放宽或修改测试断言口径来掩盖问题**。

### 测试资产、演进验证与独立复验

- **测试资产沉淀**：施工、修复和独立审核中产生的有价值的反例、故障注入与演进测试应随代码纳入自动化测试体系并提交，不得仅留在临时目录或会话中。
- **缺陷回归**：发现真实 Bug、改核心业务判断逻辑或被 Review 打回后，优先保留能复现该问题的最小回归测试（覆盖核心路径与关键异常）或 `scripts/guard-check.py` 守卫，防止同类问题再次出现；纯文案、简单样式或不涉及业务判断的边缘交互不硬凑单测，仍须核实界面并同步 `?v=`。
- **架构演进验证**：涉及核心架构改造时，选取代表性的未来需求在隔离环境中进行演进压力测试，保留可复用的测试及验收标准。
- **独立复审与复验**：独立复审优先检查测试设计、断言有效性、覆盖范围与原始证据，不机械复现施工方全部测试，仅按上文证据复用原则在有风险或代码变更时定向补跑；整改后必须原样复跑受影响的原有测试，**不得通过放宽断言、删除测试或 mock 掉关键链路来获得通过**。
- **测试维护与分层**：复用现有测试设施（`run-tests.ps1`、`test-profiles.json`），避免重复测试、脆弱断言及过度建设；区分日常快速回归（`-Profile fast` / 定向 `-Name`）与专项深度验证（`-Profile slow` / 专项定向），不要求每次小改动运行全量测试；测试必须使用隔离数据与环境，不污染真实数据，不产生非必要的模型调用费用。
- **按对象选测试手段**：纯算法与独立规则用轻量单元测试；数据与核心业务优先跑真实逻辑、隔离 SQLite 与真实文件读写（空库可复用 `sync_test_db.SyncDbSeed` 底稿，建库、迁移、启动与备份恢复类用例除外）；前端交互优先加载正式页面在真实浏览器里验证（如 `test_chat_initial_conversation_browser.js`，归 `-Profile browser`，改到对应页面时用 `-Suite js -Filter <文件名>` 定向跑）。可以控制时间、事件顺序、外部依赖与故障边界，但不替换掉要验证的核心链路；完整隔离实例只用于关键跨模块旅程。尽量不依赖无关实现细节、局部变量名和大段源码切片，有实际价值的结构检查与可控异步测试照常保留。

定向测试示例（从仓库根目录按本次改动选用，不必全跑）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Name test_reply_timing
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Suite pytest -Filter test_asset_manifest
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Suite js -Filter test_message_notifications
```

| 用法 | 说明 |
| --- | --- |
| 默认 | 只跑 Python（stdlib `unittest`） |
| `-Suite pytest` | 由 pytest 收集匹配文件里的用例，不要求显式导入 pytest；排除由 unittest 套件运行的 `unittest.TestCase` |
| `-Suite js` | 只跑 JavaScript（Node 24 内置 `node:test`）；找不到 Node 会报错并返回非零退出码 |
| `-Suite all` | unittest + pytest + JavaScript |
| `-Name test_reply_timing` / `-Filter "test_theater*"` | `-Name` 仅筛 unittest；`-Filter` 按不带扩展名的文件名筛选所选套件，支持通配符 |
| `-TestTimeoutSeconds` / `-SuiteTimeoutSeconds` | 单用例超时（默认 120s，覆盖 Python 与 `node --test`）与单套件/分片墙钟超时（默认 600s）；超过 15 个文件的长套件在未指定 `-ChunkSize` 时默认按 12 文件自动分片隔离 |
| `-ChunkSize N -CheckpointDir <dir> [-Resume]` | 按 N 文件分片隔离执行、逐片落盘结果与原始日志、支持基于内容与参数指纹的有效性校验和断点续跑（无法确认有效或上次未通过时自动重跑） |
| `-PreflightOnly` | 仅校验目标套件的运行环境依赖（Python/pytest/Node 24+/Playwright/JDK） |
| `-VerboseOutput` / `-Quiet` | 查看完整日志 / 保留旧用法，默认已精简 |
| `-FailFast` | Python 套件在首个失败后停止；`-Suite all` 有套件失败时不再运行后续套件，不会中止已启动的 JS 套件 |

### 测试运行稳定性与生命周期红线

- **强制超时与进程清理**：所有测试子进程调用（`subprocess.run`/`check_output`）必须显式设置合理 `timeout`；通过 `scripts/run-tests.ps1` 运行测试时，超时、非守护线程泄漏与异常退出一律计入失败，不得视为通过，严禁以删用例、弱化断言、盲目拉长等待或吞异常来消绿。进程清理口径：`run-tests.ps1` 单套件/分片超时与 `release-check.py` / `cli_delegate.py` 超时均以 `taskkill /PID ... /T /F` 清理子进程树；`test-runner-python.py` 单用例超时会先尽力终止可枚举的派生子进程再以退出码 `124` 退出（强隔离 Job Object 见待办清单）。
- **断点续跑有效性**：`-Resume` 仅在检查点包含匹配的有效性指纹（覆盖被测源码、目标测试文件及引用的测试辅助文件、运行器、配置与依赖声明、运行时与运行参数）且上次结果为通过时才复用；任意依赖变化、指纹缺失或上次失败均自动重跑，禁止复用失效结果。
- **异步与替身生命周期**：测试内创建的后台 `asyncio.Task`、非守护线程与轮询计时器（如 `setInterval`）必须在当前测试的 `patch` 作用域结束前显式等待完成或取消清理；等待后台事件时须带超时并感知后台任务提前异常退出，防止死等。
- **普通单测与集成测试分层**：普通单元测试必须补齐外部 CLI/网络/服务边界替身，不得无意触发真实外部进程或远端调用；浏览器/真实集成测试统一归入独立入口（如 `-Profile browser`）并由预检确认依赖。
- **独立 worktree 可复现隔离**：独立工作树统一用 `scripts/worktree.py`（`create` / `init` / `status` / `remove`）创建、初始化共享依赖（`.venv` 联接、`local.properties`、`sherpa-onnx-1.13.8.aar` 硬链接或复制）与安全清理（先摘联接，防误删主仓库 `.venv`）；测试统一经由 `scripts/run-tests.ps1` 执行（自动预检依赖、使用 `aionshome-tests-*` 与独立 `CODEX_HOME`、并清理继承的 `GIT_CONFIG_*` 污染）；`fast` 与定向 `-Suite python|pytest|js` 启用零用例文件拦截（`slow`/`browser` 存量 32 个裸 assert JS 脚本待迁）；长套件默认自动分片，跨中断续跑可显式配合 `-CheckpointDir` 与 `-Resume`。

- **pytest 环境**：`pytest` 已装进 `.venv`，且 `vendor/` 已包含 `pytest-9.2.0-py3-none-any.whl`。
- **规模与基线**：当前约 349 个 `test_*.py` + 143 个 `test_*.js`（`aion-chat/`）。历史有一小批随页面演进产生漂移的既有失败用例，排查时对照 `HEAD` 区分是否本次引入。
- **手工脚本勿改名**：`simulate_home.py` / `simulate_outside.py` 带 `__main__` 守卫只能手动执行，不要改回 `test_` 前缀。
- **测试数据与临时目录完全隔离**：`config._is_test_process()` 与 `run-tests.ps1` 的 `AIONSHOME_DATA_DIR` 会把 `DATA_DIR` 重定向到临时目录，优先使用非系统盘 `D:\Temp`（C 盘空间紧张；手动跑测试脚本也请先设 `$env:TEMP='D:\Temp'; $env:TMP='D:\Temp'`）。
- **勿裸连 `sqlite3.connect(config.DB_PATH)`**：测试进程里的临时库还没有 schema，需先 `await init_db()` 并走 `database.get_db()`（守卫：`guard-check.py` `bare_sqlite_db_path`）。
- **图片合并测试窗口**：测试窗口已放宽到 2.0s，避免慢机器假失败。

### Android 真机验收

- 涉及 Android 聊天、附件、媒体播放、UI、缓存等真机验收时，优先复用独立包名（`com.aion.chat.acceptance`）的「小家验收」APK，通过隔离测试实例完成验证；不随意切换现役 App 的连接地址，不重复建设同类测试入口。
- **UI 施工与真机视觉验收默认用浅色**：日常截图前确认实际页面是浅色，换测试地址后重新核对；优先用小家现有白天/黑夜切换，不覆盖正式 APK 的主题或用户偏好。改动主题切换、系统主题跟随或公共视觉样式时，补验受影响的深色场景。
- 仅服务端或 Web 前端变更时，优先切换测试地址；涉及 Android 原生代码变更时，按需重新构建验收 APK。
- 验收包不能替代生产推送等被禁用原生服务的专项测试。
- 操作方法统一参见 [scripts/device-visual/README.md](scripts/device-visual/README.md) 和 [scripts/android-acceptance.ps1](scripts/android-acceptance.ps1)。

## 数据安全（最重要）

- `aion-chat/data/` 是本机**真实聊天记录、记忆与照片**。严禁重置、清空、迁移或顺手整理；实验先复制到临时目录。
- `aion-chat/data/chat.db` 改动任何 schema 前先备份，并在副本上验证。
- 严禁把 `data/` 内容、附件缓存（如 `.codex-attachments/`）、日志、`.env`、证书或凭据提交进 git（守卫：`guard-check.py` `forbidden_paths`）。

## 退出维护与适配豁免

- **单一清单：[docs/maintenance-exemptions.md](docs/maintenance-exemptions.md)**（不在本文件重复名单）。清单内功能的专属实现默认豁免主动阅读、审计、修复、新架构/接口/居民/前端适配、专属测试修复及专门拆除/封存（其专属退化或专属测试失败原则上不阻塞正常施工；若自然形成低成本清理机会可顺手处理，不得扩范围）。**不可豁免**：共享基础设施、现役功能与数据/备份完整性、应用构建/启动/部署、不引入新安全问题或有害外部副作用；共享测试不得整体豁免，不得借豁免掩盖现役回归。仅在改动触及上述边界时按需查阅相关项，不要求每次施工逐项核对或汇报全部清单。

## 改代码的约定

- 注释与用户可见文案用中文，代码标识符用英文。
- 页面保持 HTML / CSS / JS 分离；共享样式与工具放 `common.css` / `common.js`。
- **UI 与审美按需遵循 [docs/ui-ux-guide.md](docs/ui-ux-guide.md)**：新增或修改页面入口、交互、文案或样式时阅读该文档（纯后端及微小文案调整不加美工流程）。新建普通子页默认在 `<html>` 声明 `data-page-theme="subpage"` 接入公共双主题审美基准；日常生活页与重点体验页在设计前须同步阅读 [docs/design-preferences.md](docs/design-preferences.md)；新增或大改用户可见页面时须完成桌面与手机的实际截图自审（覆盖新增重要弹窗，主题按上文验收约定，可按需用 `scripts/device-visual/page-shot.js`）。
- **高频常驻、低频进菜单**：新增可见入口前先确定挂载位置与触发手势，次级操作默认收进长按 / 右键 / `…` 菜单，禁止往消息气泡旁平铺裸文字按钮或使用原生 `alert`/`confirm`/`prompt`。
- **外派前端写死规格**：通过 `cli-coder` 等外派涉及前端的改动时，任务书必须明确入口位置、触发方式与复用的既有 CSS 类名/变量，不让模型自由发挥 UI 落点。
- **先复用、顺手整合（保持各板块体验一致）**：
  - **复用自觉，先找现成再动手**：新增功能前，主动识别已有同类能力，明确复用对象与层次。优先共享数据源、公共接口、业务逻辑及适宜的组件，保持各板块样式、文案口径和交互习惯一致。不得将复制代码后独立维护视为功能复用。确有必要独立实现时，应说明差异及设计依据；同时避免为了复用而引入不必要的抽象与耦合。
  - **改功能时顺手收口共同架构**：修改或重写功能时，顺便看一眼同类板块是否存在重复实现；若本次改动本来就触及多处且边界清晰，顺手抽成共享模块/共享组件一起整合（涉及核心大文件保留原处兼容导出），避免越改越散；但不要借机把与本次目标无关的老页面大面积推倒重写。
  - **外部能力接入收敛边界**：引入外部依赖或模型/服务能力时，适配代码集中在明确边界，只负责协议与数据转换，不在各业务模块散落供应商特判，也不让外部实现接管人格、记忆与世界状态的权威语义；不为少量复用引入沉重依赖或独立服务。
- **环境可迁移，不硬编码机器路径**：核心逻辑不绑定特定机器路径或部署位置，本机环境差异收敛到配置与环境变量（如 `AIONSHOME_*`、`data/*.json`）。
- 新接口放 `routes/`，不要继续往 `main.py` 堆。
- **改了 `static/` 下的 js / css，要顺手 bump 引用处的 `?v=` 版本号**（`YYYYMMDD-<sha256[:6]>`，运行 `scripts/bump-static-versions.py`，已按 LF 规范化计算哈希并保留原换行符以消除 `core.autocrlf` 误报）：不 bump 会导致浏览器与 Android WebView 继续吃旧缓存。Android 端仅 `common.js` / `common.css` / `video-call.js` 有本地副本，`chat.js` / `chatroom.js` 等走服务端，bump `?v=` 即可生效（守卫：`guard-check.py` `static_version_sync`）。
- **巨型核心文件渐进式拆分与整合**：`static/chatroom.js`（~357 KB）、`static/chat.js`（~302 KB）、`routes/chatroom.py`（~241 KB）、`routes/chat.py`（~235 KB）以及超过 100 KB 的 `window_toc.py`、`autonomy.py`、`ai_providers.py`、`memory.py` 严禁做冒险的“一次性整文件重写”，但在日常改功能或修 bug 时应顺带观察是否触及清晰可复用的模块边界（如私聊/聊天室共用逻辑、纯算法/存储/索引核与路由/WS 壳分离）；若正好涉及，优先把对应职责渐进抽离或整合到独立小模块，并在原模块保留向后兼容导出，避免继续往大文件堆代码。同时注意 `aion-chat/_ondemand_tts_backup/` 为旧版本备份副本，排查和搜索时勿误改。

### 改全、交付核实与守卫检查

- **动手前列全同类一起改**：改动涉及成对结构时必须一起核对——「私聊（`chat.js`/`routes/chat.py`）vs 聊天室（`chatroom.js`/`routes/chatroom.py`）」「PC 网页 vs 手机端 / Android WebView（含本地副本 `common.js`/`common.css`/`video-call.js`）」「43 对同名模块（`X.py` vs `routes/X.py`）」「界面文案与文档旧说法反搜（“暂无/仅支持/旧入口”等）」。给 B 补齐 A 的能力时，先用 `git grep` 找出 A 的全部落点照单补齐，不改的说明理由（`docs/maintenance-exemptions.md` 内退出维护功能的专属实现默认豁免）。
- **交付前照用户用法走一遍**：涉及界面改动时，除单测外须从真实入口打开页面核实（桌面与手机视口、按钮交互、接口真实返回），重启服务后核对 `/api/capabilities` 等实际响应。
- **纠错转机械守卫**：每次被用户指出或 Review 打回的问题，优先沉淀为 `scripts/guard-check.py` 机械检查或最小回归单测（历史存量记入 `scripts/guard-baseline.json` 欠账，新代码零容忍）；已由检查守住的规则在本文件只留一句话并标明检查项；回归沉淀、演进验证与独立复验纪律见上文「测试资产、演进验证与独立复验」。
- **提交前跑一次质检**：`D:\AionsHome\.venv\Scripts\python.exe scripts\guard-check.py --staged`（或 `--paths <本次改动文件>`）。

## 已知结构陷阱（动手前先确认路径）

1. **43 对同名模块**：`aion-chat/X.py` 与 `aion-chat/routes/X.py` 并存（如 `chatroom`、`kitchen`、`schedule`、`voice`、`xhs_lite`），通常业务逻辑在根目录、路由在 `routes/`。
2. **巨型核心文件勿做整文件重写**：`routes/chat.py`、`routes/chatroom.py`、`static/chat.js`、`static/chatroom.js` 及百 KB 级核心文件应保持局部修改或按清晰边界渐进拆分，勿为了美化代码一次性推倒重写；行数与 `innerHTML` 计数也不应单独作为重构依据。`aion-chat/_ondemand_tts_backup/` 为旧版备份目录，勿误当现行代码修改或纳入索引。
3. **并行会话写入主工作区（严禁 `git add -A`）**：仓库同时存在设计与其它会话工作树，主工作区常有他人未提交产物。提交前必须 `git status` 逐文件核对，**按路径显式 `git add`**；推送前用 `git add -A --dry-run` 核对。

## 当前不要做的三件事

1. **不要把 `vendor/` 移出 git**：离线安装依赖它；需先有替代方案并在干净 Windows 断网环境完成验证。
2. **不要改 SQLite 日志模式或 `synchronous`**：目前 `db_connection.py` 为 `journal_mode=delete`，切 WAL 前须先在 `chat.db` 副本上完整验证并发读写、在线备份与强杀恢复。
3. **不要改 `/static/*` 缓存策略**：Android 侧已有 SHA-256 清单校验与本地缓存，需先实测冷启动和二次打开下载量再决策。

## 核心运行红线（完整架构见 [docs/architecture-notes.md](docs/architecture-notes.md)）

1. 关掉 `monitor_enabled` 时严禁插入监控卡片与广播 `monitor_alert`（不查 `cam_check`）。
2. 统一走 `context_blocks.py` 三通道；`CTX_TRANSCRIPT` 仅允许由 `context_builder.py` 构造唯一读法说明，历史消息只写 `_timeline_sender`（守卫：`guard-check.py` `ctx_transcript_guard` + `test_cli_prompt_channels.py`）。
3. CLI 热会话只复用于带 `_conv_id` / `_room_log` / `_room_id` 的主聊天；自主醒来与工具二次回复必须走一次性干净进程。
4. 记忆防重走 `memory_coverage.py` 按来源消息 ID 登记，勿用向量相似度判重；Seeky 旧「记忆整理」保持封存不动；`digest_anchor.json` 备份须与 `chat.db` 成对。
5. 生活日记（`life_diary.py`）与 `post_sentinel` 禁止合并；测试严禁碰真实 `D:\obvault`（用 `AIONSHOME_LIFE_DIARY_ROOT` 隔离，守卫：`guard-check.py` `private_info_leak`）。
6. 本机高危接口必须走 `local_http.py::require_local_request` 强校验回环与 `Origin`；共读室局域网/公网地址只放 `data/coread_door.json` 或环境变量，严禁写进仓库。
7. 前端共享契约：`splitUserBubbleParts()` 改动须同跑私聊 / 聊天室 / 独白三个 JS 测试；不得破坏 `test_system_logs.js` 的源码切片标记（守卫：`guard-check.py` `system_logs_slice_markers`）。

## Review 协作协议

- 多 Agent 互相 Review 统一用单一 JSON 台账 `reviews/<date>-<scope>.issues.json`、模板 [reviews/BRIEF-TEMPLATE.md](reviews/BRIEF-TEMPLATE.md) 与标准库脚本 [scripts/review_ledger.py](scripts/review_ledger.py)（`list` / `todo` / `seal` / `check` / `stats`）；复审原则（入口贯通、胶水代码、成本收益、证据复用与四档交付裁决）以 [reviews/BRIEF-TEMPLATE.md](reviews/BRIEF-TEMPLATE.md) 为唯一权威来源。
- **四角色严格边界**：Review 方只登记/复现/交付前 `seal`；复核方只核实/升级 `verified`/更新证据（高危与声称已修项必须亲自复现）；修复方只改代码并推 `status`→`fixed`、填 `commit`/`fix_note`（严禁改描述字段、`_locked_snapshot`/`locked_digest` 或顺手重构）；裁决方由用户处理 `needs-human`。
- **取码与隔离**：已提交改用 `git show <hash>:<path>` 取码；测试/核验脚本开头在 import 业务模块前设 `AIONSHOME_DATA_DIR` 到临时目录，并**同时断言 `config.DATA_DIR`、`config.DB_PATH`、`database.DB_PATH` 均在临时目录内**。
- **大工程开工前双盲出方案 & 界面文案顾问**：见 [reviews/QUICK-PROMPTS.md](reviews/QUICK-PROMPTS.md) 第 2、3 节。
- **外派独立模块强制用独立 `git worktree`**：接口明确、不碰页面的独立后端/算法模块派给其他 Agent 时，默认用 `scripts/worktree.py`（`create` / `init` / `status` / `remove`）开独立 worktree 开发并安全清理（禁止直接 `shutil.rmtree` 含共享 `.venv` 联接的目录），由主 Agent 审 diff + 跑 `guard-check.py` + 增量单测后再合回主线，避免多人同时写主工作区互相踩脚（口令见 [reviews/QUICK-PROMPTS.md](reviews/QUICK-PROMPTS.md) 第 4 节）。
- **自动调用 Codex 独立审阅（防“球员兼裁判”）**：一律走 [scripts/codex_review.py](scripts/codex_review.py)（或触发工作区 Skill `/codex-review`，见 [.agent/skills/codex-review/SKILL.md](.agent/skills/codex-review/SKILL.md)），禁止手写提示词或夹带引导语，严禁改写/删节 Codex 原始结论，写台账后必须通过工作区越权检查与 `review_ledger.py check`。

## Git 提交、推送与回滚

- **一个独立功能或修复配一次提交**：`"<type>: <中文一句话>"`（`feat` / `fix` / `refactor` / `docs` / `test` / `chore`），方便单笔精确回滚。正式交付前检查完整性与颗粒度，可整合同一问题的试错/整改提交，保留有独立价值的历史记录；不为整洁重写已交付的 `main` 历史。
- **按路径显式 `git add`**：严禁 `git add -A`。提交前逐文件核对 `git status`，绝不裹进别人的在制品或私人/大文件。
- **提交与推送节奏**：施工中可自主做本地提交，无需每次立即推送；**任务完成、阶段性交付、跨 Agent 交接或需远端复审**时，通过必要检查（含下方私人信息排查）后主动提交并推送当前分支，无需等提醒。完工简要报告分支、Commit ID、推送及部署状态。
- **推送前必须排查私人信息**：核对 `git diff origin/main..HEAD`，严禁包含公网/内网穿透或组网地址端口、真实聊天/记忆/日记原文、本机私人路径、照片、`.env`/凭据。
- **回滚优先 `git revert <hash>`**：不要 `git reset --hard`。若回滚涉及 `database.py` 表结构先备份 `chat.db`；回滚后提醒运行 `重启小家与QQ.bat` 并留意前端 `?v=` 版本号。
