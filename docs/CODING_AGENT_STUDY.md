# Coding Agent 评测与复核手册

研究目录为 `evals/study-v5`。先看[中文结案报告](../output/study-v5/report.md)、[预登记](../evals/study-v5/preregistration.md)、[工作台](STUDY_WORKBENCH.md)和[统计口径](../evals/study-v5/statistics.md)。以下 PowerShell 命令均在仓库根目录执行。旧批次与本研究分开保管。

**本次已结案。** 76 个登记槽位已全部完成，无待恢复试次。三个候选均未通过筛选，消融、正式和独立工单的模型执行没有启动。下方恢复流程供审计实际操作使用，已结案的宿主会拒绝重启。

## 哪些操作不使用模型

|操作|作用及限制|
|---|---|
|`verify.py`|只读重算已公布的每份试次，从冻结日程、源文件、HTTPS 账本、补丁、独立评分直到工作台。未完成批次必须显式指定 `--published-only`。|
|`verify_exports.py`|在临时工程以拒绝模型调用的传输启动进程内服务，读取真实公开结果，逐项核对接口、Markdown、CSV、JSON 与原件。只在没有正在执行或待解封试次时运行。|
|`check_resume.py`|只读核对开发期的已发送、已收齐和剩余槽位、暂停状态及归档。不会测试凭据或解除暂停。|
|`analysis_report.py`、`diagnostics.py`|重建指定公开批次的统计和诊断文件，写入 `output/study-v5/<阶段>/`。未启动项保留在统计主表。诊断只列实跑项。|
| `replay_checks.py H1 H2 H3` |从候选差异归档提取专项测试，与 H0 公共测试夹具组合，在短路径临时工程分进程对照 H0 和候选源码。仅执行离线用例并写入受限 QA 日志。|
|`fixture_service.py`|[在隔离工程验收浏览器](../evals/study-v5/ui-check.md)，只使用合成数据。|
|`prepare.py preflight`、`ticket_prepare.py`|容器预检，可能下载镜像和写证书。此研究已封存，无需重新准备。|
|`batches.py register`、`capture`、`seal`|更改实验登记或新增快照。已有阶段禁止二次登记。|
|`dispatch.py finish`、`unseal`|改变结案或解封状态。只用于全量收齐并完成决策后。未通过开发筛选时不登记盲测，不能用解封命令结束中断的研究。|

```powershell
.venv/Scripts/python.exe -I -B -X utf8 evals/study-v5/verify_exports.py
.venv/Scripts/python.exe -I -B -X utf8 evals/study-v5/check_resume.py
.venv/Scripts/python.exe -I -B -X utf8 evals/study-v5/verify.py dev3
.venv/Scripts/python.exe -I -B -X utf8 evals/study-v5/analysis_report.py dev3
.venv/Scripts/python.exe -I -B -X utf8 evals/study-v5/diagnostics.py dev3
```

每个批次的 `analysis.csv` 包含已登记的全部槽位，`started=False` 的空值不计作失败。`comparisons.csv` 按题、版本和轮次配对。`review.md` 与 `failure-attribution.csv` 为人工复核，自动统计不会改写。M 的四次失败见校准复核表。对每个候选，检查 `Hn-changes.json` 及本机 `.runtime/study-v5/differences/Hn/` 中的前后内容和差异。

## 哪些操作会真实发单

仅本地授权宿主 `.runtime/study-v5/launch.cjs` 通过桌面端读取原 ECNU 加密连接，使用匿名管道将凭据交给 `dispatch.py <批次>` 和工作进程。不要把凭据写进参数、文件、仓库或聊天。不能做登记外的连通性试跑。调用方仅选择已登记且未完成的当前阶段，单次启动会依次执行该阶段所有待执行槽位。不要并行启动第二个宿主。

发生 401 或 403、连续限流、磁盘余量低于 10 GiB、协议漂移、清理或评分异常时保留现场，先查账本。人工暂停只控制新任务派发，不能撤销安全停机。历史断点见[第三轮中断记录](../output/study-v5/dev3/interruption.md)。

1. 核对实验批准范围、原 ECNU 连接和停机原因，先用上述只读命令确认已发请求、评分和暂停标记。出现未知状态时逐份核查原始文件。严禁清空账本、重跑或改登记。评分器故障只能重评指纹相同的原补丁。
2. 确认原因已解决后，保留原始安全标记的时间和副本，由研究负责人把该标记在原目录内改名归档，不能借此解除其他手工暂停。没有凭据恢复确认时保持停机。核对 Docker、C/D 盘余量和后台负载。若镜像已回收，宿主只在需要时按预检身份获取。
3. 下例会**真实调用 ECNU**，仅供恢复已批准的第三轮。会跳过已有终态的槽位。即使工作区的默认运行逻辑已回到 H0，实验仍分别从 H0、H3 的冻结目录运行。

```powershell
$experiment = Start-Process -FilePath (Resolve-Path 'desktop/node_modules/electron/dist/electron.exe').Path -ArgumentList '.runtime/study-v5/launch.cjs','dev3' -WindowStyle Hidden -Wait -PassThru
$experiment.ExitCode
Get-Content .runtime/study-v5/dev3.log -Tail 5
```

4. 同时核对退出码、活动进程、`published.json` 状态、`verify.py dev3` 全量回执和清理结果。仅进程退出不能认定完成。若又触发安全条件，立即停机。不得清理他人镜像、容器、卷和缓存。
5. 完成 12 对后按[本轮判据](../evals/study-v5/dev3.md)决定。前两项已撤回，若仅第三项进入消融，使用与 H3 和 H0 各自完全一致的 Full 与 Drop3 快照。预选 6 题每组各 2 次，共 24 次。若无合格候选，按约定交付负结果，保留 H0，保护正式集和独立工单。
6. 仅在候选通过筛选、完成消融且确定 Hstar 后登记正式组。冻结模型、执行和评分代码，两批完成前只能查询运行健康和预算。正式 28 题三组首试共 84 次，4 题每组再跑 2 次共 24 次，另有 12 道独立工单两组共 24 次。正式和工单全部结束后统一解封。不得回看结果后修改实现并重复使用相同正式集。

独立工单容器预检使用的 Linux 镜像为 `python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`。如进入工单期，按此摘要获取并核对本地镜像 ID 与 `ticket-plan.json` 一致。不要用漂移的最新标签替代。按本轮新增且无占用的原则回收。

## 原件与访问范围

- 本机 `.runtime/study-v5/` 存放授权原文、H0 的完整清单和归档、H1 至 H3 快照、原始批次登记及按 SHA-256 存放的驱动。独立工单题面、测试和参考解不随报告导出。
- 从统计明细的 `run` 找到 `trials/<run>/`。其中 `requests.jsonl` 是宿主发单和回执证据，`worker.json` 绑定执行器、源码和报告标识，`result.json` 是交叉核对后的终态。内部组事件在 `r/<run>/events.jsonl`，原始报告、M 的独立轨迹和补丁在 `r/.evaluations/<报告标识>/`，验收证据在该目录的 `grades/<run>/`。
- 历史 H0 引擎将注入的传输标作 `scripted`。这里按宿主真实 HTTPS 发送记录、目标和对端证书、生成序号、用量、运行及评分交叉验证。原标志完整保留。离线替身和容器预检不进入实跑表。
- 可公开的是白名单试次摘要，不能外传宿主原件、凭据、轨迹正文、仓库代码和隐藏答案。资料留在本地，未向公共榜单提交。

