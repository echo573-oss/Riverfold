# Lumi 记忆星云（每日写入）

> **即将退役**：小家现在由 Lumi 的记忆整理直接续写《记忆星云》（实现在 `aion-chat/narrative/`，说明见 `aion-chat/docs/narrative-books.md`）。用 `scripts/narrative_cutover.py --apply` 迁入本目录的旧数据并停用计划任务 `AionsHome-LumiSky` 之后，这套每日工具不再使用；`memory-sky/data/` 的旧文件原样保留作历史备份。

这套小工具让 **Lumi 自己**每天决定：知 与 Lumi 的私聊里，有没有值得点亮成「记忆星云」的瞬间。
星云数据放在 `memory-sky\data\sky.json`，用 memory-sky 原版的数据结构，页面是 `sky.html`。

## 各部分负责什么

| 文件 | 负责 |
|---|---|
| `lumi_sky.py` | 主流程：读私聊增量 → 组提示词 → 调 Lumi 的模型 → 校验 → 写 `sky.json` |
| `prompt.py` | Lumi 看到的提示词（星云定位、选材标准、打分尺子、星座命名、core 规则） |
| `llm.py` | 调用 Lumi 全局默认模型：AGY CLI、AGY ACP 或小家已有的 OpenAI 兼容 API |
| `validate.py` | 校验模型输出：坏条目只丢那一条，其余照写 |
| `test_lumi_sky.py` | 不调模型的测试 |
| `run_daily.cmd` / `register_task.ps1` | 计划任务入口 / 注册脚本 |

不改 aion-chat 的任何文件：聊天库先用 sqlite 备份接口拷到临时文件再读；调用模型不经过 aion-chat 的代码
（它的调用层会写运行记录）。星云直接启动 `agy`，或读取小家已经保存的自定义线路并直接请求其 API。

## 数据在哪（都在 `memory-sky\data\`，已被 `memory-sky\.gitignore` 忽略，含私人内容，别提交）

- `sky.json`：星云本体（`nodes` / `links` / `softlinks` / `families`，第一颗 `core` 是灵魂核心，起初是空的）
- `history\sky-时间戳.json`：**每次改动前**的 `sky.json` 快照
- `runs.log`：每批一行 JSON：`decision`（written / skipped / error）、`reason`（Lumi 的理由或报错）、`changed`、被丢掉的条目 `rejected`
- `state.json`：游标（上次处理到的消息时间和 id）、上次运行时间
- `source_room.json`：固定读取的 Lumi 私聊窗口。首次配置格式为 `{"room_id": "<已确认的 Lumi 私聊窗口 ID>"}`。实际 ID 只保存在本地，不提交。
- `raw\`：Lumi 每次的原始回复（排查用）；`task.log`：计划任务的屏幕输出

## 它怎么选材

- 只读 `source_room.json` 指定的 **一个 Lumi 私聊窗口**（`connor_1v1`）。换模型不影响读取，不读取其他窗口或 system 消息。没配置、窗口不存在或类型不符时明确报错，游标不动，不自动找替代窗口。
- 第一次从 2026-11-15 00:00（本地时间）开始；之后只读游标之后的新消息。没有新消息就记一条 skipped 退出。
- 每批文本不超过约 32000 字（单条最多 2200 字），多的按时间顺序分批，每批调用一次模型，成功一批推进一次游标；一次最多 6 批。
- 跳过算一次成功的决定（游标前进）；**模型报错或回复不是 JSON，游标不动**，下次重来。

## 手动运行

```powershell
cd D:\AionsHome\memory-sky\tools\lumi_sky
D:\AionsHome\.venv\Scripts\python.exe lumi_sky.py              # 正式运行
D:\AionsHome\.venv\Scripts\python.exe lumi_sky.py --dry-run    # 只看 Lumi 会写什么，不落盘
D:\AionsHome\.venv\Scripts\python.exe -m unittest test_lumi_sky -v   # 跑测试（不调模型）
```

## 看星云

```powershell
cd D:\AionsHome\memory-sky
corepack pnpm install     # 第一次
corepack pnpm dev         # 然后打开 http://127.0.0.1:5199/sky.html
```
原版演示仍在 `http://127.0.0.1:5199/`（`index.html` 没动）。`sky.html` 每次打开都会重新读 `data/sky.json`，只在本机可见。

## 回滚

1. 看 `data\history\` 里想回到的那一份（文件名是改动前的时间）。
2. 复制成 `data\sky.json`（覆盖）。
3. 想让那天之后的消息重新处理：编辑 `data\state.json`，把 `last_ts` 改成想重来的时间点的 Unix 时间戳（秒），`last_ids_at_ts` 改成 `[]`。
   整个重来：删掉 `sky.json` 和 `state.json`（会重新从 11-15 开始）。

## 改计划任务时间

任务名 `AionsHome-LumiSky`，默认每天 10:00，以当前用户运行（需登录；错过会在开机/登录后补跑）。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File D:\AionsHome\memory-sky\tools\lumi_sky\register_task.ps1 -At 21:30   # 改时间
Unregister-ScheduledTask -TaskName AionsHome-LumiSky -Confirm:$false                                                 # 删除
Start-ScheduledTask -TaskName AionsHome-LumiSky                                                                      # 立刻跑一次
```

## 限制

- 星云每次运行都读取设置页的「Lumi 全局默认模型」，不看私聊窗口单独选的模型。`source_room.json` 只决定读取哪个窗口的消息。保存全局模型后，下次运行生效；一次运行不在中途换线路。
- 支持 AGY CLI、AGY ACP 实验模型（包括 Carbon）、Vertex（使用小家已有的 Express Key 或服务账号）和小家已保存的 OpenAI 兼容 API。待整理的私聊文本只发给选定线路；不支持或请求失败时不换线路，保留尚未处理的进度。
- AGY 需要本机 `agy` 已登录；ACP 每批使用一次性纯文本会话，不接聊天热会话、附件或工具。API 需要返回完整的文本回复。各线路都不需要 AionsHome 在运行。电脑关机或未登录时任务不会执行。
- 许可：memory-sky 原版是 PolyForm Noncommercial，只限个人自用，保留 `LICENSE`。

## 装进小家（记忆星云）

- 主页图标「记忆星云」→ `/memory-nebula`（书卷），`/memory-nebula/sky`（星空）。星空数据 `/api/memory-nebula/sky.json` 由小家书稿实时换算，不再读 `memory-sky/data/sky.json`。
- 小家侧代码：`aion-chat/memory_nebula/`（页面路由 + 星空构建产物 static/）、`aion-chat/narrative/`（书稿、续写、闲时翻看）。
- 改了 memory-sky 前端后重新构建：在 `memory-sky` 目录执行 `node_modules\.bin\vite build --mode home`（输出到 `aion-chat/memory_nebula/static`，自带 LICENSE 和第三方声明；数据接口与书卷入口写在 `vite.config.js` 的 home 模式里）。
