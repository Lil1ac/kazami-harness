"""在临时目录核验 study-v5 的题单边界与镜像归属，测试绝不连接 Docker 或模型服务。"""

from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import uuid4

import pytest


PUBLIC = Path(__file__).resolve().parents[2] / "evals/study-v5"  # 固定脚本路径，不加载工作区凭据。
KEY = "fake__project-123"  # 伪造的合法仓库题号。
IMAGE = "sha256:" + "a" * 64  # 测试中首次取得的镜像身份。
OTHER = "sha256:" + "b" * 64  # 模拟标签后续指向了不同镜像。


@pytest.fixture
def study(monkeypatch, tmp_path):
    """使用 monkeypatch 和隔离的 tmp_path 返回脚本模块，所有新记录只写测试目录。"""
    monkeypatch.syspath_prepend(str(PUBLIC))
    helper = SimpleNamespace(**runpy.run_path(str(PUBLIC / "prepare.py")))
    m = helper.m
    monkeypatch.setattr(m, "HOME", tmp_path)
    monkeypatch.setattr(m, "DATA", tmp_path / "materials")
    monkeypatch.setattr(m, "ROSTER", m.DATA / "roster.json")
    return helper


def test_study_selection_and_offline_certified_split(study):
    """用 study 的公开元数据检查 8 个独立层、24 个候选和原 30 题保留集边界。"""
    m = study.m
    plan, index = m.legacy()
    selected = m.read(m.SELECTION)
    original = {r["instance_id"] for r in plan["cases"]} | set(plan["excluded"])
    ids = [key for group in selected["groups"] for key in group]
    assert len(ids) == len(set(ids)) == 24 and not set(ids) & original
    assert all(len(group) == 3 for group in selected["groups"])
    assert all(not study.number_near(key, original | (set(ids) - {key})) for key in ids)
    assert len({r["base_commit"] for r in selected["candidates"]}) == 24
    # 正式题始终按原题单排序，不能用已失效的两道题或候补填平分母。
    decisions = {group[0]: dict(status="passed") for group in selected["groups"]}
    assert len({k.rpartition("-")[0] for k in decisions}) == 8
    assert all(not k.startswith("django__") for k in decisions)
    assert len(set(selected["ablation_history"])) == len(set(selected["ablation_slots"])) == 3
    assert len([v for v in index.values() if v["status"] == "passed"]) == 32


@pytest.mark.parametrize(("failure", "expected"), [(b"TLS handshake timeout", 2), (b"unexpected EOF", 2),
                                                   (b"access denied", 1), (b"manifest unknown", 1)])
def test_pull_backoff(study, monkeypatch, tmp_path, failure, expected):
    """由 study、monkeypatch 和 tmp_path 模拟下载 failure，确认只按 expected 次数调用同一标签。"""
    m = study.m
    commands = []
    waits = []

    def download(argv, stdout, **kwargs):
        """记录命令 argv，向 stdout 写入失败或成功日志，核对 kwargs 中的超时并返回退出码。"""
        assert kwargs["timeout"] == 1200
        commands.append(argv)
        stdout.write(failure if len(commands) == 1 else b"ok")
        return SimpleNamespace(returncode=int(len(commands) == 1))

    def identity(tag):
        """用 tag 模拟只在第二次成功后出现的镜像 ID。"""
        assert tag == KEY
        return IMAGE if len(commands) > 1 else None

    monkeypatch.setattr(m, "identity", identity)
    monkeypatch.setattr(m, "operational", lambda: None)  # 空环境检查，避免测试依赖宿主磁盘。
    monkeypatch.setattr(m, "time", SimpleNamespace(sleep=waits.append))
    monkeypatch.setattr(m, "subprocess", SimpleNamespace(run=download, STDOUT=-2))
    if expected == 2:
        assert m.acquire(KEY, tmp_path) == IMAGE
    else:
        with pytest.raises((RuntimeError, m.MissingManifest)):
            m.acquire(KEY, tmp_path)
    assert commands == [["docker", "pull", KEY]] * expected
    assert waits == ([5] if expected == 2 else [])
    assert len(list(tmp_path.glob("pull-*.log"))) == expected


def test_study_roster_and_reserve_are_ordered(study, monkeypatch):
    """基于 study 和 monkeypatch 固定替补条件，未执行的前序候选不可被后序通过记录跳过。"""
    m = study.m
    plan, index = m.legacy()
    selected = m.read(m.SELECTION)
    first, second, third = selected["groups"][0]
    decisions = {group[0]: dict(status="passed") for group in selected["groups"][1:]}
    decisions[third] = dict(status="passed")
    assert study.choose_available(selected, decisions)[1] == [first]
    decisions[first] = dict(status="rejected")
    assert study.choose_available(selected, decisions)[1] == [second]
    decisions[second] = dict(status="passed")
    specs = m.DATA / "specs.json"
    m.put(specs, {})
    monkeypatch.setitem(study.roster.__globals__, "SPECS", specs)
    roster = study.roster(plan, index, selected, decisions)
    assert roster["dev"][:4] == selected["original_dev"] and roster["dev"][4] == second
    assert roster["ablation"][3] == second and len(roster["ablation"]) == 6
    assert len(roster["formal"]) == 28 and len(roster["planned_formal"]) == 30
    assert len(roster["stability"]) == 4 and len(roster["planned_stability"]) == 6
    assert not set(roster["unavailable"]) & set(roster["formal"])


@pytest.mark.parametrize("marker", ["plan.json", "materials/roster.json", "trials/abc/requests.jsonl"])
def test_study_frozen_after_first_request(study, marker):
    """在 study 写入 marker 指定的任一封存或发单标记后，拒绝重抽和替补。"""
    study.guard()
    study.m.put(study.m.HOME / marker, {})
    with pytest.raises(ValueError, match="封存"):
        study.guard()


def test_study_cert_checks_raw_hash_without_formal_prompt(study):
    """以 study 构造不可解析的原件验证盲态复核；只要字节变化即拒绝。"""
    m = study.m
    folder = m.DATA / "runs/.evaluations" / str(uuid4())
    metadata = dict(instance_id=KEY, repo="fake/project", base_commit="a" * 40)
    for name in ("record", "suite"):
        metadata[name + "_sha256"] = m.put(m.DATA / "cases" / KEY / (name + ".json"), {})
    files = {}
    for name in ("report.json", "protocol.json", f"preflight/{KEY}/baseline/official.json",
                 f"preflight/{KEY}/reference/official.json"):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not-json")
        files[name] = m.digest(path)
    env = dict(repository="fake/project", base_commit=metadata["base_commit"], image=m.tag_for(KEY), image_id=IMAGE,
               grader="swebench==4.1.0", grader_sha256="b" * 64, network="none", cpus=2, memory_bytes=4294967296)
    cert = dict(report_id=folder.name, files=files, external_model_requests=0, environments={KEY: env})
    row = dict(status="passed", image_id=IMAGE, script=env["grader_sha256"], report=folder.name,
               certificate=m.put(folder / "preflight-certificate.json", cert))
    assert m.verify(m.DATA, metadata, row)[0] == env
    (folder / "report.json").write_bytes(b"changed")
    with pytest.raises(ValueError, match="评分原件"):
        m.verify(m.DATA, metadata, row)


def test_study_image_ownership_and_busy_guard(study, monkeypatch):
    """在 study 中用 monkeypatch 模拟 Docker，无归属、被占用或指纹变化时绝不发送删除指令。"""
    m = study.m
    machine = {"image": IMAGE, "busy": False}
    removals = []

    def ready():
        """模拟资源已就绪，无返回值或外部检查。"""

    def identity(tag):
        """校验 tag 并返回当前模拟镜像 ID，无实际 Docker 调用。"""
        assert tag == m.tag_for(KEY)
        return machine["image"]

    def acquire(tag, directory):
        """模拟向 directory 写入 tag 下载记录，返回首次取得的镜像 ID。"""
        assert directory.is_dir() and tag == m.tag_for(KEY)
        machine["image"] = IMAGE
        return IMAGE

    def used(argv, timeout):
        """核对 argv 与超时秒数 timeout，仅返回模拟容器列表字节。"""
        assert argv[-1] == f"ancestor={IMAGE}" and timeout > 0
        return b"abc" if machine["busy"] else b""

    def remove(argv, **kwargs):
        """按 argv 和 kwargs 核对只移除一个标签且不强制，记录调用，无实际副作用。"""
        assert argv == ["docker", "image", "rm", "--no-prune", m.tag_for(KEY)] and kwargs["check"]
        machine["image"] = None
        removals.append(argv[-1])

    monkeypatch.setattr(m, "operational", ready)
    monkeypatch.setattr(m, "identity", identity)
    monkeypatch.setattr(m, "acquire", acquire)
    monkeypatch.setattr(m, "subprocess", SimpleNamespace(check_output=used, run=remove, DEVNULL=-3))
    assert m.lifecycle(KEY, IMAGE) == IMAGE
    m.lifecycle(KEY, IMAGE, release=True)
    assert not removals
    machine["image"] = None
    assert m.lifecycle(KEY, IMAGE) == IMAGE
    machine["image"] = OTHER
    with pytest.raises(ValueError, match="身份变化"):
        m.lifecycle(KEY, IMAGE, release=True)
    machine.update(image=IMAGE, busy=True)
    with pytest.raises(ValueError, match="容器占用"):
        m.lifecycle(KEY, IMAGE, release=True)
    assert not removals
    machine["busy"] = False
    m.lifecycle(KEY, IMAGE, release=True)
    m.lifecycle(KEY, IMAGE, release=True)
    assert removals == [m.tag_for(KEY)]
