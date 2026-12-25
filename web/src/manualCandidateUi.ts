import type { CandidateInput } from './manualCandidate';
import type { ManualFieldList } from './manualFields';

export interface CandidateForm {
  model: string; sheet: string; detection: string; production: string;
  batch: string; package: string; singlePackage: boolean; columns: Record<string,string>;
}

export function candidateInput(list: ManualFieldList, form: CandidateForm): CandidateInput | null {
  if ([form.batch, form.package].some(value => value !== '' && !value.trim())) return null;
  const mappings = Object.entries(form.columns).filter(([, column]) => column !== '');
  if (mappings.some(([id]) => !list.fields.some(field => field.field_id === id))
    || new Set(mappings.map(([, column]) => column)).size !== mappings.length) return null;
  return {
    expected_revision: list.revision,
    model_id: form.model || null,
    target_sheet: form.sheet || null,
    detection_date: form.detection || null,
    production_date: form.production || null,
    batch_no: form.batch || null,
    package_no: form.package || null,
    single_package_confirmed: form.singlePackage,
    field_columns: Object.fromEntries(mappings),
  };
}

const issueText: Record<string,string> = {
  TARGET_SHEET_REQUIRED: '请选择目标表。', DETECTION_DATE_REQUIRED: '请填写检测日期。',
  PRODUCTION_DATE_REQUIRED: '请单独填写生产日期。', BATCH_NO_REQUIRED: '请填写批号。',
  PACKAGE_NO_REQUIRED: '请填写包号。', SINGLE_PACKAGE_CONFIRMATION_REQUIRED: '请确认单包。',
  MODEL_IDENTITY_UNAVAILABLE: '型号、目标表或检测日期不匹配，请核对。',
  STANDARD_SELECTION_UNVERIFIED: '标准尚未选定和验证，不能据此判定。',
  MANUAL_FIELDS_REQUIRED: '请先录入人工字段。', FIELD_MAPPING_REQUIRED: '请明确选择目标列。',
  MISSING_RESULT_REQUIRES_REVIEW: '结果未提供，请核对。',
  MEASUREMENT_REVIEW_REQUIRED: '结果无法作为普通数值，请核对。',
  UNIT_CONFIRMATION_REQUIRED: '字段单位与目标列不一致，请核对。',
};
export function candidateIssue(code: string): string {
  return issueText[code] ?? `待核对事项（${code}）`;
}

export function canConfirmCandidate(issues: ReadonlyArray<{code: string}>): boolean {
  return issues.every(({code}) => code === 'STANDARD_SELECTION_UNVERIFIED'
    || code === 'MISSING_RESULT_REQUIRES_REVIEW');
}

export interface ManualConfirmationReceipt {
  confirmation_id: string;
  status: 'matches_current_context' | 'context_changed';
}

export function confirmationReceipt(raw: unknown, draftId: string, digest: string): ManualConfirmationReceipt | null {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return null;
  const value = raw as Record<string, unknown>;
  const {confirmation_id, status} = value;
  if (typeof confirmation_id !== 'string' || !/^[a-f0-9]{32}$/.test(confirmation_id)
    || (status !== 'matches_current_context' && status !== 'context_changed')
    || value.draft_id !== draftId || value.candidate_digest !== digest
    || value.review_confirmed !== (status === 'matches_current_context')
    || typeof value.replayed !== 'boolean' || value.execution_eligible !== false
    || value.quality_release !== false) return null;
  return {confirmation_id, status};
}
