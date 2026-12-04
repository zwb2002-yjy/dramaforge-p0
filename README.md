# DramaForge

DramaForge 是地方文化研究机构的 AI 导演工作台。工作人员可整理资料和文化依据、与项目导演讨论故事、
确认素材与分镜，再审片、剪辑并导出作品。左侧导航项目、资料和素材，中央查看与编辑当前作品，
右侧导演对话保留项目上下文。制作记录可回查所用模型、输入与产物来源。

**机构首版已提供独立验收工作台，尚未正式发布。** 交付范围包括动画宣传片、单集漫剧和多集连续漫剧，
成片包含 MP4 和 SRT。已验收的源码提交、Windows 试用与恢复回执见[执行状态](docs/implementation/EXECUTION_STATUS.md)，
发布条件见 [V1_STATUS.md](docs/V1_STATUS.md)。

## 创作工作流

```text
创建项目 → 整理资料与研究依据 → 确认故事 / 剧本 → 角色与素材 → 场景 / 分镜 → 制作与审片 → 剪辑 → MP4 + SRT
```

当前工作台围绕以下工作区组织：

| 工作区 | 当前能力 |
|---|---|
| 我的项目 / 项目概览 | 选择作品类型，保存创作方向，查看当前作品的制作状态 |
| 资料 / 研究 | 上传项目原件，查看解析片段与出处，修订研究结论并保留引用依据 |
| 文化知识库 / 公共资产 | 检索已发布知识，按用途固定版本到项目；引用已发布并有当前许可的公共素材 |
| 故事剧本 | 剧本导入与编辑，组织 Episode / Scene / Shot |
| 角色与素材 | 资产版本、参考素材与显式身份绑定 |
| 分镜制作 | 中央画布、镜头条、唯一检查器与候选托盘；保护未保存草稿，保存后预检并确认生成 |
| 审片确认 | 候选就地审查与集中审片、人工审核、证据批注、局部修复与独立正式产物选择 |
| 剪辑成片 | 时间线编辑与保存、配音及字幕、导出绑定时间线版本的 Final Film |

视频输入包括文生视频、正式首帧、尾帧、首尾帧和已保存参考素材；可用方式由具体
模型合同与输入条件决定。候选预览、人工审核通过和「设为正式」是独立操作。
导演建议先应用到草稿，保存后才建立正式设计；Apply / Save / Formal / Export
分别由用户明确触发。

全片总览按镜头的正式产物、待审候选、运行与阻断状态组织制作；镜头检查器根据
已保存事实和草稿显示下一步操作。模型配置可从场景内打开，关闭后重新读取资格，
保留镜头草稿。后台事实刷新不覆盖未保存内容，版本冲突需要显式处理；
提交结果未知时显示待核对，不将其当作可直接重试的失败。

### 首次试用

以下操作使用本地文件和手工录入，无需配置模型账号。

1. 在「我的项目」创建一个单集漫剧，填写项目名和创作方向。进入「项目概览」，确认作品类型和方向，刷新后再查看。
2. 在项目导航打开「资料」，上传一份可用于试用的 TXT。处理完成后打开其中一个片段，核对文本、原件版本和段落出处。
3. 打开「内容」中的「手工编辑或导入」，录入自己的剧本，或使用仓库里的[单集分镜剧本样例](fixtures/scripts/episode_script.md)，再创建提案。预览场景和镜头，明确采用后刷新，核对已保存的内容。

项目中已有获准使用的素材时，可继续在「交付」选定素材、设置裁切与字幕并保存时间线。导出预览会列出已复用的素材和需要逐项确认的处理。各工作区的完整业务规则见[创作流程](docs/CREATION_FLOW.md)。

### 验收项目导演

为工作空间配置支持工具调用的文本连接后，在「分镜制作」选中一个已有镜头，打开右侧项目导演。下面三步可检查同一会话能否读取项目事实、提出修改、再读回结果。

1. 用项目中实际的素材名提问，例如「请核对当前镜头和灯笼观察记录，先告诉我读到了什么」。对照镜头和素材卡检查回答。
2. 接着说「沿用刚才的观察，为这一镜拟一条图片提示词，留给我确认」。查看提案针对的镜头和修改内容；此时镜头仍应显示原值。明确采用后再查看保存的提示词。
3. 刷新工作台，在同一会话问「现在这一镜保存的是什么？」。回答应对应刚采用的内容，其他镜头保持各自的设定。导演工具与采用权限见[导演运行合同](docs/DIRECTOR_RUNTIME.md)。

## 模型与供应商配置

DramaForge 使用自带密钥（BYOK）。在「模型设置」中管理工作空间连接，配置所需的
文本、图片与视频模型。媒体连接支持供应商预设与自定义服务；文本连接通过内部
LiteLLM Proxy 登记上游配置。具体可执行能力由版本化模型合同、连接身份和输入条件决定。

- 媒体连接独立保存地址与凭证；文本连接保留受管引用。启用模型只切换对应用途，
  同名模型保留各自连接身份。
- 自定义模型必须匹配受支持的调用合同；目录中出现某个 ID 不等于支持任意生成方式。
- 新文本生产仅使用当前工作空间的内部 LiteLLM Proxy 受管版本引用；上游地址和密钥
  由 Proxy 管理，旧直连配置与静态别名不自动成为新的执行目标。
- 默认 Compose 包含内部 LiteLLM；文本上游需要按部署文档配置网络放行。
  代理登记成功仅代表配置核验通过，不代表上游认证或真实生成成功。
- 生成前预览并确认执行计划，模型、参数与参考素材身份随执行冻结；执行时不静默换模型。
- 批量补齐在确认前列出生成、跳过和需处理的镜头，并绑定本次预览与操作数上限。

Provider 费用由供应商账户结算，DramaForge 不维护金额预算、余额或 credits。
新的付费生成与修复需要明确授权；已提交任务的查询、下载和恢复复用原执行身份，
提交结果未知时不盲目重试。模型目录与连接检查不证明作品质量。
详细支持范围见 [MODEL_PROVIDER.md](docs/MODEL_PROVIDER.md)。

## 从源码快速开始

准备 Git、Docker Compose v2（Windows/macOS 使用 Docker Desktop）和 Python 3。
Python 只用于首次运行标准库环境初始化脚本，无需安装后端依赖；应用运行在容器中。
下面的命令取得远端 `dev` 的当前版本。复现已验收的内部候选时，请核对[执行状态](docs/implementation/EXECUTION_STATUS.md)记录的提交或使用该提交的完整离线包。

```text
git clone --branch dev https://github.com/zwb2002-yjy/dramaforge-p0.git
cd dramaforge-p0
python scripts/init_env.py
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

初始化脚本生成独立密钥和 `.env`，自动记录当前 Git 提交，并拒绝覆盖已有 `.env`。
默认 Compose 项目名为 `dramaforge-dev`，仅网关发布宿主端口 `127.0.0.1:8080`。
首次打开 [本地工作台](http://localhost:8080) 创建 Owner 账户，即可按上面的「首次试用」进入项目。
首次 Owner 初始化后，默认关闭公开注册。

```text
curl http://localhost:8080/gateway-health
curl http://localhost:8080/health
docker compose ps
```

健康检查只证明网关/API 与数据库就绪。更新源码后保留原 `.env` 与数据卷，
将 `DRAMAFORGE_SOURCE_COMMIT` 更新为 `git rev-parse HEAD` 的结果再重建；镜像、API、
Workers 必须对应同一提交。旧实例数据卷不自动合并或启动旧任务；仍需恢复时单独保管，
已明确弃用的材料按 [DEVELOPMENT](docs/DEVELOPMENT.md) 的生命周期及授权范围清理。
公网入口、HTTPS 和备份恢复见 [DEPLOYMENT.md](docs/DEPLOYMENT.md)。

### 版本化安装包

正式 Release 完成后，安装应使用同一 GitHub Release 的完整制品。Windows 运行
`.\install.ps1`，Linux/macOS 运行 `chmod +x install.sh` 后执行 `./install.sh`。
完整离线包分别使用 `.\install.ps1 -Offline` 或 `./install.sh --offline`。

安装包宿主机只需要 Docker Compose v2，无需 Python、Node.js 或编译器。
离线安装表示安装过程不访问镜像仓库；云 Provider 创作仍需网络和自带密钥。
收到内部候选离线包时，保留同包的 `images.tar.gz`、`BUNDLE_SHA256SUMS`、发行清单和安装脚本，按上述离线入口新装。安装与现用实例升级的步骤见 [DEPLOYMENT.md](docs/DEPLOYMENT.md)。

## 架构与技术栈

Director Runtime 使用 LangGraph 负责提案与编排；Production Runtime 负责真实生产。
媒体统一经过冻结执行计划 → ProductionGraph / NodeRun → ProviderOperation → Artifact，
剪辑通过 EditSession 使用正式产物，导出绑定时间线版本。

| 层 | 技术 |
|---|---|
| 前端 | React 18、TypeScript、Vite、TanStack Router / Query、Ant Design 6；统一 Token 与产品语义组件 |
| API 与领域服务 | FastAPI、Pydantic、SQLAlchemy、Alembic |
| 导演与异步执行 | LangGraph、PostgreSQL checkpoint、Arq / Redis、dispatcher 与分队列 Workers |
| 数据与媒体 | PostgreSQL 15、MinIO、FFmpeg |
| 部署 | Docker Compose、Nginx 网关、独立 LiteLLM Proxy |

前端由 Query 管理服务端事实，组件与路由管理临时交互及选择；各业务域的 API 经统一
传输层访问后端。Ant Design 负责基础控件、键盘与焦点交互，`UiProvider` 统一暗色主题，
`components/ui` 提供共享原语与业务组合。视觉规范见
[前端骨架](frontend/design/README.md)，状态及创作门见
[前端工作台](docs/FRONTEND_WORKBENCH.md)。

```text
backend/    API、领域服务、Workers、迁移与测试
frontend/   工作台、设计系统与前端测试
infra/      LiteLLM、Nginx 等运行配置
scripts/    质量门、发布、验收与维护脚本
fixtures/   自动化测试固定输入
docs/       当前权威文档与技术决策
.github/    CI、Release 与安全工作流
```

## 开发与验证

应用运行时、依赖安装、静态检查、测试和 E2E 统一在 Docker 中执行。
宿主机不创建 Python venv、不安装 Node 依赖，也不直接启动 API 或 Vite。
Git、PowerShell 和容器编排脚本自身的隔离验证可使用宿主原生工具，不替代产品容器测试。

```powershell
# 前端单测（默认运行 Vitest；可用 TestArgs 筛选，不启动外部服务）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_quality_in_docker.ps1 -Stage FrontendTests

# 完整容器质量门
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_quality_in_docker.ps1
```

完整质量门覆盖目录与架构规则、后端静态检查和单测、PostgreSQL 迁移及集成测试、
OpenAPI / 前端 API 合同、format / lint / typecheck / Vitest / 构建 / Playwright，
以及固定 LiteLLM Proxy 与确定性 mock 的集成测试；不调用真实外部模型。
脚本核对归属后只清理其 quality 项目的容器与卷；普通 Full 成功输出默认收尾，失败诊断
和显式保留的候选材料按 DEVELOPMENT 管理。日常修改按实际影响选择验证，不默认运行 Full；
文档改动采用链接与差异等必要检查，发布候选仍须完整验证。
详细命令和验证边界见 [DEVELOPMENT.md](docs/DEVELOPMENT.md)。

日常开发在 `dev` 集成。当前 CI 监听指向 `main` 的 PR 与手动 dispatch，
`dev` 推送本身不代表质量门通过。`main` 通过受保护的 `dev -> main` PR 更新，
仅由 `@zwb2002-yjy` 批准和合并；发布步骤见 [RELEASE.md](docs/RELEASE.md)。

## 文档与贡献

**[docs/CURRENT.md](docs/CURRENT.md) 是所有当前权威文档的唯一入口。**
产品、架构、Runtime、模型、数据、API、前端、开发、部署和发布各有明确归属。
代码、迁移、测试与运行证据建立当前事实；历史方案和执行记录通过 Git 历史追溯。
编码 Agent 先读 [AGENTS.md](AGENTS.md)，再从该入口定位所需文档。
涉及工作台布局、组件复用或前端骨架调整时，使用仓库的
[frontend-skeleton 技能](.claude/skills/frontend-skeleton/SKILL.md)，沿用现有实现与验证边界。

DramaForge 以 [Apache License 2.0](LICENSE) 开源。贡献前请阅读
[贡献指南](CONTRIBUTING.md)、[安全策略](SECURITY.md)、
[社区行为准则](CODE_OF_CONDUCT.md) 与[第三方声明](THIRD_PARTY_NOTICES.md)。
AIOS/AISphere 尚未经过真实部署验证；平台集成以 [部署边界](docs/DEPLOYMENT.md#aiosaisphere-handoff-boundary) 为准。
