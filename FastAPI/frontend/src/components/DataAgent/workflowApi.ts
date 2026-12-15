import type { DataAgentApi } from "./api"

export type Receipt = { workflow_id: string; job_id: string }
export type Source = {
  id: string
  file_name: string
  document_type: string
  size_bytes: number
}
export type JobStatus =
  | "queued"
  | "running"
  | "cancel_requested"
  | "succeeded"
  | "failed"
  | "cancelled"
export type Job = Receipt & {
  status: JobStatus
  phase: string
  failure_code: string | null
}
export type DeliveryMode = "auto" | "task" | "report"
export type Delivery = {
  requested: DeliveryMode
  purpose?: "task" | "report" | "clarify"
  mode?: "user" | "offline" | "deepseek" | "unavailable"
  goal: string
  document_ids: string[]
  basis?: string
  stop?: string
  report_id?: string
}
export type Workflow = {
  delivery?: Delivery
  workflow_id: string
  job_id: string | null
  status: string
  phase: string
  revision: number
  extraction_id: string | null
  extraction_version_id: string | null
  data_version_id: string | null
  analysis_plan_id?: string
  analysis_plan_version_id?: string
  analysis_question?: string
  analysis_pending?: {
    version: string
    plan_id: string | null
    reason: "resource_limit" | "no_progress"
    submitted_count?: number
    verified_count?: number
    missing_metrics: string[]
    missing_facts: string[]
  }
  failure_code?: string | null
}
export const fieldTypes = [
  "text", "string", "integer", "decimal", "number", "boolean",
  "date", "month", "datetime", "time",
] as const
export type FieldType = (typeof fieldTypes)[number]
export type Field = {
  field_id: string
  display_name: string
  description: string
  data_type: FieldType
  unit: string | null
  semantic_definition: string
  aliases: string[]
  required: boolean
}
export type Schema = { fields: Field[] }
export type DataVersion = {
  data_version_id: string
  dataset_id: string | null
  row_count: number
  schema: Schema
  quality: Record<string, unknown>
  parent_data_version_id?: string
}
export type Location = {
  kind?: string
  section?: string | null
  sheet?: string | null
  paragraph?: number | null
  table?: number | null
  row?: number | null
  column?: number | null
  page?: number | null
  bbox?: number[] | null
}
export type Candidate = {
  id: string
  document_id: string
  field_id: string
  normalized_value: string | null
  extracted_value: string | null
  evidence_text: string
  source_location: Location
  extraction_confidence: number | null
  review_status: string
  conflict_group_id: string | null
  unit: string | null
}
export type ExtractionPage = {
  review_sha256?: string
  review?: {
    profile: "source-cli-v1" | "source-bundle-v2" | "archive"
    section_count?: number
    blockers: string[]
    row_count: number
    mode?: "model" | "offline" | "parsed"
    primary?: string
    archive?: unknown
    tables?: {
      view: string; document_id: string | null; table_id: string
      location: Location; grain: string; fields: Record<string, string>; rows: number
    }[]
    relations?: {
      left: string; right: string; left_on: string[]; right_on: string[]; mode: string
      cardinality: string; reason: string; matched_pairs: number; coverage: number
      orphan_left: number; orphan_right: number; fanout: number; examples: [number,number][]
    }[]
    source_statements?: {
      id: string; document_id: string; location: Location; meaning: string
      quote: string; approval: "active" | "historical" | "rejected" | "uncertain" | "evidence"
    }[]
  }
  extraction_version_id: string
  status: string
  schema: Schema
  records: {
    logical_record_id: string
    record_order: number
    field_values: Candidate[]
  }[]
  next_cursor: string | null
  sources: {
    document_id: string
    file_name: string
    status: string
    warnings: string[]
  }[]
}
export type CleaningPlan = {
  plan_id: string
  plan_version_id: string
  plan_version: number
  input_data_version_id: string
  published_data_version_id: string | null
  risk_level: "low" | "high"
  operations: Record<string, unknown>[]
  preview_fingerprint: string | null
  preview: {
    passed: boolean
    summary: Record<string, unknown>
    comparison: Record<string, unknown>
    quality: Record<string, unknown>
  } | null
  preview_job: (Receipt & { status: JobStatus }) | null
  execute_job: (Receipt & { status: JobStatus }) | null
}
export type AnalysisPlan = {
  plan_id: string
  source_data_version_id: string
  version: {
    plan_version_id: string
    number: number
    definition: Record<string, unknown>
  }
}
type Evidence = {
  evidence_locations?: { document_id: string; location: Location }[]
}
export type Claim = {
  claim_id: string
  claim_text: string
  claim_type: string
  metric_id?: string | null
  value: unknown
  unit?: string | null
  available: boolean
  latest_verification?: Evidence | null
  analysis_plan_version_id: string
  source_dataset_version: string
  evidence_refs?: string[]
}
export type ClaimPage = { claims: Claim[]; next_cursor: string | null }
export type TemplateSummary = {
  template_id: string
  display_name: string
  template_type: "historical_report" | "blank_template"
  output_format: "docx" | "xlsx"
  active_template_version: number
}
export type TemplateSection = {
  id: string
  title: string
  level: number
  required: boolean
  metric_ids: string[]
  chart_required: boolean
  headers: string[]
  column_widths: number[]
}
export type TemplateSpec = {
  source_review?: {rules:string[];questions:string[]}
  report_sections: TemplateSection[]
  metrics: string[]
  metric_definitions: Record<string, unknown>
  dimensions: string[]
  comparison_methods: string[]
  chart_requirements: string[]
  writing_style: string
  unresolved_rules: string[]
}
export type Template = TemplateSummary & {
  template_version_id: string
  template_version: number
  confirmation_status: string
  diagnostics: unknown
  historical_fact_count: number
  spec: TemplateSpec | null
}
export type ReportArtifact = { id: string; sha256: string; format: "docx" | "xlsx"; size_bytes: number }
export type Report = {
  report_id: string
  job_id: string
  version: number
  status: string
  failure_code: string | null
  delivery_state?: string
  review?: { reason?: string; issues?: {reason: string; advice?: string}[] }
  draft_available?: boolean
  workflow_id: string
  analysis_plan_version_id: string
  data_version_id: string
  template_version_id: string
  manifest: {
    claims?: {claim_id: string}[]
    artifacts?: ReportArtifact[]
    verification?: {layout?: {paragraphs:string[]}[]}
  } | null
}

export function activeJob(status?: string | null) {
  return status === "queued" || status === "running" || status === "cancel_requested"
}

export const fieldIdPattern = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/
export const isNumeric = (type: string) => ["integer", "decimal", "number"].includes(type)

export function queryPath(
  path: string,
  params: Record<string, string | number | null | undefined>,
) {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value != null) query.set(key, String(value))
  }
  return `${path}?${query}`
}

export async function tagged<T>(api: DataAgentApi, path: string, init?: RequestInit) {
  const response = await api.request(path, init)
  return { value: (await response.json()) as T, etag: response.headers.get("ETag") }
}

export function post(body: unknown, options: { key?: string; etag?: string } = {}) {
  const headers = new Headers()
  if (body !== undefined) headers.set("Content-Type", "application/json")
  if (options.key) headers.set("Idempotency-Key", options.key)
  if (options.etag) headers.set("If-Match", options.etag)
  return { method: "POST", headers, body: JSON.stringify(body) }
}

export function uploadSource(api: DataAgentApi, file: File) {
  const body = new FormData()
  body.set("file", file)
  return api.json<Source>("/source-documents", { method: "POST", body })
}

export function locationText(location: Location) {
  return [
    location.sheet && `工作表 ${location.sheet}`,
    location.page && `第 ${location.page} 页`,
    location.section && `小节 ${location.section}`,
    location.paragraph && `第 ${location.paragraph} 段`,
    location.table && `表 ${location.table}`,
    location.row && `第 ${location.row} 行`,
    location.column && `第 ${location.column} 列`,
    location.bbox?.length && `坐标 ${location.bbox.join(", ")}`,
  ].filter(Boolean).join(" · ") || location.kind || "未返回定位"
}
