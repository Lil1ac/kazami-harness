# 固定基线与聚类自进化对照

[预登记方案](preregistration.md)规定了题单、筛选条件、停止规则和报告指标。A 使用固定基线，C 从失败簇生成策略，定版后两组在相同的 24 道留出题上逐题配对。C−A 反映整套方案的效果，无法单独估计聚类贡献。

工作台的「评测 → 工单回放 → 自进化」只读展示进度和最终报告。研究不改变任何项目的生效策略。终测前不公开部分成绩。

## 本机状态与证据

- 本次 Django 研究使用 SWE-bench Verified 快照。开发 12 题的基线已经封存，24 道留出题另行预检和授权。不得替换缺失的题目或重复采集基线。
- 题单在 `output/evolution-v1/selection.json`，工作台公告在 `evals/evolution-v1/published.json`。完整终测后只导出脱敏的 `output/evolution-v1/report.{md,json,csv}`。
- 私有研究目录为 `.runtime/evolution-v1/`，含隐藏评分材料和逐次账本，不得上传或发送给模型。早期两题及其独立快照保留在 `study/` 和 `before-ecnu-service-v2/`。12 题原件在 `study-service/`，修订前的登记文件在 `before-ac/`。上述目录保持只读。
- 原 A/C 目录 `study-ac/` 和修订前快照 `before-reserve/` 保持只读。同档补位后的 `study-ac-revised/` 已暂停，`before-structured/` 保存中断原件。`study-structured/` 在首代第五题触发测试文件保护后封存，`before-round-recovery/` 保存原件与摘要。从 `study-rounds/` 独立签发第二代，任何旧签发都不能用于启动新请求。按原运行号、签发协议、证书和评分回执逐题导入，核对聚类、成本及原账本摘要。接续证明仅说明数据来源，不能授权模型调用。

## 离线验收

在仓库根目录执行。只读核验依赖本机私有基线，合成演练可单独执行。两者均不调用在线服务。

```powershell
$python = '.\.venv\Scripts\python.exe'
$study = '.\evals\evolution-v1\run.py'
& $python -B evals/evolution-v1/continuation.py --check
& $python -B $study status
& $python -B $study simulate
```

仅首次建立修订目录时，在全部题位取得证书后使用 `continuation.py --apply` 锁定 `output/evolution-v1/selection-ac.json` 并导入空目录。目录已有账本时禁止再次导入。锁定前先用 `--check` 核对原件，锁定后再用 `status` 盘点。

### 漏标核验与同档补位

仅限[预登记的漏标修订](preregistration.md)范围。留出题出现 `invalid_case` 时，须先检查两份原始输出、官方计分集合、补丁、镜像与报告。确认漏标后执行 `& $python -B evals/evolution-v1/replacements.py --case $caseId --report $reportId`。脚本仅在本机核对证据，按原排序自动冻结首个同档候补，不接受手选候补，也不启动镜像或模型。原报告和追加的 `replacements/` 凭证都要保留。每次重读题单均核对补位顺序和证据指纹。候补仍需双向预检通过，额外预检总量不超过 4 道。

`simulate` 使用虚构题与预设回执。第三代候选重复，实际为 12 个开发基线试次、48 个开发配对试次、48 个留出试次，共 108 次任务和 3 次提议。模拟公告和三种报告只写入 `output/evolution-v1/offline/`，不能作为实际收益。构建前端后可用 `& $python -B -m tests.helpers.serve_evolution_fixture --offline-study` 查看模拟报告。

## 另行授权的真实阶段

以下步骤涉及镜像下载、本地预检或真实请求。先核对 Docker 和工作盘空间，取得相应授权再执行。单题准备示例为 `& $python -B evals/evolution-v1/prepare.py --pull --split test --limit 1`。双向预检必须确认原版失败、参考修复通过。完整阶段需全部 36 题的有效证书和本地镜像。

C 最多三代，每代提议最多纠错一次，分别预留和结算。第一代直接用于真实提议验收。`screen-N.json` 保存去重及回放，只有命中开发失败轨迹才执行 12 对父策略和候选。没有入选策略就停止。留出集按 AC、CA 交替。连同已封存的基线，最多 132 次任务。按已批准的累计请求数、已知 token 停止线、累计试次秒数和积分上限预览。累计预算从 680 次请求、10,901,998 Token、7,094.377 秒和 259.760832 点起算。已含 12 题基线、旧版两次失败提议、留出首题 A 的 27 次请求及第一代的全部费用。首题必须在 C 定版后从封存工作树离线补评，不得重新请求模型。补评不能恢复正常交付状态。

开发中任一方触碰受保护测试，须先完整核对评分及回执。本代在该试次停止，计入实际执行与费用，整代均不择优，不增加连续未提升次数。工作台展示淘汰代次、违规方和本代费用。下一代只能获得匿名原因和复现约束。留出阶段仍严格阻断。首代为 10 次开发执行，合计 167.254304 点（已包含本代两笔提议请求），不再补跑。后续只允许第二、三代，未产生合格策略则不再消耗留出预算。

```powershell
$limits = @('--calls', $calls, '--tokens', $tokens, '--seconds', $seconds, '--credits', $credits)
& $python -B $study plan --stage full @limits
```

核对题单、代码摘要、服务端点、发送内容及预算。只有得到确认后，才在该进程提供 `CHATECNU_API_KEY`，确认摘要存入 `$approvedDigest`。密钥不得出现在命令行。模型仅接收匿名提议摘要、公开题面和必要仓库内容。

```powershell
& $python -B $study run --stage full @limits --confirm $approvedDigest
```

运行时可在另一个终端执行 `& .\.venv\Scripts\python.exe -B evals/evolution-v1/run.py pause` 请求在试次间暂停。当前试次可能继续产生费用。人工暂停后用已签发命令加 `--resume` 恢复。基线封存后的等待授权无需该参数。未决预留、证书变化、未知模型名或原件异常时禁止重发，保留现场。
