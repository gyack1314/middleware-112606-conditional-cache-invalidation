"""状态持久化：原子写 JSON，重启后从同一 state 文件恢复。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from .model import GatewayState


class StateStore:
    def __init__(self, directory: os.PathLike | str):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "gateway-state.json"
        self.audit_path = self.dir / "audit.jsonl"

    def reset(self) -> None:
        for path in (self.path, self.audit_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def save(self, state: GatewayState) -> Path:
        payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2, sort_keys=False)
        fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(self.dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
        return self.path

    def load(self) -> Optional[GatewayState]:
        if not self.path.exists():
            return None
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return GatewayState.from_dict(data)

    def append_audit(self, event: dict) -> None:
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False))
            handle.write("\n")

    def read_audit(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        out = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out
