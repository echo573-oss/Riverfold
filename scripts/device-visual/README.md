# 聊天页视觉回归工具（按需运行）

改聊天页样式、拆合 CSS、动加载顺序时，用来证明“改动前后看起来一样”或精确指出哪里变了。不在快测与发布门禁里，按需手动跑。全部使用合成数据，不连小家服务、不读 `aion-chat/data`。

| 文件 | 作用 |
| --- | --- |
| `chat-browser-diff.js` | 浏览器对照：岚私聊、Lumi 私聊、圆桌群聊、新居民私聊 × 桌面/手机 × 昼/夜 × 默认/自定义皮肤，外加多行输入与待发附件状态、共享组件陈列和弹层、减少动画。比较全部元素（含 `::before/::after`）的计算样式与布局，并截图。 |
| `chat-device-diff.js` | 真机对照：用「小家验收」APK 的真实 WebView 经 `adb reverse` 加载合成页面。操作者打开脚本提示的地址；脚本只做转发、读状态和截图，不启动 App。支持软键盘检查及 `--fold-watch` 折叠屏对照。 |
| `pixel-diff.py` | 比较上面两者输出的每对 `*.before.png` / `*.after.png`，生成差异图。 |
| `chat-fixtures.js` | 公共部分：合成消息/房间/皮肤、组件陈列、弹层、接口替身，以及依赖定位。新场景或新组件加在这里。 |
| `capture.py`、`scene.*` | 旧信笺基准工具，直接启动正式包，不用于日常真机验收。 |
| `measure-display.js` | 只读显示环境与视口复测工具（桌面直启真实 Chrome/Edge CDP，手机经 ADB + WebView CDP），配合 [`docs/device-display-profile.md`](../../docs/device-display-profile.md) 更新真实设备档案。 |
| `page-shot.js` | 按需单页审美自审：用合成接口响应生成桌面/手机及弹窗截图与主题变量摘要（不进日常测试门禁）。 |

## 小家验收 APK（聊天、附件、缓存等共用）

包名 `com.aion.chat.acceptance`，桌面图标「小家验收」。与日常小家共存，复用实际聊天 WebView，不启动后台推送，也不沿用现役地址、数据或缓存。用一份 APK 就能测试不同施工实例；不同实例用不同 USB 转发端口，避免复用旧缓存。界面返回时选择「切换地址」即可改接下一个实例。

在仓库根目录执行（多台设备时加 `-Serial`）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/android-acceptance.ps1 -Action Build
powershell -ExecutionPolicy Bypass -File scripts/android-acceptance.ps1 -Action Install
# 先让本轮隔离测试实例监听 127.0.0.1，下面以 18083 为例；不要转发现役 8080。
powershell -ExecutionPolicy Bypass -File scripts/android-acceptance.ps1 -Action Connect -Port 18083
# 在手机手动打开「小家验收」，填脚本打印的地址。连接地址可以包含具体页面和会话参数。
powershell -ExecutionPolicy Bypass -File scripts/android-acceptance.ps1 -Action Disconnect -Port 18083
# 不再需要时才做；只卸载验收包和它的数据。
powershell -ExecutionPolicy Bypass -File scripts/android-acceptance.ps1 -Action Uninstall
```

手头已有验收 APK 时可跳过构建，用 `-Apk <文件>`；安装前脚本核对包名。已有离线 Gradle 环境可给构建传 `-Offline -Gradle <gradle.bat>`。验收只使用隔离合成数据或明确授权的成品副本；验收包并不验证生产推送。

手动或 AutoGLM 验收按 [AGENTS.md 的主题约定](../../AGENTS.md#android-真机验收)：从「小家验收」聊天页左上角返回**当前隔离地址**的小家首页，若页面是黑夜，点时钟切到白天，再打开目标页确认后截图。私聊和聊天室没有已存设置时会采用黑夜并保存；白天/黑夜保存在验收包 WebView 当前来源的 `localStorage`（换端口就是新来源），更新 APK 不会重置。Android 原生外壳和采用 `prefers-color-scheme` 的页面区域可能随设备主题变化，验收这些区域用对应主题的测试设备，不用脚本改整机主题。

## 视觉回归怎么跑

```powershell
# 浏览器（Playwright 与 scripts/run-tests.ps1 -Profile browser 用同一套；找不到时设 PLAYWRIGHT_PATH）
node scripts/device-visual/chat-browser-diff.js --before origin/main                 # 当前工作区 vs main，全部 52 个场景
node scripts/device-visual/chat-browser-diff.js --before origin/main --only "^lumi-mobile-"   # 只跑部分场景
node scripts/device-visual/chat-browser-diff.js --before origin/main --self-check --only "^lan-mobile-light-gallery$"
python scripts/device-visual/pixel-diff.py <输出目录>

# 真机（先安装「小家验收」并解锁；按输出提示在手机打开对应地址）
node scripts/device-visual/chat-device-diff.js --before origin/main --only "^lan-light$"
node scripts/device-visual/chat-device-diff.js --fold-watch lan-light --changes 2 --wait 120  # 每次在 120 秒内展开/合上手机
# 按需补验深色，也可用 --only '.*' 跑完整场景矩阵
node scripts/device-visual/chat-device-diff.js --before origin/main --only "^lan-dark$"
python scripts/device-visual/pixel-diff.py <输出目录> --device
# 单页审美自审；需要补验深色时加 --themes light,dark
node scripts/device-visual/page-shot.js --html aion-chat/static/steward-life-memory.html --url "/life-memory?room=demo" --mock D:\Temp\mock.json --click ".entry-open" --wait "#card[open]" --out D:\Temp\life-shot
```

- `--before` / `--after` 可给 `static` 目录或 git 提交/分支（自动导出到系统临时目录，带完成标记，中断留下的残缺目录会重导）；`--after` 默认当前工作区。
- 真机对照不传 `--only` 时仅跑浅色场景；脚本使用合成页面所在端口的现有主题存储键，不改 APK 或整机设置。
- `--expect` 匹配的是 `属性: 旧值 → 新值` 这样的文字。Windows PowerShell 5 可能把命令行或脚本里的非 ASCII 字符（如 `→`）传坏，正则里请用 `\S` 代替箭头，例如 `--expect "^animation-name: camDotBounce \S songGenDotBounce$"`。
- 截图、`report.json`、`device-log.json` 默认写到系统临时目录 `riverfold-visual/`（随 `TEMP`，C 盘紧张时先 `$env:TEMP='D:\Temp'`），不进 Git。
- 浏览器单个场景约 30 秒、全量约 25 分钟，请后台运行并把输出写进日志，不要与其它重负载测试同时跑。

## 判读与防假通过

- **退出码**：三个工具都是 0 = 通过；非 0 = 有差异、证据无效或用法错误（未知参数、没匹配到场景、目录里没有截图对都会报错）。
- **浏览器 `ERROR`**：任一侧页面脚本报错、样式或脚本 404、消息列表没渲染出来，该场景记 `ERROR`（不是 `same`），因为两边同样坏掉的页面会“互相一致”。
- **计算样式**：除 `--expect` 正则允许的差异外，任何属性或布局变化都会列为 `DIFF`。
- **时序噪声**：动画已暂停在第 0 帧、随机数和时间固定，但偶尔仍有入场动画没停稳（`opacity`/`transform` 停在中途）。遇到 `DIFF` 先单独重跑该场景，再用 `--self-check` 自比；自比也不一致就是噪声。`#securityAlertOverlay` 运行时注入，已固定排除。
- **像素**：按 R/G/B 三通道里最大的差算（纯蓝、暗红的变化也能抓到）。实测同一份样式自比最大通道差 ≤ 4，计算样式完全一致时浏览器毛玻璃边缘偶有 ≤ 12；默认门槛为通道差 > 18 才算明显变化。
- **真机 `INVALID`**：以下任一不满足即为验证无效、退出码 1，不能当作通过——页面实际主题与场景一致；样式来自本次测试目录 `/vstatic/`、没有引用 `/static/` 下的样式；施工前后加载的样式表确有不同；前后两张在同一块屏、同一尺寸；键盘场景两侧都能弹出并收起；`--fold-watch` 每次切屏后都收到页面的新回报、视口确实变化、没有横向溢出、页面铺满当前屏。
- **APK 本地缓存**：真机工具通过隔离端口的 `/chat?…` 提供合成页，HTML 里的 `/static/` 引用改走 `/vstatic/`，避开 APK 的按路径资源缓存。输入光标在测试页里设为透明，避免闪烁造成随机差异。
- 真机只验证外观与交互，计算样式逐项对比以浏览器为准。

## 限制

- 场景针对 `chat.html` / `chatroom.html`；其他页面要先在 `chat-fixtures.js` 里补页面与接口替身。默认监听 18765，`--port` 可换未被占用的端口；截图结束时脚本只清理自己建立的端口映射。
- **JS 动态加载的资源不会绕过 APK 缓存**：只有页面 HTML 里写死的 `/static/` 引用改走 `/vstatic/`；页面脚本运行时再请求的 `/static/*.js`、`/static/*.html` 等仍可能被换成手机上的现役版本。所以真机对照只适合验证样式（CSS 来自 `<link>`），改动 JS 时以浏览器对照为准。
- 内外屏判断按 `device_state` 是否为 `CLOSED` 与 SurfaceFlinger 的 HWC 编号，已在 OPPO Find N3 上验证；其他折叠屏需复核。
- 不覆盖真实流式生成、语音播放与系统键盘以外的输入法联动；需要时请在真实环境手动走查。

### 一日一页 · 隔离验收

在仓库根目录用虚拟环境 Python 启动 `scripts/device-visual/daybook-fixture.py`，另一终端执行 `node scripts/device-visual/daybook-shot.js <库外截图目录>`（需 Edge 和 Playwright）。验收包按上文连接端口 18746、路径 `/static/journal.html`，点最大的一只鸟。服务只挂合成库、日记与能力接口和页面静态资源，不启动定时任务或模型。结束时关闭测试实例、解除该端口的 USB 转发。

- 2026-12-29，浏览器 343×764、698×751、1280×664 各两种主题，六组通过。核查入口、日页保存、周封面和翻周、横竖格线、月概览展开收起、年历首项底色与双计数、经期边框、五年窗口及日期下方间距。截图使用合成内容，不入库。
- Android 验收包外屏和展开内屏走真实聊天外壳。外屏键盘弹出时可编辑及保存；状态栏安全区 39 CSS px，浅色顶栏与纸面主色 #F6F4EF，深色 #1A1816。内屏核对两行四列，移除重复周区间后复验外屏和浏览器内屏尺寸。日、月、年、五年外屏日期底边到首行中心约 28.66 CSS px。
- 合成闰年迁移：366 篇生活、53 份事务，14 天历史经期标记，419 份原文件回滚逐字节核对通过。恢复配对要求见[备份与回退](../../docs/release-and-rollback.md)。未迁移真实数据。
