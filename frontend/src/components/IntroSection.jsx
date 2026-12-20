import { ArrowDown, GitCompareArrows, Layers, Lock, ShieldCheck, Sparkles, Terminal } from 'lucide-react'

const workflowSteps = [
  {
    num: '01',
    icon: Terminal,
    title: 'Index & Parse Diff',
    description:
      'Extracts AST symbols, API routes, state machines, and SQL DDL migrations across Python, JS/TS, Go, Java, Rust, and SQL.',
  },
  {
    num: '02',
    icon: GitCompareArrows,
    title: 'Trace Impact & Contradictions',
    description:
      'Compares before/after dependency graphs, flags conflicting rules or breaking schema drops, and identifies missing tests.',
  },
  {
    num: '03',
    icon: ShieldCheck,
    title: 'Verify & Decide',
    description:
      'Hashes every source excerpt with SHA-256 and applies a deterministic release policy: GO, REVIEW, or BLOCK.',
  },
]

const presets = [
  {
    label: 'Order return state',
    text: 'Add RETURNED as a new order state that can occur after shipment and allow refunds after successful warehouse inspection.',
  },
  {
    label: 'SQL column drop',
    text: 'Drop legacy_code column from orders table and update downstream reporting queries.',
  },
  {
    label: 'Auth guard update',
    text: 'Require explicit role verification before allowing refund approval on settled transactions.',
  },
]

export function IntroSection({ onStartSimulation, onOpenPrecision, onSelectPreset }) {
  return (
    <section className="intro-page" aria-label="Introduction">
      <div className="hero">
        <p className="eyebrow">BUSINESS CHANGE SIMULATOR</p>
        <h1>
          Know what your change will
          <br />
          <em>break before you make it.</em>
        </h1>
        <p>
          Trace proposed behavior through code, rules, data, integrations, and tests—with immutable
          source evidence behind every conclusion.
        </p>

        <div className="intro-actions">
          <button type="button" className="intro-primary" onClick={onStartSimulation}>
            Start Simulation <ArrowDown size={16} />
          </button>
          <button type="button" className="intro-secondary" onClick={onOpenPrecision}>
            Quality &amp; Calibration
          </button>
        </div>

        <div className="intro-badges">
          <span>
            <Layers size={13} /> Python · JS/TS · Go · Java · Rust · SQL
          </span>
          <span>
            <Lock size={13} /> Sandboxed &amp; Multi-Tenant RLS
          </span>
          <span>
            <Sparkles size={13} /> Deterministic · Zero Unverified Claims
          </span>
        </div>
      </div>

      <div className="intro-steps" aria-label="How ChangeTrace works">
        {workflowSteps.map((step) => {
          const Icon = step.icon
          return (
            <article className="intro-step-card" key={step.num}>
              <div className="intro-step-head">
                <span>{step.num}</span>
                <Icon size={17} />
              </div>
              <h3>{step.title}</h3>
              <p>{step.description}</p>
            </article>
          )
        })}
      </div>

      <div className="intro-presets">
        <span>Try an example:</span>
        {presets.map((preset) => (
          <button
            type="button"
            key={preset.label}
            className="preset-chip"
            onClick={() => onSelectPreset(preset.text)}
          >
            {preset.label}
          </button>
        ))}
      </div>
    </section>
  )
}
