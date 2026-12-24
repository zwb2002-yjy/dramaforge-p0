# ARCHITECTURE_MAPPING — 当前代码到架构的映射

未发布阶段每项能力使用单一路径：Director Agent 使用显式 Python 循环，固定 Workflow 使用 LangGraph；媒体在用户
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
| director/runtime、turn_*、invocation*、inbox*、wakeup* | 有界导演编排、引擎身份、恢复与信号 | KEEP；Agent 使用应用内循环与调用回执，固定 Workflow 使用 LangGraph 等待；旧 Agent 图保留历史身份 |
| director/creative_capabilities、workflows | 创作意图、模板、能力规划及镜头执行模板 | KEEP；逻辑职责与物理路径的整理另见待决问题 |
| production/application、execution_plan、workbench_execution | 类型化业务命令、授权、冻结计划、生产受理 | KEEP；用户生成/修复不能改走底层队列 helper |
| production/models、service、formal_selection、experiment_service、repair_service | Graph、当前 ExperimentBranch、显式 Formal、分步修复 | KEEP；当前实验创建已统一，不复活旧轨 |
| execution、runtime | NodeRun 执行、ProviderOperation/Artifact 血缘、调度与恢复 | KEEP；删除 HTTP helper 不删除内部 Worker 能力 |
| providers | Catalog/Manifest、编译、供应商 Runtime、连接/凭证版本、逻辑模型选择 | KEEP；不将名称含 bridge/legacy 的活跃实现当成死代码 |
| consistency、delivery、editing | 审核证据、人工决定、导出、EditSession | KEEP；视频证据需补桌面消费设计，不因缺入口删除 |
| events、security、storage | Outbox/死信/事件、加密与审计、对象存储 | KEEP；无直接 UI 不代表无消费者 |
| contracts | 共享业务命令、事实和 Runtime 端口 | KEEP；不引入第二份领域事实 |
| shared | 配置、DB 会话等公共设施 | KEEP 活跃设施；应用授权归 access，ORM 注册归应用装配根 |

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
| `frontend/src/lib/api.ts` 的领域封装 | 各 feature 的真实业务消费者与通用传输混在一处 | 领域请求迁至各 feature API，调用方/测试直接更新；共享层只保留传输/CSRF/错误及通用读取 URL，不保留旧重新导出 |

视频设计尚未实现、存量数据需要单独保管，不能把本表解释成发布完成记录。除 video-frames 的设计与
存量数据处置外，表中的退役与迁移各项均已在当前源码落地（2026-12-13 核对）；对象列保留被处置对象的
原名称只为说明决定，不表示这些代码仍然存在。

## 4. 尚未解决的结构问题

以下是有真实调用链的结构债务，不是本轮自动获准的大重构。编号与
[MODULE_BOUNDARIES.md](MODULE_BOUNDARIES.md) / [PRODUCTION_GRAPH.md](PRODUCTION_GRAPH.md)
的交叉引用一致。

1. **（预留）** 宏观依赖方向与组合根边界总述；新债务先归入下条之一再开新号。
2. **production → director 越界**：多主体容量与提交门的纯合同已归
   `contracts/reference_capability.py`，规划输入转换保留在 Director；Production 不再经
   Director 获取该能力。Shot Save 已从 API/Worker 装配面注入同事务失效端口，
   已移除 `workbench.shot_service → director.turn_service`；保留 ownership、expected version、revision 和失败回滚。
   手工制作首次发送前由 Worker 与受控 Tick 注入同事务的正文来源核验端口，保留原证明和拒绝语义；
   预览/受理阶段 Workbench 正文来源冻结仍依赖 Director，尚未收口。
   剩余调用边违反 MODULE_BOUNDARIES §4.4，按既定顺序优先收敛，不以静态改名隐藏。
3. **Director 文本推理直连 Provider adapter（部分收敛）**：已通过既有 TextModelPort 和中立 TextBindingFacts 注入
   锁定模型，Provider 层仍走唯一 CapabilityRouter；精确身份、冻结上下文、错误语义保持。
   窗口合同、计数回执和预检错误码由 TextBinding 共享事实定义，Director 普通上下文预算及历史
   选择不再依赖 Provider 的请求层；协议格式化、请求哈希及实际预检仍归 Provider。
   其余 Provider 共用请求/响应 DTO、指标协议渲染、ModelSlot 和 Resolver/目的地依赖仍待收敛。
4. **workflows 跨 creative/production 职责（部分收敛）**：镜头和项目工作流只读视图
   经 API 消费 Production 从精确项目关键帧合同提取的人物参考容量，不再读取 Provider
   Manifest 或模式结构。缺解析、无该槽、无上限仍为不同事实，不把展示当制作授权。
   执行模板及其能力标签仍跨域；不先搬目录或另建执行图。
5. **（已解决，编号保留）Workflow 规划与执行图分离**：Workflow registry 只保留版本化
   规划元数据、资格判断及只读展示；无运行时消费者的图构造器及其强制注册要求已移除。
   模板 key/version/contract hash 不变，真实 Shot 图仍由 `execution/shot_pipeline.py`
   唯一定义，FinalFilm 内部图只负责成片渲染。不再维护未执行的平行图定义。
6. **（已解决，编号保留）项目初始化与列表的域外依赖**：
   `app/api/project_creation.py` 装配原 creative compiler，Access 在原事务内保存唯一 Profile。
   项目列表由 API 注入 `ProductionFacts.project_list_media`，原 Formal 封面与计数查询部件仍合入
   Access 鉴权后的一条列表 SELECT。Access 不再读取执行 ORM，工作区归属、项目排序及可用媒体条件不变。
   Creative 目录不搬迁。
7. **（已解决，编号保留）ShotReferenceIntent 旧导入入口已清退**：唯一类型定义与唯一导入
   入口均为 `contracts/shot_reference.py`；`production/reference_intents.py` 只保留
   `PURPOSE_TO_ROLE` 与 `compile_references` 实现，不再重新导出该类型；
   `production/workbench_execution.py` 与全部测试直接引用 contracts，不再保留旧入口等价性断言。
   编号保留以维持其他文档的交叉引用，它不再计入未解决债务或 Owner 收敛顺序。
8. **Provider 对 execution/models 的事实依赖**：模型绑定列表的生成证据已由 API 在同一
   请求会话中向连接服务注入 Production 事实读取；连接服务仍核准工作空间及当前连接修订，
   由 Production 查询确切操作、模型绑定和可用产物。质量签收、探测引用校验及公开引用投递
   仍有直接执行模型依赖。本项未闭合，不放宽 MODULE_BOUNDARIES。
9. **shared 组合根（ORM 注册边已收敛）**：`shared/db` 只提供引擎/会话，
   归属发现由 `access/work_scopes.py` 持有；有效 Owner / Workspace / Project 及相关 actor 条件由
   应用授权与领域查询核对。ORM 注册仅在 `app/model_registry.py` 装配根；扫描器精确限制四个启动入口
   与十八个既有 ORM 模块，禁止同层绕行。此调整不改变应用授权、数据库约束或迁移，也不证明隔离行为通过。
10. **golden_project 是证明/测试种子**：已核对仅有两个 PG 测试消费者，迁至
    `backend/tests/golden_project.py`，测试资产保留。测试种子显式建立审片事实再通过正式门，
    不再从生产模块提供绕门 fixture；两条 production → director 豁免随迁移移除。
11. **实验分支身份**：当前 DTO/ORM/计划统一为 `experiment_branch_id`，不保留旧字段别名。
12. **Director 对生产应用与事实的依赖（部分收敛）**：Worker 为 inbox wakeup 注入
    既有 Production 执行观察和跟踪查询，使用同一已选定项目范围的事务，不改变事件顺序、
    Formal 匹配或恢复。reconcile 仍使用由 Worker 注入的只读 ExecutionTrackingFact 查询。
    assistant context、proposal Apply、runtime delegation/domain_tools/start 及 shot batch
    仍存在 Production 授权、计划、receipt、facts 或 ORM 直接依赖。
    其余应由 typed application/fact ports 收敛，保留单次授权、
    同锁计划复核、显式 Apply、事务与恢复；不能另建 Director 生产事实库。
13. **领域应用服务读取生产事实（部分收敛）**：场景结构服务经 API 在同一事务注入
    `ProductionFacts.lock_experiment_ids_for_shots`，移除对 Production ORM 的直接依赖；
    仍按项目及被移动镜头锁定实验身份，用同一影响数据重验确认指纹。
    `assets/from_artifact_service → execution.models`、`editing/timeline_builder → execution.models`
    分别验证 Artifact、读取 Formal 媒体。其查询边界仍需收敛，保留归属、可用性、幂等和
    Editing 不改写生产事实的约束，不能放宽 domain 方向。

上述是物理包中的真实差距。Backend API / Worker 标签拆分仅纠正入站分类，未扩大 import
允许集，也不能证明应用职责已全部分离。`api/v1/maintenance.py` 的 `/worker/tick` 仍是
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
| 问题9：组合根分类 | `app/model_registry.py` 及其精确受限的进程初始化消费者；写前固定所有权方案 | ORM 注册完整、应用层授权和数据库归属约束不变；不信任队列声称的归属 | Alembic metadata、Worker recovery、真实 PG 上的跨 Owner/Workspace/Project 应用授权负例；不能仅搬目录放行 |
| 问题6：创意初始化 | `access/projects.py` 与应用层初始化输入及对应测试 | Project/Profile 原子创建、归属、编译/冻结版本 | Project/Creative初始化单测与事务失败回归；不复制模板/编译规则 |
| 媒体底层审计 | 先只读 `execution/composite_media.py`、`media_io.py`、`production/timeline_renderer.py` | 镜头复合与时间线渲染职责、Formal、源 Artifact | 比较超时/取消/临时文件/probe；无等价证据则 KEEP；获具体写权后跑真实FFmpeg集成 |
| 测试/夹具治理 | 指定业务模块的现有测试与fixture，先交行为/风险覆盖对照 | 用户门、幂等、应用授权、恢复、未知提交等独立风险覆盖 | 先证明重复断言等价，再合并；按 DEVELOPMENT 容器定向命令及受影响PG/E2E，不按文件数验收 |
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

当前 Agent 由 HTTP 持久受理后交 Director Worker 领取，在显式 Python 循环中推进模型、工具和插话。
项目、场镜、素材、目标、执行回执、历史、创作方法和模型合同读取，以及逐镜提示词、完整
成片计划提案、方案分段读取和局部改稿已接入。媒体能力检查和纯编译预览通过中立端口接线；
上下文完整组压缩、独立控制与调用审计继续保留。完整方案经用户明确确认后进入现有
MasterRun / BusinessFlow 持续执行，不把所有提案概括为尚无交接，也不扩展成任意提案自动执行。
有来源软共识记录及显式模型窗口检查已接入；严格计数只覆盖 MODEL_PROVIDER 声明的 profile，
未核验连接不报告窗口保证。旧 ThreadSummary 阶段不恢复。
可选 MCP 尚未实现且不属首版阻塞项。
下表保留扩展能力的合同索引，不是当前缺失清单或完成记录。现状与目标合同统一见
[DIRECTOR_RUNTIME](DIRECTOR_RUNTIME.md#director-agent-target)；模型能力查询、无副作用
编译预览与生成快照已有授权 service/API，可复用，不重建同名能力。

| 顺序 | 交付范围 | 独立验收与退出边界 |
|---|---|---|
| P1 类型合同 | 既有 TextModelPort 增补 generate_turn；中立消息/工具/结果 DTO、ToolRegistry/Executor、LiteLLM 归一化；无迁移与 loop | call_id/usage/stop_reason 往返、非法 JSON/extra/工具名/version/scope/超大结果拒绝，旧 structured 调用回归；新接口未注册生产 |
| P2a 只读循环 | HTTP 持久受理与 Worker 领取、GET/stop、Turn/thread 关联、lease/control、工具审计与应用授权；复用 Project、Scene/Shot、Asset 读取 | 不同模型工具序列、错误反馈后纠正、上限/取消/重启/未知提交/压缩；零生产事实写入；停新受理仍保留审计读取 |
| P2b 模型工具 | 对现有 ModelInspectionService、compile_preview、冻结快照增加工具接线 | 精确 revision、ordered references、native 参数正负测、语义 hash；零 Provider HTTP/NodeRun/Operation/token 写入；合同通过不等于账号/传输就绪 |
| P3 提案 | 复用 proposal_creation/service/typed commands，仅创建 Proposal | 真实 ID、幂等、stale/跨项目/非法 operation 拒绝；超时查 receipt；Apply/部分接受/拒绝仍归用户，撤下工具后提案仍可处理 |
| P4 Workflow 交接 | 接受后独立委托，创建关联的 Workflow Turn，复用现有授权/稳定 command_key/事件与 LangGraph | 一次授权最多受理原命令；乱序/重复事件、stop race、fencing、Worker 重启与未知提交无额外 Create；Manual 不依赖导演运行 |
| 长对话延续与创意指导 | 同次响应的有来源软共识复用 Message/Turn，复用 Skill/Style/Creative 编译体系；不恢复旧摘要阶段 | 根来源与覆盖、修正/撤权/失效、预算、工具对齐、用户优先级；不增摘要调用、不替代实时 Formal/模型、不撤已保存事实 |
| P6 可选 MCP | 确有外部需求时加入 client/adapter、显式 server allowlist、namespace/version | 恶意 schema/提示注入、工具变化、超时/断连/重复调用、路径和出网限制、脱敏；禁用外部服务不影响内部读链 |

不提前创建表、API、目录、wrapper 或第二套模型日志；不把规划中的文件清单当成已存在接口。
实际代码切片按 [DEVELOPMENT](DEVELOPMENT.md) 验证，API/数据变化增加生成客户端和真实 PG 行为验证，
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
PostgreSQL metadata/CHECK/enum 验证迁移；应用授权与 Worker 恢复由真实 PG 上的业务负例另行验证。完整容器门见
DEVELOPMENT.md。上述检查不能用修改错误期望或仅靠文件数量下降替代。

<a id="creation-improvement-contract"></a>

## 6. 主链工程约束与回归基准

机构版适用规则见[架构宪法](CANONICAL_ARCHITECTURE.md#institution-scope)，交付顺序与当前进度见[机构版执行状态](implementation/EXECUTION_STATUS.md)。
下列工程约束和回归覆盖用于机构版复用的创作主链。发布候选按[机构版验收矩阵](implementation/TEST_EVIDENCE.md)的 T15、T16 及 [V1 发布条件](V1_STATUS.md)验收。

### 6.1 API、数据与模块约束

1. 沿用 ProviderConnection/Revision、ModelManifest、ModelBindingResolver、WorkbenchExecutionPlan、
   CompiledImageRequest/CompiledVideoRequest、NodeRun/ProviderOperation/Artifact；不新建平行模型注册或任务体系。
2. 连接多实例改动必须前向迁移并更新查询、授权范围、缓存键、默认选择及冻结引用；不能只删唯一约束。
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
| AC-16 | PR-01/07 | 从旧schema迁移含两空间、绑定、历史计划、已完成与未知任务的fixture | 前向迁移成功且alembic check通过；原始身份/凭证/历史/正式指针不变；歧义绑定被明确阻断；不能靠清表通过 | PostgreSQL迁移与应用授权负例；离线 |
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
## 7. 机构版当前实现与剩余边界

本节定位源码与真实差距，不复制阶段计划。产品由 PRODUCT/CREATION_FLOW 定义，实施范围、实际候选及未完成验证见 implementation/EXECUTION_STATUS。旧 D0–D8 的快照表和 R01–R38 批次追踪退出当前树，不再用它们判定哪些能力尚未实现。

| 能力 | 当前源码落点 | 当前应守住的边界 |
|---|---|---|
| 项目、资料与研究 | access/models.py、assets/project_files.py、source_processors/、research.py、research_analysis.py | 三类作品、修订与来源定位、用户修正、真实解析覆盖；存在实现不等于所有格式和效果通过 |
| 独立知识与公共资产 | assets/knowledge.py、knowledge_references.py、public_assets.py、source_use.py | 同 Owner 跨 Workspace 的合法公开快照和固定引用，私有原文隔离，实际取材时重验来源限制 |
| 持续导演与方法工具 | director/agent_service.py、agent_harness.py、agent_tools.py、creative_capabilities/ | 同一有界 Python 循环，方法输入/产出与工具交集；普通讨论不获得制作权限 |
| 目标、计划与业务流程 | director/master_runs.py、business_flows.py、workers/complete_film.py | 当前完整制作方案确认后持续执行；原领域回执、暂停/取消/版本检查与未知提交身份不变，旧观察型计划不适配 |
| 生产与交付 | production/film_port.py、application/commands.py、editing/、production/series_delivery.py | 唯一 Graph/NodeRun/ProviderOperation/Artifact 链，真实故事/媒体/剪辑/导出回执，逐集成片 |
| 模型与外发 | providers/model_profiles/、providers/、director/text_transport.py | 具体模型和目的地版本、当前权限、无静默切换、费用授权不由代理推断 |
| 工作台 | frontend/src/features/script/CreativeDirectionPanel.tsx、features/director/、components/workstation/ | 同一对话中的方案、修改、进度和交付；界面只投影真实状态，保留草稿与项目隔离 |
| 部署与验证 | Compose、maintenance、scripts/run_quality_in_docker.ps1 | 同候选构建/运行身份，真实低权 PG、Windows 与恢复证据；定向结果不冒充 Full 或发布 |

N13 的持续成片源码尚未在现用工作台验收。有界方案读取、typed 局部修改、来源许可桥和
跨集交付已有源码及分组证据；仍须在同一候选上收口完整旅程、在制及交付后改稿、来源撤权
与恢复验证。真实模型效果、最终性能与目标机验收不能由这些局部结果代替。精确状态仅在
EXECUTION_STATUS 更新。

来源复核须覆盖内联内容、分页工具、工具回执重放、普通历史和实际模型提交，不能只给当前轮研究附件加检查。未知来源拒绝正文送模，真实外发恢复另行复核。新付费媒体、正式部署和发布仍沿当前具体授权范围。
