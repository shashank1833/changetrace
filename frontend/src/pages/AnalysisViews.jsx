import {
  AlertTriangle,
  ArrowRight,
  Boxes,
  CheckCircle2,
  Code2,
  Download,
  FileCode2,
  FlaskConical,
  GitBranch,
  GitCompareArrows,
  XCircle,
} from 'lucide-react'
import { ImpactGraph } from '../components/ImpactGraph'

function decisionLabel(status) {
  if (status === 'GO') return 'GO TO IMPLEMENTATION'
  if (status === 'BLOCK') return 'BLOCK CHANGE'
  return 'REVIEW BEFORE IMPLEMENTATION'
}

function evidenceLabel(evidenceById, id) {
  const item = evidenceById?.get(id)
  return item ? `${item.location.file}:${item.location.line_start}` : id
}

function PageTitle({ number, eyebrow, title, subtitle }) {
  return (
    <div className="page-title">
      <span>{number}</span>
      <div>
        <p className="eyebrow">{eyebrow}</p>
        <h1>{title}</h1>
        <p>{subtitle}</p>
      </div>
    </div>
  )
}

function Metric({ icon, value, label, hot = false }) {
  return (
    <article className={hot ? 'hot' : ''}>
      <span>{icon}</span>
      <strong>{value}</strong>
      <p>{label}</p>
    </article>
  )
}

export function Overview({ analysis, onTab }) {
  const risks = analysis.risks ?? []
  const highest = [...risks].sort((a, b) => b.risk_score - a.risk_score)[0]
  const beforeSha = analysis.change_set?.before_commit_sha?.slice(0, 10) ?? 'base'
  const afterSha = analysis.change_set?.after_commit_sha?.slice(0, 18) ?? 'proposed'

  return (
    <>
      <section className="result-heading">
        <div>
          <p className="eyebrow">CHANGE SIMULATION</p>
          <h2>
            {analysis.intent.states_added.length
              ? `Introduce ${analysis.intent.states_added.join(', ')}`
              : 'Proposed business change'}
          </h2>
          <p>{analysis.change_request}</p>
        </div>
        <button
          className={`decision-badge ${analysis.decision.status.toLowerCase()}`}
          onClick={() => onTab('decision')}
        >
          <small>RECOMMENDATION</small>
          {decisionLabel(analysis.decision.status)}
          <ArrowRight size={17} />
        </button>
      </section>

      {analysis.change_set && (
        <section className="delta-strip">
          <GitCompareArrows />
          <div>
            <strong>Before</strong>
            <code>{beforeSha}</code>
          </div>
          <ArrowRight />
          <div>
            <strong>Proposed</strong>
            <code>{afterSha}</code>
          </div>
          <span>
            {analysis.change_set.files.length} changed file
            {analysis.change_set.files.length === 1 ? '' : 's'} ·{' '}
            {analysis.graph_delta?.added_components.length ?? 0} nodes added ·{' '}
            {analysis.graph_delta?.modified_components.length ?? 0} modified
          </span>
        </section>
      )}

      <section className="metrics" aria-label="Impact summary">
        <Metric
          icon={<Boxes />}
          value={analysis.impact_summary.affected_components}
          label="Affected components"
        />
        <Metric
          icon={<GitBranch />}
          value={analysis.business_rules.length}
          label="Business rules"
        />
        <Metric
          icon={<FlaskConical />}
          value={analysis.test_gaps.filter((item) => item.coverage === 'MISSING').length}
          label="Test gaps"
        />
        <Metric
          icon={<AlertTriangle />}
          value={highest?.severity ?? 'LOW'}
          label={`${highest?.risk_score ?? 0} / 100 risk`}
          hot={highest?.severity === 'HIGH' || highest?.severity === 'CRITICAL'}
        />
      </section>

      <section className="quick-grid">
        <button onClick={() => onTab('impact')}>
          <span>01</span>
          <h3>Trace the impact</h3>
          <p>
            Inspect {analysis.components.length} likely or confirmed nodes and{' '}
            {analysis.candidate_components.length} candidates.
          </p>
          <ArrowRight />
        </button>
        <button onClick={() => onTab('risks')}>
          <span>02</span>
          <h3>Review the risks</h3>
          <p>Separate deterministic risk, confidence, and evidence strength.</p>
          <ArrowRight />
        </button>
        <button onClick={() => onTab('tests')}>
          <span>03</span>
          <h3>Close test gaps</h3>
          <p>Verify behavior, authorization, integration, and consistency.</p>
          <ArrowRight />
        </button>
      </section>
    </>
  )
}

export function ImpactView({ analysis, onSelect, selected }) {
  return (
    <section className="page-section">
      <PageTitle
        number="01"
        eyebrow="IMPACT DISCOVERY"
        title="Why these components are affected"
        subtitle={`${analysis.components.length} traced nodes across ${analysis.impact_summary.affected_files} files`}
      />
      <div className="impact-layout">
        <ImpactGraph
          components={analysis.components}
          edges={analysis.graph_edges}
          onSelect={onSelect}
        />
        <aside className="node-inspector">
          <p className="eyebrow">WHY IS THIS AFFECTED?</p>
          {selected ? (
            <>
              <span className="type-tag">{selected.type}</span>
              <h3>{selected.name}</h3>
              <p>{selected.reason}</p>
              <dl>
                <dt>File</dt>
                <dd>
                  {selected.location.file}:{selected.location.line_start}
                </dd>
                <dt>Impact status</dt>
                <dd>{selected.impact_status}</dd>
                <dt>Strength</dt>
                <dd>{selected.evidence_strength}</dd>
                <dt>Path</dt>
                <dd>{selected.reasoning_path.join(' → ') || 'Direct source evidence'}</dd>
                <dt>Evidence</dt>
                <dd>{selected.evidence_ids.length}</dd>
              </dl>
            </>
          ) : (
            <p>
              Select a graph node to inspect its source, relationship, evidence strength, and
              reasoning path.
            </p>
          )}
        </aside>
      </div>
      {analysis.state_machines.map((machine) => (
        <div className="state-machine" key={machine.id}>
          <p className="eyebrow">STATE MACHINE / {machine.entity}</p>
          <div className="state-row">
            {machine.states.map((state) => (
              <span key={state}>{state}</span>
            ))}
          </div>
          <p>
            {machine.transitions.length} deterministic transition
            {machine.transitions.length === 1 ? '' : 's'} discovered
          </p>
        </div>
      ))}
    </section>
  )
}

export function RiskView({ analysis, evidenceById, pickEvidence, feedback, onFeedback }) {
  return (
    <section className="page-section">
      <PageTitle
        number="02"
        eyebrow="EVIDENCE-LINKED RISKS"
        title="What could break"
        subtitle="Numeric risk is deterministic. Confidence and evidence strength are independent."
      />
      <div className="risk-grid">
        {analysis.risks.map((risk) => (
          <article className="risk" key={risk.risk_id}>
            <div>
              <span className={`pill ${risk.severity.toLowerCase()}`}>{risk.severity}</span>
              <span className="score">{risk.risk_score} / 100</span>
              <span className="confidence">Confidence {Math.round(risk.confidence * 100)}%</span>
              <span className="strength">Evidence {risk.evidence_strength}</span>
            </div>
            <h3>{risk.title}</h3>
            <p>{risk.claim}</p>
            <div className="reasoning-chain">
              <strong>WHY</strong>
              <span>{analysis.intent.states_added[0] ?? 'CHANGE'}</span>
              <ArrowRight />
              <span>{risk.affected_components.length} COMPONENTS</span>
              <ArrowRight />
              <span>{risk.support_status}</span>
            </div>
            <p className="reason">{risk.reasoning}</p>
            <div className="evidence-links">
              {risk.evidence.slice(0, 5).map((id) => (
                <button key={id} onClick={() => pickEvidence(id)}>
                  {evidenceLabel(evidenceById, id)}
                </button>
              ))}
            </div>
            <footer>
              <strong>Recommended</strong>
              {risk.recommended_action}
            </footer>
            <div className="feedback">
              <span>Is this finding useful?</span>
              {[
                ['ACCEPTED', 'Confirm'],
                ['REJECT', 'Reject'],
                ['NOT_RELEVANT', 'Not relevant'],
              ].map(([value, label]) => (
                <button
                  key={value}
                  className={feedback[risk.risk_id] === value ? 'selected' : ''}
                  aria-pressed={feedback[risk.risk_id] === value}
                  onClick={() => onFeedback(risk.risk_id, value)}
                >
                  {label}
                </button>
              ))}
            </div>
          </article>
        ))}
      </div>
      {analysis.contradictions.length > 0 && (
        <section className="contradictions">
          <h3>Contradictions requiring review</h3>
          {analysis.contradictions.map((item) => (
            <article key={item.id}>
              <AlertTriangle />
              <div>
                <strong>
                  CONTRADICTION · {Math.round(item.confidence * 100)}% confidence
                </strong>
                <p>{item.claim}</p>
                <div className="evidence-links">
                  {item.evidence_ids.map((id) => (
                    <button key={id} onClick={() => pickEvidence(id)}>
                      {evidenceLabel(evidenceById, id)}
                    </button>
                  ))}
                </div>
              </div>
            </article>
          ))}
        </section>
      )}
    </section>
  )
}

export function EvidenceView({ analysis, onSelect }) {
  return (
    <section className="page-section">
      <PageTitle
        number="03"
        eyebrow="EVIDENCE"
        title="Inspect every conclusion"
        subtitle={`${analysis.evidence.length} immutable references · snapshot ${analysis.snapshot_id}`}
      />
      <div className="evidence-table">
        <div className="table-head">
          <span>Source</span>
          <span>Type</span>
          <span>Strength</span>
          <span>Quality</span>
          <span>Status</span>
        </div>
        {analysis.evidence.map((item) => (
          <button key={item.id} onClick={() => onSelect(item)}>
            <span>
              <FileCode2 />
              {item.location.file}
              <small>
                lines {item.location.line_start}–{item.location.line_end}
              </small>
            </span>
            <span>{item.type.replace('_REFERENCE', '')}</span>
            <span>{item.strength}</span>
            <span>{Math.round(item.quality_score * 100)}%</span>
            <span className="valid">● {item.status}</span>
          </button>
        ))}
      </div>
    </section>
  )
}

export function TestView({ analysis, pickEvidence }) {
  const missing = analysis.test_gaps.filter((item) => item.coverage === 'MISSING')
  return (
    <section className="page-section">
      <PageTitle
        number="04"
        eyebrow="TEST-GAP GENERATION"
        title="Verification coverage"
        subtitle={`${missing.length} confirmed missing scenarios; uncertain coverage is shown separately`}
      />
      <div className="scenario-list">
        {analysis.test_gaps.map((scenario) => {
          const firstEvidenceId = scenario.evidence?.[0]
          return (
            <article key={scenario.scenario_id}>
              <span className={`pill ${scenario.priority.toLowerCase()}`}>
                {scenario.priority}
              </span>
              <div>
                <p className="category">
                  {scenario.category} · {scenario.coverage.replaceAll('_', ' ')}
                </p>
                <h3>{scenario.behavior}</h3>
                {scenario.preconditions?.[0] && (
                  <p>
                    <b>Given</b> {scenario.preconditions[0]}
                  </p>
                )}
                <p>
                  <b>When</b> {scenario.action}
                </p>
                <p>
                  <b>Then</b> {scenario.expected_result}
                </p>
                <p className="why-missing">{scenario.why_missing}</p>
                <small>Why it matters: {scenario.reason_it_matters}</small>
              </div>
              {firstEvidenceId && (
                <button
                  className="evidence-button"
                  onClick={() => pickEvidence(firstEvidenceId)}
                >
                  View evidence
                </button>
              )}
            </article>
          )
        })}
      </div>
    </section>
  )
}

export function DecisionView({ analysis, exportReport }) {
  return (
    <section className="page-section">
      <PageTitle
        number="05"
        eyebrow="CHANGE DECISION"
        title={decisionLabel(analysis.decision.status)}
        subtitle="Derived from configured, deterministic release policy"
      />
      <article className={`decision-card ${analysis.decision.status.toLowerCase()}`}>
        <div className="decision-icon">
          {analysis.decision.status === 'GO' ? (
            <CheckCircle2 />
          ) : analysis.decision.status === 'BLOCK' ? (
            <XCircle />
          ) : (
            <AlertTriangle />
          )}
        </div>
        <div>
          <p className="eyebrow">RECOMMENDATION</p>
          <h2>{decisionLabel(analysis.decision.status)}</h2>
          <h4>Why</h4>
          <ul>
            {analysis.decision.rationale.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
      </article>
      <section className="plan">
        <p className="eyebrow">REQUIRED ACTIONS</p>
        <ol>
          {analysis.change_plan.map((step, index) => (
            <li key={step}>
              <span>{String(index + 1).padStart(2, '0')}</span>
              {step}
              <CheckCircle2 />
            </li>
          ))}
        </ol>
        <div className="report-actions">
          <button onClick={() => exportReport('markdown')}>
            <Download /> Export Markdown
          </button>
          <button onClick={() => exportReport('json')}>
            <Code2 /> Export JSON
          </button>
        </div>
        <div className="provenance">
          Analysis {analysis.analysis_id} · Snapshot {analysis.snapshot_id} · Commit{' '}
          {analysis.commit_sha} · Analyzer {analysis.analyzer_version} · Semantic mode{' '}
          {analysis.semantic_analysis}
        </div>
      </section>
    </section>
  )
}
