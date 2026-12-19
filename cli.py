"""Unified PA entry point for workspace commands and DSH host sidecar."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("attach", "detach"):
        command = commands.add_parser(name)
        command.add_argument("harness", choices=("dsh",))
        command.add_argument("workspace", type=Path)
        if name == "attach":
            command.add_argument("--takeover", action="store_true")

    commands.add_parser("init").add_argument("workspace", type=Path)
    doctor = commands.add_parser("doctor")
    doctor.add_argument("workspace", type=Path)
    doctor.add_argument("--json", action="store_true")
    memory = commands.add_parser("memory").add_subparsers(dest="action", required=True)
    search = memory.add_parser("search")
    search.add_argument("workspace", type=Path)
    search.add_argument("query")
    search.add_argument("--top-k", type=int, default=8)
    search.add_argument("--side", choices=("all", "user", "self", "knowledge"), default="all")
    search.add_argument("--json", action="store_true")
    memory.add_parser("rebuild-index").add_argument("workspace", type=Path)
    warm = memory.add_parser("warm-vectors")
    warm.add_argument("workspace", type=Path)
    warm.add_argument("--batches", type=int, default=16, help="chunk batches embedded per round (1-64)")
    list_cmd = memory.add_parser("list")
    list_cmd.add_argument("workspace", type=Path)
    list_cmd.add_argument("--limit", type=int, default=20)
    list_cmd.add_argument("--cursor")
    list_cmd.add_argument("--include-superseded", action="store_true")
    list_cmd.add_argument("--side", choices=("all", "user", "self", "knowledge"), default="all")
    get_cmd = memory.add_parser("get")
    get_cmd.add_argument("workspace", type=Path)
    get_cmd.add_argument("ids", nargs="+")
    get_cmd.add_argument("--max-chars", type=int, default=16000)
    get_cmd.add_argument("--char-offset", type=int, default=0)
    snap = memory.add_parser("snapshot")
    snap.add_argument("workspace", type=Path)
    snap.add_argument("--label", default="")
    memory.add_parser("snapshots").add_argument("workspace", type=Path)
    restore = memory.add_parser("restore-snapshot")
    restore.add_argument("workspace", type=Path)
    restore.add_argument("snapshot_id")
    restore.add_argument("--target", type=Path, required=True)

    distill = commands.add_parser("distill").add_subparsers(dest="action", required=True)
    run = distill.add_parser("run")
    for flag in ("input", "target", "work"):
        run.add_argument(f"--{flag}", type=Path, required=True)
    run.add_argument("--backend", choices=("openai",), default="openai")
    run.add_argument("--mode", choices=("incremental", "rebuild"), default="incremental")
    run.add_argument("--model")
    run.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    run.add_argument("--force", action="store_true")
    run.add_argument("--export-only", action="store_true")
    import_result = distill.add_parser("import")
    import_result.add_argument("--work", type=Path, required=True)
    import_result.add_argument("--result", type=Path, required=True)
    distill.add_parser("apply").add_argument("--work", type=Path, required=True)

    harness = commands.add_parser("harness").add_subparsers(dest="harness", required=True)
    dsh_actions = harness.add_parser("dsh").add_subparsers(dest="action", required=True)
    dsh_actions.add_parser("sidecar").add_argument("workspace", type=Path)
    return parser


def _distill(args) -> None:
    from pa.persona import distill

    if args.action == "import":
        print(distill.import_result(args.work, args.result))
    elif args.action == "apply":
        print(distill.apply_draft(args.work))
    else:
        backend = None
        if not args.export_only:
            from pa.core.providers import OpenAILLMBackend
            backend = OpenAILLMBackend(os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                                      os.environ.get("OPENAI_API_KEY"))
        model = args.model or os.environ.get("OPENAI_MODEL") or "gpt-4.1-mini"
        print(distill.run(args.input, args.target, args.work, model=model,
                          effort=args.effort, force=args.force, export_only=args.export_only,
                          mode=args.mode, backend=backend))


def _host(args) -> int:
    from pa.harnesses.dsh.sidecar import SidecarServer
    if args.action == "sidecar":
        SidecarServer(args.workspace).serve()
    return 0


def _ops(args) -> None:
    from pa.harnesses import ops

    if args.command == "init":
        print(ops.init_workspace(args.workspace))
    elif args.command == "doctor":
        report = ops.doctor(args.workspace)
        print(json.dumps(report, indent=2) if args.json else ops.format_doctor(report))
    elif args.action == "rebuild-index":
        print(json.dumps(ops.memory_rebuild_index(args.workspace), ensure_ascii=False))
    elif args.action == "warm-vectors":
        print(json.dumps(ops.memory_warm_vectors(args.workspace, max_batches=args.batches), ensure_ascii=False))
    elif args.action == "list":
        from pa.memory import maintenance
        print(json.dumps(maintenance.list_entries(
            args.workspace,
            limit=args.limit,
            cursor=args.cursor,
            include_superseded=args.include_superseded,
            side=args.side,
        ), ensure_ascii=False))
    elif args.action == "get":
        from pa.memory import maintenance
        print(json.dumps(maintenance.get_entries(
            args.workspace,
            args.ids,
            max_chars=args.max_chars,
            char_offset=args.char_offset,
        ), ensure_ascii=False))
    elif args.action == "snapshot":
        from pa.memory import maintenance
        print(json.dumps(maintenance.create_snapshot(args.workspace, label=args.label), ensure_ascii=False))
    elif args.action == "snapshots":
        from pa.memory import maintenance
        print(json.dumps(maintenance.list_snapshots(args.workspace), ensure_ascii=False))
    elif args.action == "restore-snapshot":
        from pa.memory import maintenance
        print(json.dumps(maintenance.restore_snapshot(args.workspace, args.snapshot_id, args.target), ensure_ascii=False))
    else:
        hits = ops.memory_search(args.workspace, args.query, top_k=args.top_k, side=args.side)
        if args.json:
            print(json.dumps(hits, indent=2))
        elif not hits:
            print("No matching memories.")
        else:
            for hit in hits:
                sources = ", ".join(hit["match_sources"])
                print(f"{hit['id']} {hit['occurred_at']} {hit['title']} ({hit['score']:.3f}; {sources})")
                print(hit["content"])


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "distill":
            _distill(args)
        elif args.command in ("init", "doctor", "memory"):
            _ops(args)
        elif args.command == "harness":
            return _host(args)
        elif args.command in ("attach", "detach"):
            from pa.harnesses.dsh.attach import DshHarness
            adapter = DshHarness()
            if args.command == "attach":
                print(adapter.attach(args.workspace, takeover=args.takeover))
            else:
                adapter.detach(args.workspace)
    except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"PA: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
