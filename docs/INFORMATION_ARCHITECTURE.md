# INFORMATION_ARCHITECTURE — 信息架构权威

Status: current（入口见 [CURRENT.md](CURRENT.md)）

本文是界面**导航条目、路由归属、用户门落点、界面术语**的唯一权威。页面内的交互细节仍归
[FRONTEND_WORKBENCH](FRONTEND_WORKBENCH.md)；产品语义归 [PRODUCT](PRODUCT.md) 与
[CREATION_FLOW](CREATION_FLOW.md)；领域实体的代码锚点归 [DOMAIN_VOCABULARY](DOMAIN_VOCABULARY.md)。

本文分三类内容，**不得混写**：

- **事实**：当前代码是什么样，附 `文件:行`。代码变了，本文同批更新。
- **规则**：后续改动必须遵守的约束。违反时先改本文并取得 Owner 决定，不得先改代码。
- **差距**：事实不满足规则的地方。只记录，不当规则；记录本身不构成实现授权。

改任何导航、路由、门或文案之前，先对照本文四张表（§2 路由、§3 导航、§4 门位置、§5 术语）。
新增页面而不落表，等于没有完成改动。

## 1. 三层模型

| 层 | 定义 | 承载 |
|---|---|---|
| L1 全局 | 无项目上下文 | 项目大厅、文化知识库、设置 |
| L2 项目 | 已有 `projectId`，项目外壳 | 项目卡、组级入口、制作组 |
| L3 工作区 | 已定位到对象（场景 / 镜头 / 剪辑会话） | 画布、检查器、候选托盘、时间线 |

规则：

1. 一个 URL 只有一个页面身份。页面身份不得由查询参数决定。
2. L3 允许深链接，但必须能从 L2 一步到达，且返回目标稳定、可预期。
3. 不新增第四层。需要第四层说明对象没有归属，先补 L2 条目而不是再套一层导航。

## 2. 路由表（事实）

共 19 个地址：15 个业务页、1 个设置容器、2 个重定向、1 个仅开发期注册。
路由树见 `frontend/src/routeTree.gen.ts:24-51`。

| 地址 | 层 | 页面职责 | 涉及的用户门 |
|---|---|---|---|
| `/` | L1 | 我的项目：登录 / 首次 Owner / 建项 / 空间管理 / 项目列表 同页 | — |
| `/knowledge` | L1 | 文化知识库：分类导航 → 目录 → 版本正文 | Save（草稿）、发布 |
| `/settings` | L1 | 设置容器（无自身页面） | — |
| `/settings/` | L1 | 重定向 → `/settings/models` | — |
| `/settings/account` | L1 | 账号、实例状态、高级恢复 | — |
| `/settings/workspaces` | L1 | 重定向 → `/?panel=workspace`（无任何入口指向） | — |
| `/settings/models` | L1 | 平台模型设置：连接、凭据、Binding、目录 | Save |
| `/settings/projects/:projectId` | L1 | 项目模型默认（图片 / 视频 / 语音 / 文本） | Save |
| `/projects/:projectId` | L2 | 项目概览（项目根） | — |
| `/projects/:projectId/script` | L2 | 故事剧本：提案树、正式结构、手工导入 | **Apply** |
| `/projects/:projectId/files` | L2 | 项目资料：上传、本机解析、证据片段、使用许可 | Save（许可） |
| `/projects/:projectId/research` | L2 | 文化研究：结果、修正、历史版本、机器分析 | Save、采纳 |
| `/projects/:projectId/assets` | L2 | 素材库；`scope=public` 时渲染公共资产库 | Save、**Formal**（素材版本） |
| `/projects/:projectId/scenes` | L2 | 分镜总览：场景卡 + 镜头概览 | — |
| `/projects/:projectId/scenes/:sceneId` | L3 | 场景工作区：画布、镜头条、候选托盘、检查器 | Save、**Formal**、付费 |
| `/projects/:projectId/production` | L2 | 制作进度：跨场景监视、批量补齐 | 付费 |
| `/projects/:projectId/review` | L3 | 审片确认：批注、证据、审片结论 | **Formal** |
| `/projects/:projectId/edit` | L3 | 剪辑成片：时间线、导出、交付 | Save、**Export** |
| `/design-preview` | 开发 | 视觉体系预览，仅 `import.meta.env.DEV` 注册 | — |

规则：

1. 新增或删除页面，同批更新本表。
2. 同一路由不得靠查询参数切换成另一个页面（当前违反见 GAP-06）。
3. 仅开发期页面必须在 `import.meta.env.DEV` 注册，生产构建不得存在。

## 3. 导航表

### 3.1 事实

**L1**（`WorkstationShell.tsx:581-617`）：我的项目 · 文化知识库 · 设置（项目内改文案为「平台设置」）·
账号（进入设置域后移除，改由设置侧栏提供）。

**L2 项目**（`WorkstationShell.tsx:650-744`）：12 个固定条目 + 1 个折叠组

```
项目概览(可见字"项目") · 资料 · 研究 · 内容 · 素材 · 交付      ← 6 条
── 分组标题「项目素材」──
故事内容 · 人物形象 · 场景环境 · 图片素材 · 视频素材 · 公共资产  ← 6 条
▸ 制作工具（Disclosure，默认收起）
    分镜制作 · 审片确认 · 制作进度                              ← 3 条
```

**L2 设置**（`WorkstationShell.tsx:749-771`）：模型设置 · 账号（2 条；`/settings/projects/*` 无条目，
只能由 3 处菜单进入）。

**无导航入口、只能靠链接或 URL 到达**：`/settings/projects/:projectId`、
`/settings/workspaces`、`/projects/:id/assets?scope=public`（有 L2 条目但靠 query 区分）。

### 3.2 规则

| # | 规则 | 理由 |
|---|---|---|
| N1 | L1 至多 4 条，名称取 `GLOBAL_NAV_LABELS`（`projectNavigation.ts:3-7`） | 全局动作只有项目、知识、设置、账号 |
| N2 | 素材分类是「素材」组内的**页内分类**，不是并列导航条目 | N10 要求的「素材分类区」是分组呈现，不是 6 个入口 |
| N3 | 「制作工具」组默认展开 | 三个制作页是主线，不是可选工具 |
| N4 | 不得存在指向同一路由、且永远不高亮的条目 | 同一目的地只保留一个条目 |
| N5 | 高亮由路由匹配决定，不解析查询字符串 | 字符串包含会随额外参数失效 |
| N6 | 每个 L3 页都能一步返回其 L2 父级，返回文案稳定 | 返回目标不应随来源变化而丢失 |
| N7 | 设置侧栏必须列出全部设置页 | 有页面而无入口等于隐藏功能 |
| N8 | 生产构建不得注册仅开发期路由 | 开发工具不进产品 |

## 4. 用户门位置

### 4.1 四门与一个付费门

| 门 | 语义 | 唯一家 | 服务端端点（`/api/v1` 下） | 禁止 |
|---|---|---|---|---|
| **Apply** | 提案 → 正式事实 | 提案卡内的统一组件 | `/director/proposals/{id}/apply`、`/story/proposals/{id}/apply` | 各页各写一套「采用」 |
| **Save** | 草稿 → 新版本 | 所在工作区页头 | `PATCH /shots/{s}/design`、`/canvas`、`/edit-sessions/{s}/timeline` | 抽屉、弹窗内出现 Save |
| **Formal** | 候选 → 正式指针 | 候选托盘（审片页复用同一组件） | `/shots/{s}/formal-keyframe`、`/formal-video`、`/assets/{a}/versions/{v}/promote` | 第二处「设为正式」 |
| **Export** | 已保存版本 → 交付物 | 交付工作区页头 | `/edit-sessions/{s}/exports` + `/render`、`/final-film/render`、`/deliveries/episodes` | 剪辑页直接导出 |
| **付费授权**（第五门，不在四门词表内） | 新 Provider Create 的显式确认 | 预检抽屉 | `/shots/{s}/execution-plan` + `/executions`、`/batch-production`、`/assets/{a}/executions`、`/analyses` | 把付费动作藏进普通按钮 |

规则：

1. 一个门在一个对象类型上只有一个家；其他位置只能跳转，不能重复实现。
2. 门的按钮文案 = 动词 + 对象 + 后果（「保存镜头」「设为正式画面」「导出第 3 集成片」）。
3. 审计类动作（批注收尾、审片结论）与 Formal 是三个独立步骤，不得合并成一个按钮的副作用。
4. 付费门必须显示范围与数量，且在确认前零副作用。

### 4.2 事实：现在的落点

| 门 | 当前落点数量 | 位置 |
|---|---|---|
| Apply | 3 类 | 剧本页 4 个按钮（采用当前场 / 采用第 N 集 / 采用已选 / 全部采用）、镜头建议「应用到镜头草稿」、剪辑建议「采用到草稿」 |
| Save | 8 处 | 镜头、画布、时间线、资料许可、素材标签与设定、制作手法、模型、知识草稿 |
| Formal | 3 处 | 候选托盘「设为正式」、审片页「通过并设为正式」、素材版本「提升为正式」 |
| Export | 3 条链 | 会话导出、成片 prepare 链、分集批量交付 |
| 付费授权 | 4 处 | 镜头预检抽屉、批量补齐、素材制作、研究分析预览 |

## 5. 术语表

界面一个概念只有一个中文名。左列是代码与文档中的实体名，中列是唯一允许出现在界面上的名称。

| 概念 | 界面唯一名 | 禁止在界面使用 |
|---|---|---|
| Project | 项目 | 作品（作实体名） |
| ProjectFile / ProjectFileRevision | 资料 / 资料版本 | 文件、文档（作实体名） |
| ResearchResult | 研究 | 分析（作实体名） |
| KnowledgeEntry / KnowledgeRevision | 知识 / 知识版本 | 条目（裸用） |
| ScriptDocument | 剧本 | —（页面名可为「故事剧本」） |
| Scene | 场景 | 分镜（指场景实体时）、场 |
| Shot | 镜头 | 分镜（指镜头实体时）、镜次 |
| Asset / AssetVersion | 素材 / 素材版本 | 资产、文件 |
| Candidate | 候选 | 草稿、结果 |
| Formal | 正式 | 已采用、定稿 |
| HumanReviewDecision | 审片结论 | 人工判断、审查、检查、评审 |
| Repair | 修复 | 修补、重跑 |
| EditSession | 剪辑 | 时间线、工程（作实体名） |
| Export | 导出 | 输出、（把渲染当门名） |
| Delivery | 交付 | 成片（作实体名） |
| Director / DirectorTurn | 导演 / 导演轮次 | AI、助手、机器人 |
| Provider | 供应商 | Provider（界面文案） |
| MasterRun | 持续目标 | 主任务、大任务 |

补充规则：

1. **「分镜」= 镜头级视图**（storyboard），可作页面名（分镜总览、分镜制作），但不得指代
   Scene 或 Shot 实体本身。统计文案写「N 个场景」「N 个镜头」，不写「N 个分镜」。
2. 界面不得出现契约字段名与原始 JSON：`proposal_id`、`item_id`、`Typed operations`、
   `Provider Compiler`、`执行计划指纹`、`extraction_schema_version` 等只进「技术信息」折叠区或诊断详情。
3. 状态词从中词典取值（`frontend/src/lib/zh.ts` 与 `features/*/…Copy.ts`），不得在页面里硬写第三套。
4. 「资产」是领域文档用词，不是界面用词；界面统一「素材」。

## 6. 差距（事实 ≠ 规则）

| # | 现象 | 证据 | 违反 | 批次 |
|---|---|---|---|---|
| GAP-01 | 素材分类被做成 5 个并列导航条目（+1 个公共资产），导航 12 条里 6 条挂在同一个路由上 | `WorkstationShell.tsx:676-724` | N2 | P1 |
| GAP-02 | 「故事内容」与「内容」指向同一路由，且 `active` 恒为 false | `WorkstationShell.tsx:693-698` | N4 | P0 |
| GAP-03 | 制作工具组默认收起，三个主线页需两次点击 | `WorkstationShell.tsx:725-744` | N3 | P0 |
| GAP-04 | 项目内移除「我的项目」，只能靠品牌或项目卡回大厅 | `WorkstationShell.tsx:582-589` | N6 | P1 |
| GAP-05 | `/settings/workspaces` 是死重定向；空间管理藏在 `/?panel=workspace` 的齿轮里 | `routes/settings.tsx:37-41` | N7 | P0 |
| GAP-06 | `/assets` 承载两种页面身份，靠 `scope=public` 切换 | `routes/projects.$projectId.assets.tsx` | §2 规则 2 | P1 |
| GAP-07 | 素材子项高亮靠 `searchStr.includes("kind=")` | `WorkstationShell.tsx:677-681` | N5 | P1 |
| GAP-08 | 页面名有三套来源：导航短标签、`PROJECT_VIEW_LABELS`（8 项中 5 项无人使用）、各页页头 | `projectNavigation.ts:9-18` | §5 | P1 |
| GAP-09 | 术语混用：项目资产 / 采纳为素材 / 加入资产（同一实体）；审片确认 / 就地审查 / 检查候选 / 人工判断；原件 / 资料 / 文件；导演手法 / 创作手法；剪辑成片 / 交付 | `AssetCardsPanel.tsx:162`、`AssetProductionPanel.tsx:275`、`ShotCandidateTray.tsx:306`、`ReviewWorkspace.tsx:266`、`ShotCandidateTray.tsx:277`、`ShotProductionActions.tsx:990`、`ProjectFilesPanel.tsx:253`、`CreativeCapabilitiesPanel.tsx:138`、`ShotInspector.tsx:329` | §5 | P0（词表）/ P1（改文案） |
| GAP-10 | Formal 三处落点、Export 三条链、付费门四处落点 | §4.2 | §4 规则 1 | P2 |
| GAP-11 | 契约字段直接进创作界面（`Provider Compiler`、`proposal_id`、`Typed operations`） | `ShotPreflightDrawer.tsx`、`EditingWorkspace.tsx` | §5 规则 2 | P2 |
| GAP-12 | 项目模型设置页有路由、无侧栏条目，只能从 3 处菜单进入 | `WorkstationShell.tsx:749-771` | N7 | P1 |
| GAP-13 | `/settings/projects/*` 被计入「模型设置」高亮，返回文案因此显示「返回模型设置」 | `WorkstationShell.tsx:756-758`、`411-431` | N6 | P2 |

批次含义：**P0** 删重复与死路（不改结构）；**P1** 收敛条目与命名（改导航与文案）；
**P2** 收敛门的落点（改组件边界）；P3 级结构调整（创作带、production 拆分）见 §7 待决。

## 7. 待 Owner 决定

以下事项改变产品入口本身，本文只记录冲突与选项，不代替决定。

| # | 待决 | 现状冲突 |
|---|---|---|
| D-01 | L2 最终条目集合：6 组（项目 / 资料 / 研究 / 内容 / 素材 / 交付）+ 制作组，还是保留 10 条固定入口 | N10 的「分组呈现」与 FRONTEND_WORKBENCH 的「左侧固定业务入口」10 项描述不一致 |
| D-02 | 项目首页叫什么、在哪个路由 | `DOMAIN_VOCABULARY.md:59` 写「项目总览 = `/projects/:id/production`」；FRONTEND_WORKBENCH 写「项目概览归项目根路由」。代码是后者 |
| D-03 | 「素材」还是「资产」作界面词 | 领域文档用「资产」，产品与实现用「素材」；本文按「素材」写，需 Owner 确认后同步 DOMAIN_VOCABULARY §界面入口 |
| D-04 | `/production` 是否拆分只读监视与付费批量入口 | 该页自称跨场景只读总览，却持有付费批量动作 |

## 8. 变更规程

| 触发 | 同批必须更新 |
|---|---|
| 新增 / 删除页面或改路由 | §2 表、`routeTree.gen.ts`、深链参数说明、FRONTEND_WORKBENCH 对应段落 |
| 新增 / 删除 / 改名导航条目 | §3 表、`WorkstationShell.tsx`、`projectNavigation.ts` |
| 新增 / 移动用户门 | §4 表、后端端点、前端组件、对应测试 |
| 改界面术语 | §5 表、`zh.ts` / `*Copy.ts`、相关页面文案与测试断言 |
| 消除一条差距 | §6 表（状态改为已消除或删除）、对应页面测试 |

本文不建立独立检查器：路由与导航的事实由 `routeTree.gen.ts` 和页面测试保证，
门的语义由后端测试保证。本文的正确性靠每次改动的 Review，而不是字符串扫描。
