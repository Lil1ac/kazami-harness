"""只在临时目录产生合成公告和回执，覆盖离线统计与盲测边界。"""

import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals/study-v5"))
import analysis_report as a


DEV = ["django__django-1", *[f"org__lib-{n}" for n in range(2, 7)]]  # 两仓库、不同题量。
FORMAL = ["django__django-7", "org__api-8"]  # 与开发集不交叉的合成题号。
ARMS = {
    "calibration": ["M"], "dev1": ["H0", "H1"], "dev2": ["H0", "H2"], "dev3": ["H2", "H3"],
    "ablation": ["Full", "Drop1", "Drop3"], "formal": ["H0", "Hstar", "M"], "tickets": ["H0", "Hstar"],
}  # 仅用于合成日程，刻意不加入未入选的 Drop2。


def synthetic(slot):
    """按 slot 生成脱敏结构和额外私有字段，用于核验投影白名单与统计分母。"""
    case, arm, phase, repeat = (slot[k] for k in ("case", "arm", "batch", "repeat"))
    reference = arm in ("H0", "Drop1", "Drop3", "M") or phase == "dev3" and arm == "H2"
    delivered = not reference
    if phase == "dev1":
        delivered = case in (DEV[1], DEV[3]) if reference else case in (DEV[0], *DEV[3:])
    if phase == "ablation":
        delivered = (repeat == 1) != reference
    if phase == "formal" and arm == "Hstar" and repeat == 2:
        delivered = False
    valid = not (phase == "dev1" and arm == "H0" and case == DEV[2]
                 or phase == "formal" and arm == "M" and repeat == 3)
    complete = not (phase == "dev1" and case == DEV[0] and arm == "H1")
    responses = {"same-model": 2}
    if phase == "dev1" and case == DEV[3] and arm == "H0":
        responses = {"other-model": 2}
    if phase == "dev1" and case == DEV[4] and arm == "H0":
        responses = {"same-model": 1}
    stop = "max_tool_calls" if phase == "dev3" and reference else "completed"
    public = dict(
        batch=phase, case=case, arm=arm, repeat=repeat, report=slot["run"], valid=valid,
        delivered=delivered, resolved=delivered or (phase == "dev3" and reference),
        verified=None if arm == "M" or phase == "tickets" else True,
        complete=complete, tokens=100 if complete else 30, tools=2, calls=2, reconnects=1, seconds=1.5 * repeat,
        responses=responses, cached=40 if complete else None, uncached=30 if complete else None,
        peak=50 if complete else None, patch="b" * 64, stop=stop, rereads=None if arm == "M" else 1,
    )
    stats = dict(
        input_tokens=70, output_tokens=30, valid_reproductions=1, invalid_reproductions=int(reference),
        read_bytes=100, duplicate_bytes=40 if reference else 10, triggered_mechanisms=[1] if repeat == 1 else [],
        grade="failed" if valid else "infrastructure_error", grade_reason="PRIVATE-GRADE",
    )
    net = dict(calls=2, reconnects=1, headers="PRIVATE-HEADER")
    return dict(run=slot["run"], public=public, stats=stats, net=net, private="PRIVATE-OTHER")


class StudyAnalysisTest(unittest.TestCase):
    """用临时路径替代发布目录、私有回执与报告目录，无真实试次依赖。"""

    def setUp(self):
        """为当前测试建立隔离根并注册清理，全部路径在首次读取前替换。"""
        folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.root = Path(folder)  # 测试专用仓库，仅保存合成 JSON 和派生报表。
        self.here = self.root / "evals/study-v5"  # 临时公告和协议。
        self.trials = self.root / "synthetic"  # 无实际模型数据的回执目录。
        self.enterContext(patch.multiple(a.r, ROOT=self.root, HERE=self.here, TRIALS=self.trials))
        self.enterContext(patch.object(a.study, "ROOT", self.root))
        self.plan = dict(
            study="study-v5", max_trials=256, max_calls=15360, phases=a.r.CAPS, limits=a.r.LIMITS,
            model="ecnu-plus", base="a" * 64, seed=a.r.SEED,
            cases=dict(dev=DEV, ablation=DEV[:2], formal=FORMAL, stability=FORMAL[:1]),
        )  # 只含合成题号的协议，用正式验证函数校验摘要和范围。
        a.r.store(self.here / "protocol.json", self.plan)

    def publish(self, *phases, unsealed=False, skip=0):
        """为 phases 写入公告；unsealed 表示统一解封，skip 个末尾槽位模拟未启动。"""
        data = dict(protocol=a.r.digest(self.here / "protocol.json"), requested="ecnu-plus", archives={},
                    state="complete" if unsealed else "ready", unsealed=unsealed, active=None, batches=[], trials=[],
                    max_trials=256, max_calls=15360, started=0, calls=0)
        for phase in phases:
            details, slots = a.r.design(phase, ARMS[phase], self.plan["cases"])
            n = len(slots) - skip
            data["batches"].append(dict(**details, started=n, finished=n))
            data["started"] += n
            data["calls"] += n * 2
            for slot in slots[:n]:
                saved = synthetic(slot)
                if phase not in a.study.BLIND or unsealed:
                    data["trials"].append(saved["public"])
                    a.r.store(self.trials / slot["run"] / "result.json", saved)
        a.r.store(self.here / "published.json", data, replace=True)

    def test_quality_and_cost_denominators_and_reproducibility(self):
        """确认计量和质量独立、缺失只报下限、同名覆盖全请求，并逐字节比对二次输出。"""
        self.publish("dev1")
        target = a.write_report("dev1")
        files = {p.name: p.read_bytes() for p in target.iterdir()}
        a.write_report("dev1")
        self.assertEqual(files, {p.name: p.read_bytes() for p in target.iterdir()})
        for content in files.values():
            self.assertNotIn(b"PRIVATE-", content)
            self.assertNotIn(b"same-model", content)
        report = json.loads(files["analysis.json"])
        baseline, candidate = report["groups"]
        self.assertEqual((baseline["infrastructure"], baseline["ungraded"], baseline["valid"]), (1, 0, 5))
        self.assertEqual((candidate["started"], candidate["valid"], candidate["complete"]), (6, 6, 5))
        self.assertTrue(candidate["costs"]["tokens_lower_bound"])
        self.assertEqual(candidate["costs"]["total"]["tokens"], 530)
        self.assertIsNone(candidate["costs"]["total"]["input_tokens"])
        self.assertEqual(candidate["costs"]["per_delivery"]["tokens"], 530 / 4)
        pair, = report["comparisons"]
        self.assertEqual((pair["quality"]["n"], len(pair["metered"]["slots"]), len(pair["comparable"]["slots"])),
                         (5, 5, 4))
        self.assertCountEqual(pair["same_model"]["slots"], [DEV[1] + "#1", DEV[5] + "#1"])
        self.assertIn("可评分配对覆盖不足九成", pair["cautions"])
        self.assertAlmostEqual(pair["primary"]["improvement"], .75)
        self.assertEqual(pair["quality"]["delivered"]["delta_pp"], 40)
        self.assertEqual(pair["quality"]["delivered"]["bootstrap"]["cases"], 5)
        self.assertEqual(pair["without_django"]["delivered"]["delta_pp"], 25)
        self.assertEqual(pair["macro"]["delivered"]["delta_pp"], 62.5)
        self.assertIn("django__django-1#1", pair["quality"]["delivered"]["wins"])
        self.assertEqual(pair["strata"]["双方交付"]["current"]["total"]["tokens"], 100)
        self.assertEqual(len(list(csv.DictReader(files["analysis.csv"].decode("utf-8-sig").splitlines()))), 12)
        self.assertEqual(len(list(csv.DictReader(files["comparisons.csv"].decode("utf-8-sig").splitlines()))), 2)
        self.assertIn("≥530", files["analysis.md"].decode())

    def test_calibration_missing_optional_stats_and_unstarted(self):
        """校准无对照、不适用入口、无分母、缺测和未启动各自保留真实语义。"""
        self.publish("calibration", skip=1)
        for path in self.trials.glob("*/result.json"):
            data = a.r.read(path)
            data.pop("stats")
            a.r.store(path, data, replace=True)
        report = a.r.read(a.write_report("calibration") / "analysis.json")
        group, = report["groups"]
        self.assertEqual((group["started"], group["unstarted"]), (3, 1))
        self.assertIsNone(group["verified"])
        self.assertIsNone(group["costs"]["per_delivery"]["tokens"])
        self.assertIsNone(group["costs"]["duplicate_rate"])
        self.assertEqual(report["comparisons"], [])

    def test_other_primary_metrics(self):
        """验证第二、三轮各自的主指标，补丁通过与正常交付不混计。"""
        self.publish("dev2", "dev3")
        for phase, name in (("dev2", "invalid_per_start"), ("dev3", "exhausted_failure_rate")):
            report = a.r.read(a.write_report(phase) / "analysis.json")
            primary = report["comparisons"][0]["primary"]
            self.assertEqual((primary["key"], primary["improvement"]), (name, 1))
        self.assertEqual(len(report["review"]["passed_undelivered"]), len(DEV))
        self.assertEqual(report["groups"][0]["costs"]["conversion"], 0)
        self.assertIsNone(a.change(1, 0))

    def test_skipping_reproduction_cannot_create_savings(self):
        """候选完全跳过复现时，即使无效复现降到零也不能报告效率改善。"""
        self.publish("dev2")
        for path in self.trials.glob("*/result.json"):
            saved = a.r.read(path)
            if saved["public"]["arm"] == "H2":
                saved["stats"]["valid_reproductions"] = 0
                a.r.store(path, saved, replace=True)
        pair, = a.analyse("dev2")["comparisons"]
        self.assertIsNone(pair["primary"]["improvement"])
        self.assertTrue(any("复现" in text for text in pair["cautions"]))

    def test_no_matched_rows_and_unknown_measurements(self):
        """无启动的批次保留槽位，不推断零成本、零成功率或伪造置信区间。"""
        self.publish("dev1", skip=2 * len(DEV))
        report = a.r.read(a.write_report("dev1") / "analysis.json")
        self.assertEqual(report["started"], 0)
        self.assertIsNone(report["groups"][0]["rates"]["delivered"])
        self.assertIsNone(report["groups"][0]["costs"]["total"]["tokens"])
        pair, = report["comparisons"]
        self.assertIsNone(pair["quality"]["delivered"]["bootstrap"]["interval_pp"])
        self.assertIsNone(pair["primary"]["improvement"])

    def test_ablation_resamples_cases_not_repeats(self):
        """两轮结果相反时，同题差为零，题级重采样区间不应产生虚假波动。"""
        self.publish("ablation")
        report = a.r.read(a.write_report("ablation") / "analysis.json")
        self.assertEqual(len(report["comparisons"]), 2)
        for pair in report["comparisons"]:
            self.assertEqual(pair["candidate"], "Full")
            self.assertEqual(pair["quality"]["n"], 4)
            self.assertEqual(pair["quality"]["delivered"]["bootstrap"], dict(cases=2, delta_pp=0, interval_pp=[0, 0]))
            self.assertEqual([o["delivered"]["delta_pp"] for o in pair["rounds"]], [100, -100])
            self.assertEqual(len(pair["trigger"]["triggered"]), 2 if pair["reference"] == "Drop1" else 0)

    def test_seal_before_project_and_protocol_binding(self):
        """未解封、单边解封和协议漂移均在试次投影前停止。"""
        with patch.object(a, "project", side_effect=AssertionError("不可读试次")) as project:
            self.publish("formal", "tickets")
            for phase in ("formal", "tickets"):
                with self.assertRaisesRegex(ValueError, "统一解封"):
                    a.write_report(phase)
            self.publish("formal", unsealed=True)
            with self.assertRaisesRegex(ValueError, "统一解封"):
                a.write_report("formal")
            self.publish("formal", "tickets", unsealed=True, skip=1)
            with self.assertRaisesRegex(ValueError, "尚未全部终结"):
                a.write_report("formal")
            a.r.store(self.here / "protocol.json", {}, replace=True)
            with self.assertRaisesRegex(ValueError, "摘要"):
                a.write_report("formal")
            project.assert_not_called()
        self.assertFalse((self.root / "output").exists())

    def test_formal_and_tickets_are_separate(self):
        """首试排除追加轮，稳定性要求三轮可评分，独立工单不混入仓库对照。"""
        self.publish("formal", "tickets", unsealed=True)
        report = a.r.read(a.write_report("formal") / "analysis.json")
        self.assertEqual([p["reference"] for p in report["comparisons"]], ["H0", "M"])
        self.assertEqual([g["started"] for g in report["groups"]], [2, 2, 2])
        candidate = report["groups"][1]
        self.assertEqual(candidate["planned_lower_bounds"]["delivered"], 2 / 30)
        stable = report["stability"]["groups"]
        self.assertEqual((stable["Hstar"]["any3"], stable["Hstar"]["all3"], stable["M"]["n"]), (1, 0, 0))
        self.assertEqual(report["stability"]["comparisons"]["M"]["n"], 0)
        tickets = a.r.read(a.write_report("tickets") / "analysis.json")
        pair, = tickets["comparisons"]
        self.assertEqual((pair["candidate"], pair["reference"], pair["quality"]["n"]), ("Hstar", "H0", 12))
        self.assertNotIn("macro", pair)
        self.assertIsNone(tickets["groups"][1]["verified_delivery"])

    def test_workbench_parity(self):
        """逐批对照同一合成公告的工作台视图，检查两条独立汇总路径的分母和进退。"""
        self.publish(*ARMS, unsealed=True)
        data, records = a.study.publication()
        for batch in data.batches:
            view = a.study.batch_view(batch, records[batch.id], data.unsealed)
            report = a.analyse(batch.id)
            for ui, group in zip(view["groups"], report["groups"], strict=True):
                self.assertEqual(ui["observed"], group["started"])
                for key in ("arm", "valid", "resolved", "delivered", "complete", "verified", "verified_delivery"):
                    self.assertEqual(ui[key], group[key], (batch.id, key))
                for key in ("calls", "tools", "tokens"):
                    self.assertEqual(ui[key], group["costs"]["total"][key])
                if batch.kind == "formal":
                    stable = report["stability"]["groups"][ui["arm"]]
                    self.assertEqual((ui["stable"], ui["any3"], ui["all3"]), (stable["n"], stable["any3"], stable["all3"]))
            for ui, pair in zip(view["comparisons"], report["comparisons"], strict=True):
                self.assertEqual(ui["matched"], pair["quality"]["n"])
                self.assertEqual(ui["cost_matched"], len(pair["comparable"]["slots"]))
                self.assertEqual(ui["tokens"], pair["comparable"]["current"]["total"]["tokens"])
                self.assertEqual(ui["reference_tokens"], pair["comparable"]["reference"]["total"]["tokens"])
                for metric in a.METRICS:
                    actual = pair["quality"][metric]
                    self.assertEqual(ui[metric]["ties"], actual["ties"])
                    self.assertEqual(ui[metric]["delta_pp"], round(actual["delta_pp"], 2))
                    for key in ("wins", "losses"):
                        self.assertCountEqual([a.slot_id(x) for x in ui[metric][key]], actual[key])

    def test_corrupt_receipt_and_inflight_fail_closed(self):
        """阻止公告与本地计量错位或在途被静默丢弃。"""
        self.publish("calibration", skip=1)
        path = next(self.trials.glob("*/result.json"))
        data = a.r.read(path)
        data["net"]["calls"] += 1
        a.r.store(path, data, replace=True)
        with self.assertRaisesRegex(ValueError, "公告不一致"):
            a.analyse("calibration")
        path = self.here / "published.json"
        data = a.r.read(path)
        data["started"] += 1
        data["batches"][0]["started"] += 1
        a.r.store(path, data, replace=True)
        with self.assertRaisesRegex(ValueError, "仍缺回执"):
            a.analyse("calibration")


if __name__ == "__main__":
    unittest.main()
