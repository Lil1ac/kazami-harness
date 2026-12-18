"""用虚构题目核对候补去重、分档与原登记复算，不使用真实研究、镜像或模型。"""

import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def reserves(monkeypatch):
    """使用 monkeypatch 隔离研究脚本的同名模块，返回候补模块，结束时恢复导入状态。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals/evolution-v1"))
    for name in ("reserves", "roster"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        yield importlib.import_module("reserves")
    finally:
        sys.modules.pop("reserves", None)
        sys.modules.pop("roster", None)


def task(number, difficulty="15 min - 1 hour"):
    """按虚构编号 number 和公开难度 difficulty 构造独立题，默认中档，各去重字段均彼此不同。"""
    return dict(instance_id=f"django__django-{number}", repo="django/django", version="test",
                difficulty=difficulty, problem_statement=f"Case {number}", base_commit=f"base-{number}",
                patch=f"@@ test @@\n-old{number}\n+new{number}", FAIL_TO_PASS=json.dumps([str(number), "shared"]))


def test_reserve_exclusion(reserves, monkeypatch):
    """在 reserves 中用 monkeypatch 固定可读优先级，核对保护题和各档候补之间的两号邻域及四种同源冲突。"""
    monkeypatch.setattr(reserves.r, "rank", str)
    data = [task(i) for i in (100, 102, 110, 120, 130, 140, 150, 152, 160, 170, 180, 190, 200, 210)]
    rows = {row["instance_id"]: row for row in reversed(data)}
    data[2]["base_commit"] = data[0]["base_commit"]
    data[3]["problem_statement"] = " cASE  100\n"
    data[4]["patch"] = "另一段上下文\n" + data[0]["patch"]
    data[5]["FAIL_TO_PASS"] = '["shared", "100"]'
    data[6]["difficulty"] = "<15 min fix"  # 第一条合格的短题也必须屏蔽中档近邻及同源题。
    for index, field in enumerate(("problem_statement", "patch", "base_commit", "FAIL_TO_PASS"), 8):
        data[index][field] = data[6][field]
    queues = reserves._queues(rows, set(rows), {data[0]["instance_id"]})
    assert queues == dict(short=["django__django-150"], medium=["django__django-200", "django__django-210"],
                          long=[])


@pytest.fixture
def synthetic(reserves, tmp_path, monkeypatch):
    """在 tmp_path 用原始登记逻辑生成虚构题单，通过 monkeypatch 替代外部数据读取，返回题单及输入。"""
    r = reserves.r
    source = tmp_path / "fixture.parquet"
    source.write_bytes(b"synthetic")
    for attr, value in dict(ROOT=tmp_path, HOME=tmp_path / "private", ORDER=tmp_path / "selection.json",
                            SOURCE=source, QUOTAS={"dev": (0, 1, 0), "test": (0, 2, 0)}).items():
        monkeypatch.setattr(r, attr, value)
    rows = [task(i) for i in range(100, 200, 10)]
    keys = [row["instance_id"] for row in rows]
    history = tmp_path / "output/baseline-v1/results.csv"
    history.parent.mkdir(parents=True)
    history.write_text("case\n" + keys[0] + "\n", encoding="utf-8")
    protocol = tmp_path / "evals/versions/protocol.json"
    r.put(protocol, dict(revision="fixed", dataset_sha256=r.digest(source)))
    exposed = {keys[1]}

    def exposure():
        """返回虚构历史曝光集合，测试可向其中新增题号模拟历史漂移。"""
        return exposed.copy()

    def reserved():
        """保留第三题，其余候选交给原始选题规则排除历史和开发题。"""
        return {keys[2]}, set(keys) - {keys[2]}

    def to_pylist():
        """补足外仓占位题至 500 条，核对输出仅含本仓数据。"""
        return rows + [dict(repo="other")] * (500 - len(rows))

    def read_table(path):
        """仅允许读取虚构 path，返回模拟 Parquet 表，避免单元测试依赖真实数据和读取器。"""
        assert path == source
        return SimpleNamespace(num_rows=500, to_pylist=to_pylist)

    pq = SimpleNamespace(read_table=read_table)
    monkeypatch.setitem(sys.modules, "pyarrow", SimpleNamespace(parquet=pq))
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", pq)
    monkeypatch.setattr(r, "exposure", exposure)
    monkeypatch.setattr(r, "reserved", reserved)
    original = r.register()
    return SimpleNamespace(plan=original, history=history, protocol=protocol, exposed=exposed,
                           rows=rows, keys=keys)


def test_reproduce_without_writes(reserves, synthetic, monkeypatch):
    """对 synthetic 登记重算两次，monkeypatch 拒绝写入，验证顺序稳定且所有原题和历史题均被屏蔽。"""
    def forbidden(*args, **kwargs):
        """若复算过程尝试通过 args 或 kwargs 写入正式材料，立即失败。"""
        raise AssertionError("只读复算禁止写入")

    r, sample = reserves.r, synthetic
    monkeypatch.setattr(r, "put", forbidden)
    rows, queues = reserves.pool(sample.plan)
    assert set(rows) == set(sample.keys)
    expected = sorted(set(sample.keys[3:]) - set(sample.plan["test"]), key=r.rank)
    assert queues == dict(short=[], medium=expected, long=[])
    sample.rows.reverse()
    assert reserves.pool(sample.plan) == (rows, queues)


@pytest.mark.parametrize("drift", ["snapshot", "history", "exposure", "version", "revision", "order", "duplicate"])
def test_refuse_changed_sources(reserves, synthetic, drift):
    """分别向 synthetic 引入一种 drift，验证 reserves 即使面对自洽但误排的清单也拒绝生成候补。"""
    r, sample = reserves.r, synthetic
    if drift == "snapshot":
        r.SOURCE.write_bytes(b"changed")
    elif drift == "history":
        sample.history.write_text("case\n", encoding="utf-8")
    elif drift == "exposure":
        sample.exposed.add(sample.keys[-1])
    elif drift == "version":
        sample.rows[0]["version"] = "other"
    elif drift == "revision":
        r.put(sample.protocol, dict(revision="other", dataset_sha256=r.digest(r.SOURCE)), update=True)
    elif drift == "order":
        sample.plan["test"].reverse()
        sha = r.put(r.ORDER, sample.plan, update=True)
        r.put(r.HOME / "registration.json", dict(sha=sha), update=True)
    else:
        sample.rows.append(sample.rows[0].copy())
    with pytest.raises(ValueError):
        reserves.pool(sample.plan)
