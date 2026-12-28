import React, { useEffect, useRef, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Database,
  FlaskConical,
  Lock,
  Play,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import type {
  AuditEvent,
  Catalog,
  EvidenceManifest,
  QualitySummary,
  ResearchAnswer,
  TerminologyMeta,
  ValidationLabResult,
} from './types'
import {
  buildPlainEnglishPreview,
  suggestConditions,
  suggestLabs,
  suggestMedications,
  validateQueryForm,
  type QueryFormState,
} from './queryHelpers'

const TABS = [
  { id: 'overview', label: 'Overview', icon: Activity },
  { id: 'quality', label: 'Data Quality', icon: Database },
  { id: 'query', label: 'Cohort Explorer', icon: ShieldCheck },
  { id: 'privacy', label: 'Privacy & Audit', icon: Lock },
  { id: 'lab', label: 'Validation Lab', icon: FlaskConical },
] as const

type TabId = (typeof TABS)[number]['id']

export default function App() {
  const [tab, setTab] = useState<TabId>('overview')
  const [summary, setSummary] = useState<QualitySummary | null>(null)
  const [official, setOfficial] = useState<ResearchAnswer | null>(null)
  const [manifest, setManifest] = useState<EvidenceManifest | null>(null)
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [terminology, setTerminology] = useState<TerminologyMeta | null>(null)
  const [audit, setAudit] = useState<AuditEvent[]>([])
  const [initialLoading, setInitialLoading] = useState(true)
  const [dbUninitialized, setDbUninitialized] = useState(false)
  const [apiError, setApiError] = useState<string | null>(null)

  // Query builder state (populated dynamically from published Evidence Manifest)
  const [conditionCode, setConditionCode] = useState('')
  const [excludedConditionCode, setExcludedConditionCode] = useState('')
  const [genericDrug, setGenericDrug] = useState('')
  const [labCode, setLabCode] = useState('')
  const [labUnit, setLabUnit] = useState('')
  const [labOp, setLabOp] = useState('>')
  const [labValue, setLabValue] = useState('')
  const [minAge, setMinAge] = useState('')
  const [temporalRule, setTemporalRule] = useState('lab_after_first_drug')
  const [queryResult, setQueryResult] = useState<ResearchAnswer | null>(null)
  const [queryError, setQueryError] = useState<string | null>(null)
  const [queryStatusCode, setQueryStatusCode] = useState<number | null>(null)
  const [submittedPreview, setSubmittedPreview] = useState<string | null>(null)
  const [submittedFormKey, setSubmittedFormKey] = useState<string | null>(null)
  const [queryLoading, setQueryLoading] = useState(false)
  const queryRequestId = useRef(0)
  const abortRef = useRef<AbortController | null>(null)
  const chatRequestId = useRef(0)
  const chatAbortRef = useRef<AbortController | null>(null)
  const formEditVersion = useRef(0)
  const [labResult, setLabResult] = useState<ValidationLabResult | null>(null)
  const [labError, setLabError] = useState<string | null>(null)
  const [labLoading, setLabLoading] = useState(false)
  const [questionText, setQuestionText] = useState('')
  const [chatTurns, setChatTurns] = useState<{ role: 'user' | 'assistant'; content: string }[]>([])
  const [chatLoading, setChatLoading] = useState(false)
  const [aiProposalKey, setAiProposalKey] = useState<string | null>(null)

  const runValidationLab = async () => {
    setLabLoading(true)
    setLabError(null)
    try {
      const res = await fetch('/v1/validation-lab/run', { method: 'POST' })
      if (!res.ok) {
        setLabError(`Validation Lab request failed (HTTP ${res.status}).`)
        return
      }
      setLabResult(await res.json())
      await refreshAudit()
    } catch {
      setLabError('Unable to reach ClinGuard API for Validation Lab.')
    } finally {
      setLabLoading(false)
    }
  }

  const refreshAudit = async () => {
    try {
      const res = await fetch('/v1/audit/queries?limit=30')
      if (res.ok) {
        const data = await res.json()
        setAudit(data.events ?? [])
      }
    } catch {
      // handled globally
    }
  }

  useEffect(() => {
    const load = async () => {
      setInitialLoading(true)
      setDbUninitialized(false)
      setApiError(null)
      try {
        const hRes = await fetch('/health')
        if (!hRes.ok) throw new Error('Backend API unavailable — start FastAPI on port 8000')
        const healthData = await hRes.json()
        if (!healthData.database_ready) {
          setDbUninitialized(true)
          return
        }
        const [sRes, oRes, mRes, cRes, tRes, aRes] = await Promise.all([
          fetch('/v1/quality/summary'),
          fetch('/v1/cohorts/required'),
          fetch('/v1/reports/manifest'),
          fetch('/v1/metadata/catalog?limit=15'),
          fetch('/v1/metadata/terminology'),
          fetch('/v1/audit/queries?limit=30'),
        ])
        if (sRes.status === 503) {
          setDbUninitialized(true)
          return
        }
        if (!sRes.ok) throw new Error(`Failed to load summary (HTTP ${sRes.status})`)
        setSummary(await sRes.json())
        setOfficial(await oRes.json())
        if (mRes.ok) {
          const mData: EvidenceManifest = await mRes.json()
          setManifest(mData)
          const p = mData.required_research_question?.parameters
          if (p) {
            setConditionCode(p.diagnosis_code)
            setGenericDrug(p.ingredient)
            setLabCode(p.lab_code)
            setLabUnit(p.lab_unit)
            setLabOp(p.lab_operator)
            setLabValue(p.lab_threshold)
            setMinAge(String(p.minimum_age_at_first_medication))
            setTemporalRule(p.temporal_relation)
          }
        }
        if (cRes.ok) setCatalog(await cRes.json())
        if (tRes.ok) setTerminology(await tRes.json())
        if (aRes.ok) setAudit((await aRes.json()).events ?? [])
      } catch (err) {
        setApiError(err instanceof Error ? err.message : 'Failed to connect to ClinGuard API')
      } finally {
        setInitialLoading(false)
      }
    }
    load()
  }, [])

  const currentForm: QueryFormState = {
    conditionCode,
    excludedConditionCode,
    genericDrug,
    labCode,
    labUnit,
    labOp,
    labValue,
    minAge,
    temporalRule,
  }
  const currentFormKey = JSON.stringify(currentForm)
  const minFloor = summary?.min_cohort_size ?? 10
  const formValidation = validateQueryForm(currentForm)
  const livePreview = buildPlainEnglishPreview(currentForm, minFloor, terminology)
  const conditionSuggestions = suggestConditions(conditionCode, catalog, terminology)
  const medGuidance = suggestMedications(genericDrug, catalog, terminology)
  const labSuggestions = suggestLabs(labCode, catalog, terminology)
  const condLabels = terminology?.conditions ?? {}
  const labLabels = terminology?.labs ?? {}
  const hasDrug = genericDrug.trim().length > 0
  const hasLab = labCode.trim().length > 0
  const canUseTemporal = hasDrug && hasLab
  const filtersEditedSinceLastRun = Boolean(
    submittedFormKey && (queryResult || queryError) && submittedFormKey !== currentFormKey,
  )

  const cancelPendingQuery = () => {
    abortRef.current?.abort()
    abortRef.current = null
    queryRequestId.current += 1
    setQueryLoading(false)
  }

  const cancelPendingChat = () => {
    chatAbortRef.current?.abort()
    chatAbortRef.current = null
    chatRequestId.current += 1
    setChatLoading(false)
  }

  const markManualFormEdit = () => {
    formEditVersion.current += 1
    setAiProposalKey(null)
    if (chatLoading) {
      cancelPendingChat()
    }
  }

  const executeQuery = async (payload: Record<string, unknown>, previewSnapshot: string, formKeySnapshot: string) => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const reqId = ++queryRequestId.current
    setQueryLoading(true)
    setQueryResult(null)
    setQueryError(null)
    setQueryStatusCode(null)
    setSubmittedPreview(previewSnapshot)
    setSubmittedFormKey(formKeySnapshot)
    try {
      const res = await fetch('/v1/cohorts/count', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: controller.signal,
      })
      if (reqId !== queryRequestId.current) return
      setQueryStatusCode(res.status)
      let data: ResearchAnswer | null = null
      try {
        data = await res.json()
      } catch {
        data = null
      }
      if (reqId !== queryRequestId.current) return
      if (res.status >= 500) {
        setQueryError(
          res.status === 503
            ? 'The query service or disclosure ledger is unavailable. Check the local API and snapshot.'
            : data?.reason ?? `Unexpected server error (HTTP ${res.status}).`,
        )
        return
      }
      setQueryResult(data)
      if (aiProposalKey && aiProposalKey === formKeySnapshot) {
        const reply = res.status === 403 ? 'That count is suppressed by the disclosure policy.' :
          res.ok && typeof data?.patient_count === 'number' ? `The reviewed query matched ${data.patient_count} distinct patients.` :
          'The query could not be completed. Check the result panel for details.'
        setChatTurns((turns) => [...turns, { role: 'assistant', content: reply }])
      }
      await refreshAudit()
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return
      if (reqId !== queryRequestId.current) return
      setQueryError('Backend API unavailable — check that FastAPI is running on port 8000.')
    } finally {
      if (reqId === queryRequestId.current) {
        setQueryLoading(false)
      }
    }
  }

  const runCustomQuery = async (e: React.FormEvent) => {
    e.preventDefault()
    if (queryLoading || !formValidation.valid) return
    const effectiveTemporal = canUseTemporal ? temporalRule : 'any'
    const payload: Record<string, unknown> = {
      temporal_rule: effectiveTemporal,
    }
    if (conditionCode.trim()) payload.condition_code = conditionCode.trim()
    if (excludedConditionCode.trim()) payload.excluded_condition_code = excludedConditionCode.trim()
    if (genericDrug.trim()) {
      payload.generic_drug = genericDrug.trim().toLowerCase()
      if (minAge.trim()) payload.min_age_at_first_drug = Number(minAge.trim())
    }
    if (labCode.trim()) {
      payload.lab_code = labCode.trim()
      payload.lab_op = labOp
      if (labValue.trim()) payload.lab_value = labValue.trim()
      if (labUnit.trim()) payload.lab_unit = labUnit.trim()
    }
    await executeQuery(payload, livePreview, currentFormKey)
  }

  const resetToOfficialQuestion = () => {
    cancelPendingQuery()
    cancelPendingChat()
    formEditVersion.current += 1
    setAiProposalKey(null)
    const p = manifest?.required_research_question?.parameters
    if (p) {
      setConditionCode(p.diagnosis_code)
      setExcludedConditionCode('')
      setGenericDrug(p.ingredient)
      setLabCode(p.lab_code)
      setLabUnit(p.lab_unit)
      setLabOp(p.lab_operator)
      setLabValue(p.lab_threshold)
      setMinAge(String(p.minimum_age_at_first_medication))
      setTemporalRule(p.temporal_relation)
    }
    setQueryResult(null)
    setQueryError(null)
    setSubmittedPreview(null)
    setSubmittedFormKey(null)
  }

  const interpretQuestion = async () => {
    const message = questionText.trim()
    if (!message || chatLoading) return
    clearAllFilters()
    chatAbortRef.current?.abort()
    const controller = new AbortController()
    chatAbortRef.current = controller
    const reqId = ++chatRequestId.current
    const startFormVersion = formEditVersion.current
    const userTurn = { role: 'user' as const, content: message }
    const nextHistory = chatTurns.slice(-8)
    setChatTurns((turns) => [...turns, userTurn])
    setChatLoading(true)
    setQuestionText('')
    try {
      const response = await fetch('/v1/assistant/interpret', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message, history: nextHistory }),
        signal: controller.signal,
      })
      if (reqId !== chatRequestId.current) return
      const data = await response.json()
      if (reqId !== chatRequestId.current) return
      if (!response.ok) throw new Error(data.detail || 'Local AI request failed.')
      const reply = String(data.message || 'Please clarify your question.')
      setChatTurns((turns) => [...turns, { role: 'assistant', content: reply }])
      // Issue 8: Never let a late AI response overwrite filters edited by the researcher while waiting.
      if (data.status === 'ready' && data.query && formEditVersion.current === startFormVersion) {
        const q = data.query
        const form: QueryFormState = {
          conditionCode: q.condition_code ?? '', excludedConditionCode: q.excluded_condition_code ?? '', genericDrug: q.generic_drug ?? '',
          labCode: q.lab_code ?? '', labUnit: q.lab_unit ?? '', labOp: q.lab_op ?? '>',
          labValue: q.lab_value == null ? '' : String(q.lab_value),
          minAge: q.min_age_at_first_drug == null ? '' : String(q.min_age_at_first_drug),
          temporalRule: q.temporal_rule ?? 'any',
        }
        setConditionCode(form.conditionCode); setExcludedConditionCode(form.excludedConditionCode); setGenericDrug(form.genericDrug); setLabCode(form.labCode)
        setLabUnit(form.labUnit); setLabOp(form.labOp); setLabValue(form.labValue)
        setMinAge(form.minAge); setTemporalRule(form.temporalRule)
        setAiProposalKey(JSON.stringify(form))
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return
      if (reqId !== chatRequestId.current) return
      const errMsg = err instanceof Error ? err.message : 'Local AI request failed.'
      setChatTurns((turns) => [...turns, { role: 'assistant', content: errMsg }])
    } finally {
      if (reqId === chatRequestId.current) {
        setChatLoading(false)
      }
    }
  }

  const clearAllFilters = () => {
    cancelPendingQuery()
    cancelPendingChat()
    formEditVersion.current += 1
    setAiProposalKey(null)
    setConditionCode('')
    setExcludedConditionCode('')
    setGenericDrug('')
    setLabCode('')
    setLabUnit('')
    setLabValue('')
    setMinAge('')
    setTemporalRule('any')
    setQueryResult(null)
    setQueryError(null)
    setSubmittedPreview(null)
    setSubmittedFormKey(null)
  }

  const runSuppressionDemo = async () => {
    if (queryLoading) return
    const nextForm: QueryFormState = {
      conditionCode: 'NONEXISTENT-999',
      excludedConditionCode: '',
      genericDrug: '',
      labCode: '',
      labUnit: '',
      labOp: '>',
      labValue: '',
      minAge: '',
      temporalRule: 'any',
    }
    setConditionCode(nextForm.conditionCode)
    setExcludedConditionCode('')
    setGenericDrug('')
    setLabCode('')
    setLabUnit('')
    setLabValue('')
    setMinAge('')
    setTemporalRule('any')
    await executeQuery(
      { condition_code: 'NONEXISTENT-999' },
      buildPlainEnglishPreview(nextForm, minFloor, terminology),
      JSON.stringify(nextForm),
    )
  }

  const openRealBoundaryProof = async () => {
    setTab('lab')
    await runValidationLab()
  }

  const totalInput = summary
    ? Object.values(summary.reconciliation).reduce((s, r) => s + r.input_rows, 0)
    : 0
  const totalDedup = summary
    ? Object.values(summary.reconciliation).reduce((s, r) => s + r.deduplicated_rows, 0)
    : 0
  const totalQuar = summary
    ? Object.values(summary.reconciliation).reduce((s, r) => s + r.quarantined_rows, 0)
    : 0

  const chartData = summary
    ? Object.entries(summary.reconciliation).map(([name, rec]) => ({
        name,
        accepted: rec.accepted_rows,
        issues: rec.deduplicated_rows + rec.quarantined_rows,
      }))
    : []

  return (
    <div className="mx-auto max-w-7xl px-6 py-8">
      {/* Header */}
      <header className="mb-8 flex flex-col justify-between gap-4 border-b border-slate-800 pb-6 md:flex-row md:items-center">
        <div className="flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-teal-500/15 text-teal-400 ring-1 ring-teal-500/30">
            <ShieldCheck className="h-6 w-6" />
          </div>
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-white">ClinGuard</h1>
            <p className="text-sm text-slate-400">
              Privacy-Preserving Clinical Data Platform · Dumroo Hackathon 2026
            </p>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          {TABS.map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              className={`flex items-center gap-2 rounded-lg px-3.5 py-2 text-sm font-medium transition ${
                tab === id
                  ? 'bg-teal-500/20 text-teal-300 ring-1 ring-teal-500/40'
                  : 'text-slate-400 hover:bg-slate-800/80 hover:text-slate-200'
              }`}
            >
              <Icon className="h-4 w-4" />
              {label}
            </button>
          ))}
        </div>
      </header>

      {initialLoading && (
        <div className="mb-6 rounded-xl border border-slate-800 bg-slate-900/70 p-4 text-sm text-slate-300">
          Loading ClinGuard snapshot metadata and evidence manifest...
        </div>
      )}

      {dbUninitialized && (
        <div className="mb-6 flex items-center gap-3 rounded-xl border border-amber-500/30 bg-amber-500/10 p-4 text-sm text-amber-200">
          <AlertTriangle className="h-5 w-5 shrink-0" />
          <span>
            Clinical database snapshot is not initialized. Run{' '}
            <code className="font-mono text-amber-100">python -m clinguard.cli build --data-dir &lt;path&gt;</code>{' '}
            and refresh.
          </span>
        </div>
      )}

      {apiError && (
        <div className="mb-6 flex items-center gap-3 rounded-xl border border-rose-500/30 bg-rose-500/10 p-4 text-sm text-rose-200">
          <AlertTriangle className="h-5 w-5 shrink-0" />
          <span>{apiError}</span>
        </div>
      )}

      {/* OVERVIEW */}
      {tab === 'overview' && summary && (
        <div className="space-y-6">
          {/* KPI Strip */}
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <KpiCard label="Total Rows Ingested" value={totalInput.toLocaleString()} sub={`${summary.timings.total_seconds.toFixed(2)}s full pipeline`} />
            <KpiCard label="Deduplicated Rows" value={totalDedup.toLocaleString()} sub="Logged in quarantine_log" />
            <KpiCard label="Quarantined Anomalies" value={totalQuar.toLocaleString()} sub="Zero silent drops" />
            <KpiCard
              label="Evidence Manifest"
              value={summary.date_shift_enabled ? 'SHIFTED + VERIFIED' : 'VERIFIED'}
              sub={
                summary.run_id
                  ? `Run ${summary.run_id.slice(0, 15)} · ${summary.timings.cohort_query_ms ?? '—'}ms`
                  : 'Reproducible manifest'
              }
              accent="teal"
            />
          </div>

          {/* Official Research Question Hero */}
          <div className="rounded-2xl border border-teal-500/30 bg-gradient-to-br from-slate-900 to-teal-950/30 p-6">
            <div className="flex flex-col justify-between gap-4 md:flex-row md:items-center">
              <div className="max-w-3xl">
                <p className="mb-1 text-xs font-semibold uppercase tracking-wider text-teal-400">
                  Official Hackathon Research Question (Computed Dynamically)
                </p>
                <p className="text-base leading-relaxed text-slate-200">
                  {official?.question}
                </p>
                <p className="mt-2 text-xs text-slate-400">
                  {manifest?.required_research_question?.parameters ? (
                    <>
                      Config-driven ({manifest.required_research_question.name}) · Strict calendar dates as written · Age ≥{' '}
                      {manifest.required_research_question.parameters.minimum_age_at_first_medication} on earliest{' '}
                      <code className="text-slate-300">{manifest.required_research_question.parameters.ingredient}</code> · Diagnosis{' '}
                      <code className="text-slate-300">{manifest.required_research_question.parameters.diagnosis_code}</code> · Lab{' '}
                      <code className="text-slate-300">{manifest.required_research_question.parameters.lab_code}</code>{' '}
                      {manifest.required_research_question.parameters.lab_operator}{' '}
                      {manifest.required_research_question.parameters.lab_threshold}
                      {manifest.required_research_question.parameters.lab_unit} (
                      {manifest.required_research_question.parameters.temporal_relation})
                    </>
                  ) : (
                    'Config-driven research question loaded from mappings/research_question.json'
                  )}
                </p>
              </div>
              <div className="shrink-0 rounded-xl bg-slate-950/80 px-6 py-4 text-center ring-1 ring-teal-500/40">
                <div className="text-4xl font-extrabold text-teal-300">
                  {official?.patient_count ?? '—'}
                </div>
                <div className="mt-1 text-xs text-slate-400">distinct patients</div>
              </div>
            </div>
          </div>

          {/* Chart */}
          <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
            <h2 className="mb-4 text-sm font-semibold uppercase tracking-wider text-slate-300">
              Accepted Rows by Table (Log-Scaled Context in Table Below)
            </h2>
            <div className="h-64 w-full">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={chartData}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                  <XAxis dataKey="name" stroke="#94a3b8" fontSize={12} />
                  <YAxis stroke="#94a3b8" fontSize={12} />
                  <Tooltip
                    contentStyle={{
                      backgroundColor: '#0f172a',
                      border: '1px solid #334155',
                      borderRadius: '8px',
                    }}
                  />
                  <Bar dataKey="accepted" fill="#14b8a6" radius={[6, 6, 0, 0]} name="Accepted Rows" />
                  <Bar dataKey="issues" fill="#f59e0b" radius={[6, 6, 0, 0]} name="Dedup + Quarantined" />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
        </div>
      )}

      {/* DATA QUALITY */}
      {tab === 'quality' && summary && (
        <div className="space-y-6">
          <div className="overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/70">
            <div className="border-b border-slate-800 px-6 py-4">
              <h2 className="text-base font-semibold text-white">Row Reconciliation Ledger</h2>
              <p className="text-xs text-slate-400">
                Invariant: Input Rows == Accepted + Deduplicated + Quarantined
              </p>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="bg-slate-950/60 text-xs uppercase text-slate-400">
                  <tr>
                    <th className="px-6 py-3">Table</th>
                    <th className="px-6 py-3 text-right">Input</th>
                    <th className="px-6 py-3 text-right">Accepted</th>
                    <th className="px-6 py-3 text-right">Deduplicated</th>
                    <th className="px-6 py-3 text-right">Quarantined</th>
                    <th className="px-6 py-3 text-center">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800">
                  {Object.entries(summary.reconciliation).map(([name, rec]) => (
                    <tr key={name} className="hover:bg-slate-800/40">
                      <td className="px-6 py-3 font-medium text-white">{rec.file}</td>
                      <td className="px-6 py-3 text-right font-mono text-slate-300">{rec.input_rows.toLocaleString()}</td>
                      <td className="px-6 py-3 text-right font-mono text-teal-300">{rec.accepted_rows.toLocaleString()}</td>
                      <td className="px-6 py-3 text-right font-mono text-amber-300">{rec.deduplicated_rows.toLocaleString()}</td>
                      <td className="px-6 py-3 text-right font-mono text-rose-300">{rec.quarantined_rows.toLocaleString()}</td>
                      <td className="px-6 py-3 text-center">
                        <span className="inline-flex items-center gap-1 rounded-full bg-teal-500/15 px-2.5 py-0.5 text-xs font-medium text-teal-300">
                          <CheckCircle2 className="h-3.5 w-3.5" />
                          {rec.reconciled ? 'RECONCILED' : 'ERROR'}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/70">
            <div className="border-b border-slate-800 px-6 py-4">
              <h2 className="text-base font-semibold text-white">Triggered Disposition Rules</h2>
              <p className="text-xs text-slate-400">Zero raw PII stored in disposition reports</p>
            </div>
            <table className="w-full text-left text-sm">
              <thead className="bg-slate-950/60 text-xs uppercase text-slate-400">
                <tr>
                  <th className="px-6 py-3">Source File</th>
                  <th className="px-6 py-3">Disposition</th>
                  <th className="px-6 py-3">Rule ID</th>
                  <th className="px-6 py-3">Reason</th>
                  <th className="px-6 py-3 text-right">Rows</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800">
                {summary.rule_breakdown.map((r, idx) => (
                  <tr key={idx}>
                    <td className="px-6 py-3 text-slate-200">{r.source_file}</td>
                    <td className="px-6 py-3">
                      <span
                        className={`rounded px-2 py-0.5 text-xs font-semibold ${
                          r.disposition === 'QUARANTINED'
                            ? 'bg-rose-500/15 text-rose-300'
                            : 'bg-amber-500/15 text-amber-300'
                        }`}
                      >
                        {r.disposition}
                      </span>
                    </td>
                    <td className="px-6 py-3 font-mono text-xs text-slate-300">{r.rule_id}</td>
                    <td className="px-6 py-3 text-slate-400">{r.reason}</td>
                    <td className="px-6 py-3 text-right font-mono text-white">{r.count.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {summary.warnings && summary.warnings.length > 0 && (
            <div className="overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/70">
              <div className="border-b border-slate-800 px-6 py-4">
                <h2 className="text-base font-semibold text-white">Non-Terminal Quality Warnings</h2>
                <p className="text-xs text-slate-400">
                  Valid primary facts preserved while flagging secondary anomalies (e.g., invalid optional STOP)
                </p>
              </div>
              <table className="w-full text-left text-sm">
                <thead className="bg-slate-950/60 text-xs uppercase text-slate-400">
                  <tr>
                    <th className="px-6 py-3">Source File</th>
                    <th className="px-6 py-3">Rule ID</th>
                    <th className="px-6 py-3">Action Taken</th>
                    <th className="px-6 py-3 text-right">Rows</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800">
                  {summary.warnings.map((w, idx) => (
                    <tr key={idx}>
                      <td className="px-6 py-3 text-slate-200">{w.source_file}</td>
                      <td className="px-6 py-3 font-mono text-xs text-amber-300">{w.rule_id}</td>
                      <td className="px-6 py-3 text-slate-400">{w.action}</td>
                      <td className="px-6 py-3 text-right font-mono text-white">{w.count.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {(summary.terminology_coverage || summary.lab_unit_coverage) && (
            <div className="grid gap-6 md:grid-cols-2">
              {summary.terminology_coverage && (
                <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
                  <h2 className="text-base font-semibold text-white">Medication Terminology Coverage</h2>
                  <p className="mt-1 text-xs text-slate-400">
                    Verified RxNorm → ingredient bridge (explicit UNMAPPED tracking, zero substring guessing)
                  </p>
                  <div className="mt-4 grid grid-cols-2 gap-3 text-xs">
                    <div className="rounded-lg bg-slate-950/70 p-3">
                      <div className="text-slate-400">Mapped Rows</div>
                      <div className="mt-1 font-mono text-lg font-bold text-teal-300">
                        {summary.terminology_coverage.mapped_medication_rows.toLocaleString()}
                      </div>
                      <div className="text-slate-500">
                        {summary.terminology_coverage.mapped_rxnorm_codes} RxNorm codes
                      </div>
                    </div>
                    <div className="rounded-lg bg-slate-950/70 p-3">
                      <div className="text-slate-400">Explicitly Unmapped</div>
                      <div className="mt-1 font-mono text-lg font-bold text-amber-300">
                        {summary.terminology_coverage.unmapped_medication_rows.toLocaleString()}
                      </div>
                      <div className="text-slate-500">
                        {summary.terminology_coverage.unmapped_rxnorm_codes} RxNorm codes
                      </div>
                    </div>
                  </div>
                </div>
              )}

              {summary.lab_unit_coverage && (
                <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
                  <h2 className="text-base font-semibold text-white">Lab Unit Governance</h2>
                  <p className="mt-1 text-xs text-slate-400">
                    One canonical unit per LOINC code; mixed-unit codes refuse un-united queries
                  </p>
                  <div className="mt-4 grid grid-cols-3 gap-3 text-xs">
                    <div className="rounded-lg bg-slate-950/70 p-3">
                      <div className="text-slate-400">Controlled</div>
                      <div className="mt-1 font-mono text-lg font-bold text-teal-300">
                        {summary.lab_unit_coverage.controlled_codes}
                      </div>
                    </div>
                    <div className="rounded-lg bg-slate-950/70 p-3">
                      <div className="text-slate-400">Single-Unit</div>
                      <div className="mt-1 font-mono text-lg font-bold text-slate-200">
                        {summary.lab_unit_coverage.single_unit_unverified_codes}
                      </div>
                    </div>
                    <div className="rounded-lg bg-slate-950/70 p-3">
                      <div className="text-slate-400">Mixed-Unit</div>
                      <div className="mt-1 font-mono text-lg font-bold text-rose-300">
                        {summary.lab_unit_coverage.mixed_unit_unsupported_codes}
                      </div>
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* SAFE QUERY BUILDER */}
      {tab === 'query' && (
        <div className="grid gap-6 lg:grid-cols-5">
          <section className="space-y-3 rounded-2xl border border-teal-500/30 bg-slate-900/70 p-6 lg:col-span-5">
            <h2 className="text-base font-semibold text-white">Ask the local AI research assistant</h2>
            <p className="text-sm text-slate-400">Ask about supported diagnoses, medications or lab results, for example “How many patients with hypertension take lisinopril?” or “How many have cholesterol above 200 mg/dL?” For other conditions and tests, include the SNOMED or LOINC code. Your question stays local. Review all proposed filters before running; avoid patient identifiers.</p>
            <div className="space-y-2" aria-live="polite">{chatTurns.map((turn, index) => <div key={index} className={`rounded-lg px-3 py-2 text-sm ${turn.role === 'user' ? 'bg-slate-800 text-white' : 'bg-teal-950/50 text-teal-100'}`}><strong>{turn.role === 'user' ? 'You' : 'Assistant'}:</strong> {turn.content}</div>)}</div>
            <label htmlFor="clinical-question" className="sr-only">Clinical question</label>
            <textarea id="clinical-question" value={questionText} disabled={chatLoading} maxLength={2000} onChange={(e) => { setQuestionText(e.target.value); clearAllFilters() }} rows={3} placeholder="How many patients with hypertension have taken metformin?" className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white" />
            <button type="button" onClick={interpretQuestion} disabled={chatLoading || !questionText.trim()} className="rounded-lg bg-teal-500 px-4 py-2 text-sm font-semibold text-slate-950 hover:bg-teal-400 disabled:opacity-50">{chatLoading ? 'Thinking locally…' : 'Ask assistant'}</button>
            <button type="button" onClick={() => { cancelPendingChat(); setChatTurns([]); setQuestionText(''); clearAllFilters() }} className="ml-2 rounded-lg bg-slate-800 px-4 py-2 text-sm text-slate-200 hover:bg-slate-700">{chatLoading ? 'Cancel & Reset' : 'New conversation'}</button>
          </section>
          <form
            onSubmit={runCustomQuery}
            onChange={markManualFormEdit}
            className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-6 lg:col-span-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-base font-semibold text-white">Aggregate Cohort Query Builder</h2>
              <div className="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  onClick={resetToOfficialQuestion}
                  className="rounded-lg bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700"
                >
                  Official Preset
                </button>
                <button
                  type="button"
                  onClick={clearAllFilters}
                  className="rounded-lg bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-300 hover:bg-slate-700"
                >
                  Clear All
                </button>
                <button
                  type="button"
                  onClick={runSuppressionDemo}
                  className="rounded-lg bg-rose-500/15 px-2.5 py-1.5 text-xs font-medium text-rose-300 ring-1 ring-rose-500/30 hover:bg-rose-500/25"
                >
                  Test &lt;{minFloor} Suppression
                </button>
                <button
                  type="button"
                  onClick={openRealBoundaryProof}
                  className="rounded-lg bg-teal-500/15 px-2.5 py-1.5 text-xs font-medium text-teal-300 ring-1 ring-teal-500/30 hover:bg-teal-500/25"
                >
                  Verify 0/1/9/10/11 Boundary
                </button>
              </div>
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Diagnosis (search by name or SNOMED code)">
                <input
                  value={conditionCode}
                  onChange={(e) => setConditionCode(e.target.value)}
                  list="cond-list"
                  placeholder="Search diagnosis name or SNOMED code"
                  aria-label="Diagnosis SNOMED code or name"
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
                />
                <datalist id="cond-list">
                  {catalog?.conditions.map((c) => (
                    <option key={c.code} value={c.code}>
                      {condLabels[c.code] ? `${condLabels[c.code]} (${c.code})` : c.label}
                    </option>
                  ))}
                </datalist>
                {condLabels[conditionCode.trim()] && (
                  <p className="text-[11px] text-teal-300">
                    Matched: {condLabels[conditionCode.trim()]} · SNOMED {conditionCode.trim()}
                  </p>
                )}
                {conditionSuggestions.length > 0 && (
                  <div className="flex flex-wrap gap-1 pt-1">
                    {conditionSuggestions.map((s) => (
                      <button
                        key={s.value}
                        type="button"
                        onClick={() => setConditionCode(s.value)}
                        className="rounded bg-teal-500/15 px-2 py-0.5 text-[11px] text-teal-200 ring-1 ring-teal-500/30 hover:bg-teal-500/25"
                      >
                        Use {s.label}
                      </button>
                    ))}
                  </div>
                )}
                {formValidation.conditionNotice && (
                  <p className="text-[11px] text-amber-300">{formValidation.conditionNotice}</p>
                )}
              </Field>

              <Field label="Exclude recorded diagnosis (SNOMED code)">
                <input value={excludedConditionCode} onChange={(e) => setExcludedConditionCode(e.target.value)}
                  aria-label="Excluded diagnosis SNOMED code" placeholder="Optional SNOMED code"
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white" />
                <p className="text-[11px] text-slate-400">Excludes patients with this recorded diagnosis at any date; absence of a record does not prove absence of disease.</p>
              </Field>

              <Field label="Generic Drug Ingredient">
                <input
                  value={genericDrug}
                  onChange={(e) => {
                    const next = e.target.value
                    setGenericDrug(next)
                    if (!next.trim()) {
                      setMinAge('')
                      setTemporalRule('any')
                    }
                  }}
                  list="drug-list"
                  placeholder="Enter verified generic drug ingredient"
                  aria-label="Generic drug ingredient"
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
                />
                <datalist id="drug-list">
                  {catalog?.drugs.map((d) => (
                    <option key={d.ingredient} value={d.ingredient} />
                  ))}
                </datalist>
                {medGuidance.suggestions.length > 0 && (
                  <div className="flex flex-wrap gap-1 pt-1">
                    {medGuidance.suggestions.map((s) => (
                      <button
                        key={s.value}
                        type="button"
                        onClick={() => setGenericDrug(s.value)}
                        className="rounded bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-200 ring-1 ring-amber-500/30 hover:bg-amber-500/25"
                      >
                        Did you mean {s.label}? ({s.reason})
                      </button>
                    ))}
                  </div>
                )}
                {medGuidance.notice && (
                  <p className="text-[11px] text-amber-300">{medGuidance.notice}</p>
                )}
              </Field>

              <Field label="Lab Test (search by name or LOINC code)">
                <input
                  value={labCode}
                  onChange={(e) => {
                    const next = e.target.value
                    setLabCode(next)
                    if (!next.trim()) {
                      setLabValue('')
                      setLabUnit('')
                      setTemporalRule('any')
                    }
                  }}
                  list="lab-list"
                  placeholder="Search lab name or LOINC code"
                  aria-label="Lab LOINC code or name"
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
                />
                <datalist id="lab-list">
                  {catalog?.labs.map((l) => (
                    <option key={`${l.code}-${l.unit}`} value={l.code}>
                      {labLabels[l.code]?.name ?? l.label} ({l.unit || 'unitless'})
                    </option>
                  ))}
                </datalist>
                {labLabels[labCode.trim()] && (
                  <p className="text-[11px] text-teal-300">
                    Matched: {labLabels[labCode.trim()].name} · LOINC {labCode.trim()}
                  </p>
                )}
                {labSuggestions.length > 0 && (
                  <div className="flex flex-wrap gap-1 pt-1">
                    {labSuggestions.map((s) => (
                      <button
                        key={s.value}
                        type="button"
                        onClick={() => {
                          setLabCode(s.value)
                          if (s.unit && !labUnit.trim()) setLabUnit(s.unit)
                        }}
                        className="rounded bg-teal-500/15 px-2 py-0.5 text-[11px] text-teal-200 ring-1 ring-teal-500/30 hover:bg-teal-500/25"
                      >
                        Use {s.label}
                      </button>
                    ))}
                  </div>
                )}
              </Field>

              <Field label="Lab Unit (required for mixed-unit codes)">
                <input
                  value={labUnit}
                  onChange={(e) => setLabUnit(e.target.value)}
                  disabled={!hasLab}
                  placeholder={hasLab ? 'e.g. %, mg/dL, U/L' : 'Select a lab test first'}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:cursor-not-allowed disabled:opacity-45"
                />
              </Field>

              <div className="grid grid-cols-2 gap-2">
                <Field label="Operator">
                  <select
                    value={labOp}
                    onChange={(e) => setLabOp(e.target.value)}
                    disabled={!hasLab}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:cursor-not-allowed disabled:opacity-45"
                  >
                    <option value=">">&gt; (above)</option>
                    <option value=">=">&gt;= (at or above)</option>
                    <option value="<">&lt; (below)</option>
                    <option value="<=">&lt;= (at or below)</option>
                    <option value="=">= (equal)</option>
                  </select>
                </Field>
                <Field label="Threshold (exact decimal)">
                  <input
                    value={labValue}
                    onChange={(e) => setLabValue(e.target.value)}
                    disabled={!hasLab}
                    type="text"
                    inputMode="decimal"
                    placeholder={hasLab ? 'Enter exact decimal threshold' : 'Select a lab test'}
                    className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:cursor-not-allowed disabled:opacity-45"
                  />
                  {formValidation.thresholdError && hasLab && (
                    <p className="text-[11px] text-rose-300">{formValidation.thresholdError}</p>
                  )}
                </Field>
              </div>

              <Field label="Min Age at First Drug">
                <input
                  value={minAge}
                  onChange={(e) => setMinAge(e.target.value)}
                  disabled={!hasDrug}
                  type="text"
                  inputMode="numeric"
                  placeholder={hasDrug ? 'Whole years (0–130)' : 'Requires a medication filter'}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:cursor-not-allowed disabled:opacity-45"
                />
                {formValidation.ageError && hasDrug && (
                  <p className="text-[11px] text-rose-300">{formValidation.ageError}</p>
                )}
              </Field>

              <Field label="Timing of Laboratory Test">
                <select
                  value={canUseTemporal ? temporalRule : 'any'}
                  onChange={(e) => setTemporalRule(e.target.value)}
                  disabled={!canUseTemporal}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:cursor-not-allowed disabled:opacity-45"
                >
                  <option value="lab_after_first_drug">Strictly after first medication day</option>
                  <option value="lab_on_or_after_first_drug">On or after first medication day</option>
                  <option value="any">Any date</option>
                </select>
                {!canUseTemporal && (
                  <p className="text-[11px] text-slate-500">Select both a medication and a lab test to enable temporal rules.</p>
                )}
              </Field>
            </div>

            {/* Live Plain-English Research Question Preview */}
            <div className="rounded-xl border border-slate-800 bg-slate-950/70 p-4">
              <div className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-teal-400">
                Generated Research Question Preview
              </div>
              <p className="text-xs leading-relaxed text-slate-200">{livePreview}</p>
            </div>

            {!formValidation.valid && formValidation.blockingReason && (
              <p className="text-xs text-amber-300">
                Cannot run yet: {formValidation.blockingReason}
              </p>
            )}

            <button
              type="submit"
              disabled={queryLoading || !formValidation.valid}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-teal-500 px-4 py-2.5 text-sm font-semibold text-slate-950 hover:bg-teal-400 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Play className="h-4 w-4" />
              {queryLoading ? 'Running query...' : 'Run Safe Aggregate Query'}
            </button>
          </form>

          <div className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-6 lg:col-span-2">
            <h2 className="text-base font-semibold text-white">Query Result</h2>
            {filtersEditedSinceLastRun && (
              <div className="flex items-start gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <span>
                  Filters were edited after this result was computed. Click <strong>Run Safe Aggregate Query</strong> to update.
                </span>
              </div>
            )}
            {submittedPreview && !queryLoading && (queryResult || queryError) && (
              <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 text-[11px] text-slate-400">
                <span className="font-semibold text-slate-300">Executed query: </span>
                {submittedPreview}
              </div>
            )}
            {queryLoading && (
              <p className="text-sm text-teal-300">Executing parameterized cohort query...</p>
            )}
            {!queryLoading && !queryResult && !queryError && (
              <p className="text-sm text-slate-400">
                Submit a query to see aggregate distinct-patient counts. Any cohort under{' '}
                {minFloor} is strictly refused with HTTP 403.
              </p>
            )}
            {!queryLoading && queryError && (
              <div className="space-y-2 rounded-xl border border-rose-500/40 bg-rose-500/10 p-5">
                <div className="flex items-center gap-2 text-sm font-bold text-rose-300">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>{queryStatusCode ? `HTTP ${queryStatusCode} — Request Failed` : 'Backend Unavailable'}</span>
                </div>
                <p className="text-xs text-rose-200/90">{queryError}</p>
              </div>
            )}
            {!queryLoading && queryResult?.status === 'ok' && (
              <div className="space-y-4">
                <div className="rounded-xl bg-teal-500/10 p-5 text-center ring-1 ring-teal-500/30">
                  <div className="text-5xl font-extrabold text-teal-300">{queryResult.patient_count}</div>
                  <div className="mt-1 text-xs uppercase tracking-wider text-slate-400">
                    distinct patients (sig: {queryResult.query_signature})
                  </div>
                </div>
                {queryResult.differencing_warning && (
                  <div className="flex items-start gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200">
                    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                    <span>{queryResult.differencing_note}</span>
                  </div>
                )}
                {queryResult.execution_trace && queryResult.execution_trace.length > 0 && (
                  <div className="rounded-xl border border-slate-800 bg-slate-950/70 p-3.5">
                    <div className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-teal-400">
                      Step-by-Step Query Execution Trace ({queryResult.execution_trace.length} steps)
                    </div>
                    <ol className="space-y-2 text-[11px]">
                      {queryResult.execution_trace.map((st) => (
                        <li key={st.step} className="flex items-start gap-2">
                          <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-teal-500/20 font-mono text-[10px] font-bold text-teal-300">
                            {st.step}
                          </span>
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-semibold text-slate-200">{st.stage}</span>
                              {st.duration_ms > 0 && (
                                <span className="font-mono text-[10px] text-slate-500">
                                  {st.duration_ms.toFixed(1)}ms
                                </span>
                              )}
                            </div>
                            <p className="mt-0.5 break-words text-slate-400">{st.detail}</p>
                          </div>
                        </li>
                      ))}
                    </ol>
                  </div>
                )}
              </div>
            )}
            {!queryLoading && queryResult?.status === 'suppressed' && (
              <div className="space-y-3 rounded-xl border border-rose-500/40 bg-rose-500/10 p-5 text-center">
                <ShieldAlert className="mx-auto h-10 w-10 text-rose-400" />
                <div className="text-lg font-bold text-rose-300">HTTP 403 — Cohort Suppressed</div>
                <p className="text-xs text-rose-200/80">
                  The count was withheld under the disclosure policy. This can happen for a small cohort or because the result is too close to a previously released count.
                </p>
                <button
                  type="button"
                  onClick={openRealBoundaryProof}
                  className="mx-auto mt-1 rounded-lg bg-rose-500/20 px-3 py-1.5 text-xs font-medium text-rose-200 ring-1 ring-rose-500/40 hover:bg-rose-500/30"
                >
                  Prove Real 0 / 1 / 9 / 10 / 11 Boundaries in Validation Lab →
                </button>
              </div>
            )}
            {!queryLoading && (queryResult?.status === 'invalid_request' || queryResult?.detail) && (
              <div className="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-5">
                <div className="flex items-center gap-2 text-sm font-bold text-amber-300">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>HTTP 422 — Invalid Query Rejected</span>
                </div>
                <p className="text-xs text-amber-200/90">
                  {queryResult.detail ?? queryResult.reason ?? 'Request failed strict schema validation.'}
                </p>
                {queryResult.fields && queryResult.fields.length > 0 && (
                  <ul className="space-y-1 pt-1 font-mono text-[11px] text-amber-200/80">
                    {queryResult.fields.map((f, idx) => (
                      <li key={idx}>
                        {f.field}: {f.error_type}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {/* PRIVACY & AUDIT */}
      {tab === 'privacy' && summary && (
        <div className="grid gap-6 lg:grid-cols-2">
          <div className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
            <h2 className="text-base font-semibold text-white">Active Privacy Controls</h2>
            <ul className="space-y-2 text-sm text-slate-300">
              {summary.privacy_controls.map((c) => (
                <li key={c} className="flex items-center gap-2">
                  <CheckCircle2 className="h-4 w-4 shrink-0 text-teal-400" />
                  <span>{c}</span>
                </li>
              ))}
            </ul>
            {summary.pii_columns_replaced_with_internal_tokens &&
              summary.pii_columns_replaced_with_internal_tokens.length > 0 && (
                <div className="pt-2">
                  <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-400">
                    Internal HMAC-SHA256 Identifier Replacements ({summary.pii_columns_replaced_with_internal_tokens.length})
                  </h3>
                  <div className="flex flex-wrap gap-1.5">
                    {summary.pii_columns_replaced_with_internal_tokens.map((tok) => (
                      <span
                        key={tok}
                        className="rounded bg-teal-500/10 px-2 py-0.5 font-mono text-xs text-teal-300 ring-1 ring-teal-500/20"
                      >
                        {tok}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            <div className="pt-2">
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-400">
                Raw Direct PII &amp; Free-Text Columns Dropped Before Publish ({summary.pii_columns_dropped.length})
              </h3>
              <div className="flex flex-wrap gap-1.5">
                {summary.pii_columns_dropped.map((col) => (
                  <span
                    key={col}
                    className="rounded bg-slate-800 px-2 py-0.5 font-mono text-xs text-slate-300"
                  >
                    {col}
                  </span>
                ))}
              </div>
            </div>
          </div>

          <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
            <h2 className="mb-3 text-base font-semibold text-white">Recent Query Audit Log</h2>
            <div className="max-h-80 space-y-2 overflow-y-auto pr-1">
              {audit.length === 0 && (
                <p className="text-sm text-slate-400">No queries logged yet.</p>
              )}
              {audit
                .slice()
                .reverse()
                .map((ev) => (
                  <div
                    key={ev.audit_id}
                    className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 text-xs"
                  >
                    <div className="flex items-center justify-between">
                      <span
                        className={`font-semibold ${
                          ev.status === 'SUPPRESSED' ? 'text-rose-300' : 'text-teal-300'
                        }`}
                      >
                        {ev.status} ({ev.returned_count_bucket})
                      </span>
                      <span className="font-mono text-slate-500">{ev.query_signature}</span>
                    </div>
                    <p className="mt-1 text-slate-400">{ev.note}</p>
                    {ev.differencing_warning && (
                      <p className="mt-1 text-amber-300">⚠ Differencing risk flagged</p>
                    )}
                  </div>
                ))}
            </div>
          </div>
        </div>
      )}
      {/* VALIDATION LAB */}
      {tab === 'lab' && (
        <div className="space-y-6">
          <div className="flex flex-col justify-between gap-4 rounded-2xl border border-teal-500/30 bg-slate-900/70 p-6 md:flex-row md:items-center">
            <div>
              <h2 className="text-base font-semibold text-white">Pipeline Validation Lab (Live Sandbox)</h2>
              <p className="mt-1 text-sm text-slate-400">
                Executes 7 real bad-input &amp; privacy-boundary scenarios (including exact 0 / 1 / 9 / 10 / 11 real-cohort boundary verification) against the actual ClinGuard ETL pipeline and disclosure gate inside an isolated temporary directory — zero mocked outcomes, zero changes to your published snapshot.
              </p>
            </div>
            <button
              onClick={runValidationLab}
              disabled={labLoading}
              className="flex shrink-0 items-center justify-center gap-2 rounded-lg bg-teal-500 px-4 py-2.5 text-sm font-semibold text-slate-950 hover:bg-teal-400 disabled:opacity-60"
            >
              <FlaskConical className="h-4 w-4" />
              {labLoading ? 'Running Live Suite...' : 'Run Live Bad-Input Suite'}
            </button>
          </div>

          {labError && (
            <div className="flex items-center gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-200">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>{labError}</span>
            </div>
          )}

          {labResult && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-800 bg-slate-950/70 px-5 py-3 text-sm">
                <span className="font-semibold text-teal-300">
                  {labResult.passed_count} / {labResult.total_count} scenarios passed
                </span>
                <span className="font-mono text-xs text-slate-400">
                  sandbox_run={labResult.sandbox_run_id} · {labResult.duration_ms}ms
                </span>
              </div>

              <div className="grid gap-4 md:grid-cols-2">
                {labResult.scenarios.map((s) => (
                  <div
                    key={s.id}
                    className={`rounded-xl border p-5 ${
                      s.passed
                        ? 'border-teal-500/30 bg-slate-900/70'
                        : 'border-rose-500/40 bg-rose-950/20'
                    }`}
                  >
                    <div className="mb-2 flex items-center justify-between">
                      <span className="font-mono text-xs text-slate-400">
                        {s.id} · {s.category}
                      </span>
                      <span
                        className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${
                          s.passed
                            ? 'bg-teal-500/15 text-teal-300'
                            : 'bg-rose-500/15 text-rose-300'
                        }`}
                      >
                        {s.passed ? 'PASS' : 'FAIL'}
                      </span>
                    </div>
                    <h3 className="text-sm font-semibold text-white">{s.title}</h3>
                    <div className="mt-3 space-y-1.5 text-xs">
                      <p className="text-slate-400">
                        <span className="font-semibold text-slate-300">Input:</span>{' '}
                        <code className="text-slate-200">{s.injected_input}</code>
                      </p>
                      <p className="text-slate-400">
                        <span className="font-semibold text-slate-300">Expected:</span> {s.expected}
                      </p>
                      <p className="text-teal-300">
                        <span className="font-semibold text-slate-300">Observed:</span> {s.observed}
                      </p>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function KpiCard({
  label,
  value,
  sub,
  accent,
}: {
  label: string
  value: string
  sub: string
  accent?: 'teal' | 'amber'
}) {
  return (
    <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
      <div className="text-xs font-medium uppercase tracking-wider text-slate-400">{label}</div>
      <div
        className={`mt-2 text-2xl font-bold ${
          accent === 'teal'
            ? 'text-teal-300'
            : accent === 'amber'
              ? 'text-amber-300'
              : 'text-white'
        }`}
      >
        {value}
      </div>
      <div className="mt-1 text-xs text-slate-500">{sub}</div>
    </div>
  )
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="block space-y-1">
      <span className="text-xs font-medium text-slate-400">{label}</span>
      {children}
    </label>
  )
}
