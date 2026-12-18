# 使用独立执行节点

希望关掉浏览器或桌面窗口后继续修复时，让一台常开的机器运行 `harness worker`。它持有项目、会话、作业队列、模型配置和工作树。开发者电脑运行 `harness connect` 或打开桌面端，只转发工作台请求。每个客户端进程在启动时固定一个节点和角色。

```text
浏览器 / Electron → 本机回环网关 → HTTPS 或回环隧道 → worker
                                                  ├─ 项目清单、Git 工作树、SQLite、凭据、模型
                                                  └─ 一次性 Linux 容器 → 命令、构建、回归和验收
```

## 1. 在执行机上准备项目

- 按 [README](../README.md#快速开始) 安装 Python 依赖，准备 Git 和可用的本地 Docker 默认上下文。节点和客户端使用同一版本的代码。只有展示界面的机器需要构建前端。
- 将 [worker.example.toml](../worker.example.toml) 复制为 `worker.local.toml`。修改 `projects.path`、`test_argv` 和 `issue_argv`，选择可信的本地 Git 仓库和只读取仓库相对路径的命令。示例里的 `check.py` 由业务项目提供，两个参数分别检查编辑态和只读态。没有对应命令时删除示例项。
- TOML 内的路径相对于 TOML 所在目录。记录目录、工作树父目录和每个项目根须互不包含。首次启动使用空的专用记录目录，后续沿用原目录。普通文件夹和自定义宿主验收器不能登记到节点。
- 模型与权限在执行机通过 [运行配置](../harness.example.toml) 和对应凭据配置。原始默认配置会对命令和验证逐次询问。节点启动时禁用项目 Hook、用户 Hook 规则、MCP 和技能。网页不能向节点注册新仓库或更改模型连接。
- 预先准备包含 `/bin/sh`、`cp`、项目运行时和依赖的本地 Linux 镜像。工作台按完整 `sha256:` 镜像 ID 运行，禁止自动拉取。请使用信任的镜像，并检查镜像自带的环境配置。

## 2. 启动节点

在本例的 PowerShell 窗口中，先通过凭据管理器注入 `KAZAMI_WORKER_TOKEN`。需要只读访问时，另设 `KAZAMI_WORKER_VIEWER_TOKEN`。两者必须不同，均为随机的 32 至 256 个字符，允许字母、数字及 `._~-`。不要放进 TOML、链接或终端历史。

```powershell
# 首次配置时复制，在启动前按实际仓库和模型修改两个文件。
Copy-Item worker.example.toml worker.local.toml
Copy-Item harness.example.toml harness.local.toml
```

```powershell
# 将镜像名换成执行机已有的镜像。下面两条命令从仓库根目录运行。
$image = docker --context=default image inspect --format '{{.Id}}' python:3.12-slim-bookworm
uv run harness worker --name forms-dev --image $image --web-config worker.local.toml --config harness.local.toml --runs-dir .runtime/forms-dev --port 8766
```

首次启动会写入 `.kazami-node.json`，其中只记录清单指纹和容器归属号。节点名、工作树路径或项目编号与路径清单发生变化时，请使用独立的记录目录。不要删除标记来复用旧数据。同一目录只能由一个节点持有。

## 3. 连接与复查

两个服务都只监听 `127.0.0.1`。同机验证可直接执行下方连接命令。跨机器时可在客户端另开终端，通过已有的 SSH 账号和已核实的主机建立隧道，保持这个终端运行。

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8766:127.0.0.1:8766 user@worker-host
```

在另一终端只注入对应角色的令牌。启动下列两种连接中的一种，再打开[我的工单](http://127.0.0.1:8765/issues)。

```powershell
# 操作员使用 KAZAMI_WORKER_TOKEN
uv run harness connect --name forms-dev --url http://127.0.0.1:8766 --port 8765
```

```powershell
# 观察者只需 KAZAMI_WORKER_VIEWER_TOKEN
uv run harness connect --name forms-dev --url http://127.0.0.1:8766 --viewer --port 8765
```

也可指定由自己管理的 HTTPS 源，需支持流式响应。地址不带用户名、密码、路径、查询或片段。网关不跟随重定向，不沿用浏览器提交的身份头。节点校验目标名称、请求角色与 Bearer 令牌。客户端选择只读身份却填入操作员令牌时，连接会被拒绝。

| 在工作台操作 | 操作员 | 观察者 |
| --- | --- | --- |
| 查看登记项目、会话、队列、工单、补丁、材料与复盘 | 可以 | 可以 |
| 全局助手按记录查询 | 可以 | 可以 |
| 请求模型理解、投递、审批、验收、修改材料或规则 | 遵守宿主权限与人工确认 | 禁止 |
| 绑定已登记项目的 GitHub 仓库与 TAPD 空间 | 可以，凭据来自执行机 | 禁止 |
| 登记项目、模型、外部扩展、制题或发布策略 | 在对应的管理环境操作 | 禁止 |

打开「执行节点 → 连接信息」核对名称、角色、项目和镜像。只读账号仍可看见节点内所有已登记项目的源码证据、日志和附件。请按可以共享数据的范围划分节点和令牌。当前按整个节点授权，没有企业 SSO、个人级审计或同一节点内的分项目账号隔离。本机 Web 网关面向受信任的单用户环境，避免共享其监听端口。

操作员在「执行节点 → 代码托管」使用执行机上的连接别名，进入「项目管理 → 来源绑定」关联 GitHub 仓库或 TAPD 空间。这里只开放来源绑定。配置方法见 [GitHub](GITHUB.md) 和 [TAPD](TAPD.md)。

## 4. 桌面端

用开发版时先在仓库根目录执行 `npm.cmd --prefix frontend run build`。在已注入对应角色令牌的进程环境里设置以下变量，然后启动桌面程序。已有实例需先退出。操作员请确保未设置 `KAZAMI_WORKER_VIEWER`。

```powershell
$env:KAZAMI_WORKER_URL = 'http://127.0.0.1:8766'
$env:KAZAMI_WORKER_NAME = 'forms-dev'
$env:KAZAMI_WORKER_VIEWER = '1'
npm.cmd --prefix desktop run dev
```

桌面端保留本机的窗口、下载偏好和原生登录态。远程附件按允许的接口和类型下载，核对大小后交由本机保存。桌面关闭只断开网关，已接纳任务继续在节点运行。切回本机模式时，在新终端中按[桌面说明](DESKTOP.md)启动，确保没有上述节点变量。

[审阅策略进化](ISSUE_IMPROVEMENTS.md#pr-审阅策略自进化)由维护者在本机工作台管理。远程操作员和观察者不能通过节点提交评测、启用或回滚策略。工单审阅按执行端项目读取生效版本，客户端不会把本机策略同步到节点。

## 执行和恢复边界

1. Agent 文件工具在单独的 Git 工作树读写，遵守权限和交付范围。模型调用、外部工单读取、队列及 Git 操作留在执行机。代码和材料可能被发送到所选模型服务，模型接入应符合项目的数据要求。
2. 每次运行命令时，节点导出当前工作树的普通文件，不导出 `.git`。导出上限为 10,000 个文件、合计 256 MiB，超限整次拒绝。镜像只读挂载导出副本，在 `/tmp/repo` 运行。每条命令单独使用断网、非 root、只读根文件系统、2 CPU、2 GiB 内存、128 个进程和 768 MiB 临时空间。构建缓存和命令写入不会跨进程传递。需要交付的文件必须通过文件工具写入。
3. 节点验收固定使用该镜像。登记的 Python 入口会映射为镜像内的 `python`，验收使用仓库相对路径或 `{workspace}`。容器验收不支持 `{screenshot}`，请登记无截图的独立检查。镜像不可用时作业会停止，不在宿主机降级执行。
4. 网关离线后，恢复连接，从运行队列或原工单核对请求。已接纳作业沿用原请求号。只有客户端退出时可继续托管，执行机本身关机或进程退出会中断正在执行的动作。重启时只清理同一记录目录归属的残留容器。结果不明时，在队列查看具体原因并按[调度与恢复](SCHEDULING.md)处理，不要盲目重复执行。
