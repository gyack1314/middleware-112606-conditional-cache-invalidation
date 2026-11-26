"""缓存网关核心：请求判定、条件验证绑定、成组编辑边界、分批源站结果。

设计不变量（与任务说明逐条对应）：

1. 变体由 uri + 源响应声明的 vary 头取值唯一确定；弱 etag 可跨变体复用，
   因此 etag  alone 绝不能作为缓存键。
2. 只有 shared=true 的 200 正文进入当前共享缓存。
3. 304 只能作用于 validate 时按 etag+basis+变体精确绑定的那份表示；
   304 不携带正文，没有可信本地正文时不能据此向要正文的客户交付数据。
4. 编辑 floors 形成版本边界：低 basis 的重验证不能给更高要求的等待者盖章；
   未覆盖边界的表示只能以显式 stale 标记供 allow_stale 调用方读旧。
5. 被新 200 替换的旧表示进入 history 供诊断，任何迟到 304 不得使其回流。
"""

from __future__ import annotations

from typing import Any, Optional

from .model import (
    EditBarrier,
    EditPart,
    GatewayState,
    Representation,
    RequestRecord,
    Ticket,
    lag_against,
    norm_headers,
    norm_vary,
    select_from_headers,
    variant_token,
)
from .store import StateStore

# ---------------------------------------------------------------------------
# 纯函数辅助
# ---------------------------------------------------------------------------


def _header_context_equivalent(headers_a: dict[str, str], headers_b: dict[str, str]) -> bool:
    """保守的同等条件判定：规范化头映射完全一致才允许共享同一次重验证。"""
    return headers_a == headers_b


def _request_variant_token(
    headers: dict[str, str], vary: list[str]
) -> tuple[tuple[str, Optional[str]], ...]:
    return variant_token(select_from_headers(headers, vary))


def match_representation(
    state: GatewayState, uri: str, headers: dict[str, str]
) -> tuple[Optional[Representation], dict[str, Any]]:
    """在 uri 的当前共享表示中寻找变体匹配。

    返回 (rep, guard)。guard 说明 vary 契约变化带来的限制：
    hard_block=True 时不得把该旧变体映射给当前请求做新鲜服务/条件验证。
    """
    us = state.uris.get(uri)
    if us is None:
        return None, {}
    candidates: list[tuple[int, Representation]] = []
    for rep in us.current_reps():
        ok = all(headers.get(name) == value for name, value in rep.select.items())
        if not ok:
            continue
        score = len(rep.vary) * 10
        if rep.contract_gen >= us.contract_gen:
            score += 5
        score += min(rep.stored_at, 9) / 10.0
        candidates.append((score, rep))
    if not candidates:
        return None, {}
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    rep = candidates[0][1]

    new_dims = set(us.known_selector_headers or us.contract_vary) - set(rep.vary)
    carried_new_dims = sorted(d for d in new_dims if headers.get(d) is not None)
    guard: dict[str, Any] = {
        "contract_generation": us.contract_gen,
        "rep_generation": rep.contract_gen,
        "known_selector_headers": list(us.known_selector_headers or us.contract_vary),
        "unrecorded_dimensions": sorted(new_dims),
        "request_carries_new_dimensions": carried_new_dims,
        "hard_block": bool(carried_new_dims),
        "previous_generation": bool(new_dims),
    }
    return rep, guard


def _lineage_known_deps(state: GatewayState, rep: Representation) -> set[str]:
    us = state.uris.get(rep.uri)
    deps: set[str] = set(rep.versions)
    if us:
        for old in us.reps + us.history:
            if old.lineage_id == rep.lineage_id:
                deps.update(old.versions)
    return deps


def _lag_for_rep(state: GatewayState, rep: Representation) -> list[dict[str, Any]]:
    deps = _lineage_known_deps(state, rep)
    return lag_against(rep.versions, state.global_floors, required_deps=deps)


# ---------------------------------------------------------------------------
# 网关
# ---------------------------------------------------------------------------


class Gateway:
    def __init__(self, state: Optional[GatewayState] = None, store: Optional[StateStore] = None):
        self.state = state or GatewayState()
        self.store = store

    # ---- 持久化 / 重启 ----------------------------------------------------

    def persist(self) -> None:
        if self.store is not None:
            self.store.save(self.state)

    @classmethod
    def fresh(cls, store: Optional[StateStore] = None) -> "Gateway":
        gw = cls(state=GatewayState(), store=store)
        gw.state.lifecycle.append({"boot": gw.state.boot, "at": 0, "event": "fresh_start"})
        gw.persist()
        return gw

    @classmethod
    def load(cls, store: StateStore) -> "Gateway":
        state = store.load()
        if state is None:
            return cls.fresh(store)
        return cls(state=state, store=store)

    def perform_restart(self, at: int) -> tuple["Gateway", dict[str, Any]]:
        """落盘 -> 丢弃内存 -> 从同一 state 文件恢复，boot 递增。"""
        self.state.clock = at
        self.persist()
        assert self.store is not None, "重启演练需要 StateStore"
        reloaded = Gateway.load(self.store)
        reloaded.state.boot = self.state.boot + 1
        reloaded.state.clock = at
        info = {
            "boot": reloaded.state.boot,
            "at": at,
            "state_file": str(self.store.path),
            "uris": len(reloaded.state.uris),
            "representations": sum(
                len(u.current_reps()) for u in reloaded.state.uris.values()
            ),
            "history": sum(len(u.history) for u in reloaded.state.uris.values()),
            "pending_requests": sum(
                1 for r in reloaded.state.requests.values() if r.status == "waiting"
            ),
            "open_tickets": sum(
                1 for t in reloaded.state.tickets.values() if t.state == "open"
            ),
            "edits": list(reloaded.state.edit_order),
        }
        reloaded.state.lifecycle.append({"boot": reloaded.state.boot, "at": at, "event": "restart"})
        reloaded.persist()
        return reloaded, {"type": "restarted", **info}

    # ---- 主分发 -----------------------------------------------------------

    def handle(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        kind = row["kind"]
        rec = row.get("record") or {}
        at = int(row["at"])
        self.state.clock = max(self.state.clock, at)
        handler = {
            "request": self.on_request,
            "validate": self.on_validate,
            "origin": self.on_origin,
            "edit": self.on_edit,
            "inspect": self.on_inspect,
        }.get(kind)
        if handler is None:
            return [{"type": "unknown_message", "kind": kind}]
        events = handler(at, rec)
        for event in events:
            event.setdefault("at", at)
            event.setdefault("input_kind", kind)
        self.persist()
        return events

    # ---- 响应构造 ---------------------------------------------------------

    def _provenance(self, rep: Representation) -> dict[str, Any]:
        return {
            "rep_id": rep.rep_id,
            "lineage_id": rep.lineage_id,
            "variant": dict(rep.select),
            "vary": list(rep.vary),
            "etag": rep.etag,
            "versions": dict(rep.versions),
            "origin_ticket": rep.ticket,
            "stored_at": rep.stored_at,
            "stored_boot": rep.stored_boot,
            "expires_at": rep.expires_at(),
            "last_confirmed_at": rep.last_confirmed_at,
            "shared": rep.shared,
        }

    def _client_response(
        self,
        req: RequestRecord,
        rep: Optional[Representation],
        *,
        stale: bool,
        reasons: list[str],
        lag: list[dict[str, Any]],
        via: str,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        inm_match = bool(
            rep is not None and req.if_none_match is not None and req.if_none_match == rep.etag
        )
        # 新鲜且客户验证标记匹配 -> 只确认未变（304，无正文）。
        # 陈旧读一律显式带回可信历史正文与落后说明，方便值班员核对。
        not_modified = inm_match and not stale
        event: dict[str, Any] = {
            "type": "cache_response",
            "request_id": req.id,
            "uri": req.uri,
            "status": 304 if not_modified else 200,
            "action": "not_modified" if not_modified else "body",
            "stale": stale,
            "reasons": reasons,
            "lag": lag,
            "via": via,
            "client_validator": req.if_none_match,
            "client_validator_matches": inm_match,
        }
        if rep is not None:
            event["provenance"] = self._provenance(rep)
            if not not_modified:
                event["body"] = rep.body
            else:
                event["body"] = None
                event["cached_body_available"] = True
        if extra:
            event.update(extra)
        return event

    # ---- request ----------------------------------------------------------

    def on_request(self, at: int, rec: dict[str, Any]) -> list[dict[str, Any]]:
        rid = rec["id"]
        uri = rec["uri"]
        headers = norm_headers(rec.get("headers"))
        inm = rec.get("if_none_match")
        allow_stale = bool(rec.get("allow_stale", False))

        if rid in self.state.requests:
            # 同 id 重放：幂等返回已有结论摘要，不重复计数。
            old = self.state.requests[rid]
            return [{"type": "duplicate_request_id", "request_id": rid,
                     "existing_status": old.status}]

        req = RequestRecord(
            id=rid,
            at=at,
            uri=uri,
            headers=headers,
            if_none_match=inm,
            allow_stale=allow_stale,
            required_floors=dict(self.state.global_floors),
        )
        self.state.requests[rid] = req
        self.state.request_order.append(rid)
        self.state.stat("requests")

        events: list[dict[str, Any]] = [
            {
                "type": "request_accepted",
                "request_id": rid,
                "uri": uri,
                "headers": headers,
                "if_none_match": inm,
                "allow_stale": allow_stale,
                "required_floors": dict(self.state.global_floors),
            }
        ]

        rep, guard = match_representation(self.state, uri, headers)
        lag = _lag_for_rep(self.state, rep) if rep else []
        reasons: list[str] = []
        if rep is not None:
            if not rep.is_time_fresh(at):
                reasons.append("ttl_expired")
            if lag:
                reasons.append("edit_floor_lag")
            if guard.get("hard_block"):
                reasons.append("vary_selector_dimension_not_recorded_for_variant")
            elif guard.get("previous_generation"):
                reasons.append("vary_contract_previous_generation")

        fresh_ok = (
            rep is not None
            and rep.status == "current"
            and rep.shared
            and rep.is_time_fresh(at)
            and not lag
            and not guard.get("hard_block")
        )

        if fresh_ok:
            resp = self._client_response(
                req, rep, stale=False, reasons=[], lag=[], via="shared_fresh_hit"
            )
            req.status = "completed"
            req.disposition = resp["action"]
            req.response = resp
            self.state.stat("fresh_hits")
            self.state.stat("origin_queries_saved")
            if resp["status"] == 304:
                self.state.stat("client_304_immediate")
            else:
                self.state.stat("body_hits")
            events.append(resp)
            return events

        # 有可信正文但不新鲜
        if rep is not None and rep.shared:
            if allow_stale:
                resp = self._client_response(
                    req, rep, stale=True, reasons=reasons or ["stale"], lag=lag,
                    via="stale_allowed_by_caller",
                )
                req.status = "completed"
                req.disposition = "served_stale"
                req.response = resp
                self.state.stat("stale_served")
                self.state.stat("origin_queries_saved_stale")
                events.append(resp)
                return events

            # strict：等待新结果
            req.status = "waiting"
            req.waiting_since = at
            suggestion = self._suggest_validation(rep, lag, guard)
            wait_event: dict[str, Any] = {
                "type": "waiting",
                "request_id": rid,
                "uri": uri,
                "variant": dict(rep.select),
                "current_rep_id": rep.rep_id,
                "current_etag": rep.etag,
                "current_versions": dict(rep.versions),
                "lag": lag,
                "reasons": reasons or ["not_fresh"],
                "allow_stale": False,
                "suggested_action": suggestion["action"],
                "suggested_validate": suggestion["validate"],
            }
            events.append(wait_event)
            self._attach_to_open_ticket(req, wait_event, events)
            return events

        # 没有可服务的当前共享表示（冷缓存 / shared=false / 被 vary 硬阻挡且无候选）
        req.status = "waiting"
        req.waiting_since = at
        if guard.get("hard_block"):
            action = "clean_fetch_new_variant"
        else:
            action = "clean_fetch"
        wait_event = {
            "type": "waiting",
            "request_id": rid,
            "uri": uri,
            "variant": None,
            "lag": lag,
            "reasons": reasons or ["no_shared_representation"],
            "allow_stale": allow_stale,
            "suggested_action": action,
            "suggested_validate": None,
        }
        events.append(wait_event)
        self._attach_to_open_ticket(req, wait_event, events)
        return events

    def _suggest_validation(
        self,
        rep: Representation,
        lag: list[dict[str, Any]],
        guard: dict[str, Any],
    ) -> dict[str, Any]:
        # 跨编辑下限 / vary 新选择维度：旧 etag 的 304 无法证明越过边界，
        # 建议不带验证标记做干净全量取。
        if lag or guard.get("hard_block"):
            return {"action": "clean_fetch", "validate": None}
        # 仅 TTL 过期：可以带精确 etag+basis 条件重验证。
        return {
            "action": "conditional_revalidate",
            "validate": {"etag": rep.etag, "basis": dict(rep.versions)},
        }

    def _attach_to_open_ticket(
        self,
        req: RequestRecord,
        wait_event: dict[str, Any],
        events: list[dict[str, Any]],
    ) -> None:
        """请求到达时若已有同等条件的开放 ticket，尝试共享该次重验证。"""
        for tid in self.state.ticket_order:
            ticket = self.state.tickets[tid]
            if ticket.state != "open" or ticket.uri != req.uri:
                continue
            owner = self.state.requests.get(ticket.request_id)
            if owner is None or not _header_context_equivalent(owner.headers, req.headers):
                continue
            share = self._ticket_can_cover_current_floor(ticket)
            if share["can_cover"]:
                if req.id not in ticket.waiter_ids:
                    ticket.waiter_ids.append(req.id)
                if req.id not in ticket.coalesced_ids and req.id != ticket.request_id:
                    ticket.coalesced_ids.append(req.id)
                req.ticket = ticket.ticket
                wait_event["joined_open_ticket"] = ticket.ticket
                wait_event["sharing"] = "joined"
                self.state.stat("coalesced_requests")
                return
            wait_event["open_ticket_refused"] = {
                "ticket": ticket.ticket,
                "reason": "revalidation_basis_below_required_floor",
                "proof_lag": share["lag"],
            }
            wait_event["sharing"] = "refused_floor_too_low"
            return

    def _ticket_can_cover_current_floor(self, ticket: Ticket) -> dict[str, Any]:
        if ticket.mode == "full":
            return {"can_cover": True, "lag": []}
        proof = ticket.basis or {}
        target = self.state.uris[ticket.uri].find_rep_id(ticket.target_rep_id) \
            if ticket.target_rep_id and ticket.uri in self.state.uris else None
        deps = _lineage_known_deps(self.state, target) if target else set(proof)
        lag = lag_against(proof, self.state.global_floors, required_deps=deps)
        return {"can_cover": not lag, "lag": lag}

    # ---- validate ---------------------------------------------------------

    def on_validate(self, at: int, rec: dict[str, Any]) -> list[dict[str, Any]]:
        rid = rec["id"]
        tid = rec["ticket"]
        etag = rec.get("etag")
        basis = rec.get("basis")
        if basis is not None:
            basis = {str(k): int(v) for k, v in dict(basis).items()}

        if tid in self.state.tickets:
            return [{"type": "duplicate_validate_ticket", "ticket": tid}]

        req = self.state.requests.get(rid)
        warnings: list[str] = []
        if req is None:
            headers = norm_headers(rec.get("headers"))
            uri = rec.get("uri")
            if uri is None:
                # 状态中没有该请求且消息未给 uri：不能崩溃，登记为不可处理票
                self.state.stat("orphan_validate")
                return [{
                    "type": "warning",
                    "reason": "validate_for_unknown_request_without_uri",
                    "request_id": rid,
                    "ticket": tid,
                }]
            warnings.append("validate 引用了未知 request id；仅登记 ticket，无法交付调用方")
        else:
            headers = dict(req.headers)
            uri = req.uri
            if req.status == "waiting":
                # 若此前作为合并等待者挂在另一张在途票上，以本次显式 validate 为准，
                # 从旧票摘除，避免同一请求被两张票重复交付。
                old_tid = req.ticket
                if old_tid and old_tid != tid and old_tid in self.state.tickets:
                    old_ticket = self.state.tickets[old_tid]
                    if old_ticket.state == "open":
                        old_ticket.waiter_ids = [
                            x for x in old_ticket.waiter_ids if x != rid
                        ]
                        old_ticket.coalesced_ids = [
                            x for x in old_ticket.coalesced_ids if x != rid
                        ]
                req.ticket = tid

        target_rep: Optional[Representation] = None
        trusted_body = False
        mode = "conditional" if etag is not None else "full"

        if etag is not None:
            target_rep = self._find_referenced_rep(uri, headers, etag, basis, warnings)
            if target_rep is None:
                warnings.append(
                    "条件验证标记不引用任何可信本地表示；若源站回 304，"
                    "只能转达确认，不能据此构造正文"
                )
            else:
                if basis is not None and dict(target_rep.versions) != basis:
                    warnings.append(
                        "validate.basis 与本地被引用表示的 versions 不一致；"
                        "304 只能作用于 etag+变体精确绑定的表示"
                    )
                in_history = target_rep.status != "current"
                trusted_body = (
                    not in_history and target_rep.shared and target_rep.body is not None
                )
                if in_history:
                    warnings.append("被引用表示已在 history（被新结果替换），不得回流当前缓存")
                elif not target_rep.shared:
                    warnings.append("被引用表示不允许共享，不是可信共享正文来源")

        ticket = Ticket(
            ticket=tid,
            request_id=rid,
            at=at,
            uri=uri,
            headers=headers,
            mode=mode,
            etag=etag,
            basis=basis,
            target_rep_id=target_rep.rep_id if target_rep else None,
            trusted_body=trusted_body,
            waiter_ids=[rid] if req is not None else [],
            warnings=warnings,
        )
        self.state.tickets[tid] = ticket
        self.state.ticket_order.append(tid)
        self.state.stat("validates")

        # 合并同等条件的等待者；低下限条件票不合并高要求请求。
        coalesce_notes = self._coalesce_waiters(ticket)

        event: dict[str, Any] = {
            "type": "ticket_opened",
            "ticket": tid,
            "request_id": rid,
            "uri": uri,
            "mode": mode,
            "etag": etag,
            "basis": basis,
            "target_rep_id": ticket.target_rep_id,
            "trusted_local_body": trusted_body,
            "waiter_ids": list(ticket.waiter_ids),
            "coalesced_ids": list(ticket.coalesced_ids),
            "coalesce_notes": coalesce_notes,
            "warnings": warnings,
        }
        if target_rep is not None:
            event["target_variant"] = dict(target_rep.select)
            event["target_versions"] = dict(target_rep.versions)
        return [event]

    def _find_referenced_rep(
        self,
        uri: str,
        headers: dict[str, str],
        etag: str,
        basis: Optional[dict[str, int]],
        warnings: list[str],
    ) -> Optional[Representation]:
        us = self.state.uris.get(uri)
        if us is None:
            return None
        all_reps = list(us.reps) + list(us.history)

        def variant_ok(rep: Representation) -> bool:
            return all(headers.get(name) == value for name, value in rep.select.items())

        # 1) etag + 变体 + basis 全等：唯一精确引用。
        exact = [
            r for r in all_reps
            if r.etag == etag and variant_ok(r)
            and (basis is None or dict(r.versions) == basis)
        ]
        if exact:
            current = [r for r in exact if r.status == "current"]
            return (current or exact)[0]

        # 2) etag + 变体匹配（basis 不一致也要绑定到“实际引用的那份表示”）。
        loose = [r for r in all_reps if r.etag == etag and variant_ok(r)]
        if loose:
            chosen = loose[0]
            warnings.append("按 etag+变体绑定到表示，但 basis 与本地 versions 不同")
            return chosen

        # 3) etag 命中但变体不同：弱 etag 跨变体复用的经典陷阱，禁止跨变体绑定。
        other_variant = [r for r in all_reps if r.etag == etag]
        if other_variant:
            warnings.append(
                "etag 仅命中其它变体；同一验证标记不代表两个表示可互换，拒绝绑定"
            )
        return None

    def _coalesce_waiters(self, ticket: Ticket) -> list[dict[str, Any]]:
        notes: list[dict[str, Any]] = []
        owner = self.state.requests.get(ticket.request_id)
        if owner is None:
            return notes
        share = self._ticket_can_cover_current_floor(ticket)
        for other_id in self.state.request_order:
            if other_id == owner.id or other_id in ticket.waiter_ids:
                continue
            other = self.state.requests[other_id]
            if other.status != "waiting" or other.uri != ticket.uri:
                continue
            if not _header_context_equivalent(other.headers, owner.headers):
                continue
            if ticket.mode == "full" or share["can_cover"]:
                ticket.waiter_ids.append(other_id)
                ticket.coalesced_ids.append(other_id)
                other.ticket = ticket.ticket
                self.state.stat("coalesced_requests")
                notes.append({"request_id": other_id, "share": "joined"})
            else:
                notes.append({
                    "request_id": other_id,
                    "share": "refused_floor_too_low",
                    "proof_lag": share["lag"],
                })
        return notes

    # ---- edit -------------------------------------------------------------

    def on_edit(self, at: int, rec: dict[str, Any]) -> list[dict[str, Any]]:
        name = rec["edit"]
        floors = {str(k): int(v) for k, v in dict(rec["floors"]).items()}
        if name in self.state.edits:
            return [{"type": "duplicate_edit", "edit": name}]

        barrier = EditBarrier(name=name, at=at, floors=floors)
        self.state.edits[name] = barrier
        self.state.edit_order.append(name)
        for dep, floor in floors.items():
            self.state.global_floors[dep] = max(
                int(self.state.global_floors.get(dep, 0)), floor
            )

        affected_summary: list[dict[str, Any]] = []
        for uri, us in self.state.uris.items():
            for rep in us.current_reps():
                declared_floor_deps = set(rep.versions) & set(floors)
                if not declared_floor_deps:
                    continue  # 不依赖本次成组变更中的任何条目
                lag = lag_against(rep.versions, floors,
                                  required_deps=_lineage_known_deps(self.state, rep))
                part_key = f"{name}:{rep.lineage_id}"
                part = EditPart(
                    key=part_key,
                    lineage_id=rep.lineage_id,
                    uri=uri,
                    variant=dict(rep.select),
                    initial_rep_id=rep.rep_id,
                    initial_versions=dict(rep.versions),
                    lag=lag,
                    status="unfulfilled" if lag else "fulfilled",
                    fulfilled_at=at if not lag else None,
                    via="already_covered" if not lag else None,
                )
                barrier.parts[part_key] = part
                affected_summary.append({
                    "part": part_key,
                    "uri": uri,
                    "variant": dict(rep.select),
                    "rep_id": rep.rep_id,
                    "versions": dict(rep.versions),
                    "lag": lag,
                    "status": part.status,
                })

        # 给在途条件票打上“basis 低于新边界”的标记。
        superseded_tickets: list[str] = []
        for tid in self.state.ticket_order:
            t = self.state.tickets[tid]
            if t.state != "open" or t.mode != "conditional":
                continue
            check = self._ticket_can_cover_current_floor(t)
            if not check["can_cover"]:
                note = f"edit {name} 发布 floors={floors}；该低 basis 重验证不能给更高要求盖章"
                if note not in t.warnings:
                    t.warnings.append(note)
                superseded_tickets.append(tid)

        unfulfilled = [p for p in barrier.parts.values() if p.status == "unfulfilled"]
        event = {
            "type": "edit_published",
            "edit": name,
            "floors": floors,
            "global_floors": dict(self.state.global_floors),
            "tracked_parts": len(barrier.parts),
            "unfulfilled_parts": len(unfulfilled),
            "parts": affected_summary,
            "open_tickets_below_floor": superseded_tickets,
        }
        return [event]

    # ---- origin -----------------------------------------------------------

    def on_origin(self, at: int, rec: dict[str, Any]) -> list[dict[str, Any]]:
        tid = rec["ticket"]
        ticket = self.state.tickets.get(tid)
        if ticket is None:
            self.state.stat("origin_orphan")
            return [{"type": "warning", "reason": "origin_for_unknown_ticket", "ticket": tid,
                     "status": rec.get("status")}]
        if ticket.state == "closed":
            return [{"type": "origin_duplicate_ignored", "ticket": tid,
                     "recorded_disposition": ticket.disposition}]

        status = int(rec["status"])
        if status == 200:
            return self._origin_200(at, ticket, rec)
        if status == 304:
            return self._origin_304(at, ticket, rec)
        return [{"type": "warning", "reason": "unsupported_origin_status",
                 "ticket": tid, "status": status}]

    def _close_ticket(self, ticket: Ticket, at: int, disposition: str, rec: dict) -> None:
        ticket.state = "closed"
        ticket.closed_at = at
        ticket.disposition = disposition
        ticket.origin = rec

    def _origin_200(self, at: int, ticket: Ticket, rec: dict[str, Any]) -> list[dict[str, Any]]:
        etag = rec["etag"]
        body = rec.get("body")
        vary = norm_vary(rec.get("vary"))
        versions = {str(k): int(v) for k, v in dict(rec.get("versions", {})).items()}
        ttl = rec.get("ttl")
        ttl_int = None if ttl is None else int(ttl)
        shared = bool(rec.get("shared", False))

        uri = ticket.uri
        us = self.state.uri_state(uri)
        select = select_from_headers(ticket.headers, vary)
        vtoken = variant_token(select)

        vary_change: Optional[dict[str, Any]] = None
        previous_known = set(us.known_selector_headers)
        if us.contract_gen == 0:
            us.contract_vary = vary
            us.contract_gen = 1
        elif set(vary) != set(us.contract_vary):
            old = list(us.contract_vary)
            us.contract_gen += 1
            us.contract_vary = vary
            vary_change = {"from": old, "to": list(vary), "generation": us.contract_gen}
        else:
            us.contract_vary = vary
        merged_known = sorted(previous_known | set(vary))
        newly_observed = sorted(set(vary) - previous_known)
        us.known_selector_headers = merged_known
        if vary_change is not None:
            vary_change["newly_observed"] = newly_observed
            vary_change["known_selector_headers"] = merged_known
            vary_change["selector_expanded"] = bool(newly_observed)
        elif newly_observed and us.contract_gen > 1:
            vary_change = {"new_selector_headers": newly_observed,
                           "known_selector_headers": merged_known,
                           "selector_expanded": True,
                           "generation": us.contract_gen}

        # 同变体 lineage 继承；旧表示退入 history，不得被迟到响应回流。
        lineage_id = self.state.mint("lin")
        replaced_id: Optional[str] = None
        for old in list(us.reps):
            if old.variant == vtoken and old.status == "current":
                lineage_id = old.lineage_id
                replaced_id = old.rep_id
                old.status = "history"
                old.history_reason = "replaced_by_new_result"
                old.replaced_by = None  # 新 rep id 在下面补
                us.reps.remove(old)
                us.history.append(old)
                break

        rep = Representation(
            rep_id=self.state.mint("rep"),
            lineage_id=lineage_id,
            uri=uri,
            select=select,
            vary=vary,
            etag=etag,
            body=body,
            versions=versions,
            ttl=ttl_int,
            shared=shared,
            stored_at=at,
            stored_boot=self.state.boot,
            ticket=ticket.ticket,
            contract_gen=us.contract_gen,
        )
        if replaced_id is not None:
            for h in us.history:
                if h.rep_id == replaced_id:
                    h.replaced_by = rep.rep_id
        if shared:
            us.reps.append(rep)
        else:
            rep.status = "history"
            rep.history_reason = "origin_declared_not_shared"
            us.history.append(rep)

        self.state.stat("origin_200")
        if not shared:
            self.state.stat("not_shared_responses")

        # 用新证明兑现编辑 parts（仅同 lineage）。
        fulfilled_parts = self._fulfill_parts(lineage_id, versions, at,
                                              ticket.ticket, rep.rep_id, "origin_200")

        responses, still_waiting = self._resolve_waiters_with_rep(
            ticket, rep, at,
            stale=False, via="origin_200_full_fetch",
        )

        disposition = "stored" if shared else "delivered_not_cached"
        self._close_ticket(ticket, at, disposition, rec)

        event: dict[str, Any] = {
            "type": "origin_applied",
            "ticket": ticket.ticket,
            "status": 200,
            "disposition": disposition,
            "uri": uri,
            "rep_id": rep.rep_id,
            "lineage_id": lineage_id,
            "variant": select,
            "vary": vary,
            "etag": etag,
            "versions": versions,
            "shared": shared,
            "replaced_rep_id": replaced_id,
            "vary_contract_change": vary_change,
            "fulfilled_edit_parts": fulfilled_parts,
            "served": [self._brief_response(r) for r in responses],
            "still_waiting": still_waiting,
        }
        return [event, *responses]

    @staticmethod
    def _brief_response(resp: dict[str, Any]) -> dict[str, Any]:
        return {
            "request_id": resp["request_id"],
            "status": resp["status"],
            "action": resp["action"],
            "stale": resp["stale"],
            "via": resp["via"],
        }

    def _fulfill_parts(
        self,
        lineage_id: str,
        versions: dict[str, int],
        at: int,
        ticket_id: str,
        rep_id: str,
        via: str,
        proof_override: Optional[dict[str, int]] = None,
    ) -> list[str]:
        fulfilled: list[str] = []
        proof = proof_override or versions
        for edit_name in self.state.edit_order:
            barrier = self.state.edits[edit_name]
            for part in barrier.parts.values():
                if part.status == "fulfilled" or part.lineage_id != lineage_id:
                    continue
                deps = set(part.initial_versions) | set(proof)
                lag = lag_against(proof, barrier.floors, required_deps=deps)
                if not lag:
                    part.status = "fulfilled"
                    part.fulfilled_at = at
                    part.fulfilled_by_ticket = ticket_id
                    part.fulfilled_by_rep = rep_id
                    part.proof_versions = dict(proof)
                    part.via = via
                    fulfilled.append(part.key)
        return fulfilled

    def _origin_304(self, at: int, ticket: Ticket, rec: dict[str, Any]) -> list[dict[str, Any]]:
        etag304 = rec["etag"]
        versions304 = rec.get("versions")
        if versions304 is not None:
            versions304 = {str(k): int(v) for k, v in dict(versions304).items()}
        self.state.stat("origin_304")

        # 全量票却收到 304：我们没有提出过条件，不能把它当任何数据来源。
        if ticket.mode != "conditional" or ticket.etag is None:
            self._close_ticket(ticket, at, "invalid_304_without_conditional_reference", rec)
            still = self._fail_waiters_to_clean_fetch(ticket)
            event = {
                "type": "origin_applied",
                "ticket": ticket.ticket,
                "status": 304,
                "disposition": "rejected_unanchored_304",
                "reason": "gateway_sent_no_etag_so_304_cannot_anchor_a_representation",
                "still_waiting": still,
            }
            return [event]

        if etag304 != ticket.etag:
            self._close_ticket(ticket, at, "rejected_validator_mismatch", rec)
            still = self._fail_waiters_to_clean_fetch(ticket)
            event = {
                "type": "origin_applied",
                "ticket": ticket.ticket,
                "status": 304,
                "disposition": "rejected_validator_mismatch",
                "sent_etag": ticket.etag,
                "confirmed_etag": etag304,
                "still_waiting": still,
            }
            return [event]

        us = self.state.uris.get(ticket.uri)
        target = us.find_rep_id(ticket.target_rep_id) if us and ticket.target_rep_id else None

        proof = dict(ticket.basis) if ticket.basis else dict(versions304 or {})
        deps = _lineage_known_deps(self.state, target) if target else set(proof)
        proof_lag = lag_against(proof, self.state.global_floors, required_deps=deps)
        boundary_covers = not proof_lag

        versions_discrepancy = bool(
            ticket.basis and versions304 and dict(versions304) != dict(ticket.basis)
        )

        confirmation = {
            "at": at,
            "ticket": ticket.ticket,
            "etag": etag304,
            "asserted_versions": versions304,
        }
        if target is not None:
            target.confirmations.append(confirmation)
            target.last_confirmed_at = at

        # 情形 A：没有可信本地正文锚点 —— 304 只能转达“标记未变”，不能生成正文。
        if target is None or not ticket.trusted_body:
            disposition = "confirmed_without_local_body"
            served, still = self._resolve_unbacked_304_waiters(
                ticket, etag304, proof_lag, boundary_covers, at
            )
            self._close_ticket(ticket, at, disposition, rec)
            event = {
                "type": "origin_applied",
                "ticket": ticket.ticket,
                "status": 304,
                "disposition": disposition,
                "etag": etag304,
                "proof": proof,
                "proof_lag": proof_lag,
                "boundary_covers": boundary_covers,
                "versions_discrepancy": versions_discrepancy,
                "served": [self._brief_response(s) for s in served],
                "still_waiting": still,
                "invariant": "没有可信本地正文：未用 304 冒充数据；要正文的调用方需干净重取",
            }
            return [event, *served]

        # 情形 B：目标表示已退入 history —— 迟到 304 不得使其回流。
        if target.status != "current":
            disposition = "late_304_ignored_history"
            served, still = self._resolve_unbacked_304_waiters(
                ticket, etag304, proof_lag, boundary_covers, at, history_anchor=target
            )
            self._close_ticket(ticket, at, disposition, rec)
            event = {
                "type": "origin_applied",
                "ticket": ticket.ticket,
                "status": 304,
                "disposition": disposition,
                "target_rep_id": target.rep_id,
                "etag": etag304,
                "proof": proof,
                "proof_lag": proof_lag,
                "served": [self._brief_response(s) for s in served],
                "still_waiting": still,
                "invariant": "旧表示仅保留在 history 供诊断，304 未使其重新进入当前共享缓存",
            }
            return [event, *served]

        # 情形 C：精确绑定到当前可信表示。
        if boundary_covers:
            disposition = "not_modified_confirmed"
            # 成功且越界的 304：按原 ttl 从确认时刻续租（不动 stored_at 来源证明）
            if target.ttl is not None:
                target.fresh_lease_until = at + int(target.ttl)
            fulfilled = self._fulfill_parts(
                target.lineage_id, proof, at, ticket.ticket, target.rep_id,
                "origin_304", proof_override=proof,
            )
            served, still = self._resolve_waiters_with_rep(
                ticket, target, at, stale=False, via="origin_304_not_modified"
            )
        else:
            disposition = "late_304_superseded_by_edit_boundary"
            fulfilled = []
            served, still = self._resolve_superseded_waiters(
                ticket, target, proof_lag, at
            )

        if versions_discrepancy:
            ticket.warnings.append("源站 304 的 versions 与验证 basis 不一致；以实际引用 basis 为证明上限")

        self._close_ticket(ticket, at, disposition, rec)
        event = {
            "type": "origin_applied",
            "ticket": ticket.ticket,
            "status": 304,
            "disposition": disposition,
            "target_rep_id": target.rep_id,
            "lineage_id": target.lineage_id,
            "variant": dict(target.select),
            "etag": etag304,
            "proof": proof,
            "proof_lag": proof_lag,
            "boundary_covers": boundary_covers,
            "versions_discrepancy": versions_discrepancy,
            "fulfilled_edit_parts": fulfilled,
            "served": [self._brief_response(s) for s in served],
            "still_waiting": still,
        }
        return [event, *served]

    # ---- waiter 解析 ------------------------------------------------------

    def _iter_waiter_requests(self, ticket: Ticket) -> list[RequestRecord]:
        out = []
        for rid in ticket.waiter_ids:
            req = self.state.requests.get(rid)
            if req is not None:
                out.append(req)
        return out

    def _resolve_waiters_with_rep(
        self,
        ticket: Ticket,
        rep: Optional[Representation],
        at: int,
        *,
        stale: bool,
        via: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        served: list[dict[str, Any]] = []
        still: list[dict[str, Any]] = []
        for req in self._iter_waiter_requests(ticket):
            if req.status == "completed":
                continue
            if rep is None:
                still.append({"request_id": req.id, "reason": "no_cacheable_representation"})
                continue
            lag = _lag_for_rep(self.state, rep)
            reasons = []
            if stale:
                reasons.append("stale_allowed_by_caller")
            if lag:
                reasons.append("edit_floor_lag")
            resp = self._client_response(
                req, rep, stale=stale or bool(lag), reasons=reasons, lag=lag, via=via
            )
            # 若新正文仍不满足边界且调用方 strict，则不能完成。
            if lag and not req.allow_stale:
                req.ticket = None
                req.status = "waiting"
                still.append({"request_id": req.id, "lag": lag,
                              "suggested_action": "clean_fetch"})
                continue
            req.status = "completed"
            req.disposition = resp["action"] if not resp["stale"] else "served_stale"
            req.response = resp
            req.ticket = ticket.ticket
            self.state.stat("responses")
            served.append(resp)
        return served, still

    def _resolve_superseded_waiters(
        self,
        ticket: Ticket,
        rep: Representation,
        proof_lag: list[dict[str, Any]],
        at: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        served: list[dict[str, Any]] = []
        still: list[dict[str, Any]] = []
        for req in self._iter_waiter_requests(ticket):
            if req.status == "completed":
                continue
            if req.allow_stale:
                resp = self._client_response(
                    req, rep, stale=True,
                    reasons=["edit_floor_lag", "late_304_only_confirms_old_representation"],
                    lag=proof_lag, via="stale_read_after_superseded_304",
                )
                req.status = "completed"
                req.disposition = "served_stale"
                req.response = resp
                self.state.stat("stale_served")
                served.append(resp)
            else:
                req.status = "waiting"
                req.ticket = None
                still.append({
                    "request_id": req.id,
                    "reason": "low_basis_304_cannot_stamp_higher_requirement",
                    "proof_lag": proof_lag,
                    "suggested_action": "clean_fetch",
                    "suggested_validate": None,
                })
        return served, still

    def _resolve_unbacked_304_waiters(
        self,
        ticket: Ticket,
        etag304: str,
        proof_lag: list[dict[str, Any]],
        boundary_covers: bool,
        at: int,
        history_anchor: Optional[Representation] = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        served: list[dict[str, Any]] = []
        still: list[dict[str, Any]] = []
        for req in self._iter_waiter_requests(ticket):
            if req.status == "completed":
                continue
            owns_token = req.if_none_match == etag304
            if owns_token and (boundary_covers or req.allow_stale):
                # 客户自己持有该 etag 的正文：可以只转达 304 确认；
                # 边界未覆盖时必须带 stale/lag 标记，不能冒充当前一致。
                resp = {
                    "type": "cache_response",
                    "request_id": req.id,
                    "uri": req.uri,
                    "status": 304,
                    "action": "not_modified",
                    "stale": not boundary_covers,
                    "reasons": [] if boundary_covers else ["edit_floor_lag"],
                    "lag": proof_lag,
                    "via": "relayed_origin_304_for_client_owned_validator",
                    "provenance": self._provenance(history_anchor) if history_anchor else None,
                    "body": None,
                }
                req.status = "completed"
                req.disposition = "not_modified"
                req.response = resp
                served.append(resp)
            else:
                req.status = "waiting"
                req.ticket = None
                still.append({
                    "request_id": req.id,
                    "reason": "304_without_trusted_local_body_cannot_supply_data",
                    "client_owns_matching_validator": owns_token,
                    "proof_lag": proof_lag,
                    "suggested_action": "clean_fetch",
                })
        return served, still

    def _fail_waiters_to_clean_fetch(
        self, ticket: Ticket
    ) -> list[dict[str, Any]]:
        still = []
        for req in self._iter_waiter_requests(ticket):
            if req.status == "completed":
                continue
            req.status = "waiting"
            req.ticket = None
            still.append({"request_id": req.id, "suggested_action": "clean_fetch"})
        return still

    # ---- 值班员显式处置 ----------------------------------------------------

    def operator_allow_stale(self, rid: str, at: Optional[int] = None) -> dict[str, Any]:
        """值班员在 inspect 后明确选择“允许读旧”：把最佳可信旧表示交给原请求。"""
        req = self.state.requests.get(rid)
        if req is None:
            return {"type": "warning", "reason": "unknown_request", "request_id": rid}
        if req.status == "completed":
            return {"type": "warning", "reason": "request_already_completed",
                    "request_id": rid}
        clock = self.state.clock if at is None else at
        rep, guard = match_representation(self.state, req.uri, req.headers)
        if rep is None or not rep.shared:
            return {
                "type": "warning",
                "reason": "no_trusted_body_available_for_stale_read",
                "request_id": rid,
            }
        lag = _lag_for_rep(self.state, rep)
        reasons = ["operator_explicit_allow_stale"]
        if not rep.is_time_fresh(clock):
            reasons.append("ttl_expired")
        if lag:
            reasons.append("edit_floor_lag")
        if guard.get("hard_block"):
            reasons.append("vary_selector_dimension_not_recorded_for_variant")
        elif guard.get("previous_generation"):
            reasons.append("vary_contract_previous_generation")
        resp = self._client_response(
            req, rep, stale=True, reasons=reasons, lag=lag,
            via="operator_allowed_stale_read",
        )
        req.status = "completed"
        req.disposition = "served_stale"
        req.response = resp
        req.ticket = None
        self.state.stat("stale_served")
        self.persist()
        return resp

    def operator_fail(self, rid: str, reason: str = "operator_marked_failed") -> dict[str, Any]:
        """值班员选择让要求最新的等待请求显式失败（而不是继续等/重试）。"""
        req = self.state.requests.get(rid)
        if req is None:
            return {"type": "warning", "reason": "unknown_request", "request_id": rid}
        if req.status == "completed":
            return {"type": "warning", "reason": "request_already_completed",
                    "request_id": rid}
        req.status = "failed"
        req.disposition = "failed"
        req.notes.append(reason)
        event = {"type": "request_failed", "request_id": rid, "reason": reason}
        self.persist()
        return event

    # ---- inspect ----------------------------------------------------------

    def on_inspect(self, at: int, rec: dict[str, Any]) -> list[dict[str, Any]]:
        if "uri" in rec:
            report = self.inspect_uri(rec["uri"])
            kind = "uri_report"
        elif "edit" in rec:
            report = self.inspect_edit(rec["edit"])
            kind = "edit_report"
        elif "id" in rec or "request" in rec:
            rid = rec.get("id") or rec.get("request")
            report = self.inspect_request(rid)
            kind = "request_report"
        else:
            report = self.overview()
            kind = "overview_report"
        return [{"type": "inspect_report", "report_kind": kind, "report": report}]

    def inspect_uri(self, uri: str) -> dict[str, Any]:
        us = self.state.uris.get(uri)
        pending = [
            self._pending_brief(r)
            for r in self.state.requests.values()
            if r.uri == uri and r.status == "waiting"
        ]
        if us is None:
            return {"uri": uri, "known": False, "pending_requests": pending}
        variants = []
        for rep in us.current_reps():
            lag = _lag_for_rep(self.state, rep)
            variants.append({
                "rep_id": rep.rep_id,
                "lineage_id": rep.lineage_id,
                "variant": dict(rep.select),
                "vary": list(rep.vary),
                "etag": rep.etag,
                "body": rep.body,
                "versions": dict(rep.versions),
                "ttl": rep.ttl,
                "shared": rep.shared,
                "stored_at": rep.stored_at,
                "stored_boot": rep.stored_boot,
                "origin_ticket": rep.ticket,
                "expires_at": rep.expires_at(),
                "time_fresh": rep.is_time_fresh(self.state.clock),
                "floor_lag": lag,
                "boundary_current": not lag,
                "confirmations": list(rep.confirmations),
            })
        history = [
            {
                "rep_id": h.rep_id,
                "lineage_id": h.lineage_id,
                "variant": dict(h.select),
                "etag": h.etag,
                "body_present": h.body is not None,
                "versions": dict(h.versions),
                "stored_at": h.stored_at,
                "origin_ticket": h.ticket,
                "status": h.status,
                "reason": h.history_reason,
                "replaced_by": h.replaced_by,
                "confirmations": list(h.confirmations),
            }
            for h in us.history
        ]
        return {
            "uri": uri,
            "known": True,
            "clock": self.state.clock,
            "boot": self.state.boot,
            "contract_vary": list(us.contract_vary),
            "contract_generation": us.contract_gen,
            "known_selector_headers": list(us.known_selector_headers),
            "current_variants": variants,
            "history": history,
            "pending_requests": pending,
        }

    def _pending_brief(self, req: RequestRecord) -> dict[str, Any]:
        rep, guard = match_representation(self.state, req.uri, req.headers)
        lag = _lag_for_rep(self.state, rep) if rep else []
        suggestion = (
            self._suggest_validation(rep, lag, guard) if rep is not None
            else {"action": "clean_fetch", "validate": None}
        )
        return {
            "id": req.id,
            "headers": dict(req.headers),
            "allow_stale": req.allow_stale,
            "if_none_match": req.if_none_match,
            "waiting_since": req.waiting_since,
            "joined_ticket": req.ticket,
            "lag": lag,
            "suggested_action": suggestion["action"],
            "suggested_validate": suggestion["validate"],
        }

    def inspect_edit(self, name: str) -> dict[str, Any]:
        barrier = self.state.edits.get(name)
        if barrier is None:
            return {"edit": name, "known": False}
        parts = []
        for part in barrier.parts.values():
            current = self._find_current_lineage_rep(part.lineage_id)
            parts.append({
                "part": part.key,
                "lineage_id": part.lineage_id,
                "uri": part.uri,
                "variant": part.variant,
                "initial_rep_id": part.initial_rep_id,
                "initial_versions": part.initial_versions,
                "lag_at_publish": part.lag,
                "status": part.status,
                "fulfilled_at": part.fulfilled_at,
                "fulfilled_by_ticket": part.fulfilled_by_ticket,
                "fulfilled_by_rep": part.fulfilled_by_rep,
                "proof_versions": part.proof_versions,
                "via": part.via,
                "current_representation": (
                    None if current is None else {
                        "rep_id": current.rep_id,
                        "etag": current.etag,
                        "versions": dict(current.versions),
                        "variant": dict(current.select),
                        "origin_ticket": current.ticket,
                    }
                ),
            })
        # 其它已经达到 floor 的新变体（不能替未刷新的语言盖章）。
        refreshed_other_variants = []
        tracked_lineages = {p.lineage_id for p in barrier.parts.values()}
        for uri, us in self.state.uris.items():
            for rep in us.current_reps():
                if rep.lineage_id in tracked_lineages:
                    continue
                lag = lag_against(rep.versions, barrier.floors,
                                  required_deps=_lineage_known_deps(self.state, rep))
                if not lag:
                    refreshed_other_variants.append({
                        "uri": uri,
                        "variant": dict(rep.select),
                        "rep_id": rep.rep_id,
                        "versions": dict(rep.versions),
                        "origin_ticket": rep.ticket,
                        "note": "不同变体已刷新；不代表同 uri 其它语言/变体也已刷新",
                    })
        unfulfilled = [p["part"] for p in parts if p["status"] != "fulfilled"]
        return {
            "edit": name,
            "known": True,
            "at": barrier.at,
            "floors": dict(barrier.floors),
            "fully_fulfilled": barrier.all_fulfilled(),
            "unfulfilled_parts": unfulfilled,
            "parts": parts,
            "refreshed_other_variants": refreshed_other_variants,
        }

    def _find_current_lineage_rep(self, lineage_id: str) -> Optional[Representation]:
        for us in self.state.uris.values():
            for rep in us.current_reps():
                if rep.lineage_id == lineage_id:
                    return rep
        return None

    def inspect_request(self, rid: str) -> dict[str, Any]:
        req = self.state.requests.get(rid)
        if req is None:
            return {"id": rid, "known": False}
        data: dict[str, Any] = {"known": True}
        data.update(req.to_dict())
        if req.ticket and req.ticket in self.state.tickets:
            t = self.state.tickets[req.ticket]
            data["ticket_detail"] = {
                "ticket": t.ticket,
                "state": t.state,
                "mode": t.mode,
                "etag": t.etag,
                "basis": t.basis,
                "target_rep_id": t.target_rep_id,
                "trusted_body": t.trusted_body,
                "disposition": t.disposition,
                "waiter_ids": list(t.waiter_ids),
                "coalesced_ids": list(t.coalesced_ids),
                "warnings": list(t.warnings),
            }
        return data

    def overview(self) -> dict[str, Any]:
        return {
            "clock": self.state.clock,
            "boot": self.state.boot,
            "global_floors": dict(self.state.global_floors),
            "uris": {
                uri: {
                    "contract_vary": list(us.contract_vary),
                    "contract_generation": us.contract_gen,
                    "current_variants": len(us.current_reps()),
                    "history_entries": len(us.history),
                }
                for uri, us in sorted(self.state.uris.items())
            },
            "edits": [
                {
                    "name": e.name,
                    "floors": dict(e.floors),
                    "fully_fulfilled": e.all_fulfilled(),
                    "unfulfilled_parts": [
                        p.key for p in e.parts.values() if p.status != "fulfilled"
                    ],
                }
                for e in (self.state.edits[n] for n in self.state.edit_order)
            ],
            "waiting_requests": [
                {"id": r.id, "uri": r.uri, "headers": r.headers,
                 "allow_stale": r.allow_stale, "joined_ticket": r.ticket}
                for r in self.state.requests.values()
                if r.status == "waiting"
            ],
            "open_tickets": [
                t.ticket for t in self.state.tickets.values() if t.state == "open"
            ],
            "stats": dict(self.state.stats),
            "lifecycle": list(self.state.lifecycle),
        }
