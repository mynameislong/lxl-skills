#!/usr/bin/env python3
"""Aggregate regression test runner for lxl-skills."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def collect_tests() -> list:
    from tests import (
        test_checkpoint,
        test_consistency,
        test_http_suite,
        test_install,
        test_service_verify,
    )
    return [
        *test_consistency.TESTS,
        *test_checkpoint.TESTS,
        *test_http_suite.TESTS,
        *test_service_verify.TESTS,
        *test_install.TESTS,
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run lxl-skills regression tests.")
    parser.add_argument(
        "-k",
        dest="filters",
        action="append",
        default=[],
        help="Only run tests whose name contains the given case-insensitive substring (repeatable).",
    )
    args = parser.parse_args(argv)
    # Windows CI 默认 cp1252，打印中文失败信息会二次崩溃并掩盖真因。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    tests = collect_tests()
    if args.filters:
        needles = [item.lower() for item in args.filters]
        tests = [fn for fn in tests if any(needle in fn.__name__.lower() for needle in needles)]
        if not tests:
            print(f"NO TESTS MATCHED: {args.filters}")
            return 2

    failed = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {test.__name__}: {exc}")
    if failed:
        raise SystemExit(1)
    print(f"PASS {len(tests)} tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
