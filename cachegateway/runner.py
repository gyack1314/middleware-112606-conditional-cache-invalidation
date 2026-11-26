"""把 JSONL 记录流喂给 Gateway；restart 时走真实落盘/加载路径。"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from .core import Gateway
from .store import StateStore

Emit = Callable[[dict[str, Any]], None]


def run_records(
    gw: Gateway,
    records: Iterable[dict[str, Any]],
    emit: Optional[Emit] = None,
) -> Gateway:
    """顺序处理消息。restart 会返回一个从 state 文件恢复的新 Gateway。"""
    for row in records:
        kind = row["kind"]
        if kind == "restart":
            at = int(row["at"])
            gw.state.clock = at
            events: list[dict[str, Any]] = []
            gw, restart_event = gw.perform_restart(at)
            events.append(restart_event)
        else:
            events = gw.handle(row)
        envelope = {
            "at": int(row["at"]),
            "kind": kind,
            "record": row.get("record", {}),
            "events": events,
        }
        # 审计流水跨重启追加在 state 目录，供值班员事后诊断
        if gw.store is not None:
            gw.store.append_audit(envelope)
        if emit is not None:
            emit(envelope)
    gw.persist()
    return gw


def load_jsonl_lines(lines: Iterable[str]) -> list[dict[str, Any]]:
    import json

    rows: list[dict[str, Any]] = []
    for lineno, raw in enumerate(lines, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"第 {lineno} 行不是合法 JSON：{exc}") from exc
        if not isinstance(row, dict) or "at" not in row or "kind" not in row:
            raise ValueError(f"第 {lineno} 行需要 at/kind/record 字段")
        rows.append(row)
    return rows
