# 从 TAPD 导入工单

在 Git 项目的「项目设置 → TAPD 工单」绑定一个空间。工单只读导入到本地，系统不会修改 TAPD 状态、发送评论或推送代码。没有 GitHub 账号也可以使用。

## 凭据与授权

- Web 端填写空间编号和小写连接别名。以 `team` 为例，启动宿主前在本机配置 `KAZAMI_TAPD_TEAM_USER` 与 `KAZAMI_TAPD_TEAM_PASSWORD`，或单独配置 `KAZAMI_TAPD_TEAM_TOKEN`。两种方式不能混用。不要把密钥放进项目仓库、工单文本或浏览器表单。
- 桌面端可选择 API 用户和密码或 OAuth 访问令牌。验证后由已有的 Electron 私有凭据桥加密保存。更换连接后旧绑定失效，解除绑定保留已导入的本地工单及材料。
- 选择「验证并绑定 TAPD」将核对[空间信息](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/workspace/get_workspace_info.html)。还需要具备对工单、评论和附件的读取权限。组织的授权限制以真实服务返回为准。
- 来源插件 `forge.tapd` 在 Web 和桌面宿主上自动装配。可通过插件清单的 `disable` 单独停用。读取时固定使用 `https://api.tapd.cn`，不跟随重定向。凭据不会传入修复进程。

## 导入与核对

1. 在「我的工单」点「导入 TAPD」，选择绑定项目。选择[缺陷](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/bug/get_bugs.html)、[需求](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/story/get_stories.html)或[任务](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/task/get_tasks.html)并输入完整数字编号。也可粘贴当前空间的详情链接，例如 `https://www.tapd.cn/10104801/bugtrace/bugs/view/1010104801074085199`。使用链接时以链接中的业务类型为准。
2. 点「读取工单」只预览标题、纯文本正文、[评论](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/comment/get_comments.html)和[附件列表](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/attachment/get_attachments.html)。最多 80 条评论、100 项附件元数据。页面不会在预览时下载附件或启动模型。富文本会移除脚本和链接属性，常见凭据会被遮盖，仍需核对业务敏感数据。
3. 根据需要勾选「理解工单时附带评论」。默认只将标题、正文和自己填写的补充发送给当前主模型。勾选后最多附加 8000 字评论。也可以手动编辑，无需模型。保存后非空评论、所选附件作为本地材料，后续引用需另行授权。
4. 可以选择最多 8 个附件，支持 UTF-8 文本、日志、Markdown、JSON、PNG 和 JPEG。单个附件上限 2 MiB，文本最多 65536 字符。每个[附件临时链接](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/attachment/get_one_attachment.html)必须匹配空间、工单、文件名和编号，使用单独的无凭据 HTTPS 客户端下载。仅接受受支持的 TAPD 文件域名及腾讯云 COS 地址。链接不落库。
5. 保存时重新核对远端版本、绑定和本地 HEAD。任一项改变需要重新预览，下载失败不会留下半张工单。同一项目按空间、对象类型和完整编号去重。重复导入返回已有工单，不覆盖本地修订。确认材料后，再点「开始修复」。详见[普通修复和严格验收](ISSUES.md)。

## 按经办人同步缺陷

1. 在「自动化 → TAPD 经办人同步」选择项目，填写一位当前处理人的完整姓名或账号，以及本空间使用的待办状态值。多个状态用逗号分隔。可以从 `new` 开始预览，需按实际工作流核对。同步间隔 0 表示手动，定时同步可选 1 至 1440 分钟。
2. 选择处理方式并点「保存为暂停」，用「预览匹配」检查编号。同步使用 [TAPD 获取缺陷接口](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/bug/get_bugs.html) 的 `current_owner` 和 `status`，宿主再拆分多人字段，逐一核对完整名字与状态，排除关闭或删除的对象。超过 300 条时中断，缩小状态范围后重试。
3. 「启用规则」后可点「立即同步」。自动发现仅覆盖缺陷，需求和任务仍按上文手动导入。待办转派或移出状态范围时撤下，已建工单和既有证据保留。自动执行前重新核对来源，已变更的任务会暂停并提示人工接手。复核和撤权方式见[自动接单](ISSUE_DELIVERY.md#自动接单)。
4. 追问只在本地处理，补答不会发布评论。自动分析会把标题、正文和已确认的补充交给所配置模型，不主动选择附件。

## 离线回归

在仓库根目录运行 `python -m pytest tests/web/test_tapd.py tests/web/test_forge_intake.py`。测试使用模拟 API、真实本地数据库和临时 Git 仓库。启动浏览器夹具前先运行 `npm --prefix frontend run build`，再执行 `python -m tests.helpers.serve_issue_fixture`。仅访问 `http://127.0.0.1:18787/issues`，终端打印本次临时目录和模拟空间编号。输入「后台表单出错」会收到追问，补充「不能编辑」即可继续。结束时按 Ctrl+C，或在该临时目录中创建空文件 `stop`。离线结果不能证明特定企业账号的权限、服务可达性和附件域名均已满足。
