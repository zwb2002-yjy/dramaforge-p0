# MODEL_PROVIDER — 模型供应与 Provider 权威

Status: current（入口见 [CURRENT.md](CURRENT.md)）；
Provider 接入契约见 [adr/0005-provider-plugin-driven-configuration.md](adr/0005-provider-plugin-driven-configuration.md)。

新 Create 在提交标记前锁定并重新读取当前 Binding/Connection 资格，Catalog 与维护同步
共用事务协调锁，运行角色保持 Catalog 只读权限。准入必须匹配
最新连接和凭据修订以及该修订下的正向模型可见性证据。旧排队计划在轮换后失效；已提交
任务仍按原身份恢复。仅有 `@contract/...` 协议 Fixture 和 `/models` 可见性的动态模型
返回 `DYNAMIC_MODEL_CAPABILITY_UNVERIFIED`，在精确能力确认机制完成前不开放新 Create。
退役审查记录位于 `catalog_publication_events.json`，只降低唯一 Catalog 的发布资格，不
改写旧能力 JSON/Hash。Agnes Video V2.0 已按官方页面下线声明阻断新 Create；历史身份
和素材保留。无法匹配已冻结 Handler 的历史任务必须人工核对，不自动重发。

首批六个既有 Active 官方修订的可执行字段尚缺完整官方审核，已在同一发布事件文件
登记精确 revision/hash 的 `MODEL_OFFICIAL_EVIDENCE_GAP` 新 Create 限制。该限制由
候选资格、模型解析和提交前准入共同消费，不改变 lifecycle、Binding 或旧 Manifest。
只读查询仍显示冻结合同与候选知识，纯 Provider Compiler Fixture 可离线检查；候选
知识和账号目录成功均不能解除该冻结修订的限制。已提交任务的恢复不读取新准入事件。

## 当前唯一模型执行系统

Director 送入文本模型的上下文快照最多 512 KiB（UTF-8 字节）。超限在创建 Turn 和
模型调用前返回 `DIRECTOR_CONTEXT_TOO_LARGE`，要求缩小请求范围；不静默截断或改写
冻结上下文。输出 token 上限另行约束输出，不能替代该输入限制。

### 文本窗口与输出预留

文本连接的 `context_budget` 随现有 GatewayReference、连接修订及执行解析快照冻结。
`unverified` 明示窗口未核验，继续使用字节保护；旧引用缺少该字段时保持原 JSON 和指纹，
不补造模型窗口或产生配置修订。输出预留默认显式为 4096，用户配置的窗口、独立输入上限、
最大输出与本次预留分别校验，不能用输出限制代替输入检查。

用户明确配置 `strict` 时，当前唯一计数 profile 为 `vllm_chat_render_text_v1`，
限定同一受控 vLLM 0.24.0 文本 Chat 部署。版本依据固定为
[`ee0da84` 的 render 实现](https://github.com/vllm-project/vllm/blob/ee0da84ab9e04ac7610e28580af62c365e898389/vllm/entrypoints/serve/render/serving.py)。
计数复用固定 Proxy 实际的纯消息、参数和请求转换，只支持其选中的 generic OpenAI handler；
特殊 handler 在 render 前明确拒绝，不按模型名猜测窗口或把不同转换视为等价。
配置保存窗口、输出能力、tokenizer 配置 hash、计数方法版本与不含秘密的部署证据引用；
实际使用时核对同一上游的版本、模型卡窗口及 tokenizer 配置。元数据不可读或不匹配时拒绝。
这些检查依赖运营者管理的固定部署，不把任意服务自报版本当作全部部署参数或账户验证。
一次成功核验按“基地址 + 上游模型 + 合同 hash”在 Proxy 进程内最多复用 30 秒且只保留 64 条，
失败从不缓存；合同或 tokenizer hash 变化立即重新核验，TTL 内被原地替换的部署会短暂复用旧核验。
计数预检先校验密钥的模型权限、冻结身份及请求格式，再在取得部署锁之前预热静态核验。
取得锁后重新核对部署身份，缓存未命中时重新核验。生成在锁内消费一次性 proof 后再检查缓存，
若缓存已过期则重新核验部署。

计数通过既有内部 Proxy 的受限预检入口进行，只访问已保存基地址的固定 render 路径，
沿用原来源、目的地、连接和凭据权限；不接受另填计数 URL、不跟随重定向。
预检路由与所选模型均须在已认证数据密钥的权限内；冻结身份正确不替代密钥模型范围。
完整实际消息、工具调用/结果、工具定义和输出 schema 参与计数；当前 profile 不接受媒体、模板覆盖或截断。
严格部署下 `native_options` 只能落在可核验的线上字段内；越界选项在本地以
`DIRECTOR_TOKEN_OPTION_UNSUPPORTED` 拒绝（`generation_submitted=false`），不再伪装成内容不支持。
`unverified` 部署保持原样转发。
render 返回的 token IDs 只用于计算数量，不作为新日志保存。输入量及原输出预留须同时满足
共享窗口和声明的独立上限；上游自动缩小输出预留不能让超限请求变成通过。

Agent 仅在计数服务明确返回上下文超限后省略完整旧轮次并重新计数。超限回执携带实测
`input_tokens`，Agent 按允许输入比例缩放本地字节目标并重拟一次，直接跳到接近可容纳的
省略数；有界 pass 循环仍逐次精确计数并纠正估算误差，无实测计数的拒绝保持单组步进，
必需内容仍超限则停止。系统、工具、当前轮与有效软共识保持完整。
原始全文仅驻内存供拟合，Invocation 保存最后实际发送的消息、hash、省略数量、计数回执
与提交请求的声明式 wire 身份；已有调用按原省略范围恢复，不用新的投影或计数改写旧事实。
计数在守卫事务之外进行：每个有界 pass 从持久事实重建全部发送前检查，重建请求与已计数
请求的声明式 wire 身份一致才会提交，因此不会在计数窗口内继续持有项目锁，也不靠递归重入传递状态。

Agent、structured 主调用和 schema repair 都在各自生成提交标记前检查自己的请求；网络期间
释放事务，返回后重新核对项目权限与冻结身份。一次性短期 proof 绑定相同请求和合同，
发送时再次检查；失效不自动重计或生成。已完成、已开始提交或 unknown 的旧调用只读原身份，
不能靠重新计数触发重发。未核验计数不伪装成 exact，也不静默切模型或缩小输出预留。
预检是资料外发，沿原用途许可，不宣称免费。合同/合成上游测试不等于真实部署或生成质量验收。

来源登记、不可变来源快照和追加检查记录集中在
`backend/app/providers/model_sources/` 的三个 JSON 文件。来源目录只保存 URL、精确适用
范围及证据元数据，不能定义能力或替代 Manifest。原二十份捕获保持 `unreviewed`；
后续审核追加独立快照，十份新审核覆盖精确型号/API/地区及实际声明的字段。
HTTP 200、SDK 示例和 Compiler Fixture 不会自动赋予字段官方支持。

新合同的证据关联通过 `source_evidence.resolve_field_evidence` 解析：显式字段 override
优先，其次最近能力/输入组，最后操作组。字段必须有自身声明状态，父组不能把未知字段
升级为支持。`covers` 使用 JSON pointer；`reviewed_manifest_subtree_hash` 包含能力值、
支持状态和条件/派生/强制规则，排除来源及审核元数据。新增字段或修改值会使旧审核
失效；参数名及字面 JSON 中同名的 `checked_at/source_url` 仍属于能力语义。

维护命令 `scripts/model_source_evidence.py` 提供 `lint`、`register --record-json`、
`snapshot --record-json --body` 和 `check --record-json`，可用 `--root` 指定离线副本。
捕获快照必须提交实际哈希一致的正文；重复身份不同内容被拒绝，检查仅追加，旧时间戳
原样保留。命令不联网、不解密、不写 Manifest、不开放模型；并发写入直接拒绝。
来源后续修订采用新快照/检查 ID，旧引用继续解析。生产调用只读取 Manifest 能力，
不从 URL 内容或检查记录动态推断参数。

Catalog 的版本入口 `read_catalog_manifest` 读取冻结 V1 与类型化 V2。V2 显式区分
bounded / unknown / unlimited，支持未实现的编辑、延长与分层操作、逐素材和聚合限制、
声明式组合/派生规则。它通过同一 CapabilityResolver 校验实际输入和字段级证据，
最终选项再次检查组合约束；匹配成功不注册 Compiler 或开放 Create。V2 暂为候选，
Loader 拒绝未经实施发布的 Active。V2 Hash 排除生命周期和文档日期；V1 原算法、
JSON、Fixture 与历史执行语义冻结不变。

首批二十个型号/合同身份各有一个 V2 候选，覆盖原二十四个修订。`knowledge_projection`
把操作、参数、逐素材/聚合限制、分组来源、未知/冲突及实施状态投影到现有查询 API，
当前 Binding 的窄合同和附带的候选知识分别显示版本与 Hash。Candidate 的官方事实
不提升当前绑定资格，未实施操作不注册 Runtime。编译用的参数与固定输出事实分开：
例如帧率/产物格式和图层上限只作为协议观察；来源范围未知仍明示阻塞。
来源链接按实际引用的 Snapshot 单独投影，检查日期只来自该引用的追加检查，不能
借同一 URL 的另一个已审核型号授予支持。设置页的能力说明为只读；实际高级控件
继续使用已经实施的 CapabilitySpec，候选知识不注册输入控件或生成动作。

`scripts/audit_model_knowledge.py` 可把冻结 Inventory 与显式审核映射对照新候选，
分别报告身份覆盖、观察分类、结构化映射、来源证据、Compiler 和产品开放；只输出到
新的 `tmp/` 目录，不联网、不访问数据库、不发布。来源注记和退役事实保留在报告中，
不进入可执行能力覆盖的分母。检查日志变化不会改写既有修订。

项目尚未发布。模型执行统一为文件 Catalog/Manifest、具体 ProviderModelBinding、
Connection/Credential revision、严格 Compiler 和 ExecutionIdentitySnapshot。
未接入生产的 Global/Dynamic 第二套能力表、Policy/Protocol/Handler 表与 Cutover 预检
服务已退役；不保留旧系统回滚路径或自动转换旧运行计划。

- 新媒体 Create 只接受当前 active、合同可复现且通过账号验证的具体 Binding。
- Media Profile 可以引用 `binding:<UUID>`，同名模型不再按更新时间或供应商名字选第一条。
- 工作台参数按合同默认、已选 Profile、Shot common/native 覆盖顺序归并；Plan 冻结
  `requested_options`、`effective_options` 与逐字段 `option_sources`。缺失或 null 继承，
  0/false 保留，同层重复冲突与非法/未声明字段在排队前拒绝。视频生成时长独立于剪辑时长，
  必须显式提供、来自合同合法默认/固定值，或来自已实施的旧 Agnes 固定 5 秒合同；
  其它协议不再继承通用 5 秒猜测。历史项目绑定来源标为 `legacy_project_binding`，
  旧冻结快照的来源值保持原样。
- 当前参数可写集合由具体 Compiler 的 `workbench_option_fields` 与合同声明共同限定。
  能力查询返回同一集合的只读投影，固定值和未实施字段不可编辑；已存镜头设置的
  `source_contract_hash` 若与当前解析合同不符，预检以 `MODEL_OPTIONS_CONTRACT_CHANGED`
  阻断，直到用户核对后显式 Save。没有第二套可变模型能力或参数存储。
- Plan 的 `ui_mode_id` 表示用户输入模式，`input_contract_id` 表示匹配的 typed 合同；
  `mode_id` 保留现有已解析模式/合同标识，供冻结引用合同使用。只有首帧与首尾帧模式要求
  本 Shot Formal 首帧；文本、尾帧、全能参考按自己的有序角色与合同校验。未知模式、
  多义合同、错误顺序和多余素材拒绝，候选 V2 合同仍不自动开放生产。
- `execution-plan`、诊断 `compile-preview` 和 Worker 共用唯一冻结 Plan→Intent 转换。
  两种预览的 Plan/Wire 指纹及有效参数一致；诊断视图不返回原始 Prompt/Wire。
  逐字段有效参数来自实际 Wire 与经过校验的编译器转换证据，不回填原请求伪造生效；
  声明了却没有 Intent 字段或未进入 Wire/明确转换的参数阻断新执行。执行实现指纹同时
  覆盖转换、Wire 投影与媒体提交代码，历史执行实现失配保持阻断，不重解释或重发。
- 文本统一为 `litellm/<logical-alias>`；连接发现的模型使用
  `litellm/<connection-UUID>/<remote-model-id>`，不同地址与凭证不会互相覆盖。
- 单一文本请求是非空 messages 列表；图片素材是有序 reference_artifact_ids 列表。
  旧 prompt/system 简写、单 reference_artifact_id 和 translate_v2 不再是执行接口。
- 媒体通过工作台预览和显式确认，工作台冻结 WorkbenchExecutionPlan，实验图在排队前冻结相同 ExecutionModelResolution；Worker 缺少计划
  与已冻结执行身份时拒绝执行，不能转去重新选模型或单独生成。
- ProductCapabilityPolicy 是编译时的显式产品开放子集，不引入另一套策略存储。
- Agnes Video 2.5 / 2.5 Flash 的合同编译器将已声明的音频参考 HTTPS URL 按原顺序写入
  `audios` 数组，图像与音频分别保持各自的顺序，Artifact 身份记录仍保持完整输入顺序。
  数量限制、产品策略与发布资格分别校验；现有候选仍是 preview，离线 Wire 证明不代表
  真实生成或质量认证通过。接口字段见[官方说明](https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25-flash)。
- 实际提交在执行身份内保存产品策略快照及精确协议/实现指纹；属于原执行的冻结
  证据，不建立第二套 Policy、Handler 或 Runtime。历史身份没有这些事实时只报告
  阻塞，不能自动补造。当前策略与可见性重新检查只用于新 Create。
- ProviderAvailabilityEvidence 为模型、连接和凭证修订的追加证据，Availability 是其
  当前投影；静态合同、目录列表、账号执行验证和人工质量认证必须分别表述。

当前修订必须显式声明 implementation_status；contract_tested 还需可复现合同证据。
不再按旧 hash 白名单补足状态。preview 只可用于离线检查，不能注册为可执行绑定。
当前离线测试不证明任何实际账号或作品质量。

### 离线能力基线审计

`scripts/audit_model_capabilities.py` 复用唯一 Catalog Loader，冻结精确型号/协议/修订、
原文件与 Manifest Hash，枚举操作、参数、输入、限制和未结构化的功能声明，并核对
同一修订的 Fixture。首批统计为 Agnes、MiniMax、Volcengine；其他协议合同另列上下文。
目录声明、官方事实、Compiler 测试、产品开放与账号可用分别报告。型号级
`contract_tested` 与 Fixture 关联不能认证每条能力，逐能力实施验证缺证据时保持未核验。
Catalog 字段保留数量仅说明读取结果；声明值映射的分母是明确识别的官方能力事实，
SourceAnnotation 不进入能力分母，枚举值按一项事实统计。未评估、明确缺失和值失配
分别计数；未录入逐事实映射审核时不报告 0% 覆盖。路径和值吻合不认证完整 typed 合同
或 Compiler 实施。现有来源缺少审核
覆盖时，审计状态为 `unknown`，不改变既有合同或自动停用当前 Binding。
发布验收要求的显式新 Create 限制由发布事件投影单独报告，不把限制伪装为型号退役。

在 backend 质量容器的锁定环境中，以 `/workspace` 为工作目录运行：

```sh
PYTHONPATH=/workspace/backend uv run --project backend python scripts/audit_model_capabilities.py --output-dir /workspace/tmp/model-audit/new-check
```

可用 `--observations <JSON>` 附加人工核验的源码/数据库/官方资料记录，用
`--compare <前次审计JSON>` 检测同一修订 Hash 被修改。观察记录不提升能力证据等级。
原文陈述、型号/协议/区域适用性、合同证据状态独立记录；原文的 `documented_supported`
不提升适用性未核实的合同。新增观察字段没有显式状态时为 unknown，不继承父级肯定。

`--source-checks <JSON> --source-bodies <目录>` 可选读取已采集缓存：先核对原响应 Hash，
再以纯 JSON 解析正文（包括 Ark 的 `window._ROUTER_DATA` / `MDContent`），不执行
JavaScript。提取正文、HTTP 200 和正文 Hash 都不授予能力支持；原响应保持不变，
衍生正文写入新报告的 `source-texts/`。正文已获取但未审核为 `extracted_unreviewed`，
不应记为来源不可用。

该命令不联网、不访问数据库、不调用 Provider、不修改目录或运行状态；输出仅允许
位于 `tmp/` 的新目录，拒绝覆盖旧报告。一次性基线和误删审计不进入当前权威文档树。
它不代替官方来源审核、只读历史恢复预检或发布质量 Gate。

## Model Capability / Prompt Compiler 维护入口

逐模型字段、模式、参考槽位和修订只维护在版本化 Catalog/Manifest、Compiler 和合同
Fixture 中；可读矩阵由 [MODEL_SUPPORT](generated/MODEL_SUPPORT.md) 从源码生成。
官方来源及生命周期声明由 `model_sources/`、`capability_sources.py` 与 Catalog 发布事件
记录。供应商页面、项目开放子集和账户执行证据是三层不同证据；不能把历史来源日期或
fixture 状态当作当前账号认证，也不能据旧手写矩阵覆盖本文件的新 Create 阻断规则。

| 编译含义 | 必须证明的内容 |
|---|---|
| native | Manifest 声明、Compiler 实际写入 wire 且有 translation evidence；DTO 中有字段不等于已支持 |
| prompt-only | 进入已保存创作语义，无跨模型 native 参数或精确遵循保证 |
| unsupported | 精确修订未开放的参数/模式拒绝，不能夹入 extra_body 或丢弃输入伪装成功 |
| approximate | 给出原因，必须由用户显式接受；Agent 和只读 compile-preview 不代为确认 |

CreativeCapabilityCompiler / ShotLanguageCompiler 生成语义与 provenance/hash；Workbench
从已保存事实形成冻结计划，唯一 Plan-to-Intent 转换供预览和 Worker 共享。Compiler
拥有参数名及 wire 构造；Runtime 校验身份并发送，恢复使用原令牌，不重新选模型。
CapabilityRouter 的 validate/translate 不是所有 Worker 的逐函数路径，不能为精简而删除
有消费者的桥接层。参考始终保留 role、Artifact、指纹和次序，不按 role 去重。

能力查询、编译预览和冻结快照由
[ModelInspectionService](../backend/app/production/model_inspection.py) 提供，接口见
[API](API.md#read-only-model-capability--prompt-compiler)。预览使用占位引用，只证明合同
校验；账号、素材字节和传输可达性仍未验证。不输出原始 prompt/wire、Data URI、签名
URL 或凭据，不调用 submit/poll、下载对象、启动 TTS，也不创建 NodeRun、Operation 或
reference token。历史缺证据明确标缺失，不能用当前 Formal/Binding 补齐旧快照。
无命名输入模式的目录接受既有 text_to_image / first_frame 阶段语义，有命名合同只接受
实际声明的合同 ID；跨媒体阶段和未知模式拒绝。Agent 现经中立 ModelToolsPort
接入当前媒体 stage 的 model_capabilities / model_compile_preview，复用本节同一服务。
检查返回精确 Binding、Manifest、连接修订及身份 hash；预览必须回传匹配身份，
只预览已保存镜头的 prompt。工具不读取凭据、不调用 Provider、不创建 NodeRun/Operation
或传输 token；结果仍明确 account_verified/transport_verified=false。任意文本目录读取
尚未开放，避免把涉及凭据解析的路径误标为纯工具读取。后续
工具直接复用授权 service，不绕经本机 HTTP 或复制 SQL。

维护新能力时，以官方字段审核 → 限定产品子集 → 新 revision/fixture/hash →
compiler/validator/translation → 正负回归为顺序；不覆盖旧冻结身份。核对 Catalog→消费
Manifest、DTO→intent→wire→summary、有序参考、MIME/hash/scope、参数互斥和未知提交恢复。
已有回归见 `test_model_capability_compiler.py`、`test_model_inspection.py`、
`test_model_inspection_api.py`、`test_provider_wire_contract.py` 和
`test_reference_plan_compiler.py`；真实账号及作品验证仍须本次 Owner 授权。
文本模型与语音分别遵守下文的 Proxy 版本化身份及 voice_execution 合同，不从逻辑名称
推断上游型号、工具能力或音色质量，不增加自动回退。
Proxy 的 OpenAI 响应体 `model` 会回显请求别名；Director 的 `actual_model` 只采用
明确的上游模型响应头。缺少该证据时保持未知，不把请求别名冒充实际型号；冻结的
连接/部署身份仍独立保存，可追溯本次选择，不能用它伪造上游返回证据。

## 分层

LLM 配置通过现有工作空间连接的 `/gateway` 管理接口登记，`gateway_ref` 仅保存部署
UUID/版本别名、所属连接/空间、配置指纹、Key 修订和配置操作状态；上游 URL/Key 只在
LiteLLM DB 可修改。连接自身保存固定 Proxy 地址及其数据面凭据修订，不保存第二份上游 Key。
变更 URL/model 创建新部署版本；Key 轮换使用锁定版 PATCH API，保持逻辑选项和目标。
受管版本禁止原地换目标、保留引用不能删除；执行引用和 Key 变更共用单部署锁。
`gateway_registered` 只证明代理配置读后核验，**不证明上游已认证或真实生成成功**。

配置写入先提交持久标记；响应丢失或本地回写失败后仅按精确 ID 查询，不再次创建。
全局 Proxy URL/数据 Key 变化时旧连接失败关闭，必须显式迁移数据面身份，不能静默采用新部署。
受管连接不走旧凭据写入/发现接口；其保留命名空间不进入全局发现 Registry。
新文本生产 Registry 只接纳当前工作区的 ready 受管引用；旧直连及静态别名不再作为
新执行目标。历史 Profile 不自动改绑，无法解析原身份的旧计划明确受阻。

Proxy 部署已锁定 LiteLLM 1.96.0 的镜像 digest，并开启 DB 模型持久性。其独立网络
namespace 对目的 IP/端口默认拒绝，模型上游需要显式网络授权；不影响媒体网络。
当前请求禁止自动重放、跨模型 fallback、HTTP 重定向及请求级目标/凭据覆盖；同名
YAML/DB 创建会被拒绝。Master/SALT 不传给 API 或 Worker。详见
[部署边界](DEPLOYMENT.md) 和 [Proxy 配置](../infra/litellm/README.md)。
可变 Proxy UUID 不能单独充当不可变模型修订；请求同时携带冻结配置指纹和 Key 修订，
在 Proxy 内校验目标。旧记录、凭据与正式素材保持原样。

| 层                                         | 位置                                                                            | 职责                                                                                              |
| ------------------------------------------ | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| ProviderPlugin + ModelCatalogEntry         | backend/app/providers（registry、catalog_*）                                    | 只读插件契约：供应商名称、Base URL、协议、模型 ID、能力列表；前端不写死任何供应商事实             |
| ModelManifest                              | backend/app/providers/manifest.py                                               | 对外能力唯一事实源：模型、模式、参考槽位、输入约束                                                |
| Workspace Provider Connection / Credential | providers/models.py, connection_service.py, workspace_credentials.py, security/ | BYOK 加密凭据（Fernet）、不可变 connection/credential revision、key rotation 审计；界面不回读 Key |
| Production Model Profile                   | providers/model_profiles/                                                       | 项目/工作台级模型绑定与冻结                                                                       |
| ExecutionModelResolution                   | providers/model_resolution.py, execution_identity.py                            | 执行身份：冻结 model、binding、connection/credential revision、mode 与 reference identity         |
| TransportProfile                           | providers/transport.py, transport_registry.py                                   | 不可变协议事实声明（endpoint、认证方式、编码、poll/cancel），不含凭证与业务 payload               |
| Compiler / Runtime                         | providers/adapters_v2.py, runtime.py 与各 Provider 实现                         | Compiler 唯一构造 wire_request；Runtime 校验身份后原样提交并负责认证、网络、poll/resume           |
| Reference delivery                         | providers/reference_delivery.py, reference_roles.py                             | 严格参考槽位校验、有序多参考传输（不做 `dict[role, artifact]`）、URL/bytes 决策                   |
| 文本通道                                   | providers/litellm_adapter.py + providers/litellm_gateway + infra/litellm           | OpenAI 兼容 Chat HTTP 客户端；新业务只连接部署指定的内部 Proxy，不直连上游；DramaForge 不安装 litellm SDK |

当前媒体模型合同来自 `backend/app/providers/model_catalog/` 的版本化 JSON，
`catalog_loader.py` 统一加载、校验和计算 hash，active 清单只是派生视图。
`scripts/sync_model_catalog.py` 默认比较；显式 --apply 才写入。相同 identity 的
不同内容拒绝同步，变化必须新增 revision；旧 revision 只保留历史事实，不开放新 Create。
模型级列表证据仍按供应商声明的覆盖范围解释，不由缺少某个名称推断媒体账号不可用。

新 revision 可在同一 Manifest 的 operation 下声明 `input_contracts`、素材元数据界限、
输出参数和来源证据。`CapabilityResolver` 以实际输入匹配唯一合同，再应用产品开放策略；
V3 Validator 也从同一 Manifest 自动匹配新合同。当前明确的协议约束由各 Compiler 消费；不补造不存在的模式或供应商能力。Workbench 对新视频合同在预览选定产品开放的
首帧合同，并在 Worker 提交前复核；Compiler 再调用 Resolver 验证完整素材与输出参数。
新增模型仍须完成编译、绑定和账号验证才能真实执行。

Ark 视频新合同的编译入口要求调用方显式传入 `ProductCapabilityPolicy`；同一协议编译器
可以按合同编译首帧、首尾帧与图/视频/音频参考。Workbench 只传入 Formal 首帧策略，
因此不会自行开放其他输入。MiniMax 图片新合同已支持文生图与单角色参考图的协议
编译，且同样要求显式产品策略；当前产品产物链只接收 URL 格式的单张结果。
Ark 图片新合同也用同一编译器处理有序多参考 `image[]`，数量和素材类型由合同校验；
当前工作台仍只开放单张参考。编译器要求单张 URL 结果，并拒绝无法映射到具体
`widthxheight` 尺寸的比例要求。多参考协议字段依据
[方舟图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=en)。
Agnes 图片与视频编译器保留旧 revision 的冻结请求，同时可按 InputContract 编译
2.5 候选的多图、首尾帧及视频参考请求；未核实的音频参考 wire shape 明确失败。
2.5 的官方资料使用 `apihub.agnes-ai.com`，当前运行 Profile 使用 China host，
  因此旧候选仍为 preview，不能仅凭静态资料启用当前 Profile 或账号 Binding。
  2026-11-03 核对官方中国区文档后，Image / Video 2.5 Flash 增加独立的
  `cn-2026-11-03-r1` 可执行修订，复用现有 schema-1 InputContract Compiler 和 Runtime。
  生图开放文生图及单图参考、URL 输出；视频开放文字、首尾帧及图片/音频参考，固定 720P、4–12 秒。
  该修订的官方字段来源和编译合同分别记录，当前账号仍须精确目录验证；不升级旧候选或退役 Binding。
  新视频任务在恢复令牌中冻结模型名，用于 `/agnesapi` 查询的 `model_name`；旧令牌不从当前设置补造模型。
  Agnes 视频提交另外在同一 ProviderOperation 的 response_summary 中保存发送边界诊断：
  配置未发送、连接失败、结果未知、收到 HTTP 响应、已取得任务 ID 分别记录；仅保存白名单追踪头、
  HTTP 状态生成的固定错误摘要及耗时，不提取 JSON/HTML/纯文本响应中的错误正文，
  也不回显任意追踪头。替换已知 Key/完整提示词无法保证部分回显和编码文本安全。
  仅保留有界 hex/UUID 请求 ID、CF-Ray 格式 ID、已知服务标识和传输错误类别；
  新写入与历史诊断读取共用同一安全投影，制作总览、历史、快照及执行详情移除旧错误摘要中的
  响应摘录。原始数据库证据不改写；不保存 Key、提示词片段或原始响应正文。
  历史记录没有诊断时明确缺失，不根据当前配置补造。HTTP 响应不等于模型任务已经受理。
MiniMax 视频新合同也要求显式产品策略；同一个 V2 编译器按 Manifest 的时长、分辨率、
比例和可选 `extra` 生成 H3 / H3-Max 请求，旧 H3 revision 保持原首帧请求形状。
Workbench 对声明 `input_contracts` 的新 revision 从实际素材自动选合同；该入口的视频
产品策略目前只开放 Formal 首帧。预览发现 Formal 与其他视频参考并存会明确失败；
Worker 在提交前按已解析素材重算合同并核对冻结计划。未声明 `input_contracts` 的
既有冻结 revision 继续按其显式模式执行，包括下文的 MiniMax H3 v2 文生视频和
SGLang H3 T2VA / Ref2VA / FL2VA；它们不会因新合同入口的限制而被退回到首帧模式。
`GET /api/v1/provider-plugins` 为每个 active 模型返回由 Manifest 派生的
`capability_summary`：`accepts` 表示供应商声明，`product_open` 表示当前 Workbench
子集，`limits` 表示参考数量上界。这是只读提示；账号可用性和 Binding 证据另行读取，
最终生成前仍以 Resolver、Workbench 与 Worker 的校验为准。
目录 API 也返回 preview 与历史 revision 供管理界面查看；只有 active、已通过合同测试的
revision 会报告工作台开放子集，且只有 active revision 可新建 Binding。
插件以 `kind` 区分 `media`（发现的模型须匹配目录合同并建 Binding）与 `text`（LiteLLM /
OpenAI 兼容 Chat 连接，发现的别名直接成为 `litellm/{connection_id}/{alias}` 模型）。
`GET /api/v1/models` 以 `source` 区分 `workspace`（本工作空间连接下的 Binding 或文本
别名）与 `installed`（进程级目录或网关配置）；供应商面板的模型启用与项目覆盖只提供
`workspace` 模型，进程级网关别名保留为内部回退，不与工作空间模型并列。
官方能力中不属于当前 `image.generate` / `video.generate` 合同的编辑、延长、组图和
图层操作，记录在 Manifest 的 `documented_features`，不会因此变成可执行 Product 能力。
模型及 revision 的参数矩阵由
[generated/MODEL_SUPPORT.md](generated/MODEL_SUPPORT.md) 从目录生成；账号验证与认证
是工作空间 Binding 的状态，静态文档不推断它们。

媒体由统一的 Compiler 构造请求、Provider Runtime 执行；`ModelAdapter` 复用这些合同。
文本由 `litellm_adapter.py` 的 `LiteLLMModelAdapter` 构造 Chat 请求，经
`LiteLLMGatewayClient` 向唯一内部 Proxy 提交；上游兼容端点由受限管理 API 写入 Proxy DB，
工作空间的 URL 不再作为新文本生产请求的直接目标。
固定契约 fixture 在 `fixtures/providers/contracts/`（由
`backend/tests/unit/test_provider_catalog.py` 校验）。

旧 dict Adapter（Agnes / Ark 的 `*Adapter` class）、`providers/base.py` 的旧
Protocol/DTO，以及无调用方的 `providers/openai.py`、`providers/fake.py` 已经删除；
未被调用的 `providers/connection.py` 纯 DTO 也已删除；持久连接唯一使用
`providers/models.py::ProviderConnection`，不保留同名第二份连接模型。
退役判定与替代关系记录在 `scripts/provider_authority_map.json`，
`scripts/check_provider_authority.py` 在门禁中确认它们保持缺席、替代实现始终存在。

## 协议声明、编译与网络执行

- `TransportProfile` / `AuthSpec` / `PollSpec` 是不可变声明；`async_poll` 必须有
  poll 合同，轮询间隔若提供必须是正有限数。声明不生成模型 payload，也不持有 Key。
- 媒体 Compiler 负责确定 `wire_request` 的模型与全部 body。Runtime 在网络前检查
  provider / protocol profile / operation 与自身一致，并要求 wire `model` 与编译
  envelope 的 `model_id` 一致；拒绝 mismatch，不使用配置默认模型修补。
- Runtime 负责从连接修订读取配置、认证头、请求发送、poll/cancel/resume；发送时
  不重编译、不改变 Compiler body。已有持久 request/resume 格式不因该分层变化。
- 文本仍走专用 LiteLLM 通道；不要把文本协议声明强行套到媒体 submit/poll 之上。

### 协议级发现与能力合同

- 连接扩展的单位是**协议**，不是「供应商 × 模型」：同一个协议适配器可以服务
  Agnes、企业网关或其他满足该协议合同的模型 ID。媒体远端 ID 由工作空间的
  `ProviderModelBinding` 保存并在执行身份中冻结；文本目前另有动态 registry 与逻辑
  profile 绑定。Compiler 或 Runtime 不能用默认模型替换已选模型。
- `auth_models` 是只读目录探测：使用当前连接修订的 URL 与认证方式读取精确远端 ID，
  不证明生成、参考素材或高级参数可用。新文本执行只接受已通过内部 Proxy 管理登记的
  冻结引用；历史静态别名及直连目录不再成为新文本模型。
- Agnes / MiniMax / Ark 视频 Create 返回远端任务 ID 时，即使 HTTP 为 429 或其他错误，
  也保留该身份进入查询路径；不能丢弃任务 ID 后按限流重新提交 Create。
  这是本项目防重复提交的恢复规则，不是供应商保证错误状态代表受理成功。Agnes 诊断
  `accepted` 仅表示取得远端 ID；保留原 HTTP 状态，异常响应显示待查询确认。
  [官方 Video 2.5 合同](https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25) 定义了字符串
  任务 ID、查询方式及错误码，但未承诺任意错误 HTTP + ID 等同成功受理；只有后续原任务
  查询的完成状态和产物才证明执行结果，不重发 Create。
  MiniMax / Ark 未返回费用时记录 `not_reported`，不伪造零费用。取消仅在响应明确给出
  `cancelled/canceled` 时记作远端确认；请求已受理、失败或响应丢失继续查询原任务。
  Agnes 当前没有实现取消协议，返回 `unsupported`，不能记作已取消。
- `openai_media_v1` 保留已有媒体合同及历史 resume 的解析。新同步图片使用独立版本
  `openai_images_v2`，在同一 Catalog/Binding 体系选择 `@contract/openai-images-v2 / v1`，
  远端 ID 手填或目录发现，不能按模型名称推断能力。管理员 API 允许先保存手填绑定，
  但无精确目录证据时保持未验证，不能 Create。维护命令 `sync_model_catalog --apply`
  发布已有受控合同；应用不上传任意能力 JSON，也不新增运行时目录表。
- 首版 Images 合同只支持非空 prompt（最多 4096 字符）、单张 `1024x1024` 文生图；
  方图通过镜头已保存的 `common_options.aspect_ratio=1:1` 显式选择。未选时沿用项目画幅，
  不匹配即在预览阻断。没有图像编辑、参考图、seed 或隐式尺寸近似。
  接受 `data[0].b64_json`、同连接 origin 的 `data[0].url` 或二进制 PNG/JPEG/WebP，
  限 24 MiB HTTP 响应、16 MiB 图像、1024 方图单帧，验证后归一为 PNG 入现有 Artifact。
  URL 不跟重定向，认证只发向被冻结的同源连接；任意文件路径及外部 URL 拒绝。
  同步结果不发明远端 task ID，不 poll；收到响应后丢失本地结果须人工核验，不能重发。
- `auth_mode=bearer` 仍要求真实凭证修订；只有显式支持的媒体协议可选 `none`，其连接、
  修订与执行身份保留明确 NULL，不创建假 Key、不发送 Authorization。两者均覆盖进程
  默认认证配置。明文 LAN 仍受精确部署白名单和出站保护；无 Key 不等于开放任意内网。
  `408/429/5xx`、传输中断与不认识的成功返回一律保留未知提交状态，不能自动创建重试。
- 设置页仅列已实现的协议，支持的无认证/手填方式由插件元数据驱动；保存手填 ID 不等于
  认证或生成验证。模型列表分别展示目录、合同、生成产物和质量事实。当前修订的生成
  记录由现有成功 ProviderOperation → 完成 NodeRun → 可用 Artifact 只读投影，精确匹配
  连接/凭据/绑定/目录 Hash；它不是浏览器预览通过或画质认证，也不替代独立 LIVE 验收。
- `openai_json_video_v1` 是独立的 JSON 文生视频请求协议，复用现有 Compiler/Runtime。
  连接填写 API base prefix，模型 ID 来自该连接的目录或明确手填；无认证须显式选 `none`，
  不借用进程默认 Key。请求候选 `@contract/json-video-t2v-v1 / v1` 只发送
  `model/prompt/seconds/size` 到相对路径 `/videos`，不接受首帧、参考素材、Seed 或音频控制。
  首版请求子集固定 `seconds=5`、`size=832x480`；`adaptive` 明确记录为该尺寸的 26:15，
  不能冒称 16:9 或静默适配项目画幅。这是请求子集，不是实际产物已经达标的证明。
  当前合同保持 preview/documented，需单独核实实际媒体的时长、编码和播放兼容性，
  目录返回与生成受理均不提升资格。异步响应 fixture、实际接口结果与产物验收分开记录，
  不把接口能生成和下载推广成该型号完全兼容，也不把短片段改记为请求时长。
  完成结果只从冻结连接的同源 `/videos/{id}/content` 下载，不把返回的服务器文件路径
  当作本地文件；该协议不声明取消支持。旧协议、旧执行身份和旧绑定不重解释。
- 通用媒体 Create 的不认识成功响应、408/429/5xx 均保留 `unknown_submission`，
  不自动换路径、补造任务 ID 或重发；明确的其他 4xx 拒绝仍记录为失败。
- SGLang H3 的 `@contract/sglang-h3-t2v-v1` 是独立的 `video.t2v` 合同：零图片
  输入，`t2va` 任务，经 `/v1/videos` multipart 提交、按任务 ID 轮询并读取
  `/content`。这不是 MiniMax 云 API `minimax_cn_v1` 的首帧合同。工作空间保存
  局域网服务 URL；从 `/v1/models` 发现的精确模型 ID 由用户绑定，代码不保存
  任何特定 IP 或该实例模型 ID。目录/认证通过仅证明当次可读，不证明生成、画质
  或费用；真实生成仍须 Owner 明确触发。
  完成后的局域网 `/content` 只由已冻结连接的 Runtime 读取并交给媒体字节校验；
  通用产物 URL 下载器继续仅接受公网 HTTPS，不开放任意私网抓取。
- `@contract/sglang-h3-ref2va-v1` 单独描述加载了 Ref2VA 分区的 H3 服务，
  初始 `v1` 声明参考图、参考视频、参考音频槽位（各最多一份、至少有一份），固定 5 秒。
  Compiler 将保存的 Artifact 字节按用户顺序编码为 `conditions` 的 `image` / `video` /
  `audio` data URI，使用 `task=ref2va` 的 JSON 请求；不自动拿正式关键帧替代参考素材。
  `/v1/models` 的模型 ID 与 `/model_info` 的粗粒度 `TI2V` 均不足以判断实际分区，
  必须依据当前实例生成结果选合同。旧 T2V 绑定与运行身份不改写；同一个发现模型可按
  不同合同创建独立绑定，再显式切换项目绑定。该协议形状依据
  [SGLang H3 cookbook](https://github.com/sgl-project/sglang/blob/main/docs/cookbook/diffusion/MiniMax/MiniMax-H3.mdx)。
- 本地 H3 的 `@contract/sglang-h3-fl2va-v1` 是另一份协议合同，不共享 Ref2VA
  的输入语义。它覆盖零图 `task=t2va`、正式首帧、已保存尾帧、正式首帧+已保存尾帧；
  后三者用 `task=fl2va`，按顺序传 `role=keyframe`、`frame_index=0/-1` 的
  图片 data URI。固定 5 秒、768 短边、原生音频、`9:16`/`16:9`，经 JSON
  `/v1/videos` 提交并按同一连接轮询/下载。能力、请求体、绑定的精确目录 ID 和
  连接修订均进入冻结执行身份；绝不按模型名称猜分区或把 Ref2VA 参考图当首帧。
  T2VA、FL2VA、Ref2VA 的可编译修订由受控注册决定，统一只接受已检验的 5 秒输出；
  未注册修订明确拒绝，不继承其他修订的 task。现有远端任务仅按原身份恢复，未知实现
  保留显式阻断；合同测试不代表某个真实实例、权重分区或音视频质量已验收。
- Ref2VA 的不可变 `v2` 目录修订沿用相同合同 ID，扩展到最多 9 图、3 视频、
  3 音频且总数不超过 12；至少一份参考素材。输入按已保存顺序编码，图片只是
  语义参考，不是画面端点。旧 `v1` 每类最多一份的合同与已有绑定保持原样。
  视频/音频每段 2–15 秒，每类总时长不超过 15 秒。计划预检读取 Artifact 的
  已验证时长，未知时长、单段或累计超限在排队前拒绝；Compiler 在提交前复核。
  媒体类型、单项数量、混合总数、总字节数亦在提交前检查。
  官网完整 H3 系统还包含 Context-IR 和 2K 再生成；本地上述两合同只覆盖
  H3-Base 的 768 短边视频生成，不把这些托管能力混同为已本地部署。
  依据 [官方模型卡](https://huggingface.co/MiniMaxAI/MiniMax-H3) 与
  [SGLang 调用示例](https://github.com/sgl-project/sglang/blob/main/docs/cookbook/diffusion/MiniMax/MiniMax-H3.mdx)。
- MiniMax 官方托管 H3 的 `minimax_cn_v1` 目录修订 `MiniMax-H3/v2` 同时声明
  `video.i2v.first_frame` 与 `video.t2v`，每种能力投影独立的输入槽和输出规则。
  首帧模式仍需正式关键帧、`768P` / `adaptive`；纯文本模式没有参考槽，
  `POST /v2/video_generation` 的 `content` 仅包含 `text`，固定 5 秒、`2K`、
  明确 `9:16` 或 `16:9` 比例。官方 H3 在该模式生成原生音频，产品不提供
  关闭音频的虚假开关。`v1` 历史目录项保留原语义，不改变已有冻结执行。
  该合同依据 [MiniMax 官方 H3 说明](https://www.minimax.cn/news/minimax-h3-open-source)
  和 [官方 CLI 的 V2 请求校验](https://github.com/MiniMax-AI/cli/blob/main/src/video/v2.ts)，
  以 `fixtures/providers/contracts/minimax-h3.json` 锁定 wire 样例和清单哈希。
- 不符合该协议的原生端点仍按**协议**增加一个 Adapter（例如 `agnes_cn_v1`、
  `ark_cn_v1`），而不是为每个新模型复制一套适配代码。未声明的协议或能力继续
  fail-closed，不能仅凭 `/v1/models` 的返回值执行。

### 本地 H3 分区接入矩阵

| 权重分区 | 产品输入模式 | 保存的输入 | 调用规则 |
| --- | --- | --- | --- |
| FL2VA | `text_to_video` | 无媒体 | `task=t2va`，`conditions=[]` |
| FL2VA | `first_frame` | 正式关键帧 | `task=fl2va`，`keyframe`，`frame_index=0` |
| FL2VA | `last_frame` | 一张尾帧绑定 | `task=fl2va`，`keyframe`，`frame_index=-1` |
| FL2VA | `first_last_frame` | 正式关键帧 + 一张尾帧绑定 | `task=fl2va`，顺序为首帧、尾帧 |
| Ref2VA `v2` | `omni_reference` | 1–12 份参考，最多 9 图 / 3 视频 / 3 音频 | `task=ref2va`，`role=reference`，保持保存的引用顺序 |

以上接入统一采用 SGLang `/v1/videos` JSON 创建、任务轮询、`/content` 下载，
产品输出固定为 5 秒、768 短边、`9:16`/`16:9`、原生音频。官方权重本身支持
4–15 秒及更多比例；该产品合同只承诺表中的输出范围。

配置流程：模型连接选择 OpenAI 兼容媒体协议，保存服务 URL 与凭证并显式读取
模型目录；将远端精确模型 ID 绑定到相应 FL2VA 或 Ref2VA `v2` 合同；在默认模型
或项目模型中明确选该绑定；镜头页面选择对应输入模式。项目覆盖优先于工作空间
默认，设置页当前展示的连接不改变生产模型。调用冻结 URL、凭证修订、合同修订、
远端模型 ID、模式与输入身份；切换设置不改写已排队或完成的任务。

BF16 或量化权重只要由同一 SGLang H3 协议提供相同分区能力，可使用相同合同；
服务实际支持的任务仍需部署配置和执行证据确认。vLLM、diffusers、ComfyUI 或其他
任意权重不会因名称含 H3 自动获得兼容性；它们须暴露相同协议或另有协议适配。

## 文本凭证边界

新文本连接保存内部 Proxy 数据凭据及非秘密 `gateway_ref`，上游 Key 仅由 Proxy 持有。
仅 `gateway_registered` 且当前 Revision 与 ready 引用一致时注册
`litellm/<connection-UUID>/<versioned-alias>`。每次请求携带固定部署 UUID、工作空间、
连接、配置哈希及 Key 修订；Proxy 在同一锁中检查并执行，Key 轮换使旧冻结修订显式失败。
多条可用文本连接必须显式选择；不按列表排序改用其他模型。目录发现仅提供可见性，
不授予 Chat、工具、流式或结构化输出能力。`chat_text_v1` 是管理员显式选定的保守 Chat 合同。

`chat_tools_v1` 是显式可选的工具消息合同，支持 assistant tool_calls、tool role、
call_id、JSON 对象参数以及 usage/stop_reason。注册引用、换 Key 和模型解析保留该合同；
旧 chat_text_v1 不自动升级，工具能力仍为 unknown。工具合同声明不等于真实模型
工具选择质量或账号验收；Director Agent 在未知工具能力时拒绝启动。
非法响应明确失败、不自动重发；可能已提交的超时仍保留 unknown_submission。

历史直连和静态 `script-quality` / `script-fast` 不参与新生产注册；已有 Profile 不自动改绑。
历史结果、凭据与修订继续可读。已 prepared 且未提交的持久文本执行要求人工重建并使用
新请求键，不在重启时重新解析新模型。已提交但未知的 Invocation 继续禁止重放。

仅 DF→Proxy 的 ConnectError、ConnectTimeout、PoolTimeout 能证明本次尚未发送，最多
同一 URL/部署重试一次；429/503/408、读写错误、响应丢失不自动重发。Proxy→上游重试为零。
`df_proxy_transport_attempts` 与 Proxy 回执重试数分开记录。当前客户端不开放 SSE；业务
JSON 修复仍单独记录 Invocation，不能由传输错误触发。

## 连接目标的两道 egress 门（当前实现）

工作空间提供的 `base_url` 决定凭证流向，验证分两层（实现：`host_guard.py`、
`egress.py`）：

1. **写入时静态门**：连接 create/patch 校验 scheme、内嵌凭证、metadata 主机与
   IP 字面量分类。私有/回环地址需 `PROVIDER_BASE_URL_ALLOW_PRIVATE`；明文 HTTP
   仅允许 `PROVIDER_TRUSTED_HTTP_NETWORKS` 声明网段内的 IP 字面量（整地址空间
   条目在启动时拒绝）。硬禁止类别（链路本地、组播、未指定、保留、共享/CGNAT）
   先于私有许可判定，且不可被任何开关放行。
2. **连接时 egress 门**：每次请求在连接池前重新执行 URL 策略，旧连接也不能
   绕过 HTTPS/可信 HTTP 限制。媒体 Runtime、工作空间文本连接与探测的每条 TCP 连接先解析目标、
   对全部解析地址分类，再与已验证地址建连（地址固定，防 DNS 重绑定）；任一
   解析地址不合格即整体失败，凭证不离开进程。保存于旧策略下的连接在每个新
   socket 上重新校验。
   DNS 与 TCP 地址尝试共用连接超时；全量地址通过校验后，只有在尚未取得连接、
   尚未发送 HTTP 请求时，才可尝试同次解析中的其他已验证地址，不重新解析或重发请求。

由运维直接配置的内部 LiteLLM Proxy 地址保持其独立部署信任边界；工作空间文本
连接使用以上 egress 门。`test_v1_preview_matrix.py` 从活跃的 schema-1 图片和视频目录
及模式声明检查 Workbench 预览覆盖，分别断言编译成功、缺少参考和不支持的输入，
并要求每个图片和视频模型至少有一个成功用例。语音冻结和请求合同由
`test_speech_runtime.py` 验证。真实账号、网络及生成能力按实际执行证据确认。

`@contract/agnes-video-openai-async-v2` 已通过目录发布事件退役：没有任何
AgnesVideoCompiler 分支接受该 schema-1 方言（2.5 输出约束且无 input_contracts），
该条目从未可执行；同一 2.5 异步线协议的当前表示是 typed schema-2 修订
（preview `agnes-video-2.5`，带 input_contracts 与产品策略）。重新激活需要
经验证的合同 fixture 与编译器方言决策，不允许翻转生命周期。

## 不可绕过的规则

1. **无静默回退**：选择 X 不静默运行 Y；unsupported input fail-closed 且不
   产生 Provider 请求。
2. **Image Generate / Image Edit 真正分离**，不共用一个能力描述。
3. **输入模式由 InputModeSpec 声明**，不能用普通字段互斥替代。
4. **参考槽位严格校验**：未声明的 input slot 不能被 validator 忽略；
   多参考必须有序传输。
5. **Capability 与 Mode 职责分离**，能力词汇收敛。
6. 凭证只在加密层流动：不写入 `.env.example`、Git、日志或证据文件；
   ProviderOperation 记录 provider、完整模型 ID、Profile、引用
   Artifact ID/哈希、提交状态和远端任务 ID，但绝不记录 Key、签名 URL
   或原始私密素材。

## 首版延期（deferred）

- **Provider Connection 删除**：连接可启用/停用；删除操作延期到后续版本，
  首版只提供停用。项目设置将媒体默认保存到项目模型方案，旧项目 Provider Binding 仅用于只读核对。

## 质量认证不是执行准入

`ProviderModelBinding.quality_gated` 表示**已有人工验收过该绑定的代表产物**
（`ProviderQualityEvidence`：一次带人工接受的身份复核或视频漂移复核）。它属于
**质量认证 / 正式支持证据**，会通过 `ModelCandidateRead.certified` 与
`CandidateEvaluation.certified` 对外呈现。

它**不是**普通执行或实验线的硬准入条件：缺少它的绑定仍可生成、仍可用于实验分支，
`app.providers.eligibility.evaluate_candidate` 不会因此产生 blocking issue。
真正会 fail-closed 的是：绑定/连接停用、未登记能力文档、未通过契约测试、账号未验证、
目录或 manifest 不匹配、以及所需能力/参考槽位缺失（决策日期 2026-09-19）。

## 设置界面的事实边界

- 连接、凭证、目录、模型绑定与人工质量认证分开解释：保存地址 / Key 不代表
  认证通过，插件目录不代表账号可见，某模型证据不连带其他模型。
- 「认证 / 模型目录」探测会把供应商返回的模型 ID 保存在不可变证据中。设置页据此
  展示发现 ID 并允许媒体用户选择本地执行合同；没有发现结果时仍有插件目录选项。
  账号返回但尚无精确目录项的模型可显式复用兼容合同。这不证明远端接受该合同，
  也不能仅凭 ID 推断图片 / 视频能力、参考槽位或参数协议。
- 媒体服务地址使用独立草稿，空输入不回弹为旧地址；媒体轮换 Key 不保存地址草稿。
  已保存的文本连接同样分别保存地址与更换 Key；新增连接的 URL / Key 一次创建。
  切换供应商 / 工作空间清除未提交凭证与旧操作反馈；凭证从不回读。
- 选择目录模型只更新本地选择，点击「添加模型绑定」才写入；绑定所选项目
  仍需另一显式操作。历史合同、停用连接 / 绑定和未验证状态不伪装为可用。
- 连接、探测证据和绑定分别呈现读取中、读取失败、成功但为空；探测接口返回
  HTTP 成功但业务状态失败，不显示成功提示。当前认证状态读取后端按连接版本核对的
  `verification_status`；历史 probe 的时间顺序不能覆盖当前状态，因为可能包含旧凭证
  的迟到失败。旧通过仅标注为历史证据。变更配置后重新读取事实，不自动探测。
  连接与目录证据在读取接口中返回 `connection_revision_id`；可选目录只采用当前版本
  的成功记录，更换地址或 Key 后不再用旧账号的模型列表标注“可用”。
- 平台模型设置提供文本模型的「启用」操作，通过工作空间语言方案写入规划槽。
  同一文本模型已保存的参数继续保留。图片、视频和语音须在项目设置保存具体绑定。
  保存只校验修改的项。停用绑定可继续显示为历史选择，生成前按当前连接与合同检查资格。
  版本冲突刷新当前配置并显示错误，用户可核对后重新选择。
- 从作品进入设置时保留已校验的返回路径，按当前工作空间作品列表选定上下文。
  只读摘要展示方案解析 API 返回的完整模型 ID、来源和方案版本，并与保存的
  项目供应商绑定分列；缺失结果标为「未确认」，不推断未配置或已就绪。
  摘要不是运行中任务的执行身份；真实已用模型仍以生产记录中的冻结身份为准。
- 生产入口额外读取 `GET /projects/{project_id}/execution-models/preflight`。该接口
  使用与执行计划相同的 `ExecutionModelResolver`，分别返回关键帧 / 视频最终解析到的
  binding、完整模型 ID、来源和阻塞原因；逻辑方案显示“使用默认方案”但没有可执行
  Provider binding 时必须在提交前阻塞，不能等第一次生成再暴露错误。

- 项目媒体默认含语音绑定与默认音色。已有单次语音选择可显式覆盖绑定、音色及语速。
  `voice_config` 冻结语音执行身份，Worker 依该身份执行。配置读取反映当前选择及合同状态。
  旧 Edge TTS / eSpeak 身份继续供历史记录读取，现行语音绑定资格由当前连接与合同判断。

当前只读 API `model-bindings/effective` 会省略无法解析的环节，不能完整说明阻塞
原因；前端不另写 resolver 填补空缺。当前尚未提供独立的 Owner paid-probe 授权合同，
因此设置页不提供生成式探测入口，后端同样拒绝派发。认证 / 模型目录检查仍须用户显式
点击（含「添加供应商」中的「连接并读取模型」），页面访问和刷新不会运行它。

### 认证失效、历史证据与付费探测的后端边界

- `auth_models` 明确返回 HTTP 401 / 403 时，只撤销本次探测对应的**当前连接版本**
  的认证投影：`verification_status=failed`、清空 `verified_at`、将该连接的模型绑定
  `account_verified` 清为 false。连接不自动停用，用户可以核对配置后显式重新认证。
- 超时、网络失败、429 / 5xx、无效或空目录并不能证明凭证被拒绝：记录失败 evidence，
  不清除此前认证，也不将本次失败显示为成功。认证通过仍只表示过去一次检查成功，
  不保证现在的网络、配额或任务执行可用。
- 探测开始时固定不可变 connection revision 与 credential revision，返回后重新读取并
  锁定当前连接再比对；旧版本迟到的成功或失败只进入历史记录，不能认证或撤销新版本。
  更换凭证 / 地址清理当前可用性和质量投影，但保留不可变 revision、能力 evidence 与
  人工质量 evidence。明确认证拒绝不抹除此前质量证据，执行仍被账号认证状态阻止。
- `POST /api/v1/workspaces/{workspace_id}/provider-connections/{connection_id}/probes`
  在加载凭证、创建客户端或处理参考产物前，以 `PAID_PROBE_AUTHORIZATION_UNAVAILABLE`
  （HTTP 422）拒绝 `image_t2i` / `image_i2i` / `video_i2v`，即使插件漏标付费能力
  也不例外；ProbeRequest 不含任何「确认已付费」字段。
  仅未标付费的 `auth_models` 与查询已有远端任务的 `video_poll_download` 保持可用；
  插件若将它们标为付费也会阻止。该查询不创建新生成任务，成功不自动认证模型绑定。
  已有任务查询通过当前精确连接/凭证修订配置的统一Runtime发送同一远端ID的GET；
  不再构造另一套Hub创建客户端。Agnes、MiniMax、Ark的旧创建/取消封装及不可达的
  生成探针分支已移除；Compiler和Runtime是媒体创建与任务协议的唯一实现。
  这是缺少独立 paid-probe 授权合同期间的 fail-closed，不是已实现的 Owner 授权。

## 冻结接入合同与账号证据

以下参数来自冻结源码合同，不代表当前账号已通过验证。活动、候选和历史 revision 的
完整列表与参数见 [生成矩阵](generated/MODEL_SUPPORT.md)；逐账号证据仍按具体连接、
凭证修订、远端模型和操作判断。MiniMax H3 只提供当前 active 修订，其显式
文生视频与首帧模式，不能用 v1 的参数说明替代 v2。

| 供应商   | 插件 / Profile          | 默认视频模型                 | 调用方式                                           | 当前产品范围                                                          |
| -------- | ----------------------- | ---------------------------- | -------------------------------------------------- | --------------------------------------------------------------------- |
| MiniMax | `minimax/minimax_cn_v1` | `MiniMax-H3` v2 | `POST /v2/video_generation`，异步查询并下载 | 首帧模式：768P、5 秒、adaptive；文生视频：2K、5 秒、9:16/16:9、原生音频。两者按冻结模式校验 |
| 火山方舟 | `volcengine/ark_cn_v1`  | `doubao-seedance-2-0-260128` | `POST /contents/generations/tasks`，按任务 ID 查询 | 一个公网 HTTPS 首帧；音频、时长、多参考和可信素材能力尚未进入产品合同 |

Seedance 1.0 Pro 旧目录项保留以避免既有绑定失效；新连接优先 Seedance 2.0。
模型 ID 是否对账号可见以当天账号探测结果为准。

## 真实接入流程与停止条件

流程：「模型设置」→ 选择已有预设或添加自定义供应商 → 填写地址与 Key →「连接并读取模型」
先运行不付费的认证 / 模型目录（401/403 或目录缺失即停止）→ 勾选要用的模型并创建
绑定（模型出现在当前连接修订最近一次通过的目录读取中即继承该次账号可见证据，
精确目录项与复用其他目录项的发现 ID 规则一致）→ 在模型列表点击「启用」。
当前尚未提供独立的 Owner paid-probe 授权合同，设置页和后端均阻止生成式探测。
首次真实生成走正常生产入口并由 Owner 明确触发，不通过其他入口绕开；价格、余额和
账单只在供应商账户侧管理，DramaForge 不保存 Binding 价格快照。

通过标准：任务成功后视频被下载并物化为 DramaForge Artifact（只拿到供应商
短期 URL 不算完成）；创建的操作数不超过本次授权；能力探测成功不等于质量合格。

立即停止的情况：

- 模型 ID 不可见、401/403、地区或账号权限不符；
- 供应商提交结果为 `unknown_submission`（先对账，未经新授权不重发）；
- 参考 Artifact 不可读取，或需要超出当前合同的音频 / 多参考 / 首尾帧 /
  时长 / 分辨率参数；
- 任何页面、日志或证据文件出现 Key 或可复用下载凭证。

新的付费 Provider create（试拍、生产、修复、批量补齐）必须由 Owner 明确触发；批量
绑定当前 preview fingerprint 与允许创建的最大操作数。价格与实际收费由供应商账户
管理，DramaForge 不维护金额预算、余额或积分。已有远端任务的查询与恢复不是新的
create。能力边界细节见 [PRODUCTION_RUNTIME.md](PRODUCTION_RUNTIME.md)。

## 模型接入与请求透明度开发目标

**状态：MP-01 至 MP-12 的完整目标合同尚未验收，部分基础已实现。** 前文描述现有实现及限制；
本节规定改造后必须达到的行为，不能因文档合入就标为已实现或对外支持。整体开发顺序
与跨域验收入口见 [ARCHITECTURE_MAPPING.md](ARCHITECTURE_MAPPING.md)。界面布局及
交互由 [FRONTEND_WORKBENCH.md](FRONTEND_WORKBENCH.md) 负责，队列和资源调度由
[PRODUCTION_RUNTIME.md](PRODUCTION_RUNTIME.md) 负责，本节不建立第二套规范。

目标用户路径是：保存一个具名连接 → 发现或手动登记精确模型 → 确认支持的用途与限制
→ 设置项目媒体默认或本次精确选项 → 保存创作输入 → 查看最终提示词与生效参数 → 显式
授权执行。目录发现不是生成实测，生成成功不是质量认证，连接创建不是付费授权。

下表是可由当前源码复核的改造起点，不代表这些路径已经在真实账号中复现故障：

| 当前实现 | 对目标的缺口 | 代码依据 |
| --- | --- | --- |
| 文本发现仅可见；新文本生产只使用空间拥有的版本化 Proxy 引用，静态/历史直连不参与新执行 | 真实上游能力与账号实测仍须独立证据 | `litellm_gateway/workspace_registry.py`、`litellm_gateway/model_catalog.py` |
| Workbench 已在 execution-plan 返回只读 Compiler 脱敏 wire 投影及确认指纹，受理和 Worker 在付费提交前复核同源编译；创意上下文仍经既有 Prompt 组装 | 临时素材传输值仅在 Worker 晚绑定；尚无真实账号/付费发送端到端证明，Prompt 策略及跨供应商映射证据仍需统一 | `providers/compile_preview.py`、`production/workbench_execution.py`、`production/application/commands.py`、`execution/media_submission.py` |
| 编译器摘要字段形状不同，执行层从摘要顶层读取生效参数 | wire 已有参数仍可能在统一转换记录中缺失 | `providers/minimax.py::MiniMaxVideoCompiler`、`providers/openai_compatible_media.py`、`execution/media_submission.py` |
| ProbeRequest 不接受付费确认字段；后端拒绝计费生成探测 | 独立 Owner 付费探测授权合同尚未交付 | `api/v1/provider_connections.py::ProbeRequest`、`connection_service.py::probe` |

### 复用实体、接口与验收口径

沿用 `ProviderConnection`、`ProviderConnectionRevision`、加密 credential revision、
`ProviderCapabilityEvidence`、`ProviderModelBinding`、`ModelCatalogEntry`、
`ModelManifest`、`ProductionModelProfile`、`ExecutionModelResolution`、
`WorkbenchExecutionPlan`、`ProviderOperation` 与 `Artifact`。不得为设置向导创建第二套
模型目录或执行事实。`CompiledRequest` 在本节是现有 `CompiledImageRequest` /
`CompiledVideoRequest` 及文本 translation 合同的统称，不表示仓库已有同名持久实体。

文本与媒体共用模型身份和能力来源，但保留各自执行归属：文本提案/优化沿用 Director
的 invocation/proposal 合同；媒体生成沿用 NodeRun → ProviderOperation → Artifact。
不能为了统一设置页，把文本调用伪装成媒体任务，或让 LLM 自动替用户提交图像/视频。

```mermaid
flowchart LR
  A[用户创作输入] --> B{显式选择文本协助}
  B -->|需要| C[所选 LLM 生成建议]
  C --> D[查看差异并 Apply / Save]
  B -->|直接使用| E[保存的媒体创作输入]
  D --> E
  E --> F[按图像或视频合同确定性编译]
  F --> G[查看最终提示词 参数 引用]
  G --> H[明确授权并提交同一冻结请求]
  H --> I[媒体 Runtime 产生候选 Artifact]
```

图中的 Apply / Save 指镜头提示词建议；StoryProposal 的显式 Apply 语义仍按 CREATION_FLOW。

现有扩展入口如下；表内路径均带 `/api/v1` 前缀。新增请求字段、状态投影或凭证作用域
必须作为这些领域合同的当前合同调整落实，并同步 [API.md](API.md) 与生成的前端类型；
不得把本节的目标字段当作当前 API 已支持。

| 用途 | 当前接口 / 源码 | 改造落点 |
| --- | --- | --- |
| 安装的协议与目录 | `GET /provider-plugins`；`api/v1/provider_connections.py` | 继续提供只读插件与能力合同；附发现策略、合同来源和版本 |
| 连接管理 | `GET/POST /workspaces/{workspace_id}/provider-connections`；单项 `GET/PATCH .../{connection_id}`、`PUT .../{connection_id}/credential` | 多连接、统一地址规范化、修订与权限校验 |
| 发现 / 验证 | `GET/POST .../{connection_id}/probes` | 分离证据类别；付费验证扩展前保持现有拒绝行为 |
| 模型登记 | `GET/POST .../{connection_id}/model-bindings` | 当前仅 image/video；文本连接身份与手动登记需当前合同调整，不创建另一套绑定真相 |
| 默认与覆盖 | `api/v1/model_profiles.py`；`GET /projects/{project_id}/model-bindings/effective`、`GET /projects/{project_id}/execution-models/preflight` | 返回可追溯的连接/模型身份、来源及阻塞原因；不能只返回名称 |
| 生成预览与提交 | `POST /projects/{project_id}/shots/{shot_id}/execution-plan`、`POST .../executions`、`GET .../executions/receipt`；`api/v1/workbench.py` | 扩展同一计划，冻结已预览编译产物、版本与幂等回执 |
| 请求编译与执行 | `providers/runtime.py`、`providers/translation.py`、`execution/media_submission.py` | 由同一强类型结果提供预览、执行和审计，保留单次提交与恢复边界 |

验收分为三个互不替代的层次：

- **离线合同验收**：使用确定性 fixture、MockTransport、测试数据库及前端拦截响应，
  验证身份、迁移、参数、状态、请求次数和权限；不访问真实供应商、不产生费用。
- **真实兼容验证**：针对明确的连接修订、远端模型 ID、输入模式和合同版本验证。
  只读操作也需显式触发；可能计费的验证须满足 MP-11。没有 Owner 授权时记为未运行，
  不能用 mock 结果宣称账号/模型可用。
- **质量认证**：用户接受代表产物后另记 `ProviderQualityEvidence`；不与前两层合并，
  不成为普通实验和首次生成的前置人工认证门槛。

完整 MP 目标验收须覆盖适用需求的正向、失败及无意外网络/写入等独立风险和必要迁移检查。
单个切片按 DEVELOPMENT 选择受影响验证并复用既有覆盖，不逐条新建测试文件或验收报告。
对当前验收范围的结果明确标注“离线通过 / 真实验证未运行 / 真实验证通过的确切合同”，不使用笼统
“全模型支持”。生产正式验收仍遵循仓库现有质量 Gate，不以本节局部用例替代。

### MP-01 多连接身份、同名模型隔离与身份收敛

**规范**：一个工作空间允许保存多个相同协议的具名连接。连接 UUID 是实例身份，
`provider_type / protocol_profile` 只描述供应商类别与协议；显示名称、Base URL、模型
别名均不能充当全局唯一身份。模型选择必须最终解析到 `workspace_id + connection_id
+ remote_model_id + operation/mode + contract_revision`，并在执行受理时冻结 connection
revision 与 credential revision。不同连接上的同名远端模型可以共存。

**边界与迁移**：前向迁移移除现有 `uq_provider_connection_profile` 对多实例的限制，
同时调整按 provider/profile 取单行的 resolver、registry 与设置读取，不能只改数据库。
保留既有 connection/binding UUID、凭证修订、证据及运行记录；历史 profile 中只有
`provider/model` 的引用若唯一可解析则迁成明确引用，若歧义则标待重选并阻止新执行，
禁止取查询第一行。已受理任务继续使用其冻结身份；历史只读展示不能因迁移丢失。
连接停用不删除证据；物理删除仍不在本次范围。

**验收**：

| Given / When | Then | 级别 |
| --- | --- | --- |
| 同空间两个兼容连接 A/B，均声明 `model-x`；分别预览并提交 | 两个编译结果、认证头来源和远端地址严格归属所选连接；停止 A 不改变 B；跨空间不能选择 A/B | 离线 |
| 空间 alias 与部署级 alias 同名 | 无静默覆盖或跳过空间身份；若选择部署模型，来源必须显式为部署连接 | 离线 |
| 旧数据包含 profile、绑定、凭证修订、证据及已排队任务；执行迁移 | 旧 ID/引用完整、已排队任务身份保持、歧义的新请求返回待重选错误；迁移不调用供应商 | 离线迁移 |

### MP-02 协议级统一 URL 规范化

**规范**：保存、认证、目录、Chat、媒体提交、轮询与取消共用协议声明的 endpoint
resolver。保存输入保留可解释的原值，规范化结果属于 connection revision。OpenAI
兼容根地址和 `/v1` 地址都应得到唯一正确 endpoint；支持完整 operation URL 的协议
必须显式声明并解析它，不支持则保存时返回字段错误。合法版本/部署前缀例如
`/api/v3`、`/gateway/team/v1` 不得被通用 `rstrip` 或重复拼接破坏。操作 URL 不允许
由模型响应任意替换；协议差异保留在 `TransportProfile` / 插件内。

**边界**：不把“任何 URL”解释为“任何厂商协议”。没有声明的 endpoint、认证方式、
query 参数或路径形式必须拒绝或要求显式选择协议，不能依次试多个生成端点。API Key
不能嵌在用户信息、query、fragment 或规范化日志中。现有内网 LiteLLM 场景按明确
部署信任策略允许，不能以放开全部内网访问代替网络边界设计。

**验收**：离线参数化用例覆盖根地址、尾斜杠、`/v1`、合法嵌套前缀、原生版本路径、
完整 operation URL、空值及带凭证 URL；同一连接的发现与执行路径各与预期一致且
规范化幂等。`https://example.test/v1` 不产生 `/v1/v1/models`；Ark 协议保留 `/api/v3`。
非法输入在发出网络请求前失败。真实只读目录验证仅证明该 endpoint 当次可用，不证明
所有操作可用。

### MP-03 发现、认证、能力识别、生成验证与质量分离

**规范**：连接与模型分别展示可独立审计的事实：凭证已保存；目录发现成功/空/不支持/
失败；认证通过/拒绝/未知；能力合同已匹配/用户指定/未知；某模式生成实测通过/失败/
未运行；人工质量认证有/无。可采用组合 read model，不得把它们压成一个绿色“可用”。
目录响应只提供远端 ID 及可验证元数据；能力必须来自版本化合同或协议可信能力元数据，
不得按名称包含 `image/video/chat` 或默认为 `text.generate` 推断。

**边界**：证据绑定精确 connection revision、credential revision、模型及验证范围。
目录中存在模型不证明额度、Chat 支持、工具调用、图像参考槽位或音视频参数。明确的
401/403 撤销当前修订的认证投影，历史迟到结果不能覆盖新修订；429、超时与空目录
不伪装成凭证拒绝。创建精确目录绑定与复用合同的动态绑定应一致消费当前证据，不能
因 ID 是否等于合同种子值而要求不同次数的认证。模型 A 的实测不认证模型 B。

**验收**：离线目录 fixture 混有 Chat、embedding、image、video 与未知 ID 时，各项
保留正确类别或未知状态，未知项不能进入 Chat 默认候选。覆盖成功后新增绑定、轮换
Key、旧版本迟到成功/失败、当前401、429与空目录；分别断言证据保留和当前投影。
真实验证必须按模型/模式记录结果；单个实测成功不能将整张目录标为通过。

### MP-04 无模型目录接口的手动 ID 接入

**规范**：插件声明发现策略，至少区分可读取目录与无目录接口。无目录的已支持协议
允许用户输入精确远端模型 ID，并选择已有激活能力合同，保存为“手动登记、未实测”。
缺少目录不删除已保存的 Key，也不错误提示“模型不存在”。官方接口若有不计费认证
方式，应由协议声明并生成独立认证 evidence。

**边界**：手动输入不能绕过合同校验或普通生产的账号准入。没有独立认证接口时，
允许进入 MP-11 的受控首次验证路径；该路径明确记录“认证未知”、具体模型与本次
授权，不能把手工勾选当成账号已验证。该验证通过后才更新相应范围的投影。目录请求
明确401/403时禁止以“手动模式”绕过拒绝；不支持的协议或能力只可登记草稿，不能
生成。现有任意名称不能被自动映射到一个看起来相近的合同。

**验收**：离线模拟不提供目录的插件，手动登记不发请求、不变更认证状态；未知合同
阻止提交，已声明合同可预览。相同场景的普通生成在认证不足时阻止，受控验证在授权
缺失时阻止；当前401仍阻止。真实验证只在明确授权下对指定 ID 发一次请求，成功
记录实测范围，失败保留手动配置及可恢复的错误，不自动尝试其他 ID。

### MP-05 版本化能力、参数 schema、UI schema 与官方来源

**规范**：沿用 `ModelCatalogEntry.capability_manifest_json / option_schema_json` 与
`ModelManifest`，补齐同一版本下的参数及展示元数据：操作/输入模式、参考素材角色与
数量、类型/必填/枚举/范围/互斥与条件、默认值及其依据、输出限制、单位、是否可编辑、
基础/高级分组、帮助文案与不支持原因。UI schema 仅控制呈现，后端 schema 才是校验
权威。合同记录官方文档 URL、供应商/API 版本、核验日期、compiler/template 版本与
内容 hash；复用兼容协议的合同必须标 `protocol_contract`，不得冒称官方模型认证。

**边界**：官方 API 参数合同与官方提示词建议是两类来源，不能假设每个模型均有官方
prompt 模板。参数默认和转换均须有证据；没有证据的能力保持未声明。目录更新新增
revision，不能原地改写已绑定合同。全局目录仍是只读发布资产，普通用户不得通过
表单上传代码、任意表达式或覆盖全局合同；未知兼容平台可以选择已支持协议合同，
但不由前端维护一份参数字典。

**验收**：离线使用多个模式 fixture，断言 UI 可编辑字段与后端允许字段一致；非法
枚举、条件缺失、额外字段、超数量参考在网络前返回字段级错误。旧合同预览在发布
新合同后仍可按旧版本回读；新执行若需升级则显式重选并重预览。官方来源失效或未
核验时不新增“已验证”标记；真实兼容测试按该精确 revision 验证，不推广到同族模型。

**创作者参数接入细化（目标）**：能力查询继续复用现有 `model-capabilities`；字段可编辑
要求同时具备当前模式声明、产品开放和实际 Compiler 映射，输出约束或知识说明不自动变成
写入参数。`common_options` 与 `native_options` 共用合同校验；sensitive 字段不进入可编辑
表单和公共值投影。范围、步长、枚举类型、条件、互斥及有证据的默认由同一 schema 表达，
未设置与 `0/false` 分开。当前控件不完整的继承/清空/数值语义须随业务接入修复。
镜头只保存显式覆盖和来源合同，具体结构见 DATA_MODEL；不复制整份 Manifest 或有效默认值。
common/native 同一语义字段不得重复声明不同值；相互冲突返回字段错误，不依字典合并顺序取值。
至少两图片、两视频的不同 schema fixture 经过真实镜头 Save→预检→执行调用方验证，
不能仅以目录 schema 渲染成功或独立控件测试通过宣称参数已接通。

### MP-06 可选 LLM 润色与确定性请求编译

**规范**：用户原始提示词是可恢复的创作输入。LLM 仅在用户显式选择“优化/改写”时
生成候选文本与结构化创意建议，保留原文、差异、所用模型身份；经 Apply/Save 后才
成为下一次编译输入。编译器按 MP-05 的模型/模式合同确定性组合提示词、映射参数和
绑定参考；相同冻结输入产生相同语义请求及 hash。LLM 不能决定 endpoint、写入 Key、
猜测未声明字段或把能力缺失描述成支持。

**边界**：关闭润色时，提示词仍可直接进入合同允许的生成；改写失败保留原文并返回
错误，不自动采用半成品。创作意图可依据已版本化 prompt 策略转成自然语言，但内部
流程 JSON、未接受提案和诊断标记不默认塞入最终 prompt。硬参数必须放官方字段，
不能仅在文本写“5秒”便声称发送了 duration 参数。任何有损近似须逐项解释并显式
接受；不能为了命中字段而默默删掉用户意图。LLM 润色若计费同样适用 MP-11，不能
由无副作用的执行预览偷偷触发。

最终提示词默认只读。合同若声明可编辑的 prompt 覆盖槽，可将用户覆盖单独保存在草稿，
再次 Save/编译并展示差异；没有声明时修改原始创作输入再编译。覆盖不能删除必需参数、
改变引用身份或编辑原始 wire JSON；后端执行同样的字段与能力校验。

**验收**：离线对相同冻结输入重复编译获得同 hash；关闭润色、预览、刷新均无 LLM
调用；拒绝候选不修改已保存 prompt。给定不支持的音频/参考/时长要求，编译返回
阻塞或待接受近似，不把要求挪到 prompt 后假装原生支持。真实润色验证与媒体生成
验证分别授权和计量；媒体质量不作为编译确定性的替代断言。

### MP-07 同一编译产物驱动预览、提交与审计

**规范**：扩展已有 execution-plan，使预览由正式 Compiler 生成：原始提示词、最终
提示词、精确模型/连接与合同版本、生效参数、参考顺序和交付方式、默认/转换/舍弃
说明及阻塞项。`CompiledRequest` 的结构化结果统一产生 UI 预览和审计摘要，不能再
从各供应商不同的 `safe_request_summary` 字段形状推测生效值。预览不调用 Provider，
不创建 `NodeRun` 或 `ProviderOperation`，只可持久化非秘密的编译快照。

媒体受理时将已预览的不可变编译快照关联到现有计划/NodeRun；Worker 校验身份后消费同
一份语义 payload，不重新运行 LLM、选择模型或改变参数。hash 必须覆盖所选连接及
凭证修订 ID、远端模型、模式、合同/compiler/prompt 策略版本、最终文本、参数、
有序 Artifact ID/内容 hash 及接受的近似。hash 不包含 Key、签名凭证与易变时间戳。

**边界**：编辑提示词、切模型/模式、改参数/引用、换连接或 Key、变更生效合同都会
使旧预览失效，必须再次预览；提交时原子校验 `expected_shot_version` 与 hash，失败
不得排队或计费。短期签名 URL、上传授权及认证头只在发送前由冻结 Artifact/credential
引用延迟绑定；仅这些声明的传输槽位可变化，不改变模型、引用内容或语义 hash。
无法忠实保留已冻结合同则明确阻塞，不能以重新编译“修复”。重放幂等键返回原回执。

**创作者预检接入细化（目标）**：现有 `compile-preview`、`execution-plan` 和生产受理
共用同一构建与编译结果；前者继续是只读诊断，最终确认由后者提供完整投影与指纹。
受理前可确定性重建并核对精确指纹，受理后持久化该语义请求到原 NodeRun；Worker 只
填充明确列举的传输槽，不再用当前合同或默认值重编译。生成请求时长由已保存设置/合法
合同默认解析并冻结，替换当前独立固定五秒的构造；它不等于 Shot 计划时长或实际 Artifact 时长。
固定五秒的产品合同保持该限制；本次不扩大 Catalog 范围，也不据官方完整能力绕过当前开放子集。
每次明确新生成与同一命令恢复使用不同的命令语义，见 API；不能用相同计划 hash 永久去重。

**验收**：离线拦截最终 HTTP body，去除声明的秘密/时效槽位后，与用户确认的编译
结果逐字段一致；覆盖图像、视频和文本合同、默认值、转换报告，effective 参数不能
因 summary 形状不同丢失。预览后逐一修改上述 hash 输入，提交均拒绝且 create 调用
次数为零；只刷新签名 URL 可执行且 Artifact 顺序/hash 不变。重复提交同一幂等键
只创建一个远端任务。真实媒体验证确认所用模型/模式与快照一致，并将产物物化为 Artifact。
文本合同的请求一致性由已有文本 translation/invocation 路径验证，保留提案及调用证据，
不为它创建媒体 NodeRun；LLM 调用后是否采用提案仍是独立用户门。

### MP-08 权限、凭证隔离与非秘密预览

**规范**：连接、绑定、计划、证据和引用的读写均验证当前 workspace/project 权限；
前端禁用按钮不代替服务端检查。执行还需验证冻结凭证修订属于所选连接且工作空间
一致。凭证只写不读，预览只向有权查看该项目内容的用户返回提示词、参数与素材描述；
此“非秘密”指不含认证材料，不代表创作文本可公开。

**边界**：公开响应、日志、异常、trace、测试证据及 ProviderResumeToken 禁止携带
Key、Authorization、签名 URL、可复用下载凭证或原始素材字节。脱敏预览保留 Artifact
ID/角色/顺序，不输出带授权 query 的地址；内部发送时才解析传输材料。不能仅依赖
字段名包含 `secret` 的检测，应有字段白名单与嵌套值泄漏回归。业务准入继续沿用
Owner/项目权限，不能为模型管理新建绕过权限的通用调试入口。

**验收**：离线跨空间猜 connection/binding/Artifact/plan ID，读取、预览及提交均拒绝
且无网络请求。轮换/停用连接后按 MP-01/MP-07 校验新请求，历史审计仍可安全回读。
用合成密钥和签名 URL 注入嵌套响应/报错，断言所有对外返回、日志和证据均不含它们。
真实验收不在报告保留密钥或短期下载凭证，只记录可审核的非秘密身份与状态。

### MP-09 部署级 / legacy 来源显式化与无静默回退

**规范**：现有 `LITELLM_GATEWAY_URL / LITELLM_API_KEY`、静态 logical alias、空间
动态模型及历史 profile 必须返回明确来源。部署级模型若继续开放给用户，应表现为
管理员显式启用的部署连接，按其授权范围可选；没有空间连接不能让它伪装成“空间
Key 已配置”。空间模型与部署 alias 同名不共享 adapter 身份。用户选中的来源不可用
时返回具体阻塞，禁止取另一个同名 alias、另一个空间、环境默认或排序首项。

**边界**：已受理任务只允许使用其完整冻结身份；不翻译旧 DTO 或替换模型，不能
自行产生新的默认选择。对无法唯一映射的历史选择显示待重选；不删除历史证据，不
为了消除混用而破坏部署管理员明确选择的网关。Proxy 上游如果可能改变真实模型，
也须受无静默回退约束；响应能提供的实际模型/路由信息进入执行证据，不能只记 alias。

**验收**：离线同时存在 env、空间 A/B 与同名 alias，逐一选择后验证 URL/credential
来源与记录身份；缺失/禁用/认证拒绝均不转到另一来源。关闭环境配置时空间模型仍
可用；关闭空间连接时部署连接的授权状态不受伪造。迁移 fixture 的歧义项只读可见，
新执行阻止。真实验证对比供应商回执可提供的实际身份，缺失则标未确认而非推断。

### MP-10 单一文本 HTTP 合同，内部 LiteLLM Proxy 必经

**规范**：沿用 `LiteLLMModelAdapter` / `LiteLLMGatewayClient` 的文本 HTTP 合同；
管理员通过受限服务端入口将兼容 Chat 端点登记到内部 Proxy。Proxy 负责其上游适配和所
配置的配额/路由能力；DramaForge 负责空间身份、提案、授权与生产记录。不为此改造
增加进程内 litellm SDK，也不同时维护 SDK 与 Proxy 两条选择规则。

**边界**：Compose 启用唯一 Proxy 和其数据库；所有新 LLM 请求必须经过它。
Proxy 停止不影响项目浏览、手工编辑，文本生成明确不可用，不回退直连。当前仅
支持已声明的 Chat 合同；Responses、原生鉴权、工具调用或媒体 endpoint 不会因
接入 LiteLLM 自动变成已支持能力。媒体继续按自身 compiler/runtime 与异步合同执行。
不得复活退役的 `TEXT_LLM_*` 配置。部署配置细节由 [DEPLOYMENT.md](DEPLOYMENT.md)
维护，资源验收见 [PRODUCTION_RUNTIME.md](PRODUCTION_RUNTIME.md)。

**验收**：受控 fixture 经过真实锁定 Proxy 保留选定的部署引用及错误语义；
Proxy 未启动时，浏览/编辑可用，文本请求返回服务不可达且
不回退。依赖检查确认未引入 SDK；部署迁移不移除旧实例的有效凭证/模型配置。
真实 Proxy 集成测试与真实上游模型实测分开记结果，mock upstream 不能冒称付费
供应商已通过。

### MP-11 费用、验证授权与未知提交处理

**规范**：保存、手动登记、目录展示、纯编译预览无生成副作用。只有协议声明不计费
的认证/目录检查可按显式只读操作运行；计费或费用性质未知的操作不得伪装为免费
探测。文本润色、媒体验证、试拍、生产与修复每次都要有 Owner 的明确操作授权，并绑定
具体连接/模型/模式/编译 hash 与幂等命令；批量授权说明允许创建的最大操作数并绑定
preview fingerprint。价格与实际收费由供应商账户管理，DramaForge 不维护金额预算。
界面可一次展示明确操作清单并逐项记录授权，不必为同一已授权操作的安全查询重复弹窗。

**边界**：生成式探测的独立 Owner 授权合同实现并验收前继续返回
`PAID_PROBE_AUTHORIZATION_UNAVAILABLE`。受控首次验证沿用
统一授权边界；媒体沿用 ProviderOperation，文本沿用 invocation 证据，不创建第二套付费 runtime。一次授权不涵盖
后续自动重试、换模型或新的优化调用。发送前持久化提交标记；可能已生效/计费的超时
进入 `unknown_submission`，可查询既有回执/远端任务但不重新 create。只有确认未
提交且取得适用新授权才可另开尝试；未知结果不能记为零费用或成功退款。

**验收**：离线覆盖缺 Owner、操作数越界、过期 preview、过期/错模型授权、重复命令、
发送后断线、Provider429/5xx与迟到回执；分别断言阻止位置、create 次数和恢复方式。
无授权必须在读取发送用凭证和 create 前失败。真实供应商验收按一项操作一份授权，
核对远端任务与回执；账单金额不进入 DramaForge 验收事实。提交未知则如实停在待对账，
不能以重新生成来完成验收。

### MP-12 类型化错误、诊断与可恢复结果

**规范**：API、compiler、runtime 和前端共享稳定的错误代码及受控详情，不用供应商
字符串作为控制流。至少区分下列错误类别；实现时复用已有 code，新增 code 必须
同步类型和 API 文档，不能将下表中文类别直接当作已存在枚举。

| 类别 | 必须区分的情况 | 用户可执行的恢复动作 |
| --- | --- | --- |
| 地址/协议 | 无效 URL、未支持协议、endpoint 路径不匹配 | 修正地址或明确选择已支持协议；不自动尝试生成端点 |
| 认证/发现 | 401/403、目录不支持、目录空、响应损坏、模型 ID 未发现 | 修正凭证、按 MP-04 手动登记，或重新显式读取；不统称“Key 错误” |
| 能力/参数 | 合同未知/失效、模式或参考不支持、字段值非法 | 定位字段/引用，换明确模型或接受已说明的近似；不静默降级 |
| 身份/计划 | 连接停用、跨空间、旧预览、合同/凭证修订不符、旧模型来源歧义 | 重选/重新预览；不排队或修改原请求 |
| 授权 | 缺少 Owner 操作授权、超出授权操作数、preview 已变化 | 重新确认本次操作；不后台重试 |
| 远端/传输 | 429、服务5xx、发送前不可达、发送后未知、任务失败、下载失败 | 区分安全的查询/恢复与需要新授权的 create；遵循 Retry-After 而不盲目重发 |

**边界**：错误响应包含 code、字段路径/受影响引用、非秘密说明、是否需要新预览、
建议动作及 correlation ID；重试信息明确“重新查询”还是“新提交”，不得只给模糊
`retryable=true` 诱发重复付费。HTTP 成功但业务状态失败必须按失败呈现。用户草稿、
历史证据和已受理回执在失败后保留；未经确认的结果显示待核对，不能乐观显示成功。

**验收**：离线对上表每类至少覆盖一个 API/前端恢复用例，断言中文操作说明与 code
一致、无秘密、草稿保留、无意外新任务；同一远端401、429、超时在文本与媒体路径
保持相同类别语义。真实验证遇到未分类错误应记录脱敏 correlation ID 并按未知状态
停止，补齐 fixture 后回归；不为了“通过”改成通用成功或自动换模型。

<a id="institution-egress"></a>
## 机构版公共资产与外发合同

继承O4暂维持现行策略、O5受控Worker文本、O7安全先于真实资料；同用户跨全部Workspace共享仅适用于
已发布知识/已采用公共资产（N05），不共享模型连接凭据或私有资料。模型替代按N04重新预览和授权，
已提交与未知提交保留原身份。本节定义实际出口约束；运行防线是否已验证以当前候选证据为准。

### 公共资产采用的事实边界

原附件05明确链路为“用户采用→Formal Asset Version→公共资产库”，当前对应
AssetVersionService.promote与AssetFromArtifactService.create（后者直接创建formal版本）。
两条入口都必须在采用的同一事务建立Publication/Items/来源限制证据和owner事件，重放返回同一版本，
不能只给一种入口接公共库，也不能另加一个“发布”审批才兑现已确认的自动入库规则。

Shot的Formal指针、AssetVersion的formal状态与成片Export是不同业务事实。
镜头表情/姿态/使用配置不自动产生永久公共人物版本；用户将候选/正式镜头“保存为资产”时沿上述统一采用链，
自动入库，不把该动作变成第二生产路径。Export不自动把项目私有原件/研究或整个成片包公开。
界面需清楚显示“正式镜头”与“已采用资产”，不把同名Formal合并为一个授权。

每个公共item必须指真实被采用的生成Artifact及原AssetVersionReference，检查实际NodeRun来源、
媒体可用性、角色/类型及输入限制。用户上传原件/参考Artifact不因出现在同一Asset卡片里自动公开；
混合版本只发布符合生成/采用条件的items，缺必要公开材料时显示受限，不偷偷携带私有参考bytes。
公共展示只用safe白名单，私有prompt/完整metadata/引用地址/调用凭据永不整体复制。
源限制或血缘缺失仍登记采用与库记录，但资格restricted；不能为达到“自动入库”而删除限制。

纯公共引用创建ProjectPublicAssetLink，不复制版本或媒体；真正修改才产生本项目AssetVersion变体，
原公共版本固定。变体继续保留原输入限制；镜头姿态仅绑定配置，不自动写公共人物current。
归档源项目保留被引用内容，受限硬删必须单独维护授权。限制撤销阻止新引用/新发送，
已成功/在途产物保留并提示复核，不触发自动重做。

### 当前源码核验得到的出口

| 路径 | 已确认事实 | 必须补齐的机构准入 |
|---|---|---|
| Director文本 | AgentMessage.content当前是str；Gateway profile只chat_text_v1/chat_tools_v1；Invocation拥有调用事实 | 统一身份/Scope/策略及实际下游声明；Worker开放在I3后；不能宣称已支持Vision消息 |
| 图片/视频 | 当前Compiler/ProviderOperation链与冻结Binding | 同一原Operation发送前内容/来源/目的地准入，保留无静默fallback |
| 配音 | voice_path复用NodeRun→Operation→Artifact；VoiceExecutionSpec冻结Edge/eSpeak/静音引擎 | Edge是网络路径，即使不收费也需外发许可；本地eSpeak/静音不冒充网络模型通过 |
| 引用素材 | reference_delivery签发短期Artifact令牌，现为同项目 | 公共source/consumer资格、当前政策及令牌下载重验；URL签名不构成内容许可 |
| SSRF | egress.py连接时解析/验证并固定目标IP，拒绝混合不许可地址 | 只是网络目的地守卫，不能替代项目内容或来源用途许可 |
| 原件/中间存储 | 既有内部对象存储接口 | 依据真实部署认定local/internal；新增外部存储无原操作证据时拒绝，不默认算本地 |


### 模型能力与冻结身份

沿现有三层分工：创意意图→版本化能力合同→确定性Compiler/实际Runtime。
不按模型名、目录列表或一次连通成功猜测能力，也不把Gateway配置成功等同实际生成可用。
消费身份包含连接/凭证修订、Binding或ConnectionTextModelId、Manifest/编译器版本、目的地声明版本；
公共资产跨Workspace共享不共享这些连接身份，消费项目必须使用自己的已选连接。

| 用途 | 唯一执行/证据 | 必需能力与限制 |
|---|---|---|
| 方向/研究/工具推理 | 既有DirectorInvocation，经内部LiteLLM | text/structured/tools分别声明；6/12/120有界Turn护栏及Run累计限额 |
| 图像理解 | 同一Invocation，新增明确多模态合同 | image输入+结构化输出，若用于Agent须同时tool能力；缺声明拒绝，不改成纯文本猜图 |
| 图片生成 | 原NodeRun/ProviderOperation/Artifact | 明确输入模式、尺寸/比例/参考角色/可写参数；预览hash与发送一致 |
| 视频生成 | 原生产链 | t2v/首帧/尾帧/首尾帧/多模态参考按既有InputContract；时长/分辨率/音轨等精确验证 |
| 配音 | 原VoiceExecutionSpec及voice_path的Operation | 新操作使用项目/镜头指定的语音Binding；无配置提示设置，Edge按N06退役；空对白静音独立 |
| 原件ASR/OCR | D4本地处理证据与固定解析步骤 | 固定CLI/模型hash/语言/覆盖；不是配音，不推导ASR已获云端许可 |

正式生成继续经现有模型目录及接入规范。初期不承诺任意厂商或任意声音克隆；三类媒体必须各有实际可用配置及独立验收，
不能用本地静音/模拟文件代替完整音频生产验收。新增云ASR/OCR只有形成适配合同和准入后才可启用，
本期必需路径由D4本地方案满足，不临时发任意第三方HTTP。

### Vision消息扩展（chat_tools_vision_v1）

工作台可通过项目 Artifact 显式发送静态图片或选中的 MP4 帧，Worker 在提交前复核来源用途和项目策略。采用独立的 profile
chat_tools_vision_v1及版本化Gateway reference，保留chat_text_v1/chat_tools_v1旧身份与wire合同。
新profile明确具备文本+图像输入及工具协议；仅目录声明不足，须协议fixture和实际账号能力分别验证。
不自动把旧连接升级成新profile，不在不支持Vision时忽略图片继续回答。

在现有消息结构增加media_parts（默认空，仅新profile允许非空），不增加第二套消息历史/Runtime。
每项是服务端解析的SourceMediaRef：project_file_revision+fragment、当前项目Artifact，
或明确ProjectPublicAssetLink+PublicationItem三选一；带固定revision/hash及可选受支持crop/time。
只有user输入可以带附件；system/assistant/tool不得借模型返回值注入未授权附件。
不接受任意远端URL、object_key、本地路径、data:文本或客户端自报MIME作为可信来源。

服务器先按Scope/固定版本解析并验证原字节、类型、尺寸与用途，再执行可预览的确定性缩放/裁切；
处理结果hash、变换、原来源ID和字节数进入Invocation.request_snapshot，不把base64放进公开日志/SSE。
实际发送由同一LiteLLM adapter把文字与图像parts编译成受控多模态payload；身份/用途/准入覆盖最终字节hash。
默认上限4张、合计4MiB处理后字节、长边1024（均不得超过模型合同）；文字预算仍按现有64KiB上下文规则，
媒体字节/像素另有独立有界配额，不能“未计入文字预算”就变成无限输入。质量需要更高分辨率则明确重设处理计划，
不能偷偷删图、压缩到不可辨认后声称分析完成。

图像预处理在事务外，提交前重验源版本/限制/变换hash。原文件本身不改；错误定位明确失败，
Vision输出引用只能来自本次附件/fragment，猜测区域只能标解释，不冒充精确OCR框。
Gateway管理/注册/冻结引用、消息DTO、客户端、上下文预算、模型支持矩阵及所有profile消费者须同切片更新，
不手写另一份支持矩阵，不绕内部Proxy直接向云端发送。

### 外发三路径与发送资格

admission_class由服务端入口、冻结合同及实际输入分类，客户端不可声明自己是legacy。
新Worker/研究/Vision/公共引用及机构数据路径都需统一准入；只保留原已存在current路径的既有行为。
项目切到严格策略后所有入口均强制策略，不能换旧API逃逸。
N13 成片计划中的已有镜头和草稿镜头均按新机构路径处理。预览、受理与首次发送核对实际登记的处理目的地，
纯文本提示和无首帧草稿同样适用。

| 路径 | 判定 |
|---|---|
| 已有current调用 | 保留现有连接/凭证/SSRF/冻结身份约束；逐步补证，不全局强改local_only，也不把unknown称本地 |
| 新机构/自主能力，即使mode=current | 必须解析真实目的地、当前权限/来源用途、明确本次操作授权及原调用准入证据；未知目的地拒绝 |
| local_only | 所有出口只允许可信本地处理证明；本地Proxy转云不满足，源引用/Edge TTS也不能遗漏 |
| allowlisted | 精确目的地revision与purpose均被允许；变更连接/路由/用途使旧预览失效 |

project策略许可、SourceUse用途限制、用户本次操作授权三者取交集。知识/公共资产可见不等于可发送；
多模态请求另由实际载荷推导required_purposes：研究Vision同时要求research_text/vision_input，
对话Vision同时要求director_text/vision_input；与主要业务purpose一起冻结，不能匹配到一个允许项就放行全部附件。
用户允许一个目标/批次不授权其他资料、目的地或无限调用。单纯数据下载/模型列表查询不创建新调用授权。
当前连接配置不能代替该条原件/衍生材料的来源限制。

### 实际出口与核验点

| 出口 | 在哪里检查 | 冻结/恢复证据 |
|---|---|---|
| 文本/工具/研究/Vision→内部Proxy→真实上游 | Invocation发送前，Gateway管理引用解析实际上游/模型配置 | 原Invocation的egress_admission、context/payload hash、精确connection/gateway/destination修订 |
| 图片/视频Create | media_submission最终准备到submission_started提交处 | 原ProviderOperation request_summary及冻结身份；network stage不重新选模型 |
| Provider Binding配音 | voice_path及speech_http_v1发送前 | 原VoiceExecutionSpec/Operation、Binding/目的地与文本hash；Edge新操作ENGINE_RETIRED且零发送 |
| 本地静音/OCR/ASR；旧eSpeak仅历史身份 | 声明本地处理身份与无远端数据路径；新配音不回退旧引擎 | 原Operation或SourceExtraction processor_evidence；缺组件不切云 |
| URL素材签发/Provider拉取 | reference_delivery签发与每次token下载 | 原token、consumer/source绑定、来源限制、purpose、policy/destination修订；只给这一项bytes |
| 内联图片/视频/音频引用 | 编译为实际发送bytes前、Create准入前 | 原Artifact/文件修订与变换hash；不能因不是URL就跳过外发 |
| Poll/cancel/download原远端结果 | 原Operation冻结身份；网络守卫和当前连接资格 | 只恢复原任务；下载URL/重定向另做目标校验，不把GET带出的token当普通公开信息 |
| 内部对象存储 | 部署目的地声明、对象范围/权限；不得只看地址名 | 原调用/原件上传回执及对象hash；新自主外部存储无可绑定回执时拒绝 |
| 导出到用户浏览器 | 原Export/Artifact权限与版本、来源用途 | 请求明确交付对象；不把普通下载授权扩大为后台上传到第三方 |
| 日志/指标/异常/代理诊断 | 请求与错误公开前字段白名单 | correlation ID、状态、大小/hash/版本；无凭据/私有原文/签名URL/base64；不新增遥测发送 |

新自主/严格路径中上游URL、重定向、代理或SDK目的地无法确定就DESTINATION_UNRESOLVED。
egress.py只保护网络地址与DNS固定，不做内容授权；同样内容授权不豁免SSRF。
已核验的Edge SDK路径不通过原httpx守卫，按N06直接退役，不再为它建设新准入接线。
替代的speech_http_v1必须实际使用统一网络守卫和内容准入；不能只包装同名check而继续走旧SDK。

### 准入、撤销与可能已发送的边界

原操作创建时先prepared，不发送。锁Project集合/策略head/来源资格及原操作，
校验权限、Scope、payload/模型/目的地身份、当前许可及调用次数；
将egress_admission与submission_started（或token创建）同事务提交，再锁外发送。
准入不可覆盖；同操作重放不等于再次发送。撤销先提交则新发送拒绝；准入先提交则可能已在途，
不能保证收回已发数据。原调用后续结果可保存，但不能借结果到达自动Formal/Apply或重新放开许可。

目的地revision绑定实际上游origin及所有必要后续origin（如结果下载/CDN/语音代理），不只记本地Proxy地址。
管理路径修改上游/模型配置必须建立新连接/目的地修订并使旧资格失效；
Proxy alias在活跃冻结调用期间不得原地改路由、自动负载均衡到未声明目的地或开启fallback。
发送前核对可信配置hash，发现带外修改阻断并报告，而非信任过期缓存。
在应用检查和实际远端之间不能承诺分布式原子撤回；受管配置不可原地变更是部署合同，
必须由D7/I3的管理接口、ACL和配置漂移测试证明。

有remote ID的poll/download/cancel沿原身份；只携带恢复所必需的ID/凭证，不附新项目正文。
新资格被撤销时不重新Create；若撤销明确禁止后续联系该服务，显示recovery_blocked并保留原身份等待Owner处理，
不能自作主张换服务接管任务。普通来源“停止新使用”不删除原调用结果或历史凭据引用。
token下载每次重验，过期/撤回统一不可见；已经被远端拉取的字节不声称可追回。

### 拒绝、429与重试证据

当前provider_execution对PROVIDER_RATE_LIMITED可能重排并使用rejected Operation再次提交；
原生Gateway则只有已证明发送前失败的一次重试。机构合同统一以**提交确定性**而非HTTP状态号决定：
- 明确尚未发送的连接失败可做一次受同身份/限额约束的传输重试，仍不得换模型。
- submission_started后断线/超时/解析错误、无可信“未受理”证据的429/5xx，均可能已发送，转unknown并核对原事实。
- 已证明拒绝且没有远端任务的429仍不默认无限自动Create；进入可重试等待。新的用户明确重试先重预览/授权，
  使用可追踪的新操作身份，保留原拒绝证据及最多操作范围。
- Provider适配器若声明“确定未受理”须有版本化协议及fixture证据，不能由LLM或仅error_code猜测。
  不允许当前宽泛rejected分支绕过新准入、次数上限或覆盖旧admission。

该改变是落实已确认的未知提交不重发，不修改O4外发默认。I阶段需核对所有scheduler/Arq/SDK重试层，
同一错误只有一个重试责任层；禁止Gateway、SDK、Worker叠加重试。历史可能计费调用不自动重建。


### 采用、引用、变体与来源生命周期的细化

采用回执绑定source_project/Asset/候选版本、actor、expected_asset_version、request_key/hash及安全展示内容。
首次采用的AssetVersion保存accepted_asset_revision与adoption_request_key/hash（D7收敛，覆盖私有/手工版本），
重复先读原回执，再判断当前版本；后来已有新版本也不能重放旧请求再次把current拨回。
promote及from-artifact两个入口均使用同一领域采用事务。private/manual版本无生成内容时保持项目内事实，
不能仅因status=formal就公开上传参考。

当前版本的直接AssetVersionReference仍只能指本项目Artifact，保持复合FK。
元数据或设定层的项目变体可引用base_public_asset_link，不复制源媒体，也不伪造一条跨项目的本地Reference：
统一解析器返回{variant_version_id?,source_reference_id,public_link_id,publication_item_id,artifact_id}。
所有ID固定进编译指纹，当前许可重验；不能因发现本地variant版本就跳过其公共基底限制。
metadata-only变体不是一次新的AI媒体生产，不自动升级公共人物版本；实际生成新媒体并采用后，
新Publication只纳入该版本真实的本地生成References，继承限制，不夹带原私有参考。
旧公共基底可作为独立明确引用继续使用，不能暗中把所有基底媒体复制为新版本的本地产物。

公开卡片始终区别可发现与可使用：restricted只展示必要的安全标签/原因，不能返回受限媒体bytes或私有资料名。
解除ProjectPublicAssetLink保留历史并提示依赖变体，后续该链接的新使用拒绝；恢复链接须明确操作，不自动替换到新publication。
源Project归档不等于撤销已有公共授权，不能因为源项目不可编辑就使合法公共版本失效。
ProjectFile解除关联使原件读取/新分析及研究依据不可用，但不自动撤销已经声明的派生资产使用权；
是否允许派生资产新使用以SourceUse当前限制与用途为准，原来源不可用的事实仍须显示。
明确SourceUse撤销才阻断相应用途；这是可用性与许可的区分，不为缺失血缘补造许可。

采用/公开/用途变更的写入和owner事件同事务，消费者读取当前资格而非信旧SSE。
新生成输出的来源闭包在原NodeRun输入冻结，落库只保留当时真实依据；来源后来撤销不删除历史产物。
若引用链环、来源缺失、非法跨owner或无法解析当前限制，返回受限/需核验，不递归无限读取或默认为允许。

### 权限与安全测试矩阵

| Case | 必须证明 |
|---|---|
| SEC01 | current原路径回归；新Worker/研究/Vision/公共输入无法伪报legacy；严格策略覆盖所有入口 |
| SEC02 | 本地Proxy转云正确识别external；未知上游/代理/SDK路径拒绝；配置漂移无静默路由替代 |
| SEC03 | policy/source撤销与提交标记并发有确定先后；原admission不可覆盖，迟到结果不自动采用 |
| SEC04 | 文本/多模态/媒体/TTS/引用URL/内联引用/存储各拒绝路径实际发送计数为0 |
| SEC05 | token签发/下载真实PG，源/消费owner/FK/过期/撤回/猜ID错误均拒绝；不暴露私有原件 |
| SEC06 | 同用户两Workspace共享成功，另一用户拒绝；采用混合私有参考的版本不泄露私有items |
| SEC07 | 两采用入口、丢响应重放、并发采用/换current、固定版本/metadata-only变体无复制Artifact或重复采用 |
| SEC08 | 来源归档/解除关联/许可撤销三种行为区分；公共依赖不被CASCADE销毁；新使用许可无绕过 |
| SEC09 | 429/5xx/超时/断线按提交确定性；未知零重发，证明未发送的有限重试无叠加SDK重试 |
| SEC10 | Provider返回恶意metadata/重定向/混合DNS/伪造模型身份，不能覆盖server admission或ExecutionIdentity |
| SEC11 | Vision旧profile拒绝附件，新profile角色/大小/像素/Schema/来源/响应停因均校验，不丢图降级 |
| SEC12 | 日志/SSE/错误/Proxy诊断无原文、Base64、密钥或签名URL；owner事件没有NULL通配跨用户泄露 |
| SEC13 | Graph/工具/Skills提示注入、重复决定/旧授权/越权scope被服务端拒绝，拒绝后无后续模型/工具调用 |
| SEC14 | 手动生产/恢复在Director停用时可用；所需连接/媒体能力无法满足时明确阻断而不是换模型 |

Provider响应metadata只能填白名单诊断字段，不能用字典覆盖合并改写
egress_admission、execution_identity、冻结输入/授权、storage对象清单等服务器字段。
数据库冻结字段保护作为兜底；未知返回字段先剔除并记录安全错误码，不把含密钥的原响应放进公开错误。
若已有原远端结果，应保留其合法ID/结果证据，不因诊断字段被拒绝而再发Create。

上述测试必须包括真实受限PG角色、代理/SDK计数替身及故障注入。仅调用authorize_send的unit通过
不能证明边缘TTS、下载/重定向或外部对象存储已经接线；实际未覆盖路径必须在能力报告中不可用，
但不能从完整机构版完成条件中删去必需图片/视频/音频/资料能力。


### Edge TTS退出与默认配音（Owner N06）

Owner已明确清理此前Edge TTS配置，并确认默认配音为项目指定语音模型，未配置时提示设置。
此前“为Edge增加受限connector/新准入”的待实施方案因此取消，不再为退役能力建设新适配器。
真实当前源码仍有Edge SDK分块/环境代理/握手重连；这是删除范围与历史核验依据，不是保留新Create入口的理由。
[已核对的锁定版本源码](https://raw.githubusercontent.com/rany2/edge-tts/7.2.8/src/edge_tts/communicate.py)

删除范围包括EdgeNeuralAdapter模块、活动engine分支、固定Edge音色/版本常量、
edge-tts依赖及lock项、Edge专用配置/Compose透传/env示例、默认选择和退役专属测试。
真实.env只在实施切换时移除确认不再有消费者的旧TTS设置行；不打印其值、不碰其它凭据。
同步更新声音UI/API/生成类型、安装/部署说明和相应测试。共享aiohttp等依赖只有无其他消费者才可移除，
不能因属于传递依赖就整批删除。

新默认按N08收敛为本次显式语音绑定→项目指定语音绑定；没有有效绑定显示“请设置项目语音模型”。
不回退Edge、环境中的旧TTS_VOICE或本地eSpeak。无对白的明确静音不是TTS替代，保持本地PCM用途。
本地测试或确有用途的历史eSpeak能力不自动成为产品默认；不得借清Edge扩大删除范围。

已持久的Edge执行身份、Operation与可用Artifact不改写、不伪造为新模型生成。
已完成音频直接读取原Artifact；未知/缺结果的旧任务显示旧引擎停用/需核对，不重新合成。
切换前核验实际在途任务并保留其证据；不终止其他会话、不删除其产物。历史解码仅供只读，
不能成为隐蔽的Edge执行兼容入口。新操作请求Edge一律ENGINE_RETIRED，断言零网络发送。

当前模型对非空node_run_id有唯一Operation索引；多Operation旧示意与源码差异保留可追踪记录，
本期长配音用显式分段voice NodeRun及本地拼接，不无理由放宽唯一性。


### 前端与模型配置重构边界（Owner N07，D6进行中）

Owner明确当前前端显示与模型配置形式不符合需求。下文URL/Key/模型ID等是后端接入所需事实，
不意味着必须在创作页面直接铺开这些字段，也不要求沿用当前供应商面板/默认Profile/项目覆盖的交互形式。
D6须从机构用户完成任务的路径重新设计配置。Owner N08已明确平台/项目/单次三级：平台集中管理连接和能力，
项目分别指定图片/视频/语音默认，单次可临时覆盖并重新确认差异及兼容性；不支持参数不展示，
既有不兼容输入必须显式调整而非静默丢弃。三级是用户可理解的配置职责，不批准三套重复模型事实。
平台管理仍遵守连接Workspace归属；普通用户创作面不暴露凭据/地址/原生JSON。差距与验收见
[FRONTEND_WORKBENCH](FRONTEND_WORKBENCH.md#机构版入口与验证落点)。
连接配置、项目选择、提交时冻结身份是不同生命周期；新交互不能让一次“设置”含糊地同时修改三者。
配音纳入项目指定模型并遵循N06。若新配置流程要求改变持久解析合同，D2/D5/D7对应权威须共同修订，
不能用旧界面限制产品重构，也不能用新界面绕过现行权限与版本检查。当前没有这项重构的实现或验收证据。

### 可配置音频模型接入（首期，沿既有voice_execution）

本节语音接入身份继续有效。项目默认的持久位置及优先级按下文D6三级配置收敛，
仅保留当前项目配置和单次显式选择，不变更历史已冻结执行。

现有ModelSlot/Capability没有通用声音槽，不能以Edge配置声称已实现可配置音频模型。
补齐独立voice_execution的Provider Binding模式，不恢复退役的AUDIO_TTS/audio.tts槽位或第二套配置。
连接/凭证/Binding/CatalogEntry使用现有Provider身份，新增speech_http_v1协议合同，
语音继续走voice NodeRun→Operation→Artifact链，媒体不经文本LiteLLM Proxy。

首个协议形状采用同步HTTP speech请求：model/input/voice必需，格式/速度/指令只在模型合同声明时接受；
返回音频bytes，MIME/大小/解码验证后按冻结规则规范化WAV。路径、Bearer身份、超时/未知提交、
SSRF/外发/来源用途与其他媒体同门。协议支持不等于任意兼容服务或账号已可用。
参考的Speech API提供此形状，但当前列出的旧型号已有退役计划，不把旧型号写成发布默认。
[官方协议参考](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create)

VoiceExecutionSpec新增engine=provider_binding分支：binding_id/connection_revision_id/credential_revision_id/
catalog_entry_id/manifest_hash/compiler_version/destination_revision_id、voice、rate、请求格式与规范化版本全部冻结。
旧snapshot保留原身份供读取，不作为新操作授权；Edge活动执行按N06移除。
本次显式语音Binding覆盖优先于项目Profile语音默认；无有效绑定提示设置，
不再使用部署环境默认音色或eSpeak回退。默认只用于预览初始化，执行前必须显式冻结。
配置页面提供URL/Key/模型ID、合同允许音色/参数，分别显示合同支持与实际账号证据。
消费项目只能使用本Workspace绑定，N05公共素材共享不共享模型凭据。

长文本按模型上限预先分段，各段独立明确命令/NodeRun，最后本地拼接，不在Adapter里无限拆分或重试。
回执绑定段hash/顺序/原Artifact/实际时长，字幕依实际音轨验证。播放已有音频无新调用，
新音色试听是新的生产操作，费用/外发需当前授权。
I8必须完成配置→预检→授权→生成→解码→使用→重启恢复的音频切片，
不能以静音、固定两音色或仅schema代替该产品验收。

## 机构版三级模型配置收敛

独立资产图像生产使用同一图片链。image Binding 的 purpose=keyframe 是既有图像协议分类值，
不要求创建 Shot；asset 目标按 media_type=image 及实际 image.generate/image.edit 能力验证。
不重命名冻结 Binding 或创建第二套资产模型连接；正式资产采用须符合当前明确授权。

依据 Owner N06/N08/N10，平台接入、项目默认和本次生成选择使用具体绑定。运行时沿既有外发与执行身份合同。

### 唯一写入与解析

1. **平台接入**复用ProviderConnection/不可变连接修订、ProviderModelBinding、ModelCatalogEntry和现有能力证据。
   连接和凭据的写入界面在全局模型设置，数据限当前 Workspace 授权。缺配置的场景入口链接到当前项目模型设置。
   连接检查、目录读取、能力说明与真实生成证据分列；不以测试按钮隐含付费生成。
2. **项目媒体默认**统一扩展既有ProductionModelProfile的项目行，保存图片/视频/语音三个明确Binding引用及语音选项。
   它们是此三类默认的唯一事实；不再向多个媒体slot、ProjectProviderBinding或ProjectCreativeProfile重复写同一选择。
   新项目为空，缺项显示未配置。平台推荐只返回候选与理由，用户接受后进入草稿，再显式保存。
   语言模型保留现有规划槽与受管 Gateway 身份。工作空间 Profile 只允许保存规划槽，项目首次保存可继承其语言设置。
3. **单次生成**在原执行意图/预览上保存可选requested_binding_id与参数，不另建配置表。未指定时解析项目对应默认；
   工作区的通用语音合成协议允许将服务地址、凭据与用户填写的模型 ID 绑定到 WAV 输出合同。平台配置本身不会生成音频。项目可保存默认音色；导出准备与独立配音素材可改用另一绑定并指定该模型的音色。语音连接是否在用户账号真实可用，以该绑定的真实回执为据。
   指定时只影响本次。镜头设计保存拒绝旧 `model_overrides` 及图像、视频模型名字段。
   旧镜头记录保留原值，编辑投影、建议草稿和新生成计划使用当前合同。
   音色可作为项目默认；单次任务可保存和冻结音色与语速。目前 WAV 由语音协议决定，项目级语速和指令默认仍待运行时接线。
4. 媒体解析为“本次显式绑定→项目对应默认→明确缺失”，没有workspace媒体default、旧binding或注册顺序兜底。
   Binding一经选中，停用/权限/能力/账号/外发不符合即阻断，不能继续找下一模型。
   图片各用途使用同一项目图片默认作为候选身份，仍按本次image.generate/image.edit等能力分别校验；
   默认模型不支持编辑时给出替代建议并重新确认，不以“默认图片”承诺所有图像能力。
5. 执行前仍由原SelectionPlan/ExecutionModelResolution和VoiceExecutionSpec冻结真实身份，
   包含项目配置version、具体绑定/连接/凭据/目录/Manifest/目的地修订及输入指纹。
   Runtime只消费冻结结果；新配置不改变在途/未知提交/历史任务的查询、下载或恢复身份。

### 配置与生成的并发边界

项目设置单事务CAS保存，零Provider操作；三个媒体选择可部分PATCH但每次仅一个原Profile版本增量。
接口空值表示明确清空，字段缺省表示不改；未配置是合法保存状态但不能执行该类生成。
项目默认变化使依赖旧默认的未提交预览失效；本次显式选择也须验证其实际依赖修订，不把无关字段变化解释为换模型。
具体指纹同时记录所用配置来源及绑定身份：若实现初期按整个Profile.version保守失效，允许多一次重新预览，
禁止不校验身份而继续提交。能力/连接/引用/素材/授权变化都需重新预览；旧授权不能复用给新模型。
前端隐藏新模型不支持的控件，但保留旧草稿并显示不兼容项；明确重置/转换后再提交，不静默删参数或素材。
高级Prompt仍走同一上下文/外发检查及冻结，不是原生Provider请求注入入口。

### 旧配置处理与验证

迁移前逐项目输出旧解析结果与所有显式来源，只读记录差异。仅唯一、同Workspace且无歧义的既有显式项目选择
可按冻结映射导入；workspace继承、不同图片槽选择不同模型、旧Shot覆盖、重名绑定、停用或失效配置进入待核对清单。
不得为了三下拉好看任意选一个，也不能把停用解释成未配置然后启用别的模型。
受影响项目的新生成在完成核对前保持阻断，历史冻结执行照常只读恢复。
项目仍记录旧媒体槽时，当前媒体绑定与旧参数一并进入核对。核对页只呈现可按目录确认的非敏感参数，
用户在需要的单次生成中确认并保存实际要用的参数。确认项目的三项默认后，旧槽原值在原项目行归档。
旧 media-config、simple-mode 和 ProjectProviderBinding 写面已退役。历史冻结任务保留其实际提交参数。
若涉及旧持久数据清理，按主合同硬门另行授权；设计/隔离迁移测试不等于获准删除实例记录。
文本默认不依赖注册顺序：新受控调用须明确受管Gateway身份；缺失则提示平台设置。旧文本/媒体所有消费者
必须逐项分类，不能只改模型设置页面就宣称已统一。

验收配置用例MC01–08：缺失零发送；同名跨连接精确引用；项目CAS冲突保留草稿；临时覆盖不改默认；
不兼容切换不丢输入；新预览与提交身份一致；旧未知操作不重发；旧配置冲突清单不自动裁决。
实际接口见 [API 的机构版三级模型配置](API.md#机构版三级模型配置-api)。工作空间、项目与单次选择使用离线回归核对；真实生成依实际授权与冻结回执验收。
