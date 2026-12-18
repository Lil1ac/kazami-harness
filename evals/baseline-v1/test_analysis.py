"""独立基线的本地合成测试。全部输入输出均在临时目录，禁止使用真实协议或回执。"""

import csv
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = spec_from_file_location("_baseline_analysis", Path(__file__).with_name("analysis.py"))
analysis = module_from_spec(spec)  # 按文件定位，避免导入其他实验的同名统计模块。
spec.loader.exec_module(analysis)
r = analysis.r  # 测试仅复用固定设计与 JSON 存取，所有可变路径在准备阶段重定向。


def synthetic(slot, cases):
    """用槽位 slot 及模拟题单 cases 构造一份含无关私密字段的假回执，返回字典。"""
    formal = slot["batch"] == "formal"
    h0 = slot["arm"] == "H0"
    index = cases[slot["batch"]].index(slot["case"])
    repeat = slot["repeat"]
    valid = not formal or not ((not h0 and index == 4) or (h0 and index == 3 and repeat == 3))
    complete = not (formal and h0 and index == 5)
    delivered = index == 2 or h0 and (index == 0 or index == 1 and repeat == 2)
    resolved = delivered or h0 and index == 6
    model = "other-model" if h0 and index == 8 else "same-model"
    public = dict(batch=slot["batch"], case=slot["case"], arm=slot["arm"], repeat=repeat,
                  report=slot["run"], valid=valid, resolved=resolved, delivered=delivered,
                  verified=(delivered or index == 7) if formal and h0 else None,
                  stop="completed", calls=2, complete=complete, tokens=100 if complete else 30,
                  tools=2, seconds=repeat * 1.5, responses={model: 2}, patch="b" * 64, reconnects=1,
                  cached=40 if complete else None, uncached=30 if complete else None,
                  peak=50 if complete else None, rereads=1)
    grade = "infrastructure_error" if not valid else "passed" if resolved else "failed"
    return dict(run=slot["run"], public=public, private="PRIVATE-BODY",
                stats=dict(grade=grade, input_tokens=70, output_tokens=30, source="PRIVATE-SOURCE",
                           read_bytes=100, duplicate_bytes=5, grade_reason="PRIVATE-REASON"),
                net=dict(calls=2, reconnects=1, headers="PRIVATE-HEADERS"))


class AnalysisTest(unittest.TestCase):
    """用独立的合成协议覆盖两阶段解封、统计分母和脱敏导出。"""

    def setUp(self):
        """每项测试开始前生成临时协议和 84 个合成槽位；无参数和返回值，测试后自动还原路径。"""
        root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))).resolve()
        home = root / ".runtime/baseline-v1"
        self.enterContext(patch.multiple(r, ROOT=root, HERE=root / "evals/baseline-v1", HOME=home,
                                         TRIALS=home / "trials", PLAN=home / "plan.json"))
        self.assertIs(analysis.metrics.r, r)
        formal = ["django__django-100", *[f"example__demo-{i}" for i in range(101, 128)]]
        cases = dict(formal=formal, stability=formal[:4], tickets=[f"T{i:02d}" for i in range(1, 13)])
        plan = dict(study=r.STUDY, cases=cases, base=r.BASE, model=r.MODEL, limits=r.LIMITS,
                    seed=r.SEED, arms=r.ARMS, phases=r.CAPS, max_trials=84, max_calls=5040)
        r.store(r.PLAN, plan)
        r.store(r.HERE / "protocol.json", plan)
        batches, trials = [], []
        for phase in r.PHASES:
            details, slots = r.design(phase, r.ARMS[phase], cases)
            batches.append(dict(**details, started=len(slots), finished=len(slots)))
            for slot in slots:
                receipt = synthetic(slot, cases)
                trials.append(receipt["public"])
                r.store(r.TRIALS / slot["run"] / "result.json", receipt)
        # 原始合成公告。反例只修改深拷贝，避免一个拒绝条件掩盖另一个。
        self.data = dict(protocol=r.digest(r.PLAN), requested=r.MODEL, state="complete", unsealed=True,
                         active=None, max_trials=84, max_calls=5040, calls=168, started=84,
                         archives={"H0": r.BASE}, batches=batches, trials=trials)
        r.store(r.HERE / "published.json", self.data)

    def test_incomplete_blocks_both(self):
        """检查未解封、未终结、错位或计量冲突时两边都不能接触试次目录；无参数和返回值。"""
        variants = [dict(self.data, **diff) for diff in (
            dict(unsealed=False), dict(unsealed="true"), dict(state="running"), dict(active="tickets"),
            dict(batches=self.data["batches"][:1]), dict(trials=self.data["trials"][:-1]),
            dict(trials=self.data["trials"][::-1]), dict(archives={}), dict(calls=169), dict(protocol="a" * 64))]
        for index in (0, 1):
            bad = deepcopy(self.data)
            bad["batches"][index]["finished"] -= 1
            variants.append(bad)
        for diff in (dict(case="T99"), dict(arm="other"), dict(verified=True),
                     dict(delivered=True, resolved=False), dict(report=self.data["trials"][0]["report"])):
            bad = deepcopy(self.data)
            bad["trials"][-1].update(diff)
            variants.append(bad)
        with patch.object(r, "TRIALS", object()), patch.object(analysis.metrics, "project") as project:
            for pos, bad in enumerate(variants):
                r.store(r.HERE / "published.json", bad, replace=True)
                for phase in r.PHASES:
                    with self.subTest(pos=pos, phase=phase), self.assertRaises(ValueError):
                        analysis.write_report(phase)
            project.assert_not_called()
        self.assertFalse((r.ROOT / "output").exists())

    def test_formal(self):
        """核对首试、配对、缺失用量、三轮交集与脱敏文件的可复现性；无参数和返回值。"""
        target = analysis.write_report("formal")
        files = {p.name: p.read_bytes() for p in target.iterdir()}
        self.assertEqual(set(files), {"analysis.md", "analysis.csv", "analysis.json", "comparisons.csv"})
        self.assertEqual(len(list(csv.DictReader(files["analysis.csv"].decode("utf-8-sig").splitlines()))), 72)
        for hidden in (b"PRIVATE", b"same-model", b"other-model", b"Hstar", b"triggered_"):
            self.assertNotIn(hidden, b"".join(files.values()))
        report = r.read(target / "analysis.json")
        h0, m = report["groups"]
        self.assertEqual((h0["planned"], h0["started"], h0["delivered"], h0["resolved"]), (30, 28, 2, 3))
        self.assertEqual((m["started"], m["valid"], m["infrastructure"], m["delivered"]), (28, 27, 1, 1))
        self.assertEqual(h0["rates"]["delivered"], 2 / 28)
        self.assertEqual(h0["planned_lower_bounds"]["delivered"], 2 / 30)
        self.assertTrue(h0["costs"]["tokens_lower_bound"])
        self.assertEqual(h0["costs"]["per_delivery"]["tokens"], 1365)
        self.assertIsNone(h0["costs"]["total"]["input_tokens"])
        pair, = report["comparisons"]
        self.assertEqual((pair["candidate"], pair["reference"]), ("H0", "M"))
        self.assertEqual(pair["quality"]["n"], 27)
        self.assertEqual(pair["quality"]["delivered"]["wins"], ["django__django-100#1"])
        self.assertEqual(pair["quality"]["delivered"]["bootstrap"]["cases"], 27)
        self.assertEqual(pair["without_django"]["delivered"]["delta_pp"], 0)
        self.assertEqual(pair["macro"]["delivered"]["delta_pp"], 50)
        self.assertEqual(len(pair["metered"]["slots"]), 27)
        self.assertEqual(len(pair["comparable"]["slots"]), 26)
        self.assertEqual(pair["same_model"]["n"], 25)
        stable = report["stability"]
        self.assertEqual((stable["planned"], stable["eligible"]), (6, 4))
        self.assertEqual(stable["groups"]["M"]["n"], 4)
        common = stable["comparisons"]["M"]
        self.assertEqual((common["n"], common["any3"], common["all3"]), (3, [3, 1], [2, 1]))
        analysis.write_report("formal")
        self.assertEqual(files, {p.name: p.read_bytes() for p in target.iterdir()})

    def test_tickets(self):
        """检查 12 张工单只报告 H0 的独立验收，不生成组间比较；无参数和返回值。"""
        target = analysis.write_report("tickets")
        result = r.read(target / "analysis.json")
        group, = result["groups"]
        self.assertEqual((group["arm"], group["started"], group["verified"]), ("H0", 12, None))
        self.assertEqual(sorted(t["case"] for t in result["trials"]), [f"T{i:02d}" for i in range(1, 13)])
        self.assertFalse(result["comparisons"])
        self.assertEqual({k: g["started"] for k, g in result["categories"].items()},
                         dict(feature=3, bugfix=3, refactor=3, resume=3))
        self.assertEqual(result["categories"]["feature"]["delivered"], 2)
        self.assertEqual(result["categories"]["refactor"]["resolved"], 1)
        self.assertNotIn("stability", result)
        self.assertFalse((target / "comparisons.csv").exists())
        self.assertNotIn(b"Hstar", b"".join(p.read_bytes() for p in target.iterdir()))

    def test_tampered_receipt(self):
        """核验宿主回执错位时拒绝导出；无参数和返回值。"""
        path = r.TRIALS / self.data["trials"][0]["report"] / "result.json"
        bad = r.read(path)
        bad["net"]["calls"] += 1
        r.store(path, bad, replace=True)
        with self.assertRaises(ValueError):
            analysis.write_report("formal")
        self.assertFalse((r.ROOT / "output").exists())


if __name__ == "__main__":
    unittest.main()
