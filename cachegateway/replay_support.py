"""测试/编程调用辅助：把消息列表或 JSONL 文件跑完并收集事件。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Optional

from .core import Gateway
from .runner import run_records
from .store import StateStore


def run_messages(
    messages: list[dict[str, Any]],
    *,
    state_dir: Optional[str | Path] = None,
) -> tuple[Gateway, list[dict[str, Any]]]:
    """返回 (最终 gateway, envelopes)。restart 会真实落盘并重载。

    未显式给 state_dir 时使用 mkdtemp（由调用方在合适时机清理）。
    """
    if state_dir is None:
        state_dir = tempfile.mkdtemp(prefix="cg-test-")
    store = StateStore(state_dir)
    gw = Gateway.fresh(store)
    envelopes: list[dict[str, Any]] = []
    gw = run_records(gw, messages, emit=envelopes.append)
    return gw, envelopes


def run_jsonl_text(text: str, **kwargs: Any):
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    return run_messages(rows, **kwargs)


def run_example(filename: str):
    path = Path(__file__).resolve().parent.parent / "examples" / filename
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return run_messages(rows)


def flat_events(envelopes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for env in envelopes:
        out.extend(env.get("events", []))
    return out


def last_event_of(envelopes: list[dict[str, Any]], event_type: str) -> dict[str, Any]:
    matches = [e for e in flat_events(envelopes) if e.get("type") == event_type]
    assert matches, f"没有 {event_type} 事件"
    return matches[-1]


def events_for_request(envelopes: list[dict[str, Any]], request_id: str) -> list[dict]:
    return [
        e
        for e in flat_events(envelopes)
        if e.get("request_id") == request_id
    ]
