"""把统一解封的 84 条脱敏记录导出到独立目录，不读取题面、执行轨迹或凭据。"""

from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analysis
from analysis import r

study = analysis.metrics.study  # 与桌面工作台共用公开字段定义、CSV 编码和分组统计。


def public_view():
    """核验登记和两阶段公告，返回可渲染的脱敏分组与逐次记录。拒绝缺失或未解封的批次。"""
    protocol, stages = analysis.released()
    batches, trials = [], []
    for phase, (batch, matched) in stages.items():
        rows = [trial for _, trial in matched]
        view = study.batch_view(batch, rows, True)
        # 工单只有 H0。首试中，两边均可判定的配对另列，整组交付率仍以全部启动的试次为分母。
        view["comparisons"] = [study.compare("H0", "M", rows, True)] if phase == "formal" else []
        batches.append(view)
        trials.extend(t.model_dump() for t in rows)
    return dict(protocol=protocol, requested=r.MODEL, state="complete", unsealed=True, active=None,
                max_trials=sum(r.CAPS.values()), max_calls=sum(r.CAPS.values()) * r.LIMITS["max_model_turns"],
                started=len(trials), calls=sum(row["calls"] for row in trials), archives={"H0": r.BASE},
                batches=batches, trials=trials)


def write_results():
    """导出三种格式并返回输出目录。先在项目输出目录中写临时文件，成功后再替换对应成品。"""
    view = public_view()
    folder = r.ROOT / "output" / r.STUDY
    r.require(folder.resolve() == folder, "结果目录不可重定向")
    folder.mkdir(parents=True, exist_ok=True)
    for fmt in ("csv", "json", "md"):
        content = study.render_study(view, fmt)
        if fmt == "md":
            intro = ("# AgentHarness 独立基线评测\n\nH0 为冻结的 AgentHarness，M 为 mini-SWE-agent 2.4.6。"
                     "正常交付要求补丁通过独立测试且执行器正常结束。"
                     "仓库首试每组 28 题，预选的 4 题另做两轮。胜负平只计双方均可判定的首试。"
                     "12 张独立工单仅测 H0，单独统计。\n")
            if any(row["stop"] == "host_interrupted" for row in view["trials"]):
                intro += ("\n标记为 `host_interrupted` 的试次在主机中断前已发出请求，未评分，未重跑。"
                          "这类记录的 token、工具数及耗时仅为下限。\n")
            content = content.replace("# Coding Agent 实验\n", intro, 1)
            content = content.replace("## formal · formal", "## 仓库首试与复测")
            content = content.replace("## tickets · tickets", "## 独立工单")
            content = content.replace("每组预检", "预检合格").replace("题，已启动", "题，本阶段共启动")
            head, rest = content.split("## 独立工单", 1)
            content = head + "## 独立工单" + rest.replace("|补丁通过|", "|验收通过|", 1)
            content = content.replace("|正常交付|补丁通过|入口复验|终态|", "|正常交付|独立评分通过|入口复验|终态|")
        with NamedTemporaryFile(dir=folder, delete=False) as stream:
            path = Path(stream.name)
            stream.write(content.encode("utf-8"))
        try:
            path.replace(folder / ("results." + fmt))
        finally:
            path.unlink(missing_ok=True)
    return folder


if __name__ == "__main__":
    try:
        print(write_results())
    except (ValueError, OSError, KeyError, TypeError):
        raise SystemExit("导出中止，请检查统一解封状态、回执及输出目录。") from None

