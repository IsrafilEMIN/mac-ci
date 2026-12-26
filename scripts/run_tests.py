#!/usr/bin/env python3
import argparse
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(root, *, pattern="test*.py", stream=None):
    root = Path(root).resolve()
    tests = root / "tests"
    stream = sys.stderr if stream is None else stream
    if not tests.is_dir():
        print("error: tests directory not found", file=stream)
        return {"planned": 0, "passed": 0, "failed": 0}, False
    loader = unittest.TestLoader()
    root_text = str(root)
    added = root_text not in sys.path
    if added:
        sys.path.insert(0, root_text)
    try:
        suite = loader.discover(str(tests), pattern=pattern, top_level_dir=root_text)
        runner = unittest.TextTestRunner(stream=stream, verbosity=2)
        result = runner.run(suite)
    except Exception as exc:
        print(f"error: discovery failed: {type(exc).__name__}: {exc}", file=stream)
        return {"planned": 0, "passed": 0, "failed": 0}, False
    finally:
        if added:
            try:
                sys.path.remove(root_text)
            except ValueError:
                pass
    failed = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
    skipped = len(result.skipped) + len(result.expectedFailures)
    planned = result.testsRun - skipped
    passed = max(0, planned - failed)
    counts = {"planned": planned, "passed": passed, "failed": failed}
    ok = (
        result.wasSuccessful()
        and not result.unexpectedSuccesses
        and planned > 0
        and failed == 0
    )
    return counts, ok


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="run_tests.py",
        description="Run discovered unittest tests and emit the mac-ci result JSON.",
    )
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)
    counts, ok = run(Path(args.root))
    target = os.environ.get("MAC_CI_RESULT")
    if target:
        try:
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(counts) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write MAC_CI_RESULT: {exc}", file=sys.stderr)
            ok = False
    print(json.dumps(counts), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
