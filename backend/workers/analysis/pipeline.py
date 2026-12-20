from __future__ import annotations

import re
import time
from collections import Counter
from pathlib import Path

from changetrace_schemas import (
    AnalysisResult,
    Component,
    ComponentType,
    CoverageStatus,
    Evidence,
    EvidenceStrength,
    EvidenceType,
    ImpactStatus,
    ImpactSummary,
    Risk,
    RiskFactors,
    SourceLocation,
)

from services.business_rules import ContradictionDetector
from services.changes import ChangeInterpreter
from services.decisions import DecisionEngine
from services.evidence import EvidenceEngine
from services.graph import RepositoryGraph
from services.impact import ImpactEngine
from services.repository_analysis import (
    DiffAnalyzer,
    RepositoryAnalyzer,
    SnapshotService,
    SqlMigrationAnalyzer,
)
from services.repository_analysis.analyzer import content_hash
from services.risks import AdversarialVerifier, RiskEngine
from services.risks.engine import normalized_score, severity_for
from services.state_machines import StateMachineAnalyzer
from services.test_gaps import TestGapEngine
from services.verification import ResultVerifier

ANALYZER_VERSION = "0.2.0"


class AnalysisPipeline:
    def run(
        self,
        repository_path: Path,
        change_request: str,
        proposed_diff: str | None = None,
        base_ref: str | None = None,
        target_ref: str | None = None,
        repository_id: str = "unknown",
    ) -> AnalysisResult:
        started = time.perf_counter()
        snapshot = SnapshotService().from_local(repository_path)
        change_set = graph_delta = None
        temporary = None
        ref_temporary = None
        try:
            if base_ref and target_ref:
                proposed_diff, base_sha, target_sha = DiffAnalyzer().compare_refs(snapshot.path, base_ref, target_ref)
                snapshot, ref_temporary = SnapshotService().materialize_git_ref(snapshot.path, base_sha)
            else:
                base_sha, target_sha = snapshot.commit_sha, None
            before_index = RepositoryAnalyzer().scan(snapshot.path, snapshot.id, snapshot.commit_sha, repository_id)
            index = before_index
            if proposed_diff:
                diff_analyzer = DiffAnalyzer()
                change_set = diff_analyzer.parse(proposed_diff, snapshot)
                if target_sha:
                    change_set = change_set.model_copy(
                        update={"before_commit_sha": base_sha, "after_commit_sha": target_sha}
                    )
                temporary = diff_analyzer.materialize_after(snapshot.path, proposed_diff)
                after_path = Path(temporary.name)
                from services.repository_analysis import IncrementalIndexer

                inc_result = IncrementalIndexer().update(
                    base_index=before_index,
                    new_root=after_path,
                    new_snapshot_id=change_set.after_snapshot_id,
                    new_commit_sha=change_set.after_commit_sha,
                    repository_id=repository_id,
                    change_set=change_set,
                )
                index = inc_result.index
                change_set = diff_analyzer.enrich(change_set, before_index, index)
                graph_delta = diff_analyzer.graph_delta(before_index, index)
            intent = ChangeInterpreter().interpret(change_request)
            graph = RepositoryGraph(index)
            discovered, _, distances = ImpactEngine().discover(index, graph, intent)
            discovered, distances = self._include_changed_components(discovered, distances, index, change_set)
            components = [
                component
                for component in discovered
                if component.impact_status in {ImpactStatus.LIKELY, ImpactStatus.CONFIRMED}
            ]
            candidates = [component for component in discovered if component.impact_status == ImpactStatus.CANDIDATE]
            rules = ImpactEngine._rules(components, index.snapshot_id)
            evidence = EvidenceEngine().collect(index, components, intent=intent)
            state_machines = StateMachineAnalyzer().discover(index)
            contradictions = ContradictionDetector().detect(
                components, evidence, intent=intent, state_machines=state_machines
            )
            preliminary_test_gaps = TestGapEngine().generate(intent, components, None, index)
            missing_count = sum(gap.coverage == CoverageStatus.MISSING for gap in preliminary_test_gaps)
            risks = RiskEngine().calculate(components, rules, distances, missing_count, state_machines, intent=intent)
            risks = AdversarialVerifier().review(risks, components)
            sql_risks, sql_evidence = self._sql_breaking_risks(index, before_index, components)
            if sql_risks:
                existing_ev_ids = {item.id for item in evidence}
                for ev_item in sql_evidence:
                    if ev_item.id not in existing_ev_ids:
                        evidence.append(ev_item)
                        existing_ev_ids.add(ev_item.id)
                risks.extend(sql_risks)
            primary_risk_id = risks[0].risk_id if risks else None
            test_gaps = [
                gap.model_copy(update={"related_risk": primary_risk_id}) if primary_risk_id else gap
                for gap in preliminary_test_gaps
            ]
            plan = self._plan(intent, components, test_gaps)
            # Retain evidence required by verified findings and direct seed impacts
            finding_evidence_ids: set[str] = {
                ev_id
                for ids in (
                    *(r.evidence for r in risks),
                    *(c.evidence_ids for c in contradictions),
                    *(gap.evidence for gap in test_gaps),
                    *(
                        c.evidence_ids
                        for c in components
                        if distances.get(c.id, 9) <= 1
                        and c.impact_status in {ImpactStatus.CONFIRMED, ImpactStatus.LIKELY}
                    ),
                )
                for ev_id in ids
            }
            focused_evidence = [item for item in evidence if item.id in finding_evidence_ids]
            if not focused_evidence:
                focused_evidence = evidence[:15]
            focused_evidence = sorted(
                focused_evidence,
                key=lambda e: (e.status == "VALID", e.quality_score),
                reverse=True,
            )
            decision = DecisionEngine().decide(
                risks, test_gaps, contradictions, plan, components=components, evidence=focused_evidence
            )

            counts = Counter(component.type for component in components)
            result = AnalysisResult(
                repository=snapshot.repository,
                commit_sha=index.commit_sha,
                snapshot_id=index.snapshot_id,
                analyzer_version=ANALYZER_VERSION,
                model_version="deterministic-v1",
                semantic_analysis="DEGRADED",
                change_request=change_request,
                intent=intent,
                change_set=change_set,
                graph_delta=graph_delta,
                impact_summary=ImpactSummary(
                    affected_files=len({component.location.file for component in components}),
                    affected_components=len(components),
                    business_rules=len(rules),
                    apis=counts[ComponentType.API],
                    database_entities=counts[ComponentType.DATABASE],
                    background_jobs=counts[ComponentType.JOB],
                    integrations=counts[ComponentType.INTEGRATION],
                    related_tests=counts[ComponentType.TEST],
                ),
                components=components,
                candidate_components=candidates,
                graph_edges=graph.edges_for({c.id for c in components}),
                evidence=focused_evidence,
                business_rules=rules,
                state_machines=state_machines,
                contradictions=contradictions,
                risks=risks,
                test_gaps=test_gaps,
                change_plan=plan,
                decision=decision,
                warnings=index.parse_warnings,
                metrics={
                    "analysis_duration": round(time.perf_counter() - started, 3),
                    "files_analyzed": len(index.file_text),
                    "symbols_indexed": len(index.components),
                    "graph_nodes": graph.graph.number_of_nodes(),
                    "graph_edges": graph.graph.number_of_edges(),
                    "changed_files": len(change_set.files) if change_set else 0,
                    "candidate_impacts": len(candidates),
                    "likely_impacts": len(components),
                    "confirmed_impacts": sum(c.impact_status == ImpactStatus.CONFIRMED for c in components),
                    "risks_found": len(risks),
                    "test_gaps_found": sum(g.coverage == CoverageStatus.MISSING for g in test_gaps),
                    "llm_calls": 0,
                    "llm_failures": 0,
                },
            )
            return ResultVerifier().verify(result, index)
        finally:
            if temporary:
                temporary.cleanup()
            if ref_temporary:
                ref_temporary.cleanup()

    @staticmethod
    def _include_changed_components(components, distances, index, change_set):
        if not change_set:
            return components, distances
        changed_files = {path for change in change_set.files for path in (change.old_path, change.new_path) if path}
        by_id = {component.id: component for component in components}
        for component in index.components:
            if component.location.file in changed_files:
                by_id[component.id] = component.model_copy(
                    update={
                        "reason": "Directly changed by proposed diff",
                        "evidence_strength": EvidenceStrength.DIRECT,
                        "impact_status": ImpactStatus.CONFIRMED,
                        "reasoning_path": ["proposed diff → changed file/symbol"],
                    }
                )
                distances[component.id] = 0
        return list(by_id.values()), distances

    @staticmethod
    def _plan(intent, components, scenarios) -> list[str]:
        plan = []
        state_comps = [c for c in components if c.type == ComponentType.STATE]
        for state in intent.states_added:
            target = f" in {state_comps[0].location.file}" if state_comps else ""
            plan.append(f"Add {state} to domain state definition and serializers{target}")
        if intent.constraints:
            plan.append("Update state-transition validation guards for the requested constraints")

        intent_terms: set[str] = set()
        if intent:
            raw_terms = (
                *getattr(intent, "search_terms", ()),
                *getattr(intent, "domain_terms", ()),
                *getattr(intent, "entities", ()),
                *getattr(intent, "actions", ()),
            )
            intent_terms.update(str(t).lower() for t in raw_terms)
            stop = {"the", "this", "that", "with", "from", "into", "change", "should"}
            for phrase in (*getattr(intent, "constraints", ()), *getattr(intent, "expected_behaviors", ())):
                intent_terms.update(w for w in re.findall(r"[a-z][a-z0-9_]{2,}", str(phrase).lower()) if w not in stop)

        def relevance(comp: Component) -> int:
            text = f"{comp.name} {comp.location.file}".lower()
            return sum(1 for term in intent_terms if term in text)

        # 1. Frontend / Caller updates
        ui_comps = [
            c
            for c in components
            if c.type in {ComponentType.FUNCTION, ComponentType.CLASS}
            and any(kw in c.location.file.lower() for kw in {"frontend", "pages", "components", "client", "ui"})
        ]
        relevant_ui = sorted(ui_comps, key=relevance, reverse=True)
        relevant_ui = [c for c in relevant_ui if relevance(c) > 0]
        for c in relevant_ui[:2]:
            plan.append(f"Update frontend caller and request payload in {c.name} ({c.location.file})")

        # 2. API route contract & validation
        api_comps = [c for c in components if c.type == ComponentType.API]
        if api_comps:
            relevant_apis = sorted(api_comps, key=relevance, reverse=True)
            targeted_apis = [c for c in relevant_apis if relevance(c) > 0] or relevant_apis[:1]
            for api in targeted_apis[:2]:
                plan.append(f"Update API route contract and validation for {api.name} in {api.location.file}")

        # 3. Core Engine / Business logic updates
        engine_kws = {"engine", "service", "calc", "process", "matcher", "analyzer", "align"}
        engine_comps = [
            c
            for c in components
            if c.type in {ComponentType.FUNCTION, ComponentType.CLASS}
            and any(kw in f"{c.name} {c.location.file}".lower() for kw in engine_kws)
            and c not in relevant_ui
        ]
        relevant_engines = sorted(engine_comps, key=relevance, reverse=True)
        relevant_engines = [c for c in relevant_engines if relevance(c) > 0]
        for eng in relevant_engines[:2]:
            plan.append(f"Update business logic and scoring in {eng.name} ({eng.location.file})")

        # 4. Database constraints & migrations
        db_terms = {"db", "database", "table", "schema", "column", "entity", "model"}
        has_db_intent = any(term in intent_terms for term in db_terms)
        db_comps = [c for c in components if c.type == ComponentType.DATABASE]
        if db_comps:
            relevant_db = sorted(db_comps, key=relevance, reverse=True)
            targeted_db = [c for c in relevant_db if relevance(c) > 0] or (db_comps[:1] if has_db_intent else [])
            for db in targeted_db[:1]:
                plan.append(f"Verify database constraints and migration safety for {db.name} in {db.location.file}")
        elif any(c.type == ComponentType.DATABASE for c in components) and has_db_intent:
            plan.append("Validate database constraints, queries, and migration requirements")

        # 5. Async / Job handling (only when relevant to intent or if async keywords match)
        async_comps = [c for c in components if c.type in {ComponentType.JOB, ComponentType.INTEGRATION}]
        if async_comps:
            relevant_async = [c for c in async_comps if relevance(c) > 0]
            for async_c in relevant_async[:1]:
                plan.append(f"Verify idempotency and async handling for {async_c.name} in {async_c.location.file}")

        # 6. Test scenarios implementation
        uncovered = [s for s in scenarios if s.coverage in {CoverageStatus.MISSING, CoverageStatus.UNCERTAIN}]
        for s in uncovered[:3]:
            plan.append(f"Implement test scenario for {s.category}: {s.expected_result}")

        # 7. Regression check
        plan.append("Run affected regression tests and re-analyze the resulting commit")
        return list(dict.fromkeys(plan))

    @staticmethod
    def _sql_breaking_risks(
        index,
        before_index,
        components: list[Component],
    ) -> tuple[list[Risk], list[Evidence]]:
        breaking = SqlMigrationAnalyzer().detect_breaking_changes(index, before_index=before_index)
        if not breaking:
            return [], []

        comp_ids = [c.id for c in components if c.type == ComponentType.DATABASE][:4] or [
            c.id for c in components[:2]
        ]
        if not comp_ids:
            return [], []
        ev_items: list[Evidence] = []
        risk_items: list[Risk] = []

        for idx, item in enumerate(breaking[:5], 1):
            chg, ref = item.change, item.reference
            mig_text = index.file_text.get(chg.file, "")
            mig_lines = mig_text.splitlines()
            mig_snippet = (
                "\n".join(mig_lines[chg.line - 1 : chg.line])[:4000]
                if 0 < chg.line <= len(mig_lines)
                else ""
            )
            ref_text = index.file_text.get(ref.file, "")
            ref_lines = ref_text.splitlines()
            ref_snippet = (
                "\n".join(ref_lines[ref.line - 1 : ref.line])[:4000]
                if 0 < ref.line <= len(ref_lines)
                else ""
            )
            if not mig_snippet or not ref_snippet:
                continue
            ev_mig_id = f"ev-sql-ddl-{idx}"
            ev_ref_id = f"ev-sql-ref-{idx}"
            ev_items.append(
                Evidence(
                    id=ev_mig_id,
                    repository_id=index.repository_id,
                    repository_snapshot_id=index.snapshot_id,
                    commit_sha=index.commit_sha,
                    type=EvidenceType.DB_REFERENCE,
                    location=SourceLocation(file=chg.file, line_start=chg.line, line_end=chg.line, symbol=None),
                    reason=chg.detail,
                    snippet=mig_snippet,
                    strength=EvidenceStrength.STRONG,
                    quality_score=0.95,
                    content_hash=content_hash(mig_snippet),
                    status="VALID",
                )
            )
            ev_items.append(
                Evidence(
                    id=ev_ref_id,
                    repository_id=index.repository_id,
                    repository_snapshot_id=index.snapshot_id,
                    commit_sha=index.commit_sha,
                    type=EvidenceType.DB_REFERENCE,
                    location=SourceLocation(file=ref.file, line_start=ref.line, line_end=ref.line, symbol=None),
                    reason=f"Query references {chg.table}.{chg.column} affected by {chg.change_kind}",
                    snippet=ref_snippet,
                    strength=EvidenceStrength.STRONG,
                    quality_score=0.95,
                    content_hash=content_hash(ref_snippet),
                    status="VALID",
                )
            )
            factors = RiskFactors(
                dependency_impact=25.0,
                business_criticality=25.0,
                test_gap=15.0,
                integration_exposure=10.0,
                ambiguity=0.0,
                change_distance=5.0,
                boundary_count=5.0,
            )
            score = normalized_score(factors)
            risk_items.append(
                Risk(
                    risk_id=f"risk-sql-ddl-{idx}",
                    title=f"Breaking SQL DDL {chg.change_kind} on {chg.table}.{chg.column}",
                    claim=(
                        f"{chg.detail} breaks existing query reference to {chg.table} "
                        f"in {ref.file}:{ref.line}."
                    ),
                    reasoning=(
                        f"SQL DDL migration in {chg.file}:{chg.line} modifies {chg.table}.{chg.column}, "
                        f"which is still referenced by {ref.file}:{ref.line}."
                    ),
                    severity=severity_for(score),
                    risk_score=score,
                    confidence=0.95,
                    evidence=[ev_mig_id, ev_ref_id],
                    affected_components=comp_ids,
                    recommended_action=(
                        f"Update query references in {ref.file} or preserve {chg.table}.{chg.column} "
                        "compatibility before applying migration."
                    ),
                    factors=factors,
                )
            )
        return risk_items, ev_items
