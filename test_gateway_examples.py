"""两个随包演练资料必须满足的关键事实。"""

import unittest

from cachegateway.core import Gateway
from cachegateway.replay_support import (
    events_for_request,
    flat_events,
    last_event_of,
    run_example,
)


class Late304AfterEditTests(unittest.TestCase):
    def setUp(self):
        self.gw, self.envs = run_example("late-304-after-edit.jsonl")
        self.events = flat_events(self.envs)

    def test_initial_body_provenance(self):
        resp = [
            e for e in events_for_request(self.envs, "init")
            if e["type"] == "cache_response"
        ][0]
        self.assertEqual(resp["status"], 200)
        self.assertEqual(resp["body"], "旧说明")
        p = resp["provenance"]
        self.assertEqual(p["etag"], "a")
        self.assertEqual(p["versions"], {"entry": 1, "file": 3})
        self.assertEqual(p["variant"], {"language": "zh"})
        self.assertEqual(p["origin_ticket"], "initial")

    def test_slow_request_suggests_conditional_with_exact_basis(self):
        waiting = [e for e in events_for_request(self.envs, "slow")
                   if e["type"] == "waiting"][0]
        self.assertEqual(waiting["suggested_action"], "conditional_revalidate")
        self.assertEqual(
            waiting["suggested_validate"],
            {"etag": "a", "basis": {"entry": 1, "file": 3}},
        )
        ticket = last_event_of(self.envs, "ticket_opened")
        # 最后一个 ticket_opened 是 new；older 单独取
        older = [e for e in self.events
                 if e.get("type") == "ticket_opened" and e.get("ticket") == "older"][0]
        self.assertEqual(older["mode"], "conditional")
        self.assertTrue(older["trusted_local_body"])
        self.assertEqual(older["target_versions"], {"entry": 1, "file": 3})

    def test_edit_marks_part_unfulfilled(self):
        edit_ev = last_event_of(self.envs, "edit_published")
        self.assertEqual(edit_ev["unfulfilled_parts"], 1)
        self.assertEqual(edit_ev["open_tickets_below_floor"], ["older"])

    def test_strict_refuses_to_share_low_basis_ticket(self):
        waiting = [e for e in events_for_request(self.envs, "strict")
                   if e["type"] == "waiting"][0]
        refusal = waiting["open_ticket_refused"]
        self.assertEqual(refusal["ticket"], "older")
        self.assertEqual(refusal["reason"], "revalidation_basis_below_required_floor")

    def test_reader_gets_explicit_stale_body(self):
        resp = [e for e in events_for_request(self.envs, "reader")
                if e["type"] == "cache_response"][0]
        self.assertTrue(resp["stale"])
        self.assertEqual(resp["status"], 200)
        self.assertEqual(resp["body"], "旧说明")
        deps = {x["dep"]: x for x in resp["lag"]}
        self.assertEqual(deps["entry"]["need"], 2)
        self.assertEqual(deps["file"]["need"], 4)

    def test_late_304_does_not_fulfill_edit_or_stamp_slow(self):
        applied = [e for e in self.events
                   if e.get("type") == "origin_applied" and e.get("ticket") == "older"][0]
        self.assertEqual(applied["disposition"], "late_304_superseded_by_edit_boundary")
        self.assertFalse(applied["boundary_covers"])
        self.assertEqual(applied["fulfilled_edit_parts"], [])
        self.assertIn("slow", [w["request_id"] for w in applied["still_waiting"]])
        # 304 处理刚结束时 slow 仍在等待；它最终由 new 票合并兑现（见下一测试）
        after_304 = [e for e in self.events
                     if e.get("type") == "origin_applied" and e.get("ticket") == "older"][0]
        self.assertEqual(
            {w["request_id"] for w in after_304["still_waiting"]}, {"slow"}
        )

    def test_restart_event_reports_pending_requirements(self):
        restarted = last_event_of(self.envs, "restarted")
        self.assertEqual(restarted["boot"], 2)
        self.assertEqual(restarted["pending_requests"], 2)  # strict + slow

    def test_state_file_on_disk_can_be_reloaded_after_restart_point(self):
        # 完整跑完后磁盘状态可重新加载，且严格请求已由 new 票兑现为新正文
        reloaded = Gateway.load(self.gw.store)
        req = reloaded.inspect_request("strict")
        self.assertTrue(req["known"])
        self.assertEqual(req["status"], "completed")
        self.assertEqual(req["response"]["body"], "新说明")
        self.assertEqual(req["response"]["provenance"]["stored_boot"], 2)

    def test_new_clean_fetch_coalesces_slow_and_fulfills_group(self):
        new_ticket = [e for e in self.events
                      if e.get("type") == "ticket_opened" and e.get("ticket") == "new"][0]
        self.assertEqual(new_ticket["mode"], "full")  # 不带 etag
        self.assertIn("slow", new_ticket["coalesced_ids"])

        for rid in ("strict", "slow"):
            resps = [e for e in events_for_request(self.envs, rid)
                     if e["type"] == "cache_response" and e.get("body") == "新说明"]
            self.assertTrue(resps, f"{rid} 应收到新正文")
            self.assertEqual(resps[-1]["provenance"]["versions"],
                             {"entry": 2, "file": 4})

        report = self.gw.inspect_edit("group")
        self.assertTrue(report["fully_fulfilled"])
        self.assertEqual(report["unfulfilled_parts"], [])
        part = report["parts"][0]
        self.assertEqual(part["via"], "origin_200")
        self.assertEqual(part["fulfilled_by_ticket"], "new")

    def test_old_representation_in_history_not_current(self):
        uri_report = self.gw.inspect_uri("/item")
        self.assertEqual(len(uri_report["current_variants"]), 1)
        current = uri_report["current_variants"][0]
        self.assertEqual(current["etag"], "b")
        self.assertEqual(len(uri_report["history"]), 1)
        self.assertEqual(uri_report["history"][0]["etag"], "a")


class VariedCacheTests(unittest.TestCase):
    def setUp(self):
        self.gw, self.envs = run_example("varied-cache-and-client-conditional.jsonl")
        self.events = flat_events(self.envs)

    def test_weak_etag_does_not_collapse_variants(self):
        uri_report = self.gw.inspect_uri("/item")
        variants = {tuple(sorted(v["variant"].items())): v
                    for v in uri_report["current_variants"]}
        zh = variants[(("language", "zh"),)]
        en = variants[(("language", "en"),)]
        self.assertEqual(zh["body"], "甲")
        self.assertEqual(en["body"], "A")
        self.assertEqual(zh["etag"], en["etag"])
        self.assertNotEqual(zh["rep_id"], en["rep_id"])

    def test_client_validator_gets_immediate_304_without_origin(self):
        resp = [e for e in events_for_request(self.envs, "has-en")
                if e["type"] == "cache_response"][0]
        self.assertEqual(resp["status"], 304)
        self.assertEqual(resp["action"], "not_modified")
        self.assertIsNone(resp["body"])
        # has-en 之后没有新增 ticket（只有 z、e、n 三张）
        tickets = [e["ticket"] for e in self.events if e.get("type") == "ticket_opened"]
        self.assertEqual(sorted(tickets), ["e", "n", "z"])

    def test_needs_zh_gets_chinese_body_despite_shared_etag(self):
        resp = [e for e in events_for_request(self.envs, "needs-zh")
                if e["type"] == "cache_response"][0]
        self.assertEqual(resp["status"], 200)
        self.assertEqual(resp["body"], "甲")

    def test_edit_invalidates_both_language_variants(self):
        edit_ev = last_event_of(self.envs, "edit_published")
        self.assertEqual(edit_ev["tracked_parts"], 2)
        self.assertEqual(edit_ev["unfulfilled_parts"], 2)

    def test_new_layout_variant_is_separate_and_expands_vary(self):
        applied = [e for e in self.events
                   if e.get("type") == "origin_applied" and e.get("ticket") == "n"][0]
        self.assertTrue(applied["vary_contract_change"]["selector_expanded"])
        self.assertEqual(applied["variant"],
                         {"language": "en", "layout": "detail"})
        resp = [e for e in events_for_request(self.envs, "fresh-en")
                if e["type"] == "cache_response"][0]
        self.assertEqual(resp["body"], "Details")

    def test_fresh_zh_left_waiting_and_marked_previous_generation(self):
        waiting = [e for e in events_for_request(self.envs, "fresh-zh")
                   if e["type"] == "waiting"][0]
        self.assertIn("edit_floor_lag", waiting["reasons"])
        self.assertIn("vary_contract_previous_generation", waiting["reasons"])
        self.assertEqual(self.gw.state.requests["fresh-zh"].status, "waiting")

    def test_final_inspect_shows_unfulfilled_zh_part(self):
        report = self.gw.inspect_uri("/item")
        self.assertEqual(len(report["current_variants"]), 3)
        edit_report = self.gw.inspect_edit("next")
        self.assertFalse(edit_report["fully_fulfilled"])
        self.assertEqual(len(edit_report["unfulfilled_parts"]), 2)
        # 已更新的 detail 变体只能作为“其它变体已刷新”，不能替 zh/en 盖章
        self.assertEqual(len(edit_report["refreshed_other_variants"]), 1)


if __name__ == "__main__":
    unittest.main()
