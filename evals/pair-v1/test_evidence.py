"""在隔离根构造合成试次，离线核对登记、反馈和复验。绝不访问实际研究数据或执行复现脚本。"""

import csv
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SPEC = spec_from_file_location("_pair_evidence", Path(__file__).with_name("evidence.py"))  # 同一版本的离线工具。
ev = module_from_spec(SPEC)  # 不向其它研究暴露同名全局模块。
SPEC.loader.exec_module(ev)
fake = ev.module("test_analysis")  # 只调用本轮统计测试的合成数据工厂，始终显式传入临时根。
SCRIPT = (
    b'# HARNESS_PAIR {"primary":"first","neighbor":"second","kind":"preserve","source":"issue:1"}\n'
    b'checks = {"first":{"actual":a(1),"expected":1},"second":{"actual":b(2),"expected":2}}\n'
    b'raise Exception("NEVER_EXECUTE")\n'
)  # 不含真实代码，尾句确保即使误执行也不能假装得到观察结果。


def lines(path, items):
    """把给定的合成记录 items 顺序写入隔离路径 path 的 JSONL 文件，返回完整字节摘要。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = b"".join(json.dumps(item).encode() + b"\n" for item in items)
    path.write_bytes(raw)
    return ev.sha(raw)


def replay(path, script, delta, first, second):
    """写入隔离回放路径 path，冻结脚本 script、补丁 delta 与实际值 first、second，返回合成回执。"""
    path.mkdir(parents=True)
    (path / "repro.py").write_bytes(script)
    (path / "candidate.patch").write_bytes(delta)
    passed = (first, second) == (1, 2)
    fact = dict(status="passed" if passed else "failed", exit_code=int(not passed), script_sha256=ev.sha(script),
                patch_sha256=ev.sha(delta), output=fake.SECRET,
                observations=dict(first=dict(actual=first, expected=1), second=dict(actual=second, expected=2)))
    fake.save(path / "result.json", fact)
    return fact


def command(summary, fact, message=None):
    """为已经回放的 summary 和 fact 生成工具结果事件，有提示 message 时视为验证未通过。"""
    data = dict(behavior_pair=summary, patch_sha256=fact["patch_sha256"],
                status="unverified" if message else "verified")
    return "tool_result", dict(name="run_command", call_id="delivery",
                               result=dict(ok=not message, error=dict(message=message) if message else None, data=data))


class EvidenceTests(unittest.TestCase):
    """仅使用临时根，模拟同一补丁重复回放、提示、请求及最终上报的完整链条。"""

    def setUp(self):
        """为每个用例准备独立临时根和合成全批，选择一个候选试次补入行为观察，无返回值。"""
        self.root = Path(self.enterContext(TemporaryDirectory(dir=ev.HERE))).resolve()  # 本用例唯一允许的根。
        self.data = fake.prepare(self.root)  # 32 条独立合成回执及签发文件。
        _, rows = fake.analysis.load_rows(self.root)
        self.row = next(row for row in rows if row["arm"] == "CP")  # 唯一补充私有机制证据的合成记录。
        self.directory = self.root / ".runtime/pair-v1/trials" / self.row["run"]  # 模拟工作进程回执目录。
        self.report = self.directory / "r/.evaluations" / self.row["report"] / "report.json"  # 原报告。
        self.folder = self.report.parent / "entries" / self.row["run"]  # 隔离回放路径。
        self.events = self.directory / "r" / self.row["run"] / "events.jsonl"  # 无真实消息的模拟事件流。

    def build(self, *, timing="before", script=SCRIPT, replace=None, pipeline=False, repeat=False, main_fails=False,
              http=200, hint=2, edited="source.py", purpose="execution", truncated=False):
        """构造一条失败后改补丁转绿的完整轨迹，返回更新后的合成统计行。

        timing 是相对首次源码写入的登记时序。script 为首版，replace 非空时换脚本重登。
        pipeline 表示收尾反馈，repeat 表示同补丁重复失败，main_fails 指主例自身也失败。
        http 为下一请求状态，None 表示无响应。
        hint 取请求号，None 表示未匹配提示。edited 是写入路径，purpose 为第二请求用途，
        truncated 表示仅返回截断回执。全程只写用例临时根。
        """
        pair = ev.pair.BehaviorPair(fake.SECRET, None)
        pair.saw_source, pair.opaque_command = timing == "after", timing == "unknown"
        old = 0 if b'"repair"' in script else 2
        base = replay(self.folder / "1-baseline", script, b"", 0, old)
        pair.register(script, base, set(), self.folder / "1-baseline/pair.json")
        bad = replay(self.folder / "2-candidate", script, b"before", 0 if main_fails else 1, 0)
        initial = pair.assess(base, bad)
        note = pair.message
        if repeat:
            again = replay(self.folder / "3-candidate", script, b"before", 1, 0)
            pair.assess(base, again)
            self.assertIsNone(pair.message)
        if replace is not None:
            pair.saw_source = True
            script = replace
            base = replay(self.folder / "4-baseline", script, b"", 0, old)
            pair.register(script, base, set(), self.folder / "4-baseline/pair.json")
        good = replay(self.folder / "5-candidate", script, b"patch", 1, 2)
        final = pair.assess(base, good)
        report = json.loads(self.report.read_bytes())
        entry = report["trials"][0]["entry"]
        entry.update(entry_kind="self", baseline=base, candidate=good, behavior_pair=final,
                     repro_paths=["private-script.py"])
        result = json.loads((self.directory / "result.json").read_bytes())
        result["stats"]["report_sha256"] = fake.save(self.report, report)
        trace = [
            ("model_request_started", dict(model_turn=1, purpose="execution")),
            ("model_response", dict(model_turn=1)),
            ("pipeline_feedback", dict(message=dict(content=note))) if pipeline else command(initial, bad, note),
            ("model_request_started", dict(model_turn=2, purpose=purpose)),
            ("model_response", dict(model_turn=2, purpose=purpose, finish_reason="length" if truncated else "tool_calls")),
            ("tool_started", dict(name="edit_file", call_id="edit", arguments_json=json.dumps(dict(path=edited)))),
            ("tool_result", dict(name="edit_file", call_id="edit", result=dict(ok=True))),
            command(final, good),
        ]
        lines(self.events, [dict(run_id=self.row["run"], seq=i, type=k, payload=p)
                            for i, (k, p) in enumerate(trace, 1)])
        requests = [dict(n=1, started=True, request_sha=ev.sha(b"one")), dict(n=1, status=200),
                    dict(n=2, started=True, request_sha=ev.sha(b"two")), dict(n=2, retry=1)]
        statuses = [200]
        if http is not None:
            statuses.append(http)
            requests.append(dict(n=2, status=http))
        result["net"].update(request_sha256=lines(self.directory / "requests.jsonl", requests), statuses=statuses)
        digest = None
        if note and hint:
            digest = lines(self.directory / "feedback.jsonl", [dict(n=hint, pair_feedback=[ev.sha(note.encode())])])
        fake.save(self.directory / "worker.json", dict(id=self.row["report"], run=self.row["run"],
                  calls=2, snapshot=result["stats"]["source"], feedback_sha256=digest))
        self.row["receipt_sha256"] = fake.save(self.directory / "result.json", result)
        return self.project()

    def project(self):
        """返回当前合成试次的重新核对结果，证据变化时抛出 ValueError。"""
        return ev.project(self.root, self.row, fake.analysis.FAULTS)

    def test_complete_chain_and_private_output(self):
        """完整链条按试次去重，所有输出字段脱敏，重复生成两次逐字节相同。"""
        record = self.build(repeat=True)
        for key in ("early_pair", "evaluated", "detected", "feedback", "matched", "accepted", "reply", "written",
                    "green", "corrected", "final_green"):
            self.assertIs(record[key], True, key)
        self.assertEqual((record["incidents"], record["details"]), (1, "2 / 3 / 2 / 200 / 5 / 7 / 8"))
        output = ev.write_report(self.root)
        decoded = {p.name: p.read_text(encoding="utf-8-sig") for p in output.iterdir()}
        self.assertEqual(set(decoded), {"mechanism.md", "mechanism.csv"})
        self.assertEqual(len(list(csv.DictReader(decoded["mechanism.csv"].splitlines()))), 32)
        for marker in (fake.SECRET, "NEVER_EXECUTE", "private-script.py", "source.py", "issue:1", "请核对"):
            self.assertNotIn(marker, str(decoded))
        self.assertIn(ev.sha((self.root / "evals/pair-v1/published.json").read_bytes()), decoded["mechanism.md"])
        ev.write_report(self.root)
        self.assertEqual({p.name: p.read_text(encoding="utf-8-sig") for p in output.iterdir()}, decoded)

    def test_pipeline_repair_after_edit(self):
        """相邻一并修复和原有行为回退分开，收尾提示可精确匹配。"""
        item = self.build(timing="after", pipeline=True, script=SCRIPT.replace(b"preserve", b"repair"))
        self.assertEqual((item["kind"], item["initial"], item["early"]), ("一并修复", "修改后", False))
        self.assertTrue(item["repair"])
        self.assertFalse(item["regression"] or item["early_detection"])
        self.assertTrue(item["corrected"])

    def test_primary_failure_is_separate(self):
        """主例自身失败即使也收到提示，不能列为主例通过后发现邻项失败。"""
        item = self.build(main_fails=True)
        self.assertTrue(item["primary_feedback"] and item["primary_accepted"])
        self.assertFalse(item["detected"] or item["feedback"] or item["corrected"])

    def test_repeat_script_version_is_not_repair(self):
        """换脚本通过、普通命令后的时序未知都不得算作提前登记并在原条件转绿。"""
        item = self.build(timing="unknown", replace=SCRIPT + b"# new version\n")
        self.assertEqual((item["initial"], item["versions"], item["early_pair"]), ("时序不明", 2, None))
        self.assertIsNone(item["early_detection"])
        self.assertIn("无法判断", ev.csv_text([item]))
        self.assertTrue(item["accepted"] and item["written"] and item["final_green"])
        self.assertFalse(item["green"] or item["corrected"])

    def test_duplicate_observation(self):
        """两个名称引用相同表达式时即使脚本通过也没有有效相邻观察。"""
        item = self.build(script=SCRIPT.replace(b"b(2)", b"a(1)"))
        self.assertTrue(item["primary"])
        self.assertFalse(item["covered"] or item["detected"] or item["final_green"])

    def test_script_write_excluded(self):
        """仅修改登记脚本不计入实现写入，也不能串成修复。"""
        item = self.build(edited="private-script.py")
        self.assertTrue(item["green"])
        self.assertFalse(item["written"] or item["corrected"])

    def test_removed_neighbor(self):
        """有过相邻行为证据后，重新登记移除声明不可抹去首版记录。"""
        item = self.build(replace=SCRIPT.replace(b'"neighbor":"second",', b""))
        self.assertTrue(item["early_pair"] and item["detected"] and item["removed"])
        self.assertEqual(item["final_reason"], "移除")
        self.assertFalse(item["final_green"] or item["green"] or item["corrected"])

    def test_interrupted_candidate(self):
        """最后一次候选中断时保留旧版的独立观察，但不得给送评版本套用旧的通过结论。"""
        self.build()
        (self.folder / "6-candidate").mkdir()
        entry = json.loads(self.report.read_bytes())["trials"][0]["entry"]
        entry.pop("candidate")
        entry.update(status="unverified", patch_sha256=ev.sha(b"new"))
        entry["behavior_pair"].update(primary="error", neighbor="error", reason="execution")
        _, attempts, interrupted = ev.history(self.folder, entry)
        self.assertTrue(attempts[-1]["green"])
        self.assertEqual(interrupted, 1)
        self.assertEqual(ev.replay_status(entry, entry["patch_sha256"]), "未见同版回执")
        entry.update(status="candidate_changed")
        self.assertEqual(ev.replay_status(entry, ev.sha(b"other")), "补丁变更")
        self.assertEqual(ev.replay_status(entry, None), "无补丁指纹")

    def test_replay_errors(self):
        """候选确有送评版复验记录时，执行错误、观察失败或入口条件改变分别计算。"""
        delta = ev.sha(b"same")
        for status, expected in (("error", "执行错误"), ("failed", "观察失败"), ("passed", "入口条件未满足")):
            entry = dict(status="unverified", candidate=dict(patch_sha256=delta, status=status))
            self.assertEqual(ev.replay_status(entry, delta), expected)

    def test_unscored_is_unknown(self):
        """没有官方判定时仍计启动，表中不把未知改写为补丁失败。"""
        item = dict(self.build(), valid=False, resolved=False, delivered=False, confirmed=False,
                    verified_failed=False, passed_undelivered=False)
        row, = csv.DictReader(ev.csv_text([item]).lstrip("\ufeff").splitlines())
        self.assertEqual(row["官方通过"], "不可判")
        self.assertIn("|不可判|", ev.markdown([item], "0" * 64))

    def test_truncated_model_response(self):
        """HTTP 成功但模型响应被截断时，不能确认观察到提示后的有效写入。"""
        item = self.build(truncated=True)
        self.assertTrue(item["accepted"])
        self.assertFalse(item["reply"] or item["corrected"])
        self.assertIsNone(item["written"])

    def test_no_next_request(self):
        """可定位提示而没有后续生成时，明确记为未进入下一个请求。"""
        trace = dict(calls=[(1, 1, "execution")])
        state = ev.next_request(2, "synthetic", trace, {1: {}}, True)
        self.assertIsNone(state["next_n"])
        self.assertIs(state["matched"], False)
        self.assertIs(state["accepted"], False)
        self.assertIsNone(ev.next_request(2, "synthetic", trace, {}, True)["matched"])

    def test_no_tracking_distinct_from_no_match(self):
        """反馈账本为空时以工作进程是否声明启用追踪区分缺失与未命中。"""
        item = self.build(hint=None)
        self.assertIs(item["matched"], False)
        path = self.directory / "worker.json"
        worker = json.loads(path.read_bytes())
        worker.pop("feedback_sha256")
        fake.save(path, worker)
        self.assertIsNone(self.project()["matched"])
        worker["run"] = self.row["report"]
        fake.save(path, worker)
        with self.assertRaises(ValueError):
            self.project()

    def test_wrong_request(self):
        """前一个请求有同句不能证明提示进入下一请求。"""
        item = self.build(hint=1)
        self.assertIs(item["matched"], False)
        self.assertIs(item["accepted"], False)
        self.assertFalse(item["corrected"])

    def test_missing_status(self):
        """仅能确认请求包含差异句，后续无 HTTP 回执则保留未知。"""
        item = self.build(http=None)
        self.assertIs(item["matched"], True)
        self.assertIsNone(item["accepted"])
        self.assertIn("无法判断", ev.csv_text([item]))

    def test_summary_request(self):
        """摘要请求和下一次执行严格区分，不能跳到后面一轮寻找成功消息。"""
        item = self.build(purpose="summary")
        self.assertTrue(item["matched"])
        self.assertFalse(item["accepted"] or item["corrected"])

    def test_bad_http_status(self):
        """HTTP 错误不作正常送达，也不由后来的写入与转绿推断模型采纳。"""
        item = self.build(http=429)
        self.assertTrue(item["matched"] and item["green"])
        self.assertFalse(item["accepted"] or item["corrected"])

    def test_receipt_bindings(self):
        """修改任一冻结证据或转移事件归属，均须拒绝出报告。"""
        self.build()
        for path in (self.directory / "result.json", self.report, self.folder / "1-baseline/repro.py",
                     self.folder / "2-candidate/candidate.patch", self.directory / "feedback.jsonl",
                     self.directory / "requests.jsonl"):
            raw = path.read_bytes()
            path.write_bytes(raw + b" ")
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                self.project()
            path.write_bytes(raw)
        self.events.write_bytes(self.events.read_bytes().replace(self.row["run"].encode(), b"another"))
        with self.assertRaises(ValueError):
            ev.write_report(self.root)
        self.assertFalse((self.root / "output").exists())

    def test_sealed_or_invalid_full_batch(self):
        """公告未解封或任一原报告损坏，机制核对不能提前读取单条轨迹。"""
        with patch.object(ev, "project", side_effect=AssertionError("越界读取")) as inspect:
            fake.publish(self.root, dict(self.data, unsealed=False))
            with self.assertRaises(ValueError):
                ev.write_report(self.root)
            fake.publish(self.root, self.data)
            self.report.write_bytes(b"{}")
            with self.assertRaises(ValueError):
                ev.write_report(self.root)
            inspect.assert_not_called()
        self.assertFalse((self.root / "output").exists())


if __name__ == "__main__":
    unittest.main()
