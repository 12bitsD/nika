# Nika Agent Studio — 字体评估与排版规范

状态：已落地（2026-12-04，配合 Agent Studio 视觉重塑）。
约束：零构建原生 ES Module、**零远程字体下载**（不引入数 MB WebFont 拖慢冷启动），全部通过系统字体栈与渐进增强 CSS 特性实现。

## 1. 语义角色与最终字体栈

| 角色 Token | 应用场景 | 首选字体栈（按优先级回退） | 关键排版参数 |
| --- | --- | --- | --- |
| `--font-ui` | 按钮、侧栏、会话列表、输入框、状态栏 | `Inter` → `SF Pro Text` → `-apple-system` → `Segoe UI` → `PingFang SC` → `Hiragino Sans GB` → `Noto Sans CJK SC` → `Microsoft YaHei` | 13–14px / 1.6，`tabular-nums` |
| `--font-prose` | Agent Markdown 正文、列表、引用、表格 | `Inter` → `SF Pro Text` → `-apple-system` → `PingFang SC` → `Hiragino Sans GB` → `Source Han Sans SC` → `Noto Sans CJK SC` → `Microsoft YaHei` | 14.5px / 1.8，`text-autospace: normal` |
| `--font-display` | 欢迎标题、品牌、Markdown H1–H4 | `Inter` → `SF Pro Display` → `-apple-system` → `PingFang SC` → `Source Han Sans SC` | 15.5–21px / 1.35–1.45，字距 `-0.015em` |
| `--font-mono` | 代码块、行内代码、快捷键 `kbd`、步骤追踪 | `SF Mono` → `JetBrains Mono` → `Cascadia Code` → `Menlo` → `Consolas` → `Sarasa Mono SC` → `PingFang SC` | 12.5px / 1.65，`liga`/`calt` 开启 |

## 2. 100 款候选字体评估矩阵

评分维度（1–5 分）：**中西文协调**（基线/x-height/字宽匹配）、**辨识度**（`0/O`、`1/l/I`、中文屏显清晰度）、**功能特性**（等宽数字、连字、字重覆盖）、**零成本可用性**（macOS/Windows/Linux 系统预装覆盖）。

### A. UI 与正文无衬线候选（1–30）

| # | 字体 | 中西文协调 | 辨识度 | 特性 | 系统可用 | 结论 |
| ---: | --- | :-: | :-: | :-: | :-: | --- |
| 1 | Inter | 5 | 5 | 5 | 3 | **入选**：UI/正文/标题首选，屏显 hinting 与 `tnum` 极佳 |
| 2 | SF Pro Text | 5 | 5 | 5 | 5 (macOS/iOS) | **入选**：macOS 原生 UI/正文首选，与苹方天然同基线 |
| 3 | SF Pro Display | 5 | 5 | 4 | 5 (macOS/iOS) | **入选**：大标题专用光学尺寸 |
| 4 | Segoe UI | 4 | 4 | 4 | 5 (Windows) | **入选**：Windows 原生 UI 回退 |
| 5 | PingFang SC (苹方) | 5 | 5 | 4 | 5 (macOS/iOS) | **入选**：macOS 中文首选，屏显灰度均匀 |
| 6 | Hiragino Sans GB (冬青黑体) | 5 | 5 | 3 | 4 (macOS) | **入选**：macOS 中文第二回退 |
| 7 | Microsoft YaHei (微软雅黑) | 4 | 4 | 3 | 5 (Windows) | **入选**：Windows 中文回退 |
| 8 | Source Han Sans SC (思源黑体) | 5 | 5 | 5 | 2 | **入选**：Linux/已装用户中文高质量回退 |
| 9 | Noto Sans CJK SC | 5 | 5 | 4 | 4 (Linux) | **入选**：Linux 中文默认回退 |
| 10 | Roboto | 4 | 4 | 4 | 4 (Android) | 移动 Android 自然回退 |
| 11 | Noto Sans | 4 | 4 | 4 | 4 | Android/Linux 拉丁回退 |
| 12 | Geist Sans | 5 | 4 | 4 | 1 | 优秀但非系统预装，不打包 |
| 13 | IBM Plex Sans | 5 | 5 | 5 | 2 | 风格偏工程硬朗，作备选 |
| 14 | Source Sans 3 | 4 | 4 | 4 | 2 | 字腔开阔，非系统预装 |
| 15 | Open Sans | 4 | 4 | 3 | 2 | 字宽偏宽，降低侧栏信息密度 |
| 16 | Lato | 3 | 4 | 3 | 2 | 人文衬线感强，与终端工具感略冲突 |
| 17 | Fira Sans | 4 | 4 | 4 | 2 | Firefox OS 遗产，窄屏优秀但需下载 |
| 18 | Ubuntu | 3 | 4 | 3 | 3 (Ubuntu) | 品牌感强，中文需混搭回退 |
| 19 | Cantarell | 3 | 4 | 3 | 4 (GNOME) | GNOME 桌面自然回退 |
| 20 | Helvetica Neue | 4 | 4 | 3 | 5 (macOS) | 小字号下 `l/I` 区分度弱于 SF Pro |
| 21 | Arial | 3 | 3 | 3 | 5 | 兜底可用，不支持现代 OpenType 数字特性 |
| 22 | system-ui | 5 | 5 | 4 | 5 | 已内联于 `-apple-system`/`BlinkMacSystemFont` 链 |
| 23 | San Francisco (旧版) | 5 | 5 | 4 | 4 | 已被 SF Pro Text 取代 |
| 24 | HarmonyOS Sans SC | 5 | 5 | 5 | 3 | 优秀国产屏显黑体，非桌面默认 |
| 25 | MiSans | 5 | 5 | 5 | 2 | 现代中文字面整齐，需下载故不入默认栈 |
| 26 | OPPO Sans | 4 | 4 | 4 | 2 | 品牌字体，不打包 |
| 27 | Alibaba PuHuiTi (普惠体) | 5 | 4 | 4 | 2 | 字重丰富，非系统预装 |
| 28 | WenQuanYi Micro Hei (文泉驿微米黑) | 3 | 4 | 2 | 3 (旧 Linux) | 老旧 Linux 兜底，由 Noto CJK 替代 |
| 29 | Droid Sans Fallback | 3 | 3 | 2 | 3 (旧 Android) | 仅极老设备兜底 |
| 30 | Apple SD Gothic Neo | 4 | 4 | 4 | 5 (macOS) | 韩文内容系统兜底 |

### B. 标题与编辑阅读候选（31–55）

| # | 字体 | 中西文协调 | 辨识度 | 特性 | 系统可用 | 结论 |
| ---: | --- | :-: | :-: | :-: | :-: | --- |
| 31 | New York (Apple Serif) | 4 | 5 | 4 | 4 (macOS) | 衬线阅读佳，但工作台保持无衬线统一感 |
| 32 | Georgia | 4 | 5 | 4 | 5 | 优秀屏显衬线，适合长文模式备选 |
| 33 | Charter | 4 | 5 | 3 | 4 (macOS) | 技术书籍阅读佳，不用于默认 UI |
| 34 | Source Serif 4 | 4 | 5 | 5 | 1 | 需下载，弃用 |
| 35 | Noto Serif CJK SC (思源宋体) | 5 | 5 | 4 | 3 | 长文引用备选，标题维持黑体层级 |
| 36 | Songti SC (宋体) | 4 | 4 | 3 | 5 (macOS) | 中文引文备选，不作为默认 |
| 37 | LXGW WenKai (霞鹜文楷) | 5 | 5 | 3 | 1 | 阅读温度高，但全字重体积大，不打包 |
| 38 | LXGW WenKai Screen | 5 | 5 | 3 | 1 | 屏显优化楷体，留给用户自定义 |
| 39 | IBM Plex Serif | 4 | 4 | 4 | 1 | 风格沉稳，非默认 |
| 40 | Merriweather | 4 | 5 | 3 | 1 | 字重偏粗，中文不协调 |
| 41 | PT Serif | 3 | 4 | 3 | 1 | 未采用 |
| 42 | Libre Baskerville | 3 | 4 | 3 | 1 | 标题装饰性强，不适合工程台 |
| 43 | Playfair Display | 2 | 3 | 3 | 1 | 高对比衬线，风格不符 |
| 44 | Fraunces | 2 | 3 | 4 | 1 | 风格不符 |
| 45 | Newsreader | 3 | 4 | 4 | 1 | 未采用 |
| 46 | Literata | 3 | 4 | 4 | 1 | 电子书优化，未采用 |
| 47 | Crimson Pro | 3 | 4 | 3 | 1 | 未采用 |
| 48 | Spectral | 3 | 4 | 4 | 1 | 长文优秀，未采用 |
| 49 | Work Sans | 4 | 4 | 4 | 1 | UI 标题备选，需下载 |
| 50 | Manrope | 4 | 4 | 4 | 1 | 几何现代，需下载 |
| 51 | Plus Jakarta Sans | 4 | 4 | 4 | 1 | 需下载 |
| 52 | DM Sans | 4 | 4 | 4 | 1 | 小字号优化好，非系统预装 |
| 53 | Public Sans | 4 | 4 | 4 | 1 | 政府级可读性，未打包 |
| 54 | Atkinson Hyperlegible | 3 | 5 | 3 | 1 | 辨识度极高，可作为无障碍自定义推荐 |
| 55 | Verdana | 4 | 5 | 3 | 5 | 字宽过大，降低信息密度 |

### C. 等宽与代码候选（56–80）

| # | 字体 | 中西文协调 | 辨识度 | 特性 | 系统可用 | 结论 |
| ---: | --- | :-: | :-: | :-: | :-: | --- |
| 56 | SF Mono | 5 | 5 | 5 | 5 (macOS) | **入选**：macOS 代码首选 |
| 57 | JetBrains Mono | 5 | 5 | 5 | 2 | **入选**：已装开发者首选，x-height 高、连字清晰 |
| 58 | Cascadia Code | 4 | 5 | 5 | 4 (Win11) | **入选**：Windows 终端原生首选 |
| 59 | Menlo | 4 | 5 | 3 | 5 (macOS) | **入选**：macOS 经典等宽回退 |
| 60 | Consolas | 4 | 5 | 3 | 5 (Windows) | **入选**：Windows 经典等宽回退 |
| 61 | Sarasa Mono SC (更纱黑体等宽) | 5 | 5 | 5 | 2 | **入选**：中英文 2:1 严格对齐最佳回退 |
| 62 | Fira Code | 4 | 5 | 5 | 2 | 连字丰富，用户本地已装时可自行加入 |
| 63 | IBM Plex Mono | 5 | 5 | 5 | 2 | 工程感极佳，非系统预装 |
| 64 | Source Code Pro | 4 | 5 | 4 | 2 | Adobe 出品，清晰稳健 |
| 65 | Maple Mono | 5 | 5 | 5 | 1 | 圆角现代、中文配套好，需下载故不内置 |
| 66 | Maple Mono NF CN | 5 | 5 | 5 | 1 | 带图标字形体积大，不内置 |
| 67 | Geist Mono | 4 | 5 | 4 | 1 | 现代极简，需下载 |
| 68 | Berkeley Mono | 5 | 5 | 4 | 1 | 商业授权字体，不打包 |
| 69 | Monaco | 4 | 4 | 2 | 5 (macOS) | 经典但 `0` 无斜杠，排在 Menlo 之后 |
| 70 | Courier New | 3 | 3 | 2 | 5 | 字重过细，屏显发虚，仅系统最终兜底 |
| 71 | Roboto Mono | 4 | 4 | 4 | 3 | Android 代码回退 |
| 72 | Ubuntu Mono | 4 | 4 | 3 | 3 | Ubuntu 桌面回退 |
| 73 | DejaVu Sans Mono | 4 | 5 | 3 | 4 (Linux) | Linux 覆盖广，字形偏宽 |
| 74 | Liberation Mono | 3 | 4 | 3 | 4 (Linux) | Courier 度量兼容，备选 |
| 75 | Inconsolata | 4 | 4 | 3 | 2 | 人文等宽，小字号偏细 |
| 76 | Hack | 4 | 5 | 4 | 2 | 源码阅读优秀，需下载 |
| 77 | Iosevka | 5 | 5 | 5 | 1 | 极窄高信息密度，需下载 |
| 78 | Commit Mono | 4 | 5 | 5 | 1 | 可定制性强，需下载 |
| 79 | Intel One Mono | 4 | 5 | 4 | 1 | 低视力友好，需下载 |
| 80 | monospace (generic) | 3 | 3 | 2 | 5 | 规范最终兜底 |

### D. 中文专项与系统补充候选（81–100）

| # | 字体 | 中西文协调 | 辨识度 | 特性 | 系统可用 | 结论 |
| ---: | --- | :-: | :-: | :-: | :-: | --- |
| 81 | Source Han Sans CN | 5 | 5 | 5 | 2 | 与思源黑体 SC 同源 |
| 82 | Noto Sans SC (Google Fonts 子集版) | 5 | 5 | 4 | 2 | 子集化适合 Web，但违背零下载约束 |
| 83 | PingFang TC | 5 | 5 | 4 | 5 (macOS) | 繁体中文系统回退 |
| 84 | PingFang HK | 5 | 5 | 4 | 5 (macOS) | 港版繁体系统回退 |
| 85 | Microsoft JhengHei (微软正黑体) | 4 | 4 | 3 | 5 (Windows) | Windows 繁体回退 |
| 86 | Heiti SC (黑体-简) | 3 | 4 | 2 | 4 (旧 macOS) | 已由苹方取代 |
| 87 | STHeiti (华文黑体) | 3 | 4 | 2 | 4 | 旧系统兜底 |
| 88 | SimHei (黑体) | 3 | 3 | 2 | 4 (旧 Windows) | 中宫偏紧，仅旧 XP 兜底 |
| 89 | SimSun (宋体) | 3 | 3 | 2 | 4 (旧 Windows) | 点阵小字号清晰但风格陈旧 |
| 90 | DengXian (等线) | 4 | 4 | 3 | 5 (Windows) | Office 默认，正文偏细 |
| 91 | Yu Gothic | 4 | 4 | 3 | 4 (Win/macOS) | 日文内容系统回退 |
| 92 | Hiragino Kaku Gothic ProN | 4 | 5 | 3 | 5 (macOS) | macOS 日文回退 |
| 93 | Meiryo (メイリオ) | 4 | 4 | 3 | 4 (Windows) | Windows 日文回退 |
| 94 | Malgun Gothic | 4 | 4 | 3 | 4 (Windows) | Windows 韩文回退 |
| 95 | Noto Sans KR | 4 | 4 | 4 | 3 | 韩文 Linux 回退 |
| 96 | Noto Sans JP | 4 | 4 | 4 | 3 | 日文 Linux 回退 |
| 97 | Sarasa Gothic SC (更纱黑体比例) | 5 | 5 | 4 | 1 | 与 Inter 搭配极佳，需下载 |
| 98 | TsangerYuYang (仓耳渔阳体) | 4 | 4 | 4 | 1 | 现代屏显黑体，非预装 |
| 99 | 9527 / 得意黑 (Smiley Sans) | 3 | 4 | 3 | 1 | 倾斜窄体适合海报，不适合正文 |
| 100 | ZCOOL QingKe HuangYou (站酷庆科黄油体) | 2 | 3 | 2 | 1 | 展示型美术字，不用于工程工作台 |

## 3. 20 轮排版迭代记录

| 轮次 | 调整项 | 变更参数与依据 | 验证方式 |
| ---: | --- | --- | --- |
| R01 | 角色解耦 | 将旧版全局 `var(--mono)` 拆分为 `--font-ui` / `--font-prose` / `--font-display` / `--font-mono` | 样式令牌检查 |
| R02 | 正文基准字号 | 13px（终端风）→ **14.5px**（中文长文最佳屏显阈值） | 浏览器截图（amber） |
| R03 | 正文行高 | 1.6 → **1.8**（中文方块字需要更大行间留白防止压迫感） | 多段落混排走查 |
| R04 | 阅读行宽 | `max-width: 780px` → `--measure: 760px`（约 34–38 个全角汉字/行） | 桌面 1280/1440 视口 |
| R05 | 标题阶梯 | H1 `21px/700`、H2 `18px/650`、H3 `15.5px/600`、H4 `14.5px/600`，字距 `-0.015em` | 多级标题层级核对 |
| R06 | 段落节奏 | 段落间距 `10px` → `12px`，块间距 `14px`，避免段落粘连 | 富文本会话截图 |
| R07 | 列表缩进与标记 | `padding-left: 24px`，`li` 间距 `4px`，`::marker` 使用 `--muted` 弱化视觉噪音 | 嵌套/松紧列表核对 |
| R08 | 任务列表对齐 | 含 checkbox 的 `li` 左移 `-20px` 对齐文本基线，checkbox 右距 `8px` | GFM 任务列表测试 |
| R09 | 引用块质感 | 左边框 `3px solid var(--accent)` + 浅表面背景，内边距 `8px 16px` | blockquote 截图 |
| R10 | 行内代码 | 字号 `0.88em`，`padding: 2px 6px`，圆角 `5px`， accent 着色区分正文 | 中英文行内代码混排 |
| R11 | 代码块排版 | `12.5px / 1.65`，内边距 `14px 16px`，语言标签去除旧 `$` 前缀 | Python/TS/Diff 截图 |
| R12 | 等宽连字与数字 | `pre code` 开启 `font-feature-settings: "liga" 1, "calt" 1`；全局 `tabular-nums` | 数字表格对齐 |
| R13 | 表格密度 | 单元格 `8px 12px`，`13px` 字号，表头 `600` 字重，边框合并为圆角卡片 | 4 列性能对比表截图 |
| R14 | 中西文自动间距 | `.agent-body` 启用 `text-autospace: normal`（渐进增强，不支持浏览器无损回退） | Chromium 渲染检查 |
| R15 | 输入框体验 | 字号 `14px / 1.6`，高度自适应至 `180px`，未超限隐藏纵向滚动条 | 浏览器输入走查 |
| R16 | 移动端防缩放 | `@media (max-width: 760px)` 下输入框/设置项字号 `16px`，避免 iOS 自动放大 | 移动视口模拟 |
| R17 | 元数据层级 | 时间戳/来源 `11px` 但对比度提升至 ≥5.16:1，兼顾弱化与可读 | WCAG AA 数学计算 |
| R18 | 快捷键 `kbd` | `10.5px` 等宽、细边框、表面底色，与按钮内文案基线对齐 | 顶栏/面板/登录页截图 |
| R19 | 用户消息气泡 | `14px / 1.65`、字重 `500`、`overflow-wrap: anywhere`，左侧「你 / ↳」徽标 | 长文/插话消息核对 |
| R20 | 长词与溢出保护 | 正文 `overflow-wrap: break-word`，代码横向滚动，表格容器 `overflow-x: auto` | 窄屏 390px 视口检查 |
