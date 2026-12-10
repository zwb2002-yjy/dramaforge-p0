# DramaForge 开发约定

文档唯一入口是 [docs/CURRENT.md](docs/CURRENT.md)，从它定位当前权威文档；从 [README](README.md) 定位部署与验证命令。产品实现遵守[四项架构原则](docs/ARCHITECTURE.md)。

1. 付费制作须由用户确认本次预览和最大操作数。未知提交只核对原回执，新的付费创建需要新的明确授权。
2. 导演提案经采用与保存进入制作。媒体沿冻结计划、NodeRun、ProviderOperation、Artifact 生成，剪辑与导出绑定正式素材及时间线版本。
3. 敏感资料沿读取、引用、复制、拆分和模型提交保留来源权限。拒绝把内部存档、凭证或私有原件写入日志、外部请求和 Git。
4. 维护单机构的一套现行实现，更新实际调用方、自动化覆盖和生成契约。使用隔离的数据库与卷验证，保留其他工作区和实例的数据。

改动前确认分支、提交、已有修改和验收范围。用仓库的锁定依赖运行受影响的容器检查，记录真实结果。

```powershell
.\scripts\run_quality_in_docker.ps1 -Stage BackendTests -TestArgs @('tests/unit/test_project_files.py', '-q')
.\scripts\run_quality_in_docker.ps1 -Stage FrontendTests
.\scripts\run_quality_in_docker.ps1 -Stage Full
```

Full 从干净的候选提交运行。浏览器验收优先核对 DOM、键盘、布局与网络断言。日常证据放在忽略的 tmp 目录，仅保留本轮需要的材料。

模型合同见 [MODEL_PROVIDER](docs/MODEL_PROVIDER.md)。正式发布按 [RELEASE](docs/RELEASE.md) 由 Owner 签收。
