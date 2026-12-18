# INFORMATION_ARCHITECTURE — 信息架构权威

Status: current（入口见 [CURRENT.md](CURRENT.md)）

本文是界面**路由与页面身份、导航条目、用户门落点、界面术语**的唯一权威。页面内交互、状态归属、
草稿与可访问性仍归 [FRONTEND_WORKBENCH](FRONTEND_WORKBENCH.md)；产品语义归
[PRODUCT](PRODUCT.md) 与 [CREATION_FLOW](CREATION_FLOW.md)；领域实体与代码锚点归
[DOMAIN_VOCABULARY](DOMAIN_VOCABULARY.md)。

本文区分**事实**与**规则**：事实描述当前代码并附锚点，代码变化时同批更新；规则是后续改动必须
遵守的约束，需要改变规则时先取得 Owner 决定，再同批修改规则与代码。若存在事实不满足规则之处，
单独记为差距，不当作规则。

## 1. 层级与页面身份

当前工作台以项目导演对话为中心，不保留独立的项目概览子路由或按对象拆分的子路由。

| 层 | 定义 | 承载 |
|---|---|---|
| L1 全局外壳 | 无项目上下文或跨项目 | 项目大厅 `/`、文化知识库 `/knowledge`、全局设置抽屉 |
| L2 项目工作台 | 已有 `projectId` | `/projects/$projectId` 根页面：项目导演对话、作品预览、镜头时间轴；项目工具入口 |
| L3 工作表面 | 已进入工具、设置分类或选中对象 | 非模态项目工具抽屉、全局设置抽屉、场景/镜头/审片/剪辑深链 |

规则：

1. 路径只决定页面身份，生产路由只有 `/`、`/knowledge`、`/projects/$projectId`。项目工具、设置抽屉、
   当前对象和焦点由经过校验的 search 参数决定，不因此新增平行页面或第四层。
2. 所有 search 参数必须在路由或 `frontend/src/lib/workspaceRoutes.ts` 中校验；未知值丢弃或归一，
   不得用未校验字符串切换业务页面身份。
3. 项目工具抽屉是非模态的，打开工具时保留同一项目导演对话和未发送草稿；离开有未保存草稿的工具前
   必须先确认。
4. 关闭工具后恢复触发按钮焦点；从工具明确返回导演对话时聚焦项目导演输入区。

## 2. 路由与 search 表（事实）

路由树由 `frontend/src/routeTree.gen.ts` 显式构造，生产路由检查由
`frontend/scripts/check-production-routes.mjs` 执行。

| 地址 | 层 | 页面职责 | 主要 search 参数 |
|---|---|---|---|
| `/` | L1 | 项目大厅：登录/首次 Owner、建项、工作空间切换、项目列表与最近打开 | `create`、`panel=recent`；可叠加 `settings` |
| `/knowledge` | L1 | 文化知识库：分类、目录、版本正文与发布 | `project`（来自项目时的返回/引用上下文）；可叠加 `settings` |
| `/projects/$projectId` | L2 | 项目工作台：导演对话、作品预览与镜头时间轴；打开工具或设置 | 见下表 |

`/projects/$projectId` 的 search 契约在 `frontend/src/lib/workspaceRoutes.ts`：

| 分组 | 参数 | 说明 |
|---|---|---|
| 工具 | `tool=script\|materials\|assets\|review\|editing\|production` | 打开唯一项目工具抽屉 |
| 焦点 | `focus=director\|prompts\|generate\|candidates\|structure\|storyboard` | 控制导演输入、候选或场景/分镜视图焦点 |
| 设置 | `settings=account\|workspace\|models\|operations`、`settingsProject=true`、`settingsFocus=voice` | 打开全局设置抽屉；项目模型仅在 `settings=models` 下由 `settingsProject=true` 进入，`settingsFocus=voice` 只在项目模型范围读取 |
| 当前对象 | `sceneId`、`shotId`、`episodeId`、`sessionId`、`clipId`、`artifactId`、`kind`、`from`、`stage`、`reviewKind`、`repairRequestId`、`repairStepId` | 深链到场景、镜头、剪辑会话、候选或修复对象；保持当前选择与可恢复工作位置 |

## 3. 导航表

### 3.1 全局导航（事实）

`frontend/src/components/workstation/WorkstationShell.tsx`：

| 条目 | 形式 | 目的地/作用 |
|---|---|---|
| 项目大厅 | 链接 | `/`；项目上下文之外始终可达 |
| 文化知识库 | 链接 | `/knowledge`；在项目内携带 `project` 上下文 |
| 设置 | 按钮 | 打开全局设置抽屉，不离开当前项目或知识库上下文 |

### 3.2 项目工具（事实）

`frontend/src/features/director/ProjectWorkbench.tsx` 的 `tools` 是项目工具名称与顺序的唯一来源：

| 顺序 | `tool` | 显示名称 | 职责 |
|---|---|---|---|
| 1 | `script` | 剧本精修 | 故事、剧本、分集/场镜与提案 |
| 2 | `materials` | 项目资料 | 项目资料库：上传、解析、证据片段、使用许可；公共资产以机构素材条目在资料/知识库中展示 |
| 3 | `assets` | 素材 | 项目素材、素材版本与素材制作 |
| 4 | `review` | 审片 | 审片证据、审片结论与正式采用 |
| 5 | `editing` | 字幕与剪辑 | 时间线、保存、导出与交付 |
| 6 | `production` | 制作进度 | 生产监视、执行记录、批量补齐、场景/分镜工具 |

未打开工具时，项目根页面显示项目导演对话与作品预览/镜头时间轴。项目工具入口不重复“项目概览”
或“故事内容”等旧条目；素材分类是“素材”工具内的筛选，不再作为并列导航项。

### 3.3 设置分类（事实）

`frontend/src/features/settings/SettingsDrawerContent.tsx` 的 `sections` 是设置分类的唯一来源：

| 分类 | 显示名称 | 内容 |
|---|---|---|
| `account` | 账号 | 当前账号、退出登录 |
| `workspace` | 工作空间 | 工作空间管理 |
| `models` | 模型 | 工作空间连接；有当前项目时可在“工作空间连接 / 当前项目模型”之间切换 |
| `operations` | 系统运维 | 运维与诊断入口 |

### 3.4 导航规则

| # | 规则 |
|---|---|
| N1 | 全局顶栏只保留“项目大厅、文化知识库”两个链接和“设置”按钮；项目内功能不提升为全局导航。 |
| N2 | 项目工具只从 `ProjectWorkbench` 的 `tools` 表生成，名称、顺序和目的地在同一处维护；不新增重复入口。 |
| N3 | 项目工具抽屉保持非模态，不遮断同一项目导演对话；切换工具保留当前项目、对象和未发送草稿。 |
| N4 | 项目根页面是唯一项目工作台；不新增与工具抽屉并行的“项目概览”或“故事内容”第二套导航。 |
| N5 | 设置分类只从 `SettingsDrawerContent` 的 `sections` 表生成；项目模型是“模型”下的范围切换，不另设项目设置路由。 |
| N6 | 所有路由与 search 参数按第 2 节校验；新增、删除或改名页面、工具、设置分类时同批更新本文与对应测试。 |
| N7 | 关闭工具恢复触发按钮焦点；明确返回导演对话时聚焦输入区。 |
| N8 | 生产构建只注册 `/`、`/knowledge`、`/projects/$projectId` 三条路由；原型路由不进入生产。 |

## 4. 用户门位置

### 4.1 两条路径共用授权边界

Owner 决定 N13 允许用户在项目导演对话中审阅完整制作方案并一次确认明确范围，随后由同一持续目标
按计划推进生成、选用、剪辑、保存与导出。手动路径仍在用户看得见具体对象和后果的位置确认。

规则：

1. 手动路径与导演完整方案路径共用同一份授权范围、对象版本、执行身份和回执；不要求已确认的连续
   制作在每一步回到对应页面重复确认。
2. 门的按钮文案说明对象与后果；保存、正式采用、导出和付费预检分别表达，不把多个门合并成一个
   含混按钮的副作用。
3. 付费操作确认前必须展示范围与最多新增操作数，且零副作用；已提交或未知提交只按原身份核对与恢复。
4. 原始契约字段（如 `proposal_id`、`item_id`、`Typed operations`、`Provider Compiler`、
   `extraction_schema_version`）只在“技术信息”折叠区、诊断或详情中展示，不作为普通创作主文案。

### 4.2 落点表（事实）

| 门 | 语义 | 当前落点 | 约束 |
|---|---|---|---|
| **Apply** | 提案或建议进入草稿/正式事实 | 剧本与故事提案卡；导演完整方案确认卡；剪辑建议“采用所选到草稿/全部采用到草稿”；素材加入/采用弹窗 | 采用剪辑建议只写草稿，仍须显式保存；完整方案确认按 N13 覆盖列明步骤 |
| **Save** | 草稿写入新版本 | 镜头设计“保存镜头”、剪辑“保存剪辑”、研究修订、设置与素材管理 | 不把 Save 藏在弹窗或预览里；保存与导出独立 |
| **Formal** | 候选成为正式版本 | 候选托盘“设为正式”、审片面板“通过并设为正式”、素材版本“设为正式版本” | 审片结论与正式采用语义可辨；换候选不沿用其他对象的审片结论 |
| **Export** | 已保存版本形成交付物 | 字幕与剪辑内的成片导出；连续剧分集交付 | 只读取已保存且来源合规的版本；导出失败不自动重试可能已受理的请求 |
| **付费预检** | 新增 Provider Create 前的明确确认 | 镜头生成预检、批量补齐预览、素材制作、研究分析预览 | 展示范围、模型/目的地与最多新增调用数；确认前零写入 |

## 5. 界面术语

一个界面概念只使用一个中文名。领域文档和代码实体可以继续使用 Asset、AssetVersion；界面按下表。

| 概念 | 界面唯一名 | 说明 |
|---|---|---|
| Project | 项目 | 项目大厅、项目工作台 |
| ProjectFile / ProjectFileRevision | 资料 / 资料版本 | 项目资料工具 |
| ResearchResult | 研究 | 文化研究 |
| KnowledgeEntry / KnowledgeRevision | 知识 / 知识版本 | 文化知识库 |
| ScriptDocument | 剧本 | 工具名为“剧本精修” |
| Scene | 场景 | 统计写“N 个场景” |
| Shot | 镜头 | 统计写“N 个镜头”；“分镜”只作视图/结构名 |
| Asset / AssetVersion | 素材 / 素材版本 | 普通创作界面统一用“素材”；跨项目发布与引用入口保留“公共资产”，以机构素材条目在资料/知识库中展示 |
| Candidate | 候选 | 候选托盘 |
| Formal | 正式 | 设为正式、正式版本 |
| HumanReviewDecision | 审片结论 | 不使用“人工判断”指代决定或状态 |
| Repair | 修复 | 修复方案 |
| EditSession | 剪辑 | 工具名为“字幕与剪辑” |
| Export | 导出 | 与保存分离 |
| Delivery | 交付 | 成片交付 |
| Director / DirectorTurn | 导演 / 导演轮次 | 项目导演对话 |
| Provider | 供应商 | 界面不裸写 Provider |
| MasterRun | 持续目标 | 目标卡 |
| CreativeProfile | 导演手法 | 统一“导演手法”，不使用“创作手法”作为并列名称 |
| 设置分类 | 账号、工作空间、模型、系统运维 | 项目模型在“模型”下切换 |
| 项目工具 | 剧本精修、项目资料、素材、审片、字幕与剪辑、制作进度 | 与 `ProjectWorkbench.tsx` 的 `tools` 一致 |

补充规则：

1. 不使用“资产”指代项目内素材；“公共资产”只用于跨项目发布、引用与共享入口。
2. 不使用“人工判断”“待人工判断”“检查候选”“就地审查”作为审片动作或状态名；动作统一为“审片”，
   决定统一为“审片结论”。
3. 技术字段名与原始 token 不进入普通创作主文案；需要保留时放进“技术信息”折叠区。
4. 状态词和按钮文案从所属域的词表或组件常量读取，不在多个页面各写一套同义文案。

## 6. 变更规程

| 触发 | 同批必须更新 |
|---|---|
| 新增/删除路由或 search 参数 | 本文第 2 节、`routeTree.gen.ts`、`workspaceRoutes.ts`、`check-production-routes.mjs` 及相关路由测试 |
| 新增/删除/改名项目工具 | 本文第 3.2 节、`ProjectWorkbench.tsx`、对应工具页面与导航测试 |
| 新增/删除/改名设置分类 | 本文第 3.3 节、`SettingsDrawerContent.tsx` 与设置测试 |
| 移动用户门或改变按钮文案 | 本文第 4 节、对应组件、API 调用与行为测试 |
| 改变界面术语 | 本文第 5 节、组件文案、`reviewLabels.ts`/域词表与相关断言 |
| 修复一条差距 | 更新或移除本文对应差距记录，并补受影响页面测试 |

本文不建立独立字符串扫描器：路由、工具、设置和用户门的事实由真实组件与行为测试保证，
术语一致性由改动 Review 与受影响测试保证。
