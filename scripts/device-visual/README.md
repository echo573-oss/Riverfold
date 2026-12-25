# 聊天页视觉回归工具（按需运行）

改聊天页样式、拆合 CSS、动加载顺序时，用来证明“改动前后看起来一样”或精确指出哪里变了。不在快测与发布门禁里，按需手动跑。全部使用合成数据，不连小家服务、不读 `aion-chat/data`。

| 文件 | 作用 |
| --- | --- |
| `chat-browser-diff.js` | 浏览器对照：岚私聊、Lumi 私聊、圆桌群聊、新居民私聊 × 桌面/手机 × 昼/夜 × 默认/自定义皮肤，外加多行输入与待发附件状态、共享组件陈列和弹层、减少动画。比较全部元素（含 `::before/::after`）的计算样式与布局，并截图。 |
| `chat-device-diff.js` | 真机对照：现役 APK 的 WebView 经 `adb reverse` 加载合成页面，自动识别折叠屏内外屏，截图前后各一张；可点输入框验证软键盘弹出/收起；`--fold-watch` 在折叠/展开后各截一张，检查布局能否恢复。 |
| `pixel-diff.py` | 比较上面两者输出的每对 `*.before.png` / `*.after.png`，生成差异图。 |
| `chat-fixtures.js` | 公共部分：合成消息/房间/皮肤、组件陈列、弹层、接口替身，以及依赖定位。新场景或新组件加在这里。 |
| `capture.py`、`scene.*` | 更早的单场景真机截图（信笺主题），与上面互不依赖。 |

## 怎么跑

```powershell
# 浏览器（Playwright 与 scripts/run-tests.ps1 -Profile browser 用同一套；找不到时设 PLAYWRIGHT_PATH）
node scripts/device-visual/chat-browser-diff.js --before origin/main                 # 当前工作区 vs main，全部 52 个场景
node scripts/device-visual/chat-browser-diff.js --before origin/main --only "^lumi-mobile-"   # 只跑部分场景
node scripts/device-visual/chat-browser-diff.js --before origin/main --self-check --only "^lan-mobile-light-gallery$"
python scripts/device-visual/pixel-diff.py <输出目录>

# 真机（先解锁并保持亮屏；adb 依次从 ADB、ANDROID_HOME、AionApp/local.properties 查找）
node scripts/device-visual/chat-device-diff.js --before origin/main --only "^(lan-dark|lumi-light-keyboard)$"
node scripts/device-visual/chat-device-diff.js --fold-watch lan-dark --changes 2      # 按提示展开/合上手机
python scripts/device-visual/pixel-diff.py <输出目录> --device
```

- `--before` / `--after` 可给 `static` 目录或 git 提交/分支（自动导出到系统临时目录）；`--after` 默认当前工作区。
- 截图、`report.json`、`device-log.json` 默认写到系统临时目录 `riverfold-visual/`（随 `TEMP`，C 盘紧张时先 `$env:TEMP='D:\Temp'`），不进 Git。
- 浏览器单个场景约 30 秒、全量约 25 分钟，请后台运行并把输出写进日志，不要与其它重负载测试同时跑。

## 判读与防假通过

- **计算样式**：除 `--expect` 正则允许的差异外，任何属性或布局变化都会列为 `DIFF`，退出码 1。
- **时序噪声**：动画已暂停在第 0 帧、随机数和时间固定，但偶尔仍有入场动画没停稳（`opacity`/`transform` 停在中途）。遇到 `DIFF` 先单独重跑该场景，再用 `--self-check` 自比；自比也不一致就是噪声。`#securityAlertOverlay` 运行时注入，已固定排除。
- **像素**：浏览器截图最大亮度差 ≤ 6 属正常抗锯齿；亮度差 > 18 才算明显变化。真机上 3px 宽的竖条是闪烁的光标。
- **APK 本地缓存**：小家 APK 会按路径把 `/chat`、`/static/*` 换成手机上的现役版本。真机工具把页面挂在 `/visual/`、样式改走 `/vstatic/`，并在日志里打印每次实际加载的样式表；施工前后两列不同才说明真的比到了两份。
- 真机只验证外观与交互，计算样式逐项对比以浏览器为准。

## 限制

- 场景针对 `chat.html` / `chatroom.html`；其他页面要先在 `chat-fixtures.js` 里补页面与接口替身。
- 内外屏判断按 `device_state` 的 `CLOSED` 与 SurfaceFlinger 的 HWC 编号，已在 OPPO Find N3 上验证；其他折叠屏需复核。
- 不覆盖真实流式生成、语音播放与系统键盘以外的输入法联动；需要时请在真实环境手动走查。
