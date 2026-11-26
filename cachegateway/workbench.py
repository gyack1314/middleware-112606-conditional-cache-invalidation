"""本地工作台/值班员操作循环：构造消息、按建议重试、允许读旧、重启核对。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .core import Gateway
from .render import render_envelope_text
from .runner import run_records
from .store import StateStore
from .synthetic import SyntheticOrigin


class LocalWorkbench:
    """把 request/edit/validate/origin/restart 消息持续送进网关。

    retry() 会读取网关给出的 suggested_validate，向合成源站取票，
    再把 validate 与 origin 两条标准消息送回网关。
    """

    def __init__(self, state_dir: str | Path, *, echo: bool = True) -> None:
        self.store = StateStore(state_dir)
        self.store.reset()
        self.gw = Gateway.fresh(self.store)
        self.origin = SyntheticOrigin()
        self.echo = echo
        self.at = 0
        self._ticket_n = 0
        self.envelopes: list[dict[str, Any]] = []

    def _next_ticket(self, rid: str) -> str:
        self._ticket_n += 1
        return f"{rid}-t{self._ticket_n}"

    def advance(self, at: int) -> None:
        self.at = at

    def send(self, kind: str, record: dict[str, Any], at: Optional[int] = None) -> dict[str, Any]:
        if at is not None:
            self.at = at
        row = {"at": self.at, "kind": kind, "record": record}
        captured: list[dict[str, Any]] = []

        def emit(env: dict[str, Any]) -> None:
            captured.append(env)

        self.gw = run_records(self.gw, [row], emit=emit)
        env = captured[0]
        self.envelopes.append(env)
        if self.echo:
            print(render_envelope_text(env))
        return env

    # -- 工作台动作 ---------------------------------------------------------

    def request(
        self,
        rid: str,
        uri: str,
        headers: Optional[dict[str, str]] = None,
        *,
        allow_stale: bool = False,
        if_none_match: Optional[str] = None,
        at: Optional[int] = None,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "id": rid,
            "uri": uri,
            "headers": headers or {},
            "allow_stale": allow_stale,
        }
        if if_none_match is not None:
            record["if_none_match"] = if_none_match
        return self.send("request", record, at)

    def edit(self, name: str, floors: dict[str, int], at: Optional[int] = None) -> dict[str, Any]:
        return self.send("edit", {"edit": name, "floors": floors}, at)

    def inspect(self, target: dict[str, Any], at: Optional[int] = None) -> dict[str, Any]:
        return self.send("inspect", target, at)

    def restart(self, at: Optional[int] = None) -> dict[str, Any]:
        return self.send("restart", {}, at)

    def retry(self, rid: str, *, at: Optional[int] = None) -> list[dict[str, Any]]:
        """按检查/等待建议发起一次真正的源站交换（validate + origin）。"""
        if at is not None:
            self.at = at
        req = self.gw.state.requests.get(rid)
        if req is None:
            raise KeyError(f"未知请求 {rid}")

        # 从当前 pending brief 取建议
        brief = self.gw._pending_brief(req)  # noqa: SLF001 - 同包编排
        suggestion = brief["suggested_validate"]
        ticket = self._next_ticket(rid)

        validate_rec: dict[str, Any] = {"id": rid, "ticket": ticket}
        sent_etag: Optional[str] = None
        sent_basis: Optional[dict[str, int]] = None
        if suggestion:
            sent_etag = suggestion["etag"]
            sent_basis = suggestion["basis"]
            validate_rec["etag"] = sent_etag
            validate_rec["basis"] = sent_basis
        env_v = self.send("validate", validate_rec, self.at)

        origin_rec = self.origin.answer(
            ticket=ticket,
            uri=req.uri,
            headers=req.headers,
            sent_etag=sent_etag,
            sent_basis=sent_basis,
            at=self.at,
        )
        env_o = self.send("origin", origin_rec, self.at)
        return [env_v, env_o]

    def deliver_scripted_origin(self, record: dict[str, Any], at: Optional[int] = None) -> dict[str, Any]:
        """演练“旧票迟到 304”等脚本化源站行为。"""
        return self.send("origin", record, at)
