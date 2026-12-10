# CURRENT — DramaForge 唯一文档入口

本文件是仓库唯一的文档入口。代码、迁移、测试与运行结果是"现在实际是什么"的最终事实；
文档说明产品边界、架构约束与操作方式。历史方案、阶段审计、Task Contract、Review、
验收流水和一次性执行记录不留在当前树中，只通过 Git 历史追溯。

`dev` 是日常集成基线，功能分支的改动须独立核对其提交与验收；`main` 仍受保护发布基线。
文档中的当前实现不表示功能分支已合并、运行实例已更新或版本已发布。

## 当前权威文档

| 领域 | 文档 |
| --- | --- |
| 架构与四项原则 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Director Runtime / Agent 循环与记忆 | [DIRECTOR_RUNTIME.md](DIRECTOR_RUNTIME.md) |
| 模型、连接与 Provider 合同 | [MODEL_PROVIDER.md](MODEL_PROVIDER.md) |
| 前端工作台信息架构与可测试契约 | [FRONTEND_WORKBENCH.md](FRONTEND_WORKBENCH.md) |
| 开发验证命令与证据生命周期 | [DEVELOPMENT.md](DEVELOPMENT.md) |
| 发布条件与签收 | [RELEASE.md](RELEASE.md) |

仓库内只有上表这一套当前权威文档。历史上按领域拆开的基线文档（产品、创作主链、数据模型、
API、部署等）已退役，不通过新建同名文件恢复；需要追溯时读 Git 历史，需要重新确立某项权威时
按 Owner 决策新增一篇并登记到本表，不并行保留两套说法。`DEVELOPMENT.md` 是本轮按此规则重新
确立的验证权威，不是旧文档的复制。

## 未发布阶段的统一规则

当前能力只保留一套实现：LangGraph 是唯一可执行 Director 引擎；媒体必须通过已确认的冻结
模型计划 → NodeRun → ProviderOperation → Artifact 生产链。已替换的执行路径、DTO 别名和
未接入的第二套身份表不保留兼容；退役的前端控件与路由不保留隐藏入口。

改动前的顺序是先确认分支、提交、已有修改和验收范围，再用仓库锁定依赖的容器检查记录真实结果；
命令、证据位置与通过条件见 [DEVELOPMENT.md](DEVELOPMENT.md)。

```powershell
.\scripts\run_quality_in_docker.ps1 -Stage BackendTests -TestArgs @('tests/unit/test_project_files.py', '-q')
.\scripts\run_quality_in_docker.ps1 -Stage FrontendTests
.\scripts\run_quality_in_docker.ps1 -Stage Full
```

Full 从干净的候选提交运行。浏览器验收优先核对 DOM、键盘、布局与网络断言；日常证据放在被忽略的
`tmp` 目录，只保留本轮需要的材料。

## 冲突处理

文档与代码、迁移、自动化测试或实际运行结果冲突时，先诊断：修实现，或按已批准的决定修文档；
不得用"把文档改成当前缺陷"的方式消除冲突。删除文档、控件、路由、公开标识符时必须同批更新本表、
相应权威文档和守卫检查。
