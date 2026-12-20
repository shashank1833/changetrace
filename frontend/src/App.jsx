import { useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowRight,
  ChevronDown,
  GitBranch,
  GitCompareArrows,
  Moon,
  Search,
  ShieldCheck,
  Sun,
} from 'lucide-react'
import { EvidenceDrawer } from './components/EvidenceDrawer'
import { IntroSection } from './components/IntroSection'
import { PrecisionDashboard } from './components/PrecisionDashboard'
import {
  DecisionView,
  EvidenceView,
  ImpactView,
  Overview,
  RiskView,
  TestView,
} from './pages/AnalysisViews'
import { api } from './lib/api'

const demoPath = 'tests/evaluation/demo_repository'
const demoRequest =
  'Add RETURNED as a new order state that can occur after shipment and allow refunds after successful warehouse inspection.'

function title(value) {
  return value.charAt(0).toUpperCase() + value.slice(1)
}

function message(reason) {
  return reason instanceof Error ? reason.message : 'Analysis failed'
}

export default function App() {
  const [analysis, setAnalysis] = useState(null)
  const [request, setRequest] = useState(demoRequest)
  const [repositories, setRepositories] = useState([])
  const [repositoryId, setRepositoryId] = useState('')
  const [sourcePath, setSourcePath] = useState(demoPath)
  const [snapshot, setSnapshot] = useState()
  const [selected, setSelected] = useState()
  const [selectedComponent, setSelectedComponent] = useState()
  const [diff, setDiff] = useState('')
  const [showDiff, setShowDiff] = useState(false)
  const [status, setStatus] = useState('READY')
  const [error, setError] = useState('')
  const [tab, setTab] = useState('simulation')
  const [feedback, setFeedback] = useState({})
  const [currentUser, setCurrentUser] = useState(null)
  const [authRequired, setAuthRequired] = useState(false)
  const composerRef = useRef(null)
  const pollControllerRef = useRef(null)
  const [theme, setTheme] = useState(() => {
    try {
      const stored = localStorage.getItem('color-scheme')
      if (stored === 'light' || stored === 'dark') return stored
    } catch {
      // ignore storage errors
    }
    return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  })

  useEffect(() => {
    return () => {
      pollControllerRef.current?.abort()
    }
  }, [])

  useEffect(() => {
    function handleStorage(event) {
      if (event.key === 'color-scheme') {
        const next =
          event.newValue === 'light' || event.newValue === 'dark'
            ? event.newValue
            : window.matchMedia?.('(prefers-color-scheme: dark)').matches
              ? 'dark'
              : 'light'
        setTheme(next)
        const meta = document.querySelector('meta[name="color-scheme"]')
        if (meta) meta.content = event.newValue || 'light dark'
      }
    }
    window.addEventListener('storage', handleStorage)
    return () => window.removeEventListener('storage', handleStorage)
  }, [])

  function toggleTheme() {
    const target = theme === 'dark' ? 'light' : 'dark'
    const systemDark = window.matchMedia?.('(prefers-color-scheme: dark)').matches
    const systemScheme = systemDark ? 'dark' : 'light'
    setTheme(target)
    const meta = document.querySelector('meta[name="color-scheme"]')
    try {
      if (target === systemScheme) {
        localStorage.removeItem('color-scheme')
        if (meta) meta.content = 'light dark'
      } else {
        localStorage.setItem('color-scheme', target)
        if (meta) meta.content = target
      }
    } catch {
      if (meta) meta.content = target
    }
  }

  useEffect(() => {
    let active = true
    api
      .me()
      .then((user) => {
        if (!active) return
        setCurrentUser(user)
        setAuthRequired(false)
      })
      .catch(() => {
        if (active) setCurrentUser(null)
      })
    api
      .repositories()
      .then((items) => {
        if (!active) return
        setRepositories(items)
        setAuthRequired(false)
        if (items[0]) {
          setRepositoryId(items[0].id)
          setSourcePath(items[0].source_path ?? '')
        }
      })
      .catch((err) => {
        if (!active) return
        if (err?.status === 401 || /auth|401|session/i.test(err?.message ?? '')) {
          setAuthRequired(true)
        }
      })
    return () => {
      active = false
    }
  }, [])

  const repository = repositories.find((item) => item.id === repositoryId)
  const evidenceById = useMemo(
    () => new Map(analysis?.evidence.map((item) => [item.id, item])),
    [analysis],
  )
  const pickEvidence = (id) => id && setSelected(evidenceById.get(id))
  const busy = !['READY', 'VERIFIED', 'FAILED'].includes(status)

  async function ensureRepository() {
    if (repositoryId) return repositoryId
    const trimmed = sourcePath.trim()
    const isGithub =
      trimmed.startsWith('https://github.com/') ||
      trimmed.startsWith('http://github.com/') ||
      trimmed.startsWith('git@')
    const name = isGithub
      ? trimmed.replace(/^https?:\/\/github\.com\//, '').replace(/\.git$/, '')
      : trimmed.split(/[/\\]/).filter(Boolean).pop() || 'Custom Repository'
    const created = await api.createRepository(
      isGithub ? { name, github_url: trimmed } : { name, source_path: trimmed },
    )
    setRepositories((current) => [...current, created])
    setRepositoryId(created.id)
    return created.id
  }

  async function sync() {
    setError('')
    setStatus('SNAPSHOTTING')
    try {
      const repo = await ensureRepository()
      setSnapshot(await api.syncRepository(repo))
      setStatus('READY')
    } catch (reason) {
      setError(message(reason))
      setStatus('FAILED')
    }
  }

  async function simulate() {
    pollControllerRef.current?.abort()
    const controller = new AbortController()
    pollControllerRef.current = controller

    setError('')
    setStatus('PREPARING SNAPSHOT')
    try {
      const repo = await ensureRepository()
      const synced = await api.syncRepository(repo)
      if (controller.signal.aborted) return
      setSnapshot(synced)
      setStatus('INTERPRETING CHANGE')
      const change = await api.createChange({
        repository_id: repo,
        description: request,
        proposed_diff: diff.trim() || undefined,
      })
      const job = await api.analyze(change.id)
      for (let attempt = 0; attempt < 120; attempt++) {
        if (controller.signal.aborted) return
        const current = await api.job(job.id)
        if (controller.signal.aborted) return
        setStatus(`${current.status} · ${current.progress}%`)
        if (current.status === 'FAILED') {
          throw new Error(current.error ?? 'Analysis failed')
        }
        if (current.analysis_id) {
          const result = await api.analysis(current.analysis_id)
          if (controller.signal.aborted) return
          setAnalysis(result)
          setFeedback({})
          setSnapshot({
            snapshot_id: result.snapshot_id,
            commit_sha: result.commit_sha,
            status: 'ANALYZED',
          })
          setStatus('VERIFIED')
          setTab('simulation')
          return
        }
        await new Promise((resolve) => setTimeout(resolve, 500))
      }
      throw new Error('Analysis timed out')
    } catch (reason) {
      if (!controller.signal.aborted) {
        setError(message(reason))
        setStatus('FAILED')
      }
    }
  }

  function selectComponent(component) {
    setSelectedComponent(component)
    pickEvidence(component.evidence_ids?.[0])
  }

  async function recordFeedback(id, decision) {
    if (!analysis) return
    try {
      await api.feedback(analysis.analysis_id, id, decision)
      setFeedback((current) => ({ ...current, [id]: decision }))
    } catch (reason) {
      setError(message(reason))
    }
  }

  async function exportReport(format) {
    if (!analysis) return
    try {
      const result = await api.report(analysis.analysis_id, format)
      const content = format === 'json' ? JSON.stringify(result, null, 2) : result.content
      const url = URL.createObjectURL(
        new Blob([content], {
          type: format === 'json' ? 'application/json' : 'text/markdown',
        }),
      )
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `changetrace-${analysis.analysis_id}.${format === 'json' ? 'json' : 'md'}`
      anchor.click()
      URL.revokeObjectURL(url)
    } catch (reason) {
      setError(message(reason))
    }
  }

  async function handleLogout() {
    pollControllerRef.current?.abort()
    try {
      await api.logout()
    } catch {
      // ignore logout error
    } finally {
      setCurrentUser(null)
      setRepositories([])
      setRepositoryId('')
      setSnapshot(undefined)
      setAnalysis(null)
      setSelected(undefined)
      setSelectedComponent(undefined)
      setFeedback({})
      setError('')
      setStatus('READY')
      setTab('simulation')
      setAuthRequired(true)
    }
  }

  return (
    <div className="app-shell">
      <header>
        <button className="brand brand-button" onClick={() => setTab('simulation')}>
          <span>CT</span> ChangeTrace
        </button>
        <nav aria-label="Primary navigation">
          {['simulation', 'impact', 'risks', 'evidence', 'tests', 'decision', 'precision'].map(
            (item) => (
              <button
                key={item}
                className={tab === item ? 'active' : ''}
                aria-current={tab === item ? 'page' : undefined}
                onClick={() => setTab(item)}
                disabled={!analysis && item !== 'simulation' && item !== 'precision'}
              >
                {item === 'tests'
                  ? 'Test Gaps'
                  : item === 'precision'
                    ? 'Precision'
                    : title(item)}
              </button>
            ),
          )}
        </nav>
        <div className="header-right">
          <button
            type="button"
            className="theme-toggle"
            onClick={toggleTheme}
            aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} mode`}
            title={`Switch to ${theme === 'dark' ? 'light' : 'dark'} mode`}
          >
            {theme === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
          </button>
          {currentUser ? (
            <div className="user-profile">
              <span className="user-email">{currentUser.email || currentUser.role}</span>
              <button className="auth-button logout" onClick={handleLogout}>
                Sign out
              </button>
            </div>
          ) : (
            <a className="auth-button login" href={api.loginUrl}>
              Sign in with GitHub
            </a>
          )}
          <div className={`snapshot ${snapshot ? 'ready' : ''}`}>
            {snapshot?.commit_sha ? snapshot.commit_sha.slice(0, 8) : 'NOT INDEXED'} <i />
          </div>
        </div>
      </header>
      <main>
        {authRequired && !currentUser && (
          <div className="auth-banner" role="status">
            <span>
              Sign in to access repositories, sync snapshots, and run change simulations.
            </span>
            <a className="auth-button login" href={api.loginUrl}>
              Sign in with GitHub
            </a>
          </div>
        )}
        {tab === 'simulation' && (
          <>
            <IntroSection
              onStartSimulation={() =>
                composerRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
              }
              onOpenPrecision={() => setTab('precision')}
              onSelectPreset={(text) => {
                setRequest(text)
                composerRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
              }}
            />
            <section className="repository-card" ref={composerRef}>
              <div className="repo-icon">
                <GitBranch />
              </div>
              <div>
                <p className="eyebrow">
                  {repository ? 'SELECTED REPOSITORY' : 'NEW REPOSITORY'}
                </p>
                <h3>
                  {repository?.name ??
                    (sourcePath ? sourcePath.split(/[/\\]/).filter(Boolean).pop() : 'New Repository')}
                </h3>
                <p>
                  {sourcePath || 'Enter a local folder path or GitHub URL'} · Python / JS / TS / Go
                  / Java / Rust / SQL
                </p>
              </div>
              <div className="repo-actions">
                <select
                  aria-label="Select repository"
                  value={repositoryId}
                  onChange={(event) => {
                    setRepositoryId(event.target.value)
                    const repo = repositories.find((item) => item.id === event.target.value)
                    if (repo) setSourcePath(repo.source_path ?? repo.github_url ?? '')
                  }}
                >
                  <option value="">New repository (local path or GitHub URL)</option>
                  {repositories.map((item) => (
                    <option value={item.id} key={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
                <button className="secondary" onClick={sync} disabled={busy}>
                  SYNC
                </button>
                <span className={snapshot ? 'indexed' : 'unverified'}>
                  ● {snapshot ? snapshot.status : 'NOT INDEXED'}
                </span>
              </div>
              {!repositoryId && (
                <input
                  className="path-input"
                  aria-label="Repository path or GitHub URL"
                  placeholder="e.g. C:\path\to\repo or https://github.com/owner/repo"
                  value={sourcePath}
                  onChange={(event) => setSourcePath(event.target.value)}
                />
              )}
              {snapshot && (
                <div className="commit-line">
                  snapshot {snapshot.snapshot_id} · commit {snapshot.commit_sha}
                </div>
              )}
            </section>
            <section className="composer">
              <div className="composer-label">
                <span>What are you planning to change?</span>
                <small>NATURAL LANGUAGE REQUIREMENT</small>
              </div>
              <textarea
                aria-label="Change request"
                value={request}
                onChange={(event) => setRequest(event.target.value)}
              />
              <button
                className="diff-toggle"
                aria-expanded={showDiff}
                onClick={() => setShowDiff((value) => !value)}
              >
                <GitCompareArrows size={16} /> Optional proposed Git diff <ChevronDown size={15} />
              </button>
              {showDiff && (
                <div className="diff-panel">
                  <textarea
                    aria-label="Proposed Git diff"
                    value={diff}
                    onChange={(event) => setDiff(event.target.value)}
                    placeholder={'diff --git a/path b/path\n--- a/path\n+++ b/path\n@@ ...'}
                  />
                  <p>
                    The patch is parsed and applied in an isolated copy. Repository code is never
                    executed.
                  </p>
                </div>
              )}
              <div className="composer-footer">
                <span>
                  <ShieldCheck size={15} /> Deterministic analysis · evidence-bound
                </span>
                <button onClick={simulate} disabled={busy || request.trim().length < 10}>
                  <Search size={17} /> SIMULATE CHANGE <ArrowRight size={17} />
                </button>
              </div>
            </section>
            <div className={`run-status ${error ? 'error' : ''}`} role="status" aria-live="polite">
              <i />
              {status}
              {error && ` — ${error}`}
            </div>
            {analysis && <Overview analysis={analysis} onTab={setTab} />}
          </>
        )}
        {analysis && tab === 'impact' && (
          <ImpactView
            analysis={analysis}
            onSelect={selectComponent}
            selected={selectedComponent}
          />
        )}
        {analysis && tab === 'risks' && (
          <RiskView
            analysis={analysis}
            evidenceById={evidenceById}
            pickEvidence={pickEvidence}
            feedback={feedback}
            onFeedback={recordFeedback}
          />
        )}
        {analysis && tab === 'evidence' && (
          <EvidenceView analysis={analysis} onSelect={setSelected} />
        )}
        {analysis && tab === 'tests' && (
          <TestView analysis={analysis} pickEvidence={pickEvidence} />
        )}
        {analysis && tab === 'decision' && (
          <DecisionView analysis={analysis} exportReport={exportReport} />
        )}
        {tab === 'precision' && <PrecisionDashboard />}
      </main>
      <footer className="app-footer">
        <span>ChangeTrace · Git-Native Change Impact &amp; State-Machine Simulator</span>
        <span>Deterministic · Evidence-Bound · Apache 2.0</span>
      </footer>
      <EvidenceDrawer evidence={selected} onClose={() => setSelected(undefined)} />
    </div>
  )
}
