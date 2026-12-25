// 后端 DTO 的只读 TS 映射（对应 docs/reports/M3-a3-WorkBuddy实施范围.md §5）。
// 本单元只做展示：不得定义任何写回 / 确认 / 修改相关的请求体。

/** A 类元数据漂移回报（§5.1 `differences`） */
export interface ContextDifference {
  field_name: string;
  retained: string | null;
  requested: string | null;
}

/** 上传响应中每页的摘要 */
export interface UploadPageSummary {
  page_no: number;
  width: number;
  height: number;
  field_count: number;
  review_field_count: number;
}

/** §5.1 `POST /api/v1/uploads` */
export interface UploadResponse {
  batch_id: string | null;
  batch_trace_id: string;
  request_trace_id: string;
  status: string | null;
  reused: boolean;
  conflict: boolean;
  conflict_reason: string | null;
  existing_batch_id: string | null;
  existing_detection_date: string | null;
  requested_detection_date: string | null;
  failed_stage: string | null;
  failure_reason: string | null;
  differences: ContextDifference[];
  pages: UploadPageSummary[];
  synthetic: boolean;
}

/** §5.2 `GET /api/v1/batches/{batch_id}` */
export interface BatchDetail {
  batch_id: string;
  trace_id: string;
  status: string;
  status_label: string;
  source: string;
  uploaded_by: string;
  file_name: string;
  page_count: number;
  byte_size: number;
  detection_date: string | null;
  detection_date_source: string | null;
  attempt_count: number;
  failed_stage: string | null;
  failure_reason: string | null;
  digest_protocol: string;
  file_digest: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface BatchListItem {
  batch_id: string; status: string; status_label: string; detection_date: string | null;
  page_count: number; created_at: string; created_by: string;
}
export interface BatchListResponse { items: BatchListItem[]; }
export interface JudgmentRunDiff {
  batch_id: string; from_run_id: string; to_run_id: string;
  input: { identity_digest_equal: boolean; readings_digest_equal: boolean | null;
    mapping_equal: boolean | null; input_change_scope: string[]; input_parse_error: string | null };
  spec_version_equal: boolean; spec_digest_equal: boolean; policy_version_equal: boolean;
  batch: Record<string, string | boolean | null> | null;
  records: Array<Record<string, unknown>>; ambiguous_items: Array<Record<string, unknown>>;
  counts: [number, number, number, number, number];
}

/** §5.3 `GET /api/v1/batches/{batch_id}/documents`（不含 storage_prefix） */
export interface DocumentView {
  document_id: string;
  slot_no: number;
  file_name: string;
  mime: string;
  extension: string;
  byte_size: number;
  page_count: number;
  digest: string | null;
}

/** §5.4 `GET /api/v1/batches/{batch_id}/pages` */
export interface PageView {
  page_id: string;
  page_no: number;
  width: number;
  height: number;
  dpi: number | null;
  layout_type: string | null;
  transform_ref: string | null;
  page_digest: string | null;
  byte_size: number;
  has_orig: boolean;
  orig_url: string | null;
  has_derived: boolean;
  derived_url: string | null;
  field_count: number;
  review_field_count: number;
}

/** bbox 为 ORIG 空间像素（§8.3），可为 null */
export interface BBoxView {
  x: number;
  y: number;
  width: number;
  height: number;
  clipped: boolean;
}

/** 型号绑定（§5.5 `model`） */
export interface ModelBindingView {
  bound_id: string | null;
  state: string | null;
  binding_basis: string | null;
  template_applied: boolean | null;
  evidence: Record<string, unknown> | null;
  guard: string | null;
}

/** §5.5 `GET /api/v1/batches/{batch_id}/pages/{page_no}/fields` */
export interface FieldView {
  field_id: string;
  page_no: number;
  field_name: string | null;
  group_key: string | null;
  record_no: number | null;
  row_no: number | null;
  col_no: number | null;
  raw_text: string | null;
  /** Decimal 文本，永不转 float；`<0.05` 必须原样渲染 */
  normalized_value: string | null;
  unit: string | null;
  value_qualifier: string | null;
  value_uncertainty: string | null;
  uncertainty_invalid: boolean;
  confidence: number | null;
  source: string | null;
  provider: string | null;
  provider_version: string | null;
  locatable: boolean;
  bbox: BBoxView | null;
  bbox_space: string | null;
  provider_bbox_raw: BBoxView | null;
  provider_bbox_space: string | null;
  transform_ref: string | null;
  needs_review: boolean;
  review_reasons: string[];
  anomalies: string[];
  suggestions: string[];
  model: ModelBindingView | null;
}

/** §5.1b `GET /api/v1/synthetic-pages` */
export interface SyntheticPageMeta {
  key: string;
  file_name: string;
  extension: string;
  width: number;
  height: number;
  page_digest: string;
  generation_version: string;
  bytes_url: string;
}

/** §5.0 统一错误信封 */
export interface ErrorResponse {
  code: string;
  message: string;
  hint: string | null;
  detail: string | null;
  conflict_reason: string | null;
  existing_batch_id: string | null;
  existing_detection_date: string | null;
  requested_detection_date: string | null;
  request_trace_id: string | null;
  batch_trace_id: string | null;
}


/** Named judgment runs: read-only projections, never confirmation or send inputs. */
export interface JudgmentRunSummary {
  readonly run_id: string;
  readonly batch_id: string;
  readonly spec_version: string | null;
  readonly policy_version: string;
  readonly input_digest: string;
  readonly status: string;
  readonly blocked_code: string | null;
  readonly blocked_detail: string | null;
  readonly record_count: number;
  readonly is_current: boolean;
  readonly started_at: string;
  readonly finished_at: string;
}
export interface JudgmentItem {
  readonly spec_item_id: string;
  readonly status: string;
  readonly judgment_type: string;
  readonly compare_target: string;
  readonly standard_kind: string;
  readonly is_ctq: boolean;
  readonly severity: string;
  readonly measured: string | null;
  readonly allowed_low: string | null;
  readonly allowed_high: string | null;
  readonly measured_low: string | null;
  readonly measured_high: string | null;
  readonly nominal: string | null;
  readonly deviation: string | null;
  readonly usl: string | null;
  readonly lsl: string | null;
  readonly measured_low_closed: boolean;
  readonly measured_high_closed: boolean;
  readonly allowed_low_closed: boolean;
  readonly allowed_high_closed: boolean;
  readonly reason_code: string | null;
  readonly reason: string;
}
export interface JudgmentRecord {
  readonly record_key: string;
  readonly quality_status: string;
  readonly workflow_status: string;
  readonly duplicate: boolean;
  readonly ctq_veto: boolean;
  readonly reason_code: string | null;
  readonly reason: string;
  readonly items: readonly JudgmentItem[];
}
export interface JudgmentRunList {
  readonly batch_id: string;
  readonly runs: readonly JudgmentRunSummary[];
}
export interface JudgmentRunDetail {
  readonly batch_id: string;
  readonly quality_status: string;
  readonly workflow_status: string;
  readonly ctq_veto: boolean;
  readonly reason_code: string | null;
  readonly reason: string;
  readonly records: readonly JudgmentRecord[];
  readonly run: JudgmentRunSummary;
}
export interface ReviewField {
  missing_result?: boolean;
  uncertainty_invalid?: boolean;
  field_id: string;
  field_name: string | null;
  raw_text: string;
  normalized_value: string | null;
  unit: string | null;
  qualifier: string;
  uncertainty: string | null;
  needs_review: boolean;
  model_id: string | null;
  record_no: number | null;
  group_key: string | null;
}

export interface ReviewView {
  batch_id: string;
  revision: number;
  digest: string;
  detection_date: string | null;
  identity: Record<string, string>;
  fields: ReviewField[];
  data_confirmed: boolean;
  confirmed_by: string | null;
  quality_release: boolean;
}

export interface ReviewModel {
  model_id: string;
  model_code: string;
  name: string;
  effective_from: string;
  effective_to: string | null;
}

export interface ReviewModelCandidate {
  model_id: string | null; model_code: string; name: string; target_sheet: string;
  confidence: number; level: string; matched_text: string; evidence_snippet: string; source_page_no: number;
}
export interface ReviewModelCandidates {
  batch_id: string; candidates: ReviewModelCandidate[];
  recognition_status: 'empty_catalog' | 'auto_accept' | 'review' | 'pending_model';
  pending_model: boolean; data_confirmed: boolean; gate_reasons: string[];
  low_confidence_fields: Array<{field_id: string; field_name: string | null; page_no: number; confidence: number;
    raw_text: string; needs_review: boolean; review_reasons: string[]; already_confirmed: boolean; edited: boolean}>;
}

export interface StandardDraft {
  draft_id: string;
  model_id: string;
  version_name: string;
  effective_from: string | null;
  effective_to: string | null;
  status: 'draft' | 'effective';
  items?: unknown;
  spec_version?: string;
}

export interface PublishedStandard {
  spec_version: string;
  model_id: string;
  model_code: string;
  version_name: string;
  effective_from: string;
  effective_to: string | null;
  published_by: string;
}

export type SessionRoleName = 'operator' | 'reviewer' | 'admin' | 'viewer';

export interface SessionRole {
  role: SessionRoleName;
  can_write: boolean;
  company_id: string;
  user_id: string;
}

export type AuditEventType =
  'login' | 'model_confirm' | 'field_edit' | 'judgment_recalc' | 'wps_writeback' | 'alert_push';

export interface AuditLogFilters {
  event_type?: AuditEventType;
  resource_id?: string;
  from_time?: string;
  to_time?: string;
  page: number;
  page_size: number;
}

type AuditSummary = Record<string, string | number | boolean | null>;

export interface AuditLogEntry {
  id: string;
  event_type: AuditEventType;
  company_id: string;
  actor: string;
  resource_type: string;
  resource_id: string;
  before: AuditSummary;
  after: AuditSummary;
  trace_id: string;
  created_at: string;
}

export interface AuditLogPage {
  page: number;
  page_size: number;
  items: AuditLogEntry[];
}

export interface DetectionSeriesKey {
  spec_version: string;
  spec_digest: string;
  policy_version: string;
  standard_kind: string;
  spec_item_id: string;
  item_code: string;
  item_name: string;
  unit: string;
}

export interface DetectionSpcInput {
  modelCode: string;
  startDate: string;
  endDate: string;
  centerLine: string;
  sigma: string;
  rules: readonly number[];
}

export interface DetectionSpc {
  baseline_source: 'caller_explicit';
  sequence_order: 'batch_id_record_key';
  disclaimer: string;
  rules: number[];
  excluded_items: number;
  series: Array<{
    key: DetectionSeriesKey;
    observation_count: number;
    missing_count: number;
    signals: Array<{
      rule: number;
      point_index: number;
      start_index: number;
      end_index: number;
    }>;
  }>;
}
