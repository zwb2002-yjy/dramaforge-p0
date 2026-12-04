# RELEASE — 发布与分支保护权威

Status: current（入口见 [CURRENT.md](CURRENT.md)）

## Branch flow

- `main` 必须作为受保护的稳定发布分支，禁止直接 push；本地 pre-push hook
  与远端分支保护共同落实该政策，本地 hook 不能替代远端强制配置。
- `dev` 是常规集成分支，当前处于快速开发模式：不运行 PR CI，不启用 ruleset，
  允许直接 push 或直接合并分支；完整质量与安全验证集中在 `dev -> main`。
  恢复 dev 门禁时，在 `ci.yml` 的 `pull_request.branches` 加回 `dev`
  并先实现、验证对应分层作业；当前 workflow 没有 `backend-fast` / `frontend-fast`。
  Ruleset 的变更须由 Owner 另行决定，不能只加监听分支就声称门禁闭环。
- 发布的唯一正常方向：`dev -> main` PR。该 PR 必须执行完整质量与安全
  required checks；合并后本地 `main` fast-forward，并在历史分叉时把
  `main` 合回 `dev`。
- 短生命周期分支 + `.worktrees/<task-id>` 可用于并行隔离
  工作：从 `dev` 出发、合回 `dev`。当前未发布阶段的修复也遵循此流程，
  不以 hotfix 名义绕过 `dev -> main` 和 Owner 合并边界。
- Dependabot 常规版本更新按月运行，只允许直接依赖并忽略 major 更新；PR 目标为
  `dev`。并发限额为 backend pip 3、frontend npm 3、GitHub Actions 2、backend/frontend
  Docker 各 1。Python Docker 基线继续停留在 3.14.x，Node Docker 基线继续停留在
  24 LTS。dev 快速开发模式下 `dependabot/* -> dev` PR 不触发 CI，由 Owner
  决定是否集成，依赖审计在 `dev -> main` 执行；不直接作为稳定版本更新合入 `main`。
- 合入 `dev` 由 Owner 授权的开发任务直接执行；`dev -> main` 只有
  `@zwb2002-yjy` 批准 / 合并，Agent 不自批、不自合该 PR。

### 合并提交说明检查

获得本次合并授权后，合并前必须审阅最终提交的标题、正文、作者及署名 trailer。
Squash 必须显式传入审阅过的标题和正文，不使用自动拼接的全部分支历史；
`Co-authored-by` 仅保留身份和贡献均已核实、且本次确实需要的署名。
多行说明通过结构化 API 参数或 `--body-file` 传入。合并后再次读取远端实际
提交说明，确认没有无关历史、意外署名或工具生成文字，再继续合并下一项。

## Required GitHub ruleset（main）

`main` 的远端保护必须满足以下要求（由适用的 ruleset / branch protection 落实）：

1. 禁止 force push 与分支删除；
2. required status checks 使用 strict 模式；
3. 精确要求：
   - `policy`
   - `container-gates`
   - `secret-scan`
   - `python-dependencies`
   - `frontend-dependencies`
   - `filesystem-scan`

发布前核对实际仓库的保护和审批配置符合本页政策；本文、本地 hook 或本地测试通过不证明
远端已强制执行。无法查询的保护项不能记作已验证，也不构成绕过 PR 或 Owner 审批的理由。

`dev` ruleset（删除与 non-fast-forward 保护）当前为 disabled，PR CI 不监听 `dev`。

本地验证选择与当前 CI 执行范围见 [DEVELOPMENT.md](DEVELOPMENT.md)。`dev -> main` 不走
Fast Gate：上述六个 required checks 全部执行，其中 `container-gates`
包含 backend/frontend、PostgreSQL migration/integration、Playwright 与 LiteLLM
完整质量门。

Dependency Review 对 Python / frontend 依赖文件变更和所有 `dev -> main` PR
自动执行，不依赖仓库变量开关。Python/Node 依赖审计、secret scan 与 Trivy filesystem scan
在 `dev -> main` 必须执行；周度完整安全扫描由
`.github/workflows/security.yml` 执行。

## 发布步骤

1. Check out the exact candidate SHA.
2. Run `scripts/run_quality_in_docker.ps1 -Stage Full -KeepArtifacts` to retain candidate outputs.
3. Confirm Alembic reports a single head and that `alembic check` is clean
   （当前 head 记录在 [DATA_MODEL.md](DATA_MODEL.md)，以候选本身
   `alembic heads` 为准）.
4. Build release images from that same SHA with docker-compose.build.yml.
5. Start the release topology with docker-compose.yml.
6. Verify `/health`, `/gateway-health` and the source commit identity.
7. Open the frontend at http://127.0.0.1:8080.

Only the frontend gateway publishes a host port. The backend API port 8000 is
internal container networking and is not a second public entry.

The application path is the single creation mainchain (summary below; canonical
definition is [CREATION_FLOW.md](CREATION_FLOW.md)):
Project → Story/Script → Scene/Shot → Workbench Execution → Review/Repair →
EditSession → Delivery (Final Film via Export). Proposal-only Director
assistance is available alongside it. Retired Quick, Creation and controlled
Director paths are not supported and are not restored by release operations.

## Local setup

Install the tracked hooks once per clone:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_git_hooks.ps1
```

创建隔离并行任务 worktree（常规工作留在 `dev`）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\task_worktree.ps1 `
  -Operation create `
  -TaskId example-task
```

该可选助手从 dev 提交创建 `codex/<task-id>`，不要求主工作区干净，不替主工作区提交修改。
其他合法分支或 worktree 布局也可使用 Git 原生命令；写入范围在现有任务中协调。
不维护本地 STARTED/COMPLETED/MERGED 台账；完成工作不强制制造提交或 PR。
GitHub 是审批与受保护分支合并的权威，本地 hook 只阻止直接推送 main。

## Release evidence

在线包以 `release.env` 的 registry digest 拉取镜像。离线包在
`release-manifest.json` 的 `images.*.offline_id` 和 `release.env` 的两个
`*_IMAGE_ID` 字段记录 Docker 归档目标平台镜像的 ID，与镜像归档同属制品校验范围。
安装和升级核验导入的应用镜像，并让 Compose 使用其本地不可变 ID。

发布或 P0 tag 前，从 exact candidate commit 的干净 checkout 运行 Docker
Compose 正式证明。任何 FAIL / BLOCKED / dirty source / source mismatch 都
阻止发布。生成的报告默认写入 `tmp/p0-evidence/<sha>/`（不入 Git）。
这只适用于正式发布候选，不要求每次修改生成证据包。候选废弃或开发环境重置后，
没有恢复、交付或明确归档用途的历史材料按 DEVELOPMENT 的生命周期清理；
被删除的证据不能继续作为当前通过依据。有效发布记录与制品不随普通开发清理删除。
