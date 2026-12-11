# 发布与签收

机构版交付包括宣传片、单集漫剧和连续漫剧的 MP4 与 SRT。每项发布证据绑定同一候选提交、镜像和制品摘要。正式上线由 Owner 批准。

## 分支与质量门

日常开发集成到 dev，稳定版本经受保护的 dev → main PR 发布。仅 @zwb2002-yjy 批准并合并发布 PR。合并前核对标题、正文、作者及署名，合并后检查实际提交。

候选须从干净 checkout 运行完整容器门，并核对 Alembic 的唯一头、空库升级、API 契约、工作台和恢复行为。对照 GitHub 的实际分支保护核验 policy、container-gates、secret-scan、python-dependencies、frontend-dependencies 和 filesystem-scan 的状态。

```powershell
.\scripts\run_quality_in_docker.ps1 -Stage Full -KeepArtifacts
```

在线包以 release.env 中的 registry digest 取镜像。离线包使用 release-manifest.json 和 release.env 中的目标平台镜像 ID，核验包校验和与加载后的镜像身份。

本地离线验证用 `scripts/verify_offline_install.ps1`。候选 manifest 的 `offline_fixture` 固定回环入口 `127.0.0.1:8091` 和空库首次启动状态，应用容器须使用同一 manifest 中的不可变镜像 ID。`stage15-install-evidence.json` 逐项记录 `product_checks` 和 `environment_probes`。产品检查全部通过才记为 `passed`，明确违反契约记为 `failed`，环境导致缺少检查结果记为 `inconclusive`。内存、工作目录磁盘、Docker 版本和回环网络探针仅供诊断。

## v1.0.0 发布签收

- [ ] 候选锁定。完整容器门与 1/30/100 镜切换性能门通过，P95 小于 200 ms，重试和 flaky 均为零。
- [ ] 真实作品签收。Owner 在独立环境授权真实文本、生图、生视频，人工审看三类作品的 MP4 播放与 SRT 对齐。
- [ ] 安装包验证。在线和离线制品在干净目录核对安装、登录注销、冷备与独立空库恢复。
- [ ] 正式切换。备份并验证现用环境后，由 Owner 触发升级。核对 8080 实例的源码、镜像、迁移、健康检查及工作台。
- [ ] 发布。Owner 审阅证据并合并 dev → main，发布 v1.0.0 与同候选制品。

部署与冷备入口见 [README](../README.md)。
