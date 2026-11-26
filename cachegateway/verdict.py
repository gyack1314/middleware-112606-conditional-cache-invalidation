"""生成一个场景的最终“结论”JSON：每个请求拿到什么、每次编辑哪部分兑现。"""

from __future__ import annotations

from typing import Any

from .core import Gateway


def build_verdict(gw: Gateway, *, scenario: str | None = None) -> dict[str, Any]:
    requests: dict[str, Any] = {}
    for rid in gw.state.request_order:
        req = gw.state.requests[rid]
        item: dict[str, Any] = {
            "uri": req.uri,
            "headers": req.headers,
            "allow_stale": req.allow_stale,
            "if_none_match": req.if_none_match,
            "status": req.status,
            "joined_ticket": req.ticket,
        }
        if req.response:
            resp = req.response
            prov = resp.get("provenance") or {}
            item.update({
                "http_status": resp.get("status"),
                "action": resp.get("action"),
                "stale": resp.get("stale"),
                "lag": resp.get("lag"),
                "reasons": resp.get("reasons"),
                "via": resp.get("via"),
                "body": resp.get("body"),
                "provenance": {
                    "rep_id": prov.get("rep_id"),
                    "variant": prov.get("variant"),
                    "etag": prov.get("etag"),
                    "versions": prov.get("versions"),
                    "origin_ticket": prov.get("origin_ticket"),
                    "stored_at": prov.get("stored_at"),
                    "stored_boot": prov.get("stored_boot"),
                } if prov else None,
            })
        else:
            if req.status == "waiting":
                pending = gw._pending_brief(req)  # noqa: SLF001
                if pending:
                    item["lag"] = pending["lag"]
                    item["suggested_action"] = pending["suggested_action"]
                    item["suggested_validate"] = pending["suggested_validate"]
            elif req.status == "failed":
                item["failure_reason"] = req.notes[-1] if req.notes else "failed"
        requests[rid] = item

    edits: dict[str, Any] = {}
    for name in gw.state.edit_order:
        report = gw.inspect_edit(name)
        edits[name] = {
            "floors": report["floors"],
            "fully_fulfilled": report["fully_fulfilled"],
            "unfulfilled_parts": report["unfulfilled_parts"],
            "parts": [
                {
                    "part": p["part"],
                    "uri": p["uri"],
                    "variant": p["variant"],
                    "status": p["status"],
                    "via": p["via"],
                    "fulfilled_by_ticket": p["fulfilled_by_ticket"],
                    "proof_versions": p["proof_versions"],
                }
                for p in report["parts"]
            ],
            "refreshed_other_variants": report["refreshed_other_variants"],
        }

    uris: dict[str, Any] = {}
    for uri in sorted(gw.state.uris):
        report = gw.inspect_uri(uri)
        uris[uri] = {
            "known_selector_headers": report["known_selector_headers"],
            "contract_generation": report["contract_generation"],
            "current_variants": [
                {
                    "rep_id": v["rep_id"],
                    "variant": v["variant"],
                    "etag": v["etag"],
                    "body": v["body"],
                    "versions": v["versions"],
                    "time_fresh": v["time_fresh"],
                    "boundary_current": v["boundary_current"],
                    "floor_lag": v["floor_lag"],
                    "origin_ticket": v["origin_ticket"],
                    "stored_boot": v["stored_boot"],
                }
                for v in report["current_variants"]
            ],
            "history_count": len(report["history"]),
            "pending_request_ids": [p["id"] for p in report["pending_requests"]],
        }

    tickets: dict[str, Any] = {}
    for tid in gw.state.ticket_order:
        t = gw.state.tickets[tid]
        tickets[tid] = {
            "request_id": t.request_id,
            "mode": t.mode,
            "etag": t.etag,
            "basis": t.basis,
            "target_rep_id": t.target_rep_id,
            "trusted_local_body": t.trusted_body,
            "state": t.state,
            "disposition": t.disposition,
            "waiter_ids": t.waiter_ids,
            "coalesced_ids": t.coalesced_ids,
            "warnings": t.warnings,
        }

    return {
        "scenario": scenario,
        "clock": gw.state.clock,
        "boot": gw.state.boot,
        "global_floors": gw.state.global_floors,
        "requests": requests,
        "edits": edits,
        "uris": uris,
        "tickets": tickets,
        "stats": gw.state.stats,
        "lifecycle": gw.state.lifecycle,
    }
