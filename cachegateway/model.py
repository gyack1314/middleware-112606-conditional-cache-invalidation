"""缓存网关的领域模型与 JSON 持久化结构。

所有结构都只使用标准库；to_dict/from_dict 保证重启后可以完整恢复
“正文来自哪个变体、哪个版本、哪张票”。
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from typing import Any, Optional

SCHEMA_VERSION = 1

# 头名统一小写；头值保留原样（language=zh / en 是大小写敏感的变体值）。
MISSING = None


def norm_headers(headers: Optional[dict[str, Any]]) -> dict[str, str]:
    if not headers:
        return {}
    return {str(k).lower(): ("" if v is None else str(v)) for k, v in headers.items()}


def norm_vary(vary: Optional[list[str]]) -> list[str]:
    """保留声明顺序但统一小写、去重。"""
    out: list[str] = []
    for name in vary or []:
        key = str(name).lower()
        if key not in out:
            out.append(key)
    return out


def select_from_headers(headers: dict[str, str], vary: list[str]) -> dict[str, Optional[str]]:
    return {name: headers.get(name) for name in vary}


def variant_token(select: dict[str, Optional[str]]) -> tuple[tuple[str, Optional[str]], ...]:
    return tuple(sorted(select.items()))


def lag_against(
    versions: Optional[dict[str, Any]],
    floors: dict[str, Any],
    *,
    required_deps: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """返回未达到下限的依赖列表。

    - 只检查 floors 与“该表示确实声明/历史上声明过”的依赖的交集；
    - required_deps 可补充该 lineage 历史上声明过、但新结果漏掉的依赖，
      漏报也算未证明覆盖（have=None）。
    """
    versions = versions or {}
    known = set(versions) | set(required_deps or ())
    lag: list[dict[str, Any]] = []
    for dep in sorted(floors):
        if dep not in known:
            # 该表示从不依赖这个条目，边界对它不适用。
            continue
        need = int(floors[dep])
        have_raw = versions.get(dep)
        have = None if have_raw is None else int(have_raw)
        if have is None or have < need:
            lag.append({"dep": dep, "have": have, "need": need})
    return lag


_id_counter = itertools.count(1)


def new_id(prefix: str) -> str:
    return f"{prefix}{next(_id_counter)}"


@dataclass
class Representation:
    rep_id: str
    lineage_id: str
    uri: str
    select: dict[str, Optional[str]]
    vary: list[str]
    etag: str
    body: Any
    versions: dict[str, int]
    ttl: Optional[int]
    shared: bool
    stored_at: int
    stored_boot: int
    ticket: str
    contract_gen: int = 1
    status: str = "current"  # current | history
    history_reason: Optional[str] = None
    replaced_by: Optional[str] = None
    last_confirmed_at: Optional[int] = None
    confirmations: list[dict[str, Any]] = field(default_factory=list)
    # 成功的 304 重验证可按原 ttl 从确认时刻续租；None 表示用 stored_at+ttl。
    # 不改变 stored_at / stored_boot，正文来源证明保持不变。
    fresh_lease_until: Optional[int] = None

    @property
    def variant(self) -> tuple[tuple[str, Optional[str]], ...]:
        return variant_token(self.select)

    def expires_at(self) -> Optional[int]:
        if self.fresh_lease_until is not None:
            return self.fresh_lease_until
        if self.ttl is None:
            return None
        return self.stored_at + int(self.ttl)

    def is_time_fresh(self, now: int) -> bool:
        exp = self.expires_at()
        return exp is not None and now < exp

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Representation":
        return cls(**copy.deepcopy(data))


@dataclass
class UriState:
    uri: str
    contract_vary: list[str] = field(default_factory=list)
    contract_gen: int = 0
    # 该 uri 所有响应中曾声明过的选择头并集（单调增长）。
    # 一旦后端在任一新版响应里把 layout 列为 vary，旧表示就缺少该维度记录，
    # 不能在请求显式携带该维度时被“随意映射”。
    known_selector_headers: list[str] = field(default_factory=list)
    reps: list[Representation] = field(default_factory=list)
    history: list[Representation] = field(default_factory=list)

    def current_reps(self) -> list[Representation]:
        return [r for r in self.reps if r.status == "current"]

    def find_rep_id(self, rep_id: str) -> Optional[Representation]:
        for r in self.reps:
            if r.rep_id == rep_id:
                return r
        for r in self.history:
            if r.rep_id == rep_id:
                return r
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "contract_vary": self.contract_vary,
            "contract_gen": self.contract_gen,
            "known_selector_headers": self.known_selector_headers,
            "reps": [r.to_dict() for r in self.reps],
            "history": [r.to_dict() for r in self.history],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UriState":
        return cls(
            uri=data["uri"],
            contract_vary=list(data.get("contract_vary", [])),
            contract_gen=int(data.get("contract_gen", 0)),
            known_selector_headers=list(data.get("known_selector_headers", [])),
            reps=[Representation.from_dict(r) for r in data.get("reps", [])],
            history=[Representation.from_dict(r) for r in data.get("history", [])],
        )


@dataclass
class RequestRecord:
    id: str
    at: int
    uri: str
    headers: dict[str, str]
    if_none_match: Optional[str]
    allow_stale: bool
    status: str = "new"  # new | waiting | completed
    disposition: Optional[str] = None
    ticket: Optional[str] = None
    response: Optional[dict[str, Any]] = None
    waiting_since: Optional[int] = None
    required_floors: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RequestRecord":
        return cls(**copy.deepcopy(data))


@dataclass
class Ticket:
    ticket: str
    request_id: str
    at: int
    uri: str
    headers: dict[str, str]
    mode: str  # full | conditional
    etag: Optional[str] = None
    basis: Optional[dict[str, int]] = None
    target_rep_id: Optional[str] = None
    trusted_body: bool = False
    waiter_ids: list[str] = field(default_factory=list)
    coalesced_ids: list[str] = field(default_factory=list)
    state: str = "open"  # open | closed
    closed_at: Optional[int] = None
    disposition: Optional[str] = None
    origin: Optional[dict[str, Any]] = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Ticket":
        return cls(**copy.deepcopy(data))


@dataclass
class EditPart:
    key: str
    lineage_id: str
    uri: str
    variant: dict[str, Optional[str]]
    initial_rep_id: str
    initial_versions: dict[str, int]
    lag: list[dict[str, Any]]
    status: str = "unfulfilled"  # unfulfilled | fulfilled
    fulfilled_at: Optional[int] = None
    fulfilled_by_ticket: Optional[str] = None
    fulfilled_by_rep: Optional[str] = None
    proof_versions: Optional[dict[str, int]] = None
    via: Optional[str] = None  # origin_200 | origin_304

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.__dict__)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EditPart":
        return cls(**copy.deepcopy(data))


@dataclass
class EditBarrier:
    name: str
    at: int
    floors: dict[str, int]
    parts: dict[str, EditPart] = field(default_factory=dict)

    def all_fulfilled(self) -> bool:
        return all(p.status == "fulfilled" for p in self.parts.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "at": self.at,
            "floors": copy.deepcopy(self.floors),
            "parts": {k: p.to_dict() for k, p in self.parts.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EditBarrier":
        return cls(
            name=data["name"],
            at=data["at"],
            floors=dict(data["floors"]),
            parts={k: EditPart.from_dict(p) for k, p in data.get("parts", {}).items()},
        )


@dataclass
class GatewayState:
    version: int = SCHEMA_VERSION
    boot: int = 1
    clock: int = 0
    uris: dict[str, UriState] = field(default_factory=dict)
    requests: dict[str, RequestRecord] = field(default_factory=dict)
    request_order: list[str] = field(default_factory=list)
    tickets: dict[str, Ticket] = field(default_factory=dict)
    ticket_order: list[str] = field(default_factory=list)
    edits: dict[str, EditBarrier] = field(default_factory=dict)
    edit_order: list[str] = field(default_factory=list)
    global_floors: dict[str, int] = field(default_factory=dict)
    lifecycle: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)
    id_seq: int = 0

    def mint(self, prefix: str) -> str:
        """进程内持久化的单调 id，真实进程重启后也不会与既有 id 碰撞。"""
        self.id_seq += 1
        return f"{prefix}{self.id_seq}"

    def uri_state(self, uri: str) -> UriState:
        if uri not in self.uris:
            self.uris[uri] = UriState(uri=uri)
        return self.uris[uri]

    def stat(self, name: str, amount: int = 1) -> None:
        self.stats[name] = int(self.stats.get(name, 0)) + amount

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "boot": self.boot,
            "clock": self.clock,
            "uris": {u: s.to_dict() for u, s in sorted(self.uris.items())},
            "requests": {k: r.to_dict() for k, r in self.requests.items()},
            "request_order": list(self.request_order),
            "tickets": {k: t.to_dict() for k, t in self.tickets.items()},
            "ticket_order": list(self.ticket_order),
            "edits": {k: e.to_dict() for k, e in self.edits.items()},
            "edit_order": list(self.edit_order),
            "global_floors": copy.deepcopy(self.global_floors),
            "lifecycle": list(self.lifecycle),
            "stats": dict(self.stats),
            "id_seq": int(self.id_seq),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GatewayState":
        st = cls(
            version=int(data.get("version", SCHEMA_VERSION)),
            boot=int(data.get("boot", 1)),
            clock=int(data.get("clock", 0)),
            uris={u: UriState.from_dict(s) for u, s in data.get("uris", {}).items()},
            requests={k: RequestRecord.from_dict(r) for k, r in data.get("requests", {}).items()},
            request_order=list(data.get("request_order", [])),
            tickets={k: Ticket.from_dict(t) for k, t in data.get("tickets", {}).items()},
            ticket_order=list(data.get("ticket_order", [])),
            edits={k: EditBarrier.from_dict(e) for k, e in data.get("edits", {}).items()},
            edit_order=list(data.get("edit_order", [])),
            global_floors=dict(data.get("global_floors", {})),
            lifecycle=list(data.get("lifecycle", [])),
            stats=dict(data.get("stats", {})),
            id_seq=int(data.get("id_seq", 0)),
        )
        return st
