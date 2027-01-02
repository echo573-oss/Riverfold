# AionsHome UI/UX 设计与交互实战指南

> **按需加载**：新增或修改页面入口、交互、文案或样式时阅读本文。纯后端改动、微小文案调整不增加额外美工或截图流程。
>
> **三层页面与审美阅读范围**：
> - **普通工具页**：接入公共审美基准（`<html data-page-theme="subpage">` + `common.css` + `theme.js`），遵守本文规范直接施工，无需人工选稿。
> - **日常生活页**：接入公共审美基准，施工前须阅读[长期审美指南](design-preferences.md)并参考已有优秀页面，由施工 Agent 自行完成轻量设计。
> - **重点体验页**：施工前须阅读[长期审美指南](design-preferences.md)，先生成设计图经用户确认后再施工，尽可能完整保留设计细节。
>
> **设备与视口参数（按需）**：涉及页面设计、切图导出、响应式布局、安全区、软键盘适配或多端验收时，阅读[真实设备与显示环境档案](device-display-profile.md)（勿用历史测试视口代替实测参数）。
>
> **技术栈现状**：原生 HTML / CSS / JS（无前端框架、无打包步骤），页面保持结构/样式/脚本分离；运行端覆盖 PC 桌面浏览器、手机浏览器与 Android WebView（`AionApp/`）；主聊天功能通常在私聊（`chat.*`）与聊天室（`chatroom.*`）成对出现。

---

## 一、页面表达与共享资产

统一基础零件，不统一设计作品：普通子页默认获得温和克制的双主题审美底线；日常生活页与重点体验页保留独立艺术表达。

- **三类主题职责划分（禁止混用；浅色为主力体验）**：
  1. **普通子页默认审美基准（新增与治理子页必选）**：在 `<html>` 声明 `data-page-theme="subpage"`，加载 `common.css` + `theme.js`（或 `common.js`，需要确认/提示/输入弹窗时加 `aion-dialog.css` + `aion-dialog.js`）。**浅色模式是日常主力体验**：`common.css` 中 `:root[data-page-theme="subpage"]` 提供温润暖米纸底（`#f6f1e7` / `#fffcf6` / `#efeae0`）、清晰暖墨文字与柔和灰绿主色（`#496253`），避免浅色背景白字（如旧 `#ff8359` 橙底白字）、过淡辅助字、默认蓝链与冷蓝卡片；深色模式由 `theme.css` 同名选择器承接暖炭石色，满足基本可读性与协调即可，不再单独投入精力精修深色配色。
  2. **聊天 / 剧场历史星空主题与未迁移旧页**：`theme.css` 无 `data-page-theme="subpage"` 时的默认深蓝星空（`#050923` + `#8e6cff`）仅保留给聊天页、剧场与未迁移历史页面，**严禁**让新增普通子页直接裸吃这套紫蓝夜空色板，也不顺手批量迁移无关旧页。
  3. **独立艺术设计页**：如主页、寄往以后（`aion-chat/static/future-art/`）、日记（`diary-paper.css`）、手账（`journal.css`）等拥有独立视觉语言，继续保留，不纳入普通子页统一治理。
- **严禁**引入通用后台管理系统风、冷冰冰的 SaaS 表格表单风、过密的横线/方框套娃，或 AI 模板味（紫蓝霓虹渐变、无意义数据角标）。
- **主题与皮肤变量（必须使用，禁止硬编码前景色/背景色）**：
  - 基础色板与控件变量（`common.css` + `theme.css`）：`--bg`、`--surface`、`--surface2`、`--surface3`、`--border`、`--border-strong`、`--text`、`--text2`、`--text3`、`--accent`（文字/链接/激活态/聚焦描边）、`--accent-solid`（实心主按钮与开关填充，配合 `--accent-contrast` 保底深浅双主题对比度）、`--accent-soft`（温和浅底状态胶囊/选中态）、`--danger`、`--danger-solid`、`--danger-soft`、`--warn`、`--warn-soft`、`--soft-shadow`、`--dialog-bg`、`--dialog-backdrop`、`--dialog-shadow`。
  - 聊天/剧场双主题（`aion-chat/static/chat-day-glass.css`、`aion-chat/static/theme.css`）：`--user-bg`、`--ai-bg`、`--glass-panel`、`--glass-popup`、`--glass-shadow`、`--soft-shadow`；通过 `data-theme="light" | "dark"` 与 `window.AionTheme` 切换。
  - 自定义皮肤（`aion-chat/static/skin-loader.js`）：壁纸通过 `--aion-skin-*` 注入，聊天区浮层与卡片须使用语义变量或半透明磨砂底色，确保换壁纸后文字依然清晰可读。
- **已有共享组件与交互参考**：
  - 子页骨架与基础控件（`common.css` / `common.js`）：`.sub-page`、`.top-bar`（含 `.back-btn`，iframe 中自动接管 `navigateSubPageBack()`）、`.page-content`、`.list-container`、`.list-empty`、`.form-label`、`.form-input`、`.form-hint`、`.toggle-switch`、`.btn-row` / `.btn-save` / `.btn-cancel`。
  - 轻量提示：`showToast(msg)`（`.toast-msg`）。
  - 统一确认/提示/输入弹窗：`aion-dialog.js` + `aion-dialog.css` 提供的 `aionAlert` / `aionConfirm` / `aionPrompt`（`<dialog class="aion-modal-dialog">`），**禁止**新增浏览器原生 `alert()` / `confirm()` / `prompt()`。与阅读/编辑类详情弹窗用途不同，不必强行合并，但详情弹窗同样应克制分隔线与边框，并使用 `--dialog-bg` / `--dialog-backdrop` / `--dialog-shadow`。
  - 聊天交互参考样本：消息更多菜单 `.msg-menu`、语音长按/右键浮层 `voice-favorite-action.js`（`.voice-favorite-menu`）、底部操作表 `.image-save-menu-overlay` / `.image-save-menu`、底部抽屉 `.toy-edit-sheet`、输入区加号菜单 `.plus-menu`。

### 弹窗与浮层尺寸

弹窗尺寸应根据内容量、阅读需求、操作复杂度和实际可用视口（见[真实设备与显示环境档案](device-display-profile.md)）主动设计，不应机械沿用通用弹窗的默认尺寸。

- 简单确认、短提示及少量选项使用紧凑弹窗。
- 普通设置及表单使用适中的弹窗。
- 涉及长文阅读、内容编辑、历史记录、记忆管理等场景时，默认采用宽敞的大型弹窗，必要时使用近全屏布局。
- 充分利用可用屏幕空间，避免因过于保守的宽高限制（如低矮的固定像素高度上限）导致文字频繁换行、内容拥挤、编辑区域狭小及不必要的内部滚动；长内容优先单层内容区滚动，原生 `<dialog>` 须声明 `max-width: none` 防窄屏白白缩宽，单图展示与多图网格须区分。
- 兼顾手机外屏、折叠屏展开状态和桌面端（含横屏矮视口与外接大屏竖屏），根据实际视口及内容特征调整布局，同时考虑软键盘弹出后的操作体验（手机 WebView 弹键盘时 `100dvh` 不会缩小，须联动 `visualViewport` / `--ember-app-height` 防遮挡）。
- 验收时使用具有代表性的真实内容，检查阅读舒适度、编辑空间及操作便利性，不仅检查弹窗能否正常打开。

优先复用现有弹窗组件及 `common.css` `:root` 已有的分层尺寸变量（`--modal-w-confirm`、`--modal-w-form`、`--modal-w-editor`、`--modal-w-reader` / `--modal-w-showcase`、`--modal-max-h`、`--modal-measure`、`--modal-close-size`，已覆盖横屏笔记本、外接大屏竖屏 `(orientation: portrait) and (min-width: 769px) and (min-height: 1000px)` 与手机窄屏）。以上为设计判断原则，不要求为此新建复杂的组件体系或尺寸配置系统。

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
   - **沉浸式艺术页**：把顶部系统状态栏和底部手势导航区一并纳入构图。背景与装饰可延伸到安全区，重要文字、按钮和点击热区必须避让。已定稿页面优先用颜色衔接（图片顶沿可在子页声明 `--aion-safe-bg`），不为填满安全区拉伸、重排或重做美术资产。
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
3. **交付前（真实渲染自审）**
   - **审美自审（新增或大改用户可见页面/弹窗必做）**：用合成数据验收桌面宽屏、Find N3 外屏 343×764 和典型弹窗，主题按 [AGENTS.md 的验收约定](../AGENTS.md#android-真机验收)（按需复用 `scripts/device-visual/page-shot.js`，不进日常测试门禁）。重点核查：浅色背景与文字/按钮对比度清晰（无浅底白字、无默认蓝链）、无过密横线/边框与冷蓝/紫橙渐变模板味、343px 窄屏无溢出、交互闭环完整；补验深色时检查有无非预期紫蓝残留。纯后端改动与微小文案调整不执行此步骤。
   - **视觉回归（仅改聊天页共享 CSS 或拆合样式时按需）**：用 `scripts/device-visual/` 的聊天页视觉回归工具做改动前后对照（浏览器计算样式 + 截图，Find N3 真机内外屏），用法与判读见该目录 `README.md`；不进日常快测与发布门禁。

---

## 五、参考来源与维护约定

- **筛选吸收来源**：Apple Human Interface Guidelines（手势直觉与安全区）、Google Material Design 3（层级与触摸热区）、Nielsen Norman Group（可见性/防错/反馈）、WCAG 2.2（对比度与焦点可达）、`vercel-labs/web-interface-guidelines`（Web 交互与表单细则）、`pbakaus/impeccable`（AI 模板味反模式）、`anthropics/skills` (`frontend-design`)。
- **裁剪原则**：仅内化适配原生 HTML/CSS/JS 与移动端聊天场景的实战规则，不整包安装面向 React / Tailwind / 营销页的外部 Skill，避免规则冲突与上下文膨胀。
- **持续维护**：后续开发若再踩到具体 UI/交互坑，直接向本文档「反模式黑名单」追加条款，有机械判定条件的同步沉淀进 `scripts/guard-check.py`。
