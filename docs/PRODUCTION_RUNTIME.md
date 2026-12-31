# PRODUCTION_RUNTIME — 统一生产 Runtime 权威

Status: current（入口见 [CURRENT.md](CURRENT.md)）

本文件只回答**怎么跑**：NodeRun → Outbox → Worker → ProviderOperation → Artifact。

执行计划**怎么组织**（Graph / Node / NodeRun / ProviderOperation / Artifact 的精确
定义、Node 准入规则、条件执行、最小重算）见
[PRODUCTION_GRAPH.md](PRODUCTION_GRAPH.md)。本文件不得重复定义那些概念。
本文件受架构宪法 [CANONICAL_ARCHITECTURE.md](CANONICAL_ARCHITECTURE.md) 约束。

统一生产 Runtime 拥有媒体执行的全部事实：NodeRun、ProviderOperation、
Artifact。没有第二套 Generation 真相；批量与逐操作授权只编排同一命令入口，
不进入 Worker 形成第二套预算 / 批次 Runtime，也没有历史路径分支。
编排侧见 [DIRECTOR_RUNTIME.md](DIRECTOR_RUNTIME.md)。
旧ProductPolicy存储已退役，不能据历史文字恢复平行策略事实。机构版项目外发策略revision/head、
可信目的地与原Invocation/Operation准入证据仍是待实施目标，见DATA_MODEL机构Schema与MODEL_PROVIDER。

## 执行链

API 只做输入校验、冻结 model/reference 身份、持久化排队中的 NodeRun 并经
Outbox/Arq 发布；Worker 作业调用 `execute_media_node_run`：

```text
Workbench execution-plan preview → executions dispatch → Outbox → Arq Worker
  → unified-v1 Provider compiler/runtime → ProviderOperation → Artifact
```

- keyframe / video → 统一 `unified-v1` ProviderRuntime/compiler → Artifact；
  `first_frame` / `first_last_frame` 视频必须有显式 formal keyframe。
  冻结的 `text_to_video`、`last_frame` 与 `omni_reference` 模式不消费正式首帧，
  Worker 只在模式与冻结能力同时匹配时免除 keyframe 上游依赖。
- voice → 冻结 `VoiceExecutionSpec` → 对应语音实现 → Artifact。
  新语音任务采用本次明确选定或项目默认的精确 Binding，按已确认的文本、音色和支持的参数受理。已声明静音可用本地 PCM。历史 Edge/eSpeak 身份仅供原任务核对。模型或音色缺失时向用户指出所缺配置。
- review / subtitle / composite → 零成本本地节点 → Artifact。

执行模块位于 `backend/app/execution/`，按实际副作用与恢复职责分工：

| 模块 | 职责 |
|---|---|
| `product_path.py` | 稳定 Worker 入口、claim、节点类型分派；公开 `ExecuteNodeResult` 保持可导入 |
| `media_submission.py` | 冻结身份校验、模型与引用解析、Compiler 调用，提交 `submission_started` 标记；不调用 submit/poll |
| `provider_execution.py` | 一次提交、resume/poll/cancel、unknown-submission 防重、Provider 结果持久化 |
| `media_io.py` | HTTPS/DNS pinning、大小/MIME/魔数校验、媒体元数据解码 |
| `artifact_inputs.py` | 同项目不可变 Artifact 绑定、哈希校验与 Review 输入血缘 |
| `local_nodes.py` | 零成本 Review / subtitle / composite 完成路径 |
| `run_state.py` | 共享执行结果与持久终态；提交终态后按原 NodeRun 重新核对应用归属 |
| `voice_path.py` | 冻结配音身份校验、显式语音实现执行及 Artifact 持久化 |

这些模块不恢复已退役的 controlled Director workflow、budget、batch 或历史生产路径。
仍在使用的 workflow 模板依赖及边界债务以 [ARCHITECTURE_MAPPING.md](ARCHITECTURE_MAPPING.md) 为准。
准备阶段与网络阶段的拆分不改变事务边界：提交标记必须在 paid call 前持久化，
resume 不重编译或重复提交，取消和下载失败仍按原有恢复语义处理。
Provider 特定的 reference URL/bytes 决策在 provider delivery 层内部。

## 核心概念

概念定义以 [PRODUCTION_GRAPH.md](PRODUCTION_GRAPH.md) 与
[DOMAIN_VOCABULARY.md](DOMAIN_VOCABULARY.md) 为准；下表只说明它们在运行期的角色。

| 概念 | 运行期角色 |
|---|---|
| ProductionGraph / GraphVersion / GraphNode / GraphEdge | 项目执行图及其版本化节点/边。定义与准入规则见 [PRODUCTION_GRAPH.md](PRODUCTION_GRAPH.md)。 |
| NodeRun | 一次节点执行：排队 → 运行 → 终态；每次 status 写入原子发出终端通知（迁移 20260910_0063 trigger）。 |
| Outbox / OutboxDeadLetter | 事务性 Outbox 事件与死信（`outbox_events` / `outbox_dead_letters`）。 |
| ProviderOperation | NodeRun拥有的原执行后端操作；远端调用冻结credential revision，本地处理冻结执行器身份，不伪造远端凭据。只有NodeRun一个owner，当前每个非空NodeRun关联最多一条。 |
| Artifact | 不可变产物及血缘（`artifact_lineage.py`）。 |
| ShotHumanLock | Shot 级人工锁，防止并发执行冲突。 |
| Candidate / Formal | 正式选择是显式用户确认（`formal_selection.py`）。 |
| Experiment | 隔离的 Shot 实验分支与采纳（不复制 Project，同一图引擎）。 |
| Repair | 有证据的显式修复计划（`repair_service.py`），不静默重跑。 |
| Final Film | 绑定 timeline 版本的 MP4 + SRT 交付（`final_film.py`、`timeline_renderer.py`、`timeline_subtitles.py`）。 |

项目 / 场景批量生成只是同一命令入口的显式编排：preview 为每个 Shot 重建正式
Workbench plan，dispatch 核对 preview fingerprint 后逐项调用
`ProductionCommands.submit_user_execution`。它不创建第二套队列或执行事实。「补齐」只处理
缺少该环节正式产物、成功候选和在途任务的镜头；已有正式产物、已有候选或正在生成的镜头记为 skipped。
成功候选沿用 NodeRun + Artifact 与审片准入事实，区分待审片、已拒绝和待选正式版本，不能由「补齐」隐式再次生成。
全部候选已拒绝时返回 `CANDIDATE_REJECTED`，界面提供定位镜头生成工具的入口；重新生成仍须单独预览和确认；
制作待办优先选择已通过候选，其次待审候选，详情与 Artifact 目标取自同一个候选，
不会因最新候选已被拒绝而遮住仍可处理的较早候选。
预检失败记为 blocked，dispatch 只消费 ready。批量提交要求 Owner 确认本次 preview
fingerprint 与允许新建的 Provider 操作数（`max_provider_calls`）；授权随每个 NodeRun 快照
持久化，不能继承到下一批，也不能绕过 unknown-submission 防重。供应商价格与实际收费由
供应商账户管理，DramaForge 不维护金额预算。

## Workers 与队列

Final Film 在短事务中读取所有输入 Artifact 元数据，事务外下载、渲染和上传。
上传前先在 ProviderOperation 的 request_summary 中提交本次对象键清单；
MP4/SRT 与 Export 仍在一个终态事务中发布。dispatcher 每分钟最多检查 50 个
待回收操作，回收终态或超过 31 分钟的中断上传；已有 Artifact 引用的对象保留，
删除失败留在清单中重试并累计 cleanup failure 指标。超时或取消不代表存储写入已结束，
无法确认上传完成的操作保留对象键，后续扫描继续回收迟到对象；只有上传全部成功返回后
才允许清空已处理的键。扫描按最近回收时间轮转，避免未确认的操作阻塞其它回收。
该回收不发起 Provider Create。
Artifact 内容端点对整文件及大 Range 使用 64 KiB 分块流式读取，并在响应结束或
断连时释放存储连接。Arq 入队连接池按进程事件循环复用，候选运行使用 SKIP LOCKED
重新确认 queued 状态；Redis 事件流按约 10,000 条保留，快照读取仍是当前事实来源。

| 服务 | 队列 | 职责 |
|---|---|---|
| worker-default | `dramaforge:default` | 普通 I/O、review、continuity 作业 |
| worker-heavy | `dramaforge:heavy` | 远端媒体提交与轮询；保留启动时的 Provider 恢复扫描 |
| worker-encode | `dramaforge:encode` | 本地 FFmpeg 合成与成片导出；共享部署级编码许可，默认并发 1 |
| dispatcher | — | 常驻事务性 Outbox 与 queued-run 分发；独立后台循环扫描 Provider 恢复，不依赖 Director 或媒体执行槽 |

dispatcher 对 queued NodeRun 使用 `(created_at, id)` keyset 游标跨轮扫描，队首持续等待时
后续任务仍会获得入队机会；无后续页时游标回到开头。Provider 提交并发由按稳定连接身份
隔离的 Redis 许可跨进程约束，本地编码由独立队列和 Redis 许可共同限制。

## 恢复与重试

- 同步图片 Create 成功后，把 URL 或已持久化的图片对象 key / SHA-256 / 大小写入同一个
  ProviderOperation 的 `response_summary.synchronous_result`，绑定 operation_id 与 node_run_id。
  二进制先存对象再提交回执；恢复仍核对冻结执行身份，复用回执下载/物化，不生成伪远端 ID，
  不走视频 poll，也不再次 Create。损坏/跨运行回执、未知提交和缺回执的历史同步调用须人工核对。
- Outbox 投递失败在进入死信前按尝试次数使用 5 秒起步、最多 300 秒的指数退避与稳定有界 jitter；
  `next_attempt_at` 到期前 dispatcher 不重新租赁该事件。人工死信重放是显式操作，
  仍会立即尝试一次。
- Outbox 使用唯一的按 event_id 认领逻辑；重放按 Event → DeadLetter 加锁并刷新，
  不抢占仍有效的发布租约。生产 publisher 显式使用 Redis，内存 publisher 仅供测试注入。
  Redis 发布与数据库提交不能构成跨系统原子事务，投递语义为至少一次；消费者按 event_id
  去重，Director Inbox 以 `(consumer_id, event_id)` 唯一约束实现持久幂等。SSE 消费者只失效并重读事实。
  Redis Streams 按 Outbox topic 分键（`dramaforge:stream:{topic}`，有界 maxlen）。进程内 SSE 与
  Director 消费者只读 `production.facts.v1`；`node_run.enqueue`、`director.wakeup.replayed`、
  `maintenance.media_node_run.replayed`、`outbox.dead_letter.replayed` 是运维/外部观察面，
  不作为产品状态来源——数据库 Outbox 行才是持久事实；长期无外部消费者时的清退属于独立的接线决定。

- 迁移 20260908_0057–0060 提供恢复函数/授权：可恢复导演轮次、事实对账、
  Formal 检查点、cancellation-requested Provider 工作。
- 真实远端任务重启恢复：同一远端任务恢复时零额外 create。
- 新媒体提交在既有 ExecutionIdentitySnapshot 上冻结精确执行实现指纹与产品策略内容/
  Hash；指纹固定协议/Runtime（含凭证 egress 与目标分类）源码、媒体物化代码、锁定依赖和 Python 版本。
  恢复缺少该合同、实现版本失配或策略快照损坏时阻断并要求人工核对，不能用当前
  Connection 或最新 Handler 推导历史事实。原请求和旧 Manifest Hash 保留不变。
- `unknown_submission` 不能自动重发；恢复不重新执行当前 Create 资格门。新 Create
  在提交标记写入前再次检查已冻结绑定的启用/生命周期与连接/凭据修订正向可见性。
- `scripts/audit_provider_recovery.py --workspace-id <UUID>`（或维护 Owner 显式
  `--all-workspaces`）提供当前唯一执行系统的只读身份预检。使用 PostgreSQL READ ONLY
  事务、固定游标分批列出机读阻塞原因；不解密凭据、不创建 Runtime、不 poll、
  不写 NodeRun/Outbox/ProviderOperation。通过身份预检不代表网络或远端状态已验证。
- 常驻 dispatcher 在启动时及随后每 60 秒扫描可恢复 Provider 任务；一次最多 50 行、
  20 秒内部截止，按 NodeRun UUID keyset 游标分页并在尾部回绕。
  扫描与 Outbox 分发是同一进程中独立的后台任务，不占用 heavy 媒体执行槽；
  单次基础设施异常不停止后续扫描，dispatcher 停止时取消并等待两个后台任务结束。
  游标推进至已尝试行；进程重启从头扫描，但同一稳定作业身份保持幂等。
- 只有超过 31 分钟且远端操作长时间无更新的任务进入恢复扫描；重新锁定 NodeRun /
  ProviderOperation 后复核状态和租约，通过原 Scheduler / Outbox 稳定作业身份恢复。
  不把 running/cancel_requested 改回 queued，不重写 dispatch_generation，不产生第二次远端 create。
  `NodeRun.started_at` 同时承担活跃尝试租约，running resume 会原子刷新；31 分钟来自
  heavy Worker 的 1800 秒尝试截止加 60 秒余量，不是带 epoch 的分布式 fencing。
    已提交远端任务现在采用短作业：提交后持久化 remote ID / resume token 即退出，
    每个后续作业最多一次 poll，单次观察墙钟上限 30 秒。待完成时在同一事务写入
    `NodeRun.next_attempt_at`、清空 `started_at` 并创建原 Outbox 的下一次到期事件；
    Scheduler、领取条件和 Worker 都拒绝提前执行。正常间隔为图像 3 秒、视频 5 秒，
    观察错误有上限 300 秒的退避，合法 Retry-After 可要求更长等待。
    每轮调度代次保存在可变结果元数据，避免 Arq 已完成 job ID 的保留窗口抑制下一轮；
    不修改冻结输入或创建新的 ProviderOperation。Redis 入队失败保留已知远端任务的到期事实，
    轮询观察超时继续核对原远端 ID；提交结果未知仍只允许人工核对。
    取消清除等待时间；无活跃租约的 cancel_requested 可立即被相同调度器发现。
    空租约不以 created_at 代替，也不缩短真正活跃尝试的保护窗口。
- 迁移 20260919_0073 增加只返回所有权标识的窄 SECURITY DEFINER 4 参数扫描器，
  在数据库侧限制最多 50 行与至少 31 分钟陈旧窗口；旧 2 参数版本保留用于滚动部署。
  应先迁移再更新 dispatcher 与相关 Worker；恢复后的媒体任务仍使用原队列容量，扫描本身不排入媒体队列。
- 没有远端身份的陈旧 submission_started 失败关闭为 unknown_submission；
  单行恢复失败不阻塞尾部任务，超时后后续扫描仍会覆盖未完成项。
- submit-unknown 或可能已计费的调用不盲目重试（意图幂等由 `NodeRun.idempotency_key`
  承担，脱敏请求摘要与语义指纹由 `providers/request_summary.py` 规范化后持久化）。
- `ShotExecutionTrace` 对媒体 queued NodeRun 返回本作品内可观察的待执行序位、前方数量和
  基于本作品近期完成样本的等待估算；它不声称覆盖跨作品 / Provider 全局队列。没有足够
  历史样本时明确返回未知，不伪造 ETA。

## 边界

- Review/Repair/EditSession 只读取生产事实并显式提案，不反写 Production。
- 用户直接确认的媒体执行与交付在 `worker-director` 停止时仍可完成。
- 单次手工主链没有旧 Director budget gate；批量 API 的操作数授权是 Owner 授权边界与
  审计事实，不涉及金额，也不进入 Worker 内部另建预算状态机。
- 已有 remote task 的 poll / download / resume / recovery 使用创建时冻结的执行事实，
  不是新的 Provider create，不重新要求操作数或用户授权，也不盲重试。
- 下载恢复由已授权的 Owner 按原失败时间请求。恢复与执行使用同一主操作身份；
  调度以原失败区分新的入队代次，继续复用原远端句柄或可验证的同步结果。
  原操作不再匹配时停止，并保留核对所需的原记录。

## 审片与候选事实

- Candidate 投影携带服务端重新计算的 review gate 结果；“设为正式”按钮只由
  `review_allowed` 驱动，不由前端根据任务文案猜测。
- `demo_confirmed` 表示只确认演示链路，保留为审片事实但永不满足 Formal admission；
  只有同一 Artifact / evidence 的 `approved` 决定可以放行。
- 内部与 HTTP Formal 写入共用强制 admission，不再提供跳过审片的布尔参数。
  新的人工作出判定必须引用对应类型、已完成的 Review Run 和仍可用的证据；
  普通媒体 Run、运行中 Review、已删除证据不能产生新的批准。历史已记录的判定保留。
  Golden/离线测试种子位于 `backend/tests/`，显式建立精确证据和测试批准，仍通过同一 Formal 门。
- 视频证据可显式强制重建 review run，以重新抽取首 / 中 / 尾帧；旧证据不被覆盖。
- 实验分支可冻结各自的 `prompt_override`。多个候选若内容哈希相同会显式标记重复，
  不把同图冒充成可比较的不同结果。

## 分阶段 Repair 的接续

Repair 的“等待生成 / 等待审核与正式采用 / 可继续下一步 / 待明确完成”由持久事实推导。
关键帧候选生成后必须对该 Artifact 审核并显式设为 Formal，才能预览下一步视频；
最后的视频同样采用后，用户显式结束该修复。执行前重建并核对本步 plan fingerprint，
冻结保存的引用与模型身份；网络响应丢失返回原步骤回执，不借机推进或重发付费请求。
读取时刷新 NodeRun、RepairStep 与 Shot 的持久事实，复用数据库会话也不得因旧 ORM 状态继续显示等待或漏判未知提交。
关闭或放弃修复只结束修复流程，不能取消远端执行或改写旧 Artifact。

## 主链运行时要求（RT-01 至 RT-08）

对应行为回归为 AC-07 / AC-08 / AC-15 / AC-17。资源负载、阈值与默认并发值见
[ARCHITECTURE_MAPPING.md §6.3](ARCHITECTURE_MAPPING.md#creation-resource-baselines)。

当前事实：`execution/provider_execution.py` 每个短作业只观察一次远端任务，非终态通过
`next_attempt_at` 与事务 Outbox 让出 Worker；dispatcher 另有独立恢复扫描。
`execution/media_io.py` 通过有界流写入作业专属临时文件，后续存储使用文件接口。
这些实现事实不代表全部 RT 资源基准或跨域验收已经通过，仍按各条的离线证据核验。

### RT-01 编译快照与执行同源

- **需求**：Worker 消费用户预览并确认后冻结的同一编译结果，保持模型、协议、
  操作、参数、提示词、引用内容身份与合同版本。服务端预览只返回该结果的安全投影；
  不允许 Worker 重新润色提示词、选择模型或修正参数。预览失效与重新确认规则沿用
  [MODEL_PROVIDER.md](MODEL_PROVIDER.md)；精确 UI → 请求体一致性按 AC-07 / AC-08 验收。
- **边界**：鉴权材料、明确允许的临时上传地址等传输值可以晚绑定，但必须逐字段声明；
  上传地址对应的内容与引用版本不能变化。完整私有请求不能直接放入公开响应或日志。
  恢复沿用已冻结结果与同一 ProviderOperation，不通过重编译获得新的提交身份。
- **离线验收**：使用 mock transport 捕获实际请求，与冻结结果逐字段比较；分别改动
  模型、连接修订、提示词、参数、引用和合同版本，断言旧预览被拒绝且无 create。
  重启 Worker 后仍发送/查询原身份；缺失或不一致时失败关闭，不静默生成替代请求。

### RT-02 远端等待与本地编码解耦

- **需求**：异步 Provider 提交成功并持久化远端任务身份后，结束本次提交作业；
  后续查询按持久化的下一次查询时间调度。一次查询完成后更新远端状态并安排下次查询，
  不以长时间 sleep 持有媒体作业或本地编码槽。查询尊重 Provider 的轮询间隔、
  Retry-After 与有界退避；远端完成后才安排下载、处理和产物登记。
- **边界**：逻辑 NodeRun / ProviderOperation 始终是同一次执行；短作业切换不能把
  远端 running 伪装成用户尚未提交的新任务。保留现有 Scheduler / Outbox 作为调度入口，
  不增加平行任务事实。Provider 同步返回产物的操作不必虚构 poll；远端查询自身仍需限流。
- **离线验收**：按 §6.3 的远端等待与本地编码混合负载，用可控时钟和 mock
  Provider 维持 running，证明等待中的 poll 占用本地编码槽为零；本地编码在约定调度窗口
  获得资格，远端 create 数不增加。重启后从持久化时间恢复，无忙轮询或丢失待查询任务。

### RT-03 原子领取、租约与终态防重

- **需求**：待提交、待查询、待导入和本地编码工作必须通过共享持久状态原子领取，
  记录领取者、租约有效性以及能拒绝过期执行者写回的标识。多 Worker / dispatcher
  竞争时只有有效领取者可推进；进程退出后的租约可回收，旧进程恢复后不能覆盖新结果。
  下一次查询时间与状态变更一并持久化，不依赖进程内计时器恢复。
- **边界**：沿用 NodeRun / ProviderOperation 与 Outbox 的事实归属，不另建一套业务
  状态机。现有 `started_at` 租约不是已经实现上述防旧写语义的证明。支持 webhook 的
  Provider 才接收 callback，并按其合同验签及绑定远端任务身份；callback 与 poll
  必须汇入同一个终态处理入口，不增加第二个产物生产者。
- **离线验收**：并发领取、租约到期、领取后崩溃、旧领取者延迟返回、重复/乱序 callback、
  callback 与 poll 同时完成均通过 PostgreSQL 集成测试。一个远端结果只登记一次
  逻辑产物和完成事件；不回退已确认终态，不重复 materialize 下游任务。无效 callback
  不改变状态；无 callback 能力的 Provider 仅凭查询仍可恢复完成。

### RT-04 多进程一致的提交与编码上限

- **需求**：Provider create 的并发控制以 connection 身份为作用域，在所有项目、
  API/Worker 进程间共享；同一 connection 的修订变化不能重置并发计数。
  本地编码使用部署范围内共享的独立并发上限。默认值与允许配置范围依据 §6.3
  及 Provider 合同；超出容量的工作保留为可观察的排队任务，不以失败或丢弃代替排队。
- **边界**：create 并发是正在提交的网络操作数量，不自动等同于远端 running 总数；
  若 Provider 另有账户级在途任务限制，须按显式合同增加约束，不靠名称或 Key 猜测。
  poll 不占编码许可。不能仅增加进程内 semaphore 并声称全局限流；扩容 Worker
  不得成倍扩大已配置限额。此处是资源配额，不新增 Worker budget / batch Runtime。
  下调上限时停止超限的新领取，已提交工作自然完成并释放许可；不能为即时凑数取消远端
  任务或丢弃运行记录，变更期间应同时显示配置值与在途数。
- **离线验收**：多个进程同时提交同一 connection、跨项目竞争、租约持有者崩溃和
  配置变更时，mock 服务观测到的新领取符合当前有效上限；下调后的在途任务按上述规则收敛，
  稳态实际提交并发及编码进程数不超过上限；
  额外任务保持可查询并最终获得执行资格。不同 connection 不错误串用凭据或配额身份。

### RT-05 媒体传输保持有界内存与安全校验

- **当前实现**：Provider 远端结果、连接内 content、Composite、视频审片输入及
  Final Film 输入使用作业拥有的临时文件。下载以64KiB缓冲累计大小与SHA-256，
  校验Content-Length、媒体类型和魔数后才进入元数据解码及Artifact登记；压缩响应
  被拒绝，避免透明解压放大缓冲。内联base64分块解码，大小受同一上限约束。
  MinIO上传读取文件句柄，单文件multipart并发固定为1；内存ObjectStore仅供测试/开发。
  图片解码的bytes入口只允许经过20MiB传输上限校验的图片。成片与合成渲染接收路径、
  输出路径，并在上传结束后释放作业文件，不将所有镜头或输出MP4重新聚合成bytes。
- **强杀回收**：临时文件置于专属根目录，每个作业持有系统文件锁直到下载、编码和
  上传结束；Worker启动只回收带有效所有权标记且能取得锁的目录，拒绝目录/标记软链。
  成功交付后的本地清理失败仅记录并留待回收，不改写已提交Artifact。Linux容器内
  FFmpeg/ffprobe在独立启动器中绑定`PR_SET_PDEATHSIG=SIGKILL`，并检查父进程竞态；
  Worker被强杀时编码进程随之退出，不使用多线程Worker中的Python preexec_fn。
  非Linux宿主的原生编码路径未取得这项容器生命周期验收。
- **可重复传输验证**：`docker-compose.quality.yml`的`media-resource-quality`
  使用真实证书校验的HTTPS与真实MinIO SDK，分别采样256MiB单路/4路并发下载、
  上传及流式读回，核验哈希；5ms采样，显式4vCPU/8GiB限制，Provider create为0。
  该阶段不含解码/编码资源和真实供应商生成；运行证据仍须随候选源码重新取得。
- **故障证明**：`test_final_film_faults_pg.py`使用真实PostgreSQL和MinIO，覆盖PUT后
  SIGKILL、写入成功后TCP响应丢失、并发清理与另一成片导出、并发同键排队及完成回放。
  保留既有上传journal；未知写入的键在删除成功后仍保留可发现性，成功Artifact的对象
  不被删除。这些用例使用明确的合成渲染，仅证明持久化/清理，不替代真实FFmpeg交付证明。

- **需求**：远端下载、存储上传及必要的 Provider 参考上传使用受限缓冲和流式/文件句柄
  传递，避免整文件累积、重复转换 bytes 或以 base64 常驻内存。传输过程中累计实际
  字节数并计算内容哈希；只有完整校验通过的媒体才能登记为成功 Artifact。
- **边界**：§6.3 的大媒体 RSS 指标只测下载/上传阶段，相对于对应 Worker 暖态，
  不把解码/FFmpeg 进程混入该传输指标；解码与编码仍须分别记录峰值，不能借此隐藏占用。
  保留当前 HTTPS、公开地址校验、DNS pinning、禁止重定向、大小、Content-Length、
  MIME/魔数及媒体元数据验证。流式重构不能降低这些安全约束，也不能以测试 transport
  绕过真实传输路径的验证。
- **离线验收**：用隔离 mock 媒体服务传输主合同规定大小的文件并按固定采样方法记录
  Worker RSS；同时覆盖无 Content-Length、错误长度、超限、非法类型、断流与取消。
  超限或中断及时停止传输，释放连接与文件句柄，仅清理本次操作拥有的临时文件/未完成
  上传；保留已有 Artifact、其它作业文件和诊断证据。失败不登记完整产物，不打印媒体字节或凭据。

### RT-06 恢复及未知提交不重发

- **需求**：create 前持久化提交意图与操作身份；持有远端任务身份时，恢复只查询同一
  任务并继续后处理，额外 create 为零。没有远端身份且可能已提交的操作保持
  `unknown_submission`，向用户显示未知结果与可能发生的费用，不自动回到可重发队列。
- **边界**：租约超时、网络超时、进程重启、重试调度和 callback 缺失都不是重复生成的
  授权；未知费用不能计为零。重新生成需要独立的用户意图、操作身份和已有授权流程，
  不复用未知请求的 idempotency key，也不重写旧操作为“已安全取消”。
- **离线验收**：在请求发出前、发出后丢响应、远端 ID 持久化后、下载后登记前分别注入
  故障；验证零额外 create、可恢复状态和完整血缘。重复消息、dispatcher 重启和租约
  回收不能绕过未知提交阻断；对新授权生成保留独立回执及原未知证据。

### RT-07 取消反映真实远端结果

- **需求**：取消请求与远端取消确认分开记录。尚未提交的排队任务可原子取消；
  已提交任务仅在 Provider 支持时按合同申请取消。取消尚未确认、接口不支持或结果未知时，
  继续显示实际状态并保留同一远端任务的对账能力。远端成功先于/晚于取消返回时，以真实
  终态保存结果，并明确记录取消后完成，不能宣称已撤销收费。
- **边界**：关闭页面、停止本地等待、放弃 Repair 与远端取消是不同动作；不互相代替。
  取消请求响应丢失不盲目重发取消或 create；具体恢复以 Provider 合同和已持久化回执为准。
  已产生媒体仍受 Artifact / Candidate / Formal 用户门控制，不自动替换正式结果。
- **离线验收**：覆盖排队时取消、提交竞态、取消确认、取消不支持、取消请求超时以及
  取消后成功；断言 UI/API 状态与 operation 事实一致、旧正式结果不变、无新 create。
  本地取消后的资源释放按 RT-05 验证，不能清理其它作业或历史媒体。

### RT-08 可选 Proxy 与资源证据

- **需求**：本地 LiteLLM Proxy 可按部署配置启用；未启用时，明确选定的受支持兼容
  端点仍可执行。连接类型与最终模型身份始终可追溯，不以开关 Proxy 触发静默换模型。
  资源观测区分 API、dispatcher、Worker、编码子进程和可选 Proxy，记录冷启动、
  空闲、峰值、队列等待及操作阶段；指标不包含 Key、完整私有提示词或签名 URL。
- **边界**：实际支持的文本路径由 [MODEL_PROVIDER.md](MODEL_PROVIDER.md) 定义；
  Proxy 是可选传输/部署组成，不拥有第二套 NodeRun、媒体 Runtime 或预算事实。
  未实测前不承诺固定全栈内存、节省比例或第三方排队时长。
- **离线验收**：在 §6.3 固定环境下分别使用直接兼容 mock 端点和本地 Proxy
  mock 模型，记录各进程资源、create 次数及所选身份。Proxy 关闭时不存在对其隐含依赖；
  Proxy 开启时同一请求的错误、恢复和身份约束仍成立。隐藏面板的按需查询属于前端验收，
  不以停止后端必要恢复扫描换取“零后台请求”。

本节的离线测试与资源驱动需要随实现补入现有测试/脚本，不能当成现在已有的命令。
三类真实作品和作品评审按[机构版验收矩阵](implementation/TEST_EVIDENCE.md)的 T15、T16 验收。
不在本节新增运行部署、付费操作或迁移授权。

## 机构业务流程的生产交接

BusinessFlow只提交一个业务动作对应的原生产命令，返回现有五字段ExecutionReceipt，不复制生产状态。
Run/Plan/Step/Attempt不进入Production表作为另一层调度权威；source关联可用于血缘但不替代当前授权。
具体受理事务由DIRECTOR_RUNTIME机构合同及MODULE_BOUNDARIES入站适配器组合：
Project/Run资格、既有ProductionAuthorizations、NodeRun/Outbox、attempt绑定同事务，网络在提交后。

手动入口不依赖Director。生产模块不import Director服务，也不读取LangGraph checkpoint；
资格验证由上层调用Director端口完成，Production独立验证已有授权、真实模型/输入/版本/哈希。
当前ProductionCommands由调用方commit，不在持有Project锁时另开一个session再次锁Project。
编译所需网络/大媒体读取放锁外准备，短受理事务只做有界确定性检查与版本/哈希复核。

Worker实际发送前核验当前项目策略、来源闭包、公共引用资格及精确目的地，
再持久化原Operation.admission/submission_started；授权Story或Run计划不能替代这一步。
已提交/未知调用继续用原身份poll/download/reconcile，撤销或取消不触发新Create。
新模型替代只能建议，必须重新预览及授权，不能用其他模型伪装原Operation恢复。

公共素材沿固定Publication/Item/ProjectLink解析得到原Artifact，不能把跨项目source强改成目标项目，
也不能复制NodeRun来假装本项目生产。输出Artifact仍属于实际执行项目，并保留原输入限制与用途血缘。
消费项目的外发许可和来源限制同时成立才可新发送；签名URL不是许可。
来源后来撤销不丢弃已在途结果，后续新引用重新核验。分集成片按D2的EditSession/Export绑定独立验收。

完整制作计划的上下文来源也属于生产输入，即使实际请求只有文字提示词、没有显式参考图片。
媒体步骤在原计划/生成项/NodeRun身份下，按实际模型、连接、目的地以及creation、external_processing用途复核。
本地成片按creation、export用途复核，不使用文本模型准入代替。证据冻结于原NodeRun及原Operation，成功结算写入真实来源声明边。
公共素材与知识引用沿固定成员、固定版本和当前许可的窄查询处理；内部私有来源标识不得进入公开API或模型正文。

无物理来源声明的情况须有明确证据：自生成画面绑定真实父Artifact及原受控生产，人工出版知识绑定真实pin、版本、hash及已核无物理SourceLink的事实。
逻辑来源保留在原生产证明中，不能为凑边伪造Artifact、文件或来源声明。缺失的历史来源证明不能当作已知空来源。
后续新用途仍检查父产物、知识版本或来源当前许可，已受理的远端任务继续原身份核对，不因撤权重发。

自动与手工导出复用同一来源检查。已知来源由原正式Save回执关联到真实EditSession，后续手工Save不自动清源。
手工导出由本次明确操作授权，原Run完成或暂停不影响历史来源证明，不借此恢复原Run。
取材及结果发布前再次校验，MP4与SRT分别保留同一来源依据；业务读取返回安全投影并明示内部证明已省略，原存储与哈希不变。

I2/I3/I6/I8/I9的断点、拒绝与恢复测试必须沿真实受理/执行路径，不能用内存假状态替代PG并发或原Operation恢复。
