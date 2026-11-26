# DramaForge 前端骨架

产品依据：[当前文档入口](../../docs/CURRENT.md)。以下约定为全产品 UI 更新后的视觉基线；业务边界与工作台状态规则不变。

机构版D6首版交互原型：[institution.html](prototypes/institution.html)。依据Owner N08/N10三栏与参考图，
使用合成数据和本地已安装的React/AntD，刷新重置；不调用业务API或模型，不代表产品能力已实现。
本次运行预览为 `http://127.0.0.1:4179/design/prototypes/institution.html`（临时静态服务运行期间有效）。
设计合同仍唯一维护在FRONTEND_WORKBENCH，阶段结论见implementation/EXECUTION_STATUS。
Owner提供的[首版交互参考图](prototypes/owner-reference.png)为原样复制的设计输入，非运行截图或生成成果。

本文维护视觉值与原语使用约束；工作台结构、状态归属、模块边界与用户门
统一见 [前端工作台权威](../../docs/FRONTEND_WORKBENCH.md)，不在此另立一套实施计划。

## 1. 设计风格（已定值）

机构项目页采用参考图的三栏结构与深色青绿表面，清楚区分当前作品、对话和项目资料。共享控件的文字层级、圆角和反馈由下列 Token 控制。
每个区域一个主操作，结构容器通过留白而非重复描边分层。全局画布为纯色，只有素材占位封面可使用 Token 定义的低对比渐变；真实媒体不加滤镜、色偏或装饰覆盖。
机构版Owner N08明确采用左侧项目/资产导航、中央作品、右侧持续Director聊天。
右侧对话与中央结果使用同一候选身份，不创建另一套正式内容；具体信息架构见FRONTEND_WORKBENCH机构版D6合同。
建项先展示项目名、作品类型、创作目标与受众，其余规格收进可选折叠区。故事页以已保存内容、讨论和候选提案为主，手工剧本与结构化导入通过折叠区进入。项目概览是工作区根页，制作进度从制作工具进入。空视图按当前已有内容显示状态和下一步入口。

### 1.1 强调色分工（强制）

| Token                                 | 用途                                       |
| ------------------------------------- | ------------------------------------------ |
| --df-verdigris                        | 主操作、active、progress（青色）           |
| --df-brass                            | 注意、导演介入、人工确认、proposal（暖金） |
| --df-success/warning/danger/info 系列 | 成功、警告、失败、信息状态                 |

保留既有 verdigris / brass Token 名作为兼容语义接口，不再表示字面色相。主要按钮使用实色填充与逆色文字；导航选中使用柔和 tint；成功、警告和危险不复用品牌色。

## 2. 技术方案与 UI 组件库

React 18 + TypeScript + Vite；TanStack Router 管路由，Query 管服务端状态。
基础组件唯一采用 **Ant Design 6**（依赖版本锁在 package-lock.json），通过 `UiProvider`
配置中文、暗色算法及现有品牌 / 表面 Token。`components/ui` 只负责产品语义映射与业务组合，
不再维护按钮、下拉、页签、弹窗、抽屉或折叠项的独立样式、键盘和焦点实现。

选型比较：Ant Design 的表单、选择器、表格、菜单与覆盖层可以覆盖当前全产品需求；
Mantine 同样覆盖常用控件，但此次不同时引入第二套体系；MUI 可用，当前产品不需要另引入
Material 视觉语言及 Emotion 样式层。比较依据为各库官方安装、主题与组件文档：
[Ant Design](https://ant.design/docs/react/customize-theme/)、
[Mantine](https://mantine.dev/getting-started/)、
[MUI](https://mui.com/material-ui/getting-started/installation/)。

完整 AntD 迁移任务按共享原语 → 各页面控件与表格 / 菜单 → 旧配方与自建覆盖层清理 → 受影响产品流程验证推进；此顺序不扩大普通 UI 修改的任务范围。
表单状态、Save / Formal / Export 和 Provider 授权边界不变。仅媒体元素、画布 / 时间线
热点、文件与颜色输入等具有专用浏览器语义的控件保留原生实现，并在自动检查中明确列出。
验收按 DEVELOPMENT 选择本次实际影响的检查：真实库组件采用、选择器键盘、弹窗焦点与离页草稿保护，以及相关类型、单测和浏览器回归。

## 3. 目录与模块边界

| 路径                        | 职责                                     |
| --------------------------- | ---------------------------------------- |
| src/routes/                 | 路由与页面装配                           |
| src/features/               | 业务模块                                 |
| src/components/             | 跨模块共享组件                           |
| src/lib/                    | 请求、查询键、领域标签等无 UI 逻辑       |
| src/hooks/、src/stores/     | 跨模块 hook 与 UI 状态                   |
| src/shared/api/generated.ts | OpenAPI 生成类型，不手改                 |
| design/*.css                | tokens → theme → typography → components |
| src/styles/index.css        | 共享布局，引用 Token                     |

模块不得直接引用其他模块的内部实现或样式；共享内容上提到 components、lib、hooks 或 design。
保留两个既有例外：

- SceneStoryboardWall 引用 resonance.css；scene-wall-surface.css 必须在其后导入以固定工作台圆角。样式归属迁移需要单独视觉验收。
- SceneWorkspace 装配 director、shots、production、resonance。

## 4. 组件复用规则

- 按钮、输入、卡片、徽标、页头、标签页从 src/components/ui 导入，以 Ant Design 实现；业务组合布局使用 df-* 类。
- 原语不足时封装业务组件；每个原语只保留一个实现。
- 同一 UI 结构出现超过两次时抽为组件。
- 区块标题用 `SectionHeader`；标签 / 数值摘要用 `MetadataList`；会话、成片与生产历史
  用 `RecordList / RecordItem`。这些展示组件沿用既有表面、字级和间距，不在业务 CSS
  复制原语配方。次要技术信息用 `Disclosure`（记录行内使用 `compact`）。
- 正常界面优先短标题、状态、摘要及动作；文件大小 / 时长使用可读格式。
- 制作进度的内容导航使用 `Tabs type="line"` 及库的 `items / activeKey` API；方向键、Home / End
  定位，Enter / Space 激活，页签与面板关系由库维护。本地互斥筛选使用 `SegmentedControl`
  （Ant Design Segmented），方向键改变选择；长选项使用 Ant Design Select 弹层。
  顶栏标签与控件用 `Field layout="inline"`（Form.Item）对齐，视觉统一由库主题管理。
  场景进度在执行详情之前，执行与资源信息复用紧凑 `Disclosure`，不叠加外边距与容器间距。
  总览场景表的正文采用 15px 语义字号，表头、常用状态及辅助信息至少 14px；
  12px 仅留给技术标识等低频信息，不用浏览器缩放补偿页面字号。
  重复的行为说明不常驻，必要操作提示按需展开；错误、未保存保护及用户决策限制保留。
- 已登录首页采用三栏工作台布局。左侧管理工作空间和创建项目，中央的预览及生成结果区后接独立筛选、搜索与单列项目记录，右侧引导进入项目内的创意助手。
  空项目空间的示例预览单独标明示例；作品与候选在真实项目内展示。项目记录优先显示可读项目名，封面、时间和进度据真实数据展示。
  项目记录使用共享 Card / Button / RecordList，首页布局只在 `project-library.css` 维护。
  全局窄导航显示短名「项目」，可访问名称、tooltip 与入口仍为「我的项目」，避免文字挤断。

## 5. 样式系统

[tokens.css](tokens.css) 是颜色、字体、间距、圆角、阴影、时长和层级的唯一来源。
新代码使用 --df-*，不硬编码；旧兼容别名仅供已有样式使用。
媒体底板使用 --df-surface-screen，须暗于其他表面层级。

领域枚举、状态和错误码展示统一走 src/lib/zh.ts 或 *Labels.ts，不改变 API 原始值。
既有普通中文 JSX 文案暂不要求迁移。

### 5.1 Radius：按控件类型固定

| 类型     | Token                    | 值     | 适用                                     |
| -------- | ------------------------ | ------ | ---------------------------------------- |
| 控件     | --df-radius-control      | 6px    | 按钮、输入、下拉、标签页、可选行、覆盖层 |
| 容器     | --df-radius-container    | 10px   | 面板、卡片、表格、抽屉、舞台帧           |
| 顶层面板 | --df-radius-container-lg | 12px   | 顶层工作台外壳                           |
| 圆片     | --df-radius-chip         | 9999px | 徽标、状态芯片、头像                     |

新代码用语义名，不用旧 sm/md/lg/xl 别名、圆角字面量或单侧取整写法。

### 5.2 Shadow：三档 elevation

| 档位    | Token                            | 用途                     |
| ------- | -------------------------------- | ------------------------ |
| flat    | --df-shadow-flat                 | 结构容器、取消阴影       |
| raised  | --df-surface-tier-raised-shadow  | 面板、卡片、可选对象     |
| overlay | --df-surface-tier-overlay-shadow | 抽屉、浮层、模态、告警层 |

使用对应 --df-surface-tier-{flat,raised,overlay}-{bg,border,shadow} 配方。
投影与 hover 光影数值集中在 Token；导航不再使用 inset 强调条，键盘焦点保留清晰轮廓。

### 5.3 Typography：12 / 13 / 14 / 15 主刻度

正文及标签使用 meta/caption/body/body-lg 语义 Token，分别对应 12/13/14/15px，用于技术 ID/时间戳/kicker、次级提示、默认正文与控件、强调正文。
标题和展示文字可使用 --df-text-lg/xl/2xl/3xl 或 clamp()；禁止刻度外的零散 rem 值。

### 5.4 桌面窗口与既有断点：640 / 800 / 900 / 1100

| 断点   | 行为                                             |
| ------ | ------------------------------------------------ |
| 640px  | 移动单列、控件满宽、抽屉化                       |
| 800px  | 项目左侧导航切换为抽屉                           |
| 900px  | 主区与侧栏堆叠                                   |
| 1100px | 设置左栏切换为抽屉，检查器及右侧面板折叠为覆盖层 |

当前骨架收口经 Owner 确认仅考虑桌面端；上表保留既有兼容行为，不代表本轮
需要实现或验收移动布局。桌面窄窗口优先折叠辅助面板，保护画布和主要操作。
分镜画布与检查器并排时，检查器以 `--df-inspector-w` 为上限，最多占可用分镜宽度的 44%，
给中央画面留出较大的独立列。窄窗口仍沿用分镜的单列布局。
桌面适配优先复用现有断点，额外断点须说明原因；不主动重做移动端样式。

### 5.5 Resonance：独立表现世界（受控例外）

Owner 允许共鸣世界更亮、更暖及发光，例外仅限 .rs-stage 子树。
保留 resonance.css 的局部调色板，不向其他区域复制；绑定到现行 --df-* 属视觉重设计，需独立任务与视觉验收。

## 6. 面层级：容器减层，交互对象分级

纯结构内层容器用间距和表面色差分层，不叠加边框、圆角或背景。
可点击、可选中对象保留边界，按 flat / raised / overlay 分档。

## 7. 新代码验收项

按 §1–6 核对颜色、原语、Token、圆角、阴影、字号、断点、面层级、模块边界、复用和领域文案。
验证范围统一按 [DEVELOPMENT](../../docs/DEVELOPMENT.md) 的实际影响选择：不因修改前端文件
就运行全部测试或 API 检查。`build` 已包含 typecheck，不重复执行；只有 API 合同变化才补对应契约验证。

## 8. 自动化边界

原语采用和样式所有权由 `ui:check` 检查；硬编码与字号刻度由评审检查。全产品视觉回归检查共享配方、布局、焦点及减少动态偏好。

## 原语使用入口

- 基础控件只从 `src/components/ui` 导入：`Button`、`Input`、`Select`、`Textarea`、
  `Checkbox`、`Field`、`PageHeader`、`Card`、`Tabs`、`SegmentedControl`、`Badge`、`Disclosure`。
- `Field` 组合 Form.Item 与单个库控件，自动关联标签；Checkbox / Radio 使用库自身的标签。
- 布局选择器不得再依赖旧 `df-btn / df-input / df-field / df-tabs` 或原生 details / summary；
  控件尺寸、全宽与折叠外观优先使用 Ant Design API。媒体热点用业务布局类定义比例和尺寸，
  Card 内的播放器用自身类定位，避免库增加包装层后失效。
  回归检查字段字级、按钮高度、图片实际面积和比例、操作区边界与容器利用率。
- 多字段录入优先使用 Ant Design Form 的字段存储和校验；排列复用 Row/Col、Flex。
  剪辑检查器沿用同一纵向标签布局，字幕占完整行，不用局部原生 label 配方缩小字号。
  Dialog 先关闭，再由 `afterClose` 清理数据或卸载；焦点进入、约束与归还交给库。
  `Fieldset` 同时禁用原生表单字段和库控件，提交期间的锁定不得只依赖原生 fieldset。
- `Select.onChange` 接收值，页面不得继续读取伪造的 DOM 事件；原有声明式 option 只转为库的选项数据。
- 控件、弹层、表格和菜单的配方来自 Ant Design，主题只在 UiProvider 将设计 Token 映射为库 Token。
  不复制库的内部 CSS 或键盘 / 焦点实现。Card 等业务组合的内容编排继续归属领域布局文件。
- `ui:check` 扫描整个前端的 TSX；原生例外仅为专业时间线热点、脚本文件输入、媒体播放位置
  及 Select 的不可交互表单序列化字段。禁止重新写普通 select / details / dialog / table。

## 专业创作工作台的补充规则

颜色、圆角、面层级与基础控件复用统一见前文；控件高度使用对应 40px Token。
边框使用透明中性色，不使用实线蓝灰色。

- 资产：素材类型封面（不是伪造的媒体预览）、可读名称、标签和状态；版本与编辑操作按需展开，保留显式保存与确认。
  验证范围与证据生命周期遵循 DEVELOPMENT；mock 回归不能作为真实生成验收，付费执行仍须当前任务的 Owner 授权。

### 下拉菜单与覆盖层

下拉弹层、菜单、Modal 与 Drawer 使用 Ant Design 的完整实现。暗色浮层和文字由同一主题生成；
对受影响交互核对实际弹层对比度、方向键 / Escape、禁用选项、焦点恢复与明确提交，不再注入原生 select
测试另一套皮肤。预览模式切换销毁旧播放器；编辑 / 实验等表单面板保持挂载以保留草稿。

## 创作入口与检查器

首页三步引导、模型设置、分镜检查器与批量补齐遵循同一套「克制、不廉价」的约束：

- 每个区域只有一个实色主按钮；其余使用默认或 ghost，批量入口与项目卡片动作也不例外。
- 层级靠 12 / 13 / 14 / 15 字号与字重、留白和细分隔线表达；检查器内的次级区块是一列
  带分隔线的折叠项，不叠卡片。
- 状态用 `.df-status`（小圆点 + 短词：已就绪 / 待验证 / 不可用），不用整行彩色横幅；
  解释性长段落改为 tooltip 或一行灰字。
- 数字使用 `.df-num`（tabular-nums），如「补齐画面 · 12」「候选 3」。
- 模态统一使用 `Dialog` 原语（焦点约束、Escape、恢复焦点、150–200ms 淡入）；动效
  尊重 reduced-motion。
- 加载时以 skeleton 占位，不让布局跳动；空状态是一行字加一个动作，不放插画。
- 新增尺寸进入 `tokens.css`（如 `--df-control-height-lg`、`--df-chip-height`、
  `--df-dialog-width`），页面样式不写字面量尺寸。
