from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[3]
for p in (BACKEND_DIR, BACKEND_DIR / "apps" / "api", BACKEND_DIR / "packages" / "schemas"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from services.evidence import EvidenceEngine  # noqa: E402
from workers.analysis import AnalysisPipeline  # noqa: E402

HERE = Path(__file__).parent
EVAL_DIR = HERE.parent


def _ratio(num: int, den: int) -> float:
    return num / den if den else 1.0


def evaluate_manifest(manifest_path: Path) -> dict[str, Any]:
    """Evaluate ChangeTrace against an external held-out customer repository manifest."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest if isinstance(manifest, list) else manifest.get("repositories", [])
    rows: list[dict[str, Any]] = []
    durations: list[float] = []
    totals = {
        "scenarios": 0,
        "impact_tp": 0,
        "impact_found": 0,
        "impact_expected": 0,
        "decision_matches": 0,
        "decision_total": 0,
        "unsupported": 0,
        "claims": 0,
        "valid_evidence": 0,
        "evidence_items": 0,
    }

    for entry in entries:
        repo_path = Path(entry["repo_path"])
        if not repo_path.is_absolute():
            repo_path = (manifest_path.parent / repo_path).resolve()
        if not repo_path.exists():
            raise FileNotFoundError(f"Held-out repository path not found: {repo_path}")

        for scenario in entry.get("scenarios", []):
            totals["scenarios"] += 1
            t0 = time.perf_counter()
            result = AnalysisPipeline().run(
                repo_path,
                scenario["change_request"],
                proposed_diff=scenario.get("diff"),
            )
            dur = time.perf_counter() - t0
            durations.append(dur)

            found_files = {c.location.file for c in result.components}
            expected_files = set(scenario.get("expected_impacted_files", []))
            impact_tp = len(found_files & expected_files)
            totals["impact_tp"] += impact_tp
            totals["impact_found"] += len(found_files)
            totals["impact_expected"] += len(expected_files)

            expected_decision = scenario.get("expected_decision")
            decision_matched = True
            if expected_decision:
                totals["decision_total"] += 1
                decision_matched = result.decision.status.value == expected_decision
                if decision_matched:
                    totals["decision_matches"] += 1

            ev_by_id = {e.id: e for e in result.evidence}
            unsupported = sum(
                not r.evidence
                or any(eid not in ev_by_id for eid in r.evidence)
                or not any(
                    EvidenceEngine.supports_claim(ev_by_id[eid], r.claim)
                    for eid in r.evidence
                    if eid in ev_by_id
                )
                for r in result.risks
            )
            totals["unsupported"] += unsupported
            totals["claims"] += len(result.risks)
            totals["valid_evidence"] += sum(
                e.status == "VALID" and bool(e.content_hash) for e in result.evidence
            )
            totals["evidence_items"] += len(result.evidence)

            rows.append(
                {
                    "repository": entry.get("name", repo_path.name),
                    "scenario_id": scenario.get("id", f"scenario-{totals['scenarios']}"),
                    "decision": result.decision.status.value,
                    "expected_decision": expected_decision,
                    "decision_matched": decision_matched,
                    "impact_recall": _ratio(impact_tp, len(expected_files)),
                    "duration_seconds": round(dur, 4),
                }
            )

    return {
        "mode": "external_manifest",
        "manifest": str(manifest_path),
        "scenarios": totals["scenarios"],
        "impact_precision": _ratio(totals["impact_tp"], totals["impact_found"]),
        "impact_recall": _ratio(totals["impact_tp"], totals["impact_expected"]),
        "decision_accuracy": _ratio(totals["decision_matches"], totals["decision_total"]),
        "unsupported_claim_rate": _ratio(totals["unsupported"], totals["claims"]),
        "evidence_validity_rate": _ratio(totals["valid_evidence"], totals["evidence_items"]),
        "median_analysis_seconds": statistics.median(durations) if durations else 0.0,
        "rows": rows,
    }


def evaluate_builtin_heldout() -> dict[str, Any]:
    """Run built-in held-out, cross-domain, and historical PR suites as continuous regression baseline."""
    from tests.evaluation.cross_domain.run import evaluate as eval_cross
    from tests.evaluation.held_out.run import evaluate as eval_heldout
    from tests.evaluation.historical_prs.run import evaluate as eval_prs

    cross_out = eval_cross()
    cross_metrics = cross_out["metrics"]
    heldout_metrics = eval_heldout()
    pr_metrics = eval_prs()

    return {
        "mode": "builtin_heldout",
        "cross_domain": {
            "scenarios": cross_metrics["scenarios"],
            "impact_precision": cross_metrics["impact_precision"],
            "impact_recall": cross_metrics["impact_recall"],
            "unsupported_claim_rate": cross_metrics["unsupported_claim_rate"],
            "median_analysis_seconds": cross_metrics["median_analysis_seconds"],
        },
        "held_out": heldout_metrics,
        "historical_prs": pr_metrics,
        "unsupported_claim_rate": max(
            cross_metrics["unsupported_claim_rate"],
            heldout_metrics.get("unsupported_claim_rate", 0.0),
            pr_metrics.get("unsupported_claim_rate", 0.0),
        ),
        "evidence_validity_rate": min(
            heldout_metrics.get("evidence_validity_rate", 1.0),
            pr_metrics.get("evidence_validity_rate", 1.0),
        ),
        "decision_accuracy": pr_metrics.get("decision_accuracy", 1.0),
        "median_analysis_seconds": max(
            cross_metrics["median_analysis_seconds"],
            heldout_metrics.get("median_analysis_seconds", 0.0),
            pr_metrics.get("median_analysis_seconds", 0.0),
        ),
    }


def check_gates(report: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if report.get("unsupported_claim_rate", 0.0) > 0.0:
        failures.append(f"unsupported_claim_rate={report['unsupported_claim_rate']} > 0.0")
    if report.get("evidence_validity_rate", 1.0) < 1.0:
        failures.append(f"evidence_validity_rate={report['evidence_validity_rate']} < 1.0")
    if report.get("decision_accuracy", 1.0) < 0.80:
        failures.append(f"decision_accuracy={report['decision_accuracy']} < 0.80")
    if report.get("median_analysis_seconds", 0.0) > 2.0:
        failures.append(f"median_analysis_seconds={report['median_analysis_seconds']} > 2.0")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="ChangeTrace continuous held-out evaluation runner")
    parser.add_argument(
        "--manifest",
        default=os.environ.get("CHANGETRACE_CONTINUOUS_EVAL_MANIFEST", ""),
        help="Optional path to external held-out customer repository manifest JSON",
    )
    args = parser.parse_args()

    if args.manifest:
        report = evaluate_manifest(Path(args.manifest))
    else:
        report = evaluate_builtin_heldout()

    out_path = HERE / "results.json"
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    failures = check_gates(report)
    print(json.dumps({"status": "FAIL" if failures else "PASS", "failures": failures, "mode": report["mode"]}))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
