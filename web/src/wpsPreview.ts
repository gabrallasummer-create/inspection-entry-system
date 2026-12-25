import type { ReviewView } from './types';

export interface WpsPreviewColumn { column: string; title: string; unit: string }
export interface WpsPreviewCell {
  column: string; title: string; kind: 'text' | 'date' | 'decimal' | 'derived';
  value: string; unit?: string; source_field_id?: string; derivation?: string;
}
export interface WpsPreview {
  batch_id: string; review_revision: number; review_digest: string; plan_digest: string;
  target: { file_id: string; sheet_id: string; sheet_name: string };
  detection_date: string; field_columns: Record<string, string>;
  cells: WpsPreviewCell[]; omitted_field_ids: string[];
  issues: { code: string; field_id?: string; column?: string; expected_unit?: string }[];
  mapping_complete: boolean; execution_eligible: false; quality_release: false;
  execution_blockers: string[]; available_columns: WpsPreviewColumn[];
}


function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

// Compare decimal strings exactly, including scientific notation, without floats.
function decimal(value: string): [bigint, number] | null {
  if (value.length > 128) return null;
  const match = /^([+-]?)([0-9]*)(?:\.([0-9]*))?(?:[eE]([+-]?[0-9]+))?$/.exec(value);
  if (!match || (!match[2] && !match[3])) return null;
  const exponent = Number(match[4] || '0') - (match[3] || '').length;
  if (!Number.isInteger(exponent) || Math.abs(exponent) > 200) return null;
  return [BigInt(`${match[1] === '-' ? '-' : ''}${match[2]}${match[3] || ''}`), exponent];
}

export function sameNumber(left: string, right: string, subtractHalf = false): boolean {
  const a = decimal(left), b = decimal(right);
  if (!a || !b) return false;
  const scale = Math.min(a[1], b[1], -1);
  return a[0] * 10n ** BigInt(a[1] - scale)
    === b[0] * 10n ** BigInt(b[1] - scale) - (subtractHalf ? 5n * 10n ** BigInt(-1 - scale) : 0n);
}

export function validateWpsPreview(raw: unknown, view: ReviewView,
  fieldColumns: Record<string, string>): raw is WpsPreview {
  const column = (v: unknown) => typeof v === 'string' && /^[A-Z]{1,2}$/.test(v);
  const optionalText = (v: unknown) => v === undefined || typeof v === 'string';
  const strings = (v: unknown) => Array.isArray(v) && v.every(x => typeof x === 'string');
  if (!isRecord(raw) || raw.batch_id !== view.batch_id || raw.review_revision !== view.revision
      || raw.review_digest !== view.digest || raw.detection_date !== view.detection_date
      || typeof raw.plan_digest !== 'string' || !/^[0-9a-f]{64}$/.test(raw.plan_digest)
      || raw.execution_eligible !== false || raw.quality_release !== false
      || typeof raw.mapping_complete !== 'boolean' || !isRecord(raw.target)
      || raw.target.sheet_name !== view.identity.target_sheet
      || typeof raw.target.sheet_id !== 'string' || typeof raw.target.file_id !== 'string'
      || !isRecord(raw.field_columns)
      || Object.keys(raw.field_columns).length !== Object.keys(fieldColumns).length
      || !Object.entries(raw.field_columns).every(([id, value]) => value === fieldColumns[id])
      || !Array.isArray(raw.available_columns) || !raw.available_columns.every(c => isRecord(c)
        && column(c.column) && typeof c.title === 'string' && typeof c.unit === 'string')
      || !Array.isArray(raw.cells) || !raw.cells.every(c => isRecord(c) && column(c.column)
        && typeof c.title === 'string' && typeof c.value === 'string'
        && ['text', 'date', 'decimal', 'derived'].includes(c.kind as string)
        && optionalText(c.unit) && optionalText(c.source_field_id) && optionalText(c.derivation))
      || !strings(raw.omitted_field_ids) || !strings(raw.execution_blockers)
      || !Array.isArray(raw.issues) || !raw.issues.every(i => isRecord(i)
        && typeof i.code === 'string' && optionalText(i.field_id) && optionalText(i.column)
        && optionalText(i.expected_unit))
      || raw.mapping_complete !== (raw.issues.length === 0)) return false;

  const plan = raw as unknown as WpsPreview;
  const sheetIds: Record<string, string> = {
    '示例DEMO-A-500': '46', '示例DEMO-A-350': '102',
    '示例DEMO-B-500': '47', '示例DEMO-B-450': '101',
  };
  const isTg = ['46', '102'].includes(plan.target.sheet_id);
  const measurementColumn = isTg ? /^(?:[G-MO-Z]|A[A-K]|AP)$/ : /^(?:[G-MO-Z]|A[A-J])$/;
  if (plan.target.file_id !== 'DEMO_FILE_ID_001' || sheetIds[plan.target.sheet_name] !== plan.target.sheet_id
      || plan.available_columns.some(c => !measurementColumn.test(c.column))) return false;
  const fields = new Map(view.fields.map(field => [field.field_id, field]));
  const available = new Map(plan.available_columns.map(c => [c.column, c]));
  const cells = new Map(plan.cells.map(cell => [cell.column, cell]));
  if (available.size !== plan.available_columns.length || cells.size !== plan.cells.length
      || new Set(plan.omitted_field_ids).size !== plan.omitted_field_ids.length
      || new Set(Object.values(fieldColumns)).size !== Object.keys(fieldColumns).length
      || Object.entries(fieldColumns).some(([id, col]) => !fields.has(id) || !available.has(col))) return false;
  const identity: Record<string, string | undefined> = {
    A: view.identity.production_date, C: view.identity.package_no, D: view.identity.batch_no,
  };
  const represented = new Set<string>();
  for (const cell of plan.cells) {
    if (cell.kind === 'text' || cell.kind === 'date') {
      if (!Object.hasOwn(identity, cell.column) || cell.value !== identity[cell.column]
          || cell.kind !== (cell.column === 'A' ? 'date' : 'text') || cell.source_field_id !== undefined) return false;
    } else if (cell.kind === 'decimal') {
      const field = cell.source_field_id ? fields.get(cell.source_field_id) : undefined;
      if (!field || fieldColumns[field.field_id] !== cell.column
          || field.normalized_value === null || !sameNumber(cell.value, field.normalized_value)
          || field.unit !== cell.unit || available.get(cell.column)?.unit !== cell.unit
          || cell.title !== available.get(cell.column)?.title
          || field.qualifier !== 'none' || field.uncertainty !== null || field.needs_review
          || field.uncertainty_invalid === true) return false;
      represented.add(field.field_id);
    } else {
      const measured = cells.get('M');
      if (cell.column !== 'N' || cell.derivation !== 'M - 0.5' || !measured
          || measured.kind !== 'decimal' || measured.source_field_id !== cell.source_field_id
          || cell.unit !== measured.unit || !sameNumber(cell.value, measured.value, true)) return false;
    }
  }
  if (cells.has('M') && !cells.has('N')) return false;
  for (const id of plan.omitted_field_ids) {
    const field = fields.get(id);
    if (!field || !fieldColumns[id] || field.normalized_value !== null || field.missing_result !== true || represented.has(id)) return false;
    represented.add(id);
  }
  for (const issue of plan.issues) {
    if (issue.field_id && !fields.has(issue.field_id)) return false;
  }
  if (plan.mapping_complete && (represented.size !== fields.size
      || Object.keys(identity).some(col => !cells.has(col)))) return false;
  return true;
}


export interface WpsPlanReceipt {
  plan_id: number; plan_digest: string; review_digest: string;
  status: 'current' | 'stale_review'; previous_plan_id: number | null;
  actor: string; trace_id: string; confirmed_at: string;
  plan: WpsPreview | null; execution_eligible: false; quality_release: false;
}

export function parseWpsPlanReceipt(raw: unknown, view: ReviewView): WpsPlanReceipt | null {
  const hash = (v: unknown) => typeof v === 'string' && /^[0-9a-f]{64}$/.test(v);
  const id = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v > 0;
  if (!isRecord(raw) || !id(raw.plan_id) || !hash(raw.plan_digest) || !hash(raw.review_digest)
      || (raw.previous_plan_id !== null && (!id(raw.previous_plan_id)
        || Number(raw.previous_plan_id) >= Number(raw.plan_id)))
      || typeof raw.actor !== 'string' || !raw.actor || typeof raw.trace_id !== 'string' || !raw.trace_id
      || typeof raw.confirmed_at !== 'string' || !raw.confirmed_at
      || raw.execution_eligible !== false || raw.quality_release !== false
      || raw.status !== (view.data_confirmed && raw.review_digest === view.digest ? 'current' : 'stale_review')
      || !isRecord(raw.plan) || raw.plan.batch_id !== view.batch_id
      || raw.plan.plan_digest !== raw.plan_digest || raw.plan.review_digest !== raw.review_digest) return null;
  if (raw.status === 'current') {
    if (!isRecord(raw.plan.field_columns)
        || !Object.values(raw.plan.field_columns).every(v => typeof v === 'string')
        || !validateWpsPreview(raw.plan, view, raw.plan.field_columns as Record<string, string>)
        || !raw.plan.mapping_complete) return null;
  }
  // Historical values must never be rendered as the current version's preview.
  return { ...raw, plan: raw.status === 'current' ? raw.plan : null } as unknown as WpsPlanReceipt;
}


export function parseConfirmedWpsPlanReceipt(raw: unknown, view: ReviewView,
  submitted: WpsPreview, previousPlanId: number | null): WpsPlanReceipt | null {
  const receipt = parseWpsPlanReceipt(raw, view);
  if (!receipt || receipt.status !== 'current' || receipt.plan_digest !== submitted.plan_digest
      || (receipt.previous_plan_id !== previousPlanId && receipt.plan_id !== previousPlanId)
      || !validateWpsPreview(receipt.plan, view, submitted.field_columns)) return null;
  return receipt;
}
