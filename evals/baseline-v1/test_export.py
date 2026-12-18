"""在合成登记和临时目录内验证导出、统计及离线网页联动。"""

import csv
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import export
import report_view
import test_analysis


class ExportTest(unittest.TestCase):
    """借用统计测试的临时合成题单，两个测试均与真实批次隔离。"""

    def setUp(self):
        """为两个导出器注入同一合成工作区。测试退出时还原全部模块变量并清理临时文件。"""
        fixture = test_analysis.AnalysisTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.r = test_analysis.r  # 已替换路径的临时登记对象。
        for module in (export, report_view, export.analysis):
            self.enterContext(patch.object(module, "r", self.r))
        self.public = self.r.HERE / "published.json"  # 合成公告的唯一路径。

    def test_reject_early(self):
        """提前导出时应无任何结果文件，两个入口都要拒绝。"""
        self.r.store(self.public, dict(self.r.read(self.public), unsealed=False), replace=True)
        for operation in (export.write_results, report_view.render):
            with self.assertRaises(ValueError):
                operation()
        self.assertFalse((self.r.ROOT / "output").exists())

    def test_cross_format(self):
        """检查三种格式、HTML 下载目标、首试和复测分母、配对与脱敏字段。"""
        folder = export.write_results()
        html = report_view.render().read_text("utf-8")
        for fmt in ("csv", "json", "md"):
            self.assertIn(f'href="results.{fmt}"', html)
            content = (folder / f"results.{fmt}").read_text("utf-8-sig")
            self.assertNotIn("PRIVATE-", content)
            self.assertNotIn("Hstar", content)
        view = json.loads((folder / "results.json").read_bytes())
        formal, tickets = view["batches"]
        self.assertEqual([g["observed"] for g in formal["groups"]], [28, 28])
        self.assertEqual(formal["comparisons"][0]["matched"], 27)
        self.assertEqual([g["observed"] for g in tickets["groups"]], [12])
        self.assertFalse(tickets["comparisons"])
        with (folder / "results.csv").open(encoding="utf-8-sig", newline="") as stream:
            data = list(csv.DictReader(stream))
        self.assertEqual(len(data), 84)
        self.assertEqual([t["report"] for t in data], [t["report"] for t in view["trials"]])
        self.assertEqual(sum(int(t["calls"]) for t in data), view["calls"])


if __name__ == "__main__":
    unittest.main()

