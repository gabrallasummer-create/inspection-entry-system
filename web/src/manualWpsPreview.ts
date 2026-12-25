import { expectedManualColumns } from './manualCandidate.ts';
import type { CandidateInput, ManualCandidate } from './manualCandidate';
import type { ManualConfirmationReceipt } from './manualCandidateUi';
import type { ManualFieldList } from './manualFields';
import type { ManualScanDraft } from './manualScan';
import { sameNumber } from './wpsPreview.ts';
import type { WpsPreviewCell } from './wpsPreview';

export interface ManualWpsPreview {
  target: {sheet_name: string};
  detection_date: string;
  cells: WpsPreviewCell[];
  omitted_field_ids: string[];
}

const record = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);

export function parseManualWpsPreview(raw: unknown, draft: ManualScanDraft, list: ManualFieldList,
  input: CandidateInput, candidate: ManualCandidate, receipt: ManualConfirmationReceipt): ManualWpsPreview | null {
  const target = candidate.target_context;
  if (!target || !input.detection_date || !input.production_date || !input.package_no || !input.batch_no
    || receipt.status !== 'matches_current_context' || !record(raw)
    || raw.preview_version !== 'manual-four-sheet-preview-v1' || raw.draft_id !== draft.draft_id
    || raw.draft_revision !== list.revision || raw.draft_revision !== input.expected_revision
    || raw.candidate_digest !== candidate.candidate_digest || raw.confirmation_id !== receipt.confirmation_id
    || raw.detection_date !== input.detection_date || raw.image_sha256 !== draft.source_sha256
    || !record(raw.image_size) || raw.image_size.width !== draft.width || raw.image_size.height !== draft.height
    || raw.judgment_status !== 'not_evaluated' || raw.execution_eligible !== false || raw.quality_release !== false
    || typeof raw.plan_digest !== 'string' || !/^[a-f0-9]{64}$/.test(raw.plan_digest)
    || !Array.isArray(raw.cells) || !Array.isArray(raw.omitted_field_ids) || !Array.isArray(raw.issues)) return null;
  const actualTarget = raw.target;
  const mapping = raw.field_columns;
  if (!record(actualTarget) || !Object.entries(target).every(([key, value]) => actualTarget[key] === value)
    || !record(mapping) || Object.keys(mapping).length !== Object.keys(input.field_columns).length
    || !Object.entries(input.field_columns).every(([id, column]) => mapping[id] === column)) return null;
  const issues = raw.issues.filter(record);
  if (issues.length !== candidate.issues.length || issues.length !== raw.issues.length
    || !candidate.issues.every(({code, field_id}) =>
      issues.some(issue => issue.code === code && issue.field_id === field_id))) return null;
  const cells = new Map<string, Record<string, unknown>>();
  for (const cell of raw.cells) {
    if (!record(cell) || typeof cell.column !== 'string' || cells.has(cell.column)) return null;
    cells.set(cell.column, cell);
  }
  const identity = [
    ['A', '生产日期', 'date', input.production_date],
    ['C', '序号（包号）', 'text', input.package_no],
    ['D', '批次', 'text', input.batch_no],
  ];
  for (const [column, title, kind, value] of identity) {
    const cell = cells.get(column);
    if (!cell || cell.title !== title || cell.kind !== kind || cell.value !== value
      || cell.unit !== undefined || cell.derivation !== undefined) return null;
  }
  const omitted = new Set<unknown>(raw.omitted_field_ids);
  if (omitted.size !== raw.omitted_field_ids.length) return null;
  const columns = expectedManualColumns(target.sheet_name);
  let expectedCount = identity.length;
  for (const field of list.fields) {
    const column = input.field_columns[field.field_id];
    const spec = columns.find(c => c.column === column);
    if (!spec || spec.unit !== field.unit) return null;
    if (field.value === null) {
      if (!omitted.delete(field.field_id)) return null;
      continue;
    }
    const check = (key: string, title: string, kind: string, measured: string, derived = false) => {
      const cell = cells.get(key);
      return !!cell && cell.title === title && cell.kind === kind && cell.source === 'manual'
        && cell.unit === spec.unit && cell.source_field_id === field.field_id
        && record(cell.bbox) && cell.bbox.x === field.bbox.x && cell.bbox.y === field.bbox.y
        && cell.bbox.width === field.bbox.width && cell.bbox.height === field.bbox.height
        && cell.derivation === (derived ? 'M - 0.5' : undefined)
        && typeof cell.value === 'string' && /^-?[0-9]+(?:\.[0-9]+)?$/.test(cell.value)
        && sameNumber(cell.value, measured, derived);
    };
    const measurement = field.value.trim().replaceAll('_', '');
    if (!check(column, spec.title, 'decimal', measurement)) return null;
    expectedCount += 1;
    if (column === 'M') {
      if (!check('N', '报告比表', 'derived', measurement, true)) return null;
      expectedCount += 1;
    }
  }
  if (omitted.size || cells.size !== expectedCount) return null;
  return {
    target: {sheet_name: target.sheet_name},
    detection_date: input.detection_date,
    cells: raw.cells as WpsPreviewCell[],
    omitted_field_ids: raw.omitted_field_ids as string[],
  };
}
