# 版本对照页离线验收

在仓库根目录操作。每次启动都会在 `.tmp/test-study-ui/<uuid>/` 下新建工程，终端打印实际路径。新版与历史协议、题号和用量均为合成数据。服务只监听本机，未配置模型，禁用发单接口。唯一开放的写操作是本次工程的人工暂停和解除。

已有当前版本的 `frontend/dist` 时，分别在两个 PowerShell 窗口启动以下命令。若构建缺失或过期，先用已安装的依赖执行 `npm --prefix frontend run build`。

```powershell
.venv\Scripts\python.exe -X utf8 -B evals\study-v5\fixture_service.py --scenario complete --port 8876
.venv\Scripts\python.exe -X utf8 -B evals\study-v5\fixture_service.py --scenario running --port 8877
```

如需热更新，选一种场景将端口改为 `8765`。确认该进程成功监听、[研究接口](http://127.0.0.1:8765/api/lab/versions/study) 返回 `demo-d1` 后，在另一窗口执行 `npm --prefix frontend run dev`，打开 [Vite 页面](http://127.0.0.1:5173/evaluations?versions)。开发代理固定指向 8765，端口被其他服务占用时请使用上面的独立静态页面。

## [已结束场景](http://127.0.0.1:8876/evaluations?versions)

1. 在“Coding Agent · ecnu-plus”下检查已启动 16/16 次、请求 32/960，无“暂停派发”。展开“冻结协议与源码摘要”，与本次工程的 `evals/study-v5/published.json` 核对。
2. 默认选中正式批次。每组预检 2/3 题，逐次证据共 12 次。Hstar 正常交付 1/2，按计划 1/3，三轮全部交付 1/1。展开 Hstar 对 H0，应有 2 对质量可判、1 对用量完整，正常交付 1 胜 1 平。
3. 在逐次证据中核对 M 的 `demo-f2` 补丁不可判定，Hstar 的 `demo-f1` 首试用量为 ≥60。切换到 dev1，应有 4 次证据，其中 H0 的 `demo-d1` 补丁通过但未交付。切回正式批次核对明细没有混入开发题。
4. 点击“实验 Markdown”“公开试次 CSV”“实验 JSON”。三份下载及[研究接口](http://127.0.0.1:8876/api/lab/versions/study) 的公开明细应有相同的 16 个回执。按题号和轮次区分正式首试与追加复测，导出不含 `control`。

## [执行中场景](http://127.0.0.1:8877/evaluations?versions)

1. 核对已启动 6/16 次、请求 11/960。正式批次已启动 2 次、已终结 1 次，页面只显示进度。切换到 dev1 可查 4 次明细，三份下载均只含开发回执。
2. 点击“暂停派发”，刷新页面后仍应显示人工暂停。本次工程的 `.runtime/study-v5/manual.pause` 应已创建，协议与页面一致。点击“解除人工暂停”，确认标记消失且按钮恢复。合成场景没有真实调度进程，进度和用量保持不变。
3. 关闭页面后在各终端按 Ctrl+C 停止服务。临时工程保留供复核，再次启动会分配新目录。
