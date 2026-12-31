# DramaForge 当前执行状态

机构版总候选为 `efb727061b29da62e57378ac49adef73639a0bc2`，由分支
`codex/goal-postfull-dec19` 保存。当前远端 `dev` 为 `e58a22e5`，总候选待集成。
产品与领域合同由 [CURRENT](../CURRENT.md) 导航，范围沿用 Owner 确认的
N13 完整助手、N14 旧方案退役和 N15 机构版。

## Director 内核重构任务候选

任务分支为 `codex/goal-kernel-rewrite-20261223`。首先记录内核重构代码候选
`b6b1d269a1795a2ffb75ca7429818057e27359f0`，后续 E33 修复候选的结果另见下文。
Director Agent 使用唯一的显式 Python 循环，固定 Workflow 按业务事实推进。
旧 LangGraph 运行时、检查点适配器、配置入口和框架依赖已从新运行路径移除。历史检查点表及旧绑定只作为备份和审计数据保留。

- B01、B02、B10、B11 覆盖 20 轮和 30 轮回归、轮次列表精简、参数纠错和五镜改稿。采纳前核对同版本目标读取，
  支持部分采纳并保留手改。效果报告区分主动保留、纠错拦截和采纳结果。
- B03/B04 覆盖精确请求记录、工具合同去重、输入重建和损坏阻断。32 次读取样本中，重建出的完整请求正文合计约 2.05 MB，
  请求证据与工具合同的写入绑定合计约 0.28 MB。未知提交保持原身份，不重发。
- B05/B06 的插话顺序、工具顺序、提案门、三处业务等待、重复信号、过期租约、迟到通知和 Worker 进程退出恢复。新流程不写图检查点，生产回执按原 NodeRun 和 command key 复用。
- B07 的 `0008_director_runtime_cutover` 会在升级前拒绝未收口旧引擎轮次。隔离备份演练保留历史 Turn、消息、请求片段和历史检查点，并在新空库还原后通过迁移和一致性检查。
- B08/B09 复用确定性上下文预算、来源验证、记忆纠正、撤权和手改版本校验。独立摘要模型保持关闭。
- B12 覆盖资料方法选择、历史素材复用和研究引用。混合 PDF 显示原件缺页并保留可读片段，研究对照可播放引用的录音时段。
- B13 的部署能力矩阵和限制见 [MODEL_PROVIDER](../MODEL_PROVIDER.md)。真实部署仍须逐能力验证。
  B14 的真实模型、目标设备和三类实际作品仍待运行与人工签收。B15 的品牌扩展须另行确认产品范围和跨客户共享边界。

以原引擎 `ff411b1b` 与新引擎 `b6b1d269` 的固定镜像在同一内网 PostgreSQL 15.20 对照。
每个用例在独立测试库中单次运行相同的合成输入，采集从受理到 Worker 完成的 WAL 增量和指定表及索引的页占用增量。

| 读取次数 | WAL 增量，原引擎 → 新引擎 | 受测表与索引增量，原引擎 → 新引擎 | 图检查点行数，原引擎 → 新引擎 |
|---|---:|---:|---:|
| 2 | 424,920 → 217,528 B（减少 48.8%） | 606,208 → 393,216 B（减少 35.1%） | 7 → 0 |
| 32 | 4,643,016 → 2,377,968 B（减少 48.8%） | 3,973,120 → 1,220,608 B（减少 69.3%） | 67 → 0 |

两端短任务均为 3 次模型请求，长任务均为 33 次。长任务单次耗时为 10.67 秒与 9.14 秒。
复测入口为 `tmp/kernel-api/agent-storage-comparison/run-storage-probe.ps1`，分关系指标见同目录下的 `base-*.log` 和 `kernel-*.log`。

本机以候选 Git 归档运行未过滤 Full。3,565 项后端单测与 golden、363 项 PostgreSQL 集成、16 项媒体资源、
1 项认证网关、45 项 LiteLLM、924 项前端单测和 216 项 Chromium 均通过，迁移及 `alembic check` 通过。
机构阶段两次启动前分别只有 1,510 和 1,860 MiB 可用内存，均低于 2,048 MiB 门槛。机构内网、低权数据库角色和浏览器
均未执行，Full 退出 75（`inconclusive`）。资源回收完成，摘要为 `tmp/quality-contract/df-quality-kernel-b6b1d269/summary.json`。

同一质量镜像补测了以下用例，均使用隔离 PostgreSQL。

- E07 通过项目预览、保存和 Director HTTP 入口验证宣传片转为两集连续漫剧。新目标读取新版本，旧方案原样可回查但采纳被拒绝，
  剧本和镜头保持原版本，新增生产任务为零。模型与素材许可均使用合成夹具。
  复测入口为 `tmp/kernel-api/run-e07-probe.ps1`，结果见 `tmp/kernel-api/e07-goal-direction-b6b1d269.log`。
- E34 使用两个项目中 SHA-256 相同的合成图片验证公共素材检索、预览和导出准入。仅可引用的副本不能取得导出许可；
  撤销其引用许可后，该副本的可用检索和预览被阻断，另一项目的检索、预览与原导出许可保持有效。
  复测入口为 `tmp/kernel-api/run-e07-probe.ps1 -Probe e34`，结果见 `tmp/kernel-api/e34-same-bytes-scope-b6b1d269.log`。
- E37 在 Docker 内部网络运行现有 `test_manual_director_off_delivery_pg.py` 的手动交付用例和
  `test_workbench_effective_options.py` 的显式视频模型选择用例。缺少项目视频模型时返回 `MODEL_BINDING_MISSING`。
  选用隔离合成素材后由真实 FFmpeg 导出 MP4/SRT，改字幕后重导复用原视频，新增外部媒体调用为零。
  两项通过，结果见 `tmp/kernel-api/e37-offline-render-b6b1d269.log`。

同一候选的空目录离线安装退出 0，健康、网关和首次初始化均返回 200，迁移头为 `0008_director_runtime_cutover`。
日志为 `tmp/kernel-api/install-kernel-b6b1d269.log`。同一代码候选在 GitHub 托管环境的容器质量门退出 0，
机构内网与低权数据库角色检查、14 项机构浏览器旅程及资源回收均通过。整体 CI 因下述 Python 依赖审计失败。
[GitHub Actions](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52079077423)

该次 CI 的 Python 整锁审计报告 Pillow 13.0.0 受 `CVE-2026-137940` 影响，退出 1。
上游公告指定 13.1.0 为修复版本，2026-12-28 核对时 PyPI 尚未发布该版本。发布门禁保留。
[审计作业](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52079077423/job/161031517313) ·
[上游公告](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9) ·
[PyPI 发行记录](https://pypi.org/project/pillow/)

后续 E33 复验发现，采用新版素材后，从旧交付发起的局部改稿会在提案和执行阶段丢失历史片段依据。
本分支已让两处复用原分集交付记录中的剪辑快照，并重新校验素材身份、哈希及当前创作和导出许可。
合成素材升版后，从旧交付只改第二集字幕仍可使用原素材完成新导出，原素材、旧导出和第一集均保留。
在原质量镜像上挂载修复源码执行 106 项相关单测及 PostgreSQL 回归，全部通过。Ruff、mypy、架构依赖和源码结构通过。
日志为 `tmp/kernel-api/e33-related-worktree.log`，此证据属于修复后的定向验证。
修复提交 `744af4d19787760554ce3aaf948fc06444c761b4` 的空库离线安装退出 0，健康、网关和首次初始化均返回 200，
迁移头为 `0008_director_runtime_cutover`，资源回收完成。日志为 `tmp/kernel-api/install-kernel-744af4d1.log`。
同一修复提交在 GitHub 托管环境的容器质量门退出 0。3,565 项后端单测与 golden、363 项 PostgreSQL 集成、
16 项媒体资源、1 项认证网关、45 项 LiteLLM、924 项前端单测、216 项 Chromium 及 14 项机构浏览器旅程均通过。
迁移、`alembic check`、机构内网、低权数据库角色及资源回收均通过。整体 CI 因相同的 Pillow 依赖审计失败。
[新候选 CI](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52117089282) ·
[容器质量作业](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52117089282/job/161153351860) ·
[Python 审计](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52117089282/job/161153352014)

复核本地部署流程时发现，生产预检会把明确免密的媒体连接误判为缺少凭据。修复提交
`d83437b538e704da4232a11a4c3c975e01dce6d2` 按冻结连接修订的认证模式核对身份，保留带密钥连接的凭据与
工作区核验。HTTP 回归覆盖两个免密模型的绑定切换，并确认预检不触发供应商请求。
133 项相关定向回归通过，Ruff、mypy 和 OpenAPI 客户端重生成通过。

同一修复提交的 GitHub Full 退出 0。3,565 项后端单测与 golden、363 项 PostgreSQL 集成、16 项媒体资源、
1 项认证网关、45 项 LiteLLM、924 项前端单测、216 项 Chromium 及 14 项机构浏览器旅程通过。
迁移、`alembic check` 和质量资源回收通过。独立 Python 审计仍报告 Pillow 13.0.0 的 `CVE-2026-137940`。
[本次 CI](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52209595054) ·
[容器质量作业](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52209595054/job/161450385458) ·
[Python 审计](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52209595054/job/161450385427)

B14 的本机隔离工作台（回环 8091）已更新到 `ee28fe1478e29e92aad8096fba7237c031b3552e`。该候选在
镜头预检及完整影片首帧方案核对 HTTPS 参考素材入口，缺失或无效时阻止带引用的请求，不自动改为文生视频；显式选择的纯文生视频不受影响。
此处只核对配置，不能证明供应商可达。未过滤的 [GitHub Full 容器门](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52277548293/job/161669709504)
通过，含 3,568 项后端单测与 golden、363 项 PostgreSQL、16 项媒体资源、1 项认证网关、45 项 LiteLLM、
925 项前端单测、216 项 Chromium 与 14 项机构浏览器旅程；迁移、`alembic check` 和资源回收通过。
[独立 Python 审计](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52277548293/job/161669709621)
仍只报告 Pillow 13.0.0 的 `CVE-2026-137940`。它属于发布检查，不是 B14 作品验收的前置条件。

B14 在两个原有隔离卷上采纳了三份虚构提案，保存 10 镜，按实际镜头版本冻结 20 份只读预检（视频共 90 秒）。
先前一次独立授权的断网 Qwen 文本试验取得项目读取回执，但最终答复未通过核验。随后从内置浏览器的导演助手
发起三项制作计划，`deepseek-flash` 每项实际完成一次文本调用。宣传片与连续剧完成只读工具批次，但首个
请求约 60 KB，加入回执后超过平台当时的 64,000 字节默认上限；单集未产生可用答复。无可采纳的制作计划，
无媒体 NodeRun 或 ProviderOperation。云端权限仅对该隔离实例的三个虚构项目及 `director_text` 目的开放，
不上传原件，不覆盖任何真实机构资料。Agnes 两款 Flash 的零元资格已由 Owner 核对，未提交生成；参考入口可达性、
真实成片与三类局部改稿的人工签收仍未完成。

窗口修复 `b32921481eb0b53a181365ff7feaf7c805c9e04a` 的 [GitHub Full 容器门](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52463491146/job/162298067009)
通过，含 3,569 项后端单测与 golden、363 项 PostgreSQL、16 项媒体资源、1 项认证网关、45 项 LiteLLM、
925 项前端单测、216 项 Chromium 及 14 项机构浏览器旅程；迁移、`alembic check`、资源回收通过。
[独立 Python 审计](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52463491146/job/162298067219)仍只报告 Pillow 13.0.0。
真实回执在 128,000 字节窗口下保持完整，未重新发送。单集的模型响应正常结束但答复为空，
`44eb8a658d91d7a49dad7fb8f60d620947410c3d` 将其与明确拒绝区分，不会自动重发。
该候选已更新至 8091，原项目、镜头和回执不变；`run_quality_in_docker.ps1 -Stage DirectorSmoke` 退出 0，
231 项后端和 22 项 Chromium 通过。[该候选的完整回归](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52473091975)另行核对。

2026-12-29，三个项目从内置浏览器各发出一条后续制作计划请求。DeepSeek 返回 9 次结果，导演读取了
场景、镜头与当前模型。隔离网关在每个项目的第 4 次调用前返回限流，未形成可采纳计划。视频能力检查另有
可复现的回执超限，修复移除了序列化产生的默认字段，保留模型合同内容和 20 KiB 上限。

8091 已部署外发策略和镜头预检修复 `013b2b7e`。项目允许清单可按各绑定声明的用途共同覆盖
文本、生图和生视频，实际请求仍由其目的地、用途及来源许可核查。预检有外发阻断时，界面禁用确认。
仅给虚构宣传片《点灯工坊》启用两个 Agnes 中国区媒体用途。内置浏览器确认了三个镜头的同源预检，
三张 1K 图均入库为候选。三笔视频创建及 Owner 核对未创建、未扣费后授权的新一次首镜创建均返回
HTTP 503，未获远端任务号。首镜追加请求的供应商追踪号为 `a6b4754f7514c258c9d2e130fcc232f4`。
剪辑草稿仍无正式视频，未导出 MP4/SRT。连续漫剧的正式角色参考及三类改稿签收仍待完成。

2026-12-29，`ef232139` 的完整容器门因 `ShotPreflightDrawer.test.tsx` 格式检查失败，
本批已按锁定 Prettier 修正。该轮不记为 Full 通过。素材引用选择器对含括号的角色名生成了非法
`@` 标签，后端拒绝时界面也未显示错误。本批复用提及输入框的标签规范化及去重逻辑，并显示添加失败原因、
保留已选素材。新增两项回归修复前均失败，修复后相关 16 项与全部 929 项前端单测通过；类型与整体格式检查通过，
Lint 无错误，`AssetMentionInput` 保留既有的 Fast Refresh 警告。实际工作台验证在更新隔离候选后继续。

本机已完成三张宣传片候选、三张单集候选及连续剧首镜候选。连续剧原创角色「阿萤（黄围巾）」
经工作台采纳为正式版本 `d5589558-7cec-49ca-9865-2b6f82851cba`，素材修订为 2。
实例内素材库登记沿用 N05 合同。角色引用与 HTTPS 交付入口、实际视频、配音、MP4/SRT 及局部改稿签收仍待完成。
Owner 后续已授权三个虚构作品的不限次数多轮调用。任务专用文本网关移除旧批次次数和到期限制，
沿用原用量文件；20 次断网受理与越界拒绝检查通过，同一网关重启前后九次用量记录一致。
引用修复 `0b94efa4` 已推送任务分支并更新 8091。工作台实测保存了连续剧四镜的角色引用，均为
`pinned_version`，固定 `d5589558-7cec-49ca-9865-2b6f82851cba`。第二集末镜带此角色参考的
Agnes 图片操作 `946b0ac9-d0eb-408b-95a9-81e24813d04b` 成功，候选为
`fbfffe8e-916d-445e-bb32-5cf37787dfa6`。图片引用使用既有字节传输路径；视频引用仍需可达的 HTTPS 入口。
单集首镜 7 秒视频创建也收到 503，操作 `1b1b440e-b15d-4b19-8bf4-8d072cbe877b`，
供应商追踪号 `eb4b6da01302447f1e78b9cbdeafb042`，无远端任务号。

多轮文本已从工作台发出。连续剧普通讨论以 64 KB 窗口完成 3 次模型调用及 14 次读取后耗尽本地预算，
从既有目标的继续制定方案入口受理为 128 KB，首次在 TLS 连接阶段失败，原请求重试进入
`unknown_submission`，继续保留回执核对。单集方案完成 4 次模型调用和 18 次工具读取，
但将 draft 镜头误述为没有生成候选。宣传片使用 128 KB 完成 5 次模型调用和 30 次读取，
最大已提交请求 127,047 字节，仍在后续读回执时耗尽本地预算。模型绑定尚无已声明窗口。

本批让 `shot_get` 通过现有 ProductionRunPort 返回最近三条脱敏执行回执及原分页游标，
复用 `shot_execution_diagnostics` 的查询、权限和版本核对。完整详情继续按游标读取。
提示词明确要求查询生产回执后再报告媒体缺失。新增回归先复现缺失字段，修复后 215 项导演工具、
对话和循环回归通过，Ruff、mypy 通过，应用 OpenAPI 核对确认改动仅涉及内部工具 DTO。
在 8091 部署 `00479a78` 后，三个虚构项目切换至同一 `deepseek-flash` 模型的新配置修订：
声明 1,048,576 token 窗口，平台仍执行 512,000 字节上限，保留原模型用量和调用身份。
内置浏览器的宣传片原目标复盘取得 12 次模型调用与 32 次工具回执，确认已有三张关键帧和视频创建失败，
不再把 draft 当作没有生成，也未提交视频或宣称完成导出。方案仍是文字答复，不是获准执行的类型化制作计划。
任务分支候选 `0b94efa4` 的 [远端容器 Full](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52507349106)
已通过；独立 Python 依赖审计失败。候选 `00479a78` 的独立 [远端回归](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52884723585)
已完成：容器质量门因 `test_twenty_turn_golden_journey[candidate]` 第 17 轮 `context_limit` 失败
（1 failed / 3572 passed），Python 依赖审计仍因 Pillow 13.0.0 的 `CVE-2026-137940` 失败。上下文回归修复见下文。

连续剧第一集末镜与第二集首镜已用固定角色版本分别生成 `40b76bea-7ccd-4244-8a56-3bba714b99ea`、
`44223ad7-6cf5-4fab-b972-68f96a914e11`。四镜各有关键帧，后三镜使用同一角色版本；首镜候选早于角色绑定。
第一集末镜的候选有蓝玻璃和黄围巾，但角色正面站立、未呈现放下玻璃的动作，未设为正式。
宣传片三镜经工作台审看后定版为正式关键帧：`80d9b2dc-a594-4461-8d36-6fe2edc36f57`、
`0f2654fd-5c15-4e59-8217-6f976ff663d1`、`14d58306-fcd3-44c4-8c79-5f3bdc42a5f1`；
这不代表窗格变亮的动态镜头已通过。三部实际视频、可播放的 MP4 与 SRT 及局部改稿签收均未完成。

视频创建 503 的供应商分类此前留在执行回执中，但导演只得到通用的“未分类”。修复复用允许列表，
让失败的创建对外报告应用登记的供应商分类，不改变原始执行错误码、提交状态或重试判断，
不传原始响应文本。回归修复前 2 项有效分类失败，修复后 61 项追踪、导演工具和 Agnes 诊断测试通过，
Ruff 与 mypy 通过。

《找回灯芯》三镜候选已逐镜审看。首镜提灯提前亮起，第二镜把小棉线圈画成大线团，第三镜仍须与前镜对齐。
在第二镜保存了人工拒绝，原候选 `1633904f-11f5-4d56-9cef-641ba3fbc422` 未删除、未采用。
从该拒绝打开修复预览时，API 在 PostgreSQL 绑定旧值 `stored` 失败。修复限定目标素材和审片证据为
当前枚举 `available`，不改变审片、正式版本或生成确认条件。真实 PostgreSQL 新用例修复前在此查询失败，
修复后与原 PG 入口共 2 项通过；相关审片与修复单测 73 项通过。回归同时核对预览未写入，
确认只保存精确目标与拒绝依据，不创建 NodeRun 或 ProviderOperation，也不覆盖原正式素材。

`00479a78` 在 `_PROMPT_SCOPE` 与 `shot_get`/`shots_list` 描述中加入生产回执引导后，
`test_twenty_turn_golden_journey[candidate]` 在第 17 轮省略全部历史后估计输入 25,441 token，
超过冻结上限 25,310（`context_limit`）。本批把这两处文案压缩到 `00479a78` 之前的字节水平，
保留“空列表或 draft 镜头不代表没有媒体，报告缺失前先读 `shot_get.execution`”的提示。
修改后 prior-policy 与 candidate 均通过；director 相关单测与 golden 449 项通过，
重建质量镜像后 golden、导演工具与服务 151 项通过，Ruff 与 mypy 通过；本机后端全量单测与 golden 3,577 项通过。
`d5fb7b08` 的 [远端回归](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52898904437)
容器质量门通过：3,577 项后端单测与 golden、364 项 PostgreSQL 集成、16 项媒体资源、1 项认证网关、
45 项 LiteLLM、929 项前端单测、216 项 Chromium 及 14 项机构浏览器均通过；整体 CI 仅因同一 Pillow 审计失败。
2026-12-31 复核 PyPI，Pillow 最新仍为 13.0.0，`CVE-2026-137940` 整锁审计门禁保留。

2026-12-31 在 API 容器内用同一凭证实测视频创建：503 响应原文为
`{"code":"video_queue_full","message":"视频队列已满，请稍后重试 (request id: …)"}`，Agnes 在创建任务前拒绝，
没有 `task_id`，官方任务列表因此无记录；间隔 12 秒重试 3 次后创建成功
（`task_rR5gXDKijTzGyaJKRdnIuKE0pJZFDWk1`，queued → in_progress → completed，5 秒 720P，953,700 字节）。
本批让 Agnes 视频创建把 `503 video_queue_full` 映射为可重试的 `PROVIDER_RATE_LIMITED`（`retry_after_seconds=15`），
由既有拒绝重排队路径在同一 NodeRun 上重试；其余 503 仍为终态 `PROVIDER_UNAVAILABLE`。
提交诊断新增脱敏的 `response_error_code`/`response_error_message`（含请求私有值时丢弃 message）。
新增 2 项提交诊断测试与 1 项执行重试测试；Agnes、runtime 与执行相关 202 项通过，Ruff 与 mypy 通过。
`4f56e17f` 已构建并部署到 8091 隔离验收实例（backend
`sha256:16150ab930940032332d3d377a87a510e7c26df34043a6853d2de94aa12c2396`、frontend
`sha256:d88fa3417c9481985b830cfb233d88a502ad177a32b5a61de1d6a0456b37c7c9`），健康检查
`source_commit=4f56e17f`、迁移头与库状态不变、网关健康 200；3 项目、10 镜头、12 轮次、41 次调用、
41 个 NodeRun、16 条 ProviderOperation 与 2 个卷保持不变，litellm 网关计数 20/7/8 未变。

2026-12-31 在工作台把《找回灯芯》第二镜提示词更新为 version 3：明确“细棉线盘成扁平的小圆环，
线圈只有一枚铜钱大小、薄薄一层”的小棉线圈，并同步视频提示词。旧修复请求 `ccc6e46b…` 已关闭（abandoned），
基于 version 3 新建修复请求 `cdaa5d14…`（regenerate_keyframe_then_video，目标 `1633904f…`）；
第 1 步只读预检通过（plan `ec5f05ae…`、compiler `contract_validated`、wire `527b6a0f…`，
agnes-image-2.5-flash，1K 16:9），未确认执行、未新增 NodeRun 或 ProviderOperation。

`4f56e17f` 的 [远端回归](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52916536238) 中
container-gates 在 frontend-browser 组失败：`api:check` 报 `generated.ts is stale`（新增的
`response_error_code`/`response_error_message` 字段未同步到前端生成类型）。已用当前源码重新导出 OpenAPI
并重生成 `frontend/src/shared/api/generated.ts`（`13ffe357`），容器内 `api:check` 通过（generated.ts is up to date）。
`13ffe357` 的 [远端回归](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/52924354803)
container-gates 通过：后端 3580 通过、PG 364、媒体资源 16、网关 1、LiteLLM 45、前端 115 个文件 929 项、
Chromium 216、机构版 14，`api:check` 通过（574 个生成 schema）；整次运行仍因 python-dependencies 的
Pillow CVE 失败（预期，无修复版本）。

`43fdc00a`（含上述修复与文档）已重新构建并升级到 8091 验收实例（backend
`sha256:206500c8649bc351d0b0e8debf914f8c4caabc4e7430fad3dadbdda9e382929f`、frontend
`sha256:a91362d5aa9b4144099451fb53d45c2da421877d3f91e91463a29406b488769e`），健康检查
`source_commit=43fdc00a`、迁移头与库状态不变、网关健康 200；3 项目、10 镜头、12 轮次、41 次调用、
41 个 NodeRun、16 条 ProviderOperation 与 2 个卷保持不变，litellm 网关计数 20/7/8 未变。
升级后复验第二镜修复预检：plan `ec5f05ae…` 与 wire `527b6a0f…` 一致、`contract_validated`，
`agnes-image-2.5-flash` 1K 16:9。

## 机构版总候选验收

- A–D 覆盖冷启动镜像、依赖审计、追问与重连、范围记忆、长对话压缩和撤权。
  冻结候选的未过滤 Full 通过，含 3546 项后端单测与 golden、368 项 PG 集成、922 项前端单测、
  215 项 Chromium 和 14 项机构浏览器用例。迁移及 `alembic check`、机构内网、低权数据库角色、
  Python 与前端依赖审计、密钥扫描和文件系统扫描通过。[GitHub Actions](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/50432575416)
- E 的同候选合成基准每组 30 次。三项独立读取的工具阶段 P95 由 38.06 ms 降至 13.09 ms，
  每轮均为 2 次模型请求和 2 次预检。排队、数据库、网络及真实模型耗时待单独验证。
- F 的机构浏览器覆盖空项目配置返回、资料失败及单件恢复、史料版本和精确引用、宣传片、单集漫剧与
  连续漫剧的 MP4/SRT 交付及局部改稿。样例使用隔离数据与合成上游。
- G 在本机独立空环境使用该候选构建离线包，核对归档、镜像、启动和迁移头
  `0006_director_memory_promotions`。原 API 与 Worker 重启后重新通过健康检查。冷备在 5 个写入服务停写后完成。随后在独立空目标还原 3 个数据库成员、1 个桶和 1 个合成对象，完成 7 项运行数据库检查。
  恢复目标的 API 和 Worker 以 `recovery_only` 启动并达到健康状态。演练后已回收隔离资源。

正式目标机交接、真实模型与三类实际作品签收、受保护发布流程和正式制品安装仍待各自授权与验收。

## 当前源码与能力

Director 长会话改动涉及任务根外键迁移、跨轮记忆的授权回查以及 PostgreSQL 检查点的读写格式。
这些路径共用受理与恢复逻辑，须在同一冻结候选上运行未过滤的 Full，覆盖迁移、RLS、续跑和工作台交互。
局部回归及序列化字节测量不替代完整门。共享检查点库升级顺序见 [Director Runtime](../DIRECTOR_RUNTIME.md)。

用户在同一导演对话中审阅完整方案并明确确认后，助手在该范围内组织内容、生产、
选用、剪辑、保存与导出。集成基线复用 MasterRun / BusinessFlow 和原领域服务。

当前源码已接入持久受理与 Worker 工具循环、项目与版本上下文、历史回读、方法技能、
方案续聊、有界计划读取和 typed 局部修改，以及来源许可桥、在制改稿、交付后新目标改稿
和有界新增场镜。相关技术链在各候选上的验证范围见下文，真实模型效果仍须单独验收。

当前上下文使用已确认事实、完整历史组裁剪、受控历史回读和字节上限；token 估算按同一模型
已记录的调用用量校准并在受理时冻结，每个请求向模型提供当前时间与保留历史的起止时间，
收尾回答可带可点选的回答选项。同轮软共识记录与
显式模型窗口检查已接入，完整历史组可按已证明的提交前窗口拒绝重新拟合；
已受理调用沿原投影恢复，不重计或重提交。严格计数适用范围见 MODEL_PROVIDER。
旧 ThreadSummary 阶段及平行事实表保持退役。
可选 MCP 不是首版阻塞项。能力合同和结构差距见
[DIRECTOR_RUNTIME](../DIRECTOR_RUNTIME.md) 与 [ARCHITECTURE_MAPPING](../ARCHITECTURE_MAPPING.md)。

## 验证状态与证据入口
### Director 机构版当前源码候选 `codex/director-final`

当前源码候选基于 `6a3cb51b`。运行时修复位于 `6fb5855c`，`bb920028` 整合了灯会交付回归，`9becec96` 增加既有许可音轨的冻结选用，`18173bde` 接通已采用角色镜头的配音生成、改稿与原音轨重交付，后续切片补充过长配音的保存前处理。范围记忆、受限问答与恢复、资料和素材续页、按连接声明的只读并行、首次使用讨论及项目对话历史边界已整合。已有并行成果均有祖先提交或等价补丁进入本候选。当前成果位于本地候选分支，日常集成与发布的身份分别按实际提交核对。

#### 2026-12-15 最终收口候选 `b9510c4a`

配音生成续读补上 `voice_capabilities` 只读入口，返回项目精确 Binding、音色、默认音色、状态及修订身份，不暴露 Provider Create。相关作用域和无凭据/无网络回归通过。质量 Full 顺序调整为先回收有状态服务，再在隔离 Compose 项目运行前端及机构浏览器组；每次环境重试等待 60 秒后重新核对内存、调用工作树和冻结镜像身份。质量输出生命周期模拟的全部场景通过。

此前候选分支 `codex/director-final` 在代码提交 `b9510c4a2e0791ac0d1442149ede2b52d082f5aa` 验收时保持干净。该提交同一归档 Full 的后端结构、canonical/provider authority、架构、Ruff、mypy（539 个源码文件）、3266 项后端单测与 golden、迁移和 `alembic check`、345 项数据库集成、16 项媒体资源、认证网关以及 45 项 LiteLLM 集成全部通过；前端 API 类型/格式/Lint/类型/构建/生产路由检查、845 项单测及 207 项 Chromium 功能和资源旅程也通过。1/30/100 镜头缓存切换 P95 分别为 43.0/73.6/76.0 ms。Full 摘要为 `tmp/quality-contract/df-quality-b9510c4a-full-7fee253356/summary.json`，日志为 `D:/dramaforge/tmp/director-1214-coord/director-final-full-b9510c4a.log`。
同一冻结代码候选 `b9510c4a` 于 2026-12-15 再执行未过滤 Full，归档输入 SHA-256 `319e99d6b48b474958596da6e3f854a8a799e638176a105ec524a65101db161b`。后端结构、canonical/provider authority、架构、Ruff、mypy、3266 项单测与 golden、345 项 PG/Redis/MinIO 集成、迁移与 `alembic check`、16 项媒体资源、认证网关及 45 项 LiteLLM 集成通过；前端 API 类型/格式/Lint/类型/构建/生产路由检查、845 项单测和 207 项 Chromium 用例通过。1/30/100 镜头 P95 为 35.3/51.8/67.7 ms。该次归档 Full 使用的后端、前端、代理镜像分别为 `sha256:5533868bdaed54c9d68a73f636f7fd5e9caba3f853c3ccffa33fad83d1504e28`、`sha256:a4d2b3fd93b4fd4d50cde000afb929035ec019a5fc05d37af0413c341a17d41a`、`sha256:96177141266c099a1c6db854983633d2b1e0cc10a66df0a7375f27df9a753551`。机构网络与低权数据库检查在此轮为 `not_run`；机构启动前两次内存探测为 1908/2026 MiB，均低于 2048 MiB，机构浏览器 0 项执行。Full 退出 75（`inconclusive`），资源回收为 0 容器、0 卷、0 网络。摘要为 `tmp/quality-contract/df-quality-b9510c4a-full-291e28065f/summary.json`，日志为 `D:/dramaforge/tmp/director-1214-coord/df-quality-b9510c4a-full-291e28065f.log`。此次起止工作树干净，运行结束 HEAD `c22e4abd`，OCI revision 为候选代码 `b9510c4a`。
使用相同 `b9510c4a` 代码与同一组 revision-labelled 镜像独立冒烟 `frontend/tests/institution/complete-film.spec.ts`，工作树起止 SHA 均为候选 SHA 且干净。两次启动前内存为 1105/1452 MiB，均低于门槛，服务、数据库角色检查与浏览器均未启动，0 项通过；专项退出 75（`inconclusive`），无本次资源残留。摘要为 `tmp/quality-contract/df-quality-b9510c4a-spec-c0610c250de3/summary.json`。因此这次专项仍未取得产品旅程结论。

`54f5e186` 修复了机构冒烟脚本的 CRLF 缺陷：PowerShell here-string 原样传给 Linux `sh -ec` 时，blob 参数尾部携带 CR（回车）字符，造成镜像内容匹配误报。生命周期回归在 Windows CRLF 脚本夹具上直接检查 shell 参数；修复前 `smoke-success` 失败，修复后 `backend/tests/unit/test_quality_output_lifecycle.ps1` 全部场景通过。提交包含脚本与回归，位于 `codex/director-final`。

该提交于 2026-12-15 的未过滤密封 Full 绑定候选及 OCI revision `54f5e1869cd30c07ad833723c64b8b5994e23938`，归档 SHA-256 `1bc408f7e7ea5fedacb080650b8e56782c04e5206ff6dfc700b2d888902e5538`。结构、canonical/provider authority、架构、Ruff、mypy（539 文件）、3266 项后端单测与 golden、迁移和 `alembic check`、345 项 PG/Redis/MinIO 集成、16 项媒体资源、认证网关 1 项、LiteLLM 45 项、前端 API/格式/Lint/类型/构建/路由、845 项单测及 207 项 Chromium 全部通过。1/30/100 镜头 P95 为 31.5/43.4/62.7 ms。机构内网和低权数据库检查因入口内存连续不足而未运行；两次为 1478/1977 MiB（门槛 2048 MiB），机构浏览器 0 项，故 Full 退出 75（`inconclusive`）。三张镜像 ID 分别为 `sha256:c1b0064a99e3fecbad472491bb455b924672e6a549b59c8bc424b5f26644f70c`、`sha256:03b88dde9fcb4de435a08e2f4daa8b589f012475257487060717d9faa907a222`、`sha256:e05fa44d6ed6c3c28b4010b883ef3871918e67ee0b3a19d780c7638861bf60f3`，均标记同一候选 revision。结束时资源为 0 容器、0 卷、0 网络。摘要 `tmp/quality-contract/df-quality-2380a9397714456e976923351518ba44/summary.json`；日志 `D:/dramaforge/tmp/director-1214-coord/director-final-full-54f5e186.log`。同候选 `complete-film.spec.ts` 专项随后使用上述三张精确 revision-labelled 镜像运行。两次机构入口分别为 2525/3057 MiB，内网检查和低权数据库角色检查均通过；服务启动后浏览器前探测为 1856/1919 MiB，低于 2048 MiB，浏览器 0 项执行。两轮退出均为环境不确定（75），清理退出 0，剩余容器、卷和网络均为 0。摘要 `tmp/quality-contract/df-quality-54f5e186-spec-98d7efa4ac71/summary.json`；日志 `D:/dramaforge/tmp/director-1214-coord/complete-film-54f5e186.log`。机构作品旅程尚无本候选通过证据。同候选再次复跑于 `df-quality-54f5e186-spec-3bd577598d63`，入口/浏览器前内存为 2905/1641 MiB，清理后第二次入口为 1684 MiB；机构内网和低权数据库检查通过、浏览器 0 项、退出 75，所有已拥有资源清理退出 0。摘要 `tmp/quality-contract/df-quality-54f5e186-spec-3bd577598d63/summary.json`；日志 `D:/dramaforge/tmp/director-1214-coord/complete-film-54f5e186-retry2.log`。'''
Full 最终退出 75（`inconclusive`）。机构内网与低权数据库角色通过，但两次 Chromium 启动探测分别为 1785 MiB、1591 MiB，低于 2048 MiB 门槛；浏览器 0 项执行，资源回收为 0 容器、0 卷、0 网络。以同一候选镜像单独运行 `complete-film.spec.ts` 也退出 75：两次机构入口为 2192/2157 MiB，服务启动后为 1580/1552 MiB，浏览器 0 项，资源清理通过。专项摘要为 `tmp/quality-contract/df-quality-b9510c4a-spec-016d1da2a53c/summary.json`，日志为 `D:/dramaforge/tmp/director-1214-coord/complete-film-final-b9510c4a.log`。此前 `af0ba667` 曾有 13 项机构浏览器旅程通过，但不是本最终 SHA，不能替代这里的机构结果。

外发与发布状态没有变化。2026-12-15 复核 PyPI：锁定 `orjson 3.12.0` 与当时最新 `3.13.0` 均报告相同 4 项 PYSEC（4403–4406）且未列修复版本；整锁依赖审计仍失败。配对复核意见仍未取得。此候选未推送或部署，远端 required checks、真实模型效果/付费调用、作品听感与人工签收、Owner 合并以及制品和安装验收均未完成。

本轮修复了浏览器夹具的轮次身份回执、记忆范围按钮尺寸和成片来源冻结。素材列表回执经哈希及成员许可重核后，冻结既有 `MediaContextSourceGrant`，供待确认方案和后续渲染使用。定向回归共 20 项通过，覆盖私有与公共素材的本地导出、冻结身份以及创作或导出许可撤回。

- 运行时候选 `6fb5855c` 的未过滤归档 Full 已执行，最终退出 75，结果为 `inconclusive`。结构、canonical/provider authority、架构、Ruff、mypy、API 生成、后端单测与 golden 3264 项、PG/Redis/MinIO 集成 333 项、迁移及 `alembic check`、媒体资源 16 项、认证网关 1 项和 LiteLLM 集成 45 项通过。摘要位于 `tmp/quality-contract/df-quality-6fb5855c-full-4d313d8623/summary.json`，总日志位于 `D:/dramaforge/tmp/director-1214-coord/director-final-full-6fb5855c.log`。
- 这次 Full 的前端组两次启动探测为 1424/1411 MiB，机构组两次入口探测为 1855/1875 MiB，均低于 2048 MiB 门槛，浏览器未启动。Full 起止提交均为上述 SHA，工作树起止均干净，镜像身份检查和资源回收通过，剩余容器、卷、网络均为 0。
- 运行时候选 `6fb5855c` 的 `complete-film.spec.ts` 专项退出 75。机构内网和低权数据库角色通过，首次进入机构服务时为 2142 MiB，浏览器启动前降至 541 MiB，重试入口为 948 MiB。摘要位于 `tmp/quality-contract/df-quality-6fb5855c-spec-64f450d357cb/summary.json`，清理退出 0。修复后的三类完整成片浏览器旅程仍待验证。
- 前端源码候选 `2e40c0d4` 的完整单测 842 项通过，`director-agent`、`director-workbench`、`web-workbench` 共 22 条浏览器回归在禁用重试时通过。该候选 Full 中机构旅程 10 项通过，三类成片旅程失败于待确认方案出现前，轮次记录为 `permission_denied`。其原始失败摘要保留于 `tmp/quality-contract/df-quality-f33422b0c4244f11a01a2de25f1d1e27/summary.json`。后续 PG 复现定位到 `RENDER_CONTEXT_SOURCE_UNAVAILABLE`，本轮来源冻结修复已在新候选验证。旧的产品失败与新的环境阻断分别保留原结果。
- 原候选 `70cdcbb7` 的 Full 摘要仍位于 `tmp/quality-contract/df-quality-70cdcbb7-full-d760b408/summary.json`，当次后端与集成阶段通过，浏览器受内存阻断。当前候选尚未取得一次完整 Full 通过记录。

2026-12-15，`bb920028` 的灯会日期、单集对白与在制改稿三组 PG/Redis/MinIO 回归共 10 项通过，Alembic upgrade/check 通过。新增灯会回归的 Ruff 与源码结构检查通过。使用独立 Compose project `df-quality-director-722e001885`，后端质量镜像为 `sha256:34ed768b9687e3846845978b048e57ff669e742563066b0e1d899fbfe7607e20`。日志为 `D:/dramaforge/tmp/director-1214-coord/festival-integrated-bb920028.log`，结束后容器、卷、网络均为 0。

灯会旅程已覆盖两份日期冲突资料、用户纠正及宣传重点选择，正式 ScriptDocument 和 SRT 使用修订公告的正月十五，两份资料均保留来源边。原 MP4/SRT 交付后只修改片尾字幕再导出，原导出仍按原身份与哈希回读，媒体 Provider Create 为 0，两次本地 final_film.compose 成功。该结果来自真实隔离 API、PG、对象存储和 Worker 的合成回归，机构浏览器旅程仍待执行。

`3aea7fa5` 于 2026-12-15 再次执行 `complete-film.spec.ts` 专项，机构内网与低权数据库检查通过。首次机构入口为 2995 MiB，服务启动后的浏览器前探测为 684 MiB，重试入口为 1026 MiB，仍未达到 2048 MiB 门槛。浏览器 0 项执行，退出 75，清理退出 0，起止 HEAD 相同且工作树干净。摘要为 `tmp/quality-contract/df-quality-3aea7fa5-spec-124dfc20a379/summary.json`，日志为 `D:/dramaforge/tmp/director-1214-coord/complete-film-resume-3aea7fa5.log`。此前专项摘要保留于 `tmp/quality-contract/df-quality-3aea7fa5-spec-bad9b3c42115/summary.json`。

执行方案 F 的单集配音链路已补齐。完整方案的语音生成槽冻结对白、说话角色 AssetVersion、Binding、音色、语速与外发决定，新增操作计入原目标累计上限。生成沿既有 voice NodeRun、ProviderOperation 和 Audio Artifact 执行，采用回执在 Save 前绑定时间线。发送前复核当前计划、镜头、角色、来源与目的地，原未结束及未知提交占用镜头语音范围。语音值对象与各调用方统一使用 shared 层。

本轮工作区分组回归中，配音与许可音轨 9 项 PG 用例通过，随后扩大到单集对白、在制改稿和分集交付的 22 项 PG 回归通过，Alembic upgrade/check 通过。单集样例证明确认前 0 次、确认后指定角色新增 1 次语音请求，解码 MP4 的两段信号及 SRT 与修订对白对应。另一角色原音轨、画面和旧导出保持原身份可回读，后续目标仅改字幕可以沿用新音轨再次交付。发送前 Binding、说话角色、暂停、过期决定及本次或其他原任务的未知提交回归通过。PG 日志为 `D:/dramaforge/tmp/director-1214-coord/director-voice-pg-regression.log`，结束后容器、卷、网络均为 0。

受影响后端单测 147 项、前端方案卡片 10 项通过，前端 build、Ruff、mypy 539 个源码文件、源码结构及架构导入门通过。以上为实现期间分组证据，镜像及源码范围按各日志核对。`18173bde` 已整合到主候选，干净候选的机构浏览器专项与未过滤 Full 待集中执行。合成语音与技术交付证据继续与真实模型效果、作品听感和人工评审分别核对。

本轮尝试联系 Owner 指定的配对 Chat 时，安全连接启动超时，未取得新的配对决定。连接配置保持原状态，机构浏览器环境结果继续保留。

配音后续回归 8 项 PG 与 11 项前端方案卡片用例通过。新增覆盖实际配音 3 秒、原画面 2 秒时等待调整片段方案，原音频产物继续保留，Save 与 Export 均未发生。前端在制作步骤和流程中显示具体调整原因。日志为 `D:/dramaforge/tmp/director-1214-coord/director-voice-duration-pg.log` 和 `director-voice-duration-frontend.log`。

`52bcb7d4` 的机构专项退出 75，内网与低权数据库检查通过。机构入口可用内存为 3646 MiB，服务启动后为 1142 MiB，重试入口为 1737 MiB，浏览器执行 0 项。起止候选与干净状态核对通过，资源回收通过，摘要为 `tmp/quality-contract/df-quality-52bcb7d4-spec-dbe069e55882/summary.json`。本轮配对工具再次检查时安全连接启动失败，未取得新意见。本地修复与完整门继续执行。

2026-12-15 按当前 CI 命令在 `python:3.14-slim-bookworm` 容器完成 Python 整锁依赖审计，退出 1，报告 `orjson 3.12.0` 的 PYSEC-2026-4403 至 4406，修复版本列为空。日志为 `D:/dramaforge/tmp/director-1214-coord/python-audit-resume-bb920028.log`。此前读取的 `3.12.0` 与 `3.13.0` 上游元数据保存在 `D:/dramaforge/tmp/director-1214-coord/orjson-upstream-current.json`。发布阻塞保留，未采用安全例外。真实模型效果、作品观感、目标实例交接及发布按各自授权和验收要求继续推进。

#### 2026-12-16 最终候选 `5c969e85` 完整 Full 通过

修复后失败镜头跳转用例重复 30/30 通过；本地进度 E2E 文件 5/5、ESLint、Prettier 通过。随后在冻结候选 `5c969e8565b005082a3b221599d7d3bb2cd4da7b` 上完成未过滤密封 Full：后端结构、canonical/provider authority、架构、Ruff、mypy、3269 项后端单测与 golden、345 项 PG/Redis/MinIO 集成、迁移与 `alembic check`、16 项媒体资源、认证网关 1 项、LiteLLM 集成 45 项、前端检查及 845 项单测均通过；前端 Chromium 207/207、机构浏览器 13/13 通过。机构内网与低权数据库检查通过。

摘要 `tmp/quality-contract/df-quality-4b1edd2941394719a118221203700579/summary.json` 记录 outcome `passed`、最终退出码 0、耗时 3753.33 秒。归档输入、OCI revision、起止 HEAD 均对应同一候选，起止工作树均干净；Full 清理后容器、卷、网络均为 0。机构浏览器前内存为 2297 MiB，高于 2048 MiB 门槛；`dsh web` 关闭后没有再阻断浏览器阶段。

此前记录的 `orjson` 公告由 `fa79f4cc` 的 `meteorjson` 替换处理；候选与远端 `dev` 的 `backend/pyproject.toml`、`backend/uv.lock` 完全一致。PR #90 的 `python-dependencies` 检查通过并报告 `No known vulnerabilities found`。截至复核，远端 `dev` 与 PR #90 仍为 `e410f3c2c8e0ee9130246d4ee9c7e14f4e769d4d`，PR OPEN/BLOCKED。其 `container-gates` 在 LiteLLM 集成阶段因未拉取锁定的 LiteLLM 镜像而失败；本地 Full 的 `image_pull` 与 LiteLLM 阶段均通过。最终候选尚未推送或合入，不能将本地通过记为远端 CI 通过。
### Director 机构版源码候选 `codex/director-candidate`

候选基于 `6a3cb51b`。本地提交已整合 ZCode 原工作树的 36 个修改文件和 4 个新文件，保留原工作树。
本批加入范围记忆、受限问答与恢复、资料和素材续页、按连接声明的独立并行读，以及三类作品的合成改稿检查。
质量脚本的冷启动、镜像身份和清理归属已通过本机模拟生命周期测试。合成并行读每种情形预热 2 次、计入 30 次，三项固定延迟读取的工具阶段 P95 从 37.35 ms 降到 12.90 ms，每轮模型请求和预检均为 2 次。该测量不含真实模型、网络、数据库和工作队列。

当前尚无本分支同一冻结提交的完整质量门通过记录。2026-12-14 复核 PyPI，锁定的 `orjson 3.12.0` 与 `3.13.0` 均列出 PYSEC-2026-4403 至 4406，未标明修复版本。本机依赖审计容器安装 `uv` 时失败，未完成整份锁文件审计。发布阻塞保留，未采用安全例外。

### 集成候选 `3159e504`（2026-12-13 复核）

- `3a8eee7a` 的密封 Full 退出 75（不确定）：后端单测 3102 项、PG 集成 318 项、媒体 16 项、
  认证网关 1 项和 LiteLLM 45 项通过；两个浏览器组因宿主可用内存低于 2048 MiB 未启动，
  容器、卷、网络回收为 0。原件为 `tmp/quality-contract/df-quality-postmerge/summary.json`。
- 前端浏览器组补验：`3a8eee7a` 上 `professional-edit.spec.ts` 一项失败（205 通过、1 失败）；
  `3159e504` 的后端与 `3a8eee7a` 同源，只改一行前端，同组 206 项通过，含 1/30/100 镜资源场景，
  本机缓存切换 P95 为 32.7/84.6/72.7 ms，原 200ms 门未改。
- **机构浏览器旅程在集成候选上尚未运行。** 三次补验都在浏览器启动前被内存保护拦下，
  记为不确定；这是环境结果，不是通过，也不是产品失败。前两次启动前可用内存为 1449/1447 与
  1236 MiB，原件为 `tmp/quality-contract/df-quality-postmerge-browser-493c9517` 与
  `df-quality-postmerge-final-f1c50879` 下的 `summary.json`。第三次（同日 23:45）以
  `run_institution_checks.ps1 -Spec complete-film` 在可用 3432 MiB 时启动：状态服务、机构
  内部网络、bootstrap、upstream、Proxy、网关、机构启动和数据库角色 8 个阶段通过，浏览器探测时
  可用内存为 661 MiB，自动重试在启动前为 1147 MiB，均低于 2048 MiB 门槛，0 项通过、退出 75，
  资源回收为 0，其余规格未运行。原件为
  `tmp/quality-contract/df-quality-3159e504-spec-a2444d4215e2` 下的 `summary.json`：它由修正前的
  运行器产出，顶层 `product_checks` 把最后一次未启动的尝试记为 `not_run`，已通过的阶段见
  `attempts[0].stages`。
- `dev -> main` 的 PR #90 在 `c77cefce` 上被两项必需检查阻断：
  `container-gates` 在质量输出生命周期隔离测试处失败，完整容器门未启动（运行器 `e27774ab`
  新增本次运行的唯一镜像标签后测试未同步，两者已重新对齐，远端结果以推送后的实际运行为准）；
  `python-dependencies` 报告锁定的 `orjson 3.12.0` 有 4 条 PYSEC 公告，PyPI 最新版 `3.13.0`
  仍在受影响范围内，当前没有可升级的修复版本。

### `dev` 在 `6a3cb51b` 的 CI 实况（2026-12-14 读取）

PR #90 的合并引用在 `6a3cb51b` 上触发
[CI 49134397283](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/49134397283)：

- 质量输出生命周期隔离测试全部通过，`e27774ab` 的标签对齐已生效；后端单测 3102 项、
  PostgreSQL 集成 318 项、前端单测 814 项、Chromium 205 项和媒体资源 16 项通过。浏览器有 1 项
  flaky：`professional-manual.spec.ts:107`（镜头预检抽屉返回焦点）首次 `toBeFocused()`
  未通过，按既有一次重试策略通过，原因未确定。
- **`auth_gateway` 阶段失败，`litellm_integration` 与机构浏览器旅程未执行。** 运行器以
  `--pull never` 启动网关，而此前没有任何步骤拉取 `nginxinc/nginx-unprivileged:1.31.5-alpine`
  （LiteLLM 阶段的 Proxy 与数据库镜像同理），全新运行器上整门必然在此失败；这是编排缺陷，
  不是产品检查失败。修复为在有状态依赖就绪后增加一次 `image_pull` 阶段，并由生命周期测试
  断言其位置（见 [DEVELOPMENT](../DEVELOPMENT.md)）。修复已在本地候选提交，远端结果仍以上述失败为准。

以上是本机分组结果与远端实况，不合并为一次 Full。

### `86ef5113` 的记录

- `86ef5113` 的[完整 CI](https://github.com/zwb2002-yjy/dramaforge-p0/actions/runs/47029878530)
  已成功完成后端单测、PG、前端单测、浏览器、媒体、网关、LiteLLM 与 11 条机构旅程检查，
  Linux 产物及容器/卷清理通过；适用的策略、安全与依赖检查通过。
- 浏览器结果为 249 passed、1 flaky：镜头预检抽屉的焦点恢复用例首次断言超时，
  按既有一次重试策略通过。当前证据未确定该次失焦原因，不宣称零重试或归因到产品、环境。
  另一个已确认的授权测试夹具竞态已在 `86ef5113` 修正，关闭重试重复三次通过，拒绝断言与超时未放宽。
- 三类作品已有真实 API / Worker / PG / MinIO / FFmpeg 页面旅程与 MP4/SRT 检查；
  当前机构旅程使用合成模型上游，不证明真实模型创作质量。
- 在制改稿、来源撤权与跨集交付的具体候选、覆盖范围和原件路径保留在
  [TEST_EVIDENCE](TEST_EVIDENCE.md)。历史修复流水通过该页及 Git 追溯。
- 原 200ms 性能门保持不变。当前 Linux CI 的 1/30/100 镜头场景均通过；本机在
  `0054b85e`、Chromium 158.0.8127.36 下以原用例测得 P95 为 22.4/112.5/100.1ms，
  入口可用内存为 2695 MiB，三档均通过。此后至 `86ef5113` 仅调整上述授权测试夹具，
  产品源码、依赖和性能用例均未改变。本机旧候选的失败记录不改写为通过，也不以 Linux 结果替代本机结果。

业务完成条件只维护在 [PHASE_GATES](PHASE_GATES.md)，实施顺序见
[MASTER_EXECUTION_PLAN](MASTER_EXECUTION_PLAN.md)，验证选择与资源生命周期见
[DEVELOPMENT](../DEVELOPMENT.md)。日常修改的定向结果记录在任务对话，不重复抄写逐轮流水。

## 上次记录的运行身份

本次复核了 8080 实例的容器身份、运行状态与健康入口；其余环境仍为既有记录，
启动、恢复或升级前须重新核对实际进程与容器身份。

| 对象 | 上次已记录事实 |
|---|---|
| 8080 主工作台 | 前端 `79d82082`，API/Worker `ff5aa7df`，迁移 `20261125_0140`。没有本页新版候选的部署验收记录 |
| 61957 演示工作区 | 已暂停；原前端 `79d82082`、后端 `9f5743b6`，使用模型替身。原记录保留容器、卷、媒体与恢复包 |
| 61955 / 61954 旧试用及 df-d8-fixed 验证 PG | 原清理记录为停止，未据此删除数据卷；是否仍存在或已被其他任务处置须重新核对 |

现用实例配置及回退入口为 `D:/DramaForge-Independent-0.1.0-ui`。
本页整理不改变任何运行实例、数据、历史证据或本地资源的保留状态。
本次验收按 Owner 授权临停后，已恢复 8080 实例原来运行的同一批容器，健康入口返回 200；
没有将当前源码部署到该实例，也没有新增真实 Provider Create 或真实模型效果签收。

## 本次收口与后续验收

`86ef5113` 的收口已完成：附件核实确认的代码缺口、相关调用方回归、该冻结候选的完整质量门及
本机原性能门。同一候选的技术验证包括方案确认、持续执行、可播放交付，以及改稿、控制、来源撤权与恢复边界；
其合成上游证据不替代真实模型效果、作品观感或新部署实例的验收。集成候选 `3159e504` 与
`6a3cb51b` 的未完成项（机构浏览器旅程、完整 Full、PR #90 的必需检查）见上文，
不随 `86ef5113` 的结论放行。

后续由 Owner 在当前明确授权的模型、来源用途和操作上限内启动真实效果验收；
选定版本的部署及目标实例验证、作品签收和发布仍分别确认，不由本次代码验收自动触发。

## 授权边界

完整计划的确认只覆盖明确列出的动作、模型、来源用途和操作上限，不扩大为任意新生成。
旧 Run、旧计划、历史 DeepSeek 调用、环境重启和资源清理记录不自动授权本次新增操作。

原记录中真实外发“暂停到来源整项复核”的限制未由本页解除。
新增付费 Provider Create 仍须当前具体方案、预览身份和操作上限授权；
已提交、可能计费或 unknown_submission 只核对与恢复原任务，不重提交。
现用工作台、用户数据和历史资源不用于测试重置。
