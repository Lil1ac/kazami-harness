# 仓库修复离线验收

改动前的干净工作树为 `cad94284aca17685b1bbf41812d5b9b7657591b3`。基线归档保存在 `.runtime/hv3/baseline/AgentHarness.zip`，SHA-256 为 `199414d634ff7eaec6d87839801caa2c7ba0b6484b8172008a0d378996433e54`。可从 Git 重建。[冻结协议](protocol.json)

新题单来自已校验的 SWE-bench Verified 500 题快照。排除历史已暴露的 128 题，按仓库和仓库内难度从 372 题中确定性抽取 20 题。宿主在选题后才物化评分记录。开发验收只用已公开的开发题。脚本仅提供封存和离线流程，付费预算须在正式运行前单独确认。

## 运行方式

在仓库根目录使用 PowerShell。冻结脚本重放时校验已有原件，离线验收每次写入新的证据目录。

```powershell
.runtime/swe-env/Scripts/python.exe evals/repository-recovery/freeze.py D:/Codex/Downloads/swe-fixed-verified.parquet
.venv/Scripts/python.exe evals/repository-recovery/offline.py
```

离线流程依赖本机已缓存的 Django 开发题镜像、上轮的环境预检记录、开发用例和已知补丁。运行结束时打印本次 `receipt.json` 的路径。旁边的 `submitted.patch` 是实际送评补丁，`official/official.json` 和 `official/test_output.txt` 是独立评分器的原件。

## 验收条件

| 检查 | 通过条件 |
|---|---|
| 命令超时 | 断网容器中的长命令返回部分输出和末尾日志，旧进程消失。新命令读到原有的跟踪文件、未跟踪文件和临时文件，原命令只启动一次。 |
| 整体截止和清理失败 | 保留原绝对期限。截止、取消或无法确认清理时停止。宿主无法启动 Docker 和工具内部异常单独归因，两组按同一标准判断对照有效性。 |
| 复现 | 脚本通过实际后台修改页检查可编辑和只读字段。原版出现两个错误，已知部分修复只修复第一个。通过 HTTP 状态、真实路由和响应正文核对结果。 |
| 重用 | 重复登记同一试次内的同一脚本字节复用失败基线。登记改动后的脚本会废弃旧的候选证明。带相对路径登记的辅助脚本单独计入进展。 |
| 交付 | 明确选择文件，在干净镜像上重跑冻结脚本。已验证候选再发生变化时，旧回执失效，正常收尾可在剩余期限内自行复验。最终用送评补丁 SHA-256 对应回执。 |
| 页面与评分 | 评测页显示恢复、基线复用、实际观察及分阶段的执行请求。最后的独立评分和下载的补丁均可核对原件。 |

独立评分通过可用于证明评测链路能识别正确修复。自主修复效果须由冻结的新题单另行评测。

## 暂停期间检查模型连接

在仓库根目录执行以下命令。第一条复查首题旧、新两组使用过的直连路径，第二条检查 Windows 已启用的本机回环代理。两条都在对应组的工作进程里对冻结的 HTTPS 入口发送一次匿名空 JSON，预期收到 HTTP 401。回执保存到 `.runtime/hv3/connection-checks/<题号>/<组别>/`。把最后一个参数换成 `baseline` 或 `mini` 可以检查另外两组。

```powershell
.venv/Scripts/python.exe evals/repository-recovery/run.py network scikit-learn__scikit-learn-10844 candidate
.venv/Scripts/python.exe evals/repository-recovery/run.py network-system scikit-learn__scikit-learn-10844 candidate
```

续跑的三个组使用用户批准且记录在 `.runtime/hv3/proxy-resume/decision.json` 的同一本机回环代理。每个工作进程核对代理地址，通过匿名检查后才登记试次；正式请求只向冻结的 HTTPS 模型入口发送。握手或连接再次失败时，宿主写入全局暂停标记。原始执行器将显式传入的传输统一标为 `scripted`，本轮宿主传入真实 HTTP 传输，可通过试次标记、模型用量和官方评分原件核对。[本轮故障与免费对照记录](../../output/repository-recovery-20261119/正式对照/连接诊断.md)

## Windows 快照线程唤醒验收

冻结 Runner 在线程里采集仓库快照，然后等待 asyncio 事件循环取回结果并创建运行记录。Windows 的 Proactor 通过本机套接字唤醒空闲的 IOCP。套接字被重置后，线程的完成回调可以入队，主循环仍可能无限等待。这发生在 Runner 启动模型超时计时之前。三个评测组的 Windows 宿主现在都保留一个 250 毫秒定时器，使主循环能够取走已入队的回调，覆盖快照及收尾阶段。模型端点与容器的网络策略继续由冻结协议控制。

以下验收使用中断试次的 SymPy 源码归档、原问题和冻结客户端，在临时目录重新采集快照。模型传输只返回内存中的 SSE，不读取真实凭据和收费账本。三个模式分别验证正常链路、原版故障和修复后的故障链路。诊断子进程只断开自己的事件循环通知套接字。

```powershell
.venv/Scripts/python.exe evals/repository-recovery/offline_worker.py control
.venv/Scripts/python.exe evals/repository-recovery/offline_worker.py original
.venv/Scripts/python.exe evals/repository-recovery/offline_worker.py fixed
```

原版出现 Windows 10054，快照线程返回后无法进入模型客户端。相同故障下，修复组从快照返回到第一次模拟请求用了 0.253 秒，并完成交付收尾。三个模式中大仓库都触发了可恢复的 `workspace_snapshot_limit`。[原版故障](../../.runtime/hv3/worker-wake/original-ae5e4933-6dfa-4c11-b03b-82708e07f891.jsonl) · [正常对照](../../.runtime/hv3/worker-wake/control-a749d8e6-5661-4b43-b6e8-03f12fd5dfc4.jsonl) · [故障下恢复](../../.runtime/hv3/worker-wake/fixed-aea9879a-6e13-4f46-a442-6ffe2234d61c.jsonl)
