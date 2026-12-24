




# CURRENT — DramaForge 唯一文档入口

本文件是仓库当前文档入口。代码、迁移、测试和运行结果是“现在实际是什么”的最终事实；
文档用于说明产品边界、架构约束和操作方式。历史方案、阶段审计、Task Contract、Review、
Golden/验收流水和一次性执行记录不留在当前树中，只通过 Git 历史追溯。

`dev` 是日常集成基线，功能分支的改动须独立核对其提交与验收；`main` 仍是受保护发布
基线。文档中的当前实现不表示功能分支已合并、运行实例已更新、模型账号已验证或版本已发布。迁移头唯一记录在
[DATA_MODEL.md](DATA_MODEL.md)，发布条件与运行身份见 [V1_STATUS.md](V1_STATUS.md)。

## 未发布阶段的统一规则

每项能力保留一个执行路径。Director Agent 使用显式 Python 对话循环，固定 Workflow
继续使用 LangGraph 处理持久等待。媒体必须通过
已确认的冻结模型计划 → NodeRun → ProviderOperation → Artifact 生产链。模型合同来自
文件目录，连接下的模型以具体 Binding 或带连接身份的文本 ID 选择。已替换的执行路径、
DTO 别名和未接入的第二套身份表不保留兼容。历史迁移、证据和旧数据不用于自动启动工作
或恢复成新调用；新 Create 仍须当前资格和显式用户授权。

新文本生产仅使用工作区拥有的内部 LiteLLM Proxy 版本化引用；媒体继续使用原
Compiler / Runtime 与冻结 Binding。通用 Images 合同支持配置不同服务地址和模型 ID，
不据目录可见或合同测试推断真实生成通过。旧静态文本配置及历史凭据仅按实际历史
引用保留；未知提交不重放。配置、迁移与运行限制见 [MODEL_PROVIDER.md](MODEL_PROVIDER.md)
和 [DEPLOYMENT.md](DEPLOYMENT.md)。代码集成不代表任一 LAN 实例已验收。

## 当前产品

DramaForge 的目标用户是地方文化研究机构工作人员，当前实现全面适用于机构版；专业版与
主动开源生态不属当前产品范围。机构版目标、实现边界与交付顺序见
[PRODUCT](PRODUCT.md#institution-product)。机构版复用已有镜头、素材与生产能力，
不能把目标用户定位等同于机构能力已验收。既有主链为
（**摘要**；canonical 定义见 [CREATION_FLOW.md](CREATION_FLOW.md)）：

```text
故事 / 剧本 → 资产 → Scene / Shot → 视频生成（文生视频、正式关键帧或参考素材）
→ Review / Repair → Editing → Final Film（MP4 + SRT）
```

Director Runtime 负责提案和编排；Production Runtime 负责真实生产执行。
用户通过显式 Apply / Save / Formal / Export 门决定哪些内容进入正式生产事实。
Owner 补充决定 N13 允许在完整制作计划中一次明确批准这些动作的具体范围，并由同一持续目标受控执行。普通对话与历史计划不因此获得额外权限；当前实现状态见 EXECUTION_STATUS。

机构版按当前 [PRODUCT](PRODUCT.md)、Owner 已批准的 N13–N15 决定和[机构版适用范围](CANONICAL_ARCHITECTURE.md#institution-scope)推进。原设计输入与已替代方案通过 Git 历史追溯。产品与旅程合同分别回填
[PRODUCT](PRODUCT.md) 和 [CREATION_FLOW](CREATION_FLOW.md)，不另建机构版架构宪法。
当前阶段、未完成工作及实际证据的唯一执行入口为
[implementation/EXECUTION_STATUS.md](implementation/EXECUTION_STATUS.md)。该目录是本次长期任务
明确要求的执行管理材料，不替代各领域权威，不以设计完成表示代码或产品已验收。

## 当前权威文档

| 领域 | 文档 |
|---|---|
| 架构宪法 | [CANONICAL_ARCHITECTURE.md](CANONICAL_ARCHITECTURE.md) |
| 当前架构 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 当前代码到目标架构映射 | [ARCHITECTURE_MAPPING.md](ARCHITECTURE_MAPPING.md) |
| 术语 | [DOMAIN_VOCABULARY.md](DOMAIN_VOCABULARY.md) |
| 模块边界 | [MODULE_BOUNDARIES.md](MODULE_BOUNDARIES.md) |
| 产品 | [PRODUCT.md](PRODUCT.md) |
| 创作主链 | [CREATION_FLOW.md](CREATION_FLOW.md) |
| Production Graph | [PRODUCTION_GRAPH.md](PRODUCTION_GRAPH.md) |
| Director Runtime | [DIRECTOR_RUNTIME.md](DIRECTOR_RUNTIME.md) |
| Production Runtime | [PRODUCTION_RUNTIME.md](PRODUCTION_RUNTIME.md) |
| 模型与 Provider | [MODEL_PROVIDER.md](MODEL_PROVIDER.md) |
| 数据模型 | [DATA_MODEL.md](DATA_MODEL.md) |
| API | [API.md](API.md) |
| 前端工作台 | [FRONTEND_WORKBENCH.md](FRONTEND_WORKBENCH.md) |
| 信息架构（路由、导航、用户门位置与界面术语） | [INFORMATION_ARCHITECTURE.md](INFORMATION_ARCHITECTURE.md) |
| 当前 V1 / 发布状态 | [V1_STATUS.md](V1_STATUS.md) |
| 开发与测试 | [DEVELOPMENT.md](DEVELOPMENT.md) |
| 部署 | [DEPLOYMENT.md](DEPLOYMENT.md) |
| 发布 | [RELEASE.md](RELEASE.md) |
| 已做出的技术决策 | [adr/README.md](adr/README.md) |

文档发生冲突时，以代码、迁移、自动化测试和实际运行结果为当前事实；
目标架构冲突记录在 `ARCHITECTURE_MAPPING.md`，不要重新引入第二套方案文档。

## 约束执行索引

本表只导航，不复制规则正文，也不要求为每一行新增测试或记录。

| 约束 | 唯一权威 | 现有执行机制及边界 |
|---|---|---|
| 主链、两个 Runtime、创意语义合同与唯一生产事实链 | CANONICAL_ARCHITECTURE | 架构 Review + 对应行为测试；不能靠名称/字符串扫描证明全部符合 |
| 模块依赖与真实债务 | MODULE_BOUNDARIES（规则）、ARCHITECTURE_MAPPING（差距） | `arch_import_scan.py --check` 与 `scripts/architecture-baseline.json`；仅检查已覆盖依赖、新增债务和过期豁免 |
| 共享领域术语 | DOMAIN_VOCABULARY | 类型/公共合同与 Review；不检查普通变量或逐字文案 |
| 路由、导航、用户门位置与界面术语 | [INFORMATION_ARCHITECTURE](INFORMATION_ARCHITECTURE.md) | 路由树、生产路由检查与组件行为测试；术语一致性由受影响测试和 Review 核对，不新增独立字符串扫描 |
| 用户门、应用授权与归属、执行身份、幂等、恢复 | 对应领域权威；隔离见 [DATA_MODEL](DATA_MODEL.md#当前应用授权与后台归属) | 现有 Unit、PG Integration、关键 E2E；数据库约束和静态 import 门不能替代实际读写授权验证 |
| 退役表面、目录与敏感文件、Provider 权威 | ARCHITECTURE 退役边界、目录策略、MODEL_PROVIDER | `check_canonical_surface.py` 检查代码标识符及精确合同字符串，忽略普通说明；目录与凭据由 `repo_guardrails.py` 检查，Provider 由 `check_provider_authority.py` 检查。静态引用检查不替代动态注册与实际行为验证 |
| Agent 范围、授权与报告 | [AGENTS.md](../AGENTS.md#git-and-ownership) | 按当前任务中的明确授权和目标分支判断。已启用的本地 pre-push 拒绝直推 main。`repo_guardrails.py` 检查 Git 索引中的目录和凭据，不判断任务授权或审批 |
| 验证选择、测试资产、产物生命周期 | DEVELOPMENT | 共享质量脚本及 `test_run_quality_script.py` / Compose 合同；批次与保留判断由任务审查落实 |
| CI、集成与发布保护 | RELEASE | 本地测试验证工作流合同，GitHub Rulesets 限制分支与标签，发布工作流核对来源。远端配置、实际运行结果和 Owner 签收分别核验 |

规则变更在同一变更中完成：确认权威与适用范围 → 核对受影响调用方、Agent 入口、
脚本、测试及 CI/Ruleset → 同步实际受影响部分 → 执行对应验证 → 移除过时描述。
只澄清文字且执行机制已经正确时，不为凑齐文件数修改检查器或新建字符串断言。
改变机器行为时必须验证接受/拒绝语义；变更远端 CI/Ruleset 才要求对应远端实际证据。
架构原则、豁免扩展与付费执行权限的变更由 Owner 决定，检查失败不构成放宽规则的授权。
新增债务不能靠重建 baseline 消除；参考方案、待决设计不自动成为硬门或新任务。
完成报告区分已实施、已验证、未完成和明确不采用；局部门通过不代表整个治理计划完成。

## 机构版实施依据

先按[机构版宪法适用表](CANONICAL_ARCHITECTURE.md#institution-scope)确定业务归属，再查上表的领域权威。当前能力计划和证据在[执行状态](implementation/EXECUTION_STATUS.md)。已被替代的计划、冻结清单和接口定义退出当前入口，实际调用方直接使用当前实现。

## 历史 Phase / 「本轮」标记

文档中出现的 “Phase 2/3/4/5/7”、「本轮」等是**历史推进批次标记**，不是仍然有效的
路线图索引。没有单独的 Phase 路线图文件。若条款与 Status: current 的权威文档冲突，
以权威文档和代码为准；不要按 Phase 编号启动新工作。

## Director Agent 参考入口

现有有界工具循环、Skills 快照、只读工具与待采纳提案，以及后续扩展合同，
统一见 [DIRECTOR_RUNTIME](DIRECTOR_RUNTIME.md#director-agent-target)，
实施依赖见 [ARCHITECTURE_MAPPING §5](ARCHITECTURE_MAPPING.md#director-agent-sequence)。
模型支持只维护 [MODEL_PROVIDER](MODEL_PROVIDER.md) 与从源码生成的
[支持矩阵](generated/MODEL_SUPPORT.md)，不另存逐模型手写矩阵或源码审计快照。

## 历史资料规则

以下内容不属于当前树的长期文档：

- 已完成或已被替代的开发/发布方案；
- 某个 SHA 的能力矩阵、闭环审计和阶段 Review；
- 真实 Provider / 付费测试的逐次调用说明、临时预算说明和 Golden 流水；
- DEV/REL 的一次性执行记录、截图清单、临时 evidence 清单；
- 已完成的 Task Contract 和旧 Release Board。

需要追溯时使用 `git log` / `git show`。正式可重复验证逻辑保留在测试、CI 和
`scripts/` 中；临时运行证据写入被忽略的 `tmp/`，不提交仓库。

## 仓库布局

```text
backend/    FastAPI、领域服务、Workers、Alembic、测试
frontend/   React/TypeScript 工作台与前端测试
infra/      LiteLLM、Nginx 等运行配置
scripts/    CI、发布、可重复验收与维护脚本
fixtures/   自动化测试和验收固定输入
.github/    CI / Release / Security
```

编码 Agent 先读根目录 [AGENTS.md](../AGENTS.md)（从仓库根打开时为 `AGENTS.md`），
再从本文件定位对应领域文档。
