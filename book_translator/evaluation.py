from __future__ import annotations

import json
from pathlib import Path

from .agents import QAAgent


def run_evaluation(cases_path: Path, output_path: Path) -> dict[str, object]:
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    results: list[dict[str, object]] = []
    for case in cases:
        issues = QAAgent.deterministic_issues(case["source"], case["translation"])
        expected = case.get("expected_issues", [])
        passed = all(any(marker in issue for issue in issues) for marker in expected)
        if not expected:
            passed = not issues
        results.append({"id": case["id"], "passed": passed, "issues": issues})
    passed_count = sum(bool(result["passed"]) for result in results)
    report = {
        "suite": cases_path.name,
        "cases": len(results),
        "passed": passed_count,
        "failed": len(results) - passed_count,
        "pass_rate": passed_count / len(results) if results else 0.0,
        "results": results,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
