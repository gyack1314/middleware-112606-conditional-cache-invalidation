#!/usr/bin/env python3
"""练习工作台缓存网关的根入口。

便捷用法：
    python3 gateway.py examples/late-304-after-edit.jsonl
        直接以文本方式回放一个场景（等价于 python3 -m cachegateway replay <file>）。
    python3 gateway.py verdict examples/x.jsonl
        输出每个请求/每次编辑最终结论的 JSON。
    python3 gateway.py demo
        运行本地合成目录+源站+工作台的端到端演练。

完整子命令：replay / stream / verdict / inspect / demo / workbench。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cachegateway.cli import main  # noqa: E402

KNOWN_COMMANDS = {"replay", "stream", "verdict", "inspect", "demo", "workbench"}


def _default_replay(argv: list[str]) -> list[str]:
    if argv and argv[0] not in KNOWN_COMMANDS and not argv[0].startswith("-"):
        candidate = Path(argv[0])
        if candidate.exists() or argv[0].endswith(".jsonl"):
            return ["replay", *argv]
    if not argv and not sys.stdin.isatty():
        # 管道输入且无子命令：作为持续接收 JSONL 的网关入口
        return ["stream", "--format", "json"]
    return argv


if __name__ == "__main__":
    argv = _default_replay(sys.argv[1:])
    if not argv:
        argv = ["--help"]
    raise SystemExit(main(argv))
