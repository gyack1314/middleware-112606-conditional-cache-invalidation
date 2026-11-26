"""交互式工作台：值班员检查后选择 retry 或允许读旧（再发 allow_stale 请求）。"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Optional

from .render import render_event, render_report
from .synthetic import SyntheticCatalog
from .workbench import LocalWorkbench

HELP = """\
命令：
  req <id> <doc|avail|/uri> [zh|en] [detail] [--stale] [--inm ETAG]
  retry <id>                     按网关建议向合成源站完成 validate+origin
  allow-stale <id>               值班员显式决定：把可信旧表示交给该等待请求
  fail <id> [原因]               让要求最新的等待请求显式失败
  edit <name> dep=版本 ...        发布成组编辑，如 edit g entry=2 file=4
  publish <zh|en|detail-en|avail>  让合成源站发布对应 v2 内容（模拟分批）
  inspect <uri|edit|req|all> [名]
  raw '<json 消息对象>'           直接送入一条标准消息（自动盖 at）
  tick [秒]                      推进逻辑时钟（默认 +1）
  restart                        落盘并从 state 恢复
  help / quit
"""


def run_repl(state_dir: Path) -> int:
    bench = LocalWorkbench(state_dir, echo=True)
    uris = SyntheticCatalog.uris()
    clock = 0
    print("合成目录地址：", json.dumps(uris, ensure_ascii=False))
    print(HELP)

    def resolve_uri(token: str) -> str:
        if token == "doc":
            return uris["doc"]
        if token in ("avail", "availability"):
            return uris["availability"]
        return token

    for line in _stdin_lines():
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            print("命令解析失败：", exc)
            continue
        if not parts:
            continue
        cmd, args = parts[0], parts[1:]
        try:
            if cmd in ("quit", "exit"):
                return 0
            if cmd == "help":
                print(HELP)
            elif cmd == "tick":
                clock += int(args[0]) if args else 1
                bench.advance(clock)
                print(f"clock={clock}")
            elif cmd == "restart":
                clock += 1
                bench.restart(clock)
            elif cmd == "req":
                rid, uri_token = args[0], args[1]
                headers = {}
                allow_stale = False
                inm: Optional[str] = None
                for token in args[2:]:
                    if token in ("zh", "en"):
                        headers["language"] = token
                    elif token == "detail":
                        headers["layout"] = "detail"
                    elif token == "--stale":
                        allow_stale = True
                    elif token.startswith("--inm="):
                        inm = token.split("=", 1)[1]
                    elif token == "--inm" and args.index(token) + 1 < len(args):
                        inm = args[args.index(token) + 1]
                clock += 1
                bench.request(rid, resolve_uri(uri_token), headers,
                              allow_stale=allow_stale, if_none_match=inm, at=clock)
            elif cmd == "retry":
                clock += 1
                bench.retry(args[0], at=clock)
            elif cmd in ("allow-stale", "stale"):
                event = bench.gw.operator_allow_stale(args[0], at=clock)
                for line in render_event(event):
                    print(line)
            elif cmd == "fail":
                rid = args[0]
                reason = " ".join(args[1:]) or "operator_marked_failed"
                event = bench.gw.operator_fail(rid, reason)
                for line in render_event(event):
                    print(line)
            elif cmd == "edit":
                name = args[0]
                floors = {}
                for kv in args[1:]:
                    k, v = kv.split("=", 1)
                    floors[k] = int(v)
                clock += 1
                bench.edit(name, floors, at=clock)
            elif cmd == "publish":
                target = args[0]
                if target == "zh":
                    bench.origin.publish_doc_update(
                        language="zh", etag='"guide-zh-v2"',
                        body="《本地回放演练指南》v2 中文说明",
                        versions={"entry": 2, "file": 4})
                elif target == "en":
                    bench.origin.publish_doc_update(
                        language="en", etag='"guide-en-v2"',
                        body="Replay drill guide v2 English description",
                        versions={"entry": 2, "file": 4})
                elif target == "detail-en":
                    bench.origin.publish_doc_update(
                        language="en", layout="detail", etag='"guide-en-detail-v2"',
                        body="Details v2 EN", versions={"entry": 2, "file": 4},
                        vary=["language", "layout"])
                elif target == "avail":
                    bench.origin.publish_availability_update(
                        etag='"avail-v2"', body={"available": True},
                        versions={"entry": 2, "availability": 2})
                else:
                    print("未知 publish 目标")
                print("源站已发布：", target)
            elif cmd == "inspect":
                kind = args[0]
                clock += 1
                if kind == "uri":
                    bench.inspect({"uri": resolve_uri(args[1])}, at=clock)
                elif kind == "edit":
                    bench.inspect({"edit": args[1]}, at=clock)
                elif kind == "req":
                    bench.inspect({"id": args[1]}, at=clock)
                else:
                    bench.inspect({}, at=clock)
            elif cmd == "raw":
                row = json.loads(" ".join(args))
                kind = row["kind"]
                record = row.get("record", {})
                clock = int(row.get("at", clock + 1))
                bench.send(kind, record, at=clock)
            else:
                print("未知命令，输入 help")
        except (IndexError, KeyError, ValueError) as exc:
            print(f"命令执行出错：{type(exc).__name__}: {exc}")
    return 0


def _stdin_lines():
    import sys

    try:
        while True:
            yield input("workbench> ")
    except (EOFError, KeyboardInterrupt):
        print()
        return
