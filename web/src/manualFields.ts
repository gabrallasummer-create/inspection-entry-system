export interface ManualBox { x: number; y: number; width: number; height: number }
export interface ManualField { field_id: string; name: string; value: string | null; unit: string | null; bbox: ManualBox; source: 'manual' }
export interface ManualFieldList { revision: number; fields: ManualField[] }
export interface ManualFieldInput { name: string; value: string | null; unit: string | null; bbox: ManualBox }
export interface ManualFieldReceipt { field_id: string; revision: number; current_revision: number; replayed: boolean; execution_eligible: false }

const idPattern = /^[0-9a-f]{32}$/;
const object = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const rev = (v: unknown): v is number => Number.isSafeInteger(v) && (v as number) >= 0 && (v as number) <= 300;
export function validBox(raw: unknown, width: number, height: number): raw is ManualBox {
  if (!object(raw) || Object.keys(raw).sort().join(',') !== 'height,width,x,y') return false;
  const {x, y, width: w, height: h} = raw;
  if ([x,y,w,h].some(n => typeof n !== 'number' || !Number.isFinite(n))) return false;
  return (x as number) >= 0 && (y as number) >= 0 && (w as number) > 0 && (h as number) > 0
    && (x as number) + (w as number) <= width && (y as number) + (h as number) <= height;
}
export function parseManualFields(raw: unknown, width: number, height: number): ManualFieldList | null {
  if (!object(raw) || !rev(raw.revision) || !Array.isArray(raw.fields) || raw.fields.length > 100) return null;
  const ids = new Set<string>();
  for (const field of raw.fields) {
    if (!object(field) || typeof field.field_id !== 'string' || !idPattern.test(field.field_id)
      || ids.has(field.field_id) || field.source !== 'manual'
      || typeof field.name !== 'string' || !field.name.trim() || field.name.length > 128
      || (field.value !== null && (typeof field.value !== 'string' || !field.value.trim() || field.value.length > 512))
      || (field.unit !== null && (typeof field.unit !== 'string' || !field.unit.trim() || field.unit.length > 32))
      || !validBox(field.bbox, width, height)) return null;
    ids.add(field.field_id);
  }
  return raw as unknown as ManualFieldList;
}
export function parseManualFieldReceipt(raw: unknown, expectedRevision: number, fieldId: string | null): ManualFieldReceipt | null {
  if (!object(raw) || typeof raw.field_id !== 'string' || !idPattern.test(raw.field_id)
    || (fieldId !== null && raw.field_id !== fieldId) || raw.revision !== expectedRevision + 1
    || !rev(raw.current_revision) || raw.current_revision < raw.revision
    || typeof raw.replayed !== 'boolean' || (!raw.replayed && raw.current_revision !== raw.revision)
    || raw.execution_eligible !== false) return null;
  return raw as unknown as ManualFieldReceipt;
}
export function boxFromPoints(x1: number, y1: number, x2: number, y2: number, w: number, h: number): ManualBox | null {
  if (![x1,y1,x2,y2,w,h].every(Number.isFinite) || w <= 0 || h <= 0) return null;
  const left = Math.max(0, Math.min(w, Math.min(x1,x2))), top = Math.max(0, Math.min(h, Math.min(y1,y2)));
  const right = Math.max(0, Math.min(w, Math.max(x1,x2))), bottom = Math.max(0, Math.min(h, Math.max(y1,y2)));
  const box = {x: left, y: top, width: right-left, height: bottom-top};
  return validBox(box, w, h) ? box : null;
}

/** A read is a point-in-time snapshot; an unconfirmed earlier write may still commit. */
export function manualReloadNotice(hadPending: boolean): string {
  return hadPending
    ? '已重新读取当前状态。先前保存结果仍未知，可能稍后完成；重新读取后本页面不再提供原请求重试。后续保存可能遇到版本冲突，请仔细核对。'
    : '已重新读取，请核对字段后再修改。';
}

/** Track uncertain operations independently of the currently editable form. */
export function addUnresolved(keys: readonly string[], key: string): string[] {
  return keys.includes(key) ? [...keys] : [...keys, key];
}

export function resolveUnresolved(keys: readonly string[], key: string): string[] {
  return keys.filter(existing => existing !== key);
}
