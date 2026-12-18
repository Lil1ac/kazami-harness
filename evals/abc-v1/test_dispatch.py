"""仅在合成目录校验 48 次真实对照使用的隔离、暂停及防重复逻辑，无联网或 Docker 行为。"""

from collections import Counter
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b
import dispatch as runner


class SingleSchedule(unittest.TestCase):
    """每项测试使用独立目录和模拟发送状态。"""

    def setUp(self):
        """创建临时位置、模拟日程和空公告，结束时依次还原根目录绑定。"""
        temp = TemporaryDirectory(dir=r.ROOT / ".tmp")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.multiple(r, HOME=root, TRIALS=root / "runs", HERE=root))
        self.enterContext(patch.multiple(b, MANUAL=root / "manual.pause", SAFETY=root / "safety.pause"))
        self.enterContext(patch.object(runner.d, "PUBLIC", root / "published.json"))
        # 所有题号由序号构造，不能命中真实容器或调度记录。
        cases = {"single": [f"case-{n}" for n in range(12)]}
        details, self.slots = r.design("single", r.ARMS, cases)  # 48 个不可重复的模拟槽位。
        self.spec = dict(slots=self.slots, details=details)  # 不允许进入真实驱动的最小模拟规格。
        self.enterContext(patch.object(b, "load_batch", return_value=self.spec))
        r.store(root / "published.json", {"state": "ready"})

    def test_design(self):
        """四个位置、相邻先后和双进程组合全部平衡，日程拒绝扩大到正式阶段。"""
        self.assertEqual(len({s["run"] for s in self.slots}), 48)
        self.assertEqual(len({(s["arm"], s["case"]) for s in self.slots}), 48)
        arms = [s["arm"] for s in self.slots]
        for i in range(4):
            self.assertEqual(Counter(arms[i::4]), {a: 3 for a in r.ARMS})
        pairs = Counter(tuple(sorted(p)) for p in zip(arms[::2], arms[1::2]))
        adjacency = Counter((a, arms[i+1]) for i, a in enumerate(arms) if i % 4 < 3)
        self.assertEqual((len(pairs), set(pairs.values())), (6, {4}))
        self.assertEqual((len(adjacency), set(adjacency.values())), (12, {3}))
        with self.assertRaises(ValueError):
            r.design("formal", r.ARMS, {"formal": []})

    def test_pair_gate(self):
        """同批两项可以独立完成，不能越过未终结批次，不能从已发布状态再次取号。"""
        self.assertEqual(b.require_turn("single", 1), self.slots[1])
        for index in (0, 1):
            with self.assertRaises(ValueError):
                b.require_turn("single", 2)
            r.store(r.TRIALS / self.slots[index]["run"] / "result.json", dict(net=dict(statuses=[429])))
            with self.assertRaises(ValueError):
                b.require_turn("single", index)
        self.assertEqual(b.require_turn("single", 2), self.slots[2])
        with self.assertRaises(ValueError):
            runner.check_rate(self.spec, 1)
        r.store(r.HERE / "published.json", {"state": "complete"}, replace=True)
        with self.assertRaises(ValueError):
            b.require_turn("single", 2)

    def test_no_repeat(self):
        """已启动但没有最终回执的试次即使是空发送日志也应在读取模型凭据之前停派。"""
        r.store(r.TRIALS / self.slots[0]["run"] / "requests.jsonl", {"started": True, "n": 1})
        with patch.object(b, "check_health"), patch.object(runner.d, "run_worker") as worker:
            with self.assertRaisesRegex(ValueError, "未终结"):
                runner.launch({"single": self.spec})
            worker.assert_not_called()

    def test_disk_pause(self):
        """系统盘或工作盘触及 10 GiB、安全或人工暂停时均拒绝开始。"""
        with patch.object(b.shutil, "disk_usage") as usage:
            usage.return_value.free = 10 * 1024**3
            with self.assertRaises(ValueError):
                b.check_health()
            usage.return_value.free += 1
            b.check_health()
            b.SAFETY.touch()
            with self.assertRaises(ValueError):
                b.check_health()
            with patch.object(b, "SAFETY", r.HOME / "unmarked"):
                b.MANUAL.touch()
                with self.assertRaises(ValueError):
                    b.check_health()


if __name__ == "__main__":
    unittest.main()

