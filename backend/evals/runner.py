"""One-command automated evaluation runner for OpsLedger.

Usage:
    python -m backend.evals.runner
    python -m backend.evals.runner --mode llm     # optional live Gemini API evals

Generates both JSON and readable Markdown reports under backend/evals/reports/.
Uses isolated temporary SQLite databases seeded deterministically per test case.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from backend.config import BASE_DIR
from backend.database.seed import seed_db
from backend.evals.cases import FIXED_REF_DATE, EvalResult, build_eval_cases


def run_suite(mode: str = "deterministic") -> dict[str, object]:
    use_llm = mode == "llm"
    cases = build_eval_cases()
    results: list[EvalResult] = []

    with tempfile.TemporaryDirectory(prefix="opsledger_eval_") as tmp:
        tmp_dir = Path(tmp)
        for case in cases:
            db_path = tmp_dir / f"{case.case_id}.db"
            seed_db(db_path=db_path, reference_date=FIXED_REF_DATE)
            t0 = time.perf_counter()
            try:
                passed, detail = case.fn(db_path, use_llm)
            except Exception as exc:
                passed, detail = False, f"Exception: {type(exc).__name__}: {exc}"
            dt = round((time.perf_counter() - t0) * 1000, 2)
            results.append(
                EvalResult(
                    case_id=case.case_id,
                    group=case.group,
                    name=case.name,
                    mandatory=case.mandatory,
                    passed=bool(passed),
                    detail=detail,
                    duration_ms=dt,
                )
            )

    group_stats: dict[str, dict[str, int | float]] = {}
    grouped = defaultdict(list)
    for r in results:
        grouped[r.group].append(r)

    for grp, items in grouped.items():
        m_items = [x for x in items if x.mandatory]
        group_stats[grp] = {
            "total": len(items),
            "passed": sum(1 for x in items if x.passed),
            "pass_rate_pct": round(100.0 * sum(1 for x in items if x.passed) / max(len(items), 1), 1),
            "mandatory_total": len(m_items),
            "mandatory_passed": sum(1 for x in m_items if x.passed),
            "mandatory_pass_rate_pct": round(100.0 * sum(1 for x in m_items if x.passed) / max(len(m_items), 1), 1),
        }

    mandatory_all = [r for r in results if r.mandatory]
    summary = {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "mode": mode,
        "reference_date": FIXED_REF_DATE.isoformat(),
        "total_cases": len(results),
        "total_passed": sum(1 for r in results if r.passed),
        "overall_pass_rate_pct": round(100.0 * sum(1 for r in results if r.passed) / max(len(results), 1), 1),
        "mandatory_cases": len(mandatory_all),
        "mandatory_passed": sum(1 for r in mandatory_all if r.passed),
        "mandatory_pass_rate_pct": round(100.0 * sum(1 for r in mandatory_all if r.passed) / max(len(mandatory_all), 1), 1),
        "groups": group_stats,
        "results": [
            {
                "case_id": r.case_id,
                "group": r.group,
                "name": r.name,
                "mandatory": r.mandatory,
                "passed": r.passed,
                "detail": r.detail,
                "duration_ms": r.duration_ms,
            }
            for r in results
        ],
    }

    report_dir = BASE_DIR / "backend" / "evals" / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "eval_report.json"
    md_path = report_dir / "eval_report.md"

    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    md_lines = [
        "# OpsLedger Automated Evaluation Report",
        "",
        f"- **Generated:** {summary['generated_at']}",
        f"- **Mode:** `{mode}` ({'Real Gemini LLM + deterministic rules' if use_llm else 'Deterministic local agent + isolated SQLite DB'})",
        f"- **Reference Date:** `{FIXED_REF_DATE.isoformat()}`",
        f"- **Mandatory ({summary['mandatory_cases']} core):** **{summary['mandatory_passed']}/{summary['mandatory_cases']} ({summary['mandatory_pass_rate_pct']}%)**",
        f"- **Full Suite ({summary['total_cases']} cases):** **{summary['total_passed']}/{summary['total_cases']} ({summary['overall_pass_rate_pct']}%)**",
        "",
        "## Group-Wise Pass Rates",
        "",
        "| Group | Mandatory Passed | Full Suite Passed | Pass Rate |",
        "|---|---:|---:|---:|",
    ]
    for grp, st in group_stats.items():
        md_lines.append(
            f"| {grp} | {st['mandatory_passed']}/{st['mandatory_total']} ({st['mandatory_pass_rate_pct']}%) "
            f"| {st['passed']}/{st['total']} | **{st['pass_rate_pct']}%** |"
        )
    md_lines.extend(["", "## Detailed Results", "", "| ID | Tier | Group | Test Name | Status | ms | Evidence |", "|---|---|---|---|---|---:|---|"])
    for r in results:
        tier = "Mandatory" if r.mandatory else "Extended"
        badge = "PASS" if r.passed else "**FAIL**"
        clean_detail = str(r.detail).replace("|", "/")
        md_lines.append(f"| `{r.case_id}` | {tier} | {r.group} | {r.name} | {badge} | {r.duration_ms} | {clean_detail} |")

    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OpsLedger automated evaluation suite.")
    parser.add_argument("--mode", choices=["deterministic", "llm"], default="deterministic")
    args = parser.parse_args()

    summary = run_suite(mode=args.mode)
    print(f"\nOpsLedger Evaluation Summary (mode={args.mode})")
    print(f"  Mandatory: {summary['mandatory_passed']}/{summary['mandatory_cases']} ({summary['mandatory_pass_rate_pct']}%)")
    print(f"  Full Suite: {summary['total_passed']}/{summary['total_cases']} ({summary['overall_pass_rate_pct']}%)")
    print("\nGroup-wise pass rates:")
    for grp, st in summary["groups"].items():  # type: ignore[union-attr]
        print(f"  - {grp}: mandatory {st['mandatory_passed']}/{st['mandatory_total']} | full {st['passed']}/{st['total']} ({st['pass_rate_pct']}%)")
    failures = [r for r in summary["results"] if not r["passed"]]  # type: ignore[union-attr]
    if failures:
        print("\nFailures:")
        for f in failures:
            print(f"  [FAIL] {f['case_id']} {f['name']}: {f['detail']}")
        return 1
    print("\nReport written to backend/evals/reports/eval_report.md and eval_report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
