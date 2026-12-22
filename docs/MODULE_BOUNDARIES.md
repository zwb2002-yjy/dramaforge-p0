# MODULE_BOUNDARIES — 模块边界与依赖方向

Status: current（入口见 [CURRENT.md](CURRENT.md)）
Updated: 2026-10-07；迁移状态统一见 [DATA_MODEL.md](DATA_MODEL.md)。

本文件只回答一件事：**哪一层可以依赖哪一层。**

世界观见 [CANONICAL_ARCHITECTURE.md](CANONICAL_ARCHITECTURE.md)；术语见
[DOMAIN_VOCABULARY.md](DOMAIN_VOCABULARY.md)；实际依赖差异以
`scripts/arch_import_scan.py --check` 与 `scripts/architecture-baseline.json` 为准。

---

## 一、层定义

先区分职责，不能用“frontend”同时指浏览器和服务端入站层：

| 职责 | 边界 |
|---|---|
| Frontend UI | 浏览器视图与草稿；只能经统一 API Client 访问后端，不直连 Provider/Worker |
| Backend API | HTTP 入站适配；鉴权、输入校验、命令/查询转发，不复制领域规则 |
| Backend Worker | 异步入站适配；消费任务并调用领域服务和 Runtime，不另建业务生命周期 |
| Application | 用例编排、权限与业务操作入口；导演/生产写入经对应 Command，账号/连接/资产管理经对应领域服务 |
| Domain | 领域事实和业务规则，不依赖浏览器、HTTP 或队列入口 |

Application 是职责，不是“可依赖任意层”的新层。当前 `production/application` 仍归
production；其他应用编排与领域代码混在同包的现状属于未解决的边界债务，不能仅
重分类目录或改名来放行既有越界。下表是后端 import 门使用的物理归属；浏览器不在
Python 扫描范围内，其调用边界另由 API/client 检查、行为测试和 Review 验证。

| 层 | 当前包 | 职责 |
|---|---|---|
| **backend_api** | `app/api/` | HTTP 入站适配，转发至应用入口 |
| **backend_worker** | `app/workers/` | 异步任务消费和 Runtime/领域服务调用入口 |
| **maintenance** | `app/maintenance/` | Owner 显式触发的恢复用例编排；仅恢复已有失败身份，不创建新的付费生产 |
| **composition** | `app/main.py`、`app/prepare_database.py`、`app/model_registry.py`（精确装配入口） | FastAPI 路由、生命周期资源与基础设施客户端的装配入口，不承载业务用例 |
| **bootstrap** | 仅 `app/install_env.py` | 独立安装配置生成入口，不被业务层反向调用 |
| **contract** | `app/contracts/` | 共享的**类型化契约**：命令、事实、事件、Director Runtime 契约。不含持久化、不含 HTTP |
| **director** | `app/director/`（不含 `creative_capabilities`） | 提案式编排：理解、推理、建议、等待、恢复、委派 |
| **creative** | `app/director/creative_capabilities/` | Style / Skill / Pack / VisualBible / ShotLanguage / Resolver / Compiler。**无生命周期** |
| **production** | `app/production/`、`app/execution/`、`app/runtime/`、`app/workbench/` | 可靠执行已确定的生产意图：Graph、NodeRun、Outbox、重试、恢复 |
| **provider** | `app/providers/` | 外部模型能力：manifest、compiler、runtime adapter、连接与凭据 |
| **domain** | `app/access/`、`app/assets/`、`app/consistency/`、`app/delivery/`、`app/editing/` | 产品实体与业务事实 |
| **shared** | `app/shared/`、`app/events/`、`app/security/`、`app/storage/`、`app/config.py`、根包 `app/__init__.py` | 基础设施原语与配置；根包只作命名空间，不承载业务逻辑 |

---

## 二、允许的依赖方向

```text
backend_api / backend_worker → 原有后端业务层及入站适配（import 可见性；业务调用须遵守上述职责）
backend_api → maintenance 的 Owner 恢复用例入口
contract   → 仅 shared
director   → creative, domain, contract, shared
creative   → domain, shared
production → creative.contracts, provider, domain, contract, shared
provider   → domain, shared
domain     → shared          ← 项目初始化经 Backend API 装配同事务调用原 compiler
shared     → 无内部层依赖
```

### 受限恢复与装配入口

maintenance 是应用编排职责，不是第三个 Runtime 或任意跨层入口。它只允许依赖以下模块，
以及本包内部模块：`app.access.models`、`app.access.projects`、`app.config`、
`app.director.inbox_models`、`app.director.wakeup_replay`、`app.events.models`、
`app.events.outbox`、`app.events.service`、`app.execution.models`、
`app.execution.synchronous_results`、`app.runtime.scheduler`、`app.shared.enums`、`app.shared.errors`。
这些依赖用于 Owner 校验、失败身份读取、已有回执核对与正常恢复调度；不允许直接调用 Provider
或绕过原有 Runtime 的用户门。只有 Backend API 可从包外调用它；领域、共享、Runtime 和 Worker
不得反向依赖该恢复编排入口。

composition 仅允许 `app.main` 依赖 `app.api.errors`、`app.api.v1.router`、`app.config`、
`app.events.sse`、`app.providers.litellm_gateway.client`、`app.runtime.resources`、
`app.shared.db`、`app.shared.observability`，用于装配和资源生命周期；不能在其中增加业务操作。
`app.prepare_database` 是数据库初始化入口，只允许依赖 `app.providers.catalog_sync`、`app.shared.db` 与 ORM 装配根。
`app.model_registry` 仅执行既有 ORM 注册，其应用内调用方只允许 `app.prepare_database`、`app.workers.director`、
`app.workers.dispatcher`、`app.workers.jobs`；注册根只允许导入扫描器 ORM_REGISTRY_MODELS 中的十八个既有模型模块，
同层 composition 亦受该精确规则约束。Alembic、维护脚本及测试在初始化阶段使用同一注册函数。
bootstrap 仅允许依赖 shared。除上述精确启动入口外，其他应用模块不得导入 composition/bootstrap；
需要共享的逻辑应属于其实际责任模块，不能经启动入口转发。

扫描到未分类的内部模块或内部导入时必须报错，包括没有跨层导入的新包；不再将 `other`
当作自动放行。新增归属与允许方向须先按 Owner 边界决定，不能靠 baseline 豁免未知层。

规则与现状不一致时，以核实的调用链为准登记缺口。债务记录不覆盖本节规则；
不得为了让现状"合规"而放宽本节，也不得在未修代码的情况下声称已合规。

## 三、禁止的依赖方向

```text
creative      !→ director
creative      !→ production
creative      !→ provider
provider      !→ director
provider      !→ production
provider      !→ backend_api / backend_worker
contract      !→ director
contract      !→ production
contract      !→ provider
domain        !→ director
domain        !→ creative
provider adapter !→ application service
director      !→ provider adapter（见 §四.3 的受限例外）
Frontend UI   !→ Provider / Worker（浏览器不得直接调用）
director      !→ 直接调用媒体 Provider
```

两条不可让步的推论：

- **Production 不允许通过 Director 才能访问 Creative Layer。**
- **Creative Layer 不允许知道具体 Runtime 的存在。**

---

## 四、判定规则（可执行）

以下规则用于 Review 与静态检查；静态门只证明其覆盖的 import 方向，不证明调用职责。

### 4.1 Creative 必须可独立加载

- `app/director/creative_capabilities/**` 的 import 不得出现
  `app.director.runtime`、`app.director.workflows`、`app.execution`、
  `app.production`、`app.providers`、`app.workers`。
- 允许的 outbound：`app.assets.*`（domain）、`app.shared.errors`。

### 4.2 Provider 不得含创作决策

- `app/providers/**` 不得 import `app.director.*`、`app.production.*`、
  `app.workbench.*`、`app.api.*`。
- Provider 不得出现 Style / Skill / VisualBible / ShotLanguage 的选择或解释逻辑。
- Provider 只消费已经确定的请求；把创作意图翻译成请求是 Creative/Production 的职责。

### 4.3 Director 访问 Provider 的唯一合法形态

Director 需要文本 LLM 才能工作，因此存在受限例外：

- **允许**：Director 经由 `app/contracts/` 声明的端口/契约访问文本推理能力。
- **禁止**：Director 直接调用媒体 Provider；Director 逻辑内写死 Provider 参数。
- 现状 `director/text_transport.py` 直接 import `providers.registry` /
  `providers.model_profiles.*` / `providers.contracts.*`，属**待收敛例外**。

### 4.4 Production 不得依赖 Director 业务

- `app/production/**`、`app/execution/**`、`app/runtime/**`、`app/workbench/**`
  不得 import `app.director.assistant_models`、`app.director.proposal_models`、
  `app.director.turn_service` 等 Director 业务模块。
- 允许 `production → creative.contracts`：Production 可以消费 Creative 的**契约**
  （如引用意图、参与计划），但不得消费 Director Runtime 的会话/提案状态。
- 该方向的现存越界见映射文档 §4 问题 2；具体边以 `arch_import_scan.py --violations` 为准。

### 4.5 Contract 层必须保持中立

- `app/contracts/**` 不得 import `app.production.*` 等实现包。
- 被契约引用的模型**必须定义在契约层内**，由实现层反向 import。
- `ShotReferenceIntent` 已归 `app/contracts/shot_reference.py`；contract 不再依赖 production。
  生产编译器直接 import 契约类型，不保留旧重新导出，也不存在兼容入口豁免。

### 4.6 前端只有一个入口族

- 前端不得直接访问 Provider。
- 前端不得直连随机 worker。
- 导演/生产写入最终进入对应 **Director Command** / **Production Command**；
  账号、连接和资产管理写入进入对应领域的应用服务，保留权限与事务校验。
- 前端调用必须经由 `frontend/src/lib/api.ts` 的统一客户端（含 CSRF、
  workspace header、错误解析），不得散落裸 `fetch`。
- 统一客户端只接受后端相对路径，后端 origin 由配置决定；SSE 创建与凭据也归客户端，
  组件保留订阅/卸载生命周期。现有 ESLint 门限制客户端之外的网络全局和明确的
  window/globalThis/self 网络成员；行为测试验证外部路径在请求前被拒绝。
  这不证明任意动态属性、全局对象再别名或第三方 SDK 的间接 I/O，相关新增调用仍须 Review。

---

## 五、物理布局参考（不构成迁移要求）

```text
backend/app/

director/
  runtime/
  context/
  application/

creative/
  contracts/
  skills/
  styles/
  packs/
  visual_bible/
  shot_language/
  resolver/
  compiler/

production/
  runtime/
  graph/
  commands/

providers/
  adapters/
  capabilities/

domain/
  project/
  story/
  scene/
  shot/
  asset/
  editing/

api/
workers/
```

**执行纪律：** 依赖与职责规则约束当前实现；上图不要求创建每一个目录或空壳模块。
只有具体任务证明迁移收益并明确调用方与验证范围时才调整布局，不授权新增
facade / compatibility import；当前未发布策略要求直接更新调用方并删除被替换实现，
不保留过渡别名。不要一次移动大量活跃文件。

---

## 六、边界如何被强制

| 机制 | 位置 |
|---|---|
| 退役表面禁止回归（源码扫描 + FORBIDDEN_FILES） | `scripts/check_canonical_surface.py` |
| 仓库目录与敏感文件规则 | `scripts/repo_guardrails.py` |
| generated OpenAPI 一致性 | `scripts/check-generated-api.mjs` |
| 浏览器统一传输入口 | `frontend/eslint.config.js`（由 lint 执行）、`apiTransportBoundary.test.ts` 与 SSE 行为回归；DTO 权威门不替代此检查 |
| 容器质量门 | `docker-compose.quality.yml`、[DEVELOPMENT.md](DEVELOPMENT.md) |
| 增量依赖方向门禁 | `scripts/arch_import_scan.py --check`，由 backend 完整容器门执行；定向测试不等同此门 |

### 增量依赖门禁合同

- §二/§四 的允许方向是规则；不能通过放宽规则把现状宣告合规。
- `scripts/architecture-baseline.json` 逐条登记既有越界 module edge、原因和初始源码基线。
  新增越界边、已消失却未移除的豁免、无原因/重复豁免、解析失败均使 `--check` 失败。
- `--matrix` / `--violations` 保留信息性输出；增量门通过只表示债务未增加，
  不表示所有依赖已经符合目标架构。新增豁免必须作为显式架构决策审阅，不能自动重建基线来过门。
- 检查覆盖 backend 的绝对/相对 import、package re-export 与字符串字面量动态导入；
  不证明反射/计算式导入、前端 HTTP 路径或业务调用语义合规，这些仍由专门测试和 Review 验证。

## 机构版执行与领域装配

- API 在原事务中注入 Production 事实读取。项目列表在访问授权后的同一查询读取正式封面与计数，场景结构变更锁定被移动镜头关联的实验，并用同一影响数据重验确认指纹。模型连接仍校验工作空间和连接修订，生成证据由 Production 按精确运行和产物读取。
- Worker 在已选择的项目范围内注入生产观察、跟踪和首次发送前的正文来源核验。预览、准入、事件处理和恢复各自保留作用域与原执行身份。
- 导演的窗口预算、计数回执及预检错误使用 TextBinding 共享事实；协议格式、请求哈希及实际预检归 Provider。API 的工作流视图经 Production 读取具体模型合同的参考容量，分别呈现无法解析、无该槽和无上限。


沿现有分类和ALLOWED依赖，不新增任意跨层的Application/Composition包。
具体新叶模块可按实现切片细分，但所有者如下，不能通过路径重分类改变正式事实归属。

| 能力 | 物理落点与依赖 | 不可越过的界限 |
|---|---|---|
| MasterRun/Plan/Flow/监督 | app/director内新领域服务/模型，依domain/contract/shared | 不import Production/Provider实现；只消费注入端口 |
| RuntimeControl/Graph/Checkpoint | app/director/runtime，DTO进入app/contracts | 不把checkpoint正文变成业务事实，不跨域写正式对象 |
| 原子受理/文本端口桥接 | app/workers/director_adapters.py及既有API装配；session/RLS由入站持有 | 仅调用领域校验/命令并原子提交；无业务状态机/隐藏授权/Provider决策 |
| 本地解析/研究/知识/公共引用/来源限制 | app/assets的领域叶模块，延续当前域分类 | 不访问Director/Provider ORM或网络；研究模型输出经可信装配调用领域写入 |
| 模型准入/实际发送 | 现有Provider与Production各出口；project策略由受控domain/shared原语提供检查 | 不改变原Operation/Invocation身份；无第二发送流水Runtime |
| 私有与公共引用字节 | 原Storage/受限资格读取端口 | 只返回合法被引用对象；公共可见不意味着源项目任意SELECT |
| Frontend | 现有React路由/统一client/Query/SSE | 不以mock状态、浏览器LLM调用或自行写状态绕后端用户门 |

实际扫描允许backend_worker/backend_api装配所有既有业务层；Director只接收中立协议，
Provider不为适配DTO新增provider→contract边，由入站桥接既有Provider结果。
Domain研究写服务接受其领域内定义的AnalysisResultIntent及已验证来源身份，
不能为了读取Invocation而import app.director；装配先通过Director结果端口核对调用事实，再交领域服务。
模型文件的跨域FK使用字符串表引用，不以FK需求引入运行时反向import。

完整模型注册继续使用当前model_registry已有的assets.models、director.turn_models/runtime.models、
providers.models入口；新增叶模型在所属域入口集中导入注册，不添加shared registry→新叶域的债务边。
不创建平行ORM类或同义重导出API。Alembic metadata与后台进程必须实测全模型可达，
不能凭import声明就宣布注册完成。若实现选择改变此方案，先在本权威与映射解释真实依赖，
不能通过baseline自动生成放行新增债务。

现有domain_tools/reconcile/text_transport的直接跨层依赖按对应切片收敛到注入端口；
修复后移除精确已消失的baseline项，不改其他会话未提交的baseline，不以大目录搬迁代替行为回归。
自动研究与公开知识/公共资产均复用现有两Runtime和领域服务，没有Research Runtime或Asset Runtime。
