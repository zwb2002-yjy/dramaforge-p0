# DramaForge

为地方文化研究机构制作宣传片、单集漫剧和多集连续漫剧的 AI 导演工作台。作品交付包含 MP4 和 SRT。机构版仍在开发，正式发布条件见[发布与签收](docs/RELEASE.md)。

## 从资料到成片

1. 新建项目并选择作品类型。上传史料或导入剧本，核对文本、原件版本和出处。仓库提供[单集剧本样例](fixtures/scripts/episode_script.md)。
2. 与项目导演讨论创作方向，预览并采用剧本和分镜提案。在镜头中保存提示词和参考素材。
3. 设置工作空间的文本、图片或视频连接。核对模型、素材、生成范围与操作数再确认制作。对已有任务可查看进度和恢复回执。
4. 审看候选并选择正式素材，完成剪辑、配音和字幕后保存时间线，导出对应版本的成片。

媒体和文本连接的配置、资格和费用边界见[模型与 Provider](docs/MODEL_PROVIDER.md)。

## 资料与出处

文化知识库存放机构文献和获准共享的素材。项目资料集中展示本项目的原件与研究记录。可以拖入文件，或在文化知识库直接写条目并保存。打开资料可查看原文、标签和使用范围。编辑会保留原版本，导演答复和提案中的出处可以打开到对应片段。

新资料默认允许 AI 引用。选择「仅内部存档」后，工作人员仍能按权限查看，导演和模型停止取用。项目资料中的「允许项目使用外部云端模型」单独控制云端发送。来源许可沿正式场镜、复制、拆分、制作与成片继承。

默认检索使用 PostgreSQL 的中文片段、标题及标签。配置受信的 LiteLLM 嵌入部署后，可在同一 PostgreSQL 实例中使用 pgvector 补充语义召回。配置和网络边界见[模型与 Provider](docs/MODEL_PROVIDER.md)。

## 部署

源码运行需要 Git、Python 3 和 Docker Compose v2。首次安装在新的目录执行，初始化器生成本实例的独立密钥和源码身份。 安装基线 `0001_initial_schema` 只接收空数据库。迁移历史早于这次重构的实例须先保存原卷和密钥，再在独立目标验证数据转换与恢复，完成切换签收。

```text
git clone --branch dev https://github.com/zwb2002-yjy/dramaforge-p0.git
cd dramaforge-p0
python scripts/init_env.py
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

默认网关监听本机 8080。从工作台创建第一个 Owner 账号，之后由机构管理成员。检查网关用 `/gateway-health`，检查 API 和数据库用 `/health`。浏览器和 Nginx 共用一个入口。部署外部 HTTPS 时使用反向代理，并设置实际的 `DRAMAFORGE_PUBLIC_ORIGIN`、`APP_ENV=production` 和 `SESSION_COOKIE_SECURE=true`。

默认 Compose 启动七个服务。PostgreSQL 在同一实例中为工作台和 LiteLLM 创建独立数据库及账号。API 启动前运行迁移与模型目录同步。Worker 在一个 Python 进程中运行任务分发和三个独立队列，各队列保留并发与心跳设置。只有前端网关发布宿主机端口。文本上游通过内部 LiteLLM 接入，部署时按受信网络配置放行。[Proxy 配置](infra/litellm/README.md)

并行试用须使用独立目录、Compose 项目名、网关端口、镜像标签和数据卷。例如在新目录设置 `DRAMAFORGE_PORT=18080` 和独立的 `DRAMAFORGE_BACKEND_IMAGE`、`DRAMAFORGE_FRONTEND_IMAGE`、`DRAMAFORGE_PROXY_IMAGE` 后，以 `docker compose -p dramaforge-trial` 指定试用实例。保管好该实例生成的 .env、加密密钥及备份密码。

### 安装包、备份与恢复

版本化安装包使用同包的应用镜像、清单和安装脚本。在干净目录运行 Windows 的 `.\install.ps1` 或 Linux/macOS 的 `./install.sh`。离线包包含 `images.tar.gz` 和 `BUNDLE_SHA256SUMS`，分别使用 `.\install.ps1 -Offline` 或 `./install.sh --offline`。

升级前在获准的维护窗口运行冷备，绑定准确的项目名和全部 Compose 文件。仓库目录、暂存目录和密码文件分别创建在受控位置。完成回执包含快照 ID 和捕获窗口。

```text
python scripts/maintenance_cold_backup.py --project <project> --compose-file <compose-file> --repository <local-dir> --password-file <secret-file> --staging-parent <staging-dir> --report <new-receipt>
```

在独立空目标运行维护 CLI 的 `restore-verify`，传入同一快照、密码文件与回执，以及目标配置、新暂存目录和报告路径。核对数据库、对象和原任务身份后再批准切换。已有实例使用同版本安装包的升级流程，恢复模式只处理原操作。

## 开发与验证

后端使用 FastAPI、SQLAlchemy、Alembic 和 PostgreSQL。前端使用 React、TypeScript、TanStack Router/Query 和 Ant Design。Redis 承载队列，MinIO 存储媒体。公开 API 由后端导出，前端类型通过 `npm run api:generate` 同步。

仓库质量镜像安装锁定的 Python 和 Node 依赖。使用与 CI 一致的 PowerShell 7（`pwsh`）运行质量脚本。
如果从 `cmd` 启动并需要传递 `-TestArgs`，在 `tmp` 下的临时 `.ps1` 中调用质量脚本并传入数组，
用 `exit $LASTEXITCODE` 返回结果，再让 `cmd` 通过 `pwsh -NoProfile -File` 执行该文件并重定向日志。

```powershell
.\scripts\run_quality_in_docker.ps1 -Stage BackendTests -TestArgs @('tests/unit/test_project_files.py', '-q')
.\scripts\run_quality_in_docker.ps1 -Stage FrontendTests
.\scripts\run_quality_in_docker.ps1 -Stage Full -KeepArtifacts
```

Full 从干净候选运行，覆盖后端静态检查、单测、PostgreSQL 迁移与集成、API 同步、前端构建、Playwright 和隔离的 LiteLLM 验证。质量环境使用测试凭证。证据写入忽略的 tmp 目录，发布证据绑定候选提交。

Full 与机构单项浏览器检查分别在 `summary.json` 的 `product_checks` 和 `environment_probes` 记录产品结果与环境读数。可用内存低于 2048 MiB 时暂缓启动浏览器。一次重试后仍无法验证，返回 `inconclusive`（退出码 75），可独立执行的 Full 产品检查继续。只有所有产品检查完成且通过，Full 才通过发布门。

同一台 Docker 守护进程上不要同时跑两个 Full。质量镜像用固定标签（`dramaforge-backend-quality:local`、`dramaforge-frontend-quality:local`），后启动的一方会把标签重指到自己的构建上；先启动的一方随后按镜像 ID 引用时可能拿到已回收的 ID，Compose 会把它当远程引用去拉，报 `pull access denied` 之类与产品无关的失败。脚本因此为每次运行额外打一个按 Compose 项目唯一的标签，并在三个 `compose up` 阶段传 `--pull never`。并发时各自使用唯一的 `COMPOSE_PROJECT_NAME`（脚本已强制 `df-quality-*` 前缀）。

前端浏览器用例实测：`chromium` 201 例 + `chromium-resource` 3 例，单 worker 下 `chromium` 约 10–16 分钟完成，未触发 1800 秒全局上限，因此当前不需要分片；若将来用时接近上限，按文件分片并保持用例、阈值与断言不变。

开发约定见 [AGENTS](AGENTS.md)，产品和数据边界见[架构](docs/ARCHITECTURE.md)，前端工作台契约见 [frontend-skeleton](.claude/skills/frontend-skeleton/SKILL.md)。DramaForge 使用 [Apache License 2.0](LICENSE)。[贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [第三方声明](THIRD_PARTY_NOTICES.md)
