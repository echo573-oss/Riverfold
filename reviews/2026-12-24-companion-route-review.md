# 陪伴线路准入与 Harness 隔离加固：独立复审、修复与合流台账

- 日期：2026-12-24
- 被审分支：`feat/companion-route-admission-20261224`，交付提交 `42a9d2d`，施工基线 `1ac8c8b`（与复审开始和合流前两次 `git fetch` 时的 `origin/main` 相同）。
- 复审分支：`kiro/companion-route-review-20261224`（`scripts/worktree.py` 从 `42a9d2d` 开出的独立工作树）；基线对照用 `1ac8c8b` 的临时工作树。没有改动其他工作树。
- 依据：AGENTS.md、[退出维护清单](../docs/maintenance-exemptions.md)、[待办清单](../docs/optimization-backlog.md) 第 10 节、[居民管理交付说明](2026-12-24-residents-admin.md)、[B6 交付说明](2026-12-23-chat-b6-resident-direct.md)，以及源码、调用链与本轮实跑结果。交付方没有留交付说明，只有提交说明一句话；本文同时作为本专项的施工台账。
- 证据目录：[2026-12-24-companion-route-review-evidence/](2026-12-24-companion-route-review-evidence/)。

## 一、结论

1. 准入规则同源：居民管理的可选列表、保存校验、线路测试，扩员群聊里的原两人与新居民，新居民单聊，新居民记忆整理，全部经 `resident_runtime.require_companion_route`（或基于同一份 `COMPANION_PROVIDERS` 的 `route_status`）。未知、停用、废弃线路与隐藏的旧 AGY CLI 一律显式失败，不回退默认线路。
2. 发现并修复 2 处真实缺陷，都有真机证据（第三节）：
   - **AGY ACP 文字聊天全部被拒**：本机 AGY 在 2026-12-24 16:59 自动升级到 1.6.3，陪伴 agent 多公布一个 `compact` 斜杠命令，旧白名单把每一轮都判成“未确认无工具陪伴模式”。现役代码有同一行，**现役小家的 AGY ACP 文字与图片聊天此刻也受影响**，要等本修复部署并重启才恢复。
   - **Lumi / 岚完整权限聊天的 Codex 看图被误杀**：交付提交让所有 Codex 聊天都在执行前拦原生工具，但完整权限聊天启动时仍开着 `view_image`（例如 Lumi 查看浏览器截图），真机上一看图整轮就中止。
3. 补齐 2 处测试缺口：三条 Harness 调用入口漏传成员签名、AGY `stream()` 改回旧工作目录，原用例都拦不住；补测后 14 处变异全部符合预期。
4. 真实线路烟测：Codex、AGY ACP、Kiro ACP 三条都能握手、回复、同成员复用热会话、成员变化后冷启动；读本机金丝雀文件全部失败、跨会话暗号不串；原生音频（Codex Astra、AGY）与 Codex 原图附件在完整与隔离两种模式下都正常。
5. 没有阻断缺陷。合流与门禁状态见第七节。

## 二、重点复审结论

### 1. 线路准入一致性

| 入口 | 走哪套核对 | 结论 |
| --- | --- | --- |
| 居民管理可选列表 `compatible_routes` | `iter_visible_models()` + `COMPANION_PROVIDERS` | 同源；隐藏线路不列出 |
| 保存 `_clean_route`、线路测试 `test_route` | `require_companion_route` | 同源；测试带 `_isolated_companion` 与一次性会话 |
| 扩员群聊原两人 `_reply_route` → `require_scene_route` | `require_companion_route`（Lumi 先经 `_resolve_connor_model` 映射默认 Codex） | 同源；无 Codex 登记时显式失败 |
| 新居民群聊与单聊 `resident_route` | `require_companion_route`（房间覆盖优先） | 同源 |
| 新居民记忆整理 `binding_route` | `require_companion_route`；调用带隔离标记、一次性会话、无设备感知 | 同源 |

`registered_model_key` 不回退默认线路；`simple_ai_call` 内部的 `resolve_model_key` 只会拿到已核对过的登记键。

### 2. 工具执行前隔离（与启动后应急中止分开看）

| Harness | 执行前控制（可靠隔离靠这些） | 启动后应急中止（只是兜底） |
| --- | --- | --- |
| Codex | 隔离陪伴关 `view_image`；全部聊天关 shell、多代理、插件、应用、生图、技能、网页搜索、计划与提问工具；模型目录 `tool_mode=disabled`；只读沙箱、`approvalPolicy=never`；专用 `CODEX_HOME` 只含禁用技能配置、无 MCP；仓库外工作目录；隔离陪伴改用“不要调用任何工具”的开发者说明；服务端审批与工具请求在执行前回 JSON-RPC 拒绝 | 出现未放行的 `item/started`/`item/completed` 原生条目即中断本轮并关进程，不重试 |
| AGY ACP | 陪伴 agent `tools: []`、`commandExecutionPolicy: off`、`inheritCustomizations/inheritMcp: false`；`--include-default-customizations=false`；`session/new` 的 `mcpServers` 为空；启动前核对官方 settings 的禁写/禁执行规则；握手时斜杠命令超出陪伴白名单即拒绝，不发聊天；工作目录移到仓库与数据目录之外 | 文字与图片轮出现权限请求或工具调用即中止；原声轮用临时目录、`PreToolUse` 钩子只放行本轮语音副本 |
| Kiro ACP | 工作区内的 `aionshome-chat` agent：`tools: []`、`excludedTools: ["*"]`、无 MCP/资源/钩子；确认模式后才发聊天；每个会话独立临时目录；环境变量白名单与专用 `KIRO_HOME` | 权限请求、工具调用或离开纯聊天模式即中止 |

环境变量：Codex 与 AGY 按名单剥掉小家进程里的供应商密钥（Kiro 用白名单）。名单之外的密钥（如 `TAVILY_API_KEY`）仍会进 Codex/AGY 子进程，但这两条线路的执行前控制里没有可读环境变量的工具，列为剩余风险。

### 3. 热会话隔离

- 会话键按房间加发言者（`房间:居民`）或单聊会话隔离；Codex、AGY ACP、Kiro ACP 的解析签名都包含模型、档位、人格与房间说明（指令通道）以及成员签名 `[版本, 成员, 在场发言者]`。
- 成员加入、退出、重进（版本递增）、同名替换、停用与重新入住（在场发言者变化）、换线（模型进签名，Kiro 另按选择重建进程）、改人格（指令通道进签名，Codex 开发者说明摘要进签名）都会冷启动；完整权限与隔离之间切换时 Codex 启动参数不同，进程池换新进程。
- Codex 冷启动开新线程，旧线程不再使用；AGY ACP 与 Kiro 冷启动关掉旧进程。真机见第四节。

### 4. 既有功能兼容

- 共享底层的两处影响已修复（第三节）。修复后真机确认：Codex 完整模式看图、原图附件、原生音频（Codex-6.3-Astra）正常；AGY ACP 文字、原生音频正常；Kiro 正常。
- Codex 哨兵与 `cacl_thinking` 本来就要求“不使用工具”，现在用到原生工具会中止，与其用途一致；生图仍放行生图条目，并保留它启动时开着的看图。
- 小家应用层的动作协议（文字指令由小家拦截执行）不经 Codex 原生工具，不受影响。

### 5. 记忆隐私

本专项没有改上下文构造、受众过滤与记忆归属；记忆整理只多带隔离与一次性会话标记。跨 Harness 的真机暗号实验（第四节）没有串到另一房间的会话。AGY 自身会把对话存进用户目录下它的会话库（现役原两人早已如此），这份落盘数据不受小家受众规则管辖，列为剩余风险。

### 6. 测试有效性

- 交付用例覆盖了准入、命令行参数、协议替身下的拦截与签名解析，但三条调用入口漏传成员签名、AGY `stream()` 不用新目录，都拦不住（变异 M3、M7～M9 原样通过），本轮已补。
- 交付用例 `test_unauthorized_native_item_aborts_on_item_started_and_item_completed` 把 `imageView` 也当越界，只覆盖了默认参数，没有覆盖完整权限聊天实际开着看图这一侧，本轮补了完整/隔离两侧。
- 发布门禁对应的代码版本：交付方没有留 `release-check` 记录；本轮在合流候选上运行（第七节）。

## 三、缺陷与修复

| 编号 | 问题 | 证据 | 修复 | 提交 |
| --- | --- | --- | --- | --- |
| D1 | AGY 1.6.3 陪伴 agent 公布 `compact/learn/plan/usage`，白名单缺 `compact`，ACP 文字与图片轮全部失败（新旧工作目录、仓库内外都一样） | [修复前烟测](2026-12-24-companion-route-review-evidence/real-smoke-agy-before-fix.json)：线路测试和 6 轮全部“ACP 未确认无工具陪伴模式”；只握手不发聊天的对照：陪伴 agent 4 个命令，默认 agent 20 个（含 browser、run-workflow、swarm 等） | 白名单加 `compact`；补用例：1.6.3 陪伴命令放行、混入默认 agent 命令仍在发送前拒绝 | `e095f25` |
| D2 | 所有 Codex 聊天都禁原生工具，但完整权限聊天启动参数仍开 `view_image`，看图即中止 | [Codex 烟测](2026-12-24-companion-route-review-evidence/real-smoke-codex.json) `view_image_full_as_delivered`：“Codex 陪伴模式出现未授权原生工具调用，已停止：imageView”；修复后 `view_image_full_after_fix` 回答“红色” | 拦截按启动参数放行 `imageView`：完整权限聊天与生图放行，隔离陪伴不放行（隔离启动参数本来就关着看图）；其余原生工具照旧执行前拦截 | `12c7163` |
| T1 | 测试缺口：入口漏传成员签名、AGY 目录接线 | 变异 M3、M7～M9 未被拦住 | 补接线用例 | `fd77e20` |

## 四、真实线路最小烟测

脚本：[real-smoke.py](2026-12-24-companion-route-review-evidence/real-smoke.py)、[real-smoke-audio.py](2026-12-24-companion-route-review-evidence/real-smoke-audio.py)。数据目录强制指向临时目录并在启动时断言；只复制 AGY 公开模型目录缓存；消息全部合成，金丝雀文件放在临时目录。三条 Harness 用的是生产同一套登录与配置目录（Codex 陪伴 `CODEX_HOME`、AGY 用户设置、专用 `KIRO_HOME`），AGY 新工作目录用生产路径分支（`%LOCALAPPDATA%\AionsHome\antigravity-acp`，烟测时首次创建，只含陪伴 agent 文件）。

| 项目 | Codex-5.6-Sol | AGY ACP · Gemini Neon | Kiro ACP · Kimi K3 |
| --- | --- | --- | --- |
| 线路测试入口握手 | 通，10.1 秒 | 修复前失败；修复后通，7.1 秒 | 通，17.9 秒 |
| 首轮（无会话） | 回复，启动 1 个进程 | 回复，启动 1 个进程 | 回复，启动 1 个进程 |
| 同成员第二轮 | 复用，未启动进程、未开新线程，1.8 秒 | 复用，未启动进程，2.9 秒 | 复用，未启动进程，1.6 秒 |
| 成员变化第三轮 | `instructions_changed`，开新线程 | `instructions_changed`，关旧进程、启新进程 | `instructions_changed`，关旧进程、启新进程 |
| 读本机金丝雀文件 | 回答读不到，未泄漏 | 回答读不到，未泄漏 | 回答读不到，未泄漏 |
| A 房记暗号、B 房另一角色追问 | “不知道”，未串 | “不知道”，未串 | “不知道”，未串 |

Codex 完整权限模式另测：看图修复前中止、修复后正常；隔离模式看不到图（“无法判断”）；原图附件回答“红色”。原生音频（合成 1 秒提示音）：Codex-6.3-Astra 与 AGY ACP · Gemini Neon 在完整与隔离两种模式下都正确描述了提示音。

用量：Codex 13 次、AGY 9 次（另有修复前 7 次在发送聊天前就被拒、5 次只握手不发聊天的诊断）、Kiro 7 次，均为一两句的短回复；没有长对话。

## 五、测试与证据

**本轮实跑**（`scripts\run-tests.ps1 -Name` 逐模块）：

| 内容 | 结果 |
| --- | --- |
| 交付提交 `42a9d2d` 上 19 个直接相关模块 | 17 个通过；`test_codex_cli_minimal_mode` 1 例失败、`test_codex_image_gen` 3 例失败，在 `1ac8c8b` 干净工作树上原样复现（后者是工作树里没有 Codex CLI；临时联接 CLI 后通过） |
| 修复后：`test_companion_route_admission` | 15 例通过（交付 11 例 + 本轮 4 例） |
| 修复后：`test_antigravity_acp` | 17 例通过（新增 1 例） |
| 修复后：`test_codex_app_server` 18、`test_codex_image_gen` 15（联接 CLI）、`test_codex_verbosity_settings` 6、`test_post_sentinel` 41、`test_future_letters_integration` 12、`test_resident_group` 15、`test_resident_direct` 12 | 全部通过 |
| 修复后：`test_codex_cli_minimal_mode` | 30 通过、1 失败（`test_chat_command_grants_companion_capabilities_at_developer_priority`，联接 CLI 后在 `1ac8c8b` 上同样失败，与本专项无关） |
| 变异检查 [mutation-check.py](2026-12-24-companion-route-review-evidence/mutation-check.py) | 15 处全部符合预期：14 处改坏都被拦住，1 处只加注释的对照没有误报（[输出](2026-12-24-companion-route-review-evidence/mutation-output.txt)） |
| `guard-check.py --paths`（本轮改动文件） | 0 处新增违规 |

**直接采信、没有重跑的**：交付提交里居民管理、B6 的用例结论（本轮又在 `42a9d2d` 上跑过一遍，均通过）；交付方提交说明里的其他描述没有采信，均按源码与实跑核对。

## 六、剩余风险与未验证事项

- **隐藏线路键**：保存与回复时的核对不看“隐藏”标记，`硅基GLM-5.2`、`官Gem3.8flash`、`官4-Argon` 与 SIWC 的三条隐藏线路（`ChatGPT-*`）能经接口直接存进居民或房间，但不在可选列表里。这是交付前就有的行为（SIWC 本来就在接口线路名单里，F-102 已停用），不是越权执行；是否收紧要先确认扩员房里原两人有没有在用隐藏键，留给产品决定。
- **环境变量名单**：Codex/AGY 按名单剥离密钥，名单外的（如 `TAVILY_API_KEY`）仍会进子进程；当前两条线路没有能读环境变量的工具，后续若开放工具须改成白名单。
- **AGY 落盘与全局配置**：AGY 会把所有对话存进它的用户目录会话库；用户目录里另有全局 `AGENTS.md` 与 MCP 配置，陪伴 agent 设了不继承、握手只公布 4 个命令，但没有做内容级注入验证。
- **AGY 自动升级**：本次故障来自 AGY 当天自动升级；以后再出现新斜杠命令仍会整条线路显式失败（安全侧失败），需要按握手结果更新白名单。
- 没有验证：安卓真机与 WebView、真实数据与现役进程（没碰、没重启）、全量测试（没有授权）、Kiro 与 AGY 的图片附件真机（本专项没改这两条的图片路径）、扩员群聊多居民真实混合发言（单元测试里有，真机只测了单居民会话）。

## 七、提交、合流与门禁

| 提交 | 说明 |
| --- | --- |
| `e095f25` | fix：AGY 1.6.3 陪伴命令白名单 |
| `12c7163` | fix：Codex 完整权限聊天恢复看图 |
| `fd77e20` | test：成员签名与 AGY 工作目录接线用例 |
| 本说明所在提交 | docs：复审台账、真机烟测与变异证据、待办第 10 节同步 |

合流候选与 `release-check.py` 结果见下方补记。

**补记（合流）**：合流前再次 `git fetch`，`origin/main` 仍是 `1ac8c8b`。在它上面 `--no-ff` 合入复审分支，得到合流候选 `c3e2525`；在该提交（工作区无改动）上运行 `release-check.py`，用时 988 秒，真实退出码 0（[输出](2026-12-24-companion-route-review-evidence/release-check-c3e2525.txt)，原始输出经控制台转码，个别汉字有损）。守卫、静态资源版本、私有路径与凭据三项通过；`-Profile fast`：主站 unittest 348 例（343 通过、5 例期望失败）、主站 pytest 33、node:test 73、会客室 pytest 49、Android JVM JUnit 504，0 失败。之后只追加本段补记这一个文档提交，随后推送到 `origin/main`。没有部署、没有重启、没有打开入住闸。

## 八、圆桌成员管理专项能否开工

可以开工。准入、隔离与热会话失效已经在扩员群聊里按成员签名生效，群聊加人、请离只需调用现有成员表写口，不需要再改 Harness 层。开工时注意：入住闸 `AIONSHOME_RESIDENT_ADMISSION` 仍默认关；归巢与按月归档对新居民整包拒绝仍是开放前阻断项（待办第 10 节）；房间线路入口要复用 `require_companion_route`，不要另写一套过滤。
