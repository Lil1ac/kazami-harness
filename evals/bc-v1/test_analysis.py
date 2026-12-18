"""两阶段离线报告验收。运行时本阶段的公告、日程、试次与输出全部来自独立合成目录。"""

from copy import deepcopy
import csv
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = spec_from_file_location("_bc_analysis", Path(__file__).with_name("analysis.py"))
analysis = module_from_spec(spec)  # 绝对路径私有导入，不能误用旧同名报告脚本。
spec.loader.exec_module(analysis)
r = analysis.r  # 只使用纯登记算法，文件路径统一在测试隔离目录中重绑。


def log_for(slot, i, baseline):
    """为槽位 slot 的第 i 道合成题生成连续事件；baseline 是无正文的入口基线，返回事件列表。"""
    arm = slot["arm"]
    records = []

    def emit(kind_, **fields):
        """按顺序追加类型 kind_ 与自定义载荷 fields，返回事件号供模型请求引用。"""
        seq = len(records) + 1
        records.append(dict(seq=seq, run_id=slot["run"], type=kind_, payload=fields))
        return seq

    emit("run_started", private="SENSITIVE")
    if arm in {"B", "BC"}:
        # 第 2 轮没有请求，不能把已提议但没用于请求的归档算入触发。
        emit("context_action", model_turn=2, kind="offload", reason="read_checkpoint", before_bytes=90, after_bytes=10)
        if i == 0:
            emit("context_action", model_turn=1, kind="offload", reason="read_checkpoint", before_bytes=50, after_bytes=30)
            for ok in (False, True):
                call = str(len(records))
                emit("tool_started", name="read_context", call_id=call)
                emit("tool_result", name="read_context", call_id=call, result=dict(ok=ok, data=dict(text="SENSITIVE")))
    seq = emit("context_checked", allowed=True, input_bytes=100)
    extra = dict(source_bytes=dict.fromkeys(analysis.prior.SOURCES, 10)) if arm in {"B", "BC"} else {}
    emit("model_request_started", input_check_seq=seq, model_turn=1, **extra)
    emit("agent_progress", reason="stalled", reserved_tool_calls=0)
    if arm in {"C", "BC"}:
        if i == 0:
            emit("agent_progress", reason="delivery_reserve", reserved_tool_calls=1)
            emit("agent_progress", reason="delivery_replan", reserved_tool_calls=1)
            emit("agent_progress", reason="delivery_replan", reserved_tool_calls=1)
        if i == 1:
            emit("agent_progress", reason="delivery_blocked")
        if i == 2:
            emit("agent_progress", reason="candidate_changed")
        if i == 3:
            emit("agent_progress", reason="batch_too_large")
    if i != 11:
        argv = ["harness-deliver" if i == 1 else "harness-reproduce", "SENSITIVE"]
        emit("tool_started", call_id="trial", name="run_command", arguments_json=json.dumps(dict(argv=argv)))
        emit("tool_result", call_id="trial", name="run_command", result=dict(ok=True, data=dict(baseline=baseline)))
    emit("run_finished", result={"message": "SENSITIVE"})
    return records


def synthetic(slot, i, source):
    """向临时目录写入第 i 道题、槽位 slot、模拟源码摘要 source 的原件，返回可公开字段。"""
    arm, run = slot["arm"], slot["run"]
    directory = r.TRIALS / run
    valid = not (arm == "B" and i == 9)
    complete = not (arm == "BC" and i == 10)
    resolved = i < 6 or arm == "BC" and i == 6
    delivered = resolved and (arm in {"C", "BC"} or i >= 2)
    verified = delivered or i == 7
    stop = "final_answer"
    if i == 7 and arm in {"C", "BC"}:
        stop = "batch_rejected"
    elif i in (7, 8) or resolved and not delivered:
        stop = "max_tool_calls"
    elif i == 10:
        stop = "run_timeout"
    model = "SENSITIVE-X" if i == 11 and arm in {"C", "BC"} else "SENSITIVE-Y"
    inputs = dict(H0=100, C=100, B=95, BC=85)[arm]
    public = dict(batch=r.PHASE, case=slot["case"], arm=arm, repeat=1, report=run, valid=valid, delivered=delivered,
                  resolved=resolved, verified=verified, stop=stop, calls=1, complete=complete,
                  tokens=inputs + 20 if complete else 17, responses={model: 1}, patch="a" * 64, reconnects=0,
                  tools=39 if i == 7 else 40 if stop == "max_tool_calls" or i == 3 else 24,
                  seconds=90.0 if arm == "BC" else 100.0, peak=60 if complete else None,
                  cached=inputs - 50 if complete else None, uncached=50 if complete else None, rereads=1)
    baseline = {"status": "failed"} if i != 11 else {}
    entry = dict(status="verified" if verified else "unverified", baseline=baseline,
                 patch_sha256=public["patch"], submitted_sha256=public["patch"])
    row = dict(run_id=run, case_id=slot["case"], strategy=arm, patch_sha256=public["patch"], entry=entry)
    report = directory / "r/.evaluations" / run / "report.json"
    r.store(report, dict(trials=[row], private="SENSITIVE"))
    stats = dict(report_sha256=r.digest(report), source=source, grade_reason="SENSITIVE",
                 grade="infrastructure_error" if not valid else "passed" if resolved else "failed",
                 status="completed" if stop == "final_answer" else "limit_exceeded",
                 target=[int(resolved), 1], regression=[0 if i == 11 else 1, 1],
                 returns=int(i == 0 and arm in {"BC", "B"}), input_tokens=inputs, output_tokens=20,
                 read_bytes=100, duplicate_bytes=5, triggered_mechanisms=[1, 2, 3])
    r.store(directory / "result.json", dict(run=run, public=public, stats=stats, net=dict(calls=1, secret="SENSITIVE")))
    r.store(directory / "queue-1.json", dict(queued=0, image_ready=2, dispatched=7))
    (directory / "requests.jsonl").write_text('{"at":9,"message":"SENSITIVE"}' + "\n", encoding="utf8")
    event = directory / "r" / run / "events.jsonl"
    event.parent.mkdir(parents=True, exist_ok=True)
    event.write_text("".join(json.dumps(record) + "\n" for record in log_for(slot, i, baseline)), encoding="utf8")
    return public


class AnalysisTests(unittest.TestCase):
    """逐项验收冻结门禁、组合投影、四组交互、数值条件、边界集合与导出隐私。"""

    def setUp(self):
        """为每个测试重置阶段并隔离读写根，退出时清理合成数据和路径绑定，无返回值。"""
        root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))).resolve()
        home = root / ".runtime/bc-v1"
        self.enterContext(patch.multiple(r, ROOT=root, HERE=root / "evals/bc-v1", HOME=home,
                                         TRIALS=home / "trials", PLAN=None, PHASE=None))
        self.assertIs(analysis.m.r, r)
        self.assertIs(analysis.prior.r, r)
        self.assertIs(analysis.prior.m, analysis.m)

    def prepare(self, phase):
        """在临时根生成 phase 全部合成证据与匹配的公开登记，返回公告字典用于篡改反例。"""
        r.select_phase(phase)
        arms, count = r.ARMS[phase], r.CAPS[phase]
        ids = sorted(analysis.REPLAYED) + [f"demo__module-{i}" for i in range(10)]
        cases = {phase: ids}
        details, slots = r.design(phase, arms, cases)
        r.HERE.mkdir(parents=True)
        guide = r.HERE / "preregistration.md"
        guide.write_text("SENSITIVE", encoding="utf8")
        plan = dict(study=r.STUDY, phase=phase, cases=cases, base=r.BASE, model=r.MODEL, limits=r.LIMITS, previous=r.SEAL,
                    seed=r.SEED, arms=arms, phases={phase: count}, max_trials=count, max_calls=count * 60, jobs=2,
                    endpoint=r.ENDPOINT, context_policy="hybrid_budgeted", hypotheses=r.digest(guide),
                    context_limit_bytes=262144, generation_defaults="provider")
        r.store(r.PLAN, plan)
        public = r.HERE / phase
        r.store(public / "protocol.json", plan)
        archives = {a: r.BASE if a == "H0" else r.sha(a.encode()) for a in arms}
        schedule = r.HOME / phase / "schedule.json"
        registration = dict(protocol=r.digest(r.PLAN), details=details, slots=slots, digests=archives,
                            sources={arm: arm for arm in arms}, jobs=2, driver={"demo": "1" * 64})
        r.store(schedule, registration)
        r.store(public / "seal.json", dict(protocol=registration["protocol"], archives=archives,
                                            batch=r.digest(schedule), drivers=registration["driver"]))
        r.store(r.HOME / "registration.json", dict(archives=archives, seals={phase: r.digest(public / "seal.json")}))
        trials = [synthetic(slot, ids.index(slot["case"]), archives[slot["arm"]]) for slot in slots]
        data = dict(protocol=registration["protocol"], requested=r.MODEL, state="complete", unsealed=True, active=None,
                    max_trials=count, max_calls=count * 60, calls=count, started=count, archives=archives,
                    trials=trials, batches=[dict(**details, started=count, finished=count)])
        self.publish(data)
        return data

    def publish(self, data):
        """更新当前临时公告 data 及验真摘要，使每个门禁反例只涉及它要测的约束，无返回值。"""
        path = r.HERE / r.PHASE / "published.json"
        r.store(path, data, replace=True)
        r.store(r.HOME / r.PHASE / "verified.json",
                dict(publication=r.digest(path), count=data["started"], calls=data["calls"]), replace=True)

    def test_no_early_access(self):
        """验收未完成、假解封、混组、账本漂移、缺少同阶段验真时都不访问试次，无返回值。"""
        data = self.prepare("formal")
        variants = [dict(data, **diff) for diff in (
            dict(unsealed=False), dict(unsealed="true"), dict(state="running"), dict(active="formal"),
            dict(archives={}), dict(protocol="a" * 64), dict(started=23), dict(calls=25), dict(batches=[]),
            dict(trials=data["trials"][:-1]), dict(trials=data["trials"][::-1]))]
        bad = deepcopy(data)
        bad["batches"][0]["finished"] -= 1
        variants.append(bad)
        for diff in (dict(batch="combo"), dict(verified=None), dict(cached=800), dict(delivered=True, resolved=False)):
            bad = deepcopy(data)
            bad["trials"][-1].update(diff)
            variants.append(bad)
        with patch.object(r, "TRIALS", object()), patch.object(analysis, "project") as project:
            for i, bad in enumerate(variants):
                self.publish(bad)
                with self.subTest(index=i), self.assertRaises(ValueError):
                    analysis.write_report("formal")
            self.publish(data)
            proof = r.HOME / "formal/verified.json"
            r.store(proof, dict(publication="a" * 64, count=24, calls=24), replace=True)
            with self.assertRaises(ValueError):
                analysis.write_report("formal")
            self.publish(data)
            with self.assertRaises(ValueError):
                analysis.write_report("combo")
            for path in (r.HOME / "registration.json", r.HERE / "formal/seal.json",
                         r.HOME / "formal/schedule.json", r.PLAN, r.HERE / "formal/protocol.json"):
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                if path.name == "registration.json":
                    r.store(path, dict(archives=data["archives"], seals=dict(formal="0" * 64)), replace=True)
                with self.subTest(file=path.name), self.assertRaises(ValueError):
                    analysis.write_report("formal")
                path.write_bytes(original)
            project.assert_not_called()
        self.assertFalse((r.ROOT / "output").exists())

    def test_formal_replay_sensitivity_and_budget(self):
        """复验两题进步均来自回放重叠，验证排除后归零、预算口径和 C 转化阈值，无返回值。"""
        self.prepare("formal")
        report = analysis.analyse("formal")
        first, = report["pairs"]
        self.assertEqual(first["quality"]["n"], 12)
        self.assertEqual(first["same_model"]["n"], 11)
        self.assertEqual(first["without_django"]["n"], 11)
        self.assertEqual(len(first["quality"]["delivered"]["wins"]), 2)
        self.assertEqual(first["quality"]["delivered"]["bootstrap"]["interval_pp"], [0, 100 * 5 / 12])
        self.assertEqual(report["sensitivity"]["quality"]["n"], 10)
        self.assertEqual(report["sensitivity"]["quality"]["delivered"]["delta_pp"], 0)
        self.assertEqual(report["excluded"], sorted(analysis.REPLAYED))
        h, c = report["groups"].values()
        self.assertEqual((h["legacy_rejected"], h["exhausted"], h["budget_exit"], h["passed_undelivered"]), (1, 3, 4, 2))
        self.assertEqual((c["legacy_rejected"], c["exhausted"], c["rejected"], c["budget_exit"]), (0, 1, 1, 2))
        self.assertEqual((c["first_valid"], c["reproduced"], c["verified_failed"]), (10, 11, 1))
        self.assertTrue(analysis.screen(report)["qualifies"])
        self.assertTrue(analysis.screen(report)["notes"])
        c["budget_rate"] = .20
        self.assertFalse(analysis.screen(report)["goal"])
        c["budget_rate"], c["costs"]["conversion"] = .10, .90
        self.assertTrue(analysis.screen(report)["goal"])
        c["costs"]["conversion"] = None
        self.assertIsNone(analysis.screen(report)["goal"])

    def test_combo_denominators_and_signals(self):
        """四组分别缺评分、缺用量、模型名不齐时检查有效交集及 B、C 两种触发信号，无返回值。"""
        self.prepare("combo")
        report = analysis.analyse("combo")
        self.assertEqual([(p["candidate"], p["reference"]) for p in report["pairs"]], list(analysis.PAIRS["combo"]))
        main, versus_b = report["pairs"][:2]
        self.assertEqual((main["quality"]["n"], len(main["comparable"]["slots"])), (12, 11))
        self.assertEqual((versus_b["quality"]["n"], len(versus_b["metered"]["slots"]),
                          len(versus_b["comparable"]["slots"]), versus_b["same_model"]["n"]), (11, 11, 10, 9))
        self.assertEqual(versus_b["complete_quality"]["n"], 10)
        self.assertEqual(versus_b["complete_quality"]["delivered"]["delta_pp"], 30)
        bc = report["groups"]["BC"]
        self.assertEqual((bc["b_triggered"], bc["c_triggered"], bc["both"], bc["triggered"]), (1, 3, 1, 3))
        self.assertEqual((bc["reserved"], bc["delivery_replan"], bc["delivery_blocked"], bc["candidate_changed"]), (1, 1, 1, 1))
        self.assertEqual((bc["resized"], bc["stalled"], bc["legacy_rejected"]), (1, 12, 0))
        self.assertEqual((bc["saved_bytes"], bc["offloaded_items"], bc["sources"]["read_file"]), (20, 1, 120))
        self.assertEqual((bc["archive_attempts"], bc["archive_success"]), (2, 1))
        self.assertEqual(main["comparable"]["effects"]["returns"], 1)
        self.assertTrue(bc["costs"]["tokens_lower_bound"])
        self.assertIsNone(bc["costs"]["total"]["input_tokens"])
        self.assertEqual(bc["costs"]["total"]["tokens"], 11 * 105 + 17)
        self.assertEqual(bc["costs"]["total"]["queue_seconds"], 60)
        self.assertEqual(report["rows"][0]["image_seconds"], 2)
        views = report["interaction"]
        self.assertEqual(views["主集"]["delivered"]["n"], 11)
        self.assertAlmostEqual(views["主集"]["delivered"]["mean"], 100 / 11)
        self.assertEqual(views["主集"]["input_tokens"]["n"], 10)
        self.assertEqual(views["同名"]["input_tokens"]["n"], 9)
        self.assertEqual(views["去 Django"]["input_tokens"]["n"], 9)
        for key in ("mean", "low", "high"):
            self.assertEqual(views["主集"]["input_tokens"][key], -10)

    def test_combo_thresholds(self):
        """测试恰好节省 15% 输入、10% 耗时，预算增加，质量退步与缺测的筛选结果，无返回值。"""
        self.prepare("combo")
        report = analysis.analyse("combo")
        bc = report["groups"]["BC"]
        effect = report["pairs"][0]["comparable"]["effects"]
        self.assertEqual((effect["input"], effect["seconds"]), (-.15, -.10))
        self.assertTrue(analysis.screen(report)["goal"])
        bc["resolved"] -= 2
        self.assertFalse(analysis.screen(report)["qualifies"])
        bc["resolved"] += 2
        bc["delivered"] -= 1
        self.assertTrue(analysis.screen(report)["qualifies"])
        bc["budget_exit"] += 1
        self.assertFalse(analysis.screen(report)["goal"])
        self.assertFalse(analysis.screen(report)["qualifies"])
        bc["budget_exit"] -= 1
        effect["rereads"] = 1
        self.assertFalse(analysis.screen(report)["goal"])
        effect["rereads"] = None
        self.assertIsNone(analysis.screen(report)["goal"])

    def test_empty_intersections(self):
        """全体不可评分时保留全组消耗和空分母；四组交互不给虚假零值，无返回值。"""
        self.prepare("combo")
        report = analysis.analyse("combo")
        for row in report["rows"]:
            row.update(valid=False, resolved=False, delivered=False, invalid="ungraded", outcome="其他不可评分",
                       passed_undelivered=False, verified_failed=False)
        result = analysis.summarize("combo", report["rows"])
        self.assertIsNone(result["interaction"]["主集"]["delivered"]["mean"])
        self.assertIsNone(result["pairs"][0]["quality"]["delivered"]["bootstrap"]["interval_pp"])
        self.assertIsNone(analysis.screen(result)["goal"])
        self.assertIn("可评分配对覆盖不足九成", analysis.markdown(report | result))
        self.assertEqual(len(analysis.trial_csv([]).splitlines()), 1)

    def test_tamper_after_release(self):
        """正式解封后破坏报告指纹或事件顺序应拒绝导出，无返回值。"""
        self.prepare("formal")
        _, _, slots = analysis.released("formal")
        run = slots[-1]["run"]
        directory = r.TRIALS / run / "r"
        for path in (directory / ".evaluations" / run / "report.json", directory / run / "events.jsonl"):
            saved = path.read_bytes()
            path.write_bytes(saved + (b" " if path.suffix == ".json" else saved))
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                analysis.write_report("formal")
            path.write_bytes(saved)
        self.assertFalse((r.ROOT / "output").exists())

    def assert_export(self, phase, n_pairs):
        """检查阶段 phase 的 n_pairs 行配对导出、脱敏、可重复性、失败拆分与 Markdown 列数，无返回值。"""
        data = self.prepare(phase)
        directory = analysis.write_report(phase)
        self.assertEqual(directory, r.ROOT / "output/bc-v1" / phase)
        files = {p.name: p.read_bytes() for p in directory.iterdir()}
        self.assertEqual(set(files), {"report.csv", "report.md", "pairs.csv", "failures.csv"})
        analysis.write_report(phase)
        self.assertEqual(files, {p.name: p.read_bytes() for p in directory.iterdir()})
        for body in files.values():
            self.assertNotIn(b"SENSITIVE", body)
            self.assertNotIn(str(r.ROOT).encode(), body)
        for key, n in (("report.csv", len(data["trials"])), ("pairs.csv", n_pairs),
                       ("failures.csv", sum(not t["delivered"] for t in data["trials"]))):
            rows = list(csv.DictReader(files[key].decode("utf-8-sig").splitlines()))
            self.assertEqual(len(rows), n)
            self.assertTrue(all(None not in row for row in rows))
            if key == "failures.csv":
                self.assertTrue(all(row["正常交付"] == "否" for row in rows))
        columns = None
        for line in files["report.md"].decode().splitlines():
            if line.startswith("|"):
                columns = columns or line.count("|")
                self.assertEqual(columns, line.count("|"), line)
            else:
                columns = None

    def test_export_formal(self):
        """核对复验两项质量及去回放附表，无返回值。"""
        self.assert_export("formal", 4)

    def test_export_combo(self):
        """核对组合五组对照的两项质量及四组交互各指标，无返回值。"""
        self.assert_export("combo", 10 + len(analysis.QUALITY) + len(analysis.COST))


if __name__ == "__main__":
    unittest.main()
