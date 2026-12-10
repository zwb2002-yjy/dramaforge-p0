# 开发与验证（VERIFICATION AUTHORITY：当前命令与证据）

本文件是"怎么验证、证据放哪、什么算通过"的唯一权威，由 [CURRENT.md](CURRENT.md) 索引。
产品边界与架构约束分别见 [ARCHITECTURE.md](ARCHITECTURE.md) 与各领域文档；本文件只规定验证方式。

## 1. 改动前

1. 确认分支、提交与已有修改：`git status --porcelain`、`git log -1`。
2. 找出受影响的权威文档与最小验证范围，不要为一次改动启动整套产品门。
3. 正式 `Full` 要求**干净工作树**（`git status --porcelain` 为空），从候选提交运行；
   未提交的改动不构成候选。

## 2. 命令（唯一来源：仓库脚本，不用宿主自装依赖替代容器）

```powershell
# 定向后端
.\scripts\run_quality_in_docker.ps1 -Stage BackendTests -TestArgs @('tests/unit/test_project_files.py', '-q')

# 定向前端单测（Vitest）
.\scripts\run_quality_in_docker.ps1 -Stage FrontendTests -- -t "some test name"

# 导演冒烟（后端四组 + 两条浏览器用例）
.\scripts\run_quality_in_docker.ps1 -Stage DirectorSmoke

# 完整门：镜像、Ruff、mypy、后端单测与 golden、迁移、PostgreSQL 集成、
# 前端单测与构建、媒体、网关、LiteLLM、浏览器与机构浏览器
.\scripts\run_quality_in_docker.ps1 -Stage Full
```

`Full` 的资源边界由脚本自己管理：独立的 `df-quality-*` Compose 项目、结束时回收容器/卷/网络、
回执写入 `tmp/quality-contract/<project>/summary.json`。不要手工 `docker compose down` 别的项目。

### 2.1 并发与共享镜像标签

同一个 Docker 守护进程上**不要同时跑两个 `Full`**。质量镜像用的是固定标签
（`dramaforge-backend-quality:local`、`dramaforge-frontend-quality:local`），后启动的一方会把标签
重指到自己的构建上；先启动的一方随后按镜像 ID 引用时，可能拿到已被回收的 ID，Compose 会把它
当成远程引用去拉，于是出现 `pull access denied` 之类与产品无关的失败。

需要并行验证时：

1. 各自使用唯一的 `COMPOSE_PROJECT_NAME`（脚本已强制 `df-quality-*` 前缀）；
2. 构建镜像时用**唯一标签**（例如带上候选 SHA），不要复用 `:local`；
3. 失败回执里先看是不是镜像/内存这类环境原因，再判断产品。

同一台机器上可用内存低于 2048 MiB 时，浏览器与机构阶段会被启动保护拦下并记 `inconclusive`；
这不是用例失败，也不是可以通过。

## 3. 本地复现（诊断用，不是门）

容器门较慢时，可用宿主已安装的依赖做**定向复现**，结论只能作为诊断线索：

- 前端单测：`node node_modules/vitest/vitest.mjs run --maxWorkers=1`
- 浏览器用例：`node node_modules/@playwright/test/cli.js test <spec> --project=chromium`
  （`global-setup.ts` 自带 Vite，端口用 `DRAMAFORGE_E2E_PORT` 避开容器；`page.route` 拦截 API，不需要后端栈）
- 本机缺 Playwright 浏览器时用 `DRAMAFORGE_E2E_EXECUTABLE_PATH` 指向已安装的 Chromium。

本地跑出的通过数**不得**写成正式门结果；正式结论只来自第 2 节的容器门。

## 4. 证据与生命周期

- 日常日志、截图、trace、结构化回执放 `tmp/`（已被忽略），只保留本轮判断需要的材料。
- 正式门的回执是 `summary.json`；不要为每次迭代新写一份"任务报告"。
- 浏览器证据优先用 DOM、无障碍树、网络与布局断言；需要看像素时先看文件大小与尺寸，
  超限时裁剪到最小可判读区域，不把原图整张读入对话。
- 任务或候选退役后按 `tmp/` 生命周期清理，不长期堆积。

## 5. 什么算通过

| 场景 | 通过条件 |
| --- | --- |
| 定向修复 | 受影响用例在容器内复跑通过，且相关回归文件同批通过 |
| 前端改动 | `typecheck`、`eslint`、`prettier --check` 对改动文件通过；单测按影响范围选择 |
| 候选合入 | `Full` 退出 0，`summary.json` 落盘，结束时工作树仍干净 |
| 环境受限 | 仅在明确记录环境原因（内存、网络、外部账号）时记 `inconclusive`，不记通过 |

失败要如实记录为失败；未提交、未复跑、未落回执的工作不得写成已完成。
