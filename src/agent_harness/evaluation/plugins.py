"""评测宿主的六项贡献。普通运行不会获得题库和隐藏评分服务。"""

from agent_harness.kernel import Plugin


def setup(context, settings):
    """在 context 绑定受信任服务；settings 不接收命令、密钥或任意模块路径。"""
    from .datasets import capture
    from .executors import execute
    from .grading import evaluate_candidate
    from .diagnostics import diagnose
    from .metrics import summarize
    from .study import results

    context.provide("evaluation.dataset", capture)
    context.provide("evaluation.executor", execute)
    context.provide("evaluation.grader", evaluate_candidate)
    context.provide("evaluation.diagnostics", diagnose)
    context.provide("evaluation.metrics", summarize)
    context.provide("evaluation.study", results)


PLUGIN = Plugin(
    "host.evaluation",
    "2",
    setup,
    requires=("workspace.search",),
    provides=(
        "evaluation.dataset",
        "evaluation.executor",
        "evaluation.grader",
        "evaluation.diagnostics",
        "evaluation.metrics",
        "evaluation.study",
    ),
)  # 宿主专属服务。
