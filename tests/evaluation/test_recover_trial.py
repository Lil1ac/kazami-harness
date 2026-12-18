"""纯合成首题中断现场。禁止读取真实留出材料、调用模型或启动容器。"""

import asyncio
from copy import deepcopy
from hashlib import sha256
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest


@pytest.fixture
def scene(tmp_path, monkeypatch):
    """在 tmp_path 构造封存、计费和评分回执，借 monkeypatch 隔离所有外部执行，产出可篡改的合成现场。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    names = ("recover_trial", "roster", "prepare", "worker", "analysis")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    rt = importlib.import_module("recover_trial")
    analysis = importlib.import_module("analysis")
    r, prep, fp = rt.r, rt.prep, rt.fingerprint
    home = tmp_path / "h"
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "HOME", home)
    monkeypatch.setattr(r, "RUNS", home / "r")
    monkeypatch.delenv("CHATECNU_API_KEY", raising=False)
    archive, root = home / "before-structured", home / "study-rounds"
    key, rid, protocol = "django__django-42", str(uuid4()), fp("合成协议")
    identity = fp([rt.PREVIOUS, "test", "A", 0, key, "A", None])
    run = str(uuid5(NAMESPACE_URL, identity))
    slot = dict(case_id=key, run_id=run, strategy="A", repeat=0)
    receipt = dict(turn=1, purpose="execution", slot=run, run_id=run, arm="A", status="settled",
                   model="qwen4", tokens=12, error=None, unit="microcredits", charge=9)
    old = dict(active=dict(phase="test", identity=identity,
                           batch=dict(active=slot, ledger=[receipt], reason=None, seconds=2.5)), protocol=rt.PREVIOUS)
    r.put(home / "study-ac-revised/journal.json", dict(value=old, digest=fp(old)))
    progress = dict(slot=slot, report=rid, active=True, state="incomplete", stop=None, certificate=fp("证书"))
    r.put(home / "executions" / run / "progress.json", progress)
    folder = prep.report_folder(rid)
    script = "synthetic checks\n"
    environment = dict(image_id="fixed", grader_sha256=sha256(script.encode()).hexdigest())
    original = dict(schedule=[slot], config=prep.config().freeze_models().model_dump(mode="json"),
                    repository_guidance={"A": dict(strategy=None, digest=None)}, required_preflight="preflight",
                    repository_environments={key: environment}, experiment=dict(split="test"))
    r.put(folder / "protocol.json", original)
    report = dict(id=rid, state="incomplete", trials=[], stop_reason=None, mode="real_model", model_source="model.chat",
                  provider="custom-ecnu", model=prep.MODEL, active_trial=dict(**slot, execution_status="running"),
                  schedule=[slot], experiment=original["experiment"], environments={key: environment},
                  protocol_sha256=fp(original), preflight_source_id="preflight")
    report_path = folder / "report.json"
    report_sha = r.put(report_path, report)
    env = folder / "environments" / key
    env.mkdir(parents=True)
    (env / "image-files.z").write_bytes(b"")
    work = home / "w" / rt.WORK / run
    work.mkdir(parents=True)
    name, content = "example.py", "first\nsecond\n"
    (work / name).write_bytes(content.encode())
    write = dict(path=name, bytes_written=len(content), sha256=r.digest(work / name))
    events = [
        ("tool_requested", dict(call_id="one")),
        ("tool_result", dict(call_id="one", name="edit_file", result=dict(ok=True, data=write))),
        ("model_request_started", dict(model_turn=1, provider="custom-ecnu", requested_model=prep.MODEL,
                                       purpose="execution", guidance_applied=False)),
        ("model_http_attempt", dict(model_turn=1, attempt=1)),
        ("model_response", dict(model_turn=1, provider="custom-ecnu", response_model="qwen4",
                                purpose="execution", usage=dict(total_tokens=12))),
        ("assistant_message", dict(model_turn=1)),
        ("artifact_collection_started", {}),
    ]
    stream = [dict(seq=i, run_id=run, type=t, payload=p, elapsed_ms=i * 100)
              for i, (t, p) in enumerate(events, 1)]
    path = r.RUNS / run / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(json.dumps(e).encode() + b"\n" for e in stream))
    manifest = {}
    for file in list(home.rglob("*")):
        if file.is_file():
            relative = file.relative_to(tmp_path)
            copy = archive / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(file.read_bytes())
            manifest[relative.as_posix()] = r.digest(file)
    monkeypatch.setattr(rt, "MANIFEST", r.put(archive / "manifest.json", manifest))
    monkeypatch.setattr(rt, "CACHES", sha256(b"[]").hexdigest())
    strategy = dict(trigger=dict(event="start"), steps=[dict(action="hint", text="复查公开入口")])
    signature = rt.digest(rt.Strategy.model_validate(strategy))
    kept = dict(status="kept", digest=signature, proposal=dict(strategy=strategy))
    state = dict(best=1, plan=dict(baseline=None), rounds=[kept])
    frozen = dict(protocol=protocol, signatures=dict(A=None, C=signature), branches=dict(C=state))
    journal = dict(protocol=protocol)
    r.put(root / "journal.json", dict(value=journal, digest=fp(journal)))
    r.put(root / "winners.json", frozen)
    source = dict(FAIL_TO_PASS='["new"]', PASS_TO_PASS='["old"]', test_patch="diff --git a/tests/t b/tests/t\n")
    r.put(home / "record.json", source)
    bound = dict(report="preflight", image="fixed", certificate=progress["certificate"])

    def registry():
        """返回首题为合成题的固定题单，避免读取研究真题。"""
        return dict(test=[key])

    def decision(case):
        """断言 case 就是合成题，返回对应假证书，避免读取真实预检。"""
        assert case == key
        return bound

    def material(plan, case):
        """检查合成 plan 和 case，返回与虚拟官方记录同目录的套件路径。"""
        assert plan == registry() and case == key
        return home / "suite.json"

    def image_id(case):
        """对合成 case 返回假镜像编号，不执行 Docker。"""
        assert case == key
        return environment["image_id"]

    def capacity():
        """以合成磁盘容量检查替代主机探测，返回 None。"""

    calls = []
    fixture = SimpleNamespace(rt=rt, analysis=analysis, root=root, protocol=protocol, frozen=frozen,
                              work=work, name=name, identity=identity, stream=stream, ledger=[receipt], slot=slot,
                              report_path=report_path, report_sha=report_sha, calls=calls, incomplete=False,
                              patch=f"diff --git a/{name} b/{name}\nnew file mode 100644\nindex 0000000..1234567\n"
                                    f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1,2 @@\n+first\n+second\n")

    class SyntheticEnvironment:
        """只生成可审计的合成文件，不提供模型、工具或会话接口。"""

        def __init__(self, record, directory, config, python):
            """检查合成 record、独立目录 directory、配置 config 和未调用的 python，初始化空基线表。"""
            assert record == source and directory == root / "recovery/environment"
            assert config.requested_model == prep.MODEL and python == r.SWE
            self.baselines = {}  # 仅允许封存工作树进入试次映射。
            self.baseline = "base"  # 合成镜像的可信基线。
            self.generated = set()  # 合成镜像没有额外生成文件。

        async def prepare(self, expected, *, local_images_only):
            """检查 expected 与 local_images_only，返回固定环境摘要。"""
            assert expected == environment and local_images_only is True
            calls.append("prepare")
            return expected

        async def patch(self, workspace, output):
            """断言 workspace 只指向封存树，写入 output 并返回合成补丁。"""
            assert workspace == archive / work.relative_to(tmp_path)
            assert self.baselines == {str(workspace): self.baseline}
            calls.append("patch")
            output.write_bytes(fixture.patch.encode())
            return fixture.patch

        async def grade(self, patch, evidence):
            """在 evidence 模拟 patch 官方日志与逐例评分，返回真实校验器所需的结果结构。"""
            calls.append("grade")
            evidence.mkdir(parents=True)
            (evidence / "candidate.patch").write_bytes(patch.encode())
            (evidence / "eval.sh").write_bytes(script.encode())
            (evidence / "test_output.txt").write_bytes(b"synthetic")
            tests = dict(FAIL_TO_PASS=dict(success=["new"], failure=[]),
                         PASS_TO_PASS=dict(success=[] if fixture.incomplete else ["old"], failure=[]))
            official = dict(resolved=True, tests_status=tests)
            r.put(evidence / "official.json", official)
            return dict(status="passed", official=official)

    for module, field, value in ((r, "registry", registry), (prep, "decision", decision), (prep, "material", material),
                                 (prep, "image_id", image_id), (prep, "capacity", capacity),
                                 (rt, "RepositoryEnvironment", SyntheticEnvironment)):
        monkeypatch.setattr(module, field, value)
    yield fixture
    for name in names:
        sys.modules.pop(name, None)


def test_preserve_interruption_and_verify_once(scene):
    """使用 scene 验证补丁通过不补记交付，反复恢复只重读凭据，任何篡改都拒绝配对。"""
    s = scene
    prior = s.rt.prior()
    assert prior == dict(slot=s.slot, ledger=s.ledger, seconds=2.5) and not s.calls
    result = asyncio.run(s.rt.recover(s.protocol))
    assert asyncio.run(s.rt.recover(s.protocol)) == result
    assert result["report_sha256"] == s.report_sha == s.rt.r.digest(s.report_path)
    row = result["trial"]
    assert row["truth"] and row["regression"] and not row["delivery"] and not row["verified"]
    assert row["execution_status"] == "interrupted" and row["stop"] == s.rt.STOP and row["elapsed"] == 0.7
    assert (row["calls"], row["tokens"], row["cost"]) == (1, 12, 9)
    entry = dict(**result, **prior, identity=s.identity, phase="test", arm="A")
    assert s.analysis.paired_service(entry) == "ecnu-plus"
    assert s.calls == ["prepare", "patch", "grade"]
    for replacement in (dict(trial=dict(row, delivery=True)), dict(ledger=[dict(s.ledger[0], charge=0)]),
                        dict(phase="dev"), dict(recovery_sha256="other")):
        with pytest.raises(ValueError, match="改写"):
            s.rt.verify(dict(entry, **replacement))
    script = s.root / "recovery/grades" / s.slot["run_id"] / "eval.sh"
    script.write_bytes(b"altered")
    with pytest.raises(ValueError, match="脚本"):
        s.rt.verify(entry)


def test_no_pre_freeze_read_or_alternate_protocol(scene):
    """用 scene 的无获胜策略和错误协议模拟拒绝路径，证明不进入评分，也不阻碍旧账计费。"""
    s = scene
    with pytest.raises(ValueError, match="冻结"):
        asyncio.run(s.rt.recover("another"))
    s.frozen["branches"]["C"]["best"] = 0
    s.rt.r.put(s.root / "winners.json", s.frozen, update=True)
    with pytest.raises(ValueError, match="冻结"):
        asyncio.run(s.rt.recover(s.protocol))
    assert s.rt.prior()["ledger"] == s.ledger and not s.calls


@pytest.mark.parametrize("change", ["content", "extra", "report", "finished"])
def test_reject_changed_site(scene, change):
    """根据 change 修改 scene 原件、加入额外文件或终态，均应在评分前阻断。"""
    s = scene
    if change == "finished":
        (s.report_path.parent / (s.slot["run_id"] + ".patch")).write_bytes(b"other")
    else:
        target = {"content": s.work / s.name, "extra": s.work / "new.py", "report": s.report_path}[change]
        target.write_bytes(b"altered")
    with pytest.raises(ValueError):
        asyncio.run(s.rt.recover(s.protocol))
    assert not s.calls


def test_require_complete_receipts(scene):
    """以 scene 分别模拟尾部缺失、响应计量冲突和原 A 意外触发策略，拒绝不完整或不一致的回执。"""
    s = scene
    for stream in (s.stream[:-1], s.stream[:4] + s.stream[5:]):
        with pytest.raises(ValueError):
            s.rt._events(stream, s.slot, s.ledger)
    with pytest.raises(ValueError, match="账本"):
        s.rt._events(s.stream, s.slot, [dict(s.ledger[0], tokens=13)])
    altered = deepcopy(s.stream)
    altered[2]["payload"]["guidance_applied"] = True
    with pytest.raises(ValueError, match="策略"):
        s.rt._events(altered, s.slot, s.ledger)


@pytest.mark.parametrize("problem", ["unverified_patch", "missing_checks"])
def test_reject_partial_grade_and_do_not_rerun(scene, problem):
    """按 problem 修改 scene 补丁或遗漏官方回归检查，首次补评应失败且重试不得覆盖现场。"""
    s = scene
    if problem == "unverified_patch":
        s.patch = s.patch.replace("+second", "+different")
    else:
        s.incomplete = True
    with pytest.raises(ValueError, match="补丁|用例集合"):
        asyncio.run(s.rt.recover(s.protocol))
    with pytest.raises(ValueError, match="补评中断"):
        asyncio.run(s.rt.recover(s.protocol))
    assert s.calls == ["prepare", "patch"] + (["grade"] if s.incomplete else [])
