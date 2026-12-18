"""四组离线统计的合成验收。输入、公告、证据和导出都绑定独立临时工作区。"""

from copy import deepcopy
import csv
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = spec_from_file_location("_abc_analysis", Path(__file__).with_name("analysis.py"))
analysis = module_from_spec(spec)  # 文件名与其他实验相同，按绝对路径选择本次实现。
spec.loader.exec_module(analysis)
r = analysis.r  # 只借用登记算法与 JSON 写入，所有输入输出路径由 setUp 隔离。
from agent_harness.evaluation import single_study as ui


def fake_log(slot, index, baseline, contract):
    """根据模拟 slot、题目序号 index、基线 baseline 和合同 contract 构造事件，不调用真实执行器。"""
    arm = slot["arm"]
    log = []

    def emit(event_type, **payload):
        """向当前 log 追加 event_type 及 payload，生成连续事件号并返回该序号。"""
        number = len(log) + 1
        log.append(dict(run_id=slot["run"], seq=number, type=event_type, payload=payload))
        return number

    def tool(command, data, ok=True):
        """模拟已启动的 command 和回执 data；ok 默认成功，只写入合成事件，无返回值。"""
        call = str(len(log))
        emit("tool_started", call_id=call, name="run_command", arguments_json=json.dumps({"argv": [command, "SECRET"]}))
        emit("tool_result", call_id=call, name="run_command", result=dict(ok=ok, data=data))

    emit("run_started", messages=["SECRET"])
    for turn in (1, 2):
        if arm == "B" and index == 0 and turn == 2:
            for n in (1, 2):
                emit("context_action", model_turn=turn, kind="offload", reason="read_checkpoint",
                     before_bytes=2000, after_bytes=2000 - 100 * n)
        seq = emit("context_checked", allowed=True, input_bytes=1000)
        extra = {"source_bytes": dict.fromkeys(analysis.SOURCES, 100)} if arm == "B" else {}
        emit("model_request_started", input_check_seq=seq, model_turn=turn, **extra)
    if arm == "B":
        # 旧版归档与已准备但未发单的归档都不能冒充新机制的真实触发。
        emit("context_action", model_turn=3, kind="offload", reason="read_checkpoint", before_bytes=1000, after_bytes=30)
        emit("context_action", model_turn=3, kind="offload", reason="pressure")
    if arm == "C":
        emit("agent_progress", reason="stalled", reserved_tool_calls=0)
        if index in (0, 1):
            emit("agent_progress", reason="delivery_reserve", reserved_tool_calls=1)
        if index == 1:
            emit("agent_progress", reason="delivery_replan", reserved_tool_calls=1)
            emit("tool_result", call_id="skip", name="run_command",
                 result={"ok": False, "error": {"code": "skipped_delivery_reserve"}})
        if index == 3:
            emit("agent_progress", reason="delivery_blocked")
    if index == 0:
        tool("harness-reproduce", dict(baseline={"status": "error"}), False)
    if index != 11:
        fact = dict(baseline=baseline)
        if arm == "A":
            fact.update(behavior=contract)
        if index != 1:
            tool("harness-reproduce", fact)
        if arm == "A" and index == 0:
            fact = dict(fact, behavior=dict(contract, review="requested"), coverage_review="SECRET")
        tool("harness-deliver", fact)
    emit("run_finished", result={"message": "SECRET"})
    return log


def synthetic(slot, index, archive):
    """在临时 slot 落盘第 index 道合成题证据，archive 是模拟执行器指纹；仅返回公告字段。"""
    arm, run = slot["arm"], slot["run"]
    directory = r.TRIALS / run
    valid = not (arm == "B" and index == 9)
    complete = not (arm == "B" and index == 10)
    delivered = index < (6 if arm in ("A", "C") else 5)
    verified = delivered or index == 6 and arm in ("A", "H0")
    resolved = index < 6
    stop = "final_answer"
    if arm == "C" and index == 7:
        stop = "batch_rejected"
    elif index == 8 or index == 7 or index == 5 and not delivered:
        stop = "max_tool_calls"
    elif index == 10:
        stop = "run_timeout"
    elif index == 9:
        stop = "no_progress"
    model = "SECRET-X" if arm == "B" and index == 11 else "SECRET-Y"
    inputs, uncached = (85, 45) if arm == "B" else (100, 50)
    public = dict(batch=r.PHASE, case=slot["case"], arm=arm, repeat=1, report=run,
                  valid=valid, resolved=resolved, delivered=delivered, verified=verified, stop=stop, calls=2,
                  complete=complete, tokens=inputs + 20 if complete else 50,
                  tools=39 if arm != "C" and index == 8 else 40 if stop == "max_tool_calls" or index == 3 else 24,
                  seconds=90.0 if arm == "B" else 100.0, responses={model: 2}, patch="a" * 64, reconnects=0,
                  peak=60 if complete else None, cached=inputs - uncached if complete else None,
                  uncached=uncached if complete else None, rereads=0 if arm == "B" else 1)
    baseline = {"status": "failed", "output": "SECRET"} if index != 11 else {}
    contract = dict(checks=2, baseline_failures=1, positive=1, negative=0, regression=1, preserved=1,
                    risks=["weaker_check", "SECRET"] if index == 0 else [],
                    review="supplemented" if index == 0 else "none", criteria=["SECRET"]) if index != 11 else {}
    entry = dict(status="verified" if verified else "unverified", baseline=baseline,
                 patch_sha256=public["patch"], submitted_sha256=public["patch"])
    if arm == "A":
        entry["behavior"] = contract
    row = dict(run_id=run, case_id=slot["case"], strategy=arm, patch_sha256=public["patch"], entry=entry)
    report = directory / "r/.evaluations" / run / "report.json"
    r.store(report, dict(trials=[row], private="SECRET"))
    stats = dict(report_sha256=r.digest(report), source=archive, grade_reason="SECRET",
                 grade="infrastructure_error" if not valid else "passed" if resolved else "failed",
                 status="completed" if stop == "final_answer" else "limit_exceeded",
                 target=[int(resolved), 1], regression=[0 if index == 11 else 1, 1], returns=0,
                 input_tokens=inputs, output_tokens=20, read_bytes=100, duplicate_bytes=5,
                 triggered_mechanisms=[1, 2, 3])
    r.store(directory / "result.json", dict(run=run, public=public, stats=stats, net=dict(calls=2, secret="SECRET")))
    log = fake_log(slot, index, baseline, contract)
    event = directory / "r" / run / "events.jsonl"
    event.parent.mkdir(parents=True, exist_ok=True)
    event.write_text("".join(json.dumps(line) + "\n" for line in log), encoding="utf8")
    return public


class AnalysisTest(unittest.TestCase):
    """隔离式核对解封闸门、三项机制、四组分母、阈值和文件脱敏。"""

    def setUp(self):
        """对所有输入和输出使用临时目录，在其中组装 48 份模拟日程；无参数和返回值，完成后自动清理。"""
        root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))).resolve()
        home = root / ".runtime/abc-v1"
        self.enterContext(patch.multiple(r, ROOT=root, HERE=root / "evals/abc-v1", HOME=home,
                                         TRIALS=home / "trials", PLAN=home / "plan.json"))
        self.assertIs(analysis.m.r, r)
        cases = {r.PHASE: [f"demo__module-{n}" for n in range(12)]}
        details, slots = r.design(r.PHASE, r.ARMS, cases)
        r.HERE.mkdir(parents=True)
        guide = r.HERE / "preregistration.md"
        guide.write_text("synthetic", encoding="utf8")
        plan = dict(study=r.STUDY, cases=cases, base=r.BASE, model=r.MODEL, limits=r.LIMITS, previous=r.ORIGINAL,
                    seed=r.SEED, arms=r.ARMS, phases=r.CAPS, max_trials=48, max_calls=2880, endpoint=r.ENDPOINT,
                    context_policy="hybrid_budgeted", hypotheses=r.digest(guide))
        r.store(r.PLAN, plan)
        r.store(r.HERE / "protocol.json", plan)
        archives = dict(H0=r.BASE, A="1" * 64, B="2" * 64, C="3" * 64)
        spec = dict(protocol=r.digest(r.PLAN), details=details, slots=slots, digests=archives,
                    sources={arm: arm for arm in r.ARMS})
        r.store(home / "single.json", spec)
        r.store(r.HERE / "seal.json",
                dict(protocol=spec["protocol"], archives=archives, batch=r.digest(home / "single.json")))
        self.enterContext(patch.multiple(ui, ROOT=root, SEAL=r.digest(r.HERE / "seal.json")))
        trials = [synthetic(slot, cases[r.PHASE].index(slot["case"]), archives[slot["arm"]]) for slot in slots]
        # 仅在反例中复制后篡改，避免其他拒绝条件掩盖目标检查。
        self.data = dict(protocol=spec["protocol"], requested=r.MODEL, state="complete", unsealed=True, active=None,
                         max_trials=48, max_calls=2880, calls=96, started=48, archives=archives, trials=trials,
                         batches=[dict(**details, started=48, finished=48)])
        r.store(r.HERE / "published.json", self.data)

    def test_no_access_before_full_seal(self):
        """模拟缺少统一解封、部分完成、槽位错位等情况，验证分析连试次路径都不会构造，无参数和返回值。"""
        variants = [dict(self.data, **diff) for diff in (
            dict(unsealed=False), dict(unsealed="true"), dict(state="running"), dict(active=r.PHASE),
            dict(archives={}), dict(protocol="a" * 64), dict(started=47), dict(calls=97), dict(batches=[]),
            dict(trials=self.data["trials"][:-1]), dict(trials=self.data["trials"][::-1]))]
        bad = deepcopy(self.data)
        bad["batches"][0]["finished"] -= 1
        variants.append(bad)
        for diff in (dict(case="unknown"), dict(verified=None), dict(cached=800), dict(delivered=True, resolved=False)):
            bad = deepcopy(self.data)
            bad["trials"][-1].update(diff)
            variants.append(bad)
        with patch.object(r, "TRIALS", object()), patch.object(analysis, "project") as project:
            for index, bad in enumerate(variants):
                r.store(r.HERE / "published.json", bad, replace=True)
                with self.subTest(index=index), self.assertRaises(ValueError):
                    analysis.write_report()
            project.assert_not_called()
        self.assertFalse((r.HERE / "mechanisms.json").exists())
        self.assertFalse((r.ROOT / "output").exists())

    def test_export_and_privacy(self):
        """验证报表逐字节可复现、明细拆分、网页计数及无正文泄露，无参数和返回值。"""
        output = analysis.write_report()
        files = {f.name: f.read_bytes() for f in output.iterdir()}
        self.assertEqual(set(files), {"report.md", "report.csv", "pairs.csv", "failures.csv"})
        for name, count in (("report.csv", 48), ("pairs.csv", 6), ("failures.csv", 26)):
            self.assertEqual(len(list(csv.DictReader(files[name].decode("utf-8-sig").splitlines()))), count)
        path = r.HERE / "mechanisms.json"
        stamp = path.read_bytes()
        self.assertNotIn(b"SECRET", stamp + b"".join(files.values()))
        self.assertNotIn(b"triggered_1", files["report.csv"])
        data = json.loads(stamp)
        self.assertEqual(ui.read_single()["effects"], data)
        self.assertEqual(data["publication"], r.digest(r.HERE / "published.json"))
        self.assertEqual([g["arm"] for g in data["groups"]], r.ARMS)
        self.assertEqual([p["arm"] for p in data["pairs"]], r.ARMS[1:])
        h, a, b, c = data["groups"]
        self.assertIsNone(h["triggered"])
        self.assertEqual((h["reproduced"], h["false_verified"], h["verified_valid"]), (11, 1, 6))
        self.assertEqual((a["triggered"], a["reviewed"], a["supplemented"]), (11, 1, 1))
        self.assertEqual((b["triggered"], b["offloaded"]), (1, 1))
        self.assertEqual((c["triggered"], c["reserved"], c["rejected"], c["budget_exit"]), (3, 2, 1, 2))
        self.assertIsNone(b["rejected"])
        self.assertEqual(data["pairs"][1], dict(arm="B", n=11, usage_n=10, input_delta_pct=-15,
                                                uncached_delta_pct=-10, seconds_delta_pct=-10, rereads_delta=-10))
        analysis.write_report()
        self.assertEqual(stamp, path.read_bytes())
        self.assertEqual(files, {f.name: f.read_bytes() for f in output.iterdir()})

    def test_denominators_and_criteria(self):
        """检查质量、计量、同名三套分母，以及优先质量和严格阈值的边界，无参数和返回值。"""
        report = analysis.analyse()
        h, a, b, c = report["groups"].values()
        self.assertEqual((a["first_valid"], a["explicit_attempted"], a["risk_count"], a["weakened"]), (9, 10, 1, 1))
        self.assertEqual((b["saved_bytes"], b["offloaded_items"], b["source_requests"]), (300, 2, 24))
        self.assertEqual((h["legacy_rejected"], h["exhausted"], h["budget_exit"]), (1, 2, 3))
        self.assertEqual((b["legacy_rejected"], a["legacy_rejected"], c["legacy_rejected"]), (1, 1, 0))
        self.assertEqual(sum(b["sources"].values()), 24000)
        self.assertTrue(b["costs"]["tokens_lower_bound"])
        self.assertIsNone(b["costs"]["total"]["input_tokens"])
        self.assertEqual((c["exhausted"], c["timeout"], c["early"]), (1, 1, 1))
        ab, bb, cb = report["pairs"].values()
        self.assertEqual((bb["quality"]["n"], len(bb["metered"]["slots"]),
                          len(bb["comparable"]["slots"]), bb["same_model"]["n"]), (11, 11, 10, 9))
        self.assertEqual(ab["quality"]["delivered"]["wins"], ["demo__module-5#1"])
        self.assertTrue(all(screen["met"] for screen in report["screens"]))
        self.assertFalse(analysis.decision(dict(a, false_rate=.15), h, ab)["met"])
        self.assertIsNone(analysis.decision(dict(a, false_rate=None), h, ab)["met"])
        self.assertFalse(analysis.decision(dict(c, budget_rate=.20), h, cb)["met"])
        self.assertTrue(analysis.decision(dict(c, costs=dict(c["costs"], conversion=.90)), h, cb)["met"])
        self.assertIn("不替换", analysis.decision(dict(a, resolved=0), h, ab)["screen"])
        bb["comparable"]["current"]["total"]["uncached"] = None
        self.assertIsNone(analysis.decision(b, h, bb)["met"])

    def test_tamper_and_source_mismatch(self):
        """检查任一试次报告漂移或最终输入字节对账不平时拒绝生成统计，无参数和返回值。"""
        report = self.data["trials"][0]["report"]
        path = r.TRIALS / report / "r/.evaluations" / report / "report.json"
        r.store(path, {}, replace=True)
        with self.assertRaises(ValueError):
            analysis.write_report()
        self.assertFalse((r.ROOT / "output").exists())
        malformed = [dict(seq=1, type="context_checked", payload=dict(allowed=True, input_bytes=1000)),
                     dict(seq=2, type="model_request_started", payload=dict(model_turn=1, input_check_seq=1,
                                                                           source_bytes=dict.fromkeys(analysis.SOURCES, 1)))]
        with self.assertRaises(ValueError):
            analysis.evidence(malformed, "B", {})

    def test_seal_drift_and_web_binding(self):
        """校验签发件漂移发生在读取试次之前，任意公告字节变化也会使网页摘要失效；无参数和返回值。"""
        with patch.object(ui, "SEAL", "0" * 64), patch.object(analysis, "project") as project:
            with self.assertRaises(ValueError):
                analysis.write_report()
            project.assert_not_called()
        analysis.write_report()
        public = r.HERE / "published.json"
        public.write_bytes(public.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            ui.read_single()

    def test_zero_coverage_and_absent_mechanisms(self):
        """用全组质量不可判、缺用量和无机制触发的模拟组验证空分母、区间和保守结论，无参数和返回值。"""
        rows = analysis.analyse()["rows"]
        for row in rows:
            row.update(valid=False, delivered=False, resolved=False, complete=False,
                       verified=False, verified_failed=False, passed_undelivered=False, invalid="ungraded",
                       input_tokens=None, output_tokens=None, cached=None, uncached=None, triggered=False)
        h = analysis.grouped("H0", rows)
        for arm in r.ARMS[1:]:
            g = analysis.grouped(arm, rows)
            pair = analysis.compare(arm, rows)
            self.assertIsNone(pair["quality"]["delivered"]["bootstrap"]["interval_pp"])
            self.assertEqual(pair["quality"]["n"], 0)
            self.assertTrue(all(v is None for v in pair["comparable"]["effects"].values()))
            result = analysis.decision(g, h, pair)
            self.assertIsNone(result["met"])
            self.assertIn("无触发", result["screen"])
            self.assertIn("可评分配对覆盖不足九成", result["caveats"])


if __name__ == "__main__":
    unittest.main()
