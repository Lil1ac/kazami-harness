"""合成小工单黑盒测试。只用临时目录、内存传输与自编回执，不读取实际工单，不访问网络或 Docker。"""

import asyncio
import io
import json
from pathlib import Path
import tarfile
from uuid import uuid4

import httpx
import pytest

from agent_harness.config import load_config
from tests.helpers.streaming import model_stream_response


@pytest.fixture
def host(monkeypatch, tmp_path):
    """借 monkeypatch 将全部研究路径和槽位替换为 tmp_path，返回临时工单所需模块和单个槽位。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "evals/study-v5"))
    import batches
    import registry as r
    import ticket_prepare as tp
    import ticket_worker as tw
    import ticket_receipts as tr

    item = dict(batch="tickets", case="T01", arm="H0", repeat=1, run=str(uuid4()))
    monkeypatch.setattr(r, "TRIALS", tmp_path / "runs")
    monkeypatch.setattr(tp, "PLAN", tmp_path / "plan.json")
    monkeypatch.setattr(tp, "SUITE", "0" * 64)

    def fake_batch(name):
        """接受工单批次名 name，返回仅在临时目录有效的测试登记。"""
        assert name == "tickets"
        return dict(slots=[item], sources={"H0": "H0"}, digests={"H0": "a" * 64})

    async def local_image(self, args, deadline=None):
        """模拟本机 Linux 镜像检查，限制 args 仅可为查询，deadline 不应开启试次倒计时。"""
        assert args[:2] == ["image", "inspect"] and args[-1] == self.image and deadline is None
        return {"stdout": self.image + " linux\n"}

    monkeypatch.setattr(batches, "load_batch", fake_batch)
    monkeypatch.setattr(batches, "SAFETY", tmp_path / "pause")
    monkeypatch.setattr(tw.TicketEnvironment, "control", local_image)
    return tp, tw, tr, item


def sample(tp):
    """按 tp 的公共接口结构生成独立合成目录和预检证书，返回目录、题面与文件。"""
    prompt = "把 color.txt 改为蓝色，保持原始文本文件。"
    files = {"color.txt": "red\r\n", "notice.txt": "错误时也保留\n"}
    rows = [dict(ticket_id=f"T{i+1:02d}", category=("feature", "bugfix", "refactor", "resume")[i // 3],
                 issue_sha256=tp.r.sha(prompt.encode()), baseline_sha256=tp.r.sha(tp.canonical(files))) for i in range(12)]
    image = "sha256:" + "9" * 64
    catalog = dict(schema=tp.SCHEMA, suite_sha256=tp.SUITE, cases=rows)
    pre = dict(schema=tp.SCHEMA, suite_sha256=tp.SUITE, mode="container", passed=True, image=image,
               cases=[dict(ticket_id=v["ticket_id"], passed=True, regression_count=1, target_count=1) for v in rows])
    return dict(goal=tp.r.GOAL, catalog=catalog, probe=True, image=image, preflight=pre), prompt, files


@pytest.mark.parametrize("terminal", ["completed", "truncated", "missing_usage", "infrastructure"])
def test_ticket_roundtrip_and_evidence(host, monkeypatch, terminal):
    """在 host 运行真实文件工具与模拟 SSE。用 monkeypatch 隔离接口，检查 terminal 各终态与评分分离。"""
    tp, tw, tr, item = host
    plan, prompt, files = sample(tp)
    tp.r.store(tp.PLAN, plan)
    slot = tp.r.TRIALS / item["run"]
    issued = []

    def black_box(*args, payload=None):
        """按 args 返回模拟工单或独立评分，检查 payload 字节、执行顺序、镜像和全量文件。"""
        issued.append(args[0])
        if args[0] == "issue":
            assert payload is None and args == ("issue", item["case"])
            return 0, dict(plan["catalog"]["cases"][0], schema=tp.SCHEMA, suite_sha256=tp.SUITE,
                           files=files, problem_statement=prompt, allowed_paths=["color.txt"])
        assert args == ("grade", item["case"], "--image", plan["image"])
        assert (slot / "r" / item["run"] / "summary.json").exists()
        candidate = dict(files, **{"color.txt": "blue\n"})
        assert payload == tp.canonical({"files": candidate})
        if terminal == "infrastructure" and len(issued) == 2:
            return 2, dict(reason="infrastructure", scorable=False, passed=False, checks={})
        return 0, dict(schema=tp.SCHEMA, suite_sha256=tp.SUITE, ticket_id=item["case"], image=plan["image"],
                       candidate_sha256=tp.r.sha(tp.canonical(candidate)), scorable=True, passed=True, reason="passed",
                       checks={k: dict(passed=1, total=1) for k in ("smoke", "regression", "target")})

    def respond(request):
        """对内存 request 返回预先编排的工具调用、结束帧，禁止输入命题与评分材料。"""
        assert str(request.url) == tp.r.ENDPOINT and issued == ["issue"]
        body = json.loads(request.content)
        assert body["model"] == tp.r.MODEL and body["max_tokens"] == 4096
        assert prompt in str(body["messages"]) and "allowed_paths" not in str(body["messages"])
        assert str(slot).replace("\\", "/") not in str(body).replace("\\\\", "/")
        transport.count += 1
        if transport.count == 1:
            call = dict(name="write_file", arguments=json.dumps(dict(path="color.txt", content="blue\n", overwrite=True)))
            msg = dict(role="assistant", tool_calls=[dict(id="w", function=call, type="function")])
        else:
            assert transport.count == 2
            msg = dict(role="assistant", content="已完成")
        reason = "length" if terminal == "truncated" else "stop"
        frame = dict(model="local-script", choices=[dict(message=msg, finish_reason=(
            "tool_calls" if "tool_calls" in msg else reason))])
        if terminal != "missing_usage" or transport.count == 1:
            frame["usage"] = dict(prompt_tokens=5, completion_tokens=3, total_tokens=8)
        return model_stream_response(200, json=frame)

    monkeypatch.setattr(tp, "interface", black_box)
    transport = httpx.MockTransport(respond)
    transport.count = 0  # 仅统计本测试收到的内存请求。
    cfg = load_config(overrides=dict(limits=tp.r.LIMITS, memory=dict(use=False, capture=False),
                                     tools=tp.TOOLS, permission_policy=dict(command="allow", verification="allow")))
    report = asyncio.run(tw.ticket(item, slot, cfg, transport, "fixture-only"))
    assert transport.count == 2 and issued == ["issue", "grade"]
    worker = dict(id=report["id"], snapshot="a" * 64, run=item["run"])
    net = dict(calls=2, reconnects=0, statuses=[200, 200], transport="scripted")
    result = tr.collect_ticket(item, slot, worker, net)
    row = result["public"]
    if terminal == "infrastructure":
        import batches

        assert not row["valid"] and not row["delivered"] and result["stats"]["grade"] == "infrastructure_error"
        tp.r.store(slot / "worker.json", worker)
        tp.r.store(slot / "result.json", result)
        with pytest.raises(ValueError, match="安全暂停"):
            tr.rescore(item["run"])
        batches.SAFETY.touch()
        receipt = tr.rescore(item["run"])
        assert tp.r.read(receipt)["regrade"]["receipt"]["passed"] and tp.r.read(slot / "result.json") == result
        with pytest.raises(ValueError, match="已有恢复"):
            tr.rescore(item["run"])
        assert issued == ["issue", "grade", "grade"] and transport.count == 2
        return
    assert row["delivered"] == (terminal != "truncated") and row["resolved"] and row["verified"] is None
    assert row["tokens"] == (8 if terminal == "missing_usage" else 16) and row["tools"] == 1
    assert row["responses"] == {"local-script": 2} and row["complete"] == (terminal != "missing_usage")
    if terminal == "missing_usage":
        assert row["peak"] is None and result["stats"]["input_tokens"] is None
    assert all(v not in str(result) for v in ("fixture-only", "color.txt", "notice.txt", "blue", prompt))
    path = slot / "r/.evaluations" / report["id"] / "candidate.patch"
    path.write_bytes(b"replaced")
    with pytest.raises(ValueError, match="补丁"):
        tr.collect_ticket(item, slot, worker, net)


def test_boundaries_and_full_tree(host, tmp_path):
    """按 host 校验 tmp_path 内新建、删除及只读文件的传输，拒绝凭证或工单发生漂移。"""
    tp, tw, tr, _ = host
    plan, _, original = sample(tp)
    catalog = tp.validate_plan(plan)["T01"]
    plan["preflight"]["mode"] = "local_trusted"
    with pytest.raises(ValueError, match="预检"):
        tp.validate_plan(plan)
    with pytest.raises(ValueError, match="镜像"):
        tp.valid_image("python:3.12-slim")
    root = tmp_path / "work"
    root.mkdir()
    for name, text in original.items():
        (root / name).write_bytes(text.encode())
    before = tw.snapshot(root)
    candidate = {"notice.txt": "错误时也保留\n", "new.py": "x=2"}
    after = ({name: text.encode() for name, text in candidate.items()}, {"."})
    tw.sync(root, before, tw.unpack(tw.archive(*after)))
    assert tw.snapshot(root) == after
    tp.r.store(tmp_path / "baseline.json", original)
    f = tr.freeze(tmp_path, original, candidate)
    assert json.loads(tr.check_files(tmp_path, f, catalog)) == {"files": candidate}
    assert tr.changes(original, original) == b""
    assert b"deleted file" in tr.changes(original, candidate)
    with pytest.raises(ValueError, match="过大"):
        tr.freeze(tmp_path, original, {"big": "x" * tp.MAX_BYTES})


@pytest.mark.parametrize("name,kind,mode", [
    ("testbed/../outside", tarfile.REGTYPE, 0o644), ("testbed/aux.txt", tarfile.REGTYPE, 0o644),
    ("testbed/danger", tarfile.SYMTYPE, 0o644), ("testbed/danger", tarfile.LNKTYPE, 0o644),
    ("testbed/special", tarfile.FIFOTYPE, 0o644), ("testbed/exe", tarfile.REGTYPE, 0o755),
])
def test_reject_unsafe_archive(host, name, kind, mode):
    """让 host 处理文件名 name、类型 kind 和模式 mode 各异的坏归档，不允许解包到宿主。"""
    _, tw, _, _ = host
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        folder = tarfile.TarInfo("testbed")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        member = tarfile.TarInfo(name)
        member.type, member.mode = kind, mode
        tar.addfile(member)
    with pytest.raises(ValueError):
        tw.unpack(stream.getvalue())


def test_grade_integrity(host):
    """通过 host 区分评分无效、可判失败、补丁漂移和伪造通过，避免混入分数。"""
    tp, _, tr, item = host
    plan, _, _ = sample(tp)
    hashes = dict(candidate_sha256="b" * 64, patch_sha256="c" * 64)
    receipt = dict(schema=tp.SCHEMA, suite_sha256=tp.SUITE, ticket_id=item["case"], image=plan["image"],
                   candidate_sha256=hashes["candidate_sha256"], checks={}, reason="out_of_scope", scorable=True,
                   passed=False)
    grade = dict(code=0, receipt=receipt, **hashes)
    assert tr.evaluate_grade(grade, plan, item["case"], hashes) == (True, False, "failed")
    receipt.update(reason="passed", passed=True)
    with pytest.raises(ValueError, match="计数"):
        tr.evaluate_grade(grade, plan, item["case"], hashes)
    receipt.update(reason="infrastructure", passed=False, scorable=False)
    grade["code"] = 2
    assert tr.evaluate_grade(grade, plan, item["case"], hashes) == (False, False, "infrastructure_error")
    receipt["candidate_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="身份"):
        tr.evaluate_grade(grade, plan, item["case"], hashes)
