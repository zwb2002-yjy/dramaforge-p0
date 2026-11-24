# ARCHITECTURE_MAPPING — 当前代码到架构的映射

未发布阶段已经按现有功能收敛为单一路径：Director 仅使用 LangGraph；媒体在用户
确认计划后冻结模型、连接和凭证修订，Worker 不再现场重新选模型。未接入的模型
Cutover / Policy / Handler 第二套表与服务、独立 Generation writer 和旧实验 ORM 已退役。
当前模型来源、输入合同及可用性证据见 [MODEL_PROVIDER.md](MODEL_PROVIDER.md)，
唯一迁移头和不可逆清理边界见 [DATA_MODEL.md](DATA_MODEL.md)。

Status: current（入口见 [CURRENT.md](CURRENT.md)）

本文维护当前模块归属、能力处置与尚未解决的结构问题。某次扫描的行数、边数、
阶段执行记录和工期估计不作为当前事实；历史快照通过 Git 追溯。
§6 是当前创作体验改进的开发合同与验收索引；它引用各领域唯一权威，不另建平行方案。
架构规则见 [MODULE_BOUNDARIES.md](MODULE_BOUNDARIES.md)，模型事实见
[DATA_MODEL.md](DATA_MODEL.md)，前端能力消费合同见 [API.md](API.md)。

## 1. 整理顺序：用户能力优先，不以“无消费者”推导删除

1. 找到该能力在桌面创作、审核、修复、交付中的实际用途。
2. 检查是否已有完整的权威替代路径；区分缺失的前端消费与无价值的旧实现。
3. 区分 UI、Worker、Provider 回调/投递、运维、持久历史的消费者。
4. 需要而未接入的能力先补设计；已有替代的旧入口才清退；持久数据另外确认。
5. 不为了减少目录数量移动大量活跃代码，不按 legacy/v1/phase 字样删文件。

## 2. 当前模块归属

| 模块位置 | 拥有的职责 | 当前处置 |
|---|---|---|
| api/v1、workers | HTTP/Arq/dispatcher 入站与命令转发 | KEEP；不能在这里复制业务与 Provider 执行规则 |
| access、assets | 工作空间、Project、Story/Scene/Shot、资产与版本 | KEEP；域模型不是临时 UI 状态 |
| director/assistant_*、proposal_*、story_* | 上下文、提案、显式部分接受 | KEEP；不自动创建媒体或 Formal |
| director/runtime、turn_*、invocation*、inbox*、wakeup* | 有界导演编排、引擎身份、恢复与信号 | KEEP；仅 LangGraph 是可执行身份；业务观察记录不构成第二种引擎 |
| director/creative_capabilities、workflows | 创作意图、模板、能力规划及镜头执行模板 | KEEP；逻辑职责与物理路径的整理另见待决问题 |
| production/application、execution_plan、workbench_execution | 类型化业务命令、授权、冻结计划、生产受理 | KEEP；用户生成/修复不能改走底层队列 helper |
| production/models、service、formal_selection、experiment_service、repair_service | Graph、当前 ExperimentBranch、显式 Formal、分步修复 | KEEP；当前实验创建已统一，不复活旧轨 |
| execution、runtime | NodeRun 执行、ProviderOperation/Artifact 血缘、调度与恢复 | KEEP；删除 HTTP helper 不删除内部 Worker 能力 |
| providers | Catalog/Manifest、编译、供应商 Runtime、连接/凭证版本、逻辑模型选择 | KEEP；不将名称含 bridge/legacy 的活跃实现当成死代码 |
| consistency、delivery、editing | 审核证据、人工决定、导出、EditSession | KEEP；视频证据需补桌面消费设计，不因缺入口删除 |
| events、security、storage | Outbox/死信/事件、加密与审计、对象存储 | KEEP；无直接 UI 不代表无消费者 |
| contracts | 共享业务命令、事实和 Runtime 端口 | KEEP；不引入第二份领域事实 |
| shared | 配置/DB/RLS/模型注册等公共设施 | KEEP 活跃设施；删除仅包装 stdlib 且无独立契约的死 helper |

当前源码仍使用这些物理目录；目标职责划分不等于已完成目录迁移。

## 3. 已确定的能力处置

| 对象 | 产品判断 | 处置 |
|---|---|---|
| TEXT_LLM_* 旧直连配置 | 由当前文本 HTTP adapter 和 ProviderConnection / 显式部署来源取代 | 清理旧 knobs/helper/Compose 透传；保留实际网关配置、逻辑模型绑定与安全隔离；来源缺口见 MODEL_PROVIDER |
| dispatch/enqueue HTTP | 生成/修复/恢复已有业务命令，用户不应操作队列 | 退役 HTTP；保留 scheduler/Worker 与 qualified maintenance recovery |
| video-frames | 人工审片需要时间采样与参考对照 | KEEP + DESIGN；完整候选/修复证据消费方案见 API.md |
| ProductionExperiment/ShotExperiment | 当前实验已由 ExperimentBranch 拥有 | 只保留 ExperimentBranch；旧 ORM 和空的废弃表清退，非空旧表阻止清理 |
| ExecuteKeyframeResult、_input_hash、shared/ids.py | 无独立用户能力；前者有 ExecuteNodeResult，后者只是未使用包装 | 删除别名/死函数，不改变当前执行 DTO 与 ID 策略 |
| checkpoint、Outbox、credential revision、reference token | 属恢复、隔离、投递和审计事实 | 保留，不按空表或缺前端按钮清空 |
| Agnes/MiniMax/Ark HubClient、Registry client factory | 真实唯一消费者是连接探测；新建探测已被付费门阻断，只读查询可由现有 Runtime 完成 | 删除兼容类和不可达生成探测分支；只读已存在任务查询复用同一 Runtime、精确连接修订和远端任务 ID，不创建新任务 |
| frontend/lib/api.ts 的领域封装 | 各 feature 的真实业务消费者与通用传输混在一处 | 领域请求迁至各 feature API，调用方/测试直接更新；共享层只保留传输/CSRF/错误及通用读取 URL，不保留旧重新导出 |

视频设计尚未实现、存量数据需要单独保管，不能把本表解释成发布完成记录。

## 4. 尚未解决的结构问题

以下是有真实调用链的结构债务，不是本轮自动获准的大重构。编号与
[MODULE_BOUNDARIES.md](MODULE_BOUNDARIES.md) / [PRODUCTION_GRAPH.md](PRODUCTION_GRAPH.md)
的交叉引用一致。

1. **（预留）** 宏观依赖方向与组合根边界总述；新债务先归入下条之一再开新号。
2. **production → director 越界**：多主体容量与提交门的纯合同已归
   `contracts/reference_capability.py`，规划输入转换保留在 Director；Production 不再经
   Director 获取该能力。`workbench.shot_service → director.turn_service` 仍在 Save 的
   同事务中传播 stale；必须保留 ownership、expected version、revision 和失败回滚。
   剩余调用边违反 MODULE_BOUNDARIES §4.4，按既定顺序优先收敛，不以静态改名隐藏。
3. **Director 文本推理直连 Provider adapter**：`director/text_transport.py` 仍直接接触
   Provider adapter；若收敛为 contract 端口，必须保留精确模型身份、冻结上下文、
   错误语义和测试 seam，不能用空壳转发掩盖依赖。
4. **workflows 跨 creative/production 职责**：执行模板、参与计划与引用能力跨域；
   是否拆分物理路径需结合实际调用，不先大搬文件。
5. **（已解决，编号保留）Workflow 规划与执行图分离**：Workflow registry 只保留版本化
   规划元数据、资格判断及只读展示；无运行时消费者的图构造器及其强制注册要求已移除。
   模板 key/version/contract hash 不变，真实 Shot 图仍由 `execution/shot_pipeline.py`
   唯一定义，FinalFilm 内部图只负责成片渲染。不再维护未执行的平行图定义。
6. **creative_capabilities 与 access → creative 初始化依赖**：职责与 director 路径
   不完全一致；`access/projects` 对 creative_templates 的依赖仍需明确是应用层注入
   还是允许的初始化依赖。
7. **（已解决，编号保留）ShotReferenceIntent 旧导入入口已清退**：唯一类型定义与唯一导入
   入口均为 `contracts/shot_reference.py`；`production/reference_intents.py` 只保留
   `PURPOSE_TO_ROLE` 与 `compile_references` 实现，不再重新导出该类型；
   `production/workbench_execution.py` 与全部测试直接引用 contracts，
   `test_architecture_gate.py` 的旧入口等价性断言已改为中立合同保护（合同归属与序列化往返）。
   编号保留以维持其他文档的交叉引用，它不再计入未解决债务或 Owner 收敛顺序。
8. **Provider 对 execution/models 的事实依赖**：与对 production/runtime 业务的
   依赖应分别判断；在修改 MODULE_BOUNDARIES 规则前，不把现状自动宣告合规。
9. **shared 组合根**：shared/db 的事务上下文、shared/rls_scopes 的持久归属发现与
   model_registry 的全图注册是组合根性质；拆分职责没有消除 scope discovery 的域模型
   依赖，不能因为 shared 理想上是叶子层，就删除这些有消费者的基础设施。
10. **golden_project 是证明/测试种子**：已核对仅有两个 PG 测试消费者，迁至
    `backend/tests/golden_project.py`，测试资产保留。测试种子显式建立审片事实再通过正式门，
    不再从生产模块提供绕门 fixture；两条 production → director 豁免随迁移移除。
11. **实验分支身份**：当前 DTO/ORM/计划统一为 `experiment_branch_id`，不保留旧字段别名。
12. **Director 对生产应用与事实的依赖**：assistant context、proposal Apply、runtime
    delegation/domain_tools/reconcile/start 和 wakeup 直接消费 Production 的授权、计划、
    receipt、facts 或 ORM。应由注入的 typed application/fact ports 收敛，保留单次授权、
    同锁计划复核、显式 Apply、事务与恢复；不能另建 Director 生产事实库。
13. **领域应用服务读取生产事实**：`assets/from_artifact_service → execution.models`、
    `assets/scene_service → production.models`、`editing/timeline_builder → execution.models`
    分别验证 Artifact、读取影响的 ExperimentBranch、读取 Formal 媒体。需明确应用/事实
    查询边界，保留归属、可用性、幂等和 Editing 不改写生产事实的约束，不能放宽 domain 方向。

上述是物理包中的真实差距。Backend API / Worker 标签拆分仅纠正入站分类，未扩大 import
允许集，也不能证明应用职责已全部分离。`api/v1/worker.py` 的 `/worker/tick` 仍是
development + worker token 限定的同步调试入口，经同一 WorkerRuntime/生产链执行；
其保留或退役须单独决定，不能把“生产环境拒绝”表述成“入口已删除”。

收敛优先级（Owner 已定）：问题 2 → 问题 3（text_transport 端口化）→ 问题 9（shared
组合根分类）→ 问题 6（domain→creative 初始化依赖）→ 再逐步清剩余
`architecture-baseline.json` 豁免。

**待决设计与清理范围：** CreativeIntent 的历史平铺字段方案、Creative 目录搬迁、
Model Adaptation 的物理归属不是已批准迁移任务。现有编译、冻结、命令和请求各有职责；
只有具体用例证明重复事实、越界或缺失行为时，才提出相应迁移及消费者回归方案。
普通测试、文档、缓存清理不得据此创建新 DTO、空壳应用层、端口或第二份状态。

### 治理专项任务的执行边界

主 Agent 独占权威文档、baseline、构建与 CI；下表是尚需独立验收的切片，不是完成记录。
任务开始时重新核对消费者和工作区，不能把表中路径直接当作删除清单。每个切片仅回滚
自身代码与对应基线变更；不回滚迁移数据、不重放旧执行、不删除原始证据。

| 顺序/任务 | 专项可写范围与目标 | 不可改变的边界 | 最小验证与完成标准 |
|---|---|---|---|
| 问题2：Save失效传播 | `workbench/shot_service.py`、明确的应用编排/端口及直接调用测试；移除对 DirectorTurnService 的直接依赖 | 同事务、权限、expected version、stale revision、失败回滚 | `test_director_turn_service.py` 及对应 API/PG 并发回归；原边消失、无新增边；Full 由协调者在整合候选上执行 |
| 问题3：文本端口 | `director/text_model.py`、`text_transport.py`、中立文本DTO及实现注入；先提出具体所有权方案 | 模型/连接精确身份、未知提交不重放、错误语义、测试 seam | 现有文本调用/网关/Director恢复单测与 PG；Protocol、DTO、构造同时解耦，不保留旧转发别名 |
| 问题9：组合根分类 | `shared/model_registry.py`、`rls_scopes.py` 及其进程初始化消费者；写前固定所有权方案 | ORM注册完整、RLS、不信任队列声称的归属 | Alembic metadata、Worker recovery、跨租户 PG；不能仅搬目录放行 |
| 问题6：创意初始化 | `access/projects.py` 与应用层初始化输入及对应测试 | Project/Profile 原子创建、归属、编译/冻结版本 | Project/Creative初始化单测与事务失败回归；不复制模板/编译规则 |
| 媒体底层审计 | 先只读 `execution/composite_media.py`、`media_io.py`、`production/timeline_renderer.py` | 镜头复合与时间线渲染职责、Formal、源 Artifact | 比较超时/取消/临时文件/probe；无等价证据则 KEEP；获具体写权后跑真实FFmpeg集成 |
| 测试/夹具治理 | 指定业务模块的现有测试与fixture，先交行为/风险覆盖对照 | 用户门、幂等、RLS、恢复、未知提交等独立风险覆盖 | 先证明重复断言等价，再合并；按 DEVELOPMENT 容器定向命令及受影响PG/E2E，不按文件数验收 |
| 配置/脚本审计 | 只读 Compose 角色环境及指定脚本的调用者/副作用；修改提案交主Agent | 不合并数据库/队列、不放宽ACL、不删除卷、不绕过真实调用授权 | Compose解析后语义对照、`test_compose_contract.py`、网络guard和必要集成；孤立名称不是删除证据 |

实际可运行命令取自 DEVELOPMENT、package/pyproject 与当前质量容器，禁止虚构已不存在的
fast jobs。专项 Agent只执行本切片聚焦回归，主 Agent按 DEVELOPMENT 的实际影响选择整合验证；
仅在系统性风险或正式 CI/发布合同要求时执行完整门。
新增豁免、改变宪法/分支保护、改变付费授权或不可逆数据操作，须按当前 Owner 边界另行决定。
上述架构切片与细粒度资产清理分开分配。一般清理不要求先消除全部 baseline 债务，
也不授权专项 Agent 改权威、改门禁或“修成通过”。只读审计、测试增删和结果保留条件
统一引用 DEVELOPMENT，不为每个专项建立一份重复规范或验收报告模板。

<a id="director-agent-sequence"></a>
## 5. Director Agent 的依赖顺序与当前范围

当前已在 LangGraph 上增加 API 同步 Agent 工具循环：消息工具协议、七个领域读取、
单镜头提示词待采纳提案、Skills 冻结上下文、独立控制与调用审计已接入。
P2b 当前媒体能力检查和纯编译预览通过中立端口接线；上下文完整组压缩及工具中断审计已接入。
任意文本模型目录工具、其余提案类型、P4 自动交接、ThreadSummary 与 MCP 尚未实现；
下表是完整扩展合同，不能整体标记完成。现状与目标合同统一见
[DIRECTOR_RUNTIME](DIRECTOR_RUNTIME.md#director-agent-target)；模型能力查询、无副作用
编译预览与生成快照已有授权 service/API，可复用，不重建同名能力。

| 顺序 | 交付范围 | 独立验收与退出边界 |
|---|---|---|
| P1 类型合同 | 既有 TextModelPort 增补 generate_turn；中立消息/工具/结果 DTO、ToolRegistry/Executor、LiteLLM 归一化；无迁移与 loop | call_id/usage/stop_reason 往返、非法 JSON/extra/工具名/version/scope/超大结果拒绝，旧 structured 调用回归；新接口未注册生产 |
| P2a 只读循环 | API 同步 message + GET/stop、Turn/thread 关联、lease/control、工具审计与 RLS；复用 Project、Scene/Shot、Asset 读取 | 不同模型工具序列、错误反馈后纠正、上限/取消/重启/未知提交/压缩；零生产事实写入；停新受理仍保留审计读取 |
| P2b 模型工具 | 对现有 ModelInspectionService、compile_preview、冻结快照增加工具接线 | 精确 revision、ordered references、native 参数正负测、语义 hash；零 Provider HTTP/NodeRun/Operation/token 写入；合同通过不等于账号/传输就绪 |
| P3 提案 | 复用 proposal_creation/service/typed commands，仅创建 Proposal | 真实 ID、幂等、stale/跨项目/非法 operation 拒绝；超时查 receipt；Apply/部分接受/拒绝仍归用户，撤下工具后提案仍可处理 |
| P4 Workflow 交接 | 接受后独立委托，创建关联的 Workflow Turn，复用现有授权/稳定 command_key/事件与 LangGraph | 一次授权最多受理原命令；乱序/重复事件、stop race、fencing、Worker 重启与未知提交无额外 Create；Manual 不依赖导演运行 |
| P5 摘要与创意指导 | 有来源/版本的 ThreadSummary，复用 Skill/Style/Creative 编译体系 | 过期/权限变化、token 上限、工具对齐、用户优先级；关闭摘要仍可实时读 Formal/模型，不撤已保存事实 |
| P6 可选 MCP | 确有外部需求时加入 client/adapter、显式 server allowlist、namespace/version | 恶意 schema/提示注入、工具变化、超时/断连/重复调用、路径和出网限制、脱敏；禁用外部服务不影响内部读链 |

不提前创建表、API、目录、wrapper 或第二套模型日志；不把规划中的文件清单当成已存在接口。
实际代码切片按 [DEVELOPMENT](DEVELOPMENT.md) 验证，API/数据变化增加生成客户端和 PG/RLS，
恢复/队列变化增加相应集成；已建立的质量门不削减。模型生命周期调整另按
[MODEL_PROVIDER](MODEL_PROVIDER.md) 的资格、来源和冻结身份规则执行，不在 Agent 工具接线中自动换模型。

## 可重复核查与门禁

先构建当前源码的 quality image，再运行已有信息性扫描：

    docker compose -f docker-compose.quality.yml build backend-quality
    docker compose -f docker-compose.quality.yml run --rm --no-deps backend-quality python scripts/arch_import_scan.py --matrix
    docker compose -f docker-compose.quality.yml run --rm --no-deps backend-quality python scripts/arch_import_scan.py --violations

上述两个模式只报告 import 结构，退出 0 不代表不存在架构违规或产品缺口。
`arch_import_scan.py --check` 则由 backend 完整容器门强制：当前结构与逐边债务基线
比较，拒绝新增越界依赖和过期豁免。基线不是放宽依赖方向的许可，详见 MODULE_BOUNDARIES §六。
静态图也不能独自证明反射、注册、HTTP、Worker 或仓库外调用已不存在。

现有硬门分别负责：canonical-surface 禁止已退役入口与归档模型回流；Provider
权威 map 检查旧 Adapter 缺席和替代实现存在；OpenAPI generated client 检查契约；
PostgreSQL metadata/CHECK/enum 与 RLS 集成测试检查迁移和隔离；完整容器门见
DEVELOPMENT.md。上述检查不能用修改错误期望或仅靠文件数量下降替代。

<a id="creation-improvement-contract"></a>

## 6. 主链工程约束与回归基准

机构版适用规则见[架构宪法](CANONICAL_ARCHITECTURE.md#institution-scope)，交付顺序与当前进度见[机构版执行状态](implementation/EXECUTION_STATUS.md)。
下列工程约束和回归覆盖用于机构版复用的创作主链。发布候选按[机构版验收矩阵](implementation/TEST_EVIDENCE.md)的 T15、T16 及 [V1 发布条件](V1_STATUS.md)验收。

### 6.1 API、数据与模块约束

1. 沿用 ProviderConnection/Revision、ModelManifest、ModelBindingResolver、WorkbenchExecutionPlan、
   CompiledImageRequest/CompiledVideoRequest、NodeRun/ProviderOperation/Artifact；不新建平行模型注册或任务体系。
2. 连接多实例改动必须前向迁移并更新查询、RLS、缓存键、默认选择及冻结引用；不能只删唯一约束。
   历史冻结计划保持原始解释；不能唯一回填的绑定停止执行并要求明确重绑，禁止按名称猜测。
3. 预览采用 Provider 编译结果的安全投影；服务端私有模板/请求与公共响应分离。
   只有鉴权材料和契约明确允许的短期传输值可晚绑定；参数、模型、参考内容不能二次变化。
4. 平台可用模型、项目默认值和单次任务选择都由同一模型解析规则核对，冻结本次执行身份。
5. 动态分镜使用已有对象的播放投影；剪辑预览使用既有 EditSession 草稿与共同时间映射。
   最小实现不增加服务端生成 preview 的收费入口；如后续需要生成持久预演媒体，另经现有 Runtime 设计。
6. 新增读字段与错误详情从 Pydantic 导出，重新生成客户端；不得手写第二份 DTO。
   HTTP 与数据库具体扩展分别按 API/DATA_MODEL 的目标节落实并补集成验证。
7. 数据库迁移不能暗中轮换 Key、解密回填明文、修改历史 ProviderOperation、清除未知提交、重写 Formal。
   数据备份、迁移与部署仅在目标环境得到明确授权后执行；本合同不是授权记录。

### 6.2 跨域行为回归

以下判据定义主链回归的可观察行为。
每条结果必须记录：候选与环境、输入 fixture、操作、观察值、预期、结论、证据位置、
自动/人工、是否外部付费。失败写出复现步骤；未运行不得写通过。

| 编号 | 对应目标 | 输入与操作 | 通过条件 | 验证与费用 |
|---|---|---|---|---|
| AC-01 | 全部 | 隔离候选上核对前端构建、API/Worker、迁移和 Git 来源 | 被验收内容身份一致；不一致则停止归因/验收；旧证据复用有精确等价边界 | 自动元数据；无 Provider 费用 |
| AC-02 | PR-01 | mock 端点分别使用根路径、`/v1`、尾斜杠、合法自定义前缀；执行目录发现 | 发现与调用的 endpoint resolver 一致，无重复版本路径；探测不发生成 POST，不产生 NodeRun | 自动 HTTP 记录；离线 |
| AC-03 | PR-01/07 | 空间 A 配两条同协议连接且模型同名，另建空间 B；分别选择、刷新、轮换/禁用 | 调用固定在所选 connection/revision；不采用同名 env 或其它空间凭据；旧预览失效；越权读取/写入拒绝 | 自动 API+PostgreSQL+UI；离线 |
| AC-04 | PR-01 | 返回混合 text/image/embedding ID、空目录、404、不合法响应、401/403/429、超时；手工输入未知 ID | 类别、鉴权、目录支持和可执行能力分别回显；错误分类可恢复；未知合同不自动冒充支持；手工已知合同路径可保存 | 自动+人工文字核对；离线 |
| AC-05 | PR-01/02 | 核对平台可用模型、保存项目默认值，再为本次任务更换模型并重新预览 | 项目默认值保持原值；运行使用本次确认的冻结身份；模型缺失或不可用时拒绝提交 | 自动 UI→API；离线 |
| AC-06 | PR-02 | 为每个受支持操作提供合法、边界和不合法参数/引用组合 | 范围/互斥/必需引用均执行服务端校验；硬参数不只拼进 prompt；unsupported 阻断、approximate 明确确认 | 自动 contract fixtures；离线 |
| AC-07 | PR-02 | 从 UI 查看最终请求、确认生成，mock runtime 捕获发出请求 | 原文、转换后 prompt、参数、模型、引用与冻结快照一致；允许晚绑定项逐字段列举；预览/日志无 Key/签名凭据/二进制 | 自动完整调用链；离线 |
| AC-08 | PR-02/07 | 预览后依次修改 prompt、时长、模型、Key、引用、合同版本、镜头版本 | 旧指纹全部拒绝且零 create；重新预览才可提交；重复提交同操作只建一次；明确再次生成有独立身份 | 自动 API/并发/恢复；离线 |
| AC-09 | PR-02 | 一次不润色直接编译，一次显式请求 LLM 优化，一次 LLM 输出不合法 | 直接编译不调用 LLM；优化先有提案与差异，未 Apply/Save 不影响执行；无静默重复优化或丢参 | 自动 mock 文本服务；真实润色另授权 |
| AC-10 | PR-03/07 | 1440×900、1280×720、1024×768；键盘完成模型选择、镜头编辑、候选比较、审片 | 单一主导航和局部主操作；画布/关键操作无横向溢出或遮挡；焦点可达与返回；诊断字段不占普通首屏 | DOM/可访问性/布局断言+人工体验；离线 |
| AC-11 | PR-04 | 固定样片已有关键帧、保存时长、字幕和可选音频，播放/暂停/跳镜；再保存时长或引用修改 | 播放顺序、累计时间和选中媒体一致；缺失显式提示；Save只写目标对象并使旧投影失效；播放/投影重建不发生产命令或改变正式指针 | 自动播放状态/网络断言；离线 |
| AC-12 | PR-03/05 | 当前镜头切换候选，查看相邻镜头首尾、角色引用，采纳导演建议 | 对照始终绑定真实对象/版本；缺证据为未评估；建议先入草稿且显示差异；不能自动放行一致性 | 自动关联+人工检查；离线 |
| AC-13 | PR-05/07 | 给指定候选标时间码问题；建立修改方案；生成测试候选、批准并设正式 | 影响范围和整镜/局部能力清楚；旧 Artifact 不变；仅指定正式指针变化；失败不先报成功；下一修复步遵循前一步审核门 | 自动完整命令链；mock，真实修复另授权 |
| AC-14 | PR-06 | 正式片段组成 20–30 秒时间线，调整顺序、入出点、现有配音及片段配音音量、字幕；保存导出，再制造409 | 预览和导出采用同一时间语义/来源；支持集合内硬切/裁切边界误差不超过输出一帧，字幕时间一致到毫秒序列化精度；音轨无截断/漂移；完整解码MP4；409保留草稿 | 自动浏览器+真实本地FFmpeg；不调用模型 |
| AC-15 | PR-07/08 | 多个远端任务长期running、重启worker/dispatcher、丢响应、到取消边界 | poll不占本地编码槽；同一个远端任务恢复零新create；未知提交不自动重试；重复回调/轮询不重复产物；取消状态诚实 | 故障注入/队列集成；离线 |
| AC-16 | PR-01/07 | 从旧schema迁移含两空间、绑定、历史计划、已完成与未知任务的fixture | 前向迁移成功且alembic check通过；原始身份/凭证/历史/正式指针不变；歧义绑定被明确阻断；不能靠清表通过 | PostgreSQL迁移/RLS；离线 |
| AC-17 | PR-08 | 固定资源基准、隐藏页签、长远端等待、流式大媒体下载、单次编码；Proxy开/关两配置 | 满足RT资源约束及本节基准，隐藏面板无无关轮询，关闭本地 Proxy 后已配置的媒体执行仍可用，文本停止受理，报告各进程峰值 | 本地可复现基准；mock媒体服务 |
| AC-18 | R33–R35 | 对机构版三类作品分别完成创作与交付，核对一次局部修改前后的版本 | MP4 可解码，字幕与对白时间正确；范围外正式结果保持原版本；逐镜头要求、连续性与故事可理解性由人工评审；Owner 确认作品及已知限制 | T15/T16；真实调用按当前逐操作授权 |

AC-14 的视觉预览与导出允许编码压缩、浏览器字体栅格化差异，不允许顺序、对白、字幕内容或时间映射差异。
不支持的高级效果必须明确显示预览覆盖范围，保留原数据与导出语义；既有 crossfade 的 FFmpeg 回归仍须通过。

<a id="creation-resource-baselines"></a>
### 6.3 资源与体验基准

这是开发目标基准，**尚无本合同的实测通过结论**。环境固定 Docker 分配 4 vCPU / 8 GiB、SSD、
项目锁定容器依赖与 Chromium；使用 1440×900 桌面视口，同机隔离 mock 服务；不计第三方排队耗时。
证据记录实际 OS、CPU、容器限制、版本、视频编码与缓存状态；不满足基准环境时单列结果，不冒充达标。

| 负载 | 目标 / 断言 |
|---|---|
| 100个镜头、300个Artifact的列表 | 首屏分页不超过50条，视频不整批预加载；暖态本地列表/详情与纯编译预览30次请求的p95≤2秒，不包含用户选择的LLM优化/媒体上传 |
| UI切镜头/打开已缓存检查器 | 至少30次交互，从输入到当前对象界面更新p95≤200ms；未缓存媒体可显示加载状态，不能等待全片下载才响应 |
| 6镜头、30秒、720p动态分镜/支持集合剪辑 | 全部源媒体缓存后，播放/暂停/跳转30次p95≤1秒；顺序/时间映射通过AC-11/14；不要求移动设备专业编辑性能 |
| 隐藏实验/高级/批量面板 | 初始不读取面板专属资源；推进60秒测试时钟仍无该面板轮询；共享项目摘要/SSE心跳不计违规；重新打开按失效状态补读 |
| 4个远端视频等待+1个本地编码 | 远端poll占本地编码并发槽数量为0；本地空闲时编码能在一个已配置调度周期内取得执行资格；不扩大Provider create数 |
| 单次256MiB流式视频传输 | 下载/上传阶段相对该worker暖态RSS增量≤128MiB，不包含解码/FFmpeg进程；边传边校验，超限/中断清理仅本次临时文件 |
| 本地编码与连接并发 | 默认本地编码最多1个；连接提交默认最多1个且可按Provider合同配置；多进程合计不越界；额外任务可观察地排队 |

记录 Proxy 可选模式的冷启动、空闲和峰值占用，不在缺少实测前承诺全栈固定内存或节省百分比。
上述目标如需改变，须先说明硬件/负载或设计依据并修订需求，再评估验收；不得看到失败后直接放宽断言。

<a id="creator-workflow-delivery"></a>

### 6.4 创作者关键节点

#### 需求、设计与职责

| 需求 | 设计权威 | 写入事实与用户门 | 回归范围 |
|---|---|---|---|
| 镜头参数四层化 | UI-05、MP-05、DATA_MODEL 的镜头生成设置 | Shot 设计；Save | 接入同一 schema 表单、继承/覆盖、模式切换及服务端校验 |
| 本次发送核对 | UI-06、MP-06/07、API 的最终请求 | 保存草稿→冻结计划→显式确认→NodeRun | 原文/编译/参考比对、安全参数投影、合同允许覆盖、精确指纹与命令幂等 |
| 连续性质检 | UI-08/09 | 既有批注→修复意图→另行确认执行→Review/Formal | 四区证据、叙事对照、三态人工清单、精确目标及修复范围 |
| 动态分镜试听 | UI-07 | 只读播放投影；正式时长调整仍 Save | 既有对白音频、共同时间映射、可寻址时间尺、缺素材定位及快捷键 |
| 剧本提案树 | UI-13 | StoryProposal→显式 Apply | 分集/场景/镜头树、原文对照、分场/全部采纳及依赖校验 |
| 剪辑源更新 | UI-10 | EditSession 本地草稿→Save→另行 Export | 复核已有替换能力，保持其它 Clip/字段，处理短源、来源竞态与返回上下文 |
| 共同恢复 | UI-11 | 本地 patch 不是正式事实；冲突比较后再 Save | 同标签页镜头草稿恢复、三方比较、迟到响应隔离与未知提交对账 |

模块接口围绕用户任务收敛：前端只拥有编辑草稿、展示和明确动作；Production 只从已保存
事实构建计划；Provider Compiler 返回同一次编译的私有语义请求与公共安全投影；Worker
仅发送已冻结内容并晚绑定明确传输槽。读取 schema、诊断编译与执行资格继续各自有准确含义，
不新增并行 Registry、请求编译器、批注库或播放生产实体。

一次镜头生成的确认流程为：编辑草稿 → Save → execution-plan → 展示/接受必要近似并重展示 →
用户确认 → 受理前精确校验 → 冻结到 NodeRun → ProviderOperation → 候选。
任一输入或身份变化回到待保存/待预检，确认失效；响应未知转入原命令观察，不能回到自动提交。

<a id="creator-workflow-acceptance"></a>

#### 验收输入、用例与硬断言

- 剧本 fixture：约 500 字、两场、两角色、四条对白及至少四镜头，含新父级、修改及独立删除项；
  显式包含一对同显示名但不同 Asset ID 的角色用于消歧断言；包含孤儿场景用例（未采纳父集依赖时显式阻断）。
  剧本树和媒体分别使用固定 fixture。媒体使用一个场景、两角色、四镜头、合计 24 秒。
- 媒体使用长度、时间基、内容 hash 已知的固定图片/视频/对白音频；对白音频固定为已知起止时间戳与发音波形的
  标准格式（44.1kHz WAV/AAC，2.0 秒），用于精确断言局部时间同步偏差 ≤ 100 ms；分别提供齐全、缺画面、
  缺音频、短视频、短替换源、错误服装版本与读取失败变体。既有成功候选和 Formal 明确区分。
  不使用产品 demo 身份或真实 Provider 调用补 fixture。
- 模型 fixture 至少两图片、两视频合同，覆盖不同数值范围、枚举类型、默认、必填、条件/
  互斥、不可写字段；至少一个合同声明 prompt_override 槽，至少一个合同不声明该槽；包含一个固定 5 秒视频合同
  以验证时长强制覆盖时的锁定只读与服务端阻断。确切控制以各 fixture 声明为准，不假装所有模型均有 Seed/运动参数。
- 故障 fixture 注入 409、断网、迟到响应、存储失败、来源变更、受理后响应丢失及未知提交；
  Provider 适配器捕获最终 body、创建次数与冻结身份，页面网络记录区分读取和写入。

| 用例 | 操作与必须通过的断言 | 追踪与证据 |
|---|---|---|
| TC-01 剧本与资产 | 预览树和原文→单场采纳→采纳剩余→绑定角色并用 @ 编写提示词；层级、摘要、数量正确；新父级依赖显式展示；只写准确选择集合；原文/删除操作可见；重复 Apply 不重复写，409 不自动覆盖；未包含新父级分集时采纳场景被明确阻断并提示依赖缺失；@ 唯一指向版本/Artifact，同名角色歧义或失效引用拒绝预检 | UI-13/UI-05；AC-10/12；DOM、Apply 请求/回执与绑定身份断言 |
| TC-02 参数与本次发送 | 两图片/两视频分别编辑合法/边界/非法值、清空、显式 0/false、恢复继承、切模式/模型→Save→打开抽屉→合法覆盖→保存重校验→确认；非法字段在服务端拒绝且零 create；原始输入保留；无 prompt_override 槽的合同不渲染覆盖控件；固定 5s 合同上尝试修改请求时长被阻断且控件只读；展示参数与最终 wire 逐字段相同；仅声明传输槽可差异；预览/刷新零 NodeRun/ProviderOperation/LLM/上传；unsupported 阻断，近似接受后重新展示新指纹 | UI-05/06、MP-05–07；AC-06–09；真实业务调用、冻结快照与 mock wire 对照 |
| TC-02 失效与幂等子项 | 分别改变原文、参数、时长、画幅、模型/模式、连接/Key 修订、引用/内容 hash、合同/Compiler/Shot 版本；旧计划受理失败且零 NodeRun/排队/create；晚到预检不能放行；双击/同命令回执恢复只受理一次；明确再次生成即使计划相同也有新命令身份；接受近似期间变化也必须重看 | AC-07/08/15；API 并发、版本与请求计数；含受理后丢响应和未知提交 |
| TC-03 连续性与修复 | 注入服装不一致候选→比对相邻采样帧和绑定参考→标问题与时间点→创建阻断批注→查看修复范围；参考版本/叙事准确，静帧不冒充末帧；清单三态，切候选不带旧结论；批注绑定精确 Artifact/NodeRun；不支持局部编辑时明确整镜替代、操作数和费用已知/未知，另行确认后才执行；新结果仍待审与 Formal | UI-08/09；AC-12/13；对象/时间码/请求断言及人工问题识别 |
| TC-04 分镜试听 | 播放/暂停/拖尺/跳镜/选择候选/快捷键→缺画面定位；顺序和累计时长一致；既有音频同步，稳定播放后局部时间偏差≤100 ms；缺音频明确无声，短视频保持范围可见，读取失败不当缺失；定位先停播；输入控件不被快捷键劫持；隐藏/关闭/离开后停声；无生产写入/隐式 TTS/Formal 修改 | UI-07；AC-10/11；原生媒体事件、时间/音源/生命周期及网络断言 |
| TC-04 剪辑与成片子项 | 返回原 EditSession/Clip→发现新 Formal→对照替换→调裁切/音量/字幕→Save→Export；只改选中 Clip 的合法来源，保留其它字段/Clip/生产血缘；来源竞态拒绝、短源必须明确重置或取消；改草稿不写 Shot；真实本地 FFmpeg 导出的 MP4 可完整解码，支持集合内切点/时长误差≤1/输出 fps 秒，SRT 时间数据误差≤1 ms；音频无意外截断或漂移 | UI-10；AC-14；editing-roundtrip、timeline/audio 回归及 ffprobe/解码/字幕证据，不能只用 mock 导出 |
| TC-05 断网与版本冲突 | 脏镜头草稿→离线 Save 失败→联网且无自动写入→服务端并发更新与显式 Save 竞态得到 409→同标签页刷新→恢复→逐字段选择→再次 Save；原文、参数、允许的覆盖及必要基线保留；不串用户/空间/Shot；服务端不同字段不被旧请求抹掉；新版本仍需验证；部分 Save、存储失败和晚响应准确反馈；恢复不自动 Generate/Save/Formal/Export | UI-11；AC-08/10/15；sessionStorage patch、版本/输入/网络断言；不是直接修改 expected_version 重发 |

固定桌面视口及 200% 缩放沿用 UI-12，时间线内部滚动不能造成整页横向溢出；抽屉焦点、
关闭返回、键盘等价和错误可访问性与功能同时验收。播放性能复用 §6.3 的缓存条件和 p95 基准；
100 ms 同步阈值是本方案的目标断言，不能写成当前已测性能或实际扬声器延迟保证。

<a id="institution-transition"></a>
## 7. 机构版转型目标与现有边界

目标由 [PRODUCT 机构版目标](PRODUCT.md#institution-product) 定义。此节记录长期差距与
实施依赖，不是验收报告。外部总方案中的 Node.js 后端和 LangGraph 待选假设不适用于
当前仓库：后端使用 Python/FastAPI，Director 使用 LangGraph；保留这两个边界，不为
重做选型增加第二套 Runtime。代码位置是审计入口，存在代码不等于通过机构场景验收。

| 能力 | 处置 | 当前代码证据与差距 | 必要验证 |
|---|---|---|---|
| 多轮 Agent 工具调用 | EXTEND | `director/agent_harness.py` 已有有界 LangGraph loop，`agent_service.py` 有 Turn/调用回执；当前工具主要为读取和镜头提示词提案，缺机构研究工具及长期主 Run 监督 | 错误反馈、限额、取消、拒绝后停止、重复请求回执 |
| 工具策略 | EXTEND | `agent_tools.py`、`agent_audit.py`、`api/director_model_tools.py` 管理 schema/scope/版本及安全回执；尚无项目资料云端外发许可模型 | scope 拒绝不可纠正绕过；所有实际出口覆盖与撤销竞态 |
| 用户门与生产委托 | REUSE / EXTEND | `proposal_commands.py` 验证对象版本，`runtime/delegation.py` 绑定用户授权和冻结计划；自然语言 Turn 与委托 Turn 尚需统一监督关联 | 过期、版本改变、未知提交、重复委托和恢复不新增生产 |
| MasterRun / BusinessFlow | NEW / EXTEND | 持续目标与跨Turn业务步骤尚未实现；旧workflows目录混合模板/生产读模型/创意规划，按O2/O3分类改名；仍交唯一Production Runtime | 当前计划/retain资格、局部失败保留、受控并行、中途变更和恢复 |
| 项目资料与研究 | EXTEND / NEW | `assets/source_parser.py` 提供本地原文定位提取；ProjectFile/Revision、HTTP上传与dispatcher处理循环已接入；完整格式/研究修正/语义结果与机构界面仍缺失，不能将原文提取视为研究分析 | 文件版本、解除关联、跨项目隔离、用户修正优先、旧任务拒绝；真实格式样本及未支持结构反馈 |
| 专业 Skills | EXTEND | `creative_capabilities/agent_skills.py` 冻结现有方法上下文，不授予权限；补研究方法、输入输出验证与允许工具交集，不能把静态 prompt 当执行引擎 | 未选 Skill 不激活、不能扩权、来源约束 |
| 公共生成资产 | EXTEND | `AssetVersion` 是项目内不可变版本；不能将其直接去掉 project 限制作为公共库。需要实例内共享引用、来源限制与项目变体 | 采用后入库、固定版本、私有原件不可读、限制传播 |
| 机构创作界面 | EXTEND | 复用当前项目与 Director/提案入口，新增资料与研究反馈；专业工作台不能冒充自然语言主导的机构闭环 | 上传—分析—修正—建议—确认—交付，失败/恢复/可访问性 |
| 三类作品与设备部署 | VERIFY | 复用现有生产链、Editing/FinalFilm 和 Compose；动画宣传片、单集、多集及 WSL2 实机均需独立场景证据 | 自动化回归、重启恢复、真实样本和人工作品评审 |

机构版先建立统一控制与外发安全，再启用真实资料研究；资料设计和合成原件/解析验证可先行。
资料纵向切片：原件存储与项目关联 → 本地文本解析/来源定位 → 逐文件后台
分析及可恢复失败 → 用户修正/版本并发 → Director受控读取 → 浏览器闭环。研究运行依赖BusinessFlow核心先行，见最终实施依赖。多模态解析
逐种启用，不支持的格式明确返回不可分析状态；未经许可不静默转云端。新增持久对象
必须同时有 RLS、迁移、真实 PostgreSQL 验证和 API 合同，不建立只有表名的平行事实库。

持续目标按O1复用DirectorTurn、ToolCall、RuntimeControl、唤醒与生产回执身份，新增目标/计划/业务步骤关系
已有DATA_MODEL与DIRECTOR_RUNTIME目标合同；实现仍未完成。Checkpoint仅保存执行快照和业务引用。
新付费 Create 仍要求当前明确授权；模型切换不能重写已提交任务身份。回滚代码与数据库
迁移须分开验证，不以重新提交旧生产操作作为回滚。整体完成以三类作品、资料格式、
权限/并发/恢复及目标部署验收为准；本节的 REUSE 分类不代表该能力已完成最终验收。

## 8. 机构版全量追踪与实施处置（D8设计基线，未实施）

本节把D0历史追踪回填现有架构差距权威，不创建第二份宪法。产品正文归PRODUCT/CREATION_FLOW，
数据归DATA_MODEL，接口归API，工作台归FRONTEND_WORKBENCH；测试文件/批次分别归
[TEST_EVIDENCE](implementation/TEST_EVIDENCE.md)与[MASTER_EXECUTION_PLAN](implementation/MASTER_EXECUTION_PLAN.md)。
表内实体/表/API为目标落点，不表示已建表或运行通过。当前实例Schema未知仍是I0硬准入，不伪造D0严格通过。

### 能力处置及事实层次

HEAD与原工作区未提交差异的精确身份在唯一EXECUTION_STATUS记录；本表不把原dirty成果记成本任务代码实现。

| 领域 | 处置 | 真实文件依据与理由 | 当前事实层次/实施目标 |
|---|---|---|---|
| 项目/分集 | EXTEND | access/models.py、projects.py、assets/models.py已有Project/Episode；缺work_type/目标及跨集会话合同 | 既有为HEAD；机构列/约束/API为未实施设计 |
| 原件/提取 | REUSE / EXTEND | assets/project_files.py、source_parser.py和api/v1/project_files.py已有私有原件/版本/本地原文 | HEAD已接入；完整七格式、快照/新定位/资源恢复待实现，测试定义不等于格式通过 |
| 研究/知识 | NEW | 当前没有ResearchResult/Knowledge持久能力；D2/D4/D7要求独立事实/来源/修正/发布 | 27新表清单相关子集和新API均未实施，不复用Asset表假装知识库 |
| 公共资产 | EXTEND / NEW | AssetVersion/Artifact当前同项目；from_artifact/version_service及引用/令牌消费者已核对 | 现有链REUSE；Publication/Link/用途限制/窄权限与E05回执NEW，原版本/产物所有权不改 |
| Director/Harness | REUSE / REFACTOR / EXTEND | agent_service/harness/tools、runtime/control/executor已有；同步/长锁/旧Agent租约与统一异步目标有差距 | HEAD事实；受控Worker/短事务/epoch/checkpoint隔离待实施；O6不授权提前删旧租约 |
| MasterRun/BusinessFlow | NEW | 现有Turn/Invocation/Tool回执不足以表达持续目标与跨Turn业务步骤 | 新Run/Plan/Receipt、Flow三表是不同事实；不复制NodeRun/Artifact，不新Runtime |
| 生产链 | REUSE / EXTEND | production/execution现有Graph/NodeRun/Operation/Artifact；非空node_run_id唯一；当前commands/grant仅Shot | 保持0..1与原身份恢复；E07补asset scope/授权及原命令入口，FFmpeg沿原Operation，不改正式归属 |
| 旧Workflow命名 | REFACTOR / REMOVE | director/workflows混合模板/读投影/创意规划，API两条旧读路径和前端导航仍在 | 部分模板工厂清退为原工作区dirty；O2具体改名尚未实施。移除旧wire/DTO别名，不机械删不同含义的turn_kind |
| 模型/语音 | REFACTOR / EXTEND / REMOVE | model_profiles/两resolver语义不同，voice_config/runtime依实例TTS与edge-tts7.2.8 | E04项目唯一默认/单次覆盖/语音Binding待实现；删除活动Edge/旧默认消费者，保留历史冻结身份 |
| 外发 | REUSE / NEW / EXTEND | providers/egress.py是SSRF守卫，不是项目内容策略；真实Proxy路由需核验 | 新SourceUse/策略/目的地与原Invocation/Operation准入；无新外发Runtime，不新增金额预算 |
| 前端 | REFACTOR / EXTEND | React/AntD/路由/Query可复用，旧专业布局与N08/N10不符 | 业务src未重构；design/prototypes仅合成可操作原型。目标单一三栏、三级模型、独立知识 |
| Review/Editing/Export | REUSE / EXTEND | 既有Review/Formal/EditSession/Export；final_film.py含原未提交重构 | 明确区分HEAD与dirty；分集范围/准备授权/版本化交付待实现，不声称原样片就是机构验收 |
| 部署/备份 | REUSE / EXTEND / VERIFY | 当前Compose/WSL方式与maintenance脚本；单库/单桶和目标核验不足完整恢复 | E06为维护容器CLI选择；新模式/多库恢复未实现，实际机器/容量/备份效果待验证 |
| 测试/CI | REUSE / EXTEND / VERIFY | 现有quality脚本/镜像/CI为真实命令来源；CI本身有原dirty | 新16组/真实隔离旅程为测试计划；Full、真实Provider、目标机与作品质量均未通过 |

REMOVE只针对被新唯一实现替代的活动代码/DTO/wire/依赖；历史方案和既有执行数据不在普通清理范围。
涉及真实持久数据或不可逆迁移时先做保护与明确授权；不从“未发布”推导可以清空用户工作区。

### R01–R38设计追踪

API列为API.md中的唯一接口族/事件类型简称；完整字段/错误/版本规则不在本表重复。T组的实际文件与验收详见TEST_EVIDENCE。

| 需求 | 领域实体/数据模型 | API / Event落点 | 用户入口与权限 | 实施/自动化/最终验收 |
|---|---|---|---|---|
| R01 | Project/Episode；projects作品类型/目标/version、episodes | projects Create/Update/Read、ProjectChanged | 项目卡/概览；所选Workspace+Owner、CAS | I1/I7；T01/14/15；保存恢复/切换不串项目 |
| R02 | ProjectFile/Revision、SourceExtraction/Fragment | files/revisions/original；project.source.changed/extracted | 项目资料；私有Project RLS、原件hash | I1/I4；T02；重放一修订与原件版本可读 |
| R03 | SourceExtraction.processor_evidence/coverage、SourceFragment.locator | source-capabilities/extractions/fragments | 资料预览/定位；处理限额、本地处理、许可后才云 | I4；T02 media；七格式真实定位及超限失败 |
| R04 | project_files/file_revisions独立归属、原件存储hash | files上传/关联/解除接口 | 资料列表；跨项目不能共用分析/授权或泄露去重命中 | I1/I4；T02/13；同字节不同项目保持隔离 |
| R05 | FileRevision处理attempt、Flow/Turn/Invocation、Analysis清单 | analysis-preview/analyses、目标控制、analysis_published | 逐文件进度/失败恢复；O7基础与明确操作范围 | I2b/I6a/I4；T02/07/08；重启与迟到拒绝 |
| R06 | ResearchResult/Revision、Analysis.category_outcomes | research-results/revisions、analyses读取 | 文化研究六类；项目权限、AI不能写user_asserted | I4；T03；none/incomplete不伪造发现 |
| R07 | ResearchCitation→固定Fragment/Revision | research-revisions/source-fragments/original | 来源侧栏；源可用性/真实定位/用途复核 | I4；T02/03/09；可追原版、伪引用拒绝 |
| R08 | Result.current、不可变user/restore Revision | revisions/restore、result_changed | 研究直接编辑/恢复；CAS、原key回执 | I4/I7；T03/14；即时读回、冲突不丢稿 |
| R09 | Analysis结果清单与候选Revision/base | analysis-preview/analyses/accept | 再分析差异；不覆盖当前用户修正 | I4；T03/07；并发修正保留 |
| R10 | File.detached_at、历史Revision/Citation | DELETE files、source.changed | 解除关联；原件常规读取拒绝，历史不删 | I1/I4/I5；T02/03/05；限制与不可用区别 |
| R11 | KnowledgeEntry/Revision/SourceLink/ProjectKnowledgeReference | knowledge entries/revisions/withdraw/references；owner.knowledge.changed | 独立知识库；同owner跨Workspace、私有源不公开 | I4；T04/13/15；固定快照与跨owner拒绝 |
| R12 | Thread/Message/Turn、StoryProposal/Item | director messages/proposals/apply | 右侧讨论与中央故事；只生成候选、明确采用 | I7；T11/14/15；推荐理由/反馈不自动写正式 |
| R13 | ScriptDocument/Episode/Scene/Shot、ProposalItem | 既有script/story typed Apply、分集读取 | 故事与内容/分集；父子依赖、版本核验 | I7/I9；T11/12；无孤儿、旧提案拒绝 |
| R14 | Asset/Version/Reference、asset-scope Graph/授权、正式设定 | assets/execution-plan/executions、采用/引用与creative provenance | 人物/场景/素材分类；独立生成不造镜头、同名ID消歧 | I5/I8a/I7；T05/10/11/15；生成候选不覆写正式设定 |
| R15 | 原NodeRun/ProviderOperation/Artifact、AssetVersion | production历史/候选/资产版本读接口 | 中央候选和聊天结果卡；当前权限、未采用不公共 | I5/I8；T05/08/10；失败与候选可追踪 |
| R16 | Publication/Items、ProjectPublicAssetLink | 两采用入口/public-assets/links；owner.public_asset.changed | 公共资产；同owner、窄读取不开放私有源 | I5；T05/09；原子入库及固定版本复用 |
| R17 | Link、AssetVersion.base_public* | assets候选/变体与links PATCH | 项目变体；只改消费项目，不复制生产真相 | I5；T05；源版本/他项目引用不变 |
| R18 | SourceUseSubject/Revision、ArtifactSourceUse、Publication资格 | source-use/impact、withdraw/link detach | 使用限制/影响；撤销新使用、历史保留 | I3/I5；T05/09；先撤销零发送/在途不重提 |
| R19 | Turn/Invocation/ToolCall、Skill快照 | messages/tools/proposals、turn.changed | 持续Director；工具白名单/权限交集/有界调用 | I2b/I6；T08/11；拒绝后零调用、无第二Agent Runtime |
| R20 | MasterRun/Plan/ControlReceipt | create_goal、master-runs/plan/apply/controls | 目标与进度；合法origin、verify真实谓词 | I2；T06；跨Turn、普通问答无Run、终态不复活 |
| R21 | BusinessFlowInstance/Step/Attempt | business-flows/steps/attempts只读、typed计划 | 任务进度投影；固定定义/依赖、每attempt单回执 | I6a/I6b；T07；并行/部分成功/未知槽保护 |
| R22 | RuntimeControl、SignalClaim、checkpoint_ref/epoch、旧Turn租约 | 原runtime控制/旧Agent只读恢复协议 | 停止/恢复；按冻结state版本路由 | I2a/I2b；T08；短锁/断线/迟到/重启，未排空不删列 |
| R23 | 新Plan与flow_dispositions、原成功Artifact | plan proposal/apply、控制事件 | 修改意图/影响确认；retain/supersede不自动换已批准内容 | I6/I7；T06/07/11；旧成功保留、无隐式重做 |
| R24 | ContextBuilder读取固定研究/知识/资产/版本、Turn输入快照 | ui_context/media_parts、context失效读回 | 对话所选对象与约束；最小scope/来源许可/预算 | I4/I6/I7；T03/04/08/11；资料变化只提示 |
| R25 | Profile默认、Binding/Catalog/Manifest、Graph/NodeRun/Operation/Artifact、VoiceSpec | model-profile/recommendations/execution-plan/prepare-preview、配置事件 | 平台/项目/单次模型；无静默fallback、真实能力 | I3/I8；T09/10/15；三媒体真实协议/解码与独立真实模型验收 |
| R26 | Review证据/人工判断、Shot Formal、原Repair步骤 | 既有review/formal/repair受理与回执 | 中央审片/修改意见；判断和Formal分别确认 | I8/I9；T11/12/15；拒绝不采用、局部修复保留成功 |
| R27 | EditSession固定scope/timeline、Export/Items、render NodeRun | timeline Save/preview、prepare-preview/prepare/render、deliveries | 成片交付；保存与导出独立、scope/来源用途校验 | I9；T12；真实MP4/SRT、原版本/hash/血缘 |
| R28 | 原Proposal/Item、Production授权、各领域版本回执 | Apply/Save/Formal/Export/控制各原入口 | 明确范围与后果；旧批准/超范围拒绝 | I2–I9；T06/09/11/12/15；每门独立，研究不误套审批 |
| R29 | EgressPolicyRevision/Head、DestinationRevision、SourceUse、准入快照 | egress-policy/destinations/各预览和实际发送 | 项目许可/平台管理；O4分类、required_purposes全覆盖 | I3；T09；真实路由/漂移/撤销/拒绝零发送 |
| R30 | 原控制/操作/回执、Inbox/Wakeup/Outbox | requests/Turn/Operation GET、恢复控制/SSE resync | 失败/待核对；读原身份、禁止unknown盲重试 | I2/I3/I6/I9/I10；T06–13/15；Create计数不增 |
| R31 | Run/Plan限额与原调用/attempt事实累计 | messages limits、Plan、controls | 计划范围/受控并行；只收紧、未知不退次数 | I2/I6；T06–09；换Turn/计划不重置 |
| R32 | Auth/Owner/RLS、组合FK/不可变修订、审计快照 | 全部scope API、无敏感事件/日志 | 平台/项目边界；伪actor/注入/私有ID拒绝 | I1–I10；T03–09/13/15；真实受限PG及安全日志 |
| R33 | animation_promo Project、正式媒体与Project Export | 原项目/故事/生产/交付链 | 宣传目标/受众→作品；用户文化质量判断 | I8/I9/I10；T15/16；合成全链与真实宣传片分别证明 |
| R34 | single_comic Project、唯一Episode、固定交付 | 原分集/生产/交付链 | 单集完整故事/对白；局部修改新确认 | I8/I9/I10；T15/16；连续性、字幕和可读成片 |
| R35 | serial_comic、多Episode/共享设定、逐集EditSession/Export | 分集scope/deliveries、project_delivery predicate | 分集选择/整剧摘要；另一集结果不被覆写 | I8/I9/I10；T11/12/15/16；至少两集逐集验收 |
| R36 | 既有Compose/PG/对象存储/私有checkpoint/Proxy及备份bundle | 网关/健康/maintenance受控CLI | 浏览器；现有Windows/WSL2方式、受控恢复 | I0/I10；T13/16；实际安装/重启/完整恢复 |
| R37 | 单一三栏UI、Query事实、局部草稿、共享候选ID | 统一API client/生成DTO/SSE失效 | N08/N10入口、键盘/窄桌面、三级配置；无技术术语必经步骤 | I7/I10；T14/15；断网/冲突/刷新不串数据 |
| R38 | 唯一权威/候选SHA/镜像/测试证据（不是新业务表） | 原quality/CI/部署验收入口 | 仅实证完成，不把原型/定义当实现 | I10；全部T组+Full；同clean候选完整验收 |

本表每行均有设计落点；这些落点是否正确实现必须由未来T组及最终验收证明。I0真实实例不符设计假设时，
先记录差异并按权威修订，不静默删数据、换模型或降低完成范围。

### 输入与权威关系

CURRENT仍是唯一入口。v1统一方案原件、第三轮候选/修订、评审/独立审计与外部D0七文件是可追踪输入，
不是与现有权威并列的长期宪法。第三轮README明确所谓v2为候选组合，不虚构另有已批准v2文件。
O1–O7及N02–N10已回填对应权威；工程选择E01–E06由本次授权设计收敛，不冒充Owner逐项指定。
旧专业UI条款按现状标注，目标由N08/N10覆盖；ADR0008单一工作台/Quick退役保留，布局条款已注明替代。
旧多Operation示意、资料先于安全顺序、无项目模型/无常驻聊天目标、自动实施权限冲突已按真实约束及最新指令修正。
不能把被替代的历史设计建议、仅有测试定义的能力、HEAD或工作区dirty源码和实际运行通过混为一个状态。
