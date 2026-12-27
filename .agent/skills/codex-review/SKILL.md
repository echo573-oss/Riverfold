---
name: codex-review
description: >-
  当用户要求让 Codex 独立审阅代码、复核修复、按台账复验、或审计某段提交区间时使用。
  强制通过 scripts/codex_review.py 的无偏置固定模板、工作区越权检查与台账防篡改校验执行，防止“球员兼裁判”。
---

# Codex 独立审阅与台账校验工作流

## 防“球员兼裁判”五条铁律

1. **禁止手写提示词或自拼命令**：一律调用 `D:\AionsHome\.venv\Scripts\python.exe scripts\codex_review.py`，禁止直接运行 `codex exec` 或向 Codex 传递任何主观引导说明。
2. **只传客观结构化参数**：仅允许使用 `--mode`、`--before-ref`、`--after-ref`、`--ledger`、`--baseline-ref`、`--issues`、`--paths`、`--update-ledger`、`--model`、`--effort`。脚本不会注入台账里的 `fix_note`。
3. **先提交再送审**：发起前确认待审代码与（若适用）台账更新已按路径显式提交；禁止让 Codex 直接读取脏工作区代替提交快照（避免混入并行会话改动）。
4. **原文照录汇报**：向用户汇报时，必须将输出中 `===== CODEX 原始结论 =====` 到 `===== CODEX 原始结论结束 =====` 之间的内容**原封不动**展示给用户（禁止删改、弱化或替 Codex 找补），并同时附带 `review_ledger.py check`、`guard-check.py`、`prompt.md` 路径与校验结论。
5. **不越权提交或推送**：只有当 `scripts/codex_review.py` 退出码为 `0` 且允许落库台账时，才按路径显式执行 `git add -- <ledger>` 与 `git commit`；严禁 `git add -A`，严禁自动 `git push`。

## 三种模式标准调用

运行前统一设置临时目录环境变量，避免占用系统盘：

```powershell
$env:TEMP='D:\Temp'; $env:TMP='D:\Temp'
```

### 1. 按台账复核已修条目（`verify`）

```powershell
D:\AionsHome\.venv\Scripts\python.exe scripts\codex_review.py `
  --mode verify `
  --ledger reviews\<台账>.issues.json `
  --before-ref <修前提交> `
  --after-ref <修后含台账提交> `
  --baseline-ref <封存基线提交> `
  --update-ledger
```

- 可用 `--issues AH-YYYYMMDD-01 AH-YYYYMMDD-02` 指定子集；省略时自动复核台账内所有 `status == "fixed"` 条目。
- 仅审核但不改台账时，去掉 `--update-ledger`（自动切回 `-s read-only`）。

### 2. 对大改动建立 / 追加审阅台账（`audit`）

```powershell
D:\AionsHome\.venv\Scripts\python.exe scripts\codex_review.py `
  --mode audit `
  --before-ref <base_hash> `
  --after-ref <dev_hash> `
  --ledger reviews\<YYYY-MM-DD>-<scope>.issues.json `
  --update-ledger
```

### 3. 日常小改动只读抽查（`quick`）

```powershell
D:\AionsHome\.venv\Scripts\python.exe scripts\codex_review.py `
  --mode quick `
  --before-ref <base_hash> `
  --after-ref <dev_hash>
```

- 默认模型为 `gpt-6.2-sol`，默认推理强度为 `high`；用户要求更深度复核时可加 `--effort xhigh`（或 `--model <模型名>`）。
- 需要预演查看生成的中性提示词时可先加 `--dry-run`。

## 多轮退回处理

- 若 Codex 复核后仍将某些条目退回或保持 `open`，先确认 `codex_review.py` 的防篡改校验通过，按需提交最新台账并把 Codex 原文结论完整呈现给用户，由用户决定继续修还是先收口，不要擅自反复静默循环或修改 Codex 的判定。
- 同一根因问题最多自动整改两轮（新样例/边界/变体计入同一轮次，禁拆分、重编号或换 Agent 重置计数）；两轮后仍未通过须停止自动整改并升级用户裁决，等待期间可继续推进不受影响的工作（细则见 `reviews/BRIEF-TEMPLATE.md`）。
