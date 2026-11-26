"""把事件/检查报告渲染成值班员可读的中文文本。"""

from __future__ import annotations

import json
from typing import Any


def _variant(v: dict[str, Any] | None) -> str:
    if not v:
        return "（无选择头维度）"
    return "{" + ", ".join(f"{k}={val if val is not None else '∅'}" for k, val in sorted(v.items())) + "}"


def _lag(lag: list[dict[str, Any]]) -> str:
    if not lag:
        return "无"
    return "，".join(f"{x['dep']} {x['have']}→需≥{x['need']}" for x in lag)


def render_event(event: dict[str, Any]) -> list[str]:
    t = event.get("type")
    lines: list[str] = []
    if t == "request_accepted":
        lines.append(
            f"  ↳ 受理请求 {event['request_id']} {event['uri']} "
            f"headers={json.dumps(event['headers'], ensure_ascii=False)} "
            f"allow_stale={event['allow_stale']} inm={event['if_none_match']}"
        )
    elif t == "cache_response":
        p = event.get("provenance") or {}
        head = f"  ↳ 响应 {event['request_id']}: HTTP {event['status']} ({event['action']})"
        if event.get("stale"):
            head += "【陈旧读 STALE】"
        lines.append(head)
        if event["status"] == 200:
            body = event.get("body")
            text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            lines.append(f"      正文：{text}")
        if p:
            lines.append(
                "      来源：ticket={tk} rep={rep} 变体={var} etag={etag} "
                "versions={ver} 存储于 at={at}/boot{boot}".format(
                    tk=p.get("origin_ticket"), rep=p.get("rep_id"),
                    var=_variant(p.get("variant")), etag=p.get("etag"),
                    ver=json.dumps(p.get("versions"), ensure_ascii=False),
                    at=p.get("stored_at"), boot=p.get("stored_boot"),
                )
            )
        if event.get("stale"):
            lines.append(f"      落后：{_lag(event.get('lag', []))}；原因：{', '.join(event.get('reasons', []))}")
        lines.append(f"      路径：{event.get('via')}")
    elif t == "waiting":
        lines.append(
            f"  ↳ 等待 {event['request_id']}：{', '.join(event.get('reasons', []))}；"
            f"落后=[{_lag(event.get('lag', []))}]"
        )
        sug = event.get("suggested_action")
        if sug:
            lines.append(f"      建议值班员：{sug} "
                         f"{json.dumps(event.get('suggested_validate'), ensure_ascii=False) if event.get('suggested_validate') else '（不带 etag 全量取）'}")
        if event.get("joined_open_ticket"):
            lines.append(f"      已共享在途重验证 ticket={event['joined_open_ticket']}")
        if event.get("open_ticket_refused"):
            r = event["open_ticket_refused"]
            lines.append(f"      拒绝共享 ticket={r['ticket']}：{r['reason']} [{_lag(r.get('proof_lag', []))}]")
    elif t == "ticket_opened":
        lines.append(
            f"  ↳ 开票 {event['ticket']} for {event['request_id']}：mode={event['mode']} "
            f"etag={event.get('etag')} basis={json.dumps(event.get('basis'), ensure_ascii=False)} "
            f"可信本地正文={event.get('trusted_local_body')}"
        )
        if event.get("coalesced_ids"):
            lines.append(f"      同等条件共享该次重验证：{event['coalesced_ids']}")
        for n in event.get("coalesce_notes", []):
            if n["share"] != "joined":
                lines.append(f"      不合并 {n['request_id']}：{n['share']} [{_lag(n.get('proof_lag', []))}]")
        for w in event.get("warnings", []):
            lines.append(f"      ⚠ {w}")
    elif t == "edit_published":
        lines.append(
            f"  ↳ 编辑 {event['edit']} 发布：floors={json.dumps(event['floors'], ensure_ascii=False)}；"
            f"跟踪表示 {event['tracked_parts']}，未兑现 {event['unfulfilled_parts']}"
        )
        for p in event.get("parts", []):
            flag = "已覆盖" if p["status"] == "fulfilled" else f"未兑现 [{_lag(p['lag'])}]"
            lines.append(f"      · {p['uri']} {_variant(p['variant'])} {p['etag'] if 'etag' in p else p['rep_id']} {flag}")
        if event.get("open_tickets_below_floor"):
            lines.append(f"      低下限在途票（不能给更高要求盖章）：{event['open_tickets_below_floor']}")
    elif t == "origin_applied":
        lines.append(
            f"  ↳ 源站响应 ticket={event['ticket']} status={event['status']} "
            f"处置={event['disposition']}"
        )
        if event.get("variant") is not None:
            lines.append(f"      变体={_variant(event.get('variant'))} etag={event.get('etag')} "
                         f"versions={json.dumps(event.get('versions') or event.get('proof'), ensure_ascii=False)}")
        if event.get("vary_contract_change"):
            c = event["vary_contract_change"]
            if c.get("selector_expanded"):
                lines.append(
                    f"      Vary 选择头扩展 {c.get('from')} → {c.get('to')}，新观察到 {c.get('newly_observed')}；"
                    f"已知选择头并集={c.get('known_selector_headers')}，旧变体不得随意映射"
                )
            else:
                lines.append(
                    f"      Vary 声明变化 {c.get('from')} → {c.get('to')}；"
                    f"已知选择头并集仍为 {c.get('known_selector_headers')}，旧维度映射限制不变"
                )
        if event.get("fulfilled_edit_parts"):
            lines.append(f"      ✔ 兑现编辑部分：{event['fulfilled_edit_parts']}")
        if event.get("proof_lag"):
            lines.append(f"      304 证明未越边界：[{_lag(event['proof_lag'])}]")
        if event.get("invariant"):
            lines.append(f"      约束：{event['invariant']}")
        for s in event.get("served", []):
            lines.append(
                f"      → 已交付 {s['request_id']}: HTTP {s['status']} ({s['action']})"
                f"{'【陈旧】' if s.get('stale') else ''} via {s['via']}"
            )
        for w in event.get("still_waiting", []):
            lines.append(f"      … 仍等待 {w['request_id']}：{w.get('reason', w.get('lag', ''))} → {w.get('suggested_action')}")
    elif t == "restarted":
        lines.append(
            f"  ↳ 网关重启完成 boot={event['boot']}：从 {event['state_file']} 恢复 "
            f"{event['representations']} 个当前变体 / {event['history']} 条历史 / "
            f"{event['pending_requests']} 个等待请求 / {event['open_tickets']} 张在途票"
        )
    elif t == "request_failed":
        lines.append(f"  ↳ 请求 {event['request_id']} 显式失败：{event['reason']}")
    elif t == "inspect_report":
        lines.extend(render_report(event["report_kind"], event["report"]))
    elif t in ("warning",):
        lines.append(f"  ⚠ {event.get('reason')} {event}")
    else:
        lines.append(f"  · {t}: {json.dumps(event, ensure_ascii=False)}")
    return lines


def render_envelope_text(env: dict[str, Any]) -> str:
    head = f"[at={env['at']}] ▶ {env['kind']} {json.dumps(env.get('record', {}), ensure_ascii=False)}"
    body = "\n".join(line for ev in env.get("events", []) for line in render_event(ev))
    return head + ("\n" + body if body else "")


def render_report(kind: str, r: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if kind == "uri_report":
        if not r.get("known"):
            return [f"检查 uri {r['uri']}：网关尚无记录", f"  等待中：{[p['id'] for p in r.get('pending_requests', [])]}"]
        lines.append(
            f"检查 uri {r['uri']}（clock={r['clock']} boot={r['boot']}，"
            f"最新 vary 声明={r['contract_vary']} 第{r['contract_generation']}代，"
            f"已知选择头并集={r.get('known_selector_headers')}）"
        )
        for v in r["current_variants"]:
            mark = "新鲜且越边界" if v["time_fresh"] and v["boundary_current"] else "不可作新鲜应答"
            lines.append(
                f"  · 当前 rep={v['rep_id']} 变体={_variant(v['variant'])} vary={v['vary']} "
                f"etag={v['etag']} versions={json.dumps(v['versions'], ensure_ascii=False)}"
            )
            lines.append(
                f"      正文=“{v['body']}” 来源 ticket={v['origin_ticket']} "
                f"存于 at={v['stored_at']}/boot{v['stored_boot']} ttl={v['ttl']} "
                f"time_fresh={v['time_fresh']} 边界落后=[{_lag(v['floor_lag'])}] → {mark}"
            )
        for h in r["history"]:
            lines.append(
                f"  · 历史 rep={h['rep_id']} 变体={_variant(h['variant'])} etag={h['etag']} "
                f"versions={json.dumps(h['versions'], ensure_ascii=False)} "
                f"原因={h['reason']} 接替={h['replaced_by']} 确认次数={len(h['confirmations'])}"
            )
        if r["pending_requests"]:
            for p in r["pending_requests"]:
                lines.append(
                    f"  ⏳ 等待请求 {p['id']} headers={json.dumps(p['headers'], ensure_ascii=False)} "
                    f"joined={p['joined_ticket']} 落后=[{_lag(p['lag'])}] 建议={p['suggested_action']}"
                )
        else:
            lines.append("  无等待中的请求")
    elif kind == "edit_report":
        if not r.get("known"):
            return [f"检查 edit {r['edit']}：无此编辑"]
        state = "全部兑现 ✔" if r["fully_fulfilled"] else f"未兑现部分 {r['unfulfilled_parts']}"
        lines.append(f"检查 edit {r['edit']} at={r['at']} floors={json.dumps(r['floors'], ensure_ascii=False)} → {state}")
        for p in r["parts"]:
            lines.append(
                f"  · {p['part']} {p['uri']} {_variant(p['variant'])} 状态={p['status']} "
                f"初始 versions={json.dumps(p['initial_versions'], ensure_ascii=False)} "
                f"发布时落后=[{_lag(p['lag_at_publish'])}]"
            )
            if p["status"] == "fulfilled":
                lines.append(
                    f"      ✔ 由 ticket={p['fulfilled_by_ticket']} rep={p['fulfilled_by_rep']} "
                    f"via={p['via']} proof={json.dumps(p['proof_versions'], ensure_ascii=False)} at={p['fulfilled_at']} 兑现"
                )
            cur = p.get("current_representation")
            if cur:
                lines.append(f"      当前 lineage rep={cur['rep_id']} etag={cur['etag']} versions={json.dumps(cur['versions'], ensure_ascii=False)}")
        for o in r.get("refreshed_other_variants", []):
            lines.append(f"  ◇ 其它已越界变体 {o['uri']} {_variant(o['variant'])} versions={json.dumps(o['versions'], ensure_ascii=False)}：{o['note']}")
    elif kind == "request_report":
        if not r.get("known"):
            return [f"检查请求 {r['id']}：无记录"]
        lines.append(f"检查请求 {r['id']}：status={r['status']} disposition={r.get('disposition')} ticket={r.get('ticket')}")
        if r.get("response"):
            resp = r["response"]
            lines.append(f"  最终响应 HTTP {resp.get('status')} stale={resp.get('stale')} via={resp.get('via')}")
            if resp.get("body") is not None:
                lines.append(f"  正文：{resp['body']}")
            if resp.get("provenance"):
                p = resp["provenance"]
                lines.append(f"  来源：{p['origin_ticket']} / {p['rep_id']} / {_variant(p['variant'])} / versions={p['versions']}")
        td = r.get("ticket_detail")
        if td:
            lines.append(f"  ticket：{td['ticket']} state={td['state']} mode={td['mode']} disposition={td.get('disposition')}")
            if td.get("warnings"):
                lines.append(f"  warnings={td['warnings']}")
    else:
        lines.append("网关总览：")
        lines.append(f"  clock={r['clock']} boot={r['boot']} global_floors={json.dumps(r['global_floors'], ensure_ascii=False)}")
        for uri, u in r.get("uris", {}).items():
            lines.append(f"  · {uri}: {u['current_variants']} 当前变体, {u['history_entries']} 历史, vary={u['contract_vary']} gen{u['contract_generation']}")
        for e in r.get("edits", []):
            lines.append(f"  · edit {e['name']} floors={e['floors']} fulfilled={e['fully_fulfilled']} 未兑现={e['unfulfilled_parts']}")
        lines.append(f"  等待请求：{[w['id'] for w in r.get('waiting_requests', [])]}")
        lines.append(f"  在途票：{r.get('open_tickets', [])}")
        lines.append(f"  统计：{json.dumps(r.get('stats', {}), ensure_ascii=False)}")
    return lines
