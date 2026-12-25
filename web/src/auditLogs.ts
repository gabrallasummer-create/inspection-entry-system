import type { AuditEventType, AuditLogFilters, AuditLogPage } from './types';

export const auditEventLabels: Record<AuditEventType, string> = {
  login: '登录与退出',
  model_confirm: '型号确认',
  field_edit: '字段修改',
  judgment_recalc: '判定重算',
  wps_writeback: 'WPS 写回',
  alert_push: '告警推送',
};

export const auditPageSize = 50;

function utcIso(value: string): string | undefined {
  if (!value) return undefined;
  // datetime-local supplies a wall-clock time. Interpret the entered digits as UTC.
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(value) || value.startsWith('0000')) {
    throw new Error('请输入有效的 UTC 日期和时间。');
  }
  const date = new Date(`${value}:00.000Z`);
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 16) !== value) {
    throw new Error('请输入有效的 UTC 日期和时间。');
  }
  return date.toISOString();
}

export function auditFilters(form: FormData): AuditLogFilters {
  const event = String(form.get('event_type') ?? '');
  const resource = String(form.get('resource_id') ?? '').trim();
  const from = utcIso(String(form.get('from_time') ?? ''));
  const to = utcIso(String(form.get('to_time') ?? ''));
  if (from && to && from >= to) throw new Error('UTC 结束时间须晚于开始时间。');
  if (event && !Object.hasOwn(auditEventLabels, event)) throw new Error('请选择有效的事件类型。');
  return {
    event_type: event ? event as AuditEventType : undefined,
    resource_id: resource || undefined,
    from_time: from,
    to_time: to,
    page: 1,
    page_size: auditPageSize,
  };
}

export function auditSearchParams(filters: AuditLogFilters): URLSearchParams {
  const { event_type, resource_id, from_time, to_time, page, page_size } = filters;
  const params = new URLSearchParams({ page: String(page), page_size: String(page_size) });
  if (event_type) params.set('event_type', event_type);
  if (resource_id) params.set('resource_id', resource_id);
  if (from_time) params.set('from_time', from_time);
  if (to_time) params.set('to_time', to_time);
  return params;
}

export function auditPageControls(result: AuditLogPage) {
  // A full page may be followed by an empty page because the API returns no total.
  return {
    previous: result.page > 1,
    next: result.page < 1_000_000 && result.items.length === result.page_size,
  };
}
