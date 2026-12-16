"""Run the caller-requirement eval: python -m evals.caller [--gate] [--only R01,R03] [--out PATH]."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from evals.caller.checks import REQUIREMENTS, Requirement
from evals.caller.harness import Harness

HERE = Path(__file__).parent
LEDGER = HERE / "ledger.json"


def run_check(check) -> Optional[str]:
    with tempfile.TemporaryDirectory(prefix="penpal-caller-") as tmp, Harness(Path(tmp)) as h:
        try:
            return check(h)
        except Exception as exc:  # a missing tool or field is a failure with a reason, not a crash
            return f"{type(exc).__name__}: {str(exc)[:160]}"


def run(requirements: tuple[Requirement, ...]) -> list[dict[str, Any]]:
    report = []
    for req in requirements:
        checks = []
        for name, check in req.checks.items():
            started = time.monotonic()
            reason = run_check(check)
            checks.append({"name": name, "passed": reason is None, "reason": reason,
                           "seconds": round(time.monotonic() - started, 2)})
        report.append({"id": req.id, "title": req.title, "proposer": req.proposer, "batch": req.batch,
                       "passed": all(c["passed"] for c in checks), "checks": checks})
    return report


def print_ledger(report: list[dict[str, Any]]) -> None:
    for req in report:
        mark = "✓" if req["passed"] else "✗"
        done = sum(c["passed"] for c in req["checks"])
        print(f"{mark} {req['id']} [第{req['batch']}批] {req['title']}  {done}/{len(req['checks'])}")
        for c in req["checks"]:
            if not c["passed"]:
                print(f"      ✗ {c['name']}: {c['reason']}")
    print(f"\n{sum(r['passed'] for r in report)}/{len(report)} 项需求通过")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.caller")
    ap.add_argument("--gate", action="store_true", help="exit 1 if a requirement in ledger.json fails")
    ap.add_argument("--only", default="", help="comma-separated requirement ids")
    ap.add_argument("--out", default="caller-report.json")
    args = ap.parse_args(argv)
    logging.disable(logging.WARNING)
    try:
        return _main(args)
    finally:
        logging.disable(logging.NOTSET)  # main() is also called from tests; leave logging as it was


def _main(args: argparse.Namespace) -> int:

    wanted = {x.strip() for x in args.only.split(",") if x.strip()}
    reqs = tuple(r for r in REQUIREMENTS if not wanted or r.id in wanted)
    report = run(reqs)
    print_ledger(report)
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.gate:
        return 0
    passing = set(json.loads(LEDGER.read_text(encoding="utf-8"))["passing"])
    unknown = passing - {r.id for r in REQUIREMENTS}
    broken = [r["id"] for r in report if r["id"] in passing and not r["passed"]]
    newly = [r["id"] for r in report if r["id"] not in passing and r["passed"]]
    if unknown:
        print(f"ledger.json lists unknown requirements: {sorted(unknown)}")
    if broken:
        print(f"REGRESSION: {broken} are in ledger.json but fail")
    if newly:
        print(f"note: {newly} now pass; add them to evals/caller/ledger.json")
    return 1 if broken or unknown else 0


if __name__ == "__main__":
    sys.exit(main())
