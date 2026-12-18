# AgentHarness 独立基线

本轮已于 2026 年 12 月 13 日结案。见本机[结案报告](../../output/baseline-v1/report.md)、[结果页](../../output/baseline-v1/index.html)和[逐次数据](../../output/baseline-v1/results.csv)。输出目录不纳入版本控制，原始公告位于本目录。

本轮按 [预登记](preregistration.md) 单独签发。上轮开发实验保留原有结论，没有候选入选。这里比较冻结 H0 与 mini-SWE-agent 2.4.6，用同一 ECNU 模型跑 28 道正式题和 4 道追加复测，另有 H0 单独处理的 12 张工单。独立基线不计入上轮 76 次，也不以这些题调优。

## 记录与口径

- [协议](protocol.json) 固定题号、种子和限额，[签发清单](seal.json) 固定执行器、宿主和调度驱动。运行时原件和发送账本保存在本机 `.runtime/baseline-v1`，不外发。
- [公告](published.json) 在两阶段全部检查完之前只显示进度。运行中精确调用数以每个请求账本的 started 记录为准，预计每 10 秒更新一次公告。正式题 72 次包括首试 56 次和额外 16 次。工单有 12 次。finished 表示已有终态，包括无可用评分的中断项。
- 首试率以每组全部启动的 28 题为分母。独立评分通过且执行器原生正常结束才计交付。胜负平和差值区间只用双方均有判定的首试。复测不作为新题计入。工单不参与仓库排名。
- 原桌面实验页固定为上轮三组协议。本轮采用独立的脱敏 HTML、CSV、JSON、Markdown 和配对分析，未修改产品接口、前端与运行核心。

## 主机中断与恢复

第 17 个题组两臂执行时主机中断。公告当时记录了 998 个请求。重启后，从完整账本恢复到 1,007 个，其中前 32 份普通回执占 944 个，余下 63 个为两份中断记录。M 有 31 条发送与响应头、30 条完整落盘回复，H0 有 32 条发送与响应头、32 条落盘回复。均无最终补丁或官方评分。中断现场挂载、容器及原件摘要另存于本机。经用户明确批准，只有未启动的 50 项可续跑。

[中断核验器](interruption.py) 仅对两条已锁定的运行号核验发送账本、轨迹、预检、报告和缺少终态的状态。两份记录均标为 `host_interrupted` 和基础设施中断，保持未评分。不伪造 worker.json，不从中间目录提取补丁，不重发，不据此推算模型成功率。耗时、工具数和可见 token 仅为下限。其余 82 次均按原回执流程重建比对。登记后不再修改该核验器。

`interruption.py check` 仅在事故边界检查，`interruption.py register` 是一次性的离线登记，已执行。原封存调度器没有中断回执分支，收尾改用本目录的独立核验器。任何未收齐、安全暂停、原件不匹配都会阻止解封。

## 执行和复核

仓库根目录下，以下三条只跑合成测试，不调用模型、真实题库或 Docker。

```powershell
.venv/Scripts/python.exe -I -B -X utf8 evals/baseline-v1/test_analysis.py
.venv/Scripts/python.exe -I -B -X utf8 evals/baseline-v1/test_export.py
.venv/Scripts/python.exe -B -X utf8 -m pytest -q -p no:cacheprovider evals/baseline-v1/test_ticket_binding.py
```

会调用真实模型的入口仅用于运行期。通过本机 Electron 启动器 `.runtime/baseline-v1/launch.cjs` 传入阶段 `formal` 或 `tickets`。前者终结后才允许后者。启动器从原生已配置的 ECNU 连接通过匿名管道传入凭据，不接受命令行密钥。原协议已签发，不能再次 seal。调度器发现已发单但没有终态的项会停止。恢复前先核对进程、试次目录、暂停原因与镜像归属。禁止直接删除账本或清空试次目录。

以下命令不调用模型。所有记录到齐后只执行一次 `interruption.py unseal`，随后可重复运行下列命令。复核依赖本机原件，明细和页面写入 `output/baseline-v1`。

```powershell
.venv/Scripts/python.exe -I -B -X utf8 evals/baseline-v1/interruption.py verify
.venv/Scripts/python.exe -I -B -X utf8 evals/baseline-v1/export.py
.venv/Scripts/python.exe -I -B -X utf8 evals/baseline-v1/analysis.py formal
.venv/Scripts/python.exe -I -B -X utf8 evals/baseline-v1/analysis.py tickets
.venv/Scripts/python.exe -B -X utf8 evals/baseline-v1/report_view.py
```

