# 前端工作台（DESIGN AUTHORITY：当前实现）

本文件描述 DramaForge 前端当前的信息架构与可测试契约。由 [CURRENT.md](CURRENT.md) 索引；
与代码冲突时以代码、自动化测试和实际运行结果为准，并在同一批改动里修正本文件。

## 1. 路由目录

路由唯一目录是 `frontend/src/routes`（6 个文件）：

| 文件 | 职责 |
| --- | --- |
| `__root.tsx` | 根布局与全局导航 |
| `index.tsx` | 全局页面（项目列表、设置入口等） |
| `projects.$projectId.tsx` | 项目页外壳：`validateSearch: readProjectSearch` 后渲染 `ProjectWorkbench` |
| `knowledge.tsx` | 文化知识库 |
| `pages.ts` | 页面懒加载表（V2 性能基础），按工具延迟加载工作区组件 |
| `project-entry.css` | 项目入口样式 |

没有第二套页面目录，也没有可再启用的旧工作区路由。

## 2. 项目工作台结构

外壳：`frontend/src/features/director/ProjectWorkbench.tsx`

```text
section[data-testid=project-workspace][data-layout=initial|expanded][aria-label=项目工作台]
├── nav[aria-label=项目工具]           每个按钮带 data-project-tool=<tool> 与 aria-pressed
├── div.project-studio-grid
│   ├── div.project-studio-conversation
│   │   ├── 起始模板（仅在 !expanded 时渲染）
│   │   └── aside#project-chat-rail[data-testid=creative-direction][aria-label=项目导演对话]
│   └── div.project-studio-right       仅在 expanded 时渲染（放映台 / 分镜墙）
```

- `data-layout="expanded"` 的条件：`planReady` 或已存在 scenes / shots / story 数据。
- **互斥挂载**：工具抽屉打开时（`tool` 非空且无 `settings`），`project-studio-right` 不挂载；
  同一视口内 `cinematic-canvas`、`shot-strip` 只允许一份。抽屉关闭后右栏恢复。

## 2.1 对话与工具并行（当前交互模型）

- 项目工具抽屉是**非模态**的（`Drawer modal={false}`，无遮罩、不捕获焦点）：抽屉覆盖右侧工作区，
  左侧对话轨仍然可点。创作者可以改一版镜头、顺手问导演、再回来保存。
- **并行的宽度边界（实测）**：对话轨作为左列时（≥1024px）输入框与发送键都可点，实测 1440 / 1024 通过；
  910 及更窄时布局转为上下堆叠，对话轨变成整宽并被抽屉覆盖，输入框不可点——窄屏的约定是
  「先关工具再对话」，不要在这一档写"边看工具边发消息"的用例。测法：在 `?tool=production` 下
  `getByRole("textbox", { name: "给导演的想法" }).click()` 能否成功。
- 未保存草稿的保护因此必须真实生效：场景工作台把 `unsavedShot` 发布到 shell，工作台把它并入讨论主体；
  `shotScope.dirty` 随之变真，于是「发送」被禁用、提案「采纳」被拒，本地草稿保留。
- 采纳提案后工作台会刷新镜头列表、放映台与**当前场景工作区**；场景里的编辑若与服务器新版本冲突，
  由 `shot-design-conflict` 明示并保留草稿，不静默覆盖。
- 模态表面内的导演动作：`ProjectDirectorAction` 在 `StudioModalSurfaceContext` 为真时**就地渲染**，
  不 portal 到对话轨；没有动作宿主时同样就地渲染。
- Escape 归属：时间线拖拽 / 裁剪手势进行中时由手势消费（捕获阶段 + `stopPropagation`），
  不会连带关闭工具抽屉；无手势时 Escape 关闭抽屉并把焦点还给工具触发器。
- 连接恢复条 `.df-production-stream-status` 层级高于抽屉，但其容器 `pointer-events:none`，
  只有「重新连接」按钮可点，避免横幅吞掉被覆盖区域的点击。

## 2.2 讨论 scope 与媒体的绑定

- 镜头级：`subject.label` 形如 `第<N>镜 · <场景名>`，媒体只允许该镜头的产物
  （`scopedShot && media.shotId !== scopedShot` 时丢弃）。
- 集级：URL 带 `sessionId` 时，工作台读取该剪辑会话的 `episode_id`，标签为 `第 N 集 · <集名>`，
  `context.episode_id` 指向该集，`selected_refs` 为空。
- 项目级：标签为「项目」，可以引用当前正在预览的产物（审片播放器、候选托盘），
  便于「边看边说」而不误绑镜头。
- `artifactId` 进 URL 时，候选托盘必须把对应候选显示为选中（`data-selected="true"`、`aria-pressed`），
  刷新后仍然成立。

## 2.3 候选面

候选只有一套渲染：`ShotCandidateTray`（`shot-candidate-tray` / `shot-candidate-list` / `shot-candidate-<id>`）。
已删除的 `StudioOverview` 概览条不再存在，`生成结果`、`预览第 N 个` 这类标识不得在使用例或文档中复用。
- 项目导演对话是**常驻右/左栏轨道**，没有独立展开按钮；旧 `#studio-chat-toggle` 已删除。
- 工具枚举（`tools` 常量）：
  `script` 剧本精修 · `materials` 项目资料 · `assets` 素材 · `review` 审片 ·
  `editing` 字幕与剪辑 · `production` 制作进度。

## 3. URL 契约（唯一实现：`frontend/src/lib/workspaceRoutes.ts`）

项目页 query 由 `readProjectSearch` 白名单校验，非法值不写入 search：

| 键 | 取值 |
| --- | --- |
| `tool` | `script` `materials` `assets` `review` `editing` `production` |
| `focus` | `director` `prompts` `generate` `candidates` `structure` `storyboard` |
| `from` | `overview` `production` `scenes` `scene` `review` |
| `settings` | `account` `workspace` `models` `operations` |
| `settingsProject` | `true`（仅 `settings=models` 时保留） |
| `settingsFocus` | `voice` |
| 目标定位 | `sceneId` `shotId` `episodeId` `sessionId` `clipId` `artifactId` `kind` `stage` `reviewKind` `repairRequestId` `repairStepId` |

- 目标类参数保留显式传入值（含空串），避免"非法 review 目标静默选中正式产物"。
- 工作区视图词表在 `frontend/src/hooks/useProjectWorkspaceState.ts`：
  `files` `script` `assets` `scenes` `production` `review` `edit`，只用于 `last_view` 恢复，
  **不得与 `tool` 枚举混用**。

## 4. 可测试契约（`data-testid`）

E2E 只允许通过下表与可访问名（role / aria-label）驱动界面。改名必须同批更新用例与本表。

| testid | 所在面 |
| --- | --- |
| `project-workspace` | 项目工作台外壳（`data-layout`、`aria-label=项目工作台`） |
| `creative-direction` | 项目导演对话轨道（`aside#project-chat-rail`） |
| `scene-workspace` | 场景工作台 |
| `scene-stage` | 场景舞台 |
| `cinematic-canvas` | 电影画布 |
| `shot-strip` | 镜头条 |
| `shot-strip-card-<shotId>` | 镜头条卡片 |
| `shot-inspector` | 镜头检查器 |
| `scene-edit-entry` | 进入剪辑的入口 |
| `save-edit-timeline` | 剪辑时间线保存 |
| `production-monitor` | 制作监视器 |
| `director-current-turn` | 导演当前轮次状态 |
| `shot-director-suggestion-panel` | 镜头导演建议面板 |
| `request-shot-director-suggestion` | 请求镜头导演建议的按钮 |

规则：

1. 不得用 `nth()`、位置索引或中文文案兜底掩盖 testid 缺失；缺 id 就先补契约。
2. 对**已删除** id 断言"不存在/计数为 0"是恒真断言，必须删除或换成现行 id
   （例：`project-evidence-inspector` 已无实现）。
3. 同一 testid 在一个视口内不得出现两个可见元素；出现即视为重复渲染缺陷。

## 5. 已知残留（待清理）

`frontend/src/lib/projectNavigation.ts` 的 `focusProjectDirector()` /
`focusProjectDirectorAfterOpen()` 仍查找已删除的 `#studio-chat-toggle`。该分支恒不命中，
应在下一次前端改动中删除；不得据此恢复旧控件。

## 6. E2E 运行契约

`frontend/playwright.config.ts`：`workers: 1`、`fullyParallel: false`、单例 `timeout: 30_000`、
CI 下 `retries: 1`、`globalTimeout: 1_800_000`（`P0_REAL_UI=1` 时 2_800_000）。

收集规模：`chromium` 201 例、`chromium-resource` 3 例，共 204 例。实测 `chromium` 全量在
1 worker 下约 15–16 分钟完成，未触发 1800 秒全局上限；此前"跑不完"是失败用例重试把预算吃掉的
结果，不是用例规模问题。因此当前不需要分片；若将来用时接近上限，按文件分片并保持用例、阈值与
断言不变。
