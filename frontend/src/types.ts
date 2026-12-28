export interface ReconciliationEntry {
  file: string
  input_rows: number
  accepted_rows: number
  deduplicated_rows: number
  quarantined_rows: number
  reconciled: boolean
}

export interface RuleEntry {
  source_file: string
  disposition: string
  rule_id: string
  reason: string
  count: number
}

export interface WarningEntry {
  source_file: string
  severity: string
  rule_id: string
  action: string
  count: number
}

export interface QualitySummary {
  run_id?: string
  source_digest?: string
  pipeline_version: string
  normalization_policy_version?: string
  privacy_policy_version?: string
  generated_at_utc: string
  date_shift_enabled: boolean
  date_shift_max_days: number
  date_shift_invariant: boolean
  min_cohort_size: number
  timings: {
    ingest_seconds: number
    transform_seconds: number
    total_seconds: number
    cohort_query_ms?: number
  }
  terminology_coverage?: {
    mapped_medication_rows: number
    unmapped_medication_rows: number
    mapped_rxnorm_codes: number
    unmapped_rxnorm_codes: number
  }
  lab_unit_coverage?: {
    controlled_codes: number
    single_unit_unverified_codes: number
    mixed_unit_unsupported_codes: number
    mixed_unit_codes_sample: string[]
  }
  research_question_name?: string
  reconciliation: Record<string, ReconciliationEntry>
  rule_breakdown: RuleEntry[]
  warnings?: WarningEntry[]
  pii_columns_replaced_with_internal_tokens?: string[]
  pii_columns_dropped: string[]
  privacy_controls: string[]
}

export interface ResearchQuestionParams {
  diagnosis_code: string
  ingredient: string
  minimum_age_at_first_medication: number
  lab_code: string
  lab_unit: string
  lab_operator: string
  lab_threshold: string
  temporal_relation: string
}

export interface EvidenceManifest {
  manifest_type: string
  run_id: string
  generated_at_utc: string
  source_digest: string
  required_research_question?: {
    name: string
    parameters: ResearchQuestionParams
    result: { status: string; patient_count?: number; reason?: string }
  }
}

export interface ExecutionTraceStep {
  step: number
  stage: string
  detail: string
  duration_ms: number
}

export interface ResearchAnswer {
  question?: string
  status?: string
  patient_count?: number
  reason?: string
  detail?: string
  fields?: { field: string; error_type: string }[]
  min_cohort_size?: number
  query_signature?: string
  differencing_warning?: boolean
  differencing_note?: string | null
  execution_trace?: ExecutionTraceStep[]
}

export interface Catalog {
  conditions: { code: string; label: string; patients?: number }[]
  drugs: { ingredient: string; patients?: number }[]
  labs: { code: string; label: string; unit: string; patients?: number }[]
}

export interface TerminologyMeta {
  conditions: Record<string, string>
  labs: Record<string, { name: string; default_unit?: string }>
  brand_to_generic: Record<string, string>
  verified_ingredients: string[]
}

export interface AuditEvent {
  audit_id: string
  session_id?: string
  queried_at_utc: string
  query_signature: string
  status: string
  returned_count_bucket: string
  differencing_warning: boolean
  note: string
}

export interface ValidationScenario {
  id: string
  title: string
  category: string
  injected_input: string
  expected: string
  observed: string
  passed: boolean
}

export interface ValidationLabResult {
  status: string
  all_passed: boolean
  passed_count: number
  total_count: number
  duration_ms: number
  sandbox_run_id: string
  scenarios: ValidationScenario[]
}
