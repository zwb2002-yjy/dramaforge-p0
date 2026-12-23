# DEVELOPMENT — 开发与测试权威

Status: current（入口见 [CURRENT.md](CURRENT.md)）

## 原则

运行时、依赖安装、静态检查、测试和 E2E 统一在 Docker 中执行；宿主机不创建
Python venv、不安装 Node 依赖，也不直接启动 API 或 Vite。
Git、PowerShell 和容器编排脚本自身的隔离测试可使用宿主原生工具；它们不安装应用依赖，
不启动宿主 API/Vite，不替代容器中的产品测试。

## 本地开发

```powershell
# 从源码构建并启动完整栈
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

前端网关是唯一宿主应用入口：http://127.0.0.1:8080。
`docker-compose.dev.yml` 只把 PostgreSQL/Redis/MinIO/LiteLLM 调试端口发布到回环地址，
不改变基础栈的内部网络边界；该 opt-in 文件仍不得用于不受信网络。

## 权威质量门

### 日常反馈与收尾

开发期间使用现有入口的定向模式（每次构建当前源码，复用锁定依赖的 Docker 缓存）：

```powershell
.\scripts\run_quality_in_docker.ps1 -Stage BackendTests -TestArgs @('tests/unit/test_ci_workflow_contract.py', '-q')
.\scripts\run_quality_in_docker.ps1 -Stage FrontendTests
.\scripts\run_quality_in_docker.ps1 -Stage DirectorSmoke
```

BackendTests 默认执行后端 unit；FrontendTests 默认执行 Vitest，可用 TestArgs 传递
测试路径/过滤参数。参数直接传给测试程序，不拼接 shell。定向模式禁用容器网络，
不启动 PostgreSQL、Redis 或真实 Provider，不执行 Compose down，不生成额外报告目录。
因此它不适用于需要外部服务的集成测试，也不代表 Full Gate 通过。

`DirectorSmoke` 先跑 Director 工具循环、技能、工具与持久受理单测，随后在独立容器中用 Chromium
跑导航和导演对话旅程。浏览器旅程使用 mock API，覆盖预览、明确授权、进度、修订冲突、停止和交付查看。
阶段固定用例，任一步失败时返回该退出码。

先验证后续工作依赖的公共接口。其余改动按连贯批次审查和测试，不必每次保存都重跑。
失败时先做最小复现，修复后验证受影响的行为和调用方。按下表选择本地检查，
多项变化取最高实际风险。影响不明时先查调用链，仍无法界定的行为变化升级 Full。

| 本地修改范围 | 批次完成时的验证 | 升级条件 |
|---|---|---|
| 只读审计 | 引用当前源码与调用者，不启动测试或服务 | 有实际修改后重新判断 |
| 文档澄清、链接、普通措辞 | 差异、相关链接/锚点；涉及可执行合同则跑该合同测试 | 真正改变架构原则/安全或正式发布要求时升级 |
| 单域 Unit/fixture 去重 | 保留用例及共享 fixture 的受影响消费者；确认保留用例没有意外漏收集 | 删除独立风险覆盖不可接受；涉及 PG/E2E fixture 时补对应回归 |
| 单域实现、API/Runtime 局部修复 | 相关行为测试、静态检查及实际调用方回归；公开 schema 变化补生成客户端检查，数据库行为补 PG | 按真实依赖扩展验证，不因目录名、文件类型或同时修改前后端自动 Full |
| 质量脚本、检查器、构建/CI 配置 | 验证接受/拒绝、失败传播、资源归属与真实配置解析；构建输入变化验证受影响镜像，测试选择变化核对收集范围 | 只有无法通过受影响阶段可靠覆盖的跨栈执行、隔离或构建链变化才升级 Full，并说明具体风险 |
| 跨栈迁移、权限/身份/恢复的系统性变化，或无法可靠界定影响的行为变化 | 定向诊断后，由协调者对冻结候选执行 Full | Full 是这些风险和正式 CI/发布要求的验收方式，不是所有开发切片的默认结尾 |
| 已授权可再生临时产物删除 | 路径/归属/引用检查、删除结果与保留项核对 | 没有源码变化，不因此重跑产品全量测试 |

架构文档的改动按是否改变允许的行为、身份、安全或执行路径判断风险。系统性高风险或影响
无法界定时，在现有执行状态中说明升级 Full 的具体原因。阶段编号本身不触发 Full。

### 提交点与阶段终点

提交、暂停时的检查点、任务分支推送和集成按[项目授权规则](../AGENTS.md#git-and-ownership)执行。
在提交说明或对话中说明验证范围。暂停时保留在途工作，交接已测、待测和下一步，不回滚重做。
试用环境能从正常入口走通样例时，可先交付入口、样例、预期结果和限制，继续后续工作。
机制验证、用户试用和合同最终验收分别依据各自证据记录。

### 并行分支整合与验收复用

1. **分支验证**　各分支按改动范围验证。整合前对照目标分支核对独有提交、文件差异和补丁，
   区分已纳入、SHA 不同但补丁等价、尚未纳入的改动。保留未提交和归属不明的工作。
2. **候选整合**　在获准的范围内把需要纳入的改动集中到同一候选。复核相对目标分支的独有提交和
   最终差异，再按上表确定验收范围。确认正常入口至最后一个实际消费者已连通，必需调用方已接入，
   已知阻塞已处理。
3. **完整验证**　需要 Full 时，由一名协调者在干净、冻结的最终候选上运行[未过滤的完整门](#完整验证)，
   不逐分支或中间提交重复执行。长门单次等待不超过约 10 分钟，间隙可做只读准备。失败或环境阻断的门
   仍未完成，排障后复验受影响阶段，再按合同验证最终候选。

**复用通过结果前**，说明原测试 SHA、工作树状态、适用的镜像 ID 和当前差异。
确认相关源码、依赖、测试、配置和环境未改变检查输入，且没有未解决的疑点。
仅提交元数据或无关文档变化无需重跑产品测试。摘要归属原候选，不能改标为新 SHA 的 Full，
也不能拼接分项结果。合同要求最终候选自身具备完整证据时，仍须在该候选运行完整门。

按任务合同、[当前工作流](../.github/workflows/ci.yml)和 GitHub 必需检查核对本地 Full 与远端 CI，
分别报告结果来源，不能互相代替。本地选测不削减 `main` PR、手动 Full 或[发布](RELEASE.md)必需检查。

### 测试资产的增删条件

测试用于保护独立行为与风险，不用于保存“曾经改过”的记录。清理开始先在对话中给出
本批次非显然删合决策的风险与保留覆盖，不要求逐文件、逐断言台账；普通临时产物删除
只核对范围和使用状态，不套用代码覆盖审计。
仅发现现有测试没有覆盖的可观察风险时新增或扩展测试；优先修改现有用例，不为每条文案、
每个删除文件或每轮修复新建测试文件、快照、fixture、包装脚本或治理自检。
重复断言可合并/参数化，但不能删掉不同角色、拒绝路径、事务、并发、恢复或未知提交场景。
Unit、PG Integration 与 E2E 即使操作相似，也可能保护不同风险，不能仅按名称或行数去重。
断言业务结果与副作用，避免仅镜像实现、绑定函数名/文件排版或让测试证明自己的配置。
新增保护说明独立风险；删合保护说明保留位置。测试数量、文件数量均不作为完成指标。

不带参数（或 `-Stage Full`）仍运行下述完整门。Full 拒绝 TestArgs，防止过滤测试后
误报全量通过。前端完整门的类型检查由 `npm run build` 执行一次。

后端本地项目安装使用共享 BuildKit uv 缓存。已有基础镜像与锁定依赖层、并且 uv
构建依赖缓存完整时，可加 `-OfflineProjectInstall` 让源码复制后的本地包安装禁止联网；
缓存缺失会失败，不切换包源、不安装宿主依赖。此参数只约束本地 Python 包安装步骤，
不宣称整个 Docker 构建或 Full Gate 都无需网络。缓存不是验收结果：仍须构建当前源码，
以本次镜像身份运行测试；依赖锁文件匹配不能证明旧镜像的源码匹配。
质量容器运行阶段统一使用已安装的环境：`uv run --offline --no-sync` 或直接调用
`.venv/bin`。依赖安装只发生在构建阶段，不能在每个检查开始时再次解析/重装项目。

### 产物生命周期

只因“曾经测试过、失败过、付费过或叫正式证据”不构成永久保留理由。
保留须服务于当前调试、当前候选验收、仍需恢复的业务或明确的交付/归档要求；
用途结束后清理。截图原件不得在使用中改写，但并不因此永久存档。

| 对象 | 保留边界与收尾 |
|---|---|
| 日常修改记录 | Git 保存代码变更，对话给出本批结果；不额外生成逐次修改台账、日期报告、源码快照或清理证明文件 |
| 普通成功测试输出 | 消费完清理本次临时日志、截图、trace、报告和中间合同文件。Full 摘要、环境重试证据和机构冒烟媒体按下文入口约定保留 |
| 失败诊断 | 只保留当前仍需排查的最小复现材料；问题解决或该任务/旧环境已明确废弃后清理，不要求为已废弃环境重新复现成功才能删除 |
| 正式候选证据 | 仅在该候选仍待评审、仍被有效发布引用或被明确要求归档时保留；废弃候选可整批清理，并停止引用其通过结论，不为每次开发构建建立正式证据包 |
| 旧实例数据、备份、真实生成样本 | 属于已明确弃用且无恢复/交付需要的旧环境时，列入一次历史清理批次；不默认先复制到另一处或重新压缩归档。当前作品、活跃数据库和对象存储另行处理 |
| 可能已计费或未知提交 | 有待核对/恢复需求时保留必要操作身份与回执，不能重提交；删除旧环境材料不撤销远端任务、不退费，也不授权新 Create。确需保留的最小事实不要求保留整个验收目录 |
| 测试源码、fixture、迁移 | 是当前可执行合同或构建输入，不是执行流水；按消费者和独立风险删合，不能因环境重置一起清空 |
| 当前构建缓存、镜像、worktree | 按使用状态和重建成本回收；未提交修改、未集成提交或归属不明时不删除，不终止其他会话 |

跨任务清理须由 Owner 在当前任务明确授权精确批次范围和清理操作，可在对话或用户要求的
单份方案中列明；历史任务的授权、旧方案或文件存在本身均不构成授权。按获准范围执行时，
不逐文件重复请示、不新增清理账本；发现范围外资源即停止处理该资源并另行取得授权。
只保留确有用途的例外并说明结束条件；历史失败、原始截图、备份或旧付费样本不再是整类
永久豁免。
环境重置可以终止旧候选用途，但不能凭目录日期推定新环境数据也已弃用。

临时输出只进任务自己的 gitignored `tmp/`；运行中保持隔离，收尾删除可丢弃输出，
不覆盖另一个会话目录。优先复用 Docker 构建缓存，不复制 node_modules、完整源码和镜像包。
没有单独的永久本地审计档案要求，也不自动触发真实 Provider 调用来补被清理的历史证明。
Full 入口的自动收尾范围见下文；其他专项输出仍由任务收尾，不宣称已经实现全仓 TTL。

### 专项 Agent 合同与集成

主 Agent 独占 CURRENT、架构权威、baseline、共享 CI/Compose 和最终验收；专项 Agent
按明确目录/文件拥有写权，不能同时修改同一权威。在现有对话明确目标、可写范围、
不可变边界、验收与回滚边界即可，不另建 Task Contract 或任务状态机；未授权文件只提交建议。
只读审计先列真实消费者、职责、替代影响和验证成本；再决定 KEEP/收敛/Owner 决策。
LangGraph、生产事实链、用户门、执行身份和付费授权不是依赖精简的可选项。

可并行只读审计。有写权的批次必须明确文件清单，共享 fixture 由一个负责人修改。
工作树隔离和提交按[项目授权规则](../AGENTS.md#git-and-ownership)执行。主 Agent 按
[并行分支整合与验收复用](#并行分支整合与验收复用)核对最终候选。回滚只还原本切片代码，
不删除历史事实、证据或数据卷。
ARCHITECTURE_MAPPING 只记录长期架构决策、真实结构债务及已授权目标；临时跨模块修复、
分工与进度留在现有对话，不追加到架构文档。结果在对话/既有证据中报告，完成后不保留
逐轮任务副本或新建平行治理规则库。

### 完整验证

```powershell
pwsh -NoProfile -File ./scripts/run_quality_in_docker.ps1 -Stage Full
```

各平台均用 PowerShell 7 运行同一入口。该门构建 backend（Python 3.14.x / Debian Bookworm）、
frontend（Node 24 LTS + Chromium）和代理质量镜像，执行下列检查。

- 目录合规、canonical-surface、Provider 权威、增量架构依赖门（`arch_import_scan.py --check`）、
  模型支持文档生成一致性（`generate_model_support_docs.py --check`）、ruff、mypy；
- backend 单测；
- PostgreSQL `alembic upgrade head` / `alembic check` 与集成测试；
- OpenAPI 导出与 generated client 检查；
- 前端 format / lint / typecheck / Vitest / 生产构建 / 生产路由注册检查 / Playwright E2E；
- 实际 Nginx 配置认证边界（独立 synthetic upstream/第二 TCP 客户端），验证限流、
  429/Retry-After、伪造 IP 头、跨客户端隔离与窗口恢复；业务认证另由 API 单测覆盖；
- LiteLLM 集成（固定 digest 官方 Proxy + 独立数据库、内核 namespace ACL、计数 Mock
  上游；覆盖重试覆盖、同名创建竞争、凭据覆盖、重定向及 metadata 拒绝，无外部 Provider 调用）。

Full 用 `--pull missing` 启动 PostgreSQL、Redis、MinIO。三者就绪后，`image_pull` 只对
`auth-gateway-quality`、`litellm-quality`、`litellm-db-quality` 执行一次 `compose pull --policy missing`，
按当前输入的 Compose 配置补齐缺失镜像，不强制刷新已有镜像，也不连带拉取自建服务。
随后构建并校验代理镜像，再开始后端测试。此后的 Compose `run` 和 `up` 均使用 `--pull never`。
媒体资源、认证网关和 LiteLLM 检查完成后，先回收本次质量项目的资源。每个浏览器组再由同一冻结镜像
在独立空 Compose 项目运行；前端组接收已导出 OpenAPI 和可写的 Playwright 结果目录，机构组接收其
独立服务栈。每次尝试都核对资源归属并独立回收。
浏览器环境失败后的原有一次重试先等待 60 秒，再复核调用工作树、冻结镜像身份和可用内存。
预拉或镜像核验失败时停止，产品检查保留为 `not_run`，只回收本次已接管的资源。摘要分别记录
失败阶段与回收结果。主项目回收失败时脚本保留首次结果，避免重复执行 `down` 覆盖失败记录。

运行 `pwsh -NoProfile -File ./backend/tests/unit/test_quality_output_lifecycle.ps1` 可用模拟 Docker
验证空缓存、缓存命中、预拉失败、候选镜像身份及清理归属。该检查不访问镜像仓库或启动服务。
实际镜像可用性及冷启动仍须在真实运行器验证，无需清除共享缓存来运行这组隔离测试。

`scripts/check_litellm_runtime_contract.py` 对同一 synthetic quality stack 自动演练 Proxy
DB 备份/恢复与 guard/Proxy namespace 重建，保留同一部署 ID、SALT 和上游请求计数证据。
它只允许专属 quality 服务和合成管理 Key，所有数据库/Provider 请求仍在容器内执行；
宿主 Python 仅用标准库编排 Docker，不提供应用测试依赖。运行中使用新的 `tmp/` 目录；
成功默认删除本次备份与输出，只打印摘要，失败保留诊断。正式留档显式传 `--keep-artifacts`。

LiteLLM 集成进程共享受限网络命名空间，使用镜像构建阶段已安装的锁定依赖与本地包。
运行命令直接调用 `/workspace/backend/.venv/bin/pytest`，不在运行时解析或同步依赖，
避免源码时间戳触发隔离构建并请求 PyPI；
依赖或源码变化应重建质量镜像，不能通过放宽出网 ACL 修复依赖准备问题。

质量门的 `minio-quality` 使用固定 digest 的 GHCR 副本，其 manifest、配置及各层与已验收的
固定版 MinIO 的 linux/amd64 内容完全相同；不切换版本，也不在拉取失败时静默回退。
该副本只包含 linux/amd64；质量门主机须能够运行该平台的容器，不据此宣称其他架构资源验收通过。
生产与发布制品仍保留原上游多架构镜像引用。

本地完整质量门与 GitHub Full Gate 共用 `docker-compose.quality.yml`，不维护第二套
测试实现；本地、CI、Release 的完整编排统一调用 `scripts/run_quality_in_docker.ps1 -Stage Full`。
CI/Release 另保留 `always()` 回收以覆盖取消场景；仅当入口通过资源归属预检并输出
`cleanup_owned=true` 时执行，预检拒绝的旧资源不回收。不复制质量步骤。
当前 dev 处于快速开发模式，PR CI 只监听 `main`（见 RELEASE.md）；
所有指向 `main` 的 PR（包括 docs-only）及手动 dispatch 仍执行完整质量和安全门。
当前没有独立 Backend Fast / Frontend Fast 或汇总 Required Check 作业；定向容器模式
是本地反馈入口。恢复 dev PR CI 须另行决定并同步 workflow、测试、RELEASE 与 Ruleset，
不把历史方案中的路径分层视为已实现或自动生效。main 的必需检查名称只在 RELEASE 维护。

单元测试的共享 SQLite client 夹具只证明功能路径。迁移、真实并发以及依赖持久数据的归属与拒绝行为
须由 `tests/integration` 在隔离 PostgreSQL 中核对。现行用户隔离由真实 HTTP/服务入口的
应用授权实现，不以 `SET ROLE` 或数据库 RLS 代替跨 Owner/Workspace/Project 负例。
Worker 注入 typed error 或 claim 只隔离编排行为，不代替真实 PostgreSQL 的领取与恢复验证。

当前前端 dev 工具链的 critical/high 已通过 vitest 5 / vite 补丁升级以及 `ws`、
`cross-spawn` 的兼容版本更新消除；剩余 moderate 项来自 typescript-eslint / minimatch
工具链，不进入生产 bundle。依赖审计结果只对当次 lockfile 有效，任何依赖变化都必须
重新核对，不能把一次审计当作长期结论。

常规 merge 到 `dev` 后不再原样重复 PR 全量质量门；发布候选和
`dev -> main` 仍执行完整验证。周度完整安全扫描由
`.github/workflows/security.yml` 独立执行。

质量 Dockerfile 先安装 lockfile 对应依赖，再复制完整源码，使本地/self-hosted
以及具有可复用构建缓存的环境不会因普通源码或文档变化无意义重新安装全部依赖。
受限网络下构建前端镜像可传 `NPM_REGISTRY` 构建参数指向内网/区域镜像；默认仍是公共
`registry.npmjs.org`，因此提交的 lockfile 保持可移植。

运行时基线为 Node 24.x、Python 3.14.x；Docker 标签允许系列内维护更新，
不是不可变的补丁版本 / digest 锁定。Dependabot 的常规版本更新先进入 `dev`，
Node 跨主版本、Python 跨次版本升级由独立任务评估。安全更新仍依 GitHub
默认分支机制处理；本地版本选择文件位于 `frontend/.nvmrc` 和
`backend/.python-version`。

完整脚本默认分配独立的 `df-quality-<随机标识>` Compose 项目与合同输出目录；
CI/Release 用 run ID 和 attempt 绑定项目。显式设置 `COMPOSE_PROJECT_NAME` 时必须
使用 `df-quality-` 前缀；项目已有容器（含停止状态）、网络或卷时拒绝运行，输出目录非空
也拒绝覆盖。结束时只回收本次创建的资源，不再在启动时清空旧质量栈。可通过
`QUALITY_CONTRACT_DIR` 指定本任务的空输出目录。

Full 通过 `--iidfile` 捕获后端、前端、代理的不可变镜像 ID，逐一核对本地 ID 和 OCI revision
与本次构建和指定候选（默认调用方 HEAD）一致。Compose 分别通过 `QUALITY_BACKEND_IMAGE`、
`QUALITY_FRONTEND_IMAGE`、`QUALITY_PROXY_IMAGE` 使用已核验的 ID。三个 `dramaforge-<组件>-quality:local`
共享标签供后续构建复用。为防并发构建改指共享标签后本次镜像失去引用，每次运行另生成随机专属标签，
与可复用的项目名分开。只登记构建成功且取得有效 ID 的标签。结束时再次核对 ID，只尝试删除仍归本次的
专属标签，无法确认归属时保留。删标签失败只警告，不改变门的结果。不同运行仍须使用独立项目和输出目录。

Playwright 结果写入该目录的 `playwright-results/`。普通 Full 在全部检查及容器回收成功后，
清理本次独占且位于仓库 `tmp/` 内的临时输出，保留 `summary.json` 和归属标记。发生浏览器环境重试时，
即使最终通过也保留该次浏览器结果及首次失败日志和错误上下文。禁止删除共享标签、清除其他任务的镜像或全局 prune。
失败、中断和容器回收失败保留输出与镜像。已有非空目录仍拒绝覆盖；外部路径不自动删除，
目录归属变化或内部链接使清理失败并保留材料。正式候选需要保留成功输出时显式传
`-Stage Full -KeepArtifacts`；Release workflow 使用此开关。

核验指定候选时，执行 `./scripts/run_quality_in_docker.ps1 -Stage Full -Candidate (git rev-parse HEAD)`，
也可直接传另一个完整提交 SHA。此时构建和 Compose 挂载只使用该提交的 Git 归档。所有 Full 均核对实际镜像的
OCI revision、机构内网、低权数据库角色和本次资源回收。启动前 `git status --porcelain` 必须为空，
否则不调用 Docker、不创建输出目录。`summary.json` 记录调用工作树起止的 HEAD 和 clean 状态，单列归档候选，
并记录实际镜像、各阶段退出及最终清理结果。本次运行中调用方 HEAD 或 clean 状态发生变化时判为失败。
需保留测试产物时加 `-KeepArtifacts`。
CI/Release 在运行失败或发生浏览器环境重试时上传已有浏览器结果和摘要，证据在远端保留 7 天
（workflow `retention-days: 7`）。正式发布制品按发布流程另行管理。
本地失败原件及显式保留的候选输出按上述生命周期收尾，不自动回收其他任务目录。
普通 docs-only 改动不因新增验收文字就运行完整门。

## 本地离线安装验证

`scripts/verify_offline_install.ps1` 可在独立目录和 Compose project 中构建、打包并实际
运行 `install.ps1 -Offline`。例如使用 `-Port 8096 -WorkDir .\tmp\offline-install-check`。
它拒绝覆盖已有验证目录、容器或卷；只允许仓库 tmp 内的独立输出目录。结束时回收本次
安装栈；成功默认删除安装包、转储和输出，失败保留诊断。正式留档显式传 `-KeepArtifacts`。
验证前须提交运行与打包目录中的构建输入；文档和外层验证脚本修改不强制制造产品提交。
`-SkipBuild` 只复用来源 SHA 与版本标签均匹配的本地候选镜像。包内包含完整的 LiteLLM
配置、网络策略与 bootstrap 文件，初始化任务须退出 0，常驻服务须全部健康。
这是本地候选安装验证，不代替版本化 Release、其实际制品的 online/offline 干净安装或
Owner 发布门禁；不会运行真实 Provider 生成。

## 运行健康检查与真实验收驱动的区别

`/health`、`/gateway-health` 和容器状态用于核对运行状态与来源。机构版生产与成片验证使用
[真实隔离旅程及目标机验收](implementation/TEST_EVIDENCE.md)中的 T15、T16。

[prove_formal_live_chain.py](../scripts/prove_formal_live_chain.py) 用于单镜头诊断，默认地址为
`http://127.0.0.1:8080`。注册、创建项目和导入会写入目标实例。执行前显式指定已安排的
隔离实例。测试授权不包含停用、重置或写入现用工作台及历史实例。`--real` 须核对下述授权。

## 真实 Provider 证据（付费边界）

真实 Provider 验收先按[调用授权](MODEL_PROVIDER.md#调用授权)逐项核对当前任务的 Owner 授权，
再按以下要求留证。

- 优先运行协议明确支持且不计费的认证/目录检查。无此接口时不能伪造通过，生成探测保持禁用。
- 记录 exact source commit 与脱敏 ProviderOperation 证据；
- `unknown_submission` 不盲目重试；
- 证据写入 `tmp/p0-evidence/<source-commit>/`（gitignored，不入库）；
- 不提交从 dirty worktree 生成的正式证据。

## 主链回归与机构版验收

主链的行为断言与资源基准见 [ARCHITECTURE_MAPPING.md §6](ARCHITECTURE_MAPPING.md#creation-improvement-contract)，
机构版首发验收见[机构版矩阵](implementation/TEST_EVIDENCE.md)和 [V1 发布条件](V1_STATUS.md)。

| 层级 | 覆盖内容 | 通过能说明什么 |
|---|---|---|
| 文档检查 | `git diff --check`；核对相对链接、显式锚点、需求编号、范围和目标状态一致性 | 文档可读取且无已发现合同冲突；不证明实现 |
| 离线行为回归 | mock 协议、compiler/wire、API/权限/幂等、前端状态与 DOM/网络断言 | 可重复的用户行为与拒绝路径，不证明真实账号可用 |
| 数据与恢复集成 | PostgreSQL 前向迁移、应用授权、冻结历史、Outbox/租约/重启与未知提交 | 身份、隔离、单次提交及恢复正确；不能以 SQLite 替代 |
| 容器完整门 | 现有权威质量脚本及 CI required checks | 当前候选满足代码、契约、构建和集成门；不证明作品可接受 |
| 体验与资源 | AC-10/11/14/17 固定视口、媒体 fixture、时间精度、RSS/并发/查询测量 | 在声明硬件与负载上达标；不推广成任意设备性能保证 |
| 真实作品与评审 | T16 三类作品、精确模型/模式、逐操作授权、人工评审及局部修改 | 该候选与相应模型组合的实际作品交付和修改结果 |

开发切片按本页风险表执行受影响回归；Provider/API/Worker 等路径名或前后端联合修改
本身不触发本地 Full。main PR、手动 Full 和发布仍执行既定完整门。离线测试与 CI 门不得真实调用外部模型；mock 只覆盖协议与
状态，不能编造“官方质量认证”。动态分镜、同源请求预览和资源基准缺少的驱动随实现补齐，
当前不提供不存在的命令。性能证据必须注明缓存、采样数量、并发、容器限制与排除项。

`workbench-resource.spec.ts` 在 1/30/100 镜头固定负载下记录首屏、请求、堆内存与缓存切换。
它由独立 `chromium-resource` Playwright 项目执行，普通 `chromium` 项目排除同一文件；
完整门仍覆盖全部场景，只隔离功能套件留下的浏览器进程状态，不修改浏览器版本、视口、
1→30→100 顺序、200ms 阈值或重试策略。单独验证可用现有 `test:e2e` 命令追加
`--project=chromium-resource`，不能以独立复测通过覆盖原始失败记录。
时间条有溢出时另验证真实横向滚轮可移动，并采样 30 次两端滚动到下一动画帧的耗时、
目标位置与实际位置；无溢出的单镜头记为不适用。滚动不得改变当前镜头，采样结果用于
建立该环境的基线，不冒称输入到屏幕呈现的完整延迟或真实后端性能。

日常开发按本页风险表核对受影响的判据，在对话中记录结果及必要证据位置。机构版正式验收按其矩阵逐项核对。技术错误、交互阻断和作品判断分开：
FFmpeg 解码成功不证明叙事成立，人工喜欢画面不放行重复扣费或身份错误。作品评审缺少
预算、真实素材或 Owner 判断时保留未验收状态；不通过改写初始创作目标获得通过。

评价改动前先固定用户要办成的事、不得改变的对象和样本范围。在原有测试中加入能让数字变好、
实际结果不变的反例，保留失败、缺证和正常对照。每月首次复评或相同口径连续三次改善时，
用未参与调优的同类任务核对独立结果。例如把[导演报告](DIRECTOR_RUNTIME.md#runtime-monitoring)
与实际待采纳版本、用户修正和下载成片对照，按作品类型列出样本数、误判与未核实数。
若指标改善但结果退步，暂停用该指标判断改进，先复查反例和分母。缺少可比样本时保留未知。

证据写入任务自己的 gitignored `tmp/`，最终候选证据再按既有发布路径管理。在有效保留期内保留原截图，
使用 DOM、可访问性、网络/console、尺寸/hash和断言为主；图像读取遵守根 AGENTS.md。
不要在证据中输出 Key、Authorization、签名 URL、base64 或完整私有创作快照。

## 故障排查

- API health：http://127.0.0.1:8080/health；网关：/gateway-health；
- 用 `docker compose ps` / `docker compose logs` 检查内部服务；
- 质量镜像构建失败时先修复 Docker Hub / Debian / npm 网络访问；
  不得用宿主机安装的依赖替代并把门报绿。

文档整理只运行链接/锚点、目录、生成文档一致性与差异检查，不因此启动完整服务。
若网络故障期间在已有质量容器内安装当前锁文件并运行回归，必须明确记录源码、依赖、
执行范围与未完成的新镜像构建；这种分项结果不等同于 exact candidate 的正式完整门。

## 备份与恢复

```text
python scripts/maintenance_cold_backup.py --project <project> --compose-file <compose-file> \
  --repository <local-dir> --staging-parent <local-staging-dir> --password-file <local-secret> --report <new-receipt>
docker compose --profile maintenance run --rm maintenance restore-verify \
  --repository <mounted-repository> --snapshot <full-id> --password-file <mounted-secret> \
  --receipt <mounted-receipt> --target-config <mounted-config> --staging <new-directory>
```

### 生产路由与 API 契约复现

- `npm run --prefix frontend routes:check` 用项目 Vite production transforms 编译真实
  router，并在 Chromium 读取 `routesByPath`；必须保留核心业务路由且不得注册
  `/design-preview`。它不以 UI 隐藏或开发服务器的 404 作为生产证据。
- 完整门先从当前后端导出 OpenAPI，再运行 `api:check`，重生成并逐字节比较
  `frontend/src/shared/api/generated.ts`；`api:authority` 同时拒绝 API client 中同名或异名手写的
  API schema。检查不会改写提交中的 generated.ts。

未发布开发实例统一使用 `dramaforge-dev` Compose 项目和当前源码构建镜像；
镜像、API、Workers 与 `DRAMAFORGE_SOURCE_COMMIT` 必须对应同一提交，不挂载其它 worktree
充当新实例。旧项目数据卷不能自动合并或启动旧任务；需要恢复时单独保管，已明确弃用的
环境按上述历史批次清理，不默认永久保管。

## 机构版验证合同

验收条件见 [PHASE_GATES](implementation/PHASE_GATES.md)，具体候选与运行结果见
[EXECUTION_STATUS](implementation/EXECUTION_STATUS.md) 和 [TEST_EVIDENCE](implementation/TEST_EVIDENCE.md)。
分别记录原型交互、单测、真实 PG、完整容器门、真实作品与目标机验收。

### 已核对的执行入口

执行入口来自 `frontend/package.json`、`backend/pyproject.toml`、两个 `Dockerfile.quality`、`docker-compose.quality.yml`、
`scripts/run_quality_in_docker.ps1` 和当前 CI 定义。脚本支持 `Full`、`BackendTests`、`FrontendTests` 和 `DirectorSmoke`。
`BackendTests` 与 `FrontendTests` 构建当前源码镜像，以固定镜像 ID 和 `network none` 运行。PG 验收使用隔离 Compose 栈。

```powershell
# 范围内后端单测；这里列出的是当前真实存在的回归文件。
.\scripts\run_quality_in_docker.ps1 -Stage BackendTests -TestArgs @('tests/unit/test_project_files.py', 'tests/unit/test_source_parser.py', '-q')
# 前端逻辑/交互单测；不等于浏览器或真实API验收。
.\scripts\run_quality_in_docker.ps1 -Stage FrontendTests
# 同一候选完整门，不允许TestArgs过滤。
.\scripts\run_quality_in_docker.ps1 -Stage Full
```

集成/媒体/浏览器回归沿Full的同一quality Compose网络和现有编排：backend-quality在真实PG上upgrade/check与integration，
frontend-quality从该后端导出OpenAPI检查生成类型并执行真实生产build/routes/Playwright；media-resource-quality等服务
承载FFmpeg/媒体及隔离网络合同。目标新测试放入对应现有发现目录，不能另建一个弱化的“机构版Full”。
普通切片若只需一次PG反馈，可由协调者在自己已确认拥有的隔离quality栈复用同一backend质量镜像/环境执行精确pytest文件；
必须记录该真实Compose project和镜像ID，不能用BackendTests的network none冒充PG，不能临时连宿主/业务实例。
未创建隔离栈时不写一个假定存在项目名的命令；触发完整门时执行同一候选的无过滤 Full。

backend Dockerfile当前Full包含ruff/mypy/unit、alembic upgrade head/check、带--fail-on-skip的integration，
另由quality编排执行Proxy/媒体/网关合同；源码中对某些Proxy测试的ignore对应后续专用服务，不是可随意增加跳过项。
前端build已经包含typecheck，除定位失败无需额外重复；generated.ts由后端真实OpenAPI生成，不手写DTO或改期望适配缺陷。
CI 调用同一 `-Stage Full`。远端运行与生效规则以实际远端结果为准。

### 测试数据与证据级别

- unit：纯领域输入、Fake/MockTransport和真实受理/编译代码，断言业务结果、错误与副作用计数，避免只匹配源代码字符串。
- PG：独立临时库，验证真实 Alembic、触发器、复合 FK、应用授权与恢复。区分建库/种子连接与
  实际受测入口的认证用户和作用域；不可用直接数据库查询绕过应用授权而当成隔离通过。
- processor/media：固定合成PDF/DOCX/TXT/扫描图/音视频/CSV/XLSX，实际运行锁定处理器/FFmpeg并核验定位/hash/时长，
  不能把stub OCR/ASR返回字符串称全格式通过。离线模型/二进制缺失是未通过，正式门不可skip。
- 浏览器：固定 API fixture 验证交互边界。连接真实隔离 API、PG、对象存储和 Workers 的机构旅程验证产品项目工作台流程与持久行为，
  两种证据分别命名，不能用professional-mocks代替真实受理/持久恢复。
- 上游：默认所有quality新调用都去受限计数Mock服务，拒绝路径断言0，未知提交断言Create累计仍1；
  真实Provider与真实机构资料均有独立Owner授权及明确操作上限，没有授权不执行，也不以mock填通过。
- 目标机：Windows/WSL2现有Docker方式、浏览器、服务重启、restic/多库恢复与真实保护集另测，
  Linux CI及原型localhost服务不能代替此层。媒体可解码与文化/叙事/视觉质量评审分别给结论。

固定fixture包含两个用户、同用户两个Workspace、至少三个项目、连续剧两集、重复/更新/解除关联资料、
来源许可撤销、同名不同身份人物、共享资产固定版本、已保存草稿、known remote和unknown_submission。
过程记录预期输出、模型请求计数、持久ID/版本及安全事件；不把真实原件/Key/base64装进测试报告。
故障注入以确定屏障控制发送前/准入后/远端受理后/落库前/Outbox发送前后；不靠随机sleep假装覆盖竞态。
恢复测试不得通过删失败任务、改status、清unknown标记或重建幂等键获得绿色结果。

### 最终候选与禁止降级

局部反馈可以针对未提交工作区，但记录dirty与实际镜像ID；不能伪称等于干净HEAD。
最终可审计证据沿现有evidence_context校验：起止SHA相同且clean，容器由该候选及锁定依赖构建。
既有dirty需先审查整合，不reset/覆盖；若尚未形成干净候选就明确最终证据未成立，不签收最终交付。
通过后的检查在相关源码、依赖、环境变化或存在未决问题时重跑。付费测试沿当前任务的明确授权执行。
任一必须的权限/迁移/恢复/三作品/部署/Full项缺失都保留未完成，不通过删用例或降低断言换PASS。

### 完整门中的机构浏览器旅程

`frontend/tests/institution/` 使用 `playwright.institution.config.ts`，复用现有浏览器启动设置和由 `DRAMAFORGE_E2E_API_URL` 配置的 Vite 代理。
该套件从独立目录测试真实 API、PG 和 Worker，普通 `director-agent`、`editing-deliverables` 等 Mock 用例继续验证隔离交互。
通过现有 npm 脚本传入 `--config playwright.institution.config.ts`。配置只接受隔离 API 地址，业务测试保留真实受理与持久化验证，所有必需用例均运行。

新增或修改机构 spec，在集成候选前必须先用干净工作树冒烟该 spec。将 `QUALITY_BACKEND_IMAGE`、`QUALITY_FRONTEND_IMAGE` 和 `QUALITY_PROXY_IMAGE` 设为由当前 HEAD 构建的不可变镜像 ID（构建时加 `--label org.opencontainers.image.revision=<HEAD>`），再执行 `./scripts/run_institution_checks.ps1 -Spec frontend/tests/institution/complete-film.spec.ts`。此定向结果不替代 Full。
冒烟成功后清理本次截图与 trace，保留已校验的媒体、日志和摘要。失败尝试仅保留现有的 `error-context.md`、
诊断日志及必要的运行摘要和归属标记。
摘要中的机构阶段检查项（内网、数据库角色）与 `cleanup_exit` 取最近一次实际执行了该项的尝试：重试比
上一次停得更早时，此前已通过的阶段不改记为 `not_run`；从未执行仍为 `not_run`，环境阻断的尝试中未通过的
阶段记为 `inconclusive`。Full 的机构浏览器组使用同一规则。

原 `docker-compose.quality.yml` 和 Full 协调脚本使用候选对应的隔离 fixture 服务：
institution-api-quality、institution-dispatcher-quality、institution-worker-default/director/heavy-quality、
institution-upstream-quality、institution-browser-quality。它们复用业务镜像/入口，不是新产品Runtime，
在验收专用 `df-quality-*` 项目运行，与 PostgreSQL、Redis、MinIO 及计数 Mock 服务组成内部网络。
所有业务URL/密钥/数据库/桶均显式合成配置，不继承本地.env中的真实Provider信息，不挂载Docker socket。
真实业务测试进程只连internal网络，模型流量仅准入计数Mock，不能走互联网fallback。
新测试库/桶与其他quality测试隔离，Redis使用独立DB14；institution-bootstrap-quality只接受固定合成目标、拒绝已有同名库，
在固定应用数据库身份下执行迁移；checkpoint 使用该库内独立 schema 与应用范围检查。
这不是数据库 RLS 证明。清理由 Full 现有资源所有权检查负责，不能用于现有实例。

Full 在同一次运行中启动这组服务、核对就绪、执行机构浏览器套件并收集退出码。任一必需阶段最终未通过，
本次 Full 不通过。
浏览器组启动前须有至少 2048 MiB 可用内存。Windows 读取宿主 `AvailableMBytes`，Linux 读取 `MemAvailable`。
机构阶段在依赖健康及低权角色检查后再次读数。低于阈值或读数失败时不启动浏览器。
确认的 `ENOMEM`、容器 `OOMKilled` 或截断的 Playwright trace 记录为 `environment_oom`，同一候选与镜像至多补跑一次该组。
即使浏览器退出 0，也须核对这些证据。诊断读取失败时记录 `diagnostics_failed`，不据此推断 OOM。
机构补跑使用新的 Compose 项目和夹具数据库。摘要逐次记录可用内存、容器状态、失败原因和清理结果，保留首次日志和错误上下文。
两次均无法完成环境验证时记录 `environment_blocked` 并退出 75。没有环境证据的产品失败直接返回，已通过的前置 Full 阶段不重跑。
机构套件覆盖注册、项目内容、合成文件处理与读回、浏览器刷新持久性、跨用户隔离、项目意图、知识和图文引用。
作品旅程与受控生成通过各自的用例和运行证据验收。该套件使用合成资料和计数 Mock 上游。部署后 Nginx、正式镜像和目标机检查分别留证。
隔离测试中的 Worker 就绪使用队列心跳。
