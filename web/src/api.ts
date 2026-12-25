import { auditSearchParams } from './auditLogs';
import { isSessionRoleName } from './sessionRole';
import { confirmationReceipt } from './manualCandidateUi';
import type { ManualConfirmationReceipt } from './manualCandidateUi';
import { parseManualWpsPreview } from './manualWpsPreview';
import { parseManualCatalog, parseManualCandidate } from './manualCandidate';
import type { CandidateInput, ManualCandidate, ManualCatalog } from './manualCandidate';
import type { ManualFieldList } from './manualFields';
// 后端读写封装：相对路径 /api/v1/... 经 vite 代理转发到 127.0.0.1:8000。
// 统一错误映射：非 2xx 解析 ErrorResponse（§5.0），抛出可直接显示中文提示的 ApiError。
import type {
  BatchDetail, DocumentView, ErrorResponse, FieldView, PageView,
  SyntheticPageMeta, UploadResponse, JudgmentRunSummary, JudgmentRunList,
  JudgmentRunDetail, JudgmentRecord, JudgmentItem,
  ReviewView, ReviewModel, ReviewModelCandidates, StandardDraft, PublishedStandard,
  AuditLogFilters, AuditLogPage, SessionRole, DetectionSeriesKey, DetectionSpc, DetectionSpcInput,
  BatchListResponse, JudgmentRunDiff,
} from './types';
import { parseBatchList } from './batchList';
import { parseJudgmentDiff } from './judgmentDiff';

import { parseConfirmedWpsPlanReceipt, parseWpsPlanReceipt, validateWpsPreview } from './wpsPreview';
import type { WpsPreview, WpsPlanReceipt } from './wpsPreview';
import { parseManualDraft, sameManualUploadSession } from './manualScan';
import type { ManualScanDraft, ManualUploadSession } from './manualScan';
import { parseManualFields, parseManualFieldReceipt } from './manualFields';
import type { ManualFieldInput } from './manualFields';

const BASE = '/api/v1';

function reviewPath(batchId: string): string {
  return `/batches/${encodeURIComponent(batchId)}/review`;
}

function reviewResponse(raw: unknown, batchId: string): ReviewView {
  if (!isRecord(raw) || raw.batch_id !== batchId || !Number.isInteger(raw.revision)
      || typeof raw.revision !== 'number' || raw.revision < 0
      || typeof raw.digest !== 'string' || !/^[0-9a-f]{64}$/.test(raw.digest)
      || typeof raw.data_confirmed !== 'boolean' || typeof raw.quality_release !== 'boolean'
      || !isRecord(raw.identity) || !Object.values(raw.identity).every(v => typeof v === 'string')
      || !Array.isArray(raw.fields) || !raw.fields.every(f => isRecord(f)
        && typeof f.field_id === 'string' && typeof f.raw_text === 'string'
        && (f.normalized_value === null || typeof f.normalized_value === 'string')
        && (f.unit === null || typeof f.unit === 'string') && typeof f.qualifier === 'string'
        && (f.uncertainty === null || typeof f.uncertainty === 'string'))) {
    throw new ApiError({ code: 'BAD_REVIEW_RESPONSE', message: '复核响应不完整，未更新页面或确认状态。' });
  }
  return raw as unknown as ReviewView;
}

export async function getReview(batchId: string): Promise<ReviewView> {
  return reviewResponse(await requestJson<unknown>(reviewPath(batchId)), batchId);
}

export type { WpsPreview, WpsPreviewColumn, WpsPreviewCell, WpsPlanReceipt } from './wpsPreview';

export async function previewReviewWps(view: ReviewView, fieldColumns: Record<string, string>): Promise<WpsPreview> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/wps-preview`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: view.revision, expected_digest: view.digest,
      field_columns: fieldColumns }),
  });
  if (!validateWpsPreview(raw, view, fieldColumns)) {
    throw new ApiError({ code: 'BAD_WPS_PREVIEW_RESPONSE', message: '预览与当前记录不一致，请重新读取后生成。' });
  }
  return raw as unknown as WpsPreview;
}

export async function getCurrentWpsPlan(view: ReviewView): Promise<WpsPlanReceipt | null> {
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/wps-plans/current`);
  if (raw === null) return null;
  const receipt = parseWpsPlanReceipt(raw, view);
  if (!receipt) throw new ApiError({ code: 'BAD_WPS_PLAN_RESPONSE', message: '已保存计划与当前记录不一致，请重新读取记录。' });
  return receipt;
}

export async function confirmWpsPlan(view: ReviewView, plan: WpsPreview,
  previousPlanId: number | null): Promise<WpsPlanReceipt> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  if (!plan.mapping_complete || !validateWpsPreview(plan, view, plan.field_columns)) {
    throw new ApiError({ code: 'BAD_WPS_PREVIEW_RESPONSE', message: '请先生成当前数据的完整预览。' });
  }
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/wps-plans`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: view.revision, expected_digest: view.digest,
      field_columns: plan.field_columns, expected_plan_digest: plan.plan_digest,
      expected_previous_plan_id: previousPlanId, acknowledged: true }),
  });
  const receipt = parseConfirmedWpsPlanReceipt(raw, view, plan, previousPlanId);
  if (!receipt) {
    throw new ApiError({ code: 'BAD_WPS_PLAN_RESPONSE', message: '计划保存回执无法核实，请重新读取，不要重复确认。' });
  }
  return receipt;
}

export interface MockComparison {
  review_digest: string; comparison_digest: string; target_sheet: string;
  proposed: Record<string, string>; existing: Record<string, string>[];
}

export async function compareReviewMock(view: ReviewView): Promise<MockComparison> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/mock-comparisons`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: view.revision, expected_digest: view.digest }),
  });
  const row = (v: unknown) => isRecord(v) && Object.values(v).every(x => typeof x === 'string');
  if (!isRecord(raw) || raw.review_digest !== view.digest
      || typeof raw.comparison_digest !== 'string' || !/^[0-9a-f]{64}$/.test(raw.comparison_digest)
      || typeof raw.target_sheet !== 'string' || !row(raw.proposed)
      || !Array.isArray(raw.existing) || !raw.existing.every(row)) {
    throw new ApiError({ code: 'BAD_COMPARISON_RESPONSE', message: '候选对照无法核实，请重新读取。' });
  }
  return raw as unknown as MockComparison;
}

export async function decideReviewMock(view: ReviewView, compared: MockComparison,
  decision: 'keep_existing' | 'cancel_write'): Promise<ReviewView> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/mock-decisions`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: view.revision, expected_digest: view.digest,
      comparison_digest: compared.comparison_digest, decision }),
  });
  if (!isRecord(raw) || raw.target_unchanged !== true || raw.decision !== decision) {
    throw new ApiError({ code: 'BAD_DECISION_RESPONSE', message: '处理结果无法核实，请先重新读取。' });
  }
  return reviewResponse(raw.review, view.batch_id);
}

export interface MockWriteResult {
  mode: 'mock'; quality_release: false; status: string; operation_key: string;
  error_code: string; db_state_unconfirmed: boolean; write_calls: number;
  target_rows: number; readback_verified: boolean; diagnostics?: string[];
}

export async function writeReviewMock(view: ReviewView): Promise<MockWriteResult> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/mock-writes`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: view.revision, expected_digest: view.digest }),
  });
  if (!isRecord(raw) || raw.mode !== 'mock' || raw.quality_release !== false
      || typeof raw.status !== 'string' || typeof raw.operation_key !== 'string'
      || typeof raw.error_code !== 'string' || typeof raw.db_state_unconfirmed !== 'boolean'
      || !Number.isInteger(raw.write_calls) || !Number.isInteger(raw.target_rows)
      || typeof raw.readback_verified !== 'boolean'
      || (raw.diagnostics !== undefined && (!Array.isArray(raw.diagnostics)
        || raw.diagnostics.some((code: unknown) => typeof code !== 'string')))
      || (raw.readback_verified && (raw.status !== 'CONFIRMED_WRITTEN' || raw.db_state_unconfirmed))) {
    throw new ApiError({ code: 'BAD_WRITE_RESPONSE', message: '写入回执无法核实，请先核对，勿重复发送。' });
  }
  return raw as unknown as MockWriteResult;
}

export async function judgeReview(view: ReviewView): Promise<void> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  const raw = await requestJson<unknown>(`${reviewPath(view.batch_id)}/judgments`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: view.revision, expected_digest: view.digest }),
  });
  if (!isRecord(raw) || raw.batch_id !== view.batch_id || typeof raw.run_id !== 'string'
      || !Array.isArray(raw.records)) {
    throw new ApiError({ code: 'BAD_JUDGMENT_RESPONSE', message: '判定结果无法核实，请重新读取判定记录。' });
  }
}

export async function getReviewModels(batchId: string): Promise<ReviewModel[]> {
  const raw = await requestJson<unknown>(`${reviewPath(batchId)}/models`);
  if (!Array.isArray(raw) || !raw.every(m => isRecord(m) && typeof m.model_id === 'string'
    && typeof m.model_code === 'string' && typeof m.name === 'string'
    && typeof m.effective_from === 'string')) {
    throw new ApiError({ code: 'BAD_MODEL_RESPONSE', message: '型号列表无法核实，请重新读取。' });
  }
  return raw as ReviewModel[];
}

export async function getReviewModelCandidates(batchId: string): Promise<ReviewModelCandidates> {
  const raw = await requestJson<unknown>(`${reviewPath(batchId)}/model-candidates`);
  if (!isRecord(raw) || raw.batch_id !== batchId || !Array.isArray(raw.candidates)
      || !raw.candidates.every(c => isRecord(c) && (c.model_id === null || typeof c.model_id === 'string')
        && typeof c.model_code === 'string' && typeof c.name === 'string' && typeof c.target_sheet === 'string'
        && typeof c.confidence === 'number' && typeof c.level === 'string' && typeof c.matched_text === 'string'
        && typeof c.evidence_snippet === 'string' && Number.isInteger(c.source_page_no))
      || !['empty_catalog', 'auto_accept', 'review', 'pending_model'].includes(String(raw.recognition_status))
      || typeof raw.pending_model !== 'boolean' || typeof raw.data_confirmed !== 'boolean'
      || !Array.isArray(raw.gate_reasons) || !raw.gate_reasons.every(x => typeof x === 'string')
      || !Array.isArray(raw.low_confidence_fields)) {
    throw new ApiError({ code: 'BAD_MODEL_CANDIDATE_RESPONSE', message: '型号候选证据无法核实，请重新读取。' });
  }
  return raw as unknown as ReviewModelCandidates;
}

export async function updateReview(
  batchId: string, action: 'identity' | 'confirmations' | 'field' | 'models',
  body: Record<string, unknown>, fieldId?: string,
): Promise<ReviewView> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  if (action === 'field' && !fieldId) throw new Error('Field identity required');
  const path = action === 'field' ? `fields/${encodeURIComponent(fieldId!)}` : action;
  const raw = await requestJson<unknown>(`${reviewPath(batchId)}/${path}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'x-csrf-token': csrf },
    body: JSON.stringify(body),
  });
  return reviewResponse(raw, batchId);
}

export async function getReviewStandards(batchId: string): Promise<StandardDraft[]> {
  const raw = await requestJson<unknown>(`${reviewPath(batchId)}/standards`);
  if (!Array.isArray(raw) || !raw.every(d => isRecord(d) && typeof d.draft_id === 'string'
    && typeof d.model_id === 'string' && typeof d.version_name === 'string'
    && (d.status === 'draft' || d.status === 'effective'))) {
    throw new ApiError({ code: 'BAD_STANDARD_RESPONSE', message: '标准列表无法核实，请重新读取。' });
  }
  return raw as StandardDraft[];
}

export async function saveReviewStandard(
  batchId: string, body: Record<string, unknown>, draftId?: string, ending = false,
): Promise<void> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', message: '请先确认登录状态。', status: 401 });
  }
  const suffix = draftId ? ending ? `/standards/versions/${encodeURIComponent(draftId)}/end`
    : `/standards/${encodeURIComponent(draftId)}/publish` : '/standards';
  const raw = await requestJson<unknown>(`${reviewPath(batchId)}${suffix}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'x-csrf-token': csrf },
    body: JSON.stringify(body),
  });
  if (!isRecord(raw) || typeof (ending ? raw.spec_version : raw.draft_id) !== 'string' || !Number.isInteger(raw.revision)) {
    throw new ApiError({ code: 'BAD_STANDARD_RESPONSE', message: '标准保存结果无法核实，请重新读取确认。' });
  }
}

export async function getReviewStandardCatalog(batchId: string): Promise<PublishedStandard[]> {
  const raw = await requestJson<unknown>(`${reviewPath(batchId)}/standards/catalog`);
  if (!Array.isArray(raw) || !raw.every(d => isRecord(d) && typeof d.spec_version === 'string'
    && typeof d.model_code === 'string' && typeof d.version_name === 'string'
    && typeof d.effective_from === 'string' && (d.effective_to === null || typeof d.effective_to === 'string'))) {
    throw new ApiError({ code: 'BAD_STANDARD_RESPONSE', message: '生效版本目录无法核实，请重新读取。' });
  }
  return raw as PublishedStandard[];
}

/** 可直接呈现给用户的错误：携带服务端稳定错误码与提示 */
export class ApiError extends Error {
  readonly code: string;
  readonly hint: string | null;
  readonly status: number;
  readonly detail: string | null;
  readonly existing_detection_date: string | null;
  readonly requested_detection_date: string | null;

  constructor(params: {
    code: string; message: string; hint?: string | null; status?: number;
    detail?: string | null; existing_detection_date?: string | null; requested_detection_date?: string | null;
  }) {
    super(params.message);
    this.name = 'ApiError';
    this.code = params.code;
    this.hint = params.hint ?? null;
    this.status = params.status ?? 0;
    this.detail = params.detail ?? null;
    this.existing_detection_date = params.existing_detection_date ?? null;
    this.requested_detection_date = params.requested_detection_date ?? null;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function asString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

async function parseError(response: Response): Promise<ApiError> {
  const body: unknown = await response.json().catch(() => null);
  const err = isRecord(body) ? body as Partial<ErrorResponse> : {};
  const code = asString(err.code) ?? `HTTP_${response.status}`;
  const message = asString(err.message) ?? `服务端返回 ${response.status}，未给出可读原因。`;
  return new ApiError({
    code,
    message,
    hint: asString(err.hint),
    status: response.status,
    detail: asString(err.detail),
    existing_detection_date: asString(err.existing_detection_date),
    requested_detection_date: asString(err.requested_detection_date),
  });
}

export type SessionPhase = 'checking' | 'authenticated' | 'anonymous' | 'disabled' | 'unavailable' | 'logging-out';
export interface SessionSnapshot {
  readonly phase: SessionPhase;
  readonly generation: number;
  readonly id: string | null;
  readonly companyId: string | null;
  readonly message: string;
  readonly role: SessionRole | null;
}

// Only csrf is secret; it never enters the public snapshot, DOM, storage or URLs.
let csrf: string | null = null;
let generation = 0;
let snapshot: SessionSnapshot = Object.freeze({
  phase: 'checking', generation, id: null, companyId: null, role: null, message: '正在检查登录状态。',
});
const listeners = new Set<() => void>();
export function getSessionSnapshot(): SessionSnapshot { return snapshot; }
export function subscribeSession(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
function publish(phase: SessionPhase, message: string, id: string | null = null,
  companyId: string | null = null, role: SessionRole | null = null) {
  snapshot = Object.freeze({ phase, generation, id, companyId, message, role });
  for (const listener of listeners) listener();
}
function invalidate(expected: number) {
  if (generation !== expected) return;
  generation += 1;
  csrf = null;
  publish('anonymous', '登录已失效，请重新登录。');
}
function changed(): ApiError {
  return new ApiError({ code: 'SESSION_CHANGED', message: '会话已改变，旧请求结果已丢弃；未自动重试。' });
}
function current(expected: number) {
  if (generation !== expected) throw changed();
}
function authFailure(status: number): string {
  if (status === 404) return '本服务未启用登录。';
  if (status === 503) return '登录服务暂时不可用，请稍后手动检查。';
  return `登录状态检查失败（HTTP ${status}），请手动检查。`;
}

export async function getSessionRole(expected = generation): Promise<SessionRole> {
  const body = await requestJson<unknown>('/auth/role', { cache: 'no-store' }, expected);
  if (!isRecord(body) || !isSessionRoleName(body.role) || typeof body.can_write !== 'boolean'
      || typeof body.company_id !== 'string' || typeof body.user_id !== 'string') {
    throw new ApiError({ code: 'BAD_ROLE_RESPONSE', message: '角色响应不完整。' });
  }
  return { role: body.role, can_write: body.can_write, company_id: body.company_id, user_id: body.user_id };
}

/** The WPS login identity path lives outside the business API prefix. */
export async function getSession(): Promise<SessionSnapshot> {
  if (snapshot.phase === 'logging-out') return snapshot;
  const expected = ++generation;
  csrf = null;
  publish('checking', '正在检查登录状态。');
  try {
    const response = await fetch('/auth/wps/me', { credentials: 'same-origin', cache: 'no-store' });
    if (generation !== expected) return snapshot;
    if (response.status === 401) {
      publish('anonymous', '尚未登录或会话已失效，请登录。');
    } else if (response.status === 404) {
      publish('disabled', authFailure(404));
    } else if (!response.ok) {
      publish('unavailable', authFailure(response.status));
    } else {
      const body: unknown = await response.json();
      if (generation !== expected) return snapshot;
      const id = isRecord(body) ? asString(body.id) : null;
      const companyId = isRecord(body) ? asString(body.company_id) : null;
      const token = isRecord(body) ? asString(body.csrf_token) : null;
      if (!id?.trim() || !companyId?.trim() || !token?.trim()) {
        publish('unavailable', '登录服务响应不完整，不能确认登录状态。');
      } else {
        let role: SessionRole | null = null;
        let message = '已登录。';
        try {
          const resolved = await getSessionRole(expected);
          if (resolved.user_id !== id || resolved.company_id !== companyId) {
            throw new ApiError({ code: 'BAD_ROLE_RESPONSE', message: '角色与当前登录身份不一致。' });
          }
          role = resolved;
        } catch (error) {
          message = error instanceof ApiError && error.code === 'ROLE_FORBIDDEN'
            ? '已登录，但当前账号未获角色授权。请联系管理员后重新检查登录状态。'
            : '已登录，但无法确认当前角色，工作台访问受限。请重新检查登录状态。';
        }
        if (generation !== expected) return snapshot;
        csrf = token;
        publish('authenticated', message, id, companyId, role);
      }
    }
  } catch {
    if (generation === expected) publish('unavailable', '无法读取登录状态，请手动检查连接；未自动重试。');
  }
  return snapshot;
}

export async function logoutSession(): Promise<SessionSnapshot> {
  if (snapshot.phase !== 'authenticated' || !csrf) return snapshot;
  const previous = snapshot;
  const token = csrf;
  const expected = ++generation;
  // Increment before dispatch, so older me/results cannot restore a logged-out user.
  csrf = null;
  publish('logging-out', '正在退出登录。', previous.id, previous.companyId);
  let failure: string;
  try {
    const response = await fetch('/auth/wps/logout', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', headers: { 'x-csrf-token': token },
    });
    if (generation !== expected) return snapshot;
    if (response.status === 204) {
      publish('anonymous', '已退出登录。');
      return snapshot;
    }
    failure = response.status === 403 ? '退出被拒绝（403），尚未确认会话撤销。'
      : response.status === 404 ? '登录路由未启用（404），尚未确认会话撤销。'
      : `退出失败（HTTP ${response.status}），尚未确认会话撤销。`;
  } catch {
    failure = '退出请求失败，服务端是否已撤销会话未知；未自动重试。';
  }
  if (generation === expected) {
    // Preserve the last confirmed identity, explicitly marked as uncertain after failure.
    csrf = token;
    publish('authenticated', failure, previous.id, previous.companyId, previous.role);
  }
  return snapshot;
}

async function requestJson<T>(path: string, init?: RequestInit, expected = generation): Promise<T> {
  // Callers supply encoded paths under this private API prefix, never external destinations.
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, { ...init, credentials: 'same-origin' });
  } catch {
    current(expected);
    throw new ApiError({ code: 'NETWORK_UNREACHABLE', message: '与服务断开连接。请手动检查；未自动重试。' });
  }
  current(expected);
  if (!response.ok) {
    if (response.status === 401) invalidate(expected);
    throw await parseError(response);
  }
  try {
    const body = await response.json() as T;
    current(expected);
    return body;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    current(expected);
    throw new ApiError({ code: 'BAD_RESPONSE', message: '服务端返回了无法解析的内容。', status: response.status });
  }
}

export async function getAuditLogs(filters: AuditLogFilters): Promise<AuditLogPage> {
  const result = await requestJson<AuditLogPage>(`/audit-logs?${auditSearchParams(filters)}`, {
    cache: 'no-store',
  });
  if (result?.page !== filters.page || result.page_size !== filters.page_size
      || !Array.isArray(result.items) || result.items.length > result.page_size) {
    throw new ApiError({ code: 'BAD_AUDIT_RESPONSE', message: '审计分页响应无效。' });
  }
  return result;
}

export interface UploadPageInput {
  file_name: string;
  data_base64: string;
}

/** §4.1 `POST /api/v1/uploads`，`application/json`（不是 multipart） */
export function uploadPages(detectionDate: string, pages: UploadPageInput[]): Promise<UploadResponse> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    return Promise.reject(new ApiError({ code: 'SESSION_REQUIRED', status: 401, message: '请先确认登录状态，再上传。' }));
  }
  const expected = generation;
  return requestJson<UploadResponse>('/uploads', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'x-csrf-token': csrf },
    body: JSON.stringify({ detection_date: detectionDate, pages }),
  }, expected);
}

/** §5.1b 注册合成页元数据清单 */
export function listSyntheticPages(): Promise<SyntheticPageMeta[]> {
  return requestJson<SyntheticPageMeta[]>('/synthetic-pages');
}

/** §5.1b 合成页 PNG 字节 */
export async function fetchSyntheticBytes(key: string): Promise<Blob> {
  let response: Response;
  try {
    response = await fetch(`${BASE}/synthetic-pages/${encodeURIComponent(key)}/bytes`, { credentials: 'same-origin' });
  } catch {
    throw new ApiError({ code: 'NETWORK_UNREACHABLE', message: '与服务断开连接。请确认本地服务已启动后重新检查。' });
  }
  if (!response.ok) throw await parseError(response);
  return await response.blob();
}

export function getBatch(batchId: string): Promise<BatchDetail> {
  return requestJson<BatchDetail>(`/batches/${encodeURIComponent(batchId)}`);
}

export async function listBatches(limit = 20): Promise<BatchListResponse> {
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw new Error('Invalid batch list limit');
  const parsed = parseBatchList(await requestJson<unknown>(`/batches?limit=${limit}`, { cache: 'no-store' }));
  if (!parsed) throw new ApiError({ code: 'BAD_BATCH_LIST', message: '批次列表响应无效。' });
  return parsed;
}

export async function diffJudgmentRuns(batchId: string, leftRunId: string, rightRunId: string): Promise<JudgmentRunDiff> {
  const params = new URLSearchParams({ left_run_id: leftRunId, right_run_id: rightRunId });
  const raw = await requestJson<unknown>(`/batches/${encodeURIComponent(batchId)}/judgments/diff?${params}`, { cache: 'no-store' });
  const parsed = parseJudgmentDiff(raw, batchId, leftRunId, rightRunId);
  if (!parsed) throw new ApiError({ code: 'BAD_JUDGMENT_DIFF', message: '历史运行差异响应无效。' });
  return parsed;
}

export function getDocuments(batchId: string): Promise<DocumentView[]> {
  return requestJson<DocumentView[]>(`/batches/${encodeURIComponent(batchId)}/documents`);
}

export function getPages(batchId: string): Promise<PageView[]> {
  return requestJson<PageView[]>(`/batches/${encodeURIComponent(batchId)}/pages`);
}

export function getFields(batchId: string, pageNo: number): Promise<FieldView[]> {
  return requestJson<FieldView[]>(`/batches/${encodeURIComponent(batchId)}/pages/${pageNo}/fields`);
}

/** FileReader → base64（去掉 `data:...;base64,` 前缀） */
export function readAsBase64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = reader.result;
      if (typeof result !== 'string') {
        reject(new ApiError({ code: 'READ_FAILED', message: '读取文件字节失败，请重试。' }));
        return;
      }
      const comma = result.indexOf(',');
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => {
      reject(new ApiError({ code: 'READ_FAILED', message: '读取文件字节失败，请重试。' }));
    };
    reader.readAsDataURL(blob);
  });
}

const UPLOAD_REJECT_REASONS: Record<string, string> = {
  UPLOAD_EMPTY: '本次没有提交任何页面',
  EMPTY_PAGE: '存在解码后为空的页面',
  INVALID_BASE64: '页面字节编码非法',
  METADATA_TOO_LARGE: '文件名等元数据超长',
  DETECTION_DATE_REQUIRED: '未填写检测日期（本单元不会用今天代替）',
  DETECTION_DATE_INVALID: '检测日期格式非法（应为 YYYY-MM-DD）',
  UNSUPPORTED_INPUT: '文件格式不在白名单内，或为 PDF（本单元不做 PDF 分页）',
  FILE_TOO_LARGE: '整束解码后字节超过 50 MB',
  REQUEST_BODY_TOO_LARGE: '请求体过大',
  PAGE_COUNT_EXCEEDED: '页数超过单批 200 页上限',
  STORAGE_PATH_REFUSED: '服务端拒绝了访问路径',
};

const NOT_FOUND_CODES = ['BATCH_NOT_FOUND', 'PAGE_NOT_FOUND', 'DOCUMENT_NOT_FOUND', 'ORIG_UNAVAILABLE'];

/** §11.2：把错误翻译成用户可读的中文提示；不掩盖、不伪装成功 */
export function errorText(error: unknown): string {
  if (!(error instanceof ApiError)) {
    return error instanceof Error ? error.message : '发生未知错误，请重试。';
  }
  const { code } = error;

  const reject = UPLOAD_REJECT_REASONS[code];
  if (reject) {
    return `这个文件无法上传：${reject}。当前仅支持已注册的合成 PNG 演示页，单批不超过 200 页、整束不超过 50 MB。PDF 暂不支持分页。`;
  }
  if (code === 'SYNTHETIC_FIXTURE_REQUIRED') {
    const name = error.detail ?? '所选文件';
    return `本单元只接受已注册的合成演示页：${name} 未登记，已整批拒绝（未写入任何数据）。请使用『加载合成演示页』。`;
  }
  if (code === 'CONFLICT_DUPLICATE_CONTENT_CONTEXT') {
    return `相同内容已上传过，但检测日期不同（已有 ${error.existing_detection_date ?? '未知'}，本次 ${error.requested_detection_date ?? '未知'}）。请确认日期后重试。`;
  }
  if (NOT_FOUND_CODES.includes(code)) {
    return '找不到该批次/页面，可能已被清理。请返回列表重新选择。';
  }
  if (code === 'HOST_NOT_ALLOWED' || code === 'ORIGIN_NOT_ALLOWED') {
    return '请求来源不被允许（仅允许本机 localhost 演示入口）。';
  }
  if (code === 'TERMINAL_STATE_UNCONFIRMED') {
    return '服务处理失败，该批次终态未确认、需要恢复。请勿重复上传；本单元不提供自动恢复。';
  }
  if (code === 'NETWORK_UNREACHABLE') return error.message;

  const base = error.message;
  return error.hint ? `${base}。${error.hint}` : base;
}


function judgmentObject(value: unknown): Record<string, unknown> {
  if (!isRecord(value) || Array.isArray(value)) throw judgmentBadResponse();
  return value;
}
function judgmentBadResponse(): ApiError {
  return new ApiError({ code: 'BAD_RESPONSE', message: '判定运行响应形状或身份不一致，未显示为成功。' });
}
function judgmentFields(
  object: Record<string, unknown>, strings: readonly string[],
  nullable: readonly string[], booleans: readonly string[],
) {
  if (strings.some(key => typeof object[key] !== 'string')
      || nullable.some(key => object[key] !== null && typeof object[key] !== 'string')
      || booleans.some(key => typeof object[key] !== 'boolean')) throw judgmentBadResponse();
}
function judgmentRun(value: unknown, batchId: string): JudgmentRunSummary {
  const o = judgmentObject(value);
  judgmentFields(o, ['run_id', 'batch_id', 'policy_version', 'input_digest', 'status', 'started_at', 'finished_at'],
    ['spec_version', 'blocked_code', 'blocked_detail'], ['is_current']);
  if (o.batch_id !== batchId || typeof o.record_count !== 'number'
      || !Number.isInteger(o.record_count) || o.record_count < 0) throw judgmentBadResponse();
  return o as unknown as JudgmentRunSummary;
}
function judgmentItem(value: unknown): JudgmentItem {
  const o = judgmentObject(value);
  judgmentFields(o, ['spec_item_id', 'status', 'judgment_type', 'compare_target', 'standard_kind', 'severity', 'reason'],
    ['measured', 'allowed_low', 'allowed_high', 'measured_low', 'measured_high', 'nominal', 'deviation', 'usl', 'lsl', 'reason_code'],
    ['is_ctq', 'measured_low_closed', 'measured_high_closed', 'allowed_low_closed', 'allowed_high_closed']);
  return o as unknown as JudgmentItem;
}
function judgmentRecord(value: unknown): JudgmentRecord {
  const o = judgmentObject(value);
  judgmentFields(o, ['record_key', 'quality_status', 'workflow_status', 'reason'], ['reason_code'], ['duplicate', 'ctq_veto']);
  if (!Array.isArray(o.items)) throw judgmentBadResponse();
  return { ...o, items: o.items.map(judgmentItem) } as unknown as JudgmentRecord;
}

export async function getJudgmentRuns(batchId: string): Promise<JudgmentRunList> {
  const raw = await requestJson<unknown>(`/batches/${encodeURIComponent(batchId)}/judgments/runs`);
  const o = judgmentObject(raw);
  if (o.batch_id !== batchId || !Array.isArray(o.runs)) throw judgmentBadResponse();
  const runs = o.runs.map(value => judgmentRun(value, batchId));
  if (new Set(runs.map(run => run.run_id)).size !== runs.length) throw judgmentBadResponse();
  return { batch_id: batchId, runs };
}

export async function getJudgmentRun(batchId: string, runId: string): Promise<JudgmentRunDetail> {
  const raw = await requestJson<unknown>(`/batches/${encodeURIComponent(batchId)}/judgments/runs/${encodeURIComponent(runId)}`);
  const o = judgmentObject(raw);
  judgmentFields(o, ['batch_id', 'quality_status', 'workflow_status', 'reason'], ['reason_code'], ['ctq_veto']);
  if (o.batch_id !== batchId || !Array.isArray(o.records)) throw judgmentBadResponse();
  const run = judgmentRun(o.run, batchId);
  if (run.run_id !== runId) throw judgmentBadResponse();
  return { ...o, run, records: o.records.map(judgmentRecord) } as unknown as JudgmentRunDetail;
}

export type JudgmentAlertPreview = {
  status: 'unavailable' | 'no_failure';
  candidate: null;
} | {
  status: 'candidate';
  candidate: {
    run_id: string;
    alert_key: string;
    trigger: 'ctq_failed' | 'batch_failed';
    failed_records: number;
    ctq_failed_records: number;
    duplicate_records: number;
  };
};

export async function getJudgmentAlertPreview(batchId: string): Promise<JudgmentAlertPreview> {
  const path = `/batches/${encodeURIComponent(batchId)}/judgments/alert-preview`;
  const preview = judgmentObject(await requestJson<unknown>(path, {cache: 'no-store'}));
  if (preview.batch_id !== batchId) throw judgmentBadResponse();
  if (preview.status === 'no_failure' || preview.status === 'unavailable') {
    if (preview.candidate !== null) throw judgmentBadResponse();
    return {status: preview.status, candidate: null};
  }
  if (preview.status !== 'candidate') throw judgmentBadResponse();
  const details = judgmentObject(preview.candidate);
  const {run_id, alert_key, trigger, failed_records, ctq_failed_records, duplicate_records} = details;
  if (typeof run_id !== 'string' || !run_id || run_id.length > 64
      || typeof alert_key !== 'string' || !/^[0-9a-f]{64}$/.test(alert_key)
      || (trigger !== 'ctq_failed' && trigger !== 'batch_failed')
      || typeof failed_records !== 'number' || !Number.isSafeInteger(failed_records)
      || typeof ctq_failed_records !== 'number' || !Number.isSafeInteger(ctq_failed_records)
      || typeof duplicate_records !== 'number' || !Number.isSafeInteger(duplicate_records)
      || failed_records < 1 || ctq_failed_records < 0 || ctq_failed_records > failed_records
      || duplicate_records < 0 || (trigger === 'ctq_failed') !== (ctq_failed_records > 0)) {
    throw judgmentBadResponse();
  }
  return {status: 'candidate', candidate: {
    run_id, alert_key, trigger, failed_records, ctq_failed_records, duplicate_records,
  }};
}

interface DetectionSummary {
  total: number;
  passed: number;
  failed: number;
  not_judged: number;
}

export interface DetectionModelSummary extends DetectionSummary {
  model_code: string | null;
}

export interface DetectionResults {
  summary?: DetectionSummary;
  records: {
    batch_id: string;
    detection_date: string;
    record_key: string;
    quality_status: string;
    workflow_status: string;
  }[];
  has_next: boolean;
}

export function searchDetectionResults(
  question: string, page: number, modelCode: string | null = null,
): Promise<DetectionResults> {
  const params = new URLSearchParams({ question, page: String(page) });
  if (modelCode !== null) params.set('model_code', modelCode);
  return requestJson<DetectionResults>(`/detection-results?${params}`);
}

export interface DetectionOverLimit {
  detection_date: string;
  batch_id: string | null;
  item_code: string;
  records: {
    batch_id: string;
    detection_date: string;
    record_key: string;
    standard_kind: 'customer' | 'internal';
    spec_version: string;
    item_name: string;
  }[];
  unmapped_items: number;
}

export function findDetectionOverLimit(question: string): Promise<DetectionOverLimit> {
  const params = new URLSearchParams({ question });
  return requestJson<DetectionOverLimit>(`/detection-results/over-limit?${params}`);
}

export interface DetectionFailureRanking {
  items: { standard_kind: string; item_code: string; item_name: string; count: number }[];
  unmapped_failures: number;
}

export interface DetectionCapability {
  series: Array<{
    key: DetectionSeriesKey;
    lower: string | null;
    upper: string | null;
    sample_count: number;
    below_reference_sample_size: boolean;
    mean: string | null;
    overall_sigma: string | null;
    pp: string | null;
    ppk: string | null;
  }>;
  excluded_items: number;
}

export function getDetectionCapability(
  question: string, modelCode: string,
): Promise<DetectionCapability> {
  const params = new URLSearchParams({question, model_code: modelCode});
  return requestJson<DetectionCapability>(`/detection-results/capability?${params}`);
}

function spcDay(value: string): number {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000')) return NaN;
  const day = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(day.valueOf()) && day.toISOString().slice(0, 10) === value
    ? day.valueOf() : NaN;
}

function spcDecimal(value: string, positive = false): boolean {
  const match = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/.exec(value);
  if (!match || value.length > 80) return false;
  const [, sign, whole = '', fraction = match[4] ?? '', , exponent = '0'] = match;
  const digits = (whole + fraction).replace(/^0+/, '');
  const scale = Number(exponent) - fraction.length;
  const adjusted = scale + Math.max(digits.length - 1, 0);
  return digits.length <= 64 && Math.abs(scale) <= 128 && Math.abs(adjusted) <= 100
    && (!positive || (sign !== '-' && digits.length > 0));
}

function spcSearchParams(input: DetectionSpcInput): URLSearchParams {
  const modelCode = input.modelCode.trim();
  const centerLine = input.centerLine.trim();
  const sigma = input.sigma.trim();
  const days = (spcDay(input.endDate) - spcDay(input.startDate)) / 86_400_000;
  let message = '';
  if (!modelCode || Array.from(modelCode).length > 128) message = '请输入有效的型号编码。';
  else if (!(days >= 0 && days < 366)) message = '请输入有效且不超过 366 天的检测日期范围。';
  else if (!spcDecimal(centerLine)) message = '中心线必须是计算精度范围内的有限十进制数。';
  else if (!spcDecimal(sigma, true)) message = '标准差必须是计算精度范围内严格大于 0 的有限十进制数。';
  else if (!input.rules.length || new Set(input.rules).size !== input.rules.length
    || !input.rules.every(rule => Number.isInteger(rule) && rule >= 1 && rule <= 8)) {
    message = '请选择至少一条规则。规则编号须为 1 至 8 的整数且不能重复。';
  }
  if (message) throw new ApiError({ code: 'DETECTION_SPC_INVALID', message });
  return new URLSearchParams({
    question: `${input.startDate} 至 ${input.endDate} 的全部检测记录`,
    model_code: modelCode,
    center_line: centerLine,
    sigma,
    rules: input.rules.join(','),
  });
}

const spcKeyFields = [
  'spec_version', 'spec_digest', 'policy_version', 'standard_kind',
  'spec_item_id', 'item_code', 'item_name', 'unit',
] as const satisfies readonly (keyof DetectionSeriesKey)[];
const spcWindowSize = [1, 9, 6, 14, 3, 5, 15, 8];

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function isSpcSeries(value: unknown, rules: readonly number[]): boolean {
  if (!isRecord(value)) return false;
  const { key, observation_count, missing_count, signals } = value;
  if (!isRecord(key) || !spcKeyFields.every(field => typeof key[field] === 'string')
    || (key.standard_kind !== 'customer' && key.standard_kind !== 'internal')
    || !isCount(observation_count) || !isCount(missing_count)
    || !Array.isArray(signals)) return false;
  const length = observation_count + missing_count;
  return length > 0 && length <= 10_000 && signals.every(signal =>
    isRecord(signal) && typeof signal.rule === 'number' && rules.includes(signal.rule)
    && isCount(signal.start_index) && isCount(signal.end_index)
    && signal.point_index === signal.end_index && signal.end_index < length
    && signal.end_index - signal.start_index + 1 === spcWindowSize[signal.rule - 1]);
}

export async function getDetectionSpc(input: DetectionSpcInput): Promise<DetectionSpc> {
  const params = spcSearchParams(input);
  const rules = [...input.rules].sort((left, right) => left - right);
  const raw = await requestJson<unknown>(`/detection-results/spc?${params}`, { cache: 'no-store' });
  if (!isRecord(raw) || raw.baseline_source !== 'caller_explicit'
    || raw.sequence_order !== 'batch_id_record_key' || !asString(raw.disclaimer)
    || !isCount(raw.excluded_items) || !Array.isArray(raw.rules)
    || raw.rules.length !== rules.length || !rules.every((rule, index) => rule === (raw.rules as unknown[])[index])
    || !Array.isArray(raw.series) || !raw.series.every(series => isSpcSeries(series, rules))) {
    throw new ApiError({ code: 'BAD_SPC_RESPONSE', message: 'SPC 试算响应无法核实，请重新试算。' });
  }
  return raw as unknown as DetectionSpc;
}

export function getDetectionModelSummary(question: string): Promise<DetectionModelSummary[]> {
  const params = new URLSearchParams({ question });
  return requestJson<DetectionModelSummary[]>(`/detection-results/models?${params}`);
}

export function getDetectionFailureRanking(
  question: string, modelCode: string | null = null,
): Promise<DetectionFailureRanking> {
  const params = new URLSearchParams({ question });
  if (modelCode !== null) params.set('model_code', modelCode);
  return requestJson<DetectionFailureRanking>(`/detection-results/failure-ranking?${params}`);
}

export async function createManualScan(file: File, key: string, sha256: string,
  expectedSession: ManualUploadSession) {
  if (!sameManualUploadSession(expectedSession, snapshot)) throw changed();
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', status: 401, message: '请先登录。' });
  }
  const raw = await requestJson<unknown>('/manual-scans', {
    method: 'POST', cache: 'no-store',
    headers: { 'Content-Type': 'image/png', 'Idempotency-Key': key, 'X-CSRF-Token': csrf },
    body: file,
  }, expectedSession.generation);
  const draft = parseManualDraft(raw, undefined, sha256);
  if (!draft) throw new ApiError({ code: 'BAD_MANUAL_DRAFT', message: '保存回执无法核实，请用同一文件重试。' });
  return draft;
}

export async function getManualScan(id: string) {
  if (!/^[0-9a-f]{32}$/.test(id)) throw new ApiError({ code: 'BAD_MANUAL_ID', message: '草稿编号格式不正确。' });
  const raw = await requestJson<unknown>(`/manual-scans/${id}`, { cache: 'no-store' });
  const draft = parseManualDraft(raw, id);
  if (!draft) throw new ApiError({ code: 'BAD_MANUAL_DRAFT', message: '草稿内容无法核实，请重新读取。' });
  return draft;
}

export async function getManualFields(draft: ManualScanDraft, expectedSession: ManualUploadSession) {
  if (!sameManualUploadSession(expectedSession, snapshot)) throw changed();
  if (!parseManualDraft(draft)) throw new Error('Invalid draft');
  const raw = await requestJson<unknown>(`/manual-scans/${draft.draft_id}/fields`, { cache: 'no-store' }, expectedSession.generation);
  const list = parseManualFields(raw, draft.width, draft.height);
  if (!list) throw new ApiError({ code: 'BAD_MANUAL_FIELDS', message: '字段内容无法核实，请重新读取。' });
  return list;
}

export async function saveManualField(draft: ManualScanDraft, fieldId: string | null, revision: number,
  value: ManualFieldInput, key: string, expectedSession: ManualUploadSession) {
  if (!sameManualUploadSession(expectedSession, snapshot)) throw changed();
  if (!csrf) throw new ApiError({ code: 'SESSION_REQUIRED', status: 401, message: '请先登录。' });
  if (!parseManualDraft(draft)) throw new Error('Invalid draft');
  if (fieldId !== null && !/^[0-9a-f]{32}$/.test(fieldId)) throw new Error('Invalid field');
  const suffix = fieldId === null ? '' : `/${fieldId}`;
  const raw = await requestJson<unknown>(`/manual-scans/${draft.draft_id}/fields${suffix}`, {
    method: fieldId === null ? 'POST' : 'PUT', cache: 'no-store',
    headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key, 'X-CSRF-Token': csrf },
    body: JSON.stringify({ expected_revision: revision, ...value }),
  }, expectedSession.generation);
  const receipt = parseManualFieldReceipt(raw, revision, fieldId);
  if (!receipt) throw new ApiError({ code: 'BAD_MANUAL_RECEIPT', message: '保存结果无法核实，请重新读取；不要更换内容重试。' });
  return receipt;
}

export async function getManualCatalog(draft: ManualScanDraft, expectedSession: ManualUploadSession) {
  if (!sameManualUploadSession(expectedSession, snapshot)) throw changed();
  if (!parseManualDraft(draft)) throw new Error('Invalid draft');
  const raw = await requestJson<unknown>(`/manual-scans/${draft.draft_id}/review-catalog`, {cache: 'no-store'}, expectedSession.generation);
  const result = parseManualCatalog(raw, draft);
  if (!result) throw new ApiError({code:'BAD_MANUAL_CATALOG', message:'型号或列目录无法核实，请重新读取。'});
  return result;
}

export async function getManualCandidate(draft: ManualScanDraft, list: ManualFieldList, input: CandidateInput, catalog: ManualCatalog,
  expectedSession: ManualUploadSession) {
  if (!sameManualUploadSession(expectedSession, snapshot)) throw changed();
  if (!csrf) throw new ApiError({code:'SESSION_REQUIRED', status:401, message:'请先登录。'});
  if (!parseManualDraft(draft) || list.revision !== input.expected_revision) throw new Error('Invalid draft revision');
  const raw = await requestJson<unknown>(`/manual-scans/${draft.draft_id}/review-candidate`, {
    method:'POST', cache:'no-store', headers:{'Content-Type':'application/json','X-CSRF-Token':csrf}, body:JSON.stringify(input),
  }, expectedSession.generation);
  const result = parseManualCandidate(raw, draft, list, input, expectedSession.id ?? '', catalog);
  if (!result) throw new ApiError({code:'BAD_MANUAL_CANDIDATE', message:'复核候选与当前草稿不一致，请重新读取。'});
  return result;
}

export async function confirmManualCandidate(draft: ManualScanDraft, input: CandidateInput,
  digest: string, expected: ManualUploadSession) {
  if (!sameManualUploadSession(expected, snapshot)) throw changed();
  if (!csrf) throw new ApiError({code: 'SESSION_REQUIRED', status: 401, message: '请先登录。'});
  if (!parseManualDraft(draft) || !/^[a-f0-9]{64}$/.test(digest)) throw new Error('Invalid candidate');
  const raw = await requestJson<unknown>(`/manual-scans/${draft.draft_id}/review-confirmations`, {
    method: 'POST', cache: 'no-store',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf, 'Idempotency-Key': `manual-confirm-v1-${digest}`},
    body: JSON.stringify({candidate: input, candidate_digest: digest, confirmed: true}),
  }, expected.generation);
  const receipt = confirmationReceipt(raw, draft.draft_id, digest);
  if (!receipt) throw new ApiError({code: 'BAD_MANUAL_CONFIRMATION', message: '确认回执无法核实。'});
  return receipt;
}

export async function getManualWpsPreview(draft: ManualScanDraft, list: ManualFieldList, input: CandidateInput,
  candidate: ManualCandidate, receipt: ManualConfirmationReceipt, expected: ManualUploadSession) {
  if (!sameManualUploadSession(expected, snapshot)) throw changed();
  if (!parseManualDraft(draft) || receipt.status !== 'matches_current_context'
    || !/^[a-f0-9]{32}$/.test(receipt.confirmation_id)) throw new Error('Invalid confirmation');
  const raw = await requestJson<unknown>(
    `/manual-scans/${draft.draft_id}/review-confirmations/${receipt.confirmation_id}/wps-preview`,
    {cache: 'no-store'}, expected.generation,
  );
  const plan = parseManualWpsPreview(raw, draft, list, input, candidate, receipt);
  if (!plan) throw new ApiError({code: 'BAD_MANUAL_WPS_PREVIEW', message: '预览与本次人工确认不一致。'});
  return plan;
}

export interface ExtractedTableColumn {
  key: string;
  label: string;
  numeric: boolean;
}

export interface ExtractedTableRow {
  row_id: string;
  page_no: number;
  source_row_index: number;
  values: Record<string, string>;
  confidence_avg: number;
  low_confidence_fields: string[];
  raw_cells: Record<string, string>;
}

export interface ExtractedBatchTable {
  batch_id: string;
  pages_scanned: number;
  detected_rotations: Record<string, number>;
  columns: ExtractedTableColumn[];
  rows: ExtractedTableRow[];
  warnings: string[];
}

export interface ExcelMappedColumn {
  key: string;
  label: string;
  column: string;
  header_text: string;
  header_row: number;
}

export interface ExcelSheetInspectInfo {
  name: string;
  header_rows: number[];
  first_data_row: number;
  last_populated_row: number;
  next_data_row: number;
  mapped_columns: ExcelMappedColumn[];
  reported_ssa_formula_offset: number | null;
}

export interface ExcelInspectResponse {
  file_name: string;
  sheets: ExcelSheetInspectInfo[];
}

export interface ExcelFilledCell {
  cell: string;
  row: number;
  column: string;
  field_key: string;
  field_label: string;
  value: string | number;
  formula: string | null;
}

export interface ExcelAutofillResponse {
  batch_id: string;
  sheet_name: string;
  start_row: number;
  end_row: number;
  rows_written: number;
  filled_cells: ExcelFilledCell[];
  skipped_fields: string[];
  readback_verified: boolean;
  output_file_name: string;
  output_sha256: string;
  output_base64: string;
}

export async function getBatchExtractedRows(batchId: string): Promise<ExtractedBatchTable> {
  const raw = await requestJson<unknown>(`/batches/${encodeURIComponent(batchId)}/extracted-rows`, {
    cache: 'no-store',
  });
  if (!isRecord(raw) || raw.batch_id !== batchId || !Array.isArray(raw.columns)
      || !Array.isArray(raw.rows) || !Array.isArray(raw.warnings)) {
    throw new ApiError({ code: 'BAD_EXTRACTED_ROWS', message: '自动提取结果格式无法核实，请刷新后重试。' });
  }
  return raw as unknown as ExtractedBatchTable;
}

export async function inspectExcelWorkbook(
  fileName: string,
  workbookBase64: string,
): Promise<ExcelInspectResponse> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', status: 401, message: '请先确认登录状态后再上传 Excel 文件。' });
  }
  const raw = await requestJson<unknown>('/excel-autofill/inspect', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', 'x-csrf-token': csrf },
    body: JSON.stringify({ file_name: fileName, workbook_base64: workbookBase64 }),
  });
  if (!isRecord(raw) || !Array.isArray(raw.sheets)) {
    throw new ApiError({ code: 'BAD_WORKBOOK_INSPECT', message: 'Excel 结构解析响应不完整。' });
  }
  return raw as unknown as ExcelInspectResponse;
}

export async function autofillExcelWorkbook(
  batchId: string,
  payload: {
    file_name: string;
    workbook_base64: string;
    sheet_name: string;
    rows: Record<string, string>[];
    column_overrides?: Record<string, string>;
  },
): Promise<ExcelAutofillResponse> {
  if (snapshot.phase !== 'authenticated' || !csrf) {
    throw new ApiError({ code: 'SESSION_REQUIRED', status: 401, message: '请先确认登录状态后再执行自动填入。' });
  }
  const raw = await requestJson<unknown>(`/batches/${encodeURIComponent(batchId)}/excel-autofill`, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', 'x-csrf-token': csrf },
    body: JSON.stringify(payload),
  });
  if (!isRecord(raw) || raw.batch_id !== batchId || raw.readback_verified !== true
      || typeof raw.output_base64 !== 'string' || typeof raw.output_file_name !== 'string'
      || !Array.isArray(raw.filled_cells)) {
    throw new ApiError({ code: 'BAD_WORKBOOK_AUTOFILL', message: '自动填入回执无法核实，请勿重复覆盖。' });
  }
  return raw as unknown as ExcelAutofillResponse;
}
