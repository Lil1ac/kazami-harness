"""只在项目临时目录构造阶段三的 32 次合成记录，不读取真实登记、试次或工作区凭据。"""

from copy import deepcopy
import csv
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5


SPEC = spec_from_file_location("_pair_stats", Path(__file__).with_name("analysis.py"))  # 只加载同目录的离线统计。
analysis = module_from_spec(SPEC)  # 不把同名脚本放入 sys.modules，不影响并行研究。
SPEC.loader.exec_module(analysis)
SECRET = "=PRIVATE-SYNTHETIC"  # 测试自由文本与表格公式注入，不使用真实敏感数据。


def save(path, data):
    """将合成对象 data 写入临时路径 path，创建所需目录并返回本次字节摘要。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, sort_keys=True).encode()
    path.write_bytes(raw)
    return analysis.sha(raw)


def synthetic(root, slot):
    """在临时 root 为 slot 建立合成回执，返回可公开的试次行，成本正好增加 10%。"""
    case, arm, run = slot["case"], slot["arm"], slot["run"]
    folder = root / ".runtime/pair-v1/trials" / run
    report = str(uuid5(NAMESPACE_URL, "report/" + run))
    passed = case in analysis.CONTROLS or arm == "CP" and case in analysis.FAULTS[:2] and slot["repeat"] == 1
    amount = 110 if arm == "CP" else 100
    digest = analysis.sha(b"patch")
    row = dict(run_id=run, case_id=case, strategy=arm, grade={"status": "passed" if passed else "failed"},
               patch_sha256=digest, entry=dict(status="verified", submitted_sha256=digest, patch_sha256=digest))
    stamp = save(folder / "r/.evaluations" / report / "report.json", {"trials": [row], "private": SECRET})
    public = dict(batch="pair", case=case, arm=arm, repeat=slot["repeat"], report=report, valid=True,
                  resolved=passed, delivered=passed, verified=True, complete=True, tokens=amount + 20,
                  calls=2, tools=21, reconnects=0, seconds=float(amount), cached=40, uncached=amount - 40,
                  responses={SECRET: 2}, stop="final_answer", patch=digest, peak=65, rereads=0)
    stats = dict(report_sha256=stamp, source=analysis.ARCHIVES[arm], entry="verified", status="completed",
                 grade=row["grade"]["status"], input_tokens=amount, output_tokens=20, private=SECRET)
    save(folder / "result.json", dict(run=run, public=public, stats=stats,
                                     net={"calls": 2, "statuses": [200, 200], "private": SECRET}))
    return public


def publish(root, data):
    """在隔离 root 内写入 data 公告并仅更新临时验真摘要，返回 None。"""
    stamp = save(root / "evals/pair-v1/published.json", data)
    save(root / ".runtime/pair-v1/verified.json", dict(publication=stamp, count=data["started"], calls=data["calls"]))


def prepare(root):
    """构造临时 root 下符合登记格式的合成全批，返回可供篡改测试的公告字典。"""
    public, private = root / "evals/pair-v1", root / ".runtime/pair-v1"
    arms = list(analysis.ARMS)
    archives = analysis.ARCHIVES.copy()
    cases = list(analysis.CASES)
    guide = save(public / "preregistration.md", SECRET)
    plan = dict(study="pair-v1", phase="pair", cases={"pair": cases}, seed=20261213, arms=arms, repeats=2,
                failures=list(analysis.FAULTS), controls=list(analysis.CONTROLS), base=archives["C"],
                model="ecnu-plus", max_trials=32, max_calls=1920, hypotheses=guide,
                limits=dict(max_tool_calls=40, max_model_turns=60))
    protocol = save(public / "protocol.json", plan)
    save(private / "plan.json", plan)
    order, slots = cases.copy(), []
    random.Random(20261213).shuffle(order)
    for position, case in enumerate(order):
        for repeat in (1, 2):
            for arm in (arms if (position + repeat) % 2 else arms[::-1]):
                run = str(uuid5(NAMESPACE_URL, f"pair-v1/pair/{case}/{arm}/{repeat}"))
                slots.append(dict(batch="pair", case=case, arm=arm, repeat=repeat, run=run))
    details = dict(id="pair", kind="development", arms=arms, planned=8, eligible=8, stable=0, repeats=2)
    driver = {"demo": "a" * 64}
    schedule = save(private / "schedule.json", dict(protocol=protocol, details=details, slots=slots,
                    digests=archives, sources={arm: arm for arm in arms}, driver=driver))
    seal = save(public / "seal.json", dict(protocol=protocol, batch=schedule, archives=archives, drivers=driver))
    save(private / "registration.json", dict(seal=seal))
    data = dict(state="complete", active=None, unsealed=True, protocol=protocol, archives=archives,
                batches=[dict(details, started=32, finished=32)], requested=plan["model"],
                max_trials=32, max_calls=1920, started=32, calls=64, trials=[synthetic(root, s) for s in slots])
    publish(root, data)
    return data


class PairTests(unittest.TestCase):
    """用合成批次验收解封边界、配对、决策、区间与脱敏文件。"""

    def setUp(self):
        """在项目 .tmp 下分配独占根和完整合成批次，退出每个测试时自动清理，不接触实际批次。"""
        temp = analysis.ROOT / ".tmp"
        temp.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=temp))).resolve()  # 唯一可读写的测试数据根。
        self.data = prepare(self.root)  # 当前用例的合成公告，更新后须显式发布。
        self.private = self.root / ".runtime/pair-v1"  # 仅该用例内的模拟证据目录。

    def test_gate_rejects_before_trial_access(self):
        """未解封、缺验真、编号重排及签发漂移均在读取任何试次之前失败，不产生报告。"""
        changed = deepcopy(self.data)
        changed["trials"][1]["arm"] = changed["trials"][0]["arm"]
        with patch.object(analysis, "project", side_effect=AssertionError("越界读取")) as reading:
            for data in [dict(self.data, **alter) for alter in (
                dict(unsealed=False), dict(unsealed="true"), dict(active="pair"), dict(state="running"),
                dict(calls=65), dict(archives={}), dict(started=31), dict(trials=self.data["trials"][::-1]),
            )] + [changed]:
                publish(self.root, data)
                with self.assertRaises(ValueError):
                    analysis.write_report(self.root)
            publish(self.root, self.data)
            for path in (self.private / "plan.json", self.private / "verified.json", self.private / "registration.json",
                         self.private / "schedule.json", self.root / "evals/pair-v1/preregistration.md"):
                original = path.read_bytes()
                if path.name in {"verified.json", "registration.json"}:
                    save(path, {"publication": "", "seal": ""})
                else:
                    path.write_bytes(original + b" ")
                with self.subTest(path=path.name), self.assertRaises(ValueError):
                    analysis.write_report(self.root)
                path.write_bytes(original)
            reading.assert_not_called()
        self.assertFalse((self.root / "output").exists())

    def test_receipts_are_bound(self):
        """拒绝公告和试次回执内容不一致、归档错配或宿主报告被替换的情形。"""
        _, _, slots = analysis.released(self.root)
        folder = self.private / "trials" / slots[-1]["run"]
        path = folder / "result.json"
        original = json.loads(path.read_bytes())
        for section, key, value in (("public", "tokens", 0), ("stats", "source", "1" * 64),
                                    ("stats", "input_tokens", None), ("net", "calls", 0)):
            bad = deepcopy(original)
            bad[section][key] = value
            save(path, bad)
            with self.assertRaises(ValueError):
                analysis.write_report(self.root)
        save(path, original)
        save(folder / "r/.evaluations" / original["public"]["report"] / "report.json", {})
        with self.assertRaises(ValueError):
            analysis.write_report(self.root)
        self.assertFalse((self.root / "output").exists())

    def test_distinct_faults_and_per_control_thresholds(self):
        """只有两道不同故障题提升才满足质量；即便净胜也不能掩盖任一对照题的交付下降。"""
        _, rows = analysis.load_rows(self.root)
        result = analysis.summarize(rows)
        main = result["groups"]["全部启动"]
        self.assertEqual((main["C"]["delivered"], main["CP"]["delivered"]), (8, 10))
        self.assertEqual(main["delivered"], dict(wins=2, losses=0, ties=14, pp=12.5))
        self.assertTrue(result["numerical"])
        adjusted = deepcopy(rows)
        for r in adjusted:
            if r["arm"] == "CP" and r["case"] in analysis.FAULTS[:2]:
                r["delivered"] = r["resolved"] = r["case"] == analysis.FAULTS[0]
        self.assertFalse(analysis.summarize(adjusted)["quality"])
        cp = next(r for r in rows if r["arm"] == "CP" and r["case"] == analysis.CONTROLS[0])
        cp.update(delivered=False, passed_undelivered=True)
        result = analysis.summarize(rows)
        self.assertTrue(result["quality"])
        self.assertEqual(result["decline"], [(analysis.CONTROLS[0], "delivered")])
        self.assertFalse(result["numerical"])

    def test_metering_and_exact_boundary(self):
        """输入和中位数恰增 10% 可通过；单侧缺测时保留全部启动，未缓存未知与零分母保持未知。"""
        _, rows = analysis.load_rows(self.root)
        self.assertTrue(analysis.summarize(rows)["cost_ok"])
        cp = [r for r in rows if r["arm"] == "CP"]
        cp[0]["input_tokens"] += 1
        self.assertFalse(analysis.summarize(rows)["cost_ok"])
        cp[0].update(complete=False, input_tokens=None, output_tokens=None, cached=None, uncached=None, clean=False)
        cp[1].update(valid=False, delivered=False, resolved=False, clean=False)
        cp[2].update(reconnects=1, clean=False)
        cp[3]["model_sha256"] = None
        cp[4].update(cached=None, uncached=None)
        groups = analysis.summarize(rows)["groups"]
        self.assertEqual([groups[k]["n"] for k in ("全部启动", "双侧可评分", "双侧用量完整", "可比成本",
                                                  "同名响应", "排除异常", "同名且排除异常")], [16, 15, 15, 14, 13, 13, 12])
        self.assertIsNone(groups["全部启动"]["CP"]["input_tokens"])
        self.assertIsNone(groups["可比成本"]["uncached"])
        self.assertEqual(groups["全部启动"]["CP"]["tokens"], 16 * 130)
        for r in cp:
            r.update(complete=False, input_tokens=None, output_tokens=None, clean=False)
        result = analysis.summarize(rows)
        self.assertIsNone(result["cost_ok"])
        self.assertIsNone(result["groups"]["可比成本"]["interval"]["resolved"])
        self.assertFalse(result["numerical"])

    def test_repetition_cluster_and_unchanged_rates(self):
        """同一题两次必定一胜一负时题级区间严格为零，误按 16 次独立重采样则不成立。"""
        _, rows = analysis.load_rows(self.root)
        for row in rows:
            row["delivered"] = row["resolved"] = (row["arm"] == "CP") == (row["repeat"] == 1)
        result = analysis.summarize(rows)
        groups = result["groups"]
        self.assertEqual(groups["全部启动"]["interval"]["delivered"], (0, 0))
        self.assertEqual(groups["重复 1"]["resolved"]["pp"], 100)
        self.assertEqual(groups["重复 2"]["resolved"]["pp"], -100)
        self.assertEqual(groups["C 先运行"]["n"], 8)
        self.assertFalse(result["quality"])

    def test_clean_quality_does_not_require_usage(self):
        """排除重连、超时或网关异常；保留全程响应正常但用量缺失的可判质量，成本另取交集。"""
        _, _, slots = analysis.released(self.root)
        for i, changes in enumerate(({"reconnects": 1}, {"stop": "model_turn_timeout"}, {},
                                     {"complete": False, "cached": None, "uncached": None})):
            trial = self.data["trials"][i * 2]
            trial.update(changes)
            target = self.private / "trials" / slots[i * 2]["run"] / "result.json"
            receipt = json.loads(target.read_bytes())
            if i == 2:
                receipt["net"]["statuses"] = [200, 503]
                trial.update(complete=False, cached=None, uncached=None)
            save(target, dict(receipt, public=trial))
        publish(self.root, self.data)
        _, rows = analysis.load_rows(self.root)
        groups = analysis.summarize(rows)["groups"]
        self.assertEqual(groups["排除异常"]["n"], 13)
        self.assertEqual(groups["排除异常且用量完整"]["n"], 12)
        self.assertIsNone(groups["排除异常"]["input_tokens"])
        self.assertEqual(groups["排除异常且用量完整"]["input_tokens"], analysis.Decimal("0.1"))

    def test_exports_and_missing_usage(self):
        """按公告重新投影缺测、未知响应、耗尽和注入文本，核对行数、脱敏、格式和可重复性。"""
        _, _, slots = analysis.released(self.root)
        for i, changes in enumerate([dict(stop="max_tool_calls", tools=40), dict(stop="batch_rejected", tools=38),
                                     dict(complete=False, cached=None, uncached=None, responses={SECRET: 1}),
                                     dict(stop=SECRET), dict(responses={SECRET + "2": 2})]):
            public = self.data["trials"][i]
            public.update(changes)
            path = self.private / "trials" / slots[i]["run"] / "result.json"
            receipt = json.loads(path.read_bytes())
            save(path, dict(receipt, public=public))
        publish(self.root, self.data)
        _, rows = analysis.load_rows(self.root)
        self.assertTrue(rows[0]["exhausted"] and rows[0]["budget_exit"])
        self.assertTrue(rows[1]["budget_exit"] and not rows[1]["exhausted"])
        self.assertIsNone(rows[2]["input_tokens"])
        self.assertIsNone(rows[2]["model_sha256"])
        self.assertFalse(analysis.pair_rows(rows)[2]["same"])
        folder = analysis.write_report(self.root)
        self.assertEqual(folder, self.root / "output/pair-v1/real")
        files = {p.name: p.read_bytes() for p in folder.iterdir()}
        self.assertEqual(set(files), {"report.md", "report.csv", "pairs.csv"})
        analysis.write_report(self.root)
        for name, raw in files.items():
            self.assertEqual((folder / name).read_bytes(), raw)
            self.assertNotIn(SECRET.encode(), raw)
            self.assertNotIn(str(self.root).encode(), raw)
        for name, size in (("report.csv", 32), ("pairs.csv", 16)):
            records = list(csv.DictReader(files[name].decode("utf-8-sig").splitlines()))
            self.assertEqual(len(records), size)
            self.assertTrue(all(None not in row for row in records))
        columns = None
        for line in files["report.md"].decode().splitlines():
            if line.startswith("|"):
                columns = columns or line.count("|")
                self.assertEqual(columns, line.count("|"))
            else:
                columns = None


if __name__ == "__main__":
    unittest.main()
