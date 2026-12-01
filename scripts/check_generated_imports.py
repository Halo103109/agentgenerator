#!/usr/bin/env python
"""生成包 import 白名单 CI 门禁。

用法::

    python scripts/check_generated_imports.py generated/cpic_claim_assistant      # 扫描已编译的 Bot 目录或 agent/ 目录
    python scripts/check_generated_imports.py --compile-sample cpic                # 现场编译内置样例后扫描
    python scripts/check_generated_imports.py --compile-sample cpic --self-test    # 另外注入违规导入，验证门禁本身有效
    python scripts/check_generated_imports.py <dir> --extras persist,otel          # 显式放行可选 extra 依赖

规则见 ``agentgenerator/compiler/import_guard.py``（生成包 tests/_import_guard.py 是同一份源码）。
违规逐行输出 ``文件路径:行号: 原因``，存在违规时退出码为 1。
"""
from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agentgenerator.compiler.import_guard import allowed_roots, check_package, format_violations  # noqa: E402

# 自检用的违规注入：(写入的代码, 期望报出的原因关键字)
SELF_TEST_INJECTIONS = [
    ("import agentgenerator.llm\n", "私有导入"),
    ("from agentgenerator import compiler\n", "私有导入"),
    ("import requests\n", "非白名单依赖"),
    ("import fastapi\n", "非白名单依赖"),
    ("import importlib\n", "动态导入"),
    ("from importlib import import_module\n", "动态导入"),
    ("_os = __import__('os')\n", "__import__"),
    ("eval('1 + 1')\n", "eval"),
    ("exec('x = 1')\n", "exec"),
    ("_c = compile('1', '<s>', 'eval')\n", "compile"),
]


def _self_test(bot_dir: Path, extras: list[str]) -> list[str]:
    """逐条往 agent/ 注入违规代码，确认每条都被拦下并定位到注入的文件与行号。返回失败描述。"""
    failures: list[str] = []
    for code, keyword in SELF_TEST_INJECTIONS:
        with tempfile.TemporaryDirectory(prefix="import-guard-selftest-") as tmp:
            copy = Path(tmp) / "bot"
            shutil.copytree(bot_dir / "agent", copy / "agent", ignore=shutil.ignore_patterns("__pycache__"))
            target = copy / "agent" / "custom" / "injected.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('"""自检注入"""\n' + code, encoding="utf-8")
            hits = [v for v in check_package(copy, extras) if v.path == str(target) and v.line == 2]
            if not any(keyword in v.reason for v in hits):
                failures.append(f"未拦下注入 {code.strip()!r}（期望原因含 {keyword!r}）")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成包 import 白名单门禁")
    parser.add_argument("paths", nargs="*", help="Bot 目录（含 agent/）或 agent/ 目录")
    parser.add_argument("--compile-sample", choices=["cpic"], help="现场编译内置样例后扫描")
    parser.add_argument("--extras", default="", help="逗号分隔的可选 extras：persist,schema,otel,mcp")
    parser.add_argument("--self-test", action="store_true", help="注入非白名单导入，验证门禁会拦下（需配合 --compile-sample）")
    args = parser.parse_args(argv)
    extras = [e for e in args.extras.split(",") if e.strip()]
    try:
        allowed_roots(extras)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.paths and not args.compile_sample:
        parser.error("请给出要扫描的目录，或使用 --compile-sample cpic")

    with tempfile.TemporaryDirectory(prefix="import-guard-") as tmp:
        targets = [Path(p) for p in args.paths]
        if args.compile_sample:
            from agentgenerator.samples import compile_sample

            targets.append(compile_sample(args.compile_sample, Path(tmp) / "generated").output_dir)
        status = 0
        for target in targets:
            violations = check_package(target, extras)
            if violations:
                print(format_violations(violations))
                print(f"FAIL {target}: {len(violations)} 处非白名单导入", file=sys.stderr)
                status = 1
            else:
                print(f"OK   {target}: import 白名单检查通过")
        if args.self_test:
            if not args.compile_sample:
                parser.error("--self-test 需要配合 --compile-sample")
            failures = _self_test(targets[-1], extras)
            for f in failures:
                print(f"SELF-TEST FAIL: {f}", file=sys.stderr)
            if failures:
                status = 1
            else:
                print(f"OK   自检：{len(SELF_TEST_INJECTIONS)} 类违规注入全部被拦下")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
