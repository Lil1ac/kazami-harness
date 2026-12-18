"""用已有集成夹具运行明确列出的离线可靠性场景。每个参数化实例单独计数。"""

import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]  # 子进程始终从仓库根启动。
DATA = ROOT / ".runtime/v4"  # 完整回执不进入分享文件。
SCENARIOS = {  # 键对应测试模块；内容限定具体可离线执行的测试，禁止自动纳入新增在线用例。
    "权限与审批": {
        "permissions/test_permissions": [
            "command_approval_executes_frozen_action_once_and_preserves_budget",
            "changed_target_invalidates_approval", "expired_approval_rejects_and_still_allows_cancellation",
            "pending_survives_restart_without_automatic_execution", "concurrent_approve_and_reject_have_one_winner",
            "unknown_action_after_storage_failure_is_not_replayed",
            "host_restriction_changed_after_approval_request_invalidates_action",
        ]},
    "中断与进程": {
        "execution/test_processes": ["timeout_cleans_process_and_keeps_partial_output",
                                     "timeout_and_cancel_clean_blocking_child_tree"],
        "web/test_crash_recovery": ["real_crash_continues_once", "real_crash_keeps_unconfirmed_verifier_blocked"],
        "web/test_jobs_api": ["queue_cancel_dedupe_and_restart"]},
    "上下文与委派": {
        "context/test_scopes": ["nested_mixed_batch_keeps_boundaries_and_archive", "scope_without_archive_retains_source",
                                "duplicate_reappears_when_original_is_folded", "interrupted_scope_uses_only_committed_receipt"],
        "subagents/test_parallel": ["parent_cancel_drains_both_children", "cancel_one_via_http_keeps_sibling_and_history",
                                    "budget_is_reserved_before_second_child_acceptance"]},
    "插件装配": {
        "runtime/test_plugin_kernel": ["dependency_sort_validation_and_fingerprint",
                                      "scope_rolls_back_partial_activation_and_releases_in_reverse"],
        "runtime/test_composed_profiles": ["same_file_task_in_both_profiles", "minimal_with_required_policy_needs_its_tools"],
        "web/test_composition_pinning": ["profile_change_while_queued_rejects_before_run",
                                         "pending_action_cannot_be_approved_under_another_composition"]},
    "工单与采纳": {
        "web/test_issue_api": ["issue_return_repair_approval_and_integration", "issue_input_permissions_and_failed_check_retry"],
        "web/test_issue_durability": ["durable_receipts_and_automatic_repair"],
        "web/test_issue_workbench": ["issue_workbench"]},
    "评测与预算": {
        "evaluation/test_lab": ["ledger", "offline_agent", "http_queue", "crash_reconcile"],
        "evaluation/test_evaluation": ["credit_budget_rejects_other_endpoint_and_reserves_missing_usage",
                                       "batch_limit_preserves_unfinished_denominator"]},
}


def selected():
    """返回固定测试节点与业务分类的映射，执行和发布时都使用同一份清单。"""
    return {f"tests/{module}.py::test_{name}": category for category, suites in SCENARIOS.items()
            for module, names in suites.items() for name in names}


def read_junit(xml):
    """从原始 xml 提取每个实例的状态和耗时，返回逐项记录；缺项、重复或额外节点均拒绝。"""
    nodes = selected()
    results, collected = [], set()
    for case in ElementTree.parse(xml).iter("testcase"):
        name = case.attrib["name"]
        source = case.attrib["classname"].replace(".", "/") + ".py::" + name.partition("[")[0]
        collected.add(source)
        status = next((tag for tag in ("failure", "error", "skipped") if case.find(tag) is not None), "passed")
        results.append(dict(category=nodes[source], name=name, status=status,
                            seconds=float(case.attrib["time"]), source=source))
    if collected != nodes.keys() or len({(r["source"], r["name"]) for r in results}) != 43:
        raise ValueError("可靠性样本缺失或数量异常")
    if len(results) != 43:
        raise ValueError("可靠性样本重复")
    return results


def run():
    """在唯一临时目录跑回归，返回 pytest 退出码。中断、漏收集和跳过不会伪装成通过。"""
    directory = DATA / "checks" / uuid4().hex[:8]
    directory.mkdir(parents=True)
    xml = directory / "junit.xml"
    nodes = selected()
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith(("_API_KEY", "_API_TOKEN"))}
    # 保留平台真实运行时限，单独给外部轮询及 HTTP 客户端留出 Git 快照的收尾时间。
    env.update(TEMP=str(directory), TMP=str(directory), HARNESS_OFFLINE_SUITE="1")
    proc = subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", "-q", "--tb=short",
                           "-p", "no:cacheprovider", "--basetemp", str(directory / "tmp"),
                           "--junitxml", str(xml), *nodes],
                          cwd=ROOT, env=env)
    results = read_junit(xml)
    data = dict(run=directory.name, exit=proc.returncode, cases=results, http_wait_seconds=15, job_wait_seconds=60)
    (directory / "results.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    (DATA / "reliability.json").write_bytes((directory / "results.json").read_bytes())
    print(directory, len(results))
    return proc.returncode


if __name__ == "__main__":
    sys.exit(run())
