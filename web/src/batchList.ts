import type { BatchListItem, BatchListResponse } from './types';

export function parseBatchList(value: unknown): BatchListResponse | null {
  if (typeof value !== 'object' || value === null || !('items' in value) || !Array.isArray(value.items)) return null;
  const items: BatchListItem[] = [];
  for (const item of value.items) {
    if (typeof item !== 'object' || item === null || !('batch_id' in item) || typeof item.batch_id !== 'string'
      || !item.batch_id || !('status' in item) || typeof item.status !== 'string'
      || !('status_label' in item) || typeof item.status_label !== 'string'
      || !('detection_date' in item) || !(item.detection_date === null || typeof item.detection_date === 'string')
      || !('page_count' in item) || typeof item.page_count !== 'number' || !Number.isSafeInteger(item.page_count)
      || item.page_count < 0 || !('created_at' in item) || typeof item.created_at !== 'string'
      || !('created_by' in item) || typeof item.created_by !== 'string') return null;
    items.push(item as BatchListItem);
  }
  return { items };
}
