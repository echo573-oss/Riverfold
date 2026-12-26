# AionsHome UI/UX 设计与交互实战指南

> **按需加载**：新增或修改页面入口、交互、文案或样式时阅读本文。
>
> **视觉设计必读**：涉及页面美化、主视觉设计或整体布局调整，施工 Agent 必须在出方案或动手前先读[长期审美指南](design-preferences.md)。仅改文案或交互逻辑无需加读；纯后端及无关任务两份都不必读。
>
> **设备与视口参数（按需）**：涉及页面设计、切图导出、响应式布局、安全区、软键盘适配或多端验收时，阅读[真实设备与显示环境档案](device-display-profile.md)（勿用历史测试视口代替实测参数）。
>
> **技术栈现状**：原生 HTML / CSS / JS（无前端框架、无打包步骤），页面保持结构/样式/脚本分离；运行端覆盖 PC 桌面浏览器、手机浏览器与 Android WebView（`AionApp/`）；主聊天功能通常在私聊（`chat.*`）与聊天室（`chatroom.*`）成对出现。

---

## 一、页面表达与共享资产

鼓励各页根据内容和使用场景选择独立的艺术表达，不套统一视觉模板。基础控件和通用交互确有复用价值时优先复用，保持操作习惯一致。

- **既有主题示例**：日间温暖居家感（暖米白 / 柔和玫瑰暖调 + 磨砂玻璃）与夜间静谧深蓝星空。**严禁**引入通用后台管理系统风、冷冰冰的 SaaS 表格表单风，或 AI 模板味（紫蓝霓虹渐变、卡片多层套卡片、无意义数据角标）。
- **主题与皮肤变量（必须使用，禁止硬编码前景色/背景色）**：
  - 通用子页（`aion-chat/static/common.css`）：`--bg`、`--surface`、`--surface2`、`--border`、`--text`、`--text2`、`--text3`、`--accent`、`--user-bg`、`--ai-bg`、`--danger`。
  - 聊天/剧场双主题（`aion-chat/static/chat-day-glass.css`、`aion-chat/static/theme.css`）：`--surface3`、`--border-strong`、`--glass-panel`、`--glass-popup`、`--glass-shadow`、`--soft-shadow`；通过 `data-theme="light" | "dark"` 与 `window.AionTheme` 切换。
  - 自定义皮肤（`aion-chat/static/skin-loader.js`）：壁纸通过 `--aion-skin-*` 注入，聊天区浮层与卡片须使用语义变量或半透明磨砂底色，确保换壁纸后文字依然清晰可读。
- **已有共享组件与交互参考**：
  - 子页骨架与基础控件（`common.css` / `common.js`）：`.sub-page`、`.top-bar`（含 `.back-btn`，iframe 中自动接管 `navigateSubPageBack()`）、`.page-content`、`.list-container`、`.list-empty`、`.form-label`、`.form-input`、`.form-hint`、`.toggle-switch`、`.btn-row` / `.btn-save` / `.btn-cancel`。
  - 轻量提示：`showToast(msg)`（`.toast-msg`）。
  - 统一模态弹窗：`aion-dialog.js` + `aion-dialog.css` 提供的 `aionAlert` / `aionConfirm` / `aionPrompt`（`<dialog class="aion-modal-dialog">`），**禁止**新增浏览器原生 `alert()` / `confirm()` / `prompt()`。
  - 弹窗分层尺寸变量（`common.css` `:root`）：按用途选用 `--modal-w-confirm`（简单确认保持紧凑）、`--modal-w-form`（普通设置表单）、`--modal-w-editor`（长文本编辑）、`--modal-w-reader` / `--modal-w-showcase`（图文阅读与沉浸展示），并用 `--modal-max-h`、`--modal-measure`（约 `44rem` 中文舒适行宽，与弹窗/图片宽度分离控制）与 `--modal-close-size`（桌面 `40px` / 手机 `44px`）统一响应横屏笔记本、外接大屏竖屏（`@media (orientation: portrait) and (min-width: 769px) and (min-height: 1000px)`）与手机窄屏；原生 `<dialog>` 须声明 `max-width: none` 防窄屏白白缩宽，单图展示与多图网格须区分，长内容优先单层内容区滚动且避免低矮的固定像素高度上限。
  - 聊天交互参考样本：消息更多菜单 `.msg-menu`、语音长按/右键浮层 `voice-favorite-action.js`（`.voice-favorite-menu`）、底部操作表 `.image-save-menu-overlay` / `.image-save-menu`、底部抽屉 `.toy-edit-sheet`、输入区加号菜单 `.plus-menu`。

---

## 二、高频交互默认范式（对齐微信 / Telegram / HIG）

1. **高频常驻，低频折叠**
   - 主聊天流只保留高频核心动作（播放语音、看原文、点开大图）。
   - 收藏、复制、引用、转发、编辑、删除、重新生成等次级操作，默认收进消息的「长按 / 右键浮层」「悬停轻量操作条」或「…」更多菜单；**禁止**直接往消息气泡、语音条或列表项旁边平铺塞文字按钮。
2. **触摸 + 桌面指针双轨交互**
   - 次级浮层须同时支持移动端触摸长按（约 450~500ms 触发、手指移动 >10px 自动取消、触发后拦截紧随其后的 `click` 防误触）与桌面端右键 `contextmenu`（或仅在 `@media (hover: hover) and (pointer: fine)` 下悬停显现）。
   - 浮层定位须做视口边界钳制防溢出屏幕，并支持点击外部、列表滚动、`Esc` 键立即关闭（可直接参照 `aion-chat/static/voice-favorite-action.js`）。
3. **异步反馈、防重与破坏性确认**
   - 异步操作点击后立即禁用按钮或显示进行态，并**保留原按钮语义文案**（如 `收藏中…`、`保存中…`），避免布局跳动和重复提交。
   - 轻量成功反馈用 `showToast()`；删除、清空、重置等破坏性操作必须走 `aionConfirm(..., { danger: true })` 二次确认或提供撤销。
   - 列表类容器必须考虑空态（`.list-empty`）与请求失败提示，不能留白。
4. **移动端、WebView 与无障碍底线**
   - **触摸热区**：移动端可点击控件热区 `≥ 44×44px`；桌面端视觉较小的图标按钮也应扩充点击区至 `≥ 24px`。高频点按按钮加 `touch-action: manipulation` 防双击放大。
   - **输入防误触**：移动端 `<input>` / `<textarea>` 字号 `≥ 16px` 防聚焦自动缩放；监听回车提交时必须检查 `!event.isComposing`，防止中文输入法选词回车误发。
   - **断点与安全区**：沿用项目既有断点（`768px` 桌面/手机切换，`430px` / `520px` 窄屏微调）；独立子页保留 `html.aion-app:not(.aion-iframe)` 顶部 `34px` 状态栏安全区，底部抽屉/操作表须留出 `env(safe-area-inset-bottom, 0px)`。
   - **动效与焦点**：过渡动效克制在 `150~250ms`，并尊重 `@media (prefers-reduced-motion: reduce)`；键盘焦点优先用 `:focus-visible`，禁止粗暴 `outline: none` 后不补替代聚焦样式。

---

## 三、UI / 交互反模式黑名单（零容忍）

- **平铺次级按钮**：在消息气泡、语音条、卡片旁直接挂「收藏语音」「编辑」「删除」等常驻文字按钮或链接。
- **裸样式与原生弹窗**：出现未套项目样式的浏览器默认按钮、带下划线的纯文字按钮，或使用原生 `alert` / `confirm` / `prompt`。
- **硬编码配色**：写死 `#fff` / `#333` / `#000` 绕过 CSS 变量，导致深色主题或自定义皮肤下对比度失效。
- **后台模板味 / AI 套路**：出现紫蓝霓虹渐变、无意义统计卡片、多层边框套娃、悬浮胶囊标签堆砌。
- **暴露工程黑话**：界面文案、Toast 或弹窗出现 `scope`、`payload`、`sync_seq`、ID 等内部字段或调试术语（大页面文案复核可配合 `reviews/QUICK-PROMPTS.md` 第 3 节）。
- **忽略移动端适配**：仅靠 `:hover` 触发核心功能、375px 窄屏横向溢出、忘记底部/顶部安全区留白。

---

## 四、设计前 — 实现中 — 交付前轻量流程

1. **动 UI 前（先对齐，不盲写）**
   - 先查现有页面是否已有 `.msg-menu`、`.plus-menu` 或长按浮层可挂载。
   - 新增可见入口前，用 1~2 句话明确**挂载位置 + 触发方式**（优先“收进菜单/长按”而非“直接露出”）。
   - 外派前端任务给 Codex（`cli-coder`）时，任务书必须写明**入口位置、触发手势、复用的 CSS 类名与变量**，禁止让模型临场自由决定 UI 放哪。
2. **实现中（守规范，改全套）**
   - 保持 HTML / CSS / JS 分离；涉及聊天界面改动时，成对检查私聊（`chat.*`）与聊天室（`chatroom.*`）是否需要同步。
   - 修改 `static/` 下任何 JS / CSS 后，按 `AGENTS.md` 同步更新引用处的 `?v=` 版本号（及 Android 本地副本）。
3. **交付前（30 秒体验自查）**
   - **双视口**：桌面宽屏 + 手机窄屏（375~390px）各看一遍，无横向滚动条、无遮挡。
   - **双主题**：浅色日间 + 深色夜间各切一次，文字清晰、浮层/毛玻璃背景自然融合。
   - **交互闭环**：无裸样式、无工程腔文案、热区够大、浮层点外面/滚动/`Esc` 能正常关闭。
   - **样式重构或拆合 CSS（按需）**：用 `scripts/device-visual/` 的聊天页视觉回归工具做改动前后对照（浏览器计算样式 + 截图，Find N3 真机内外屏），用法与判读见该目录 `README.md`；不进日常快测与发布门禁。

---

## 五、参考来源与维护约定

- **筛选吸收来源**：Apple Human Interface Guidelines（手势直觉与安全区）、Google Material Design 3（层级与触摸热区）、Nielsen Norman Group（可见性/防错/反馈）、WCAG 2.2（对比度与焦点可达）、`vercel-labs/web-interface-guidelines`（Web 交互与表单细则）、`pbakaus/impeccable`（AI 模板味反模式）、`anthropics/skills` (`frontend-design`)。
- **裁剪原则**：仅内化适配原生 HTML/CSS/JS 与移动端聊天场景的实战规则，不整包安装面向 React / Tailwind / 营销页的外部 Skill，避免规则冲突与上下文膨胀。
- **持续维护**：后续开发若再踩到具体 UI/交互坑，直接向本文档「反模式黑名单」追加条款，有机械判定条件的同步沉淀进 `scripts/guard-check.py`。
