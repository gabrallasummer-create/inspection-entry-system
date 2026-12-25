import { useState } from 'react';
import type { FormEvent } from 'react';
import { Alert, Button, Card, Input } from 'antd';
import { ApiError, errorText, getAuditLogs } from './api';
import { auditEventLabels, auditFilters, auditPageControls } from './auditLogs';
import type { AuditLogFilters, AuditLogPage } from './types';

export default function AuditLogsPanel() {
  const [loaded, setLoaded] = useState<{ filters: AuditLogFilters; result: AuditLogPage } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  async function load(filters: AuditLogFilters) {
    setLoading(true);
    setError('');
    try {
      const result = await getAuditLogs(filters);
      setLoaded({ filters, result });
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 403) {
        setLoaded(null);
        setError('审计查询未获授权。请重新检查登录状态。');
      } else {
        setError(errorText(reason));
      }
    } finally {
      setLoading(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (loading) return;
    try {
      void load(auditFilters(new FormData(event.currentTarget)));
    } catch (reason) {
      setError(errorText(reason));
    }
  }

  const controls = loaded && auditPageControls(loaded.result);
  return <Card className="audit-panel" title="审计日志" aria-label="审计日志查询">
    <p>admin 查看本企业全局审计，其余角色查看本人审计。</p>
    <form className="audit-filters" onSubmit={submit} aria-label="筛选审计日志">
      <label>事件类型
        <select name="event_type" defaultValue="">
          <option value="">全部事件</option>
          {Object.entries(auditEventLabels).map(([value, label]) =>
            <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      <label>资源 ID<Input name="resource_id" maxLength={256} /></label>
      <label>UTC 开始时间（含）<Input type="datetime-local" name="from_time" /></label>
      <label>UTC 结束时间（不含）<Input type="datetime-local" name="to_time" /></label>
      <Button type="primary" htmlType="submit" loading={loading} disabled={loading}>查询审计日志</Button>
    </form>
    {error && <Alert className="panel-alert" type="error" showIcon message={error} />}
    <div aria-busy={loading}>
      {loaded && <>
        {loaded.result.items.length === 0 ? <p role="status">本页没有符合条件的审计记录。</p> :
          <ul className="audit-entries">{loaded.result.items.map(entry => (
            <li key={entry.id}>
              <strong>{auditEventLabels[entry.event_type] ?? entry.event_type}</strong>
              <p><time dateTime={entry.created_at}>{entry.created_at}</time> · 操作人 {entry.actor}</p>
              <p>资源 {entry.resource_type} / <code>{entry.resource_id}</code></p>
              <details>
                <summary>查看审计详情</summary>
                <p>追踪编号 <code>{entry.trace_id}</code></p>
                <p>变更前</p><pre>{JSON.stringify(entry.before, null, 2)}</pre>
                <p>变更后</p><pre>{JSON.stringify(entry.after, null, 2)}</pre>
              </details>
            </li>
          ))}</ul>}
        <nav className="audit-pagination" aria-label="审计日志分页">
          <Button disabled={loading || !controls?.previous}
            onClick={() => void load({ ...loaded.filters, page: loaded.result.page - 1 })}>上一页</Button>
          <span role="status">第 {loaded.result.page} 页</span>
          <Button disabled={loading || !controls?.next}
            onClick={() => void load({ ...loaded.filters, page: loaded.result.page + 1 })}>下一页</Button>
        </nav>
      </>}
    </div>
  </Card>;
}
