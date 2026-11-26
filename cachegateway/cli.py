"""命令行入口：replay / stream / inspect / demo / workbench。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

from .core import Gateway
from .render import render_envelope_text, render_report
from .runner import load_jsonl_lines, run_records
from .store import StateStore


def _emit_factory(fmt: str):
    if fmt == "json":
        def emit(env: dict[str, Any]) -> None:
            print(json.dumps(env, ensure_ascii=False), flush=True)
        return emit

    def emit_text(env: dict[str, Any]) -> None:
        print(render_envelope_text(env), flush=True)
    return emit_text


def _fresh_gateway(state_dir: Path) -> Gateway:
    store = StateStore(state_dir)
    store.reset()
    return Gateway.fresh(store)


def cmd_replay(args: argparse.Namespace) -> int:
    out_fmt = args.format
    base = Path(args.state_dir)
    paths: list[Path] = []
    for token in args.files:
        if token == "-":
            paths.append(Path("-"))
        else:
            p = Path(token)
            if not p.exists():
                print(f"文件不存在：{p}", file=sys.stderr)
                return 2
            paths.append(p)

    rc = 0
    for path in paths:
        if path == Path("-"):
            rows = load_jsonl_lines(sys.stdin)
            state_dir = base / "stdin"
            title = "<stdin>"
        else:
            text = path.read_text(encoding="utf-8")
            rows = load_jsonl_lines(text.splitlines())
            state_dir = base / path.stem
            title = str(path)
        gw = _fresh_gateway(state_dir)
        if out_fmt == "text":
            print("#" * 80)
            print(f"# 回放场景：{title}（{len(rows)} 条消息，状态目录 {state_dir}）")
            print("#" * 80)
        gw = run_records(gw, rows, emit=_emit_factory(out_fmt))
        if out_fmt == "text":
            overview = gw.overview()
            for line in render_report("overview_report", overview):
                print(line)
            print(f"\n状态已持久化，可用 inspect 离线核对：--state-dir {state_dir} --all")
    return rc


def cmd_stream(args: argparse.Namespace) -> int:
    """持续接收 stdin 上的 JSONL 消息；进程重启后重新加载 state。"""
    store = StateStore(args.state_dir)
    gw = Gateway.load(store) if store.path.exists() else Gateway.fresh(store)
    emit = _emit_factory(args.format)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(json.dumps({"type": "parse_error", "error": str(exc), "raw": raw},
                             ensure_ascii=False), flush=True)
            continue
        gw = run_records(gw, [row], emit=emit)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    store = StateStore(args.state_dir)
    if not store.path.exists():
        print(f"状态文件不存在：{store.path}", file=sys.stderr)
        return 2
    gw = Gateway.load(store)
    if args.uri:
        kind, report = "uri_report", gw.inspect_uri(args.uri)
    elif args.edit:
        kind, report = "edit_report", gw.inspect_edit(args.edit)
    elif args.request:
        kind, report = "request_report", gw.inspect_request(args.request)
    else:
        kind, report = "overview_report", gw.overview()

    if args.format == "json":
        print(json.dumps({"report_kind": kind, "report": report}, ensure_ascii=False, indent=2))
    else:
        print(f"状态目录：{store.dir}（boot={gw.state.boot} clock={gw.state.clock}）")
        for line in render_report(kind, report):
            print(line)
    return 0


def cmd_verdict(args: argparse.Namespace) -> int:
    from .verdict import build_verdict

    path = Path(args.file)
    if not path.exists():
        print(f"文件不存在：{path}", file=sys.stderr)
        return 2
    rows = load_jsonl_lines(path.read_text(encoding="utf-8").splitlines())
    state_dir = Path(args.state_dir) / path.stem
    gw = _fresh_gateway(state_dir)
    gw = run_records(gw, rows)
    verdict = build_verdict(gw, scenario=str(path))
    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    run_demo(args.state_dir)
    return 0


def cmd_workbench(args: argparse.Namespace) -> int:
    from .interactive import run_repl

    return run_repl(Path(args.state_dir))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cachegateway",
        description="回放目录的条件缓存网关：变体隔离 / 成组失效 / 304 精确绑定 / 重启核对",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_replay = sub.add_parser("replay", help="回放一个或多个 JSONL 场景文件（每个文件独立状态）")
    p_replay.add_argument("files", nargs="+", help="JSONL 文件路径，- 表示 stdin")
    p_replay.add_argument("--state-dir", default=".gateway-state/replay")
    p_replay.add_argument("--format", choices=["text", "json"], default="text")
    p_replay.set_defaults(func=cmd_replay)

    p_stream = sub.add_parser("stream", help="持续从 stdin 读取 JSONL 消息")
    p_stream.add_argument("--state-dir", default=".gateway-state/live")
    p_stream.add_argument("--format", choices=["text", "json"], default="json")
    p_stream.set_defaults(func=cmd_stream)

    p_inspect = sub.add_parser("inspect", help="离线读取持久化状态并检查")
    p_inspect.add_argument("--state-dir", default=".gateway-state/live")
    target = p_inspect.add_mutually_exclusive_group()
    target.add_argument("--uri")
    target.add_argument("--edit")
    target.add_argument("--request")
    target.add_argument("--all", action="store_true")
    p_inspect.add_argument("--format", choices=["text", "json"], default="text")
    p_inspect.set_defaults(func=cmd_inspect)

    p_verdict = sub.add_parser(
        "verdict", help="跑完单个场景文件，输出每个请求/每次编辑的最终结论 JSON"
    )
    p_verdict.add_argument("file")
    p_verdict.add_argument("--state-dir", default=".gateway-state/verdict")
    p_verdict.set_defaults(func=cmd_verdict)

    p_demo = sub.add_parser("demo", help="本地合成目录+源站+工作台端到端演练")
    p_demo.add_argument("--state-dir", default=".gateway-state/demo")
    p_demo.set_defaults(func=cmd_demo)

    p_wb = sub.add_parser("workbench", help="交互式工作台（retry / allow-stale / inspect）")
    p_wb.add_argument("--state-dir", default=".gateway-state/workbench")
    p_wb.set_defaults(func=cmd_workbench)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
