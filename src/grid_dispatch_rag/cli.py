from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from grid_dispatch_rag.config import load_runtime_config
from grid_dispatch_rag.pipeline import GridDispatchRagPipeline
from grid_dispatch_rag.server import create_server


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grid-dispatch-rag",
        description="配网倒闸规程多轮对话检索与权限-版本失效校验 CLI",
    )
    parser.add_argument("--config-dir", default=None, help="配置目录路径（默认 configs/）")
    parser.add_argument("--data-dir", default=None, help="运行时 SQLite 与导出目录")
    parser.add_argument("--db-path", default=None, help="显式指定 SQLite 数据库文件路径")
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_normal = subparsers.add_parser("demo-normal", help="运行正常多轮倒闸问答与规程升版重检演练")
    demo_normal.add_argument("--sample-dir", default=str(_default_sample_dir()))

    demo_dirty = subparsers.add_parser("demo-dirty", help="运行脏数据与异常对抗校验演练")
    demo_dirty.add_argument("--sample-dir", default=str(_default_sample_dir()))

    demo_handover = subparsers.add_parser(
        "demo-handover", aliases=["handover-demo"], help="运行值班交接单导出/幂等/换版还原全链路演练"
    )
    demo_handover.add_argument("--sample-dir", default=str(_default_sample_dir()))

    ask_cmd = subparsers.add_parser("ask", help="向指定会话发起单轮配网倒闸规程问答")
    ask_cmd.add_argument("--session-id", required=True)
    ask_cmd.add_argument("--operator-id", required=True)
    ask_cmd.add_argument("--substation-id", required=True)
    ask_cmd.add_argument("--query", required=True)
    ask_cmd.add_argument("--as-of", default=None)
    ask_cmd.add_argument("--bootstrap-sample-dir", default=None)

    export_cmd = subparsers.add_parser("export-journal", help="原子导出问答审计台账 JSON")
    export_cmd.add_argument("--output", required=True)
    export_cmd.add_argument("--session-id", default=None)

    export_handover_cmd = subparsers.add_parser(
        "export-handover",
        aliases=["handover-export", "export_duty_handover"],
        help="从台账导出并签发值班交接单（含接班人权限过滤、前提裁决与幂等签发）",
    )
    export_handover_cmd.add_argument("--successor-id", required=True, help="接班人 operator_id")
    export_handover_cmd.add_argument("--exporter-id", default="OP-SHIFT-OUTGOING", help="交班人 operator_id")
    export_handover_cmd.add_argument("--successor-role", default=None)
    export_handover_cmd.add_argument("--session-id", default=None)
    export_handover_cmd.add_argument("--session-ids", default=None, help="逗号分隔的多个会话 ID")
    export_handover_cmd.add_argument("--substation-id", default=None)
    export_handover_cmd.add_argument("--operator-id", default=None, help="按台账答复值班员过滤")
    export_handover_cmd.add_argument("--as-of", default=None, help="裁决基准时刻 ISO-8601")
    export_handover_cmd.add_argument("--idempotency-key", default=None, help="幂等键；重试必须复用同一键")
    export_handover_cmd.add_argument("--handover-id", default=None)
    export_handover_cmd.add_argument("--output", default=None, help="交接单 JSON 落盘路径（可选）")
    export_handover_cmd.add_argument("--markdown-output", default=None, help="中文 Markdown 交接单落盘路径（可选）")
    export_handover_cmd.add_argument("--revoke-rule", action="append", default=[], help="导出期间收回的 ACL 规则 ID，可重复")
    export_handover_cmd.add_argument(
        "--revoke-all-successor-rules",
        action="store_true",
        help="导出期间收回该接班人名下全部有效 ACL 规则",
    )
    export_handover_cmd.add_argument("--bootstrap-sample-dir", default=None, help="先装载样例权限/规程/前提")
    export_handover_cmd.add_argument(
        "--markdown", action="store_true", help="标准输出改为打印中文 Markdown 交接单"
    )

    review_handover_cmd = subparsers.add_parser(
        "review-handover",
        aliases=["handover-review", "restore-handover"],
        help="规程换版后，由有权复核人还原交接单签发时冻结的引证",
    )
    review_handover_cmd.add_argument("--handover-id", required=True)
    review_handover_cmd.add_argument("--reviewer-id", required=True)

    serve_cmd = subparsers.add_parser("serve", help="启动纯标准库 HTTP API 服务")
    serve_cmd.add_argument("--host", default="0.0.0.0")
    serve_cmd.add_argument("--port", type=int, default=8000)
    serve_cmd.add_argument("--sample-dir", default=str(_default_sample_dir()))

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_runtime_config(
        config_dir=args.config_dir,
        data_dir=args.data_dir,
        db_path=args.db_path,
    )

    if args.command == "demo-normal":
        pipeline = GridDispatchRagPipeline(config=config)
        output = pipeline.run_normal_demo(args.sample_dir)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "demo-dirty":
        pipeline = GridDispatchRagPipeline(config=config)
        output = pipeline.run_dirty_demo(args.sample_dir)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command in ("demo-handover", "handover-demo"):
        pipeline = GridDispatchRagPipeline(config=config)
        output = pipeline.run_handover_demo(args.sample_dir)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ask":
        pipeline = GridDispatchRagPipeline(config=config)
        if args.bootstrap_sample_dir:
            pipeline.bootstrap_from_sample_dir(args.bootstrap_sample_dir)
        result = pipeline.ask_turn(
            session_id=args.session_id,
            operator_id=args.operator_id,
            substation_id=args.substation_id,
            query=args.query,
            as_of=args.as_of,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-journal":
        pipeline = GridDispatchRagPipeline(config=config)
        manifest = pipeline.journal.export_atomic_json(args.output, session_id=args.session_id)
        print(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command in ("export-handover", "handover-export", "export_duty_handover"):
        pipeline = GridDispatchRagPipeline(config=config)
        if args.bootstrap_sample_dir:
            pipeline.bootstrap_from_sample_dir(args.bootstrap_sample_dir)
        session_ids = (
            [item.strip() for item in args.session_ids.split(",") if item.strip()]
            if args.session_ids
            else ()
        )
        request = {
            "successor_operator_id": args.successor_id,
            "exporter_operator_id": args.exporter_id,
            "successor_role": args.successor_role,
            "session_id": args.session_id,
            "session_ids": session_ids,
            "substation_id": args.substation_id,
            "answering_operator_id": args.operator_id,
            "as_of": args.as_of,
            "idempotency_key": args.idempotency_key,
            "handover_id": args.handover_id,
            "revoke_successor_rule_ids": args.revoke_rule,
            "revoke_all_successor_rules": bool(args.revoke_all_successor_rules),
        }
        sheet = pipeline.handover_service.export_handover(request)
        if args.output:
            pipeline.handover_service.write_sheet_json(sheet, args.output)
        if args.markdown_output:
            md_path = Path(args.markdown_output)
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(pipeline.handover_service.render_markdown(sheet), encoding="utf-8")
        if args.markdown:
            print(pipeline.handover_service.render_markdown(sheet))
        else:
            print(json.dumps(sheet.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command in ("review-handover", "handover-review", "restore-handover"):
        pipeline = GridDispatchRagPipeline(config=config)
        reconstruction = pipeline.handover_service.reconstruct_citations(
            args.handover_id, reviewer_operator_id=args.reviewer_id
        )
        print(json.dumps(reconstruction.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        httpd = create_server(
            host=args.host,
            port=args.port,
            config=config,
            sample_dir=args.sample_dir,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    parser.print_help(sys.stderr)
    return 2
