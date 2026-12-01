#!/usr/bin/env python
"""离线纠错率审计：对比“导入初始 Spec 快照”与“发布版 spec.yaml”的节点 / 边结构变更比例。

输入方式（三选一）::

    python scripts/audit_correction_rate.py --initial initial.yaml --published generated/<bot>/spec.yaml
    python scripts/audit_correction_rate.py --workflow upstream.json --published generated/<bot>/spec.yaml
    python scripts/audit_correction_rate.py --spec-store .agentgenerator/specs --bot <bot> [--from-rev 1] [--to-rev 5]
    python scripts/audit_correction_rate.py --sample cpic        # 内置样例：上游 JSON 初始导入 vs 完整装配 Spec

可选 ``--annotations review.yaml``（人工抽查：upstream_error / business_change）与 ``--format markdown|json``。
口径说明见 ``agentgenerator/correction_audit.py``。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agentgenerator.correction_audit import audit_specs, load_annotations, load_spec_file, render_markdown  # noqa: E402


def _load_inputs(args: argparse.Namespace, parser: argparse.ArgumentParser):
    if args.sample:
        from agentgenerator.samples import build_sample_spec
        return (build_sample_spec(args.sample, assembled=False), build_sample_spec(args.sample),
                f"样例 {args.sample}：上游初始导入 vs 完整装配")
    if args.spec_store:
        if not args.bot:
            parser.error("--spec-store 需要同时给出 --bot")
        from agentgenerator.spec_store import SpecStore
        store = SpecStore(args.spec_store)
        versions = store.list_versions(args.bot)
        if not versions:
            parser.error(f"版本库中没有 Bot {args.bot} 的版本")
        first, last = args.from_rev or versions[0].revision, args.to_rev or versions[-1].revision
        return store.load(args.bot, first), store.load(args.bot, last), f"{args.bot}：v{first} → v{last}"
    if not args.published:
        parser.error("需要 --published（配合 --initial 或 --workflow），或使用 --spec-store / --sample")
    if args.workflow:
        from agentgenerator.importer import import_workflow_json
        from agentgenerator.ir_to_spec import ir_to_spec
        initial, label = ir_to_spec(import_workflow_json(args.workflow)), f"上游 {Path(args.workflow).name} 初始导入"
    elif args.initial:
        initial, label = load_spec_file(args.initial), Path(args.initial).name
    else:
        parser.error("需要 --initial 或 --workflow 作为基线")
    return initial, load_spec_file(args.published), f"{label} → {Path(args.published).name}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线纠错率审计（节点 / 边结构变更比例）")
    parser.add_argument("--initial", help="导入初始 Spec 快照（yaml / json）")
    parser.add_argument("--workflow", help="上游原生 JSON：内部导入生成初始 Spec 快照")
    parser.add_argument("--published", help="发布版 spec.yaml / json")
    parser.add_argument("--spec-store", help="Spec 版本库目录（对比某 Bot 的首版与最新版）")
    parser.add_argument("--bot", help="与 --spec-store 配合的 Bot 名")
    parser.add_argument("--from-rev", type=int, help="起始版本号（默认首版）")
    parser.add_argument("--to-rev", type=int, help="目标版本号（默认最新版）")
    parser.add_argument("--sample", choices=["cpic"], help="内置样例的初始导入 vs 完整装配")
    parser.add_argument("--annotations", help="人工抽查标注（yaml / json）")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    args = parser.parse_args(argv)
    initial, published, label = _load_inputs(args, parser)
    report = audit_specs(initial, published, load_annotations(args.annotations) if args.annotations else None)
    print(report.to_json() if args.format == "json" else render_markdown(report, title=f"离线纠错率审计 —— {label}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
