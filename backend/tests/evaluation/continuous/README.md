# Continuous Evaluation Against Held-Out Repositories

This harness runs automated regression and quality-gate checks against held-out repositories beyond the primary synthetic e-commerce fixture.

## Usage

### 1. Default Built-In Held-Out Baseline
```bash
python backend/tests/evaluation/continuous/run.py
```

### 2. External Held-Out Customer Repository Manifest
Set `CHANGETRACE_CONTINUOUS_EVAL_MANIFEST` or pass `--manifest`:

```bash
python backend/tests/evaluation/continuous/run.py --manifest /path/to/customer-eval-manifest.json
```

Manifest format:
```json
{
  "repositories": [
    {
      "name": "customer-billing-service",
      "repo_path": "/secure/eval-repos/customer-billing",
      "scenarios": [
        {
          "id": "cust-01",
          "change_request": "Drop legacy_tax_code column from invoices table",
          "diff": "...",
          "expected_impacted_files": ["migrations/004_drop_tax.sql", "services/invoice.py"],
          "expected_decision": "REVIEW"
        }
      ]
    }
  ]
}
```

## Enforced Quality Gates
- `unsupported_claim_rate == 0.0`
- `evidence_validity_rate == 1.0`
- `decision_accuracy >= 0.80`
- `median_analysis_seconds <= 2.0`
