---
name: cli-coder
description: >-
  当用户要求把后端核心、独立模块、算法逻辑或 Bug 修复外派给 Codex CLI（默认）或 Kiro CLI 在独立 git worktree 中编写，并由主 Agent 负责审阅 diff、前端整合与合回主线时使用。
  统一通过 scripts/cli_delegate.py 管理独立 worktree、路径白名单、数据隔离与 guard-check 质检。
---

# 独立 Worktree 外派编码工作流（Codex CLI / Kiro CLI）

将编码任务交给外部 CLI（默认 **Codex CLI**，可随时切 **Kiro CLI**），在隔离 `git worktree` 中完成实现与增量单测，再由主 Agent 独立审阅、做前端/主线整合与提交。

## 角色边界与铁律

1. **一写一审，防“球员兼裁判”**：
   - 外派 **Codex** 写代码时，由**主 Agent** 负责独立审阅 diff 与合线，不再让同一个 Codex 自审。
   - 外派 **Kiro** 写代码时，主 Agent 审阅整合后，若是大改动可再按需调 `codex-review` 做独立交叉复核。
2. **禁止直写主工作区**：一律通过 `D:\AionsHome\.venv\Scripts\python.exe scripts\cli_delegate.py` 自动在 `D:\Temp` 下创建独立 `git worktree`，严禁让外部 CLI 直接修改 `D:\AionsHome` 主工作区或 `aion-chat/data/`。
3. **白名单最小化**：派发前必须明确列出 `--allow-paths`（仅放开本次任务需要新建/修改的后端或测试路径，支持以 `/` 结尾的目录前缀），把前端页面与主线合入留在主 Agent 侧统一把关。
4. **先审后合，按路径提交**：脚本运行结束后主 Agent 必须先读 `worktree.patch` 与改动源码、确认无越权和回归，再按路径将审定文件合回主工作区、补前端与 `?v=` 同步、跑增量单测与 `scripts/guard-check.py`，最后按路径显式 `git add` / `git commit`（严禁 `git add -A`，严禁自动 `git push`）。
5. **用完即清**：合回主线后运行 `--cleanup <worktree>` 清理临时 worktree，避免遗留孤立目录。

## 标准四步操作

运行前统一设置临时目录环境变量：

```powershell
$env:TEMP='D:\Temp'; $env:TMP='D:\Temp'
```

### 1. 准备任务交接单（`task.md`）

在 `D:\Temp\` 下写入本次任务的清晰契约（目标、接口签名/输入输出、错误与隔离边界、需对齐的同类调用点、验收标准）。

### 2. 派发给 Codex（默认）或 Kiro 执行

```powershell
# 默认派给 Codex（gpt-6.2-sol / high）
D:\AionsHome\.venv\Scripts\python.exe scripts\cli_delegate.py `
  --engine codex `
  --base-ref HEAD `
  --task-file D:\Temp\task.md `
  --allow-paths aion-chat/memory_thoughts.py aion-chat/routes/memory_topics.py aion-chat/test_memory_thoughts.py `
  --test-cmd "powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Name test_memory_thoughts -Quiet"

# 派给 Kiro（默认 auto 模型，可按需传 --model claude-opus-5.5 / claude-sonnet-5.5，已自动开启 --trust-all-tools）
D:\AionsHome\.venv\Scripts\python.exe scripts\cli_delegate.py `
  --engine kiro `
  --base-ref HEAD `
  --task-file D:\Temp\task.md `
  --allow-paths aion-chat/memory_thoughts.py aion-chat/test_memory_thoughts.py `
  --test-cmd "powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Name test_memory_thoughts -Quiet"
```

- 首次派发可先加 `--dry-run` 预演查看生成的 `prompt.md` 与命令。
- 若第一轮审阅发现局部问题需要返修，传入 `--worktree <上一轮输出的 worktree 路径>` 即可在原 worktree 上续修，无需重拉。同一根因问题最多自动返修两轮（新样例/边界/变体计入同一轮次，禁拆分、重编号或换引擎重置计数）；两轮仍未通过须停止自动返修并升级用户裁决（细则见 `reviews/BRIEF-TEMPLATE.md`）。

### 3. 主 Agent 审阅、整合与合线

1. 检查脚本输出的 `status`（须为 `PASS`，主工作区改动为空、`forbidden_hits` 与 `out_of_scope` 为空、`guard-check` 退出码为 `0`）。
2. 阅读 `worktree.patch` 与相关源码，按 `reviews/BRIEF-TEMPLATE.md` 的复审原则独立核查（除边界校验、双库/数据隔离、异常兜底与同类调用方一致性外，一并看需求/入口贯通、胶水代码、成本与必要性及测试有效性），问题按四档裁决（`阻断交付` / `建议本次修复` / `可以延后` / `接受现状`）。
3. 审定通过后，将目标文件合回主工作区，按需完成前端整合与 `?v=` 同步；若整合引入改动、冲突或依赖/环境变化则在主工作区定向补跑增量单测（worktree 内已有可信通过证据且未变的测试直接采信、不机械重跑），跑 `scripts/guard-check.py --paths ...`，再按路径显式提交。

### 4. 清理临时 worktree

```powershell
D:\AionsHome\.venv\Scripts\python.exe scripts\cli_delegate.py --cleanup <worktree_path>
```
