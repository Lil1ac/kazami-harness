"""离线统计与发单边界测试。只使用内存夹具及临时目录，无模型、Docker 或已付费结果依赖。"""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

EVALS = Path(__file__).resolve().parent  # 在隔离解释器中显式定位本批统计实现。
sys.path[:0] = [str(EVALS),str(EVALS/"rsi-v1"),str(EVALS/"issue-abc-v2")]
import analysis as closeout
import protocol as tickets
import paired_results as stats


def outcome(key, arm, ok=True):
    """生成题号 key、组别 arm 的模拟终态；ok 同时控制补丁和交付，只供内存测算。"""
    return dict(case=key, arm=arm, valid=True, models={"stub":1}, completed=True, trigger=None, tools=3, writes=1,
                after_tools={}, delivered=ok, correct=ok, supported=ok, entry=None, regression=[1,0],
                regression_failed=False, target=[int(ok),int(not ok)], target_failed=not ok, elapsed=1, stop=None,
                grade="passed" if ok else "failed", execution="completed", wire=1, calls=1, tokens=7, inputs=5,
                outputs=2, measured=True)


class PairTests(unittest.TestCase):
    """对题级配对、稳定性、门槛和独立计量做可复现的边界检查。"""

    def test_exact_and_pairs(self):
        """验证六进零退的双侧概率，缺组不补零；同题同组重复必须拒绝。"""
        rows = [outcome(k,arm,arm=="B") for k in range(6) for arm in "AB"] + [outcome(6,"A")]
        stat = stats.difference(rows,"B","A","delivered",37)
        self.assertEqual((stat["n"],stat["delta"],stat["ci"],stat["p"]),(6,1,[1,1],0.03125))
        with self.assertRaises(ValueError):
            stats.difference(rows + rows[:1],"B","A","delivered",37)

    def test_sensitivity(self):
        """验证原计划与同名可评分子集分开；未知用量不作零费用处理。"""
        rows = [outcome(str(k),arm) for k in range(3) for arm in "ABC"]
        rows[0].update(valid=False, measured=False)
        rows[3].update(models={"other":1})
        rows[-1].update(intake_tokens=13,intake_model="stub")
        self.assertEqual(len(stats.paired_subset(rows)),6)
        self.assertEqual(len(stats.paired_subset(rows,same_model=True)),3)
        bill = stats.totals(rows)
        self.assertEqual((bill["unknown"],bill["intake_calls"],bill["intake_tokens"],bill["fee"]),(1,1,13,None))
        rows[-1]["intake_model"] = "other"
        self.assertEqual(stats.paired_subset(rows,same_model=True),[])
        self.assertIsNone(stats.difference([], "B", "A", "correct", 1)["p"])

    def test_stable(self):
        """三次中仅一次交付不能记为稳定，少一轮时不得发布。"""
        rows = [dict(outcome("case", "C", i==0), repeat=i) for i in range(3)]
        summary = closeout.stability(rows, ["case"])["C"]
        self.assertEqual((summary["any"],summary["all"],summary["mixed"]),(1,0,1))
        with self.assertRaises(ValueError):
            closeout.stability(rows[1:], ["case"])

    def test_absolute_gate(self):
        """120 题净差 6 题才等于 5 个百分点，触发 12 题及绝对退化边界均按原协议处理。"""
        for gain, injected, expected in ((5,12,False),(6,11,False),(6,12,True),(-6,12,True)):
            rows = [outcome(str(k),arm,k<(60+gain if arm=="C" else 60)) for k in range(120) for arm in "ABC"]
            for v in rows:
                if v["arm"]=="C" and int(v["case"]) < injected:
                    v.update(trigger=6,remaining=4)
            # 改用内存替身，单元测试永不签发真实的消融决定。
            with patch.object(closeout.r,"put") as store:
                self.assertIs(closeout.gate(rows, "fake")["execute"],expected)
                store.assert_called_once()

    def test_issue_schedule(self):
        """三组试次不重复、每题三组且六种组序各出现两次。"""
        rows = tickets.schedule()
        self.assertEqual(len({v["run"] for v in rows}),36)
        orders = []
        for key in tickets.PROBES:
            orders.append("".join(v["arm"] for v in rows if v["case"]==key))
        self.assertEqual(len(set(orders)),6)
        self.assertTrue(all(sorted(order)==list("ABC") and orders.count(order)==2 for order in orders))

    def test_unissued_and_unconfirmed_are_different(self):
        """即便没有修复账本，只要有理解发单记录，也不得自动重跑同一试次。"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("ticket_dispatch", EVALS/"issue-abc-v2/dispatch.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        item = tickets.schedule()[0]
        plan = {"slots":[item]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(tickets,"HOME",Path(tmp)):
            self.assertEqual(module.next_slot(plan),0)
            path = Path(tmp)/"trials"/item["run"]/"intake"
            path.mkdir(parents=True)
            (path/"requests.jsonl").write_text('{"started":true}\n')
            with self.assertRaises(ValueError):
                module.next_slot(plan)


if __name__=="__main__":
    unittest.main()

