"""对跨阶段顺序、计量与候选隔离做离线测试，仅读签发件及合成数据。"""

from collections import Counter
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b
import dispatch as host


class TwoStages(unittest.TestCase):
    """核验两组抽样、调度和封存的边界，不打开正在执行的试次目录。"""

    def test_schedule(self):
        """使用两份签发件验证跨阶段 UUID 唯一、题号互斥、组序和双进程负载平衡。"""
        all_runs, all_keys = set(), set()
        for phase, arms in r.ARMS.items():
            spec = b.load_batch(phase)
            slots = spec["slots"]
            keys = set(r.cases(phase))
            self.assertEqual(12, len(keys))
            self.assertFalse(keys & all_keys)
            all_keys.update(keys)
            self.assertEqual(len(arms)*12, len(slots))
            self.assertEqual({(s["arm"], s["case"]) for s in slots}, {(a, k) for a in arms for k in keys})
            self.assertEqual(len({k.split("__")[0] for k in keys}), 8 if phase == "formal" else 9)
            for i in range(len(arms)):
                self.assertEqual(Counter(t["arm"] for t in slots[i::len(arms)]), {a: 12//len(arms) for a in arms})
            together = Counter(tuple(sorted([p["arm"], q["arm"]])) for p, q in zip(slots[::2], slots[1::2]))
            self.assertEqual(set(together.values()), {12} if phase == "formal" else {4})
            all_runs.update(s["run"] for s in slots)
        self.assertNotIn("django__django-14140", all_keys)
        self.assertEqual(len(all_runs), 72)

    def test_second_stage(self):
        """造出不同发布状态，验证第一阶段缺核验或摘要漂移时均无法进入组合阶段。"""
        with TemporaryDirectory(dir=r.ROOT / ".tmp") as temp:
            root = Path(temp)
            with patch.multiple(r, HOME=root / "run", HERE=root, PHASE="combo"):
                path = root / "formal/published.json"
                plan = r.HOME / "formal/plan.json"
                r.store(plan, dict(study=r.STUDY))
                r.store(root / "combo/published.json", dict(state="ready"))
                r.store(path, dict(state="ready", unsealed=False))
                with self.assertRaises(ValueError):
                    b.phase_gate("combo")
                fake = dict(state="complete", unsealed=True, started=24, trials=list(range(24)), protocol=r.digest(plan))
                r.store(path, fake, replace=True)
                with self.assertRaises(FileNotFoundError):
                    b.phase_gate("combo")
                r.store(r.HOME / "formal/verified.json", dict(publication=r.digest(path)))
                b.phase_gate("combo")
                r.store(path, dict(fake, calls=1000), replace=True)
                with self.assertRaises(ValueError):
                    b.phase_gate("combo")

    def test_no_repeat(self):
        """使用合成工作目录确认已发送、已完成及跨批次试次均无法再次领取。"""
        phase = "formal"
        with TemporaryDirectory(dir=r.ROOT / ".tmp") as temp, patch.multiple(r, TRIALS=Path(temp), PHASE=phase,
                PLAN=r.HOME / phase / "plan.json"), patch.object(b, "phase_gate"):
            item = b.require_turn(phase, 0)
            with self.assertRaises(ValueError):
                b.require_turn(phase, 2)
            r.store(r.TRIALS / item["run"] / "requests.jsonl", dict(started=True, n=1))
            with self.assertRaises(ValueError):
                b.require_turn(phase, 0)
            self.assertNotEqual(item["arm"], b.require_turn(phase, 1)["arm"])
            with self.assertRaises(ValueError):
                b.require_turn("combo", 0)

    def test_premature(self):
        """构造当前阶段的健康公告，对超限请求和提前解封分别断言失败。"""
        for phase in r.PHASES:
            spec = b.load_batch(phase)
            count, plan = r.CAPS[phase], b.protocol(phase)
            sample = host.d.Publication.model_validate(dict(protocol=spec["protocol"], requested=r.MODEL, state="running",
                unsealed=False, active=phase, max_trials=count, max_calls=60*count, calls=10, started=2,
                archives=spec["digests"], batches=[dict(spec["details"], started=2, finished=0)], trials=[]))
            host.check_records(sample, plan)
            for update in (dict(calls=121), dict(unsealed=True), dict(trials=[{}])):
                with self.assertRaises(ValueError):
                    host.check_records(sample.model_copy(update=update), plan)


if __name__ == "__main__":
    unittest.main()

