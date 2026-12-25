import type { StandardDraft } from './types';

export interface StandardLimits {
  lower: string;
  upper: string;
  lower_closed: boolean;
  upper_closed: boolean;
  itemName?: string;
}

export interface StandardMetric {
  id: number;
  field: string;
  unit: string;
  internalUnit: string | null;
  semantic: string;
  customer: StandardLimits;
  internal: StandardLimits;
}

interface DraftItem extends StandardLimits {
  field: string;
  unit: string;
  semantic: string;
  kind: 'customer' | 'internal';
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validDate(value: unknown): value is string | null {
  if (value === null) return true;
  if (typeof value !== 'string' || value.startsWith('0000-') || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(value);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value;
}

function text(value: unknown, limit: number): value is string {
  return typeof value === 'string' && value.length <= limit && value.trim().length > 0;
}

function item(raw: unknown): DraftItem | null {
  if (!isRecord(raw)) return null;
  const {field_code, unit, semantic, standard_kind, item_name, lower, upper, lower_closed, upper_closed} = raw;
  if (!text(field_code, 64) || !text(unit, 32) || !text(item_name, 128)
    || (semantic !== 'measurement' && semantic !== 'specific_surface_area' && semantic !== 'moisture')
    || (standard_kind !== 'customer' && standard_kind !== 'internal')
    || (lower !== null && !text(lower, 128)) || (upper !== null && !text(upper, 128))
    || typeof lower_closed !== 'boolean' || typeof upper_closed !== 'boolean') return null;
  return {
    field: field_code, unit, semantic, kind: standard_kind, itemName: item_name,
    lower: lower ?? '', upper: upper ?? '', lower_closed, upper_closed,
  };
}

function limits(item: DraftItem): StandardLimits {
  return {
    itemName: item.itemName, lower: item.lower, upper: item.upper,
    lower_closed: item.lower_closed, upper_closed: item.upper_closed,
  };
}

export function prefillStandardDraft(draft: StandardDraft): StandardMetric[] | null {
  if (draft.status !== 'draft' || !text(draft.model_id, 64) || !text(draft.version_name, 64)
    || !validDate(draft.effective_from) || !validDate(draft.effective_to)
    || (draft.effective_to !== null
      && (draft.effective_from === null || draft.effective_to <= draft.effective_from))
    || !Array.isArray(draft.items) || !draft.items.length || draft.items.length > 100) return null;
  const groups = new Map<string, Partial<Record<DraftItem['kind'], DraftItem>>>();
  for (const raw of draft.items) {
    const parsed = item(raw);
    if (!parsed) return null;
    const group = groups.get(parsed.field) ?? {};
    if (group[parsed.kind]) return null;
    group[parsed.kind] = parsed;
    groups.set(parsed.field, group);
  }
  const metrics: StandardMetric[] = [];
  for (const {customer, internal} of groups.values()) {
    if (!customer || !internal || customer.semantic !== internal.semantic) return null;
    metrics.push({
      id: metrics.length, field: customer.field, semantic: customer.semantic,
      unit: customer.unit, internalUnit: customer.unit === internal.unit ? null : internal.unit,
      customer: limits(customer), internal: limits(internal),
    });
  }
  return metrics;
}

export function standardItems(metrics: readonly StandardMetric[]) {
  return metrics.flatMap(metric => (['customer', 'internal'] as const).map(kind => ({
    field_code: metric.field,
    item_name: metric[kind].itemName ?? metric.field,
    standard_kind: kind,
    semantic: metric.semantic,
    unit: kind === 'internal' ? metric.internalUnit || metric.unit : metric.unit,
    lower: metric[kind].lower || null,
    upper: metric[kind].upper || null,
    lower_closed: metric[kind].lower_closed,
    upper_closed: metric[kind].upper_closed,
  })));
}
