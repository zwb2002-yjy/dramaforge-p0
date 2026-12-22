---
name: frontend-skeleton
description: Navigate DramaForge's existing frontend standards when adding workbench pages, unifying UI, or refactoring component and state boundaries. Use for 前端骨架、统一 UI、组件复用 and layout work in this repository; ordinary copy edits do not require a frontend audit.
---

# 工作台开发

从 [AGENTS](../../../AGENTS.md) 与[架构](../../../docs/CANONICAL_ARCHITECTURE.md) 核对制作与资料边界。复用 frontend/src/components/ui 的键盘、焦点、对话框和主题组件。服务端事实由 Query 缓存，草稿、选择和抽屉状态归对应交互管理。变更以正常入口、窄屏、键盘与业务流验证，命令见 [README](../../../README.md)。

## 项目工作台契约

- **对话与工具并行。** 项目工具抽屉是非模态的（`Drawer modal={false}`，无遮罩、不捕获焦点），左侧对话轨在工具打开时仍可操作。宽度边界实测：≥1024px 输入框与发送键可点，≤910px 布局上下堆叠、对话轨被抽屉覆盖，此时约定「先关工具再对话」。工具抽屉打开时右栏（放映台 / 分镜墙）不挂载，同一视口内 `cinematic-canvas`、`shot-strip` 只允许一份。
- **未保存草稿必须真的挡住操作。** 场景工作台把 `unsavedShot` 发布到 shell，工作台并入讨论主体，`shotScope.dirty` 取真实值；发送与「采纳」据此禁用。采纳提案后要失效当前场景工作区，让并发编辑以 `shot-design-conflict` 明示并保留草稿。
- **Escape 只关一个面。** antd 自身的 Escape 处理关闭（`keyboard={false}`），由文档级监听做唯一 owner：打开中的抽屉按 DOM 序取最后一个，其根由标题内的标记识别；`Dialog`（antd Modal）在 window 捕获阶段认领自己的 Escape；时间线拖拽/裁剪手势在捕获阶段消费 Escape 并 `stopPropagation`，不连带关抽屉。
- **URL 是唯一选择来源。** 项目页 query 经 `readProjectSearch` 白名单校验（`tool` `focus` `from` `settings` 及 `sceneId` `shotId` `episodeId` `sessionId` `clipId` `artifactId` 等目标键）。`artifactId` 进 URL 时候选托盘要显示为选中，但只回填一次，用户点别的候选不得被拉回。
- **testid 规则。** 不得用 `nth()`、位置索引或中文文案兜底；对已删除 id 断言「不存在/计数为 0」是恒真断言，必须删除或换成现行 id；同一 testid 在一个视口内不得出现两个可见元素。
