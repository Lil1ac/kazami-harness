"""只用临时目录中的合成 Django 预检材料验证漏标判定，禁止依赖实际题目、模型和容器。"""

from hashlib import sha256
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    """将研究脚本、材料和报告隔离到 tmp_path，用 monkeypatch 恢复模块状态，返回合成案例上下文。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("invalid_evidence", "prepare", "roster")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    ie = importlib.import_module("invalid_evidence")
    r = ie.r
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "HOME", tmp_path / "sandbox")
    monkeypatch.setattr(r, "RUNS", r.HOME / "r")
    key, rid = "django__django-12345", str(uuid4())
    folder = ie.prep.report_folder(rid)
    target = "test_target (demo.test_example.Tests)"
    existing = "test_regression (demo.test_example.Tests)"
    extra = "test_hidden (demo.test_example.Tests)"
    filename = "tests/demo/test_example.py"
    patch = f"diff --git a/{filename} b/{filename}\n--- a/{filename}\n+++ b/{filename}\n+extra assertion\n"
    source = dict(repo=r.PROJECT, instance_id=key, base_commit="1" * 40, version="1.11", difficulty="15 min - 1 hour",
                  problem_statement="合成题面", patch="合成参考补丁\n", test_patch=patch,
                  FAIL_TO_PASS=json.dumps([target]), PASS_TO_PASS=json.dumps([existing]))
    catalog = r.freeze({key: source}, "synthetic", "test", key)
    plan = dict(test=[key], dev=[], catalog={key: catalog})
    suite = ie.Suite.model_validate(r.read(ie.prep.material(plan, key))).model_dump(mode="json")
    command = "./tests/runtests.py --verbosity 2 --parallel 1 demo.test_example"
    script = f"git apply -v - <<'EOF'\n{patch}EOF\n{ie.START}\n{command}\n{ie.END}\n"
    env = dict(kind="docker", network="none", image=ie.prep.tag(key), image_id="sha256:" + "2" * 64,
               repository=r.PROJECT, base_commit=source["base_commit"], grader="swebench==4.1.0",
               grader_sha256=sha256(script.encode()).hexdigest())
    directory = folder / "environments" / key
    r.put(directory / "record.json", source)
    r.put(directory / "spec.json", dict(script=script, version="4.1.0", image=env["image"]))
    cfg = ie.prep.config().freeze_models().model_dump(mode="json")
    exp = ie.Experiment(split="test", groups=ie.preset_groups(["hybrid_budgeted"])).model_dump(mode="json")
    slot = dict(case_id=key, run_id=str(uuid4()), strategy="hybrid_budgeted", repeat=0)
    protocol = dict(suite=suite, frozen=[dict(suite["cases"][0], record=source)], experiment=exp,
                    repository_environments={key: env}, schedule=[slot], config=cfg,
                    runtime_hashes=ie.environment_contract(source, cfg)["dependencies"])
    probe = r.HOME / "w" / "work" / "check-a123456789bc"
    preflight = dict(case_id=key, baseline_valid=False, workspace_verified=True, workspace_probe=str(probe))
    group = dict(finished=0, model_calls=0, known_tokens=0, summary_calls=0)
    report = dict(id=rid, name=key, suite_version=r.SEED, provenance="synthetic", mode="preflight", model_source=None,
                  state="stopped", stop_reason="invalid_case", active_trial=None, trials=[], preflight=[preflight],
                  summary=dict(groups=[group]), experiment=exp, environments={key: env}, schedule=[slot],
                  cases=suite["cases"])
    data = SimpleNamespace(ie=ie, r=r, key=key, rid=rid, folder=folder, report=report, protocol=protocol, plan=plan,
                           row=preflight, env=env, source=source, target=target, existing=existing, extra=extra,
                           filename=filename, command=command, script=script)
    variant(data, "ERROR")
    variant(data, "ok")
    persist(data)
    yield data
    for name in names:
        sys.modules.pop(name, None)


def persist(data):
    """将 data 中合成报告和协议同步写入临时目录，并重算协议摘要，以便验证逻辑层面的矛盾。"""
    data.report["protocol_sha256"] = data.ie.fingerprint(data.protocol)
    data.r.put(data.folder / "protocol.json", data.protocol, update=True)
    data.r.put(data.folder / "report.json", data.report, update=True)


def variant(data, status):
    """按 status 构造 data 的原版 FAIL、ERROR 或参考版 ok，生成匹配的逐项记录、运行结论和官方评分。"""
    ref = status == "ok"
    label = "reference" if ref else "baseline"
    directory = data.folder / "preflight" / data.key / label
    statuses = dict(FAIL_TO_PASS=dict(success=[data.target], failure=[]),
                    PASS_TO_PASS=dict(success=[data.existing], failure=[]),
                    FAIL_TO_FAIL=dict(success=[], failure=[]), PASS_TO_FAIL=dict(success=[], failure=[]))
    official = dict(patch_is_None=False, patch_exists=True, patch_successfully_applied=True,
                    resolved=True, tests_status=statuses)
    data.r.put(directory / "official.json", official, update=True)
    (directory / "candidate.patch").write_bytes(data.source["patch"].encode() if ref else b"")
    (directory / "eval.sh").write_bytes(data.script.encode())
    output = (f"Applied patch {data.filename} cleanly.\n+ {data.ie.START}\n+ {data.command}\n"
              f"  Applying demo.0001_first...{data.target} ... ok\n"
              f"{data.existing} ... ok\n{data.extra} ... {status}\n")
    conclusion = "OK"
    if not ref:
        error = "AssertionError" if status == "FAIL" else "LookupError"
        output += (f"{status}: {data.extra}\nTraceback (most recent call last):\n"
                   f'  File "/testbed/{data.filename}", line 5, in test_hidden\n{error}: synthetic\n')
        conclusion = "FAILED (failures=1)" if status == "FAIL" else "FAILED (errors=1)"
    output += f"Ran 3 tests in 0.025s\n\n{conclusion}\n+ {data.ie.END}\n"
    data.row[label] = dict(official=official, status="passed", exit_code=0, stderr="", stdout=output, reason=None)
    (directory / "test_output.txt").write_bytes((output + "\n").encode())


def verify(data):
    """对 data 调用只读验证，返回允许冻结的摘要；拒绝时向测试传播异常。"""
    return data.ie.verify(data.plan, data.key, data.rid)


def snapshot(folder):
    """列出 folder 内文件及字节摘要，用于发现验证过程中的新增或改写。"""
    return {p: sha256(p.read_bytes()).hexdigest() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("status", ["FAIL", "ERROR"])
def test_accepts_only_proven_unscored_change(evidence, status):
    """对 evidence 的 status 两种可核验失败确认摘要稳定、原件只读且不返回题面、补丁、路径或测试名。"""
    d = evidence
    variant(d, status)
    persist(d)
    original = snapshot(d.r.HOME)
    proof = verify(d)
    assert proof == verify(d) and snapshot(d.r.HOME) == original
    assert proof["tests"] == 3 and proof["report_id"] == d.rid
    assert proof["unscored_sha256"] == [sha256(d.extra.encode()).hexdigest()]
    assert proof["baseline"]["candidate_sha256"] == sha256(b"").hexdigest()
    assert proof["reference"]["candidate_sha256"] == sha256(d.source["patch"].encode()).hexdigest()
    assert proof["baseline"]["script_sha256"] == proof["reference"]["script_sha256"]
    assert proof["baseline"]["log_sha256"] != proof["reference"]["log_sha256"]
    assert all(value not in str(proof) for value in [d.key, d.extra, d.filename, d.source["problem_statement"],
                                                    d.source["patch"].strip(), str(d.folder)])


@pytest.mark.parametrize("part", [
    "baseline/candidate.patch", "reference/candidate.patch", "baseline/eval.sh", "reference/eval.sh",
    "baseline/test_output.txt", "reference/test_output.txt", "baseline/official.json", "reference/official.json",
])
def test_rejects_changed_files(evidence, part):
    """替换 evidence 的单项 part 原件后，即使报告摘要字段不变也不能认定为漏标。"""
    path = evidence.folder / "preflight" / evidence.key / part
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="禁止补位"):
        verify(evidence)


@pytest.mark.parametrize("part,field,value", [
    ("report", "state", "preflight_passed"), ("report", "stop_reason", "preflight_environment"),
    ("report", "mode", "real_model"), ("report", "active_trial", {"running": True}),
    ("report", "trials", [{}]), ("report", "budget", {"calls_admitted": 1}),
    ("row", "workspace_verified", False), ("row", "case_id", "django__django-2"),
    ("row", "baseline_valid", True), ("env", "grader", "other"), ("env", "network", "bridge"),
    ("env", "base_commit", "3" * 40), ("env", "image_id", "latest"),
    ("protocol", "frozen", []), ("protocol", "runtime_hashes", {}),
])
def test_rejects_untrusted_source(evidence, part, field, value):
    """对 evidence 的 part 替换 field 为错误 value，重签合成材料仍不能跨题或绕过预检边界。"""
    getattr(evidence, part)[field] = value
    persist(evidence)
    with pytest.raises(ValueError, match="禁止补位"):
        verify(evidence)


@pytest.mark.parametrize("label,old,new", [
    ("baseline", "LookupError", "ModuleNotFoundError"), ("baseline", "LookupError", "TimeoutError"),
    ("baseline", "LookupError", "OSError"), ("baseline", "LookupError", "UnexpectedError"),
    ("baseline", "in test_hidden", "in setUpClass"), ("baseline", "Applied patch", "Cannot apply"),
    ("baseline", "ERROR: test_hidden", "ERROR: test_target"), ("baseline", " ... ERROR", " ... ok"),
    ("baseline", "FAILED (errors=1)", "OK"), ("baseline", "Ran 3 tests", "Ran 4 tests"),
    ("reference", "test_hidden", "test_different"), ("reference", "test_target", "test_hidden"),
    ("reference", "End Test Output", "truncated"), ("reference", "test_hidden", "test_regression"),
])
def test_rejects_ambiguous_logs(evidence, label, old, new):
    """在 evidence 的 label 日志与报告同步把 old 改成 new，排除环境故障、错题、缺项和重复记录。"""
    d = evidence
    log = d.row[label]["stdout"]
    assert old in log
    d.row[label]["stdout"] = log.replace(old, new)
    path = d.folder / "preflight" / d.key / label / "test_output.txt"
    path.write_bytes((d.row[label]["stdout"] + "\n").encode())
    persist(d)
    with pytest.raises(ValueError, match="禁止补位"):
        verify(d)


def test_rejects_failure_on_counted_test(evidence):
    """原版异常来自正式计分目标时，即使强制把合成 evidence 的评分标记为通过也拒绝补位。"""
    d = evidence
    d.target, d.extra = d.extra, d.target
    variant(d, "ERROR")
    persist(d)
    with pytest.raises(ValueError, match="禁止补位"):
        verify(d)
