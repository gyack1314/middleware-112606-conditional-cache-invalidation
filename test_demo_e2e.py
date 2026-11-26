"""合成目录+源站+工作台完整演练必须走到整组兑现。"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from cachegateway.demo import run_demo


class DemoEndToEndTests(unittest.TestCase):
    def test_demo_completes_with_all_parts_fulfilled(self):
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                run_demo(Path(td) / "demo-state")
            transcript = buf.getvalue()

            # 关键叙事节点都应出现在值班员 transcript 中
            for needle in (
                "HTTP 304",                 # 客户标记命中 -> 只确认未变
                "late_304_superseded",      # 迟到 304 被边界压倒
                "STALE",                    # allow_stale 读旧并标记
                "重启完成 boot=2",
                "同等条件共享该次重验证",      # slow+strict 合并
                "catalog-2",
                "全部兑现",
                "已知选择头并集",
            ):
                self.assertIn(needle, transcript, f"演练缺少节点：{needle}")

            # 离线检查状态：三个编辑部分最终全部兑现
            from cachegateway.core import Gateway
            from cachegateway.store import StateStore

            gw = Gateway.load(StateStore(Path(td) / "demo-state"))
            report = gw.inspect_edit("catalog-2")
            self.assertTrue(report["fully_fulfilled"], report["unfulfilled_parts"])
            self.assertEqual(report["unfulfilled_parts"], [])

            doc = gw.inspect_uri("/catalog/guide-1")
            bodies = {v["variant"].get("language") +
                       ("/" + v["variant"]["layout"] if v["variant"].get("layout") else ""):
                       v["body"] for v in doc["current_variants"]}
            self.assertIn("zh", bodies)
            self.assertIn("en", bodies)
            self.assertIn("en/detail", bodies)
            self.assertIn("v2", bodies["zh"])
            self.assertIn("v2 English", bodies["en"])


if __name__ == "__main__":
    unittest.main()
