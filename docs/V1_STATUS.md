# V1_STATUS — 当前 V1 / 发布状态

Status: current
机构版范围按主合同 12 和当前宪法适用表；运行实例、源码与验收候选分别记录。
迁移头及合并后的迁移历史统一见 [DATA_MODEL.md](DATA_MODEL.md)，以候选本身的
`alembic heads` 为准。

## 当前结论

**机构版尚未发布。** 当前候选已通过未筛选 Full、Windows 常规首次导出、三类作品的技术交付及正式离线包的安装、重启和冷备恢复。现有功能验收包含有命中高危公告的生产依赖，新装和现用替换须先关闭[依赖安全阻断](implementation/RISK_REGISTER.md)。Owner 将作品观感后置，正式发布另行签收。合同范围见[架构宪法](CANONICAL_ARCHITECTURE.md#institution-scope)，候选、证据及限制见[执行状态](implementation/EXECUTION_STATUS.md)。

本文件**不钉死** PR 编号、测试计数或 Base SHA 作为长期事实（与 CURRENT.md「计数/SHA 不作当前事实」一致）。下表只描述**状态性质**；最终候选 SHA、门结果与证据路径在发布条件勾选表中由 Owner 落笔。

| 对象 | 当前事实 |
|---|---|
| 发布基线 | `main` 仅通过受保护的 `dev -> main` PR 前进；当前 tip 以远端为准 |
| 运行实例 | 正式交接时核对网关、API、Workers 的源码与镜像身份，以及数据库迁移头。现用试用入口及候选的对应关系见[执行状态](implementation/EXECUTION_STATUS.md)。 |
| 开发源码 | 工作台 UI、模型目录、模型系统 expand 与本地 H3 接入已整合到 `dev`；功能分支已清理。源码整合不等于运行实例部署或发布候选验收 |
| 本地质量门 | 完整 backend/PostgreSQL/migration、frontend（含完整 Playwright）与固定 LiteLLM mock-proxy 容器门可重复执行；命令见 [DEVELOPMENT.md](DEVELOPMENT.md) |
| 真实制作验收 | 宣传片、单集漫剧、多集连续漫剧在同一候选独立留证。隔离演练、实际 Provider 调用和人工作品评审分别记录。 |

当前快速开发模式下，CI 仅监听指向 `main` 的 PR 与手动 dispatch；`dev` push 本身不是
质量门证明。Owner 授权的开发任务可提交或整合到 `dev`；受保护的 `dev -> main` PR
只由 Owner 批准和合并。Agent 不自行发布。

## 当前继续边界

环境重置不沿用旧实例的验收状态。已废弃候选的报告、截图、样本及备份按
DEVELOPMENT 的生命周期清理；本文的历史验收描述不要求永久保留这些文件，
删除后不得再引用其通过结论证明当前实例。当前发布条件仍须针对有效候选满足。

- 代码回归、部署与三类作品验收分别留证；任一项通过不自动证明最新开发源码已正式发布。
- Owner 的历史付费授权不延续；没有当前任务的 Owner 明确授权时不得扩大 probe/production/repair。
- 不重跑已有图像/视频，不重试历史 `unknown_submission`。新的用户重生成意图必须作为新操作独立授权。
- 后续进入 Owner 候选审阅与发布流程。

## 机构版交付边界

- 一处项目导演对话支持讨论、持续目标和直接编辑。项目私有资料、独立文化知识库和固定公共素材分别执行各自的许可。
- 候选审片、版本比较、正式采用、剪辑保存与逐作品导出各有真实回执。历史分支在生产历史中只读查看；已退役的制作桌面和独立导演板不再对外注册。
- 三类作品分别沿确认的计划完成技术验收。真实模型的效果和作品观感由有权限的评审另行记录。
- 模型连接、项目默认、任务选项和执行身份按当前[模型合同](MODEL_PROVIDER.md)核对。未知提交只核对原任务。

## 尚需闭合的发布条件（Owner 勾选表）

每条必须能落到：**最终候选 SHA + 可执行门命令 + 证据路径 + Owner 勾选**。
未勾选不得宣称 V1 发布完成。

| # | 条件 | 门命令 / 证据 | Owner 确认 |
|---|---|---|---|
| 1 | **候选一致性**：确定最终候选 SHA；其运行相关内容通过完整容器门与远端 required checks。后续优化不得夹带进旧候选验收 | 候选 SHA：`________`；`scripts/run_quality_in_docker.ps1`；远端 required checks 截图或 API 结果路径：`________` | ☐ |
| 2 | **正式入口**：在明确安排现有实例交接后，8080 的 gateway/API/workers 都运行该候选的 production 身份；`alembic heads` 单一且与候选一致 | 实例源码 commit：`________`；`GET /health` 证据路径：`________`；`alembic heads` 输出：`________` | ☐ |
| 3 | **候选验收证据绑定**：针对**最终候选 SHA** 记录质量门命令、运行结果和证据路径。历史媒体/恢复证据只有在明确列出「候选等价边界」（哪些文件/路径自证据 SHA 起未变化）并确认相关代码未变化时才允许复用；运行相关代码一旦变化须重新评估受影响证据，不能直接挪用 | 最终候选 SHA 的验收 driver / 门日志路径：`________`；候选等价边界清单路径：`________` | ☐ |
| 4 | **Owner 合并**：Owner 审阅并合并受保护的 `dev -> main` | 合并提交 SHA：`________` | ☐ |
| 5 | **发布与安装**：生成版本化 Release 制品，并用该版本 online/offline bundle 在干净目录安装验证。源码测试不能替代制品安装验证 | Release tag：`________`；安装验证日志路径：`________` | ☐ |

当前尚无版本化 GitHub Release。安全告警与依赖审计以 GitHub Security 和最终候选的
锁文件检查为准，不在本文件保留会过期的告警数量或包清单。生产依赖审计通过不证明
开发依赖告警已关闭。优先兼容升级；无安全兼容版本时记录有期限的例外。
指向 `main` 的 PR 自动执行 dependency-review 和完整依赖/安全门；`dev` 快速开发模式
的 CI 边界及 Dependabot 配置见 [RELEASE.md](RELEASE.md)。

真实 Provider probe/production/repair 每次都需要本任务的 Owner 明确授权（批量须说明允许创建的操作数）。历史授权不延续；可能已计费或 `unknown_submission` 的调用不能盲重试。

## 权威与历史

产品与技术合同见 [CURRENT.md](CURRENT.md)；可重复验证命令见 [DEVELOPMENT.md](DEVELOPMENT.md)、
[DEPLOYMENT.md](DEPLOYMENT.md) 与 [RELEASE.md](RELEASE.md)。先前工作区快照、旧测试计数、旧候选运行身份和逐轮执行记录
只通过 Git 历史追溯，不在本文件继续累积互相矛盾的“当前结论”。
