# 居民管理与线路配置：交付说明与施工台账

- 日期：2026-12-24
- 分支：`kiro/residents-admin-ui-4103e06`，从 `origin/main` @ `4103e06`（B6 合流）开出，用 `scripts/worktree.py` 建的独立工作树施工。
- 范围：给新居民补一个可视化管理入口（新增、改名、换头像、改人格、选线路、测线路、停用与重新入住），不再手改 `residents.json`。没动岚与 Lumi 的身份、配置和生活功能，没改表结构、备份格式、归巢协议和 `residents.json` 的字段；没做日记、写信、自主、细粒度授权、自动整理与记忆管理界面。没有合并 main，没有部署，没有重启现役小家，没碰真实数据。
- 依据：AGENTS.md、[B6 交付说明](2026-12-23-chat-b6-resident-direct.md) 与其复审修复提交（`a0fc107`、`a95de58`）、`residents.py` / `resident_runtime.py`、设置页现有的“自定义主模型线路”、[待办清单](../docs/optimization-backlog.md) 第 10 节、[退出维护清单](../docs/maintenance-exemptions.md)。
- 证据目录：[2026-12-24-residents-admin-evidence/](2026-12-24-residents-admin-evidence/)。本说明即施工台账。

## 一、结论

1. 设置页多了一张“🏡 居民”卡片：新增居民、改名字、换头像、写人格、选线路、测线路、停用和重新入住都在这里，改动单独保存。
2. 新居民的稳定 ID 由服务端生成（规范 UUID），改名、换头像、换线路、停用再入住都不改 ID；聊天记录、记忆按 ID 归属，始终不变。
3. 线路只能从已登记、未停用、不读写本机文件的接口线路里选（与回复时同一套核对），新线路走设置页原有的“自定义主模型线路”添加；“测试线路”发一句很短的话，出错原文里的密钥会被遮住。接口返回里没有完整 Key。
4. **入住闸**：归巢与按月归档的兼容专项还没合流，所以入住默认关着：没设 `AIONSHOME_RESIDENT_ADMISSION=1` 时只能登记为停用，页面写明原因、“入住”按钮不可点，服务端也拒绝。生产照现在的配置看不到任何新居民。
5. **群聊入口的前提不成立**（需要你决定，见第七节）：任务书说的“既有圆桌成员选择”目前不存在，群聊加人、请人离开在代码里只有测试调用（待办第 10 节第一条）。本批没有新做这个入口。新居民入住后能直接从聊天室“+ 私聊”找到；群聊可见只在隔离库里用测试与核验台把居民放进群聊后验证。
6. 验证：新增定向用例 11 例（含两位新居民的完整生命周期）和浏览器用例 2 例全部通过；9 处变异全部符合预期；隔离核验台上用真实页面走完一遍并截图；直接相关的 Python 与 JS 回归里的失败在干净的 `4103e06` 上原样复现。

## 二、使用者能看到什么、怎么试

**入口**：设置 → “🏡 居民”卡片（在“Lumi 全局默认模型”下面，点开才加载）。

- **新增**：点“＋ 新增居民”，填名字、选线路、写人格，可先点“测试线路”，再点“登记”。登记后是停用状态。
- **头像**：登记后在卡片里点“换头像”。头像存进当前皮肤（和岚、Lumi 的头像一样随皮肤走），没换时用名字首字。
- **入住 / 停用**：卡片底部的“入住”“停用”。状态行显示在住或停用、线路能不能用、在几个群聊和私聊里。
- **改名、改人格、换线路**：改完点“保存”，下一句话起生效。名字不能和你、岚、Lumi 或其他居民重名（群聊按名字点名）。
- **线路**：下拉里只有居民能用的接口线路；“添加线路”会打开同页的“自定义主模型线路”，加好后点底部“保存全部设置”，居民卡片的下拉会跟着刷新。
- **入住闸关着时**（现在的生产配置）：卡片顶部写着“紧急归巢还不支持新居民：现在可以先登记和配置，暂时不能入住”。

**停用的影响**（都复用现有机制，没有新规则）：

| 场景 | 停用后 |
| --- | --- |
| 群聊成员关系 | 不退群，成员表不变；不再被点名或轮到发言（`Roster.speakers` 本来就跳过停用的居民）。这个群仍算“有其他居民的房间”，岚与 Lumi 在里面照旧只开放聊天 |
| 正在进行的回复 | 落库前的成员核对会拒绝停用的居民，这一句作废，已开始的气泡收起（沿用成员变化作废那一套） |
| 他的私聊 | 记录照常能看、能翻历史，名字跟着改名更新；发送和编辑重发在写入前就拒绝，提示“某某已停用，重新入住后才能接着聊；之前的聊天记录都还在”，不留没人回的话，也不会删掉他说过的话；“重新生成”原本就因署名核对被拒绝 |
| “+ 私聊” | 不再列出他，开不了新的私聊 |
| 记忆 | 留在原处；停用期间不整理（整理入口本来只认在住的居民），重新入住后照旧召回 |

**怎么试**（不动现役数据）：

```powershell
# 隔离核验台：只装设置、主题、居民、聊天室路由和一个本机假模型，数据在临时目录，每次启动清空
.venv\Scripts\python.exe reviews\2026-12-24-residents-admin-evidence\live-harness.py
# 另开一个终端，跑一遍真实页面走查并截图（需要 Playwright）
node reviews\2026-12-24-residents-admin-evidence\live-walkthrough.js
```

核验台起来后也可以直接用浏览器打开 `http://127.0.0.1:18931/settings` 与 `/chatroom` 手动点。合并到现役后需要运行 `重启小家与QQ.bat` 才会换进程；入住闸默认关着，界面上只能登记。

## 三、复用了什么、新增了什么

**直接复用**：
- 登记文件与读取校验：`residents.json`、`residents.load_directory`（字段不变，写口写完用它把整份文件再读一遍才替换），`residents.reload_directory` 刷新目录（之前只有启动和测试调用）。
- 线路：`config.MODELS`、`registered_model_key`、`resident_runtime._api_route` 与 `API_PROVIDERS`（可选列表、保存校验、测试都走这一套）；新线路走设置页原有的“自定义主模型线路”。测试调用的是 `ai_providers.stream_ai`。
- 头像：皮肤的头像槽与上传接口 `/api/themes/{id}/slots/avatars/{key}`；聊天室本来就按居民 ID 取皮肤头像（B6 的 `crSenderAvatar`），这次只是让主题服务认这个键。
- 页面：设置页的卡片、线路卡片（`route-card`/`route-head`/`ghost-btn`）、表单与按钮样式、`api()` 与 `showToast()`；挂载方式照抄“Lumi 全局默认模型”卡片。
- 停用效果：成员表、`speakers`、落库前成员核对、`direct_room_sql`、`Directory.active()`，全部是 B2～B6 已有的。

**新增**：

| 位置 | 新增 | 作用 |
| --- | --- | --- |
| `resident_admin.py` | 管理写口：`create` / `update` / `overview` / `route_status` / `compatible_routes` / `test_route` / `redact`；入住闸 `ADMISSION_ENV` | 服务端生成 ID；一次只改一位，进程锁内重读、按版本号核对、整份校验、临时文件落盘后原子替换再刷新目录；坏文件拒写；不提供删除 |
| `routes/resident_admin.py` | `GET/POST /api/residents`、`PATCH /api/residents/{id}`、`POST /api/residents/route-test` | 协议转换；写完广播 `residents_changed`（只带 ID） |
| `themes.py` | `_resident_avatar_slot`、`_slot_for`、`resident_avatar_url` | 头像槽认已登记新居民的 ID（未登记、原两人的键不开新槽）；当前皮肤只下发换过图的居民头像；克隆与导入主题时带上 |
| `routes/chatroom.py` | `_require_direct_partner`，在 `send_message` 与 `edit_resend` 写入前调用 | 停用居民的私聊只能看记录，原因写清楚 |
| `static/generation-control.js` | 请求失败时优先用服务端写的原因 | 发送被拒时提示原话，不再只显示状态码（私聊与聊天室共用，原有失败提示的写法不变） |
| `static/chatroom.js` | 收到 `residents_changed` 时重读房间列表 | 别的设备改名、停用后，聊天室的名字跟着更新 |
| `static/resident-admin-settings.{js,css}`、`settings.html` | 居民卡片 | 名字、人格一律按文本写入页面 |

**没有新增**：表、字段、`SCHEMA_VERSION`、备份项、新的配置文件、第二套线路配置、页面、样式体系、模型供应商分支、按居民写死的判断。

**否决的做法**：把头像地址写进 `residents.json`（要加字段，旧代码会整份拒收）；单独做一个居民管理页面（设置页的线路卡片样式可以直接用）；用能力开关页做入住闸（谁都能在页面上打开，等于提前开放）。

## 四、配置更新的安全性

- **并发**：进程锁内“重读 → 核对 → 写入”，只改一位居民，两台设备同时改不同居民都能落地；同一位居民被两处同时改，后到的带着旧版本号（这位居民登记内容的哈希）被拒绝，提示刷新，不覆盖（`test_concurrent_edits_to_different_residents_both_land`）。
- **输入校验**：名字 1～24 字、无控制字符、去掉空白与大小写后不与主人、岚、Lumi 和其他居民重名；人格最多 20000 字；线路必须是此刻可用的接口线路，存它实际执行的键；在住的居民不能没有线路。
- **失败保护**：先写同目录临时文件并 `fsync`，再用正式读取逻辑读一遍，通过才 `os.replace`；替换失败时原文件与内存目录都不变、不留临时文件；登记文件读不出或校验不过时整份拒写（HTTP 409），不覆盖手写内容；文件里已有的其他顶层字段原样保留。
- **凭据**：管理接口只返回线路名和分组名，不含地址与 Key；线路测试的出错原文先替换掉设置里所有已知密钥，再按 `Bearer …`、`key=…`、`sk-…`、`AIza…` 等写法遮住，最多 200 字；日志只记异常类型。核验台走查时监听了全部 `/api/` 响应，除原有的 `/api/settings`（设置页本来就回显各项 Key，未改）外没有出现测试 Key。
- **线路越权**：可选列表、保存与测试都用 `resident_runtime` 的同一套核对；命令行、本机代理、未登记与停用线路一律拒绝，测试时一次都不调用（`test_route_test_uses_the_checked_api_route_and_redacts_errors`）；回复时线路坏了仍按 B6 显式失败，不回退。
- **权限**：与设置页其他配置接口同一档（不限本机，手机上也能管）。

## 五、测试与证据

**新增用例**：
- `test_resident_admin.py`（11 例，已加入 `-Profile fast`）：
  - 登记写口 7 例：ID 生成与不变、14 种非法输入一律拒绝且文件字节不变、入住闸、坏文件不覆盖、替换失败不留残余、保留其他居民与顶层字段、并发与过期版本。
  - 线路与凭据 2 例：可选列表只有接口线路、接口不带地址与 Key；测试只走核对过的线路，出错原文、异常、超时都不露密钥。
  - 头像 1 例：按 ID 存进皮肤、改名不变、克隆带走、未登记的键不开槽。
  - 完整生命周期 1 例（合成库，沿用 B6 的 `_MemoryCase` 夹具；夹具里的小满、阿澈和停用的旧邻居当“其他居民”）：两位新居民经管理接口新增 → 配人格与线路 → 入住 → “+ 私聊”可见、各开单聊、各走本人线路与人格、显式记下进本人记忆 → 放进群聊（`scenes.join`，见第七节）后成员投影按名字显示、点名谁谁回答 → 改名换线路后署名与记忆不变、下一句用新线路、记忆照常召回 → 停用后不列出、不发言、记录与记忆与群成员关系都在、私聊发送和编辑重发被 409 拒绝且一条都没写入或删除 → 重新入住后同一 ID 接着聊、群聊点名照常 → 小满、阿澈、旧邻居的登记逐字不变，岚与 Lumi 的身份不变，他们没有多出记忆。
- `test_resident_admin_browser.js`（Playwright，2 例，桌面 1280 与手机 390）：登记、测线路（成功与出错）、入住、改名、停用、重新入住的真实页面交互；只提交改了的字段并带版本号；版本冲突照原话提示；名字与人格里的 HTML 按文本显示、不执行；手机上不横向溢出、输入框 16px、按钮热区；入住闸关着时“入住”不可点。

**本轮实跑**（2026-12-24，经 `scripts\run-tests.ps1 -Name` / `-Suite js -Filter` 定向运行，或 `node --test` 逐文件运行；均在本工作树）：

| 内容 | 结果 |
| --- | --- |
| 核心 12 个模块（新增用例、居民与单聊、主题、线路、清单）[regression-py-core.tsv](2026-12-24-residents-admin-evidence/regression-py-core.tsv) | 全部通过（含 `test_resident_admin` 11 例） |
| 导入被改后端模块的 48 个模块（`routes/chatroom.py`、`themes`，含三份金样 `test_chat_behavior_golden`、`test_private_reply_entries`、`test_resident_context`）[regression-py-importers.tsv](2026-12-24-residents-admin-evidence/regression-py-importers.tsv) | 46 个通过；金样 30 通过、5 期望失败，录制文件未改；`test_prompt_optimizations` 1 例、`test_svakom_ai` 1 例失败，在干净 `4103e06` 上原样复现（[baseline-py-importers.tsv](2026-12-24-residents-admin-evidence/baseline-py-importers.tsv)） |
| 读取被改静态文件的 16 个 Python 模块 [regression-py-static-readers.tsv](2026-12-24-residents-admin-evidence/regression-py-static-readers.tsv) | 14 个通过；`test_chatroom_mobile_focus` 1 例、`test_memory_kind_toggle` 2 例失败，干净基线原样复现 |
| 读取被改静态文件的 51 个 JS 文件（含 Playwright）[regression-js.tsv](2026-12-24-residents-admin-evidence/regression-js.tsv) | 8 个文件有失败，与干净基线逐例一致（[baseline-js.tsv](2026-12-24-residents-admin-evidence/baseline-js.tsv)）；居民卡片最后一次改版后又单独复跑了加载设置页的 8 个文件（含新浏览器用例） [regression-js-settings-final.tsv](2026-12-24-residents-admin-evidence/regression-js-settings-final.tsv)，只有基线就失败的 `test_model_transport_settings_ui.js` |
| 变异检查 [mutation-admin.py](2026-12-24-residents-admin-evidence/mutation-admin.py) | 9 处全部符合预期：8 处改坏（入住闸、停用私聊拦截、遮密钥、版本核对、头像槽、线路过滤、同名、写后刷新）都被目标用例拦住，1 处只加注释的对照没有误报（[输出](2026-12-24-residents-admin-evidence/mutation-admin-output.txt)） |
| 隔离核验台真实页面走查 [live-walkthrough.js](2026-12-24-residents-admin-evidence/live-walkthrough.js) | 通过（[输出](2026-12-24-residents-admin-evidence/live-walkthrough-output.txt)）：本机假模型回复、断开线路报错、换头像、“+ 私聊”列出两位、私聊回复、群聊点名、改名停用后私聊被拒、重新入住后接着聊；`/api/` 响应无测试 Key 泄漏；设置页与聊天室在 390 宽度下不横向溢出 |
| `guard-check.py --paths`（本次全部改动文件）与每个提交前的 `--staged` | 0 处新增违规 |
| `release-check.py`：在候选提交 `0f6d761` 上运行（工作区无改动），用时 603 秒 [输出](2026-12-24-residents-admin-evidence/release-check-0f6d761.txt) | 真实退出码 0。守卫、静态资源版本、私有路径与凭据三项通过；`-Profile fast`：主站 unittest 327 例通过、5 例期望失败，主站 pytest 33、node:test 72、会客室 pytest 49、Android JVM JUnit 504，全部通过，0 失败；清单已含本批新增的 `test_resident_admin.py` |

**截图**（本机，不入库，复审可用走查脚本重新生成到临时目录 `ra-shots/`）：`01` 空状态，`02` 登记时测线路成功，`03` 断开线路的错误提示，`04` 两位居民（含换过的头像），`05` 聊天室“+ 私聊”选单，`06` 新居民私聊回复，`07` 群聊点名，`08` 改名并停用，`09` 停用后发送被拒，`10` 重新入住后接着聊（署名已是新名字），`11` 手机白天的居民卡片，`12` 手机“+ 私聊”选单。桌面为夜间主题，手机为白天主题。

**直接采信、没有重跑的**：B0～B6 的交付证据；回复核心、成员表、受众与记忆模块本轮一行没动。

**没有验证的**：
- 安卓真机与 WebView（设置页与聊天室都走服务端资源；本地副本 `common.js`/`common.css`/`video-call.js` 没改）；
- 真实模型线路（测试与走查全用替身和本机假模型，没有产生模型费用）；
- 真实数据与现役进程（没碰、没重启）；
- 全量测试（按规则没有跑）。

## 六、提交

- `feat`：居民登记的管理写口、接口、皮肤头像槽、停用居民私聊的写入前拦截与定向用例。
- `feat`：设置页“居民”卡片、聊天室跟随名单刷新、发送失败提示服务端原因、浏览器用例与 `?v=`。
- `docs`：本说明、证据与待办清单第 10 节（候选提交 `0f6d761`，`release-check` 在这个提交上运行）；最后一个提交只补记 `release-check` 结果。

每个都可以单独 `git revert`；表结构与备份格式没有变化。回退后 `residents.json` 照旧能被读取（字段没变），皮肤里按居民 ID 存的头像会被旧代码忽略，不影响其他头像。

## 七、需要你决定的事

1. **群聊加人入口（推荐下一批单独做）**：现在没有任何页面能把居民放进群聊，所以“通过既有圆桌成员选择找到居民”做不到。待办第 10 节列着开放入房前要先处理的几件事：退群再重进的历史语义要产品确认、主动醒来附带写口要进写事务、扩员房里岚与 Lumi 要有接口线路的默认值。我的建议是单独一批做“群聊设置里邀请 / 请离居民”，先只做邀请（新建或现有群聊加人），退群放后面；在那之前新居民只在私聊里出现。
2. **入住闸什么时候打开**：建议等归巢与按月归档兼容专项合流、确认新居民不再让归巢整包失败后，再在部署环境设 `AIONSHOME_RESIDENT_ADMISSION=1`，或直接删掉这道闸。
3. **私聊房间标题**：私聊建房时的标题“和 某某 私聊”是普通房间标题，改名后不会自动跟着变（气泡与成员名会变）。要不要改名时一起改标题，请你定。

## 八、上线前事项

- `release-check.py` 已在候选提交 `0f6d761` 上通过（第五节）；合流前若 main 有新提交，在合流后的候选上再跑一次。
- 合并后运行 `重启小家与QQ.bat` 换进程；入住闸默认关，生产只能登记。
- 归巢、按月归档、新居民记忆管理、安卓离线与悬浮窗适配仍是 B6 列出的开放前阻断项，本批没有改变。
