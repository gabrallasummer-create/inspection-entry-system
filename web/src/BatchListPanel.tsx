import { useEffect, useState } from 'react';
import { Alert, Button, Card, Table } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { errorText, listBatches } from './api';
import type { BatchListItem } from './types';

export default function BatchListPanel({ openBatch }: { openBatch: (batchId: string) => void }) {
  const [items, setItems] = useState<BatchListItem[]>([]);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  async function refresh() {
    setLoading(true); setError('');
    try { setItems((await listBatches()).items); } catch (reason) { setError(errorText(reason)); }
    finally { setLoading(false); }
  }
  useEffect(() => { const timer = window.setTimeout(() => { void refresh(); }, 0); return () => window.clearTimeout(timer); }, []);
  const columns: ColumnsType<BatchListItem> = [
    { title: '批次号', dataIndex: 'batch_id', render: value => <code>{value}</code> },
    { title: '状态', dataIndex: 'status_label' }, { title: '检测日期', dataIndex: 'detection_date', render: value => value ?? '—' },
    { title: '页数', dataIndex: 'page_count' }, { title: '创建时间', dataIndex: 'created_at' },
    { title: '操作', render: (_, item) => <Button onClick={() => openBatch(item.batch_id)}>打开批次</Button> },
  ];
  return <Card title="最近批次" aria-label="最近批次工作台">
    <Button onClick={() => void refresh()} loading={loading}>刷新批次列表</Button>
    {error && <Alert type="error" message="批次列表读取失败" description={error} />}
    {!loading && !error && items.length === 0 && <p role="status">当前权限范围内没有可显示的批次。</p>}
    <Table rowKey="batch_id" columns={columns} dataSource={items} loading={loading} pagination={false} />
  </Card>;
}
