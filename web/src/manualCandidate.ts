import type { ManualScanDraft } from './manualScan';
import type { ManualFieldList } from './manualFields';

export interface CatalogModel { model_id: string; model_code: string; name: string; effective_from: string; effective_to: string | null }
export interface CatalogColumn { column: string; title: string; unit: string | null }
export interface CatalogSheet { sheet_name: string; columns: CatalogColumn[] }
export interface ManualCatalog { draft_id: string; draft_revision: number; models: CatalogModel[]; sheets: CatalogSheet[] }
export interface CandidateInput {
  expected_revision: number; model_id: string | null; target_sheet: string | null;
  detection_date: string | null; production_date: string | null; batch_no: string | null;
  package_no: string | null; single_package_confirmed: boolean; field_columns: Record<string, string>;
}
export interface ManualTarget {
  file_id: string; sheet_id: string; sheet_name: string;
  identity_header_row: number; first_data_row: number; metals_start_column: number; preview_version: string;
}
export interface ManualCandidate {
  candidate_digest: string; target_context: ManualTarget | null; issues: Array<{code: string; field_id?: string}>;
}
const obj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === 'string' && v.length > 0 && v.length <= 255;
const sheets = ['示例DEMO-A-500', '示例DEMO-A-350', '示例DEMO-B-500', '示例DEMO-B-450'];
const flags = (v: Record<string, unknown>) => v.review_confirmed === false && v.execution_eligible === false && v.quality_release === false;

// Mirror the reviewed four-sheet catalog. A mismatch requires an explicit code update.
const common: CatalogColumn[] = [
  ['G','D00','um'], ['H','D10','um'], ['I','D50','um'], ['J','D90','um'], ['K','D100','um'],
  ['L','振实密度','g/cm³'], ['M','比表面积','m²/g'], ['O','磁性物','ppm'], ['P','固定碳','%'],
  ['Q','灰分','%'], ['R','水分','%'], ['S','电量','mAh/g'], ['T','首效','%'],
].map(([column,title,unit]) => ({column,title,unit}));
const metals = ['Fe','Cr','Ni','Cu','Zn','Al','S','Na','Ca','Si','Ti','Zr'];
const screens = ['筛上物Cu','筛上物Zn','筛上物Fe','筛上物Cr'];
const letter = (i: number) => i < 26 ? String.fromCharCode(65+i) : 'A'+String.fromCharCode(65+i-26);
export function expectedManualColumns(sheet: string): CatalogColumn[] {
  if (!sheets.includes(sheet)) return [];
  const tg = sheet.includes('DEMO-A');
  return [...common.map(col => ({...col})), ...(tg ? [{column:'U',title:'石墨化度',unit:'%'}] : []),
    ...[...metals,...screens].map((title,i) => ({column:letter((tg ? 21 : 20)+i),title,unit:i<12?'ppm':'ppb'})),
    ...(tg ? [{column:'AP',title:'筛上物重量',unit:'ppm'}] : [])];
}
export function parseManualCatalog(raw: unknown, draft: ManualScanDraft): ManualCatalog | null {
  if (!obj(raw) || raw.draft_id !== draft.draft_id || !Number.isSafeInteger(raw.draft_revision)
    || (raw.draft_revision as number) < 0 || (raw.draft_revision as number) > 300 || !flags(raw)
    || !Array.isArray(raw.models) || raw.models.length > 1000 || !Array.isArray(raw.sheets)
    || raw.sheets.length !== sheets.length) return null;
  const ids = new Set<string>();
  for (const model of raw.models) {
    if (!obj(model) || !text(model.model_id) || ids.has(model.model_id) || !text(model.model_code)
      || !text(model.name) || !text(model.effective_from) || (model.effective_to !== null && !text(model.effective_to))) return null;
    ids.add(model.model_id);
  }
  const names = new Set<string>();
  for (const sheet of raw.sheets) {
    if (!obj(sheet) || typeof sheet.sheet_name !== 'string' || !sheets.includes(sheet.sheet_name)
      || names.has(sheet.sheet_name) || !Array.isArray(sheet.columns) || sheet.columns.length > 100) return null;
    names.add(sheet.sheet_name);
    const expected = expectedManualColumns(sheet.sheet_name);
    if (sheet.columns.length !== expected.length) return null;
    const columns = new Set<string>();
    for (const col of sheet.columns) {
      if (!obj(col) || typeof col.column !== 'string' || !/^[A-Z]{1,3}$/.test(col.column)
        || columns.has(col.column) || !text(col.title) || (col.unit !== null && !text(col.unit))) return null;
      const known = expected.find(c => c.column === col.column);
      if (!known || col.title !== known.title || col.unit !== known.unit) return null;
      columns.add(col.column);
    }
  }
  return raw as unknown as ManualCatalog;
}
// Decimal compatibility is deliberately conservative; malformed or extreme inputs require review.
function plausibleMeasurement(value: string): boolean {
  if (!value || value.length > 128) return false;
  const match = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/.exec(value.trim().replaceAll('_',''));
  if (!match) return false;
  const integer = match[2] ?? '';
  const fraction = match[3] ?? match[4] ?? '';
  const digits = (integer + fraction).replace(/^0+/, '') || '0';
  const exponent = Number(match[5] ?? '0');
  const adjusted = exponent - fraction.length + digits.length - 1;
  return Number.isSafeInteger(exponent) && digits.length <= 32 && Math.abs(adjusted) <= 32;
}
export function parseManualCandidate(raw: unknown, draft: ManualScanDraft, list: ManualFieldList, input: CandidateInput, expectedOwner: string, catalog: ManualCatalog): ManualCandidate | null {
  if (!obj(raw) || raw.candidate_version !== 'manual-review-candidate-v1' || raw.draft_id !== draft.draft_id
    || raw.owner_user_id !== expectedOwner || !expectedOwner || raw.draft_revision !== list.revision || raw.draft_revision !== input.expected_revision
    || raw.image_sha256 !== draft.source_sha256 || !flags(raw) || !obj(raw.image_size)
    || raw.image_size.width !== draft.width || raw.image_size.height !== draft.height
    || typeof raw.candidate_digest !== 'string' || !/^[0-9a-f]{64}$/.test(raw.candidate_digest)
    || !obj(raw.identity) || !obj(raw.field_columns) || !Array.isArray(raw.fields) || !Array.isArray(raw.issues)
    || raw.fields.length !== list.fields.length || raw.issues.length > 500) return null;
  if (!parseManualCatalog(catalog, draft) || catalog.draft_revision !== list.revision) return null;
  if (Object.keys(input.field_columns).some(id => !list.fields.some(f => f.field_id === id))) return null;
  const identity = raw.identity;
  for (const k of ['model_id','target_sheet','detection_date','production_date','batch_no','package_no','single_package_confirmed'] as const)
    if (identity[k] !== input[k]) return null;
  const selectedSheet = catalog.sheets.find(s => s.sheet_name === input.target_sheet);
  const selectedModel = catalog.models.find(m => m.model_id === input.model_id);
  if (input.target_sheet !== null && !selectedSheet) return null;
  if (input.model_id !== null && !selectedModel) return null;
  if (input.model_id === null) { if (raw.model_context !== null) return null; }
  else if (!obj(raw.model_context) || raw.model_context.model_id !== input.model_id
    || raw.model_context.code !== selectedModel?.model_code || raw.model_context.status !== 'enabled'
    || raw.model_context.effective_from !== selectedModel?.effective_from
    || raw.model_context.effective_to !== selectedModel?.effective_to) return null;
  if (new Set(Object.values(input.field_columns)).size !== Object.keys(input.field_columns).length) return null;
  if (Object.values(input.field_columns).some(col => !selectedSheet?.columns.some(c => c.column === col))) return null;
  const mapping = raw.field_columns;
  if (Object.keys(mapping).sort().join(',') !== Object.keys(input.field_columns).sort().join(',')) return null;
  for (const [k,v] of Object.entries(input.field_columns)) if (mapping[k] !== v) return null;
  const indexed = new Map(list.fields.map(field => [field.field_id, field]));
  for (const field of raw.fields) {
    if (!obj(field) || typeof field.field_id !== 'string') return null;
    const prior = indexed.get(field.field_id);
    if (!prior || field.source !== 'manual' || field.name !== prior.name || field.value !== prior.value || field.unit !== prior.unit
      || !obj(field.bbox) || field.bbox.x !== prior.bbox.x || field.bbox.y !== prior.bbox.y
      || field.bbox.width !== prior.bbox.width || field.bbox.height !== prior.bbox.height) return null;
    indexed.delete(field.field_id);
  }
  if (!Array.isArray(raw.column_context) || raw.column_context.length !== Object.keys(input.field_columns).length) return null;
  const mapped = new Set<string>();
  for (const context of raw.column_context) {
    if (!obj(context) || typeof context.field_id !== 'string' || mapped.has(context.field_id)) return null;
    const col = selectedSheet?.columns.find(c => c.column === input.field_columns[context.field_id as string]);
    if (!col || context.column !== col.column || context.title !== col.title || context.unit !== col.unit) return null;
    mapped.add(context.field_id);
  }
  const targetIds: Record<string,string> = {'示例DEMO-A-500':'46','示例DEMO-A-350':'102','示例DEMO-B-500':'47','示例DEMO-B-450':'101'};
  if (input.target_sheet === null) { if (raw.target_context !== null) return null; }
  else if (!obj(raw.target_context) || raw.target_context.file_id !== 'DEMO_FILE_ID_001'
    || raw.target_context.sheet_name !== input.target_sheet || raw.target_context.sheet_id !== targetIds[input.target_sheet]
    || raw.target_context.preview_version !== 'legacy-four-sheet-preview-v1'
    || raw.target_context.identity_header_row !== (input.target_sheet.includes('DEMO-A') ? 18 : 19)
    || raw.target_context.first_data_row !== (input.target_sheet.includes('DEMO-A') ? 19 : 20)
    || raw.target_context.metals_start_column !== (input.target_sheet.includes('DEMO-A') ? 21 : 20)) return null;
  const hasIssue = (code: string, field?: string) => (raw.issues as unknown[]).some(i => obj(i) && i.code === code && (field === undefined || i.field_id === field));
  if (!hasIssue('STANDARD_SELECTION_UNVERIFIED') || (!input.target_sheet && !hasIssue('TARGET_SHEET_REQUIRED'))
    || (!input.detection_date && !hasIssue('DETECTION_DATE_REQUIRED')) || (!input.production_date && !hasIssue('PRODUCTION_DATE_REQUIRED'))
    || (!input.batch_no && !hasIssue('BATCH_NO_REQUIRED')) || (!input.package_no && !hasIssue('PACKAGE_NO_REQUIRED'))
    || (!input.single_package_confirmed && !hasIssue('SINGLE_PACKAGE_CONFIRMATION_REQUIRED'))
    || ((!selectedModel || !input.target_sheet || !input.detection_date
      || selectedModel.model_code.replace(/^示例/,'') !== input.target_sheet.replace(/^示例/,'')
      || selectedModel.effective_from > input.detection_date
      || (selectedModel.effective_to !== null && selectedModel.effective_to <= input.detection_date))
      && !hasIssue('MODEL_IDENTITY_UNAVAILABLE')) || (!list.fields.length && !hasIssue('MANUAL_FIELDS_REQUIRED'))) return null;
  for (const field of list.fields) {
    const col = selectedSheet?.columns.find(c => c.column === input.field_columns[field.field_id]);
    if (!col) { if (!hasIssue('FIELD_MAPPING_REQUIRED',field.field_id)) return null; continue; }
    if (field.value === null && !hasIssue('MISSING_RESULT_REQUIRES_REVIEW',field.field_id)) return null;
    if (field.value !== null && !plausibleMeasurement(field.value)
      && !hasIssue('MEASUREMENT_REVIEW_REQUIRED',field.field_id)) return null;
    if (field.unit !== col.unit && !hasIssue('UNIT_CONFIRMATION_REQUIRED',field.field_id)) return null;
  }
  for (const issue of raw.issues) if (!obj(issue) || typeof issue.code !== 'string'
    || !/^[A-Z_]{1,80}$/.test(issue.code) || (issue.field_id !== undefined && !list.fields.some(f => f.field_id === issue.field_id))) return null;
  return raw as unknown as ManualCandidate;
}
