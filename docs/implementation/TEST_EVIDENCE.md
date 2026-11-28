# 当前候选验证证据

这里只保留现用实例、当前候选和未解决阻断所需的证据。已替代设计的审查记录、旧阶段计划与历史验证流水仅从 Git 历史追溯；不把它们当作当前执行指令。源文件及临时原件遵循 DEVELOPMENT 的生命周期。

## 当前实际证据

| ID | 检查/输入 | 实测结果 | 能证明/不能证明 |
|---|---|---|---|
| EV264 | `ff5aa7df0b39f54567be202c0d9dbc9c2f3e4c11` 草稿守卫、工作台导演与真实工具链 | 3bf 原版在暂停退场动画时 2/2 复现关闭决议未完成。修正后返回编辑保留草稿与焦点，明确放弃只清当前镜头恢复项，其他镜头不变、零隐式保存。4/4 Chromium、19/19 单测和前端静态检查通过。独立同源发行前端在 Windows Edge 通过真实认证 API、Dispatcher、常驻 Director Worker、LangGraph 与 PostgreSQL，进行了同一会话三轮沟通。只有模型传输用内网确定性替身。首轮 shot_get、assets_list 读取现场随机镜头和素材事实；次轮携带首轮答复，shot_get 后 shot_prompt_propose 创建待采用项；采用前零业务写，浏览器采用一次后目标版本 2→3。刷新后第三轮 shot_get 回答已采用的版本 3，零新提案。共 5 条工具回执，其他镜头及正式素材选择不变，NodeRun、ProviderOperation、Artifact 均无新增，隔离资源回收 0。该回执验证软件协作链与权限，不签收真实模型推理质量。 | `tmp/unsaved-guard-3bf5e0c7/{blocked-motion-baseline.log,quality-targeted-r4.log}`、`tmp/final-agent-acceptance/{agent-browser-evidence.json,runtime-containers-removed.json}`。 |
| EV265 | `ff5aa7df` 最终候选正式未筛选 Full | 草稿守卫定向通过并取得同一提交三轮导演联合回执后，独占启动一次原 Full。后端 2923/2923、PG 320/320（含迁移 0140）、前端 755/755、浏览器 238/238、机构真实容器旅程 8/8 均通过。媒体流、鉴权网关和隔离 LiteLLM 门通过。原 1→30→100 镜资源组 p95 分别为 20.3／120.9／144.5 ms，没有增加独立采样或修改门槛。Full 完成和回收退出 0。3bf 的失败保留 EV263。当前候选与 3bf 的整个 backend 树相同；9dcb→当前候选的长期媒体、长资料与权限实证仅在未变代码边界内承接，旧证据保留其原 SHA。 | `tmp/v1-ff5aa7df/{revision.txt,full.log,full.exit,candidate-equivalence.json}`、`tmp/final-agent-acceptance/agent-browser-evidence.json`。 |
| EV266 | `ff5aa7df` 同候选正式制品与独立工作台交付 | 正式后端实际安装 dnspython 2.9.2，正式前端及后端绑定同一源码提交。干净交付副本仅含校验清单及其 19 个发行文件；images.tar.gz 为 1,285,956,013 字节，SHA-256 为 `01776766b2436549cfde67a1638d2b2c7cefea269e9a551e18ccb83fc24d204d`。正式包在隔离 Windows／WSL2 离线安装、Edge 认证／注销、同版重启、冷备及空目标恢复通过；停 9 个写者、还原 3 个数据库成员和 3 桶 6 对象，旧会话 401、新会话 200、恢复态写入 409，未知操作身份保留。试验资源清理通过。另从相同制品在 D:/DramaForge-Independent-0.1.0 新装单独持久工作台：12 个服务健康，3 个初始化进程退出 0；8 个应用角色的镜像身份匹配，只有前端发布回环 8080。首页、健康、网关均 200，普通 Edge 与内置浏览器可见「创建管理员账号」。首次启动外层包装器的空环境变量覆盖配置，Compose 建栈前被拒；修复包装器后使用同一制品和本次配置成功。未操作旧台或真实模型。 | `tmp/offline-release-ff5aa7df/{verified-isolated-summary.json,independent-live-install.json,independent-live-browser.json}`、`tmp/v1-ff5aa7df/{full.log,full.exit,candidate-equivalence.json}`。 |
| EV267 | `b9152711` 机构版参考图与 8080 界面验收 | 按 N10 原图核对项目库、项目内预览与候选、导演对话和知识阅读。1440 宽隔离样本的预览起点为 22.25%，宽 46.5%，另核对 919 宽项目库和 390 宽知识导航。实际 8080 内置浏览器两个入口加载 `index-2EKMnT_8.js`，有登录态的空项目库显示可播放示例，知识默认阅读态有三栏、零文本编辑框。8080 只替换 frontend，镜像 `sha256:432dacb566712bbebed2976a23a67670a690e916f4f0ef63916568c0145c1b8d`，其余容器身份、启动时间与数据卷核对一致。样本项目中的候选和正文仅用于隔离验证。 | `tmp/ui-reference-check/live-layout.json`、`tmp/ui-reference-check/visual-audit/compact-final/{geometry.json,image-manifest.json}`、`D:/DramaForge-Independent-0.1.0-ui/b9152711e8571c5a3132499ff21378236be1f4a9/verification.json`。 |
| EV268 | `4a9a55a3` 8080 最终界面 | 候选修正新建入口的表单外框、审片抽帧状态的可访问性。格式、lint、类型检查、生产构建与正式路由检查通过。在 `b9152711` 的 239 项普通 Chromium 中，236 项一次通过。3 个失败涉及旧画布色、表单外框和标题，修后关联组分别 3/3、2/2，账号／建项浏览器另 3/3 通过。`b9152711` 首次单测 753/755；过期账号的 Router 装配和审片断言已修，均在后继整组通过。`e266fb15` 单测 750/755，4 项超时、1 项未及时找到音频预览按钮；最终候选单独运行这 3 个受影响文件，原时限 49/49 通过。建项单测 6/6 通过。内置浏览器刷新原项目库和知识库均加载新入口 `index-BSnUsc2g.js`；实测窄屏无横向溢出。最终前端镜像 `sha256:34d237b93ea2d95b78a1bcea100db6fe5d3cef3b8dae639942f0a9b494724026`，API 仍为 `ff5aa7df`、迁移 0140。此项为本机界面验收，整包 Full 仍归 EV265。 | `tmp/ui-reference-check/final-b9152711/{integrated.log,chromium/chromium.log}`、`tmp/ui-reference-check/final-e266fb15/unit.log`、`tmp/ui-reference-check/final-4a9a55a3/{affected-unit.log,static.log,live.json}`、`tmp/ui-reference-check/{studio-token-final/chromium.log,ui-unification-final/.last-run.json,entry-card-regression/.last-run.json}`、`D:/DramaForge-Independent-0.1.0-ui/4a9a55a3fbfc972ac602bea05f9e094bf2c01bfe/verification.json`。 |
| EV269 | I10 最终技术候选 `4a9a55a3` 的历史媒体复核 | 相对 `ff5aa7df` 的后端、锁、基础设施、安装及恢复脚本同源，前端项目、知识、导演、审片和剪辑入口已变。正式后端镜像中的 FFmpeg 以只读挂载、无网完整解码七对历史 MP4/SRT，哈希与原回执一致。其中 `9dcb0f87` 宣传片 22.5 秒、单集 28 秒、连续剧两集各 23 秒，其余三对是旧修订单集和两份混剪样例。逐文件保留原导出身份、画面和音频信息与字幕时序。本次没有重新渲染。对应新版页面、目标机与同候选 Full 单独验收；作品观感仍待人工评审。 | `tmp/final-evidence-4a9a55a3/{candidate-boundary.json,media-readback.json,decoder-isolation.json}`。 |
| EV270 | `4a9a55a3` 同候选正式离线制品、Windows/WSL2 隔离安装与恢复 | 交付目录 20 个文件通过校验，镜像归档 1,287,702,966 字节，SHA-256 `80e949702e50e0c478c32b0467a286f50be839573c162ad8817d638199b28dc3`。8 个应用角色核对镜像。实际 Edge 登录、注销、注销后读取分别符合预期，六个角色同版重启后会话可读。冷备停写 9 个写者，在独立空目标恢复 3 个数据库成员与 3 桶 6 对象。5 个恢复进程运行于 recovery_only，旧会话 401，新会话和读取 200，三种新写入 409。原未知提交保留，隔离栈已释放。 | `tmp/offline-release-4a9a55a3/verified-isolated-summary.json`、`tmp/offline-release-4a9a55a3/offline-delivery-4a9a55a3/release-manifest.json`。 |
| EV271 | `4a9a55a3` 正式前端、真实 API／PG／Worker 与 Windows Edge 的机构业务验证 | 同一导演会话三轮、五条工具回执，采纳前零业务写入，显式采纳一次，刷新后读回新镜头版本。返回编辑保留草稿和焦点，明确放弃只清本镜头的浏览器恢复项。已发布知识可读，编辑取消零写入，发布先显示确认。合成资料授权后，本地文本 Mock 收到与可见预览一致的一张 PNG。图像链按项目受控目录和逐用途策略，用同一建议、同一执行及产物继续，实际模型传输限本地替身。一项 Create、一次结果读取，1024 方图解码、显式审片与正式采用、刷新回读通过。记录分段保留，试用发现建议返回后首个运行时检查点尚未就绪时点击会显示失败；当检查点就绪后同页重试成功。此项用户反馈在后继前端修复。 | `tmp/agent-v1-4a9a55a3/{agent-browser-evidence.json,draft-guard-evidence.json}`、`tmp/agent-v1-4a9a55a3/i6b-i7/{knowledge-proof.json,vision-proof.json,image-proof.json,image-decision-confirmed.json}`、`tmp/director-readiness-76a4a8b5/observation.log`。 |
| EV272 | `c92bfde7` 导演建议首个检查点反馈 | 旧版已复现：建议可见但本轮检查点未发布时点击显示失败、零决定 POST；就绪后在原页再次点击才写入草稿。修后只在该轮检查点与镜头版本均满足时启用采纳／丢弃，等待本轮记录时持续读取，读错可在当前页重试。用户点击后仍重新读取并校验两个版本。锁定质量容器、无外网的 16 项单测、4 项 Chromium、类型与界面检查通过。相对 `4a9a55a3` 运行代码只改共用建议组件。 | `tmp/director-readiness-76a4a8b5/{observation.log,final/verification.log}`、`tmp/v1-c92bfde7/candidate-boundary.json`。 |
| EV273 | `c92bfde7` 同候选正式包、首次采纳与 8080 界面 | Windows／WSL2 干净安装和 Edge 登录注销通过，同版重启保留会话。冷备停 9 个写者，空目标还原 3 个数据库成员与 3 桶 6 对象，旧会话 401、新会话读取 200、三种恢复态写入 409。镜像归档 SHA-256 `b71875b582019998671032e3ac5eb5c85da1f56fb55b49242606e3d6d9c6d1e6`。正式前端连同版本 API／PG／Worker 完成单项图像旅程：建议就绪后点击一次（版本 6／2、202），进入草稿，显式编辑 Save 后预览并确认一次，Mock Create／ProviderOperation／Artifact 各 1，候选可解码，明确设为正式后刷新可回读同一产物。独立验收环境均已回收。本机 8080 使用相同正式前端镜像 `sha256:d0e927572edbb299cfbccdb3eeb2f570a580b8e534c4ff03536a629540ded390`，原 `ff5aa7df` 后端和账号／工作区／项目保留；已登录的项目库与知识库均加载 `index-nE1BlELe.js`。 | `tmp/offline-release-c92bfde7/verified-isolated-summary.json`、`tmp/agent-v1-c92bfde7/i6b-i7-fresh/{image-proof.json,released.json}`、`tmp/v1-c92bfde7/live-ui.json`、`D:/DramaForge-Independent-0.1.0-ui/c92bfde7d507eea9b88424aecdacb44d4e9a7e4d/verification.json`。 |
| EV274 | `c92bfde7` 正式前后端的 Windows 三类作品工作台 | 原三类项目卷已回收。以合成 Owner、新 UUID 和隔离数据库装配原作品回执及媒体，实际 Edge、鉴权 API、PostgreSQL 和对象存储走正常入口。三项目列表、故事、素材、审片回流、剪辑与分集读取通过；单集、宣传片和连续剧第二集有可比较的候选，连续剧第一集保留其原有单候选。四段作品（28／22.5／23／23 秒）的 MP4 与 SRT 哈希匹配，下载支持 Range 206。只读 API 39 项通过，浏览器无页面错误。另从正常入口创建一个独立合成项目并再次进入上次故事，只有一个建项 POST；PG 前后比对项目数 3→4，而 NodeRun 41、ProviderOperation 4、Export 4、Artifact 45 均不变。此处检验新版本如何使用已有媒体，原渲染身份与人工评审单列。首次夹具的图节点尝试序号冲突、缺项目画像以及浏览器辅助读取未带工作区头的记录均保留，修正后走原入口。 | `tmp/final-evidence-4a9a55a3/windows-pg-c92bfde7-68510f356b/{api-readback.json,windows-pg-journeys.json,postgres-readback.json,run-summary.json}`、`tmp/final-evidence-4a9a55a3/{media-readback.json,driver-preflight.json}`。 |
| EV275 | `c92bfde7` 真实 200% 缩放与候选撤回 | 临时 Chromium profile 通过浏览器 tabs.setZoom 从 1 到 2，原生 1440×900 外框不变，CSS 视口从 1424×805 至 712×402，DPR 从 1 到 2，visualViewport.scale 为 1。项目／设置导航、导演栏和模型弹窗、滚动后镜头保存、候选审片、剪辑保存和导出入口均可达，页面无横向溢出。镜头请求抽屉以键盘打开并 Esc 关闭后，焦点未回到原触发按钮。保留失败矩阵。I10 Full 于 PostgreSQL 组期间停止：后端单测 2923 通过，当前 PG 未完成，整门退出 137，未进入前端或性能采样；本任务容器／网络／卷剩余均 0。 | `tmp/zoom-c92bfde7-matrix-final/{zoom-proof.json,released.json}`、`tmp/v1-c92bfde7/{full.log,full.exit,withdrawal.json,withdrawal-cleanup.json}`。 |
| EV276 | `9f5743b6` 真 200% 工作台、请求抽屉与键盘归焦 | 真实预检按钮在异步请求前记录触发对象，关闭时归回当前镜头同一操作；桌面导航让前景模态层独立处理 Esc。延迟预检、取消、重挂载、切镜不抢焦点和普通导航 Esc 的定向回归通过，类型检查、4 文件 78 个单测及 5 个 Chromium 用例通过。该提交正式前端镜像在本机临时 Chromium profile 以真实 200% 浏览器缩放跑完 36 项，原生窗口为 1440×900、CSS 视口 712×402、DPR=2。项目/设置、导演、镜头保存、确认抽屉、审片、剪辑保存与导出入口可用，Esc 归生成按钮，普通取消归查看预检按钮，整页无横向溢出，0 外部访问，0 遗留网关或网络。交互夹具用于观察焦点、几何和写请求。后端、迁移、依赖及资料、剪辑、审片实证相对 `c92bfde7` 的等价边界已单列。 | `tmp/zoom-preflight-focus-final.log`、`tmp/zoom-final-candidate-matrix/{zoom-proof.json,released.json,run.exit}`、`tmp/v1-9f5743b6/candidate-boundary.json`。 |
| EV277 | `9f5743b6` 最终候选的 Windows 安装、前端交付及 c92 证据边界 | 20 个交付文件核验通过，镜像归档 1,287,707,083 字节，SHA-256 `9bcd45ec0861b1b338d797b2dc1037d9a283788caeaa735fa1d76d86fab21a79`。8 个应用角色绑定该提交，干净安装迁移头 0140，Edge 登录、认证读取、退出、退出后读取分别为 200／200／204／401，隔离安装资源已释放。上一候选的冷备恢复、三类作品回读保留 c92 身份；后端、基础设施、依赖锁、安装、接口、媒体和编辑路径核对同源。本机持续入口更新为 9f 正式前端镜像 `sha256:07f9ddd6f725237a81a77fbeab28e8430a9df12b81003e6e2e232ed5d87e9932`，原 `ff5aa7df` 后端、账号／工作区／项目、端口、卷与非前端容器身份一致。浏览器项目和知识页均加载 `index-CGdw2jc6.js`。 | `tmp/offline-release-9f5743b6/{verified-isolated-install-summary.json,predecessor-evidence-scope.json}`、`tmp/v1-9f5743b6/live-ui.json`、`D:/DramaForge-Independent-0.1.0-ui/9f5743b60bc2836b487bb6988da3af3808acabca/verification.json`。 |
| EV278 | `9f5743b6` I10 未筛选 Full | 退出 1，隔离容器／卷／网络全数回收。后端 2923/2923、PostgreSQL 320/320、前端 758/758、普通 Chromium 240/240 通过。固定 1440×900、每档 30 次观测，1／30／100 镜缓存切换 p95 分别 38.6／231.5／386.1 毫秒。30 和 100 镜未达原 200 毫秒，浏览器合计 241 通过、2 失败。媒体、网关、LiteLLM 和机构容器旅程在本次 Full 未执行。保留完整输出与两项失败原件。没有追加资源采样或调整门槛；整门未通过。 | `tmp/v1-9f5743b6/{full.log,full.exit,full-result.json,quality-contract/playwright-results}`。 |
| EV279 | `9f5743b6` Full 后段独立补验 | 原 Full 退出 1 的记录保持原样。独立媒体组 14/14、认证网关 1/1、固定 LiteLLM 37/37 通过。机构专用浏览器组 8 项失败，日志出现隔离 API DNS 解析错误、内存不足及不同页面的超时。机构运行时启动通过，补验整组未通过，资源已回收；未重跑普通浏览器、资源组或 Full。 | `tmp/v1-9f5743b6/supplemental/{summary.json,institution-environment-failure.json}`。 |
| EV280 | `9f5743b6` 可见工作台新建项目至成片 | 用户指定在页面演示。独立 61957 工作台现场建《水巷亮灯》宣传片，经项目导演两轮交流，文字端明确标出本机固定回执。用户侧编辑给定字幕并选用预置公共灯影视频。在原项目固定引用、建剪辑、裁为五秒、写字幕、保存，导出一次。v2 正常落库，但首次保存后的界面误判仍有修改；新标签页重开同一会话显示实际保存的 v2 后可正常导出。成片页播放至结束，视频 1280×720、视频轨 5 秒、字幕一条，授权下载的 MP4/SRT 与服务端 ETag 匹配。本项证明可见软件链路与本地渲染，真实模型的创作效果待验。 | `tmp/local-demo-9f5743b6/visible-demo-playback.json`、`tmp/local-demo-9f5743b6/deliverables/{水巷亮灯.mp4,水巷亮灯.srt}`。 |
| EV281 | `79d82082` 首次保存公共素材剪辑的状态修复 | 用同一种允许字段序列化比较当前草稿与冻结请求，消除 schema_version 顶层键顺序带来的假脏态；保存期间新的字幕修改仍保留。TimelineDraft／EditingWorkspace 共 49 项单测通过。前端正式 Dockerfile 第一次构建因 BuildKit EOF 退出，第二次成功，类型和构建通过。61957 演示前端绑定精确镜像 `sha256:97ac4de95b8283d06743eba0956215bc048db8bb038ee136b845fe25e0302413`；真实浏览器新建一份空剪辑、加入公共视频、写字幕并单次 PATCH，v2 后立即已保存、Save 禁用、Export 可用，刷新仍一致。旧剪辑全文及已展示的 MP4/SRT 哈希核对一致。验证未提交生成或导出。8080 也已更新到同一精确镜像；原 API／账号／工作区／项目、非前端容器和卷指纹一致，原 9f 前端可回退。本次定向结果不改变 EV278 的 Full 失败。 | `tmp/local-demo-9f5743b6/editing-save-fix/test.log`、`tmp/local-demo-9f5743b6/{first-save-79d82082-proof.json,overlay-79d82082.json,frontend-build-79d82082-retry.log}`、`D:/DramaForge-Independent-0.1.0-ui/79d820823173037236c4eaa54829b07b2a13af0a/verification.json`。 |
| EV282 | N13 连续制作能力集成基线（工作区来源） | 同一 Director/MasterRun/BusinessFlow 扩展上下文、方法技能、排队补充、暂停讨论、计划变更、受控重试，以及多镜/分集的方案授权与领域交付。Agent 后端 92 项与末次 7 项定向通过；领域锁定无网组 177/177；新技术规则直接回归 7/7；前端六文件组先 77 通过、1 失败及未处理错误，修正无身份回执的读取后该文件 7/7，再新增排队补充回归后 8/8。计划卡另覆盖跨集字幕/素材与只展示成功交付。OpenAPI 已从当前后端生成，前端类型、界面权威、Canonical 与目录检查通过。此前各组有重叠，不合计成完整门。实际 PG／异步跨集生成与渲染、资源与新用户旅程仍待验。现用工作台未更新到本批实现。 | `tmp/{agent-harness-discussion-final.log,agent-harness-followup-focused.log}`、`tmp/n13-integration/{domain-unit.log,technical-selection-unit.log,frontend-integrated.log,conversation-r3.log,conversation-r4.log,openapi.json}`。 |
| EV283 | N13 前驱引用、输入失效和领域边界 | 同镜关键帧到视频用同计划原采用回执解析真实 Artifact，预览只批准来源角色与范围，素材可用后才形成实际编译指纹。修复真实 PG 发现的输入合同模式选择问题。项目/创作 Profile 变化阻止后续执行，单镜改变按集标记影响，当前方向可显式清除并保留 CAS。生产编译、引用和执行读取经中性端口从 API/Worker 装配，同一事务锁序保留。首帧相关组119、技术选用7、上下文及边界79项已有分组通过；真实完整跨集输出仍待新快照验收。 | tmp/n13-integration 下 technical-selection-unit.log、context-boundary-unit.log、context-boundary-arch.log；跨集旧快照拒绝回执在 pg-cross-episode 目录。 |
| EV284 | N14 旧影视方案与当前入口退役 | 当前规划文件已收敛，旧D0–D8/I0–I10阶段清单和DESIGN_FREEZE.json从当前树移除，旧工程安排通过Git追溯。模型只接受完整成片方案，旧观察型模式、旧替换POST、两类生产目标GET、普通操作挂接旧方案的参数/选择器及旧写回分支删除；历史GET保留原事实，旧Plan Apply/Resume与旧未发送队列均被拒绝。当前后端重新生成OpenAPI及前端类型，typecheck、Canonical、architecture、目录检查通过。前端两组串行48和58通过；后端退役/Worker首发配对169通过（原工具会话摘要）。此前Docker/WSL失去响应导致测试中断，保留EOF/中止，未算成功；环境恢复后具名runner依次完成并回收。新版浏览器与PG端到端待运行。 | tmp/n13-integration 下 ordinary-generation-ui-r2.log、edit-story-plan-retirement-unit-r2.log、n14-backend-worker-fence.log、frontend-retirement-docker-recovery.log、openapi.json。 |
| EV285 | `aa7acd0c` 后端套件恢复全绿 | 密封 Full 在 `dac8eb29` 的 backend_quality 阶段报告 12 failed/2982 passed，后端套件自 07:14 起因退役私有名 import 断裂而无法收集。修复分两类：`55c5bdba` 把公共画面许可语句的 CTE 列表平铺进主语句（质量镜像 SQLite 3.40 对原四层 EXISTS 嵌套报 parser stack overflow，各组成部分单独均可解析，CTE 包装形态亦可解析）；`aa7acd0c` 对齐四处过期契约——Agent API 假服务接受并断言 `run_production_factory`，创作上下文断言按阶段的 work-method 注入，CI 证据保留步骤与 `Invoke-FullCompose` 形态的断言，DATA_MODEL 记录 0143 单一 head。均在质量镜像内执行：定向 6 个文件 102 passed，后端完整单测 2997 passed（10 分 00 秒），ruff 与 app 范围 mypy 通过。本项不证明 PG 集成、机构浏览器、媒体/网关组或 Full 通过；Full 在修复后的候选上尚未重跑。 | `tmp/worktrees/full-run-dac8eb29/tmp/quality-contract/df-quality-dac8eb29-full-ae4838cd/summary.json`（修复前失败的密封记录）、`tmp/repro-container.py`（容器内 SQLite 分层复现原件）。 |
| EV286 | `850964ac` 剪辑工作区单测时间预算 | 干净检出 `aa7acd0c` 上 `EditingWorkspace.test.tsx` 非确定性报告 1–4 项失败：三轮选用成员链固定在 15 秒整超时，公共素材四变体之一偶发找不到预览按钮，失败集随每次运行漂移，各变体单独运行均通过。在干净检出上实测该链需 22–23 秒，确认为时间预算不足而非行为回归；组件与选择器自 11-25 起未改。修复仅调整时间预算（90 秒、60 秒与 20 秒查询窗口），不改任何断言或产品代码。修后同文件 39/39 通过（210 秒），eslint 与 prettier 通过。同批在含未提交改动的工作树上，前端 typecheck 报 44 处 `delivered_film_base`/`retained_delivery`/`story_additions` 等未生成类型错误，全部来自未提交的导演面板改动而非已提交代码；该工作树的完整前端套件 92/93 文件通过，唯一失败文件即本项。 | `tmp/n13-integration` 外的本轮容器运行：`tmp/worktrees/clean-verify-aa7acd0c`（干净检出）、修复后运行摘要见本会话 `FILE_EXIT=0` 记录。 |
| EV287 | `4153c5a5` 公共画面模板回归修正与首次完整 PG 集成 | 55c5bdba 把许可 CTE 列表拼接进 `public_vision_v1.sql`，而迁移 `20261123_0128` 用同一模板渲染 PG 函数并传入函数调用，密封 PG 运行在 `CREATE FUNCTION` 处报语法错误、任何用例未执行。4153c5a5 将模板恢复为原 `EXISTS` 形态，平铺逻辑移入 SQLite 加载器（向 EXISTS 提供平铺 WITH 列表加 `SELECT 1`）；迁移文件未改。质量镜像内 SQLite 3.40 对完整语句解析通过，public-asset 单测 6/6，ruff 与 app mypy 通过。工作树镜像上 PG 迁移至 0143 与 `alembic check` 均通过，随后集成套件首次完整执行：**12 failed / 317 passed，54 分 38 秒**，两个 LiteLLM 代理模块按镜像 CMD 排除。12 项失败分四组：`test_runtime_recovery_matrix_pg` 8 项（fake runtime 的 `submit_image` 已不在 `WorkerRuntime` 调用路径上）、`test_director_agent_pg` 晚到回执缺 `late_outcome`、`test_delivery_goal_http_pg` 模型轮 `model_failed`、`test_creative_goal_flows_pg` 退役提案 Apply 返回 404 而非 200。四组均位于 11-26/27 产品提交所改的 director/execution 路径，与本批 SQL 修复无关；本批只证明 PG 迁移链与 317 项通过，不证明候选 PG 通过。 | `tmp/quality-contract/df-quality-253b12ab-pg-4aa81853`（迁移失败原件）、`tmp/quality-contract/df-quality-wt-pg-fa3a878a/pg-tests.log`（317/12 完整日志）、`tmp/repro-exists-wrap.py`（容器 SQLite 解析复现）。 |
| EV288 | `dc1b416d` 密封 Full（`git archive` 候选） | 经 `-Stage Full -Candidate` 密封运行，归档 SHA-256 `4c39c8cecd127e95313d23f72d0f8907258403906561a980fc8a32901510c744`，双镜像 OCI revision 与候选一致。目录合规、canonical-surface、architecture、provider-authority 检查通过；mypy 478 文件通过；后端单测 **2994 passed**（27 分 36 秒；较工作树少 3 项为未提交 WIP 用例，不计）；`alembic upgrade head`（143 个迁移）与 `alembic check` 通过；PG 集成 **12 failed / 317 passed**（70 分 10 秒），失败集与 EV287 逐项相同（recovery matrix 8 项 `submit_image`、director 晚到回执、delivery 模型轮、退役提案 404）。`backend_quality` 阶段 exit 1 后 Full 中止，前端、媒体、网关与机构浏览器组均未执行；调用方起止 clean，容器/网络/卷回收 0/0/0，总耗时 1 小时 43 分。**本候选不成立**：单测层与迁移链全绿，PG 集成 12 项既有失败阻止后续阶段。 | `tmp/worktrees/full-dc1b416d/tmp/quality-contract/df-quality-dc1b416d-full-38bdac44/summary.json`（密封 summary 原件）。 |

## 本批续聊与退役验证

4a5a1967 的真实低权 PG 已完成 Agent 双集提案和一次计划 Apply；随后 Story 步骤因不可变 Plan 上的 FOR SHARE 需要 UPDATE 权限而失败。未到媒体 Create，隔离栈已回收，原实例未暂停。失败原件在 `tmp/n13-integration/pg-cross-episode-4a5a1967/df-n13-pg-a82670a6/run.log`。指定 Chat 复核通过仅删除该读锁的最小修复；修后 PG 与跨集交付尚待运行，不把旧失败记为通过。

后继工作区的方案续聊及退役边界五组后端 106 项通过；同次附加 API 有 6 项过时装配夹具失败，修正后 API 与队列边界窄复验 10 项通过。Ruff、严格 mypy、架构与 canonical 检查通过。原件为 `tmp/n13-integration/planning-revise-retirement-final.qa.log` 与 `planning-revise-queued-api.qa.log`。

前端首次两文件组 10 项通过、1 项新增夹具断言失败（遗漏首次创建线程请求）；明确该线程创建后，续聊文件 9 项复验通过，方案卡原 2 项保持通过。类型与界面权威检查通过，具名容器已回收。原件为 `tmp/n13-integration/planning-conversation-ui.log` 与 `planning-conversation-ui-final.log`。这些是分组结果，不是 Full 或浏览器端到端通过。

旧交付只读包装链移除后，现行 Final Film/Editing render 定向32项通过，Ruff与mypy通过；六项真实PG消费者回归待统一运行。日志 `tmp/n13-integration/retired-delivery-reader-qa.log`。

当前对话浏览器6项已通过，覆盖三类方案的显式确认与实际回执展示、拒绝、项目隔离、暂停讨论与CAS修订。初轮存在加载超时、遗漏动作的Mock及空格/隐藏节点选择器问题；后继镜像复验修正夹具，完整多步功能用例总时限为60秒，单断言与独立200ms性能门不变。成功日志 `tmp/n13-integration/planning-browser-r3.log`；此前失败在planning-browser及r2日志/结果目录。该组是Mock HTTP的可见交互验证，不证明真实后台成片或外部模型效果。

指定Chat另确认小草案内联的研究/视觉来源复核缺口与长草案局部修改缺项；尚未部署且未观测真实外发。真实外发暂停，继续现有架构内的来源闭包及有界typed修订补齐，见EXECUTION_STATUS。

## a846cf4c 低权 PG 与真实双集渲染

低权计划读取和双向锁顺序、公共剪辑三媒体撤权、两类精确分集交付与连续剧当前版本检查，共7个独立用例分别通过。最后一项双集旅程在 `df-n13-pg-e9210add` 退出0（32.63秒），真实低权角色非superuser/BYPASSRLS，一次Apply产生两份Export。上游明确使用Mock：一图Create、一视频Create及原handle轮询，实际首帧字节/冻结引用/授权与原操作逐一绑定。技术选用记录真实本地Review和规则，无虚构人工审阅。

两集实际MP4为4.041/3.008秒、H.264/AAC、144×256，均完整解码；两份SRT各63字节，逐集文本/时码与计划一致。四份文件的Export/Artifact身份、HTTP MIME、字节数和SHA-256核对后又独立重算一致。本scope的容器/卷/网络均回收，61957未改。原件为 `tmp/n13-integration/pg-cross-episode-a846cf4c/df-n13-pg-e9210add/{receipt.json,run.log,episode-1.mp4,episode-1.srt,episode-2.mp4,episode-2.srt}`，receipt SHA-256为 `e09441d662b1f94becba4be4b22a04b2b94bf2b3fedb90aadb4198d9ca9a6277`。

早前失败覆盖默认测试库/环境准备、目录可见性夹具、协议首帧编码、非唯一Node查询以及test模式56字节占位输出，均保留原日志，未当作成功；修正只影响隔离夹具。serial旧版本断言在保存前固定标量，保留原拒绝业务码。该结果仅证明a846产品快照与对应驱动，不是新来源闭包的PG通过或真实模型艺术效果。

## 来源闭包与长方案局部修改

当前在途源码六组后端首趟102通过/1个候选漂移分类失败，类型收窄及stale分类修正后定向21通过，Ruff/mypy和真实OpenAPI导出退出0。前端13项单元、类型与UI检查通过，新增差异卡的暂停讨论/冲突草稿/刷新/确认替换浏览器用例1项通过。日志分别为 `tmp/n13-integration/{long-film-revision-qa.log,long-film-revision-followup.qa.log,film-revision-diff-ui.log,film-revision-browser.log}`。新生成API来自同次后端导出。对应容器均回收。

这些验证覆盖精确版本分页、Unicode/场镜定位、未改内容保全、待确认候选替换、来源依赖传递、提交前调用和原方案显示身份；闭包测试替换了实际研究许可函数，因此不证明真实研究/知识/视觉许可及PG撤回顺序。Chat整项复核未签收：需关闭全案HTTP的pending空来源及媒体纯提示词的来源首发/产物边漏核。局部改稿与差异卡未发现新的丢内容或绕确认。真实外发仍暂停，不据分组结果宣称Full或后继PG通过。

## 媒体、成片与跨项目来源桥在途候选

本批包括全案base绑定、实际媒体首次发送/结算来源、自动/手工本地导出、公共与知识来源窄权限、逻辑零边来源、原生受控生成父来源，以及API/Timeline JSON/OpenCut安全投影。0141–0143只准备在隔离库升级，尚未部署。

具名断网后端首轮19文件264通过/2个渲染夹具失败；修正旧会话绑定时机及嵌套JSON持久化后，受影响74项全部通过。类型问题只做局部变量/参数表达修正，最终全app strict mypy覆盖473文件和Ruff退出0。源码挂载前后指纹一致。原件在 `tmp/n13-integration/source-bridge-qa/{run.log,followup.log,type-only-final.log}`，实际命令和源码清单同目录。

公开生成事实另拆为真正read模型，修复“输出省略但OpenAPI必填”的不一致；10项精确后端回归、类型、Ruff、真实OpenAPI重新导出通过，内部grant不再作为HTTP可读取字段。前端五组75项、typecheck、生成类型权威和UI权威通过，相关具名容器均回收。日志为 `preview-contract.log`、`frontend-final.log`，此前不一致保留于 `frontend.log`。此组仍不证明0141–0143在真实PG的权限与并发通过。

正式场镜的四个READ与机器复制/拆分已由Chat确认为同类剩余出口，当前仅完成设计，未计入这批通过数。真实外发保持暂停。

## 来源权限真实 PG 分项收口

0141–0143已真实升级。23个独立用例分冻结候选通过：b991e4b7为12项（研究原边界、公开首次声明双锁序/ACL、三种视觉、计划低权控制与原实体边）；a94f7405为2项文本marker/撤权锁序；6f751c3b为Plan READ后撤权；d2b05dd2为知识用途与撤权准确stale；6cbbbc60为5项私有研究生产/撤回/unknown、跨项目知识文件及手工知识零边的真实FFmpeg双文件；31c0c20b为公图首发前收窄；6f7099aa为公图完整交付及收窄后双文件新用途拒绝、取材零读、历史HTTP字节SHA保留。

产品修复与夹具区分：b991修SQL解析/native一致性及锁；6f751修三个SQLAlchemy结果实体化；d2修早期context_stale状态；6f709补本地context遗漏的真实根Artifact/hash弧。其它候选修正准备或诊断，未放宽原许可/真实回执断言。各scope原件在 `tmp/n13-integration/source-permissions-pg/<sha>/<scope>/run.log`；最后scope为 `6f7099aaf02bca31fd81f4aa93f9578df0072f76/df-n13-pg-02e979bf`，日志SHA-256 `83b3490e2195b2a0f8804956edba64689bc21b83f030081dba070fd564b463b1`。9个scope容器、网络、卷已逐一核0。这不是一次Full，也不包括后继正式正文READ切片。

## 正式正文、固定文本调用与建议草稿来源

本批后端15文件初跑222通过/2个夹具失败，修正后53项窄复验和最后1项通过；全app strict mypy477文件、全Ruff通过，来源回读正向使用真实Apply/接受/Save关系。前端5文件58项和typecheck通过，生成类型重复声明修为真实schema引用后仅复typecheck/API/UI权威，退出0。原件 `tmp/n13-integration/formal-text-qa/{run.log,followup.run.log,final-case.run.log,frontend.log,frontend-static.log}`。实际OpenAPI SHA-256为 `cdd1a5560182cbff307e251153533c1450cbd903807971e7cb7c7e3d67ebeccbb`，源挂载前后指纹一致，具名容器回收。

覆盖同/跨thread正式关系、后续AI来源、真实手输标记、copy/split、源撤回、Story/Shot/Editing原文本发送入口，以及接受建议→对应镜头草稿→单次真实Save、放弃失败保留、A/B迟到隔离。

b0728241产品与176ec7f8测试快照的真实低权PG首轮4项通过、2项夹具失败；ff7ac2ff只修真实发送边界和运行时就绪的夹具后，剩余2项通过（27.17秒）。原许可拒绝、正式关系与副作用断言不变。原件位于 `source-permissions-pg/176ec7f8658c7a0c09218fd311a3141ade69a1cd/df-n13-pg-1f9d4902` 与 `source-permissions-pg/ff7ac2ffaec4e21ba204d20bac96dca97a3789ae/df-n13-pg-0130a753`（均在 `tmp/n13-integration/` 下）；最后日志SHA-256为 `26aa2747761e2303502e94e7a3da3f16ef51a4200d309a3ca1cea0db2b4419ff`。两个scope容器、网络和卷已回收。这6项不等于Full；真实模型恢复与后继在制修改候选单列。

## 在制作品的对话改稿

本批在同一非终态目标中加入正式集/场/镜的 typed 改稿、真实域 Apply/Save、明确选择确认后继续或保留暂停，以及原成果与在途任务占位。后端首轮245项中242通过，候选重新冻结及夹具修正后受影响61项通过；全app strict mypy478文件与Ruff通过。正式首帧按阶段保留的7项通过。最后审查补实际生产状态接线、当前文档同文恢复、已保存画面描述保留及标题投影；组合7项中6项通过，完成Node缺Artifact的夹具修正与投影改动后3项窄验通过。没有削弱原数据库约束。最后源码manifest前后同为 `d16447af05f7f97a5cbd26ac8849d5da48e03df04c360b87746503bae7939cb9`，具名容器回收。

前端实际生成API同步，3个相关单测文件34项与typecheck/API/UI权威通过；Chromium七条流程通过，包含三作品方案、拒绝零制作、跨项目拒读、冲突草稿恢复、确认后保持暂停及一次确认后继续。原件在 `tmp/n13-integration/story-revision-qa/` 的 `run.log`、`followup.log`、`retained-frame.log`、`slot-and-document.log`、`final-case.log`、`frontend.log`、`frontend-contract.log` 与 `browser.log`。界面测试使用Mock HTTP，不冒充实际生产链。

真实PG首次e15bd555升级0143后受测试conftest覆盖Redis影响，前三项setup ERROR、第四项setup中受控停止；没有把它记为业务通过。67a36d40只修隔离队列夹具，随后CAS/暂停/取消/迟到四项通过。正例已真实改稿后暴露PG的生产成功回执FK约束，unknown另有预期依赖失败的夹具漏项。98b3ad13保留原NodeRun FK，且限额、重试和恢复观察只认原执行，未改数据库约束或重发；修后剩余正例/unknown两项70.65秒通过，三个受影响产品文件strict mypy通过。这六项归属各自候选，不报告成一次Full。

最终 `source-permissions-pg/98b3ad139879a635b9b305fa5cf7e709f11bbc98/df-n13-pg-ba905ffa`（位于 `tmp/n13-integration/`）的 `run.log` SHA-256为 `c16fb29f8692e025d16b4b06cb10a3a2ffa411389f037c1042363544b284b9e0`，`in-progress-revision.json` 为 `a0337b17082171b3471d70fa1104b38a2dd05626e16fd3a30a91ad3b10d80b38`。A在原对话一次确认后真实写正文和提示词、复用原首帧，仅新增一次Mock视频Create，产生18350字节MP4和69字节SRT；B原23080字节MP4与72字节SRT的原身份、SHA及对象版本保持。两份MP4解码、字幕内容和未知操作原身份检查通过；三个scope均核容器/网络/卷为0。同候选真实工作台三作品旅程仍待验，真实外发继续暂停。

## 真实工作台的完整方案与三类交付

cbdf4fb1接入现有机构套件的独立文本Proxy、合成Owner及已许可静图，实际Agent工具读取动态素材ID，业务API未被浏览器拦截。后端质量/编排18项、前端类型及新用例格式/lint通过。首次隔离Proxy因NOINHERIT角色缺本专库schema CREATE失败；8f100b33仅向该专库显式授予USAGE/CREATE，实际核代理角色非superuser/非bypass，不能在应用库CREATE，原应用RLS不变。

8f100b33原机构11项为7通过/4失败。原研究恢复用例失败时伴随ENOMEM与截断trace；新宣传/单集实际Run与导出已成功，但重载后测试把portal菜单误限定侧栏，连续剧遇两集同名素材的严格定位。54686780只改两处定位，资源清理后原研究断言不变，受影响4项全部通过（12.8/48.6/50.1/40.6秒，总2.7分钟）。原7项保留8f的输入/结果，不拼成一次Full。

三类作品在页面从自然语言发起，同一对话形成待确认计划，确认前正式内容/剪辑/生产/产物快照不变；一次真实Apply后由实际Worker/PG/MinIO/FFmpeg交付，共四集MP4/SRT。浏览器刷新后核原回执、字节/大小/hash、字幕时序并实际播放解码；每项目两次合成文本调用，新增真实媒体Provider请求为0。这证明技术与操作链，不证明真实模型创作质量。

原件 `tmp/n13-integration/institution-54686780/2d8b5b85/institution-browser.log` SHA-256 `4781d716e335abd33b2db45dc66d7ba9f2c166c970e6c86b24ac459df88af235`，同目录 `summary.json` 为 `fb6316d39d79a6ba3241b3752519e336827bd87beb6b12a3047abe99b34e3235`。进出浏览器时WSL可用约3.09→3.00GB，Swap空约1.40→1.37GB；scope容器/网络/卷均0。成功时list reporter未持久化body附件，不能声称现已留有可播放副本；后继已修改为校验后显式写入outputPath，随下一批必要旅程验证文件保留，不为此重复启动整组。

## 当前验证范围

业务完成条件只维护在 [PHASE_GATES](PHASE_GATES.md)，测试选择、资源归属和完整门只维护在 [DEVELOPMENT](../DEVELOPMENT.md)。实际候选和剩余工作见 [EXECUTION_STATUS](EXECUTION_STATUS.md)。

- 单元回归核对当前接口、确认前零正式写入、计划变更、上下文和未知提交边界，不以测试数量表示产品完成。
- PostgreSQL 集成用真实受限角色证明 RLS、不可变权限、事务、并发和恢复；不以 SQLite 代替。
- 正常工作台与三类作品旅程（原 T15）验证自然语言、完整方案确认、异步生成、选用、剪辑、实际 MP4/SRT 交付及多集修改。Mock 仅证明软件链，真实模型效果另行记录。
- Windows 目标机验收（原 T16）绑定同一发布构建，核对启动、登录、重启、备份恢复、作品回读及可用资源。旧候选结果不能冒充新候选复验。
- 真实付费媒体须当前具体方案和操作上限授权；本任务既有 DeepSeek 文本授权按原范围继续。合成验收不授权外发用户原文。
- 原性能失败与预算保留。最终 Full、独立分组、作品人工评审和发布分别记录，不能相互替代。
