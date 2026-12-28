/**
 * Dynamic clinical query helpers — ZERO hardcoded clinical codes, drugs, or thresholds!
 * All reference labels, brand-to-generic mappings, and verified ingredient lists load
 * dynamically from GET /v1/metadata/terminology (backed by mappings/ JSON & CSV files).
 */

import type { Catalog, TerminologyMeta } from './types'

export interface TerminologySuggestion {
  value: string
  label: string
  reason: string
  unit?: string
}

function levenshtein(a: string, b: string): number {
  const m = a.length
  const n = b.length
  const dp: number[] = Array.from({ length: n + 1 }, (_, j) => j)
  for (let i = 1; i <= m; i++) {
    let prev = dp[0]
    dp[0] = i
    for (let j = 1; j <= n; j++) {
      const tmp = dp[j]
      dp[j] = a[i - 1] === b[j - 1] ? prev : 1 + Math.min(prev, dp[j], dp[j - 1])
      prev = tmp
    }
  }
  return dp[n]
}

export function suggestConditions(
  raw: string,
  catalog: Catalog | null,
  terminology: TerminologyMeta | null,
): TerminologySuggestion[] {
  const q = raw.trim().toLowerCase()
  if (!q) return []
  const labels = terminology?.conditions ?? {}
  const knownCodes = new Set<string>([
    ...Object.keys(labels),
    ...(catalog?.conditions.map((c) => c.code) ?? []),
  ])
  if (knownCodes.has(raw.trim())) return []

  const results: TerminologySuggestion[] = []
  for (const code of knownCodes) {
    const label = labels[code] ?? `SNOMED ${code}`
    if (code.toLowerCase().startsWith(q) || label.toLowerCase().includes(q)) {
      results.push({
        value: code,
        label: `${label} (SNOMED ${code})`,
        reason: code.toLowerCase().startsWith(q) ? 'Partial SNOMED match' : 'Verified terminology match',
      })
    }
  }
  return results.slice(0, 4)
}

export function suggestMedications(
  raw: string,
  catalog: Catalog | null,
  terminology: TerminologyMeta | null,
): { suggestions: TerminologySuggestion[]; notice: string | null } {
  const trimmed = raw.trim()
  if (!trimmed) return { suggestions: [], notice: null }
  const lower = trimmed.toLowerCase()

  if (trimmed.includes(',') || /\band\b/i.test(trimmed)) {
    return {
      suggestions: [],
      notice: 'Single generic medication ingredient per query — enter one verified ingredient.',
    }
  }

  const allDrugs = Array.from(
    new Set([
      ...(terminology?.verified_ingredients ?? []),
      ...(catalog?.drugs.map((d) => d.ingredient.toLowerCase()) ?? []),
    ]),
  )
  if (allDrugs.includes(lower)) return { suggestions: [], notice: null }

  if (/^\d+$/.test(trimmed)) {
    return {
      suggestions: [],
      notice: 'Enter a verified generic ingredient name rather than a numeric code.',
    }
  }

  const suggestions: TerminologySuggestion[] = []
  const brands = terminology?.brand_to_generic ?? {}
  for (const [brand, generic] of Object.entries(brands)) {
    if (lower === brand || lower.includes(brand)) {
      suggestions.push({
        value: generic,
        label: generic,
        reason: `Verified mapping for "${brand}"`,
      })
      break
    }
  }

  for (const drug of allDrugs) {
    if (lower.includes(drug) && !suggestions.some((s) => s.value === drug)) {
      suggestions.push({
        value: drug,
        label: drug,
        reason: 'Use canonical generic ingredient',
      })
    }
  }

  if (suggestions.length === 0 && lower.length >= 4) {
    for (const drug of allDrugs) {
      if (levenshtein(lower, drug) <= 2) {
        suggestions.push({
          value: drug,
          label: drug,
          reason: 'Possible spelling typo — click to confirm',
        })
      }
    }
  }

  return {
    suggestions: suggestions.slice(0, 3),
    notice:
      suggestions.length === 0
        ? 'Not in the loaded verified ingredient vocabulary (submission may return <10 suppressed).'
        : null,
  }
}

export function suggestLabs(
  raw: string,
  catalog: Catalog | null,
  terminology: TerminologyMeta | null,
): TerminologySuggestion[] {
  const q = raw.trim().toLowerCase()
  if (!q) return []
  const labLabels = terminology?.labs ?? {}
  const knownCodes = new Set<string>([
    ...Object.keys(labLabels),
    ...(catalog?.labs.map((l) => l.code) ?? []),
  ])
  if (knownCodes.has(raw.trim())) return []

  const results: TerminologySuggestion[] = []
  for (const code of knownCodes) {
    const info = labLabels[code]
    const cat = catalog?.labs.find((l) => l.code === code)
    const name = info?.name ?? `LOINC ${code}`
    const unit = info?.default_unit ?? cat?.unit
    if (code.toLowerCase().startsWith(q) || name.toLowerCase().includes(q)) {
      results.push({
        value: code,
        label: `${name} (LOINC ${code}${unit ? ` · ${unit}` : ''})`,
        reason: code.toLowerCase().startsWith(q) ? 'Partial LOINC match' : 'Verified lab match',
        unit,
      })
    }
  }
  return results.slice(0, 4)
}

const STRICT_NUMERIC_RE = /^([+-]?(?:\d+(?:\.\d+)?|\.\d+))(?:[eE]([+-]?\d{1,2}))?$/

export function validateDecimalString(raw: string): string | null {
  const text = raw.trim()
  if (!text) return 'Enter a numeric threshold when a lab code is selected.'
  if (text.includes(',')) return 'Use a decimal point (.) instead of a comma (,).'
  if (text.includes('_')) return 'Underscores are not valid in clinical decimal numbers.'
  if (text.includes('%') || /[a-zA-Z]/.test(text.replace(/[eE][+-]?\d+$/, ''))) {
    return 'Enter only the numeric value here — put units in the Lab Unit field.'
  }
  if (!STRICT_NUMERIC_RE.test(text)) {
    return 'Invalid numeric value — enter a finite decimal number.'
  }
  const m = STRICT_NUMERIC_RE.exec(text)!
  const mantissa = m[1]
  const expStr = m[2]
  if (expStr !== undefined) {
    const exp = parseInt(expStr, 10)
    if (exp < -20 || exp > 20) return 'Exponent out of safe clinical range.'
  }
  const dotIdx = mantissa.indexOf('.')
  if (dotIdx !== -1 && !expStr) {
    const frac = mantissa.slice(dotIdx + 1)
    if (frac.length > 6) return 'Maximum 6 decimal places supported (no silent rounding).'
  }
  const num = Number(text)
  if (!Number.isFinite(num) || Math.abs(num) >= 999_999_999_999) {
    return 'Number exceeds DECIMAL(18, 6) precision bounds.'
  }
  return null
}

export interface QueryFormState {
  conditionCode: string
  excludedConditionCode: string
  genericDrug: string
  labCode: string
  labUnit: string
  labOp: string
  labValue: string
  minAge: string
  temporalRule: string
}

export interface FormValidation {
  valid: boolean
  blockingReason: string | null
  thresholdError: string | null
  ageError: string | null
  conditionNotice: string | null
}

export function validateQueryForm(form: QueryFormState): FormValidation {
  const cond = form.conditionCode.trim()
  const drug = form.genericDrug.trim()
  const lab = form.labCode.trim()
  const val = form.labValue.trim()
  const age = form.minAge.trim()

  const conditionNotice =
    cond && !/^[A-Za-z0-9._-]+$/.test(cond)
      ? 'Select a verified SNOMED code from the suggestions rather than free-text phrases.'
      : null

  if (!cond && !drug && !lab) {
    return {
      valid: false,
      blockingReason: 'Add at least one filter (Diagnosis, Medication, or Lab test) to run a query.',
      thresholdError: null,
      ageError: null,
      conditionNotice,
    }
  }

  const thresholdError = lab ? validateDecimalString(val) : null
  let ageError: string | null = null
  if (drug && age) {
    if (!/^\d+$/.test(age) || Number(age) < 0 || Number(age) > 130) {
      ageError = 'Minimum age must be a whole number between 0 and 130.'
    }
  }

  if (conditionNotice) {
    return { valid: false, blockingReason: conditionNotice, thresholdError, ageError, conditionNotice }
  }
  if (drug && (drug.includes(',') || /\band\b/i.test(drug) || /^\d+$/.test(drug))) {
    return {
      valid: false,
      blockingReason: 'Select a single verified generic medication ingredient.',
      thresholdError,
      ageError,
      conditionNotice,
    }
  }
  if (thresholdError) {
    return { valid: false, blockingReason: thresholdError, thresholdError, ageError, conditionNotice }
  }
  if (ageError) {
    return { valid: false, blockingReason: ageError, thresholdError, ageError, conditionNotice }
  }
  return { valid: true, blockingReason: null, thresholdError: null, ageError: null, conditionNotice: null }
}

const OP_WORDS: Record<string, string> = {
  '>': 'strictly above',
  '>=': 'at or above',
  '<': 'strictly below',
  '<=': 'at or below',
  '=': 'equal to',
}

export function buildPlainEnglishPreview(
  form: QueryFormState,
  minCohortSize: number,
  terminology: TerminologyMeta | null,
): string {
  const cond = form.conditionCode.trim()
  const drug = form.genericDrug.trim().toLowerCase()
  const lab = form.labCode.trim()
  const unit = form.labUnit.trim()
  const val = form.labValue.trim()
  const age = form.minAge.trim()

  const condLabels = terminology?.conditions ?? {}
  const labLabels = terminology?.labs ?? {}

  const clauses: string[] = []
  if (cond) {
    const label = condLabels[cond]
    clauses.push(label ? `diagnosed with ${label} (SNOMED ${cond}, any date)` : `diagnosed with SNOMED ${cond} (any date)`)
  }
  if (form.excludedConditionCode.trim()) {
    const code = form.excludedConditionCode.trim()
    const label = condLabels[code] ?? `SNOMED ${code}`
    clauses.push(`with no recorded diagnosis of ${label} (SNOMED ${code}, any date)`)
  }
  if (drug) {
    clauses.push(age ? `who started ${drug} aged ${age} or older` : `with verified ${drug} exposure`)
  }
  if (lab) {
    const labName = labLabels[lab]?.name
    const labDesc = labName ? `${labName} (LOINC ${lab})` : `LOINC ${lab}`
    const opWord = OP_WORDS[form.labOp] ?? form.labOp
    const unitPart = unit ? ` ${unit}` : ''
    let timing = ''
    if (drug && form.temporalRule === 'lab_after_first_drug') {
      timing = ` strictly after their first ${drug} calendar day`
    } else if (drug && form.temporalRule === 'lab_on_or_after_first_drug') {
      timing = ` on or after their first ${drug} calendar day`
    }
    clauses.push(`with at least one ${labDesc} result ${opWord} ${val || '?'}${unitPart}${timing}`)
  }

  if (clauses.length === 0) {
    return `Select at least one clinical filter to compose a privacy-protected cohort query (cohorts under ${minCohortSize} patients are suppressed).`
  }
  return `Count distinct patients ${clauses.join(', ')}. Cohorts below ${minCohortSize} patients will not be disclosed.`
}
