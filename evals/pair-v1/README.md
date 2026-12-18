# 自选脚本的主例与相邻行为对照

2026 年 12 月 13 日 · [评测结案与各批数据](../../output/pair-v1/closure.md)

**阶段三已由用户终止。** 原定 C 与 CP 对照 32 次，已启动 8 次并收齐 8 份回执，共 236 次逻辑生成。其余 24 次取消。保留停机标记及未解封的[进度公告](published.json)，不补跑、不作效果判断。默认版本保持 H0。

## 阶段二实现和离线验收

**候选已构建，默认 H0 未换版。** 这里只回答工程链路是否生效。模型是否会选择有用的第二个观察、会不会实际修正补丁、对正确率和用量有何影响，都要靠后续真实模型对照回答。这一阶段没有模型请求、容器复跑、重评分、真实试次、调度器或签发记录。

[上轮诊断](../../output/diagnosis-v1/README.md) · [获批方案](../../output/diagnosis-v1/plan.md) · [版本清单](candidate.json) · [集成补丁](integration.patch) · [新增模块](behavior_pair.py) · [脱敏样例](sample.json)

## 运行时会发生什么

以合成的小仓库为例，输入标签需要去掉首尾空格、保留大小写。主例检查 `" a "` 能否变成 `"a"`。相邻行为检查 `"B"` 是否仍为 `"B"`。补丁如果把所有文字都转成小写，原示例会通过，但相邻检查会从通过变为失败。

|时点|候选行为|验证边界|
|---|---|---|
|生成任务|仅对自选脚本 `self` 提供登记说明|HTTP、后台、命令行、指定 API 及独立公开自测均沿用 C 的路径。|
|`harness-reproduce`|在原有干净基线执行中，核对主例失败、关联项角色、公开来源和观察表达式|`preserve` 要求基线原先通过，`repair` 要求另一条也能复现。依据可指向原始题面行或冻结的公开源码行。|
|再次登记|同一有效脚本沿用基线。真实重登新开版本，私有记录标明上个有效版本、变化与纠错依据摘要|原有条件被移除要明确标记。把之前正常的行为改为预期异常，不能证明原行为得到保持。|
|`harness-deliver`|在原始候选复验中比较同一脚本的两项结果。返回一处失败差异及公开定位|同一脚本和补丁只产生一次对应提示。没有相邻依据时保留缺失，不新增硬拦截。脚本中任何真实失败仍按 C 的规则处理。|
|复验中断或源码变化|先撤销旧候选证明。中断标异常，送评文件变化标过期|原本的公开回归、未决、超时、预算、工具和终止逻辑保留。额外的脚本工作量仍占原执行时间。|
|评测详情|分别展示主例、相邻行为、入口与独立评分|页面只读。有效报告可在网页和桌面端导出受限 JSON。|

自选脚本中的简化声明如下。完整执行和退出码处理见 [offline.py](offline.py)。主例的依据为当前原始任务。相邻项未找到公开依据时，只声明 `primary` 和 `reason`。

```python
# HARNESS_PAIR {"primary":"trim","neighbor":"case","kind":"preserve","source":"labels.py:2"}
checks = {
    "trim": {"actual": label(" a "), "expected": "a"},
    "case": {"actual": label("B"), "expected": "B"},
}
```

脚本由同一个模型编写，宿主不会推断题意。位置检查验证基线归档内不大于 2,000,000 字节的普通文件中存在指定非空行，或题面存在该行。它不能证明这一行支持给定预期。表达式检查仅静态识别 `checks` 字典字面量及简单别名，不能证明业务独立性。无法识别的关联项不计作有效覆盖。普通命令可能修改工作树，若没有可靠的先后证据，登记时序记为未知。首次有效登记与当前版本的登记分别记录。

## 实现范围与数据边界

- [build.py](build.py) 核验 H0、B、C 源归档及装载内容、abc-v1 封存清单、三份原协议。只替换 C 的 `evaluation/engine.py`、`evaluation/repository.py`、`evaluation/reproduction.py`，并新增 `evaluation/behavior_pair.py`。候选 234 个文件，逐文件变更见 [candidate.json](candidate.json)。[归档](../../.runtime/pair-v1/8791a56e27a8e99f5ded049867fb3bb5e1118d2402f3f4dc3868b2b4ffac87f6.zip)与装载目录按内容摘要命名。没有替换工作树默认执行器。旧实验和新候选都不加载工作树当前的评测界面代码。
- 私有证据在对应 `entries/<运行号>/<序号>-baseline/pair.json`。原脚本、原始观察和补丁仍保存在宿主原有的受限证据目录。当前登记版本、早晚、两项结果、相邻角色、原因与提示状态共七个字段进入 `trial.entry.behavior_pair`。提示状态只表示针对该证据生成过差异提示。是否进入模型请求要看请求本身。
- [详情投影](../../src/agent_harness/evaluation/behavior_pair_report.py)和[实际路由](../../src/agent_harness/web/evaluations.py)裁剪新试次的入口、独立核验和评分明细。`GET /api/evaluations/{identifier}/behavior-pairs.json` 只输出报告 UUID、试次 UUID 和七字段摘要。内部与无有效证据的报告不提供新下载。[桌面宿主](../../src/agent_harness/desktop/host.py)复用受控文件生成。其他评测类型的批量导出不属于这条路径。
- [评测详情](../../frontend/src/pages/EvaluationsPage.tsx)、[展示规则](../../frontend/src/behavior.ts)、[事件轨迹](../../frontend/src/components/EventTrail.tsx)和[运行活动](../../frontend/src/components/TurnActivity.tsx)沿用同一摘要。浏览器在列表打开报告、展开试次、刷新并下载。桌面通过 [DesktopIntegration](../../frontend/src/components/DesktopIntegration.tsx) 转交受控宿主。
- 诊断和测试文件不装入候选。构建时不读取历史任务正文、评分测试或参考补丁。研究脚本不会把案例答案交给模型。

## 验收结果

|检验|观察结果|
|---|---|
|先在冻结 C 复现差异|`offline.py --base Offline.test_regression` 按预期失败。C 已拒绝脚本内的失败断言，但只给出通用错误，缺少相邻行为及公开出处。|
|[候选离线测试](offline.py)|13 项通过。使用合成源码、真实工具入口和子进程执行自选脚本，以本地夹具替代容器。覆盖主例与关联项、重复、无依据、保持与共同修复、重登删项、更正、异常替换、迟登记、超时、过期、公开对照未决、自动复验和专用入口。|
|[运行循环与退出约定](contract.py)|冻结 C 和候选各 4 项通过。两边相同的本地流式响应均经 4 次模拟请求、3 次工具与 3 次脚本执行后只读收尾。第三次请求中仅候选含关联行为定位。第二个修复由夹具预先给定，不代表模型会自主修正。|
|现有仓库入口、恢复、公开比较、进度测试|当前默认工作树 80/80 通过，排除 1 项显式真实容器集成。直接将同套默认测试用于冻结 C 和候选时均为 77/80。三处差异见下。|
|后端及桌面宿主|9 项通过，含[新增接口测试](../../tests/evaluation/test_behavior_pair_api.py)。覆盖详情脱敏、非法输入、内部报告、下载、刷新、桌面文件与原件核对。|
|前端|5 个相关测试文件共 49 项通过，TypeScript 检查和 Vite 生产构建通过。构建有主包尺寸提示，桌面单测有 jsdom 导航提示。|
|[无头 Edge 联调](../../output/pair-v1/ui/receipt.json)|[列表](../../output/pair-v1/ui/list.png)和[详情](../../output/pair-v1/ui/detail.png)通过。使用候选六个真实离线结果和一条模拟刷新记录，独立评分为模拟值。核对宽窄屏、展开刷新和两次下载，未出现私有诱饵字段。本机额外注入的一个外域脚本在请求前被拦截，外部响应为零。桌面下载验证到组件和宿主生成文件，未操作 Electron 窗口。|

**三处默认测试差异**出现在 `test_second_overflow_is_terminal` 和 `test_risky_comparison_does_not_force_close` 的两个参数组。工作树期望 `max_tool_calls`。冻结 [C 的调度源码](../../.runtime/abc-v1/C/src/agent_harness/runtime/tool_batch.py#L134) 在仍有余量、连续整批超额时报告 `batch_rejected`。候选没有改动该文件。[contract.py](contract.py) 以冻结 C 的定义重新验证拒绝批次、剩余额度和公开风险阻塞。没有改写工作树的测试期望。

## 本机复核

在仓库根目录运行以下命令。构建需要此前的本地冻结快照。使用 `-B` 避免向只读候选目录写入 Python 字节码。浏览器验收需要已有的前端生产构建、Playwright 核心库与浏览器。

```powershell
.venv/Scripts/python.exe -I -B -X utf8 evals/pair-v1/build.py
.venv/Scripts/python.exe -I -B -X utf8 evals/pair-v1/offline.py --sample
.venv/Scripts/python.exe -I -B -X utf8 evals/pair-v1/contract.py --base
.venv/Scripts/python.exe -I -B -X utf8 evals/pair-v1/contract.py
.venv/Scripts/python.exe -I -B -X utf8 evals/pair-v1/check_ui.py
```

`check_ui.py` 使用隔离的只读服务，不会把样例装入个人评测历史。以上离线命令不启动真实模型对照。
