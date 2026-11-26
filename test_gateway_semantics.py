"""覆盖任务说明中的关键不变量：无正文 304、shared=false、弱 etag 跨变体、
history 不得回流、合并重验证、vary 硬阻挡、TTL 边界与持久化。"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cachegateway.core import Gateway
from cachegateway.replay_support import flat_events, run_messages


def msg(at, kind, record):
    return {"at": at, "kind": kind, "record": record}


class NoBody304Tests(unittest.TestCase):
    def test_304_without_local_body_cannot_supply_data(self):
        rows = [
            msg(0, "request", {"id": "b", "uri": "/x", "headers": {}, "allow_stale": False}),
            msg(1, "validate", {"id": "b", "ticket": "tb", "etag": "ghost",
                                "basis": {"d": 1}}),
            msg(2, "origin", {"ticket": "tb", "status": 304, "etag": "ghost",
                              "versions": {"d": 1}}),
        ]
        gw, envs = run_messages(rows)
        events = flat_events(envs)
        applied = [e for e in events if e.get("type") == "origin_applied"][0]
        self.assertEqual(applied["disposition"], "confirmed_without_local_body")
        self.assertTrue(applied["still_waiting"])
        self.assertEqual(
            applied["still_waiting"][0]["reason"],
            "304_without_trusted_local_body_cannot_supply_data",
        )
        # 没有任何正文响应
        self.assertFalse([e for e in events if e.get("type") == "cache_response"])
        self.assertEqual(gw.state.requests["b"].status, "waiting")

        # 干净全量取后才能交付数据
        gw.handle(msg(3, "validate", {"id": "b", "ticket": "tb2"}))
        out = gw.handle(msg(4, "origin", {
            "ticket": "tb2", "status": 200, "etag": "e2", "body": "DATA",
            "vary": [], "versions": {"d": 1}, "ttl": 5, "shared": True,
        }))
        resp = [e for e in out if e.get("type") == "cache_response"][0]
        self.assertEqual(resp["body"], "DATA")

    def test_client_owned_validator_gets_relayed_304_confirmation(self):
        rows = [
            msg(0, "request", {"id": "c", "uri": "/x", "headers": {},
                               "if_none_match": "tok", "allow_stale": False}),
            msg(1, "validate", {"id": "c", "ticket": "tc", "etag": "tok"}),
            msg(2, "origin", {"ticket": "tc", "status": 304, "etag": "tok",
                              "versions": {}}),
        ]
        gw, envs = run_messages(rows)
        resps = [e for e in flat_events(envs) if e.get("type") == "cache_response"]
        self.assertEqual(len(resps), 1)
        self.assertEqual(resps[0]["status"], 304)
        self.assertIsNone(resps[0]["body"])
        self.assertIn("client_owned", resps[0]["via"])
        self.assertEqual(gw.state.requests["c"].status, "completed")


class NotSharedTests(unittest.TestCase):
    def test_shared_false_body_delivered_but_not_cached(self):
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/priv", "headers": {},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "r1", "ticket": "t1"}),
            msg(2, "origin", {"ticket": "t1", "status": 200, "etag": "s",
                              "body": "secret", "vary": [], "versions": {"d": 1},
                              "ttl": 9, "shared": False}),
            msg(3, "request", {"id": "r2", "uri": "/priv", "headers": {},
                               "allow_stale": False}),
        ]
        gw, envs = run_messages(rows)
        events = flat_events(envs)
        r1_resp = [e for e in events if e.get("type") == "cache_response"
                   and e.get("request_id") == "r1"][0]
        self.assertEqual(r1_resp["body"], "secret")  # 调用方拿得到
        r2_wait = [e for e in events if e.get("type") == "waiting"
                   and e.get("request_id") == "r2"][0]
        self.assertIn("no_shared_representation", r2_wait["reasons"])
        report = gw.inspect_uri("/priv")
        self.assertEqual(report["current_variants"], [])
        self.assertEqual(len(report["history"]), 1)
        self.assertEqual(report["history"][0]["reason"], "origin_declared_not_shared")


class WeakEtagVariantTests(unittest.TestCase):
    def test_validator_from_other_variant_is_rejected(self):
        rows = [
            msg(0, "request", {"id": "z", "uri": "/i", "headers": {"language": "zh"},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "z", "ticket": "tz"}),
            msg(2, "origin", {"ticket": "tz", "status": 200, "etag": 'W/"same"',
                              "body": "甲", "vary": ["language"],
                              "versions": {"entry": 1}, "ttl": 10, "shared": True}),
            msg(0, "request", {"id": "e", "uri": "/i", "headers": {"language": "en"},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "e", "ticket": "te"}),
            msg(2, "origin", {"ticket": "te", "status": 200, "etag": 'W/"same"',
                              "body": "A", "vary": ["language"],
                              "versions": {"entry": 1}, "ttl": 10, "shared": True}),
            # 错误演练：fr 请求却拿着 zh/en 复用的 etag 来验证
            msg(3, "request", {"id": "fr", "uri": "/i", "headers": {"language": "fr"},
                               "allow_stale": False}),
            msg(4, "validate", {"id": "fr", "ticket": "tf", "etag": 'W/"same"',
                                "basis": {"entry": 1}}),
            msg(5, "origin", {"ticket": "tf", "status": 304, "etag": 'W/"same"',
                              "versions": {"entry": 1}}),
        ]
        gw, envs = run_messages(rows)
        events = flat_events(envs)
        tf = [e for e in events if e.get("type") == "ticket_opened"
              and e.get("ticket") == "tf"][0]
        self.assertIsNone(tf["target_rep_id"])
        self.assertTrue(any("拒绝绑定" in w for w in tf["warnings"]))
        applied = [e for e in events if e.get("type") == "origin_applied"
                   and e.get("ticket") == "tf"][0]
        self.assertEqual(applied["disposition"], "confirmed_without_local_body")
        self.assertEqual(gw.state.requests["fr"].status, "waiting")


class HistoryLate304Tests(unittest.TestCase):
    def test_304_arriving_after_new_200_does_not_resurrect_old_rep(self):
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/u", "headers": {},
                               "allow_stale": False}),
            msg(0, "validate", {"id": "r1", "ticket": "t1"}),
            msg(0, "origin", {"ticket": "t1", "status": 200, "etag": "a",
                              "body": "old", "vary": [], "versions": {"d": 1},
                              "ttl": 1, "shared": True}),
            msg(5, "request", {"id": "r2", "uri": "/u", "headers": {},
                               "allow_stale": False}),
            msg(6, "validate", {"id": "r2", "ticket": "old", "etag": "a",
                                "basis": {"d": 1}}),
            # 新的全量取先回来，替换 a
            msg(7, "validate", {"id": "r2", "ticket": "new"}),
            msg(8, "origin", {"ticket": "new", "status": 200, "etag": "b",
                              "body": "new", "vary": [], "versions": {"d": 2},
                              "ttl": 10, "shared": True}),
            # 旧票的 304 才到
            msg(9, "origin", {"ticket": "old", "status": 304, "etag": "a",
                              "versions": {"d": 1}}),
        ]
        gw, envs = run_messages(rows)
        events = flat_events(envs)
        old304 = [e for e in events if e.get("type") == "origin_applied"
                  and e.get("ticket") == "old"][0]
        self.assertEqual(old304["disposition"], "late_304_ignored_history")
        report = gw.inspect_uri("/u")
        self.assertEqual(report["current_variants"][0]["etag"], "b")
        old_hist = [h for h in report["history"] if h["etag"] == "a"][0]
        self.assertEqual(old_hist["reason"], "replaced_by_new_result")


class CoalesceTests(unittest.TestCase):
    def test_equal_requests_share_one_full_fetch(self):
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/c", "headers": {"language": "zh"},
                               "allow_stale": False}),
            msg(0, "request", {"id": "r2", "uri": "/c", "headers": {"language": "zh"},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "r1", "ticket": "t1"}),
            msg(2, "origin", {"ticket": "t1", "status": 200, "etag": "x",
                               "body": "X", "vary": ["language"],
                               "versions": {"d": 1}, "ttl": 10, "shared": True}),
        ]
        gw, envs = run_messages(rows)
        t1 = [e for e in flat_events(envs) if e.get("type") == "ticket_opened"][0]
        self.assertIn("r2", t1["coalesced_ids"])
        for rid in ("r1", "r2"):
            req = gw.inspect_request(rid)
            self.assertEqual(req["status"], "completed")
            self.assertEqual(req["response"]["body"], "X")
        self.assertEqual(gw.state.stats["origin_200"], 1)


class VaryHardBlockTests(unittest.TestCase):
    def test_request_carrying_new_selector_dimension_is_not_mapped_to_old_variant(self):
        rows = [
            msg(0, "request", {"id": "z", "uri": "/v", "headers": {"language": "zh"},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "z", "ticket": "tz"}),
            msg(2, "origin", {"ticket": "tz", "status": 200, "etag": "z1",
                              "body": " zh summary", "vary": ["language"],
                              "versions": {"d": 1}, "ttl": 100, "shared": True}),
            msg(3, "request", {"id": "d", "uri": "/v",
                               "headers": {"language": "en", "layout": "detail"},
                               "allow_stale": False}),
            msg(4, "validate", {"id": "d", "ticket": "td"}),
            msg(5, "origin", {"ticket": "td", "status": 200, "etag": "d1",
                              "body": "EN detail", "vary": ["language", "layout"],
                              "versions": {"d": 1}, "ttl": 100, "shared": True}),
            # 旧 zh 变体没有 layout 维度；请求显式带 layout=print → 禁止随意映射
            msg(6, "request", {"id": "p", "uri": "/v",
                               "headers": {"language": "zh", "layout": "print"},
                               "allow_stale": False}),
        ]
        gw, envs = run_messages(rows)
        wait = [e for e in flat_events(envs) if e.get("type") == "waiting"
                and e.get("request_id") == "p"][0]
        self.assertIn("vary_selector_dimension_not_recorded_for_variant",
                      wait["reasons"])
        self.assertEqual(wait["suggested_action"], "clean_fetch")

        # allow_stale 时仍可读旧，但必须标明原因
        out = gw.handle(msg(7, "request", {
            "id": "p2", "uri": "/v",
            "headers": {"language": "zh", "layout": "print"},
            "allow_stale": True,
        }))
        resp = [e for e in out if e.get("type") == "cache_response"][0]
        self.assertTrue(resp["stale"])
        self.assertIn("vary_selector_dimension_not_recorded_for_variant",
                      resp["reasons"])


class ClientConditionalTests(unittest.TestCase):
    def test_inm_matching_fresh_rep_is_304_mismatch_gets_body(self):
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/q", "headers": {},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "r1", "ticket": "t1"}),
            msg(2, "origin", {"ticket": "t1", "status": 200, "etag": "cur",
                              "body": "CUR", "vary": [], "versions": {"d": 1},
                              "ttl": 100, "shared": True}),
            msg(3, "request", {"id": "match", "uri": "/q", "headers": {},
                               "if_none_match": "cur", "allow_stale": False}),
            msg(3, "request", {"id": "mismatch", "uri": "/q", "headers": {},
                               "if_none_match": "old", "allow_stale": False}),
        ]
        gw, envs = run_messages(rows)
        events = flat_events(envs)
        m = [e for e in events if e.get("request_id") == "match"
             and e.get("type") == "cache_response"][0]
        mm = [e for e in events if e.get("request_id") == "mismatch"
              and e.get("type") == "cache_response"][0]
        self.assertEqual(m["status"], 304)
        self.assertEqual(mm["status"], 200)
        self.assertEqual(mm["body"], "CUR")


class TtlBoundaryTests(unittest.TestCase):
    def test_ttl_expiry_is_strict(self):
        base = [
            msg(0, "request", {"id": "r1", "uri": "/t", "headers": {},
                               "allow_stale": False}),
            msg(0, "validate", {"id": "r1", "ticket": "t1"}),
            msg(0, "origin", {"ticket": "t1", "status": 200, "etag": "e",
                              "body": "B", "vary": [], "versions": {"d": 1},
                              "ttl": 5, "shared": True}),
        ]
        gw, _ = run_messages(base + [
            msg(4, "request", {"id": "fresh", "uri": "/t", "headers": {},
                               "allow_stale": False}),
        ])
        self.assertEqual(gw.state.requests["fresh"].status, "completed")

        gw.handle(msg(5, "request", {"id": "old", "uri": "/t", "headers": {},
                                    "allow_stale": False}))
        self.assertEqual(gw.state.requests["old"].status, "waiting")

    def test_successful_304_renews_lease_but_keeps_provenance(self):
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/t2", "headers": {},
                               "allow_stale": False}),
            msg(0, "validate", {"id": "r1", "ticket": "t1"}),
            msg(0, "origin", {"ticket": "t1", "status": 200, "etag": "e",
                              "body": "B", "vary": [], "versions": {"d": 1},
                              "ttl": 5, "shared": True}),
            msg(6, "request", {"id": "r2", "uri": "/t2", "headers": {},
                               "allow_stale": False}),
            msg(6, "validate", {"id": "r2", "ticket": "t2", "etag": "e",
                                "basis": {"d": 1}}),
            msg(7, "origin", {"ticket": "t2", "status": 304, "etag": "e",
                              "versions": {"d": 1}}),
            msg(8, "request", {"id": "r3", "uri": "/t2", "headers": {},
                               "allow_stale": False}),
        ]
        gw, envs = run_messages(rows)
        r3 = gw.state.requests["r3"]
        self.assertEqual(r3.status, "completed")
        self.assertEqual(r3.disposition, "body")
        self.assertEqual(r3.response["via"], "shared_fresh_hit")
        prov = r3.response["provenance"]
        self.assertEqual(prov["stored_at"], 0)  # 原始来源时刻不变
        self.assertEqual(prov["stored_boot"], 1)
        self.assertEqual(prov["expires_at"], 12)  # 7 + ttl5


class OperatorDecisionTests(unittest.TestCase):
    def test_operator_allows_stale_on_pending_request_then_fail_other(self):
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/o", "headers": {},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "r1", "ticket": "t1"}),
            msg(2, "origin", {"ticket": "t1", "status": 200, "etag": "a",
                              "body": "OLD", "vary": [], "versions": {"entry": 1},
                              "ttl": 1, "shared": True}),
            msg(3, "edit", {"edit": "g", "floors": {"entry": 2}}),
            msg(4, "request", {"id": "strict", "uri": "/o", "headers": {},
                               "allow_stale": False}),
        ]
        gw, _ = run_messages(rows)
        self.assertEqual(gw.state.requests["strict"].status, "waiting")

        # 值班员 inspect 后决定让 strict 读旧（同一请求 id）
        resp = gw.operator_allow_stale("strict", at=5)
        self.assertTrue(resp["stale"])
        self.assertEqual(resp["body"], "OLD")
        self.assertEqual(resp["via"], "operator_allowed_stale_read")
        self.assertEqual(gw.state.requests["strict"].status, "completed")

        # 另一个等待请求可被显式标记失败
        gw.handle(msg(5, "request", {"id": "needlatest", "uri": "/o",
                                     "headers": {}, "allow_stale": False}))
        ev = gw.operator_fail("needlatest", "oncall_gave_up")
        self.assertEqual(ev["type"], "request_failed")
        verdict_req = gw.state.requests["needlatest"]
        self.assertEqual(verdict_req.status, "failed")
        self.assertIn("oncall_gave_up", verdict_req.notes)


class PersistenceTests(unittest.TestCase):
    def test_reload_and_id_minter_continuity(self):
        tmp = tempfile.mkdtemp(prefix="cg-persist-")
        rows = [
            msg(0, "request", {"id": "r1", "uri": "/p", "headers": {"language": "zh"},
                               "allow_stale": False}),
            msg(1, "validate", {"id": "r1", "ticket": "t1"}),
            msg(2, "origin", {"ticket": "t1", "status": 200, "etag": "a",
                              "body": "BODY", "vary": ["language"],
                              "versions": {"entry": 1}, "ttl": 10, "shared": True}),
            msg(3, "restart", {}),
        ]
        gw, _ = run_messages(rows, state_dir=tmp)
        self.assertEqual(gw.state.boot, 2)

        # 全新对象从同一文件加载（模拟值班员另开 inspect/进程）
        reloaded = Gateway.load(gw.store)
        report = reloaded.inspect_uri("/p")
        v = report["current_variants"][0]
        self.assertEqual(v["body"], "BODY")
        self.assertEqual(v["variant"], {"language": "zh"})
        self.assertEqual(v["stored_boot"], 1)  # 正文来自重启前 boot1
        self.assertEqual(v["etag"], "a")

        # 重启后新铸造的 id 不与既有 id 碰撞
        before = {r.rep_id for us in reloaded.state.uris.values() for r in us.reps}
        reloaded.handle(msg(4, "request", {"id": "r2", "uri": "/p",
                                            "headers": {"language": "en"},
                                            "allow_stale": False}))
        reloaded.handle(msg(5, "validate", {"id": "r2", "ticket": "t2"}))
        reloaded.handle(msg(6, "origin", {
            "ticket": "t2", "status": 200, "etag": "b", "body": "E",
            "vary": ["language"], "versions": {"entry": 1}, "ttl": 10,
            "shared": True}))
        after_ids = {r.rep_id for us in reloaded.state.uris.values() for r in us.reps}
        self.assertTrue(before.isdisjoint(after_ids - before))
        self.assertEqual(len(after_ids), 2)


class CliSubprocessTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent

    def test_replay_json_then_offline_inspect(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "st"
            cmd = [sys.executable, "-m", "cachegateway", "replay",
                   "examples/late-304-after-edit.jsonl",
                   "--state-dir", str(state), "--format", "json"]
            proc = subprocess.run(cmd, cwd=self.ROOT, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith("{")]
            self.assertTrue(lines)
            scenario_state = state / "late-304-after-edit"

            insp = subprocess.run(
                [sys.executable, "-m", "cachegateway", "inspect",
                 "--state-dir", str(scenario_state), "--edit", "group",
                 "--format", "json"],
                cwd=self.ROOT, capture_output=True, text=True,
            )
            self.assertEqual(insp.returncode, 0, insp.stderr)
            payload = json.loads(insp.stdout)
            self.assertTrue(payload["report"]["fully_fulfilled"])

    def test_stream_continuous_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            rows = "\n".join([
                json.dumps(msg(0, "request", {"id": "r", "uri": "/s", "headers": {},
                                              "allow_stale": False})),
                json.dumps(msg(1, "validate", {"id": "r", "ticket": "t"})),
                json.dumps(msg(2, "origin", {"ticket": "t", "status": 200,
                                             "etag": "e", "body": "S", "vary": [],
                                             "versions": {"d": 1}, "ttl": 5,
                                             "shared": True})),
            ]) + "\n"
            proc = subprocess.run(
                [sys.executable, "-m", "cachegateway", "stream",
                 "--state-dir", str(Path(td) / "live"), "--format", "json"],
                cwd=self.ROOT, input=rows, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('"body": "S"', proc.stdout)


if __name__ == "__main__":
    unittest.main()
