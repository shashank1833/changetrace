from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from changetrace_schemas import (
    AnalysisResult,
    ChangeDecision,
    ChangeIntent,
    DecisionStatus,
    ImpactSummary,
)
from fastapi.testclient import TestClient

from apps.api.changetrace_api.config import Settings
from apps.api.changetrace_api.main import app
from services.github.app import GitHubAppService
from services.github.checks import GitHubChecksService
from services.repository_analysis import RepositoryAnalyzer, SqlMigrationAnalyzer
from services.repository_analysis.sandbox import ParserSandbox, SandboxLimits, SandboxViolationError
from tests.evaluation.continuous.run import check_gates, evaluate_manifest
from workers.analysis import AnalysisPipeline


def test_go_java_rust_repository_indexing(tmp_path: Path):
    (tmp_path / "server.go").write_text(
        'package main\nimport "net/http"\ntype OrderStatus struct { State string }\n'
        'func HandleRefund(w http.ResponseWriter, r *http.Request) {\n'
        '    http.HandleFunc("/refund", HandleRefund)\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "OrderController.java").write_text(
        "package com.acme;\nimport java.util.List;\n"
        "public enum PaymentStatus { PENDING, PAID }\n"
        "public class OrderController {\n"
        '    @PostMapping("/orders")\n'
        "    public String createOrder() { return \"ok\"; }\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "billing.rs").write_text(
        "use std::collections::HashMap;\n"
        "pub enum InvoiceState { Draft, Issued }\n"
        "pub struct BillingService { count: u32 }\n"
        '#[get("/invoices")]\n'
        "pub async fn list_invoices() -> String { String::new() }\n",
        encoding="utf-8",
    )

    index = RepositoryAnalyzer(use_treesitter=False).scan(tmp_path, "snap-1", "a" * 40)
    names = {c.name for c in index.components}
    assert "HandleRefund" in names
    assert "OrderStatus" in names
    assert "OrderController" in names
    assert "PaymentStatus" in names
    assert "createOrder" in names
    assert "BillingService" in names
    assert "InvoiceState" in names
    assert "list_invoices" in names
    assert any("net/http" in mod for _, mod, _ in index.imports)
    assert any("java.util.List" in mod for _, mod, _ in index.imports)
    assert any("std::collections::HashMap" in mod for _, mod, _ in index.imports)


def test_sql_ddl_breaking_change_detected_against_queries(tmp_path: Path):
    (tmp_path / "schema.sql").write_text(
        "CREATE TABLE orders (id INT PRIMARY KEY, legacy_code TEXT, total INT);\n"
        "ALTER TABLE orders DROP COLUMN legacy_code;\n"
        "ALTER TABLE orders ALTER COLUMN total TYPE VARCHAR(32);\n",
        encoding="utf-8",
    )
    (tmp_path / "queries.py").write_text(
        'def get_orders_legacy_code():\n    return "SELECT id, legacy_code, total FROM orders WHERE id = 1"\n',
        encoding="utf-8",
    )

    index = RepositoryAnalyzer(use_treesitter=False).scan(tmp_path, "snap-sql", "b" * 40)
    breaking = SqlMigrationAnalyzer().detect_breaking_changes(index)
    kinds = {(b.change.column, b.change.change_kind, b.reference.file) for b in breaking}
    assert ("legacy_code", "drop_column", "queries.py") in kinds
    assert ("total", "type_change", "queries.py") in kinds

    result = AnalysisPipeline().run(tmp_path, "Drop legacy_code column from orders table")
    assert any("legacy_code" in r.title or "drop_column" in r.title for r in result.risks)
    assert any(r.risk_id.startswith("risk-sql-ddl-") for r in result.risks)


def test_continuous_evaluation_manifest_and_gates(tmp_path: Path):
    repo_dir = tmp_path / "customer_repo"
    repo_dir.mkdir()
    (repo_dir / "service.py").write_text(
        "def process_invoice(amount: int) -> int:\n    if amount <= 0:\n        raise ValueError('bad')\n"
        "    return amount\n",
        encoding="utf-8",
    )
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(
        json.dumps(
            {
                "repositories": [
                    {
                        "name": "customer-repo",
                        "repo_path": str(repo_dir),
                        "scenarios": [
                            {
                                "id": "cust-1",
                                "change_request": "Validate invoice amount in process_invoice",
                                "expected_impacted_files": ["service.py"],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    report = evaluate_manifest(manifest_file)
    assert report["scenarios"] == 1
    assert report["unsupported_claim_rate"] == 0.0
    assert report["evidence_validity_rate"] == 1.0
    assert check_gates(report) == []
    assert check_gates({"unsupported_claim_rate": 0.1}) != []


def test_sandbox_limits_and_self_hosted_github_app():
    sandbox = ParserSandbox(SandboxLimits(max_scan_seconds=0.01))
    with pytest.raises(SandboxViolationError, match="Binary/NUL"):
        sandbox.check_binary_content("abc\x00def", "bad.py")
    with pytest.raises(SandboxViolationError, match="exceeded max duration"):
        sandbox.check_scan_timeout(time.monotonic() - 1.0)

    with pytest.raises(ValueError, match="https://"):
        Settings(
            environment="production",
            auth_mode="github",
            session_secret="a-very-long-random-production-secret-1234",
            session_cookie_secure=True,
            github_api_base_url="http://ghe.internal/api/v3",
        )

    app_svc = GitHubAppService(app_id="42", private_key="fake-key", redis_client=False)
    app_svc.api_base_url = "https://ghe.example.com/api/v3"
    assert app_svc.api_base_url == "https://ghe.example.com/api/v3"

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"id": 99}
    mock_client.post.return_value = mock_resp

    checks = GitHubChecksService(token="tok-123", api_base_url="https://ghe.example.com/api/v3")
    dummy_result = AnalysisResult(
        repository="org/repo",
        commit_sha="a" * 40,
        snapshot_id="snap-1",
        analyzer_version="0.2.0",
        model_version="deterministic-v1",
        change_request="Test",
        intent=ChangeIntent(),
        impact_summary=ImpactSummary(
            affected_files=1,
            affected_components=1,
            business_rules=0,
            apis=0,
            database_entities=0,
            background_jobs=0,
            integrations=0,
            related_tests=0,
        ),
        components=[],
        graph_edges=[],
        evidence=[],
        business_rules=[],
        state_machines=[],
        contradictions=[],
        risks=[],
        test_gaps=[],
        change_plan=[],
        decision=ChangeDecision(status=DecisionStatus.GO, rationale=["ok"], required_actions=[]),
    )
    checks.create_or_update_check_run("org/repo", "a" * 40, dummy_result, client=mock_client)
    assert mock_client.post.call_args[0][0] == "https://ghe.example.com/api/v3/repos/org/repo/check-runs"

    client = TestClient(app)
    resp = client.get("/api/v1/github/app/manifest")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "ChangeTrace"
    assert "checks" in body["default_permissions"]
