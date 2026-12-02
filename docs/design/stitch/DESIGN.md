# DESIGN.md — agentgenerator 装配工作台 · Precision Assembly Workbench

> Stitch 项目：`agentgenerator-workbench-v3`（`projects/12943492072045909409`）
> Design System：`assets/182835763975239094`（Precision Assembly Workbench）
> 适用范围：`frontend/src/styles.css` 及 `frontend/src/components/*.tsx` 的渐进式视觉改造

---

## 1. 视觉气质（Atmosphere）

**“精密工程工作台”**：浅色、克制、高信噪比。对标 Linear / Stripe Workbench / Vercel 的企业级质感，**不是**拖拽式低代码玩具画布。

| 维度 | 取值 | 含义 |
| --- | --- | --- |
| 密度 Density | 7 / 10 | 偏驾驶舱，但保留呼吸感；数值、哈希全部用等宽字体 |
| 变化度 Variance | 3 / 10 | 三栏 IDE 网格对齐，结构可预测 |
| 动效 Motion | 3 / 10 | 静态克制；只做 150ms 的不透明度 / 位移过渡 |

核心视觉焦点只放在三个高价值工作流上：**审稿（缺口与冲突，含规则边界确认）→ 验证留证（接口试调 → scenarios.yaml）→ 评测门禁（pass^3 与轨迹 Diff）**。规则边界确认不单设页面，作为规则节点右栏中的一张小卡片出现。

---

## 2. 色彩 Token

### 2.1 表面分层（瓷白分层）

| Token | Hex | 角色 |
| --- | --- | --- |
| `--bg` App Canvas Gray | `#F4F5F7` | 页面底色、流程画布底色 |
| `--panel` Panel White | `#FFFFFF` | 顶栏、左右侧栏、卡片 |
| `--sunken` Sunken Well | `#F8F9FB` | 表头、代码块、折叠行 |
| `--line` Hairline | `#E4E7EC` | 1px 分隔线、卡片描边 |
| `--line-strong` Strong Border | `#D0D5DD` | 输入框描边、选中行 |
| `--canvas-dot` | `#D9DDE3` | 画布点阵（16px 间距，1px 点） |

### 2.2 文本

| Token | Hex | 角色 |
| --- | --- | --- |
| `--text` Graphite Ink | `#101828` | 主文本（禁止纯黑 `#000`） |
| `--text-2` Slate | `#475467` | 次级文本、表格值 |
| `--muted` Muted | `#98A2B3` | 辅助说明、占位 |

### 2.3 品牌强调（全局唯一强调色）

| Token | Hex | 角色 |
| --- | --- | --- |
| `--primary` Ink Indigo | `#3B4FD8` | 主 CTA、激活标签下划线、选中焦点环、链接 |
| `--primary-hover` | `#2F3FB8` | 悬停 / 按下 |
| `--primary-soft` | `#EEF1FD` | 选中行底、提示横幅底 |

### 2.4 四类节点语义色（只用于 8px 圆点、3px 左侧色条、小号着色药丸，**绝不整块填充**）

| 节点 | Token | 主色 | 浅底 | 语义 |
| --- | --- | --- | --- | --- |
| 规则 Rule | `--node-rule` | `#3E54C8` 深靛蓝 | `#EDF0FB` | 确定性逻辑 |
| 接口 API | `--node-api` | `#0E8F72` 翡翠青绿 | `#E8F6F2` | 外部系统调用 |
| 受控 Agent | `--node-agent` | `#7A5AC8` 暖紫罗兰 | `#F3EFFB` | 语言理解 / 抽取 |
| 人工确认 Human | `--node-human` | `#C77A0A` 琥珀橙 | `#FDF4E6` | 敏感审批 / 阻断确认 |

> 与现有 `styles.css` 的差异：现有 `--ai: #7c3aed` 饱和度偏高，统一降为 `#7A5AC8`；规则节点不再复用品牌 `--primary`，而使用独立的 `--node-rule`，避免“选中态”和“规则类型”撞色。

### 2.5 状态色

| Token | 主色 | 浅底 | 用途 |
| --- | --- | --- | --- |
| `--bad` 阻断 / 冲突 Rose | `#D92D43` | `#FDECEE` | 缺口红点、冲突卡边框、阻断药丸 |
| `--warn` 警告 Amber | `#B76E00` | `#FFF6E5` | 警告点、`rule_boundary_untested` |
| `--ok` 已验证 Green | `#12805C` | `#E7F5EF` | 已验证绿勾、门禁通过、变异体已杀死 |
| `--info` | `#3B4FD8` | `#EEF1FD` | 中性提示（复用品牌色） |
| `--pii` PII 打码标签 | `#D92D43` | `#FDECEE` | `pii_level=high` 的脱敏芯片 |

### 2.6 阴影

```css
--shadow-1: 0 1px 2px rgba(16, 24, 40, 0.05);   /* 卡片 */
--shadow-2: 0 8px 24px rgba(16, 24, 40, 0.08);  /* 弹层 / 悬浮按钮 */
--ring: 0 0 0 2px #FFFFFF, 0 0 0 4px #3B4FD8;   /* 选中焦点环 */
```

禁止：外发光、霓虹渐变、渐变文字。

---

## 3. 字体与字号

```css
--font-ui: 'Geist', 'PingFang SC', 'Noto Sans SC', 'Microsoft YaHei', system-ui, sans-serif;
--font-mono: 'JetBrains Mono', 'SFMono-Regular', Menlo, Consolas, monospace;
font-feature-settings: 'tnum' 1;  /* 所有数值使用等宽数字 */
```

| 级别 | 字号 / 字重 / 行高 | 用途 |
| --- | --- | --- |
| `title-md` | 18px / 600 / 1.4，字距 -0.01em | 面板主标题（如节点名“查询保单”） |
| `title-sm` | 14px / 600 / 1.45 | 区块标题（AI 预填建议、工程门禁质检） |
| `body` | 13px / 400 / 1.5 | 正文（沿用现有 `font-size: 13px`） |
| `caption` | 12px / 400 / 1.45 | 说明、表格次要信息 |
| `micro` | 11px / 500，字距 +0.02em | 药丸、芯片、图例 |
| `mono-sm` | 12px / 500 / 1.5 | 哈希、字段名、表达式、HTTP 路径、JSON / YAML |
| `metric` | 28px / 600 mono | 门禁大指标（`20 / 20`、`pass^3 = 86.7%`） |

**等宽字体强制场景**：`SPEC_HASH`、`contract_hash`、`mapping_hash`、`build_id`、`step_key`（`cpic_s4`）、字段路径（`path.policy_no ← slots.policy_no`）、表达式（`days >= 90`）、HTTP 方法与路径、所有数值指标。

---

## 4. 间距、圆角与布局

- **4px 基础网格**：`4 / 8 / 12 / 16 / 24 / 32`
- 面板内边距 16px，卡片内边距 12–14px，卡片间距 8–12px
- **圆角**：控件 6px · 卡片 / 面板 8px · 药丸 / 胶囊 999px（现有 `--radius: 10px` 收紧为 8px）
- **骨架布局**（1440×900 基准）：

```
┌──────────────────────── TopBar 48px ─────────────────────────┐
│ LeftOutline 240px │      Center (fill)      │ Right 420px     │
│ 步骤大纲 + 图例    │  只读流程画布 / 矩阵表   │ 审稿 / 质检面板  │
│ DomainCatalog 入口 │  底部折叠试跑条 32px     │                 │
└───────────────────────────────────────────────────────────────┘
```

- 栏间只用 1px 发丝线分隔，不加阴影
- 页面整体不滚动，各栏内部独立滚动

---

## 5. 组件规范

### 5.1 顶栏 TopBar（48px，四屏完全一致）
左：产品标识 + `agentgenerator` → 流程切换器“太平洋医疗险理赔预审” → 等宽徽章 `Spec v1.1`、`hash: 9f2a8c` → 状态药丸 `2 阻断 / 1 警告`（rose 浅底）。
中：下划线式导航标签 `装配审稿 / 接口试调 / 评测门禁`（三个），激活态是 2px `--primary` 下划线加 600 字重。
右：幽灵图标按钮（历史、设置）+ **唯一主 CTA** `编译发布`。存在阻断时，按钮保持可见但置灰，悬停提示阻断原因。

### 5.2 按钮
| 类型 | 样式 |
| --- | --- |
| Primary | `--primary` 实底、白字、32px 高、6px 圆角；按下时 `translateY(1px)` |
| Secondary | 白底、1px `--line-strong`、`--text` 文字 |
| Ghost | 透明、`--text-2`，悬停 `--sunken` 底 |
| Danger-confirm | 白底、rose 描边、rose 文字（如“改用新建议（需填写理由）”） |

### 5.3 药丸 / 胶囊 / 芯片
- 高 20px，字号 11–12px，浅底 + 同色系深字
- **置信度胶囊**：`高` = ok 浅底；`中` = warn 浅底（LLM 建议最高为 `中`）
- **来源芯片**：`OpenAPI` / `历史装配` / `LLM`，中性灰底 + 等宽字体，按优先级排序
- **分支芯片**（画布边标签）：等宽 11px，白底发丝描边：`success` / `not_found` / `error`

### 5.4 流程节点卡（FlowCanvas）
- 180×56 白卡、1px 发丝描边、8px 圆角、**左侧 3px 语义色条**
- 第一行是节点标题（13px / 600），第二行是 `step_key`（等宽 11px，muted）
- 右上角角标：红点 + 缺口数（rose），或绿勾（已验证）
- 选中态使用 `--ring` 焦点环，不改变填充色
- 连线：1.5px `#98A2B3`；决策边是实线加等宽条件芯片；拒赔 / 兜底边是 4-4 虚线
- 画布底：`--bg` 加 16px 点阵

### 5.5 冲突对比卡（Conflict Card）
- 1.5px `--bad` 描边；头部 rose 浅底条：“与人工已确认值冲突 · 绝不静默覆盖”
- 主体分左右两栏：左“人工已确认 `confirmed`”（中性底，附确认人和时间），右“新预填建议 · 来源 · 置信度”（warn 浅底）
- 底部操作：`保留确认值`（Secondary，默认焦点）· `查看依据`（Ghost）· `改用新建议（需填写理由）`（Danger-confirm）

### 5.6 折叠高把握行
`--sunken` 底、36px 高、单行文案“已折叠 4 项高把握建议 · 一键采纳”，右侧是文字按钮和展开箭头。

### 5.7 数据表（映射表）
- 行高 36–40px，表头 `--sunken` 底 + 12px / 500 + `--text-2`
- 行间只用发丝线，值列用等宽字体

### 5.7b 边界确认卡（规则节点右栏）
- **一次只显示一道题**。右栏只有这一张卡，不另设“规则说明”卡；条款原文改为面板标题右侧的一个文字链接“条款原文”
- 卡头：标题“边界确认”，副标题“先作答，再看 AI 的规则是否一致”；右侧步骤指示“第 2 / 3 题”加三个 6px 圆点（绿 = 一致，rose = 不一致，灰 = 未答）
- 题干 14px 一句大白话（如“保单生效第 90 天出险（疾病），应该？”），下面一行三个等宽按钮 `赔付 / 不赔 / 需追问`；已选为 `--primary` 实底
- 作答后才显示对照结果：一致显示绿色“与规则一致”；不一致显示 rose“与规则不一致：…”和小按钮“去修正规则”
- 卡底是“‹ 上一题 / 下一题 ›”两个文字按钮；卡片下方一行 muted 说明“未确认的边界会作为缺口阻止发布”。面板不设底部操作栏，答案即时保存
- **禁止**在这张卡上出现 AST、变异、hypothesis、哈希等工程术语；工程质检在后台运行，只以缺口红点的形式反馈

### 5.8 代码块（JSON / YAML）
`--sunken` 底、1px 发丝描边、等宽 12px、左侧行号用 `--muted`；PII 打码值后跟 rose 芯片 `PII 高 · 已打码`。

### 5.9 门禁指标卡
- 白卡，三张宽度**不等**（确定性基线较窄，多轮稳定性最宽）
- 大数字用 `metric` 级等宽字体；阈值条高 4px，标注阈值线 `≥ 80%`
- 零容忍断言以“红绿灯行”呈现：8px 圆点、标签、等宽计数 `0`

### 5.10 时间轴（多轮轨迹）
左侧 1px 竖线加节点圆点。每行依次为：轮次 `T1`（等宽）、角色（用户 / 系统）、文本、节点芯片。审批通道步骤额外加徽章“独立认证通道 · 与用户聊天通道物理隔离”（human 琥珀浅底）。

### 5.11 悬浮 AI 补丁按钮
右下角 40px 圆形、白底、1px `--line-strong`、`--shadow-2`，文字是“AI 补丁”。**不发光、不渐变**。

---

## 6. 交互状态

| 状态 | 规则 |
| --- | --- |
| Hover | 背景切到 `--sunken`，或边框加深一级；150ms 过渡 |
| Active | 按钮 `translateY(1px)` |
| Focus | `--ring` 双层焦点环 |
| Disabled | 不透明度 0.5，并保留阻断原因提示 |
| Loading | 骨架屏（与布局尺寸一致），不用通用转圈 |
| Empty | 一句说明，加一个指向下一步的文字按钮 |

---

## 7. 禁用清单（Anti-patterns）

- 不画 Dify 式组件商店 / 拖拽组件箱；左栏只放步骤大纲与只读 `DomainCatalog`
- 不用 emoji、霓虹 / 紫色渐变外发光、渐变文字、深色模式
- 节点语义色不做整块填充
- 不用纯黑 `#000`
- 不编造业务数据；示例数据全部取自太平洋医疗险理赔预审（`cpic_medical_claim` · Spec v1.1）真实场景
- 界面文案一律用中文，技术标识符保留英文并用等宽字体

---

## 8. `styles.css` 落地 Token（可直接替换 `:root`）

```css
:root {
  /* surfaces */
  --bg: #F4F5F7; --panel: #FFFFFF; --sunken: #F8F9FB;
  --line: #E4E7EC; --line-strong: #D0D5DD; --canvas-dot: #D9DDE3;
  /* text */
  --text: #101828; --text-2: #475467; --muted: #98A2B3;
  /* brand */
  --primary: #3B4FD8; --primary-hover: #2F3FB8; --primary-soft: #EEF1FD;
  /* node semantics */
  --node-rule: #3E54C8;  --node-rule-soft: #EDF0FB;
  --node-api: #0E8F72;   --node-api-soft: #E8F6F2;
  --node-agent: #7A5AC8; --node-agent-soft: #F3EFFB;
  --node-human: #C77A0A; --node-human-soft: #FDF4E6;
  /* status (keeps existing names for compatibility) */
  --ok: #12805C;  --ok-soft: #E7F5EF;
  --warn: #B76E00; --warn-soft: #FFF6E5;
  --bad: #D92D43; --bad-soft: #FDECEE;
  --ai: var(--node-agent); --ai-soft: var(--node-agent-soft);
  /* geometry */
  --radius-sm: 6px; --radius: 8px; --radius-pill: 999px;
  --shadow: 0 1px 2px rgba(16, 24, 40, 0.05);
  --shadow-2: 0 8px 24px rgba(16, 24, 40, 0.08);
  --ring: 0 0 0 2px #FFFFFF, 0 0 0 4px #3B4FD8;
  /* type */
  --font-ui: 'Geist', 'PingFang SC', 'Noto Sans SC', 'Microsoft YaHei', system-ui, sans-serif;
  --font-mono: 'JetBrains Mono', 'SFMono-Regular', Menlo, Consolas, monospace;
  font-family: var(--font-ui);
  font-size: 13px;
  color: var(--text);
  background: var(--bg);
}
```
