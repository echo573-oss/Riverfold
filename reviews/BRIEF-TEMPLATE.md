# Review brief 模板（AionsHome Agent 间 Review 协作协议）

> 用法：复制下面的模板，把尖括号内容替换掉。派给子代理或另一个 Agent 时**整段照发**。
> 日常给用户直接复制的极简 3 步口令见：[QUICK-PROMPTS.md](QUICK-PROMPTS.md)。
> 背景与规则见 `AGENTS.md` → 「Review 协作协议（2026-11-16 立）」。

---

## 模板

```
你是独立 Code Review 复核者，任务是**复核** AionsHome 仓库（Windows, D:\AionsHome）针对台账
`reviews/<ledger>.issues.json` 里一批 issue 的修复是否**真的修好了**，以及**修复本身有没有引入新 Bug**。
**<只读模式二选一：若允许回写台账→「禁止改任何业务/测试文件（仅允许按规范更新台账），禁止 git commit/add/checkout/reset」；若纯代码只读复核→「严格禁止修改仓库内任何文件，连台账也只读」>**

## 必读前置
1. `D:\AionsHome\AGENTS.md`（工程约定：上下文三通道、数据安全铁律、测试策略、Review 协作协议）。
2. 台账 `reviews/<ledger>.issues.json` —— **只以台账里的 issue 为准**，不要另起编号。
3. 需要时读 `小F笔记/reports/` 下的原始 review 报告与修复说明（路径见台账的 review_source / fix_source）。

## 你的复核范围
- 台账中 ID 属于 <AH-xxxx-xx, ...> 的 issue。
- 文件范围：<文件清单>。
**不归你审**：<其它 issue ID / 其它文件>（其他人审，避免重复下结论）。
**与本次无关**：<例如工作区既有的无关未跟踪项或并行会话在制品，如 `=` / `downloads/` / 其它模块改动>，不要纳入。

## 取码方式（重要，别搞错）
本轮改动属于 **<已提交 / 在工作区未提交 / 混合态（基线已提交 + 局部工作区未提交）>**：
- 已提交 → 用 `git show <hash>:<path>` 取内容，**不要用工作区文件代表提交内容**（主工作区有并行会话在写）。
- 工作区未提交 → 直接读工作区文件 + `git diff -- <文件清单>`。
- 混合态 → 按目标说明区分哪些来自 `git show <hash>:<path>`、哪些来自工作区指定的未提交文件。
基准提交：<hash>。

## 怎么取 issue
1. `python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json todo` —— 看当前要处理哪些。
2. 逐条读代码 → **自己写脚本复现**（放 `%TEMP%`，不要写进仓库），确认原问题现象消失。
3. <仅当允许回写台账时> 复核确认后在台账里把该条 `status` 推到 `verified`、填 `evidence.verification` 与非空的 `evidence.cmd`/`evidence.result`。
4. **不要改 `title` / `severity` / `file` / `line` / `trigger` / `impact` / `found_by` / `fix_hint` 以及 `_locked_snapshot` / `locked_digest`** —— 这些是 Review 方定义并封存的，改了或删掉 `locked_digest` 会被 `review_ledger.py check` 判为「越权修改 / 逃避校验」。

## 重点检查
1. **声称修好的，真的修好了吗** —— 不盲信自述或通过声明，直接查源码、追踪必要上下游并独立复现；区分已验证事实、静态发现、合理推断及未验证风险。
2. **需求完整与真实入口贯通**：核查是否真正满足原始需求（有无遗漏、缩减或未经要求的扩张），是否接入真实运行入口（前后端/跨端链路、异常状态、历史数据及原有功能）；明显不合理的使用体验应主动指出。
3. **修复有没有引入新问题**：并发、事务边界、状态机中间态、异常路径与回归。
4. **架构质量与胶水代码检查**：
   - 是否从根因解决，还是靠外围补丁绕过缺陷；是否新增不必要的包装层、适配器、中转接口、特殊分支、重复判断或补偿逻辑。
   - 是否复制已有能力形成平行实现/多事实来源，或出现职责错位、隐式/循环依赖、跨模块越界。
   - 是否存在反复格式转换、状态重复存储、人工同步一致性，或只改表面入口漏掉核心逻辑/其他调用方/同类路径。
   - 是否遗留无必要的旧入口/旧配置/废弃代码，或为了“通用/扩展”引入超出实际需求的复杂度。
   - 发现胶水代码时说明成因、维护代价与更合理的处理位置；合理的外部适配与必要过渡措施不机械消除。
5. **成本与必要性复审**：判断新增功能、配置、依赖、抽象、兼容机制与测试是否有实际收益，识别过度工程化或可由 Agent 直接处理的低频管理功能；**复审提出的整改建议本身也须评估成本收益**，避免为轻微问题引入更大复杂度。
6. **测试有效性与证据复用**：
   - 核查测试是否覆盖关键行为、能否发现原问题与回归；警惕只查代码存在、字符串匹配、Mock 自洽或恒真断言，以及通过放宽断言、跳过失败、改基线或扩大豁免掩盖问题；区分新增回归、历史遗留、环境问题与偶发失败。
   - **避免无谓重跑**：在当前环境、依赖与被测代码均未改变的情况下，已具备可信通过证据、通常不会再次出错的周边测试**直接采信，不重跑**；仅对本轮改动直接相关、声称已修的原问题（升 `verified` 须确认修复有效，尽量 `mutation-tested`，仅能 `reproduced` 需写明原因）、关键安全边界或证据可疑的测试做独立验证。
7. **文档声明是否属实**：修复说明里「已修」的每一条逐一核对，夸大的直接指出。

## 问题分级与最终裁决
按真实触发条件、发生概率、实际影响、恢复难度和修复成本分成四档：
- **阻断交付**：有可信触发路径的严重功能错误、数据损坏、隐私泄露、核心需求缺失或重大回归，交付前必须处理。
- **建议本次修复**：问题真实存在、有明确使用影响，且本次处理的综合收益明显高于延后处理。
- **可以延后**：问题成立但当前影响有限，适合等待真实需求、更多证据或相关模块后续施工时处理。
- **接受现状**：理论风险、低收益优化、风格偏好及不值得承担修复成本的合理不完美，无需立项。

整改后的复审原则上聚焦原问题是否解决、修复是否引入新回归；除非发现明确的新风险，不扩大范围。允许结论为无重大问题、可直接交付，禁止为凑数量刻意挑刺或追加优化。

## 重复整改与升级裁决
- **两轮上限**：同一问题经两轮整改仍未通过复验时，停止自动整改并升级给用户裁决，不得自行启动第三轮。
- **不重置计数**：同一根因下的新样例、边界条件及变体计入同一轮次，严禁靠拆分条目、重编号或更换 Agent 重置计数。
- **升级反馈内容**：说明实际影响、两轮整改情况、未解决原因、继续投入的预期收益及是否值得继续；同时重新审视原始需求与验收标准，允许提出降低要求、接受现状、取消防护或撤销相关实现。
- **等待裁决不阻塞**：由用户决定继续整改、调整方案、接受风险或终止；等待期间可继续推进不受该问题影响的其他工作。

## 约束
- **绝对不要碰 `aion-chat/data/`**（真实聊天记录 / 记忆 / chat.db）或真实 `D:\obvault`（如涉及日记模块需同时设 `AIONSHOME_LIFE_DIARY_ROOT`）。
- 若需写 `%TEMP%` 复现脚本，必须使用 `.\.venv\Scripts\python.exe` 运行，并在脚本**开头（任何 `aion-chat` 模块导入前）**放入下面这套隔离防线（验证真实 `chat.db` mtime 前后不变）：
  ```python
  import os, sys, tempfile
  from pathlib import Path
  tmp_data = Path(tempfile.mkdtemp(prefix="ah_verify_"))
  os.environ["AIONSHOME_DATA_DIR"] = str(tmp_data)
  sys.path.insert(0, r"D:\AionsHome\aion-chat")
  import config, database
  real_data = Path(r"D:\AionsHome\aion-chat\data").resolve()
  assert Path(config.DATA_DIR).resolve() == tmp_data.resolve() != real_data
  assert Path(config.DB_PATH).resolve().parent == tmp_data.resolve()
  assert Path(database.DB_PATH).resolve().parent == tmp_data.resolve()
  ```
- **只跑增量测试，不要跑全量**（主工作区有并行会话写入，全量会产出无法归因的假失败）：
  - unittest：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Name <模块名> -Quiet`
  - pytest 模块：`-Suite pytest`；前端 JS：`node --test aion-chat/<test_xxx.js>`
  既有失败用 baseline（<baseline hash>）对比判定归属。
- **不越权改文件**：<按上方模式：严格零修改 / 仅改指定台账并在最后运行 `python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json check [--baseline-ref <hash>]` 自证通过>。

## 输出要求（中文）
1. **最终交付裁决**（先给结论）：明确标注能否直接交付、关键证据、实际影响和处理建议；允许无重大问题直接交付。
2. **确认修好的点**：怎么验证的（命令 + 结果；标注直接采信的既有可信证据）。
3. **问题清单**（按四档分级：`阻断交付` / `建议本次修复` / `可以延后` / `接受现状`）：【档位】【文件:行号】【触发条件】【实际影响】【建议修法（含成本收益）】，区分已验证事实、静态分析发现与合理推断。
4. **仍没修好 / 修得不对的点**。
5. **文档与实际不符的点**。
6. **尚需真机确认的风险**（离线验不了的，明确标出来）。
7. **收尾自证**：贴出 `git diff -- <禁止修改的文件或范围>` 为空，及 `review_ledger.py check` 结果（如改过台账）。

不要为了凑数量提无依据的意见；没发现真问题就明说，并说明你验证过的关键路径。
```

---

## 修复方 → 复核方的交接说明模板

修复方完成后**不写长篇说明文档**，直接给这一段（注意：**严禁 `git add -A`**，按路径显式提交；**代码未提交前 `commit` 留空或写未提交状态，切勿把 `base_commit` 填成修复 `commit`**）：

```
## 交接摘要（<日期>）

**基准 / 范围**：<base hash> → <当前状态：未提交 / 已提交 hash>，动了 <N> 个文件。

**已修（台账 ID → commit）**
- AH-xxxx-xx：<一句话说明怎么修的>
- AH-xxxx-xx：<...>

**明确不改**
- AH-xxxx-xx：<原因>（台账里已标 wontfix / needs-human）

**需要真机确认**
- AH-xxxx-xx：<怎么验>（台账里 status 仍是 open / fixed，evidence.verification=static-only）

**新引入的问题**（如果有，自己登记成新 issue）
- AH-xxxx-yy：<...>

**新增/改动的测试**
- <模块名>：<新增了哪条断言，锁住了哪个行为>
```

台账里 `status` 已推到 `fixed` 的 issue，复核方直接对着跑，不用重读上一轮原始报告。

---

## 常用命令

```powershell
# 看台账
python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json list
python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json todo
python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json stats

# Review 方交付台账前：锁定全部 issue 的描述字段摘要（不要交给修复方执行）
python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json seal

# 复核方收尾 / CI 校验（推荐带 --baseline-ref <封存提交hash> 防同文件快照篡改）
python scripts\review_ledger.py --ledger reviews\<ledger>.issues.json check --baseline-ref <hash>
```
