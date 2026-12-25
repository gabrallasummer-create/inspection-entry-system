import { Button, Card, Table, Tag } from 'antd';
import type { TableColumnsType } from 'antd';
import { confidenceTone } from './evidenceTransform';
import type { FieldView } from './types';

interface FieldTableProps {
  fields: FieldView[];
  pageNo: number | null;
  selectedFieldId: string | null;
  onSelectField: (id: string) => void;
}

function reviewReasons(field: FieldView): string[] {
  const reasons = [...field.review_reasons];
  if (field.needs_review && reasons.length === 0) reasons.push('按校验规则需要人工复核');
  const tone = confidenceTone(field.confidence);
  if (tone === 'medium' || tone === 'low') reasons.push('置信度偏低');
  const model = field.model;
  if (model) {
    if (model.state === null || model.state === 'unbound' || model.state === 'unknown') {
      reasons.push('型号未绑定（未知型号）');
    }
    if (model.template_applied === false) reasons.push('缺少可用模板');
  }
  return Array.from(new Set(reasons));
}

export default function FieldTable({ fields, pageNo, selectedFieldId, onSelectField }: FieldTableProps) {
  const columns: TableColumnsType<FieldView> = [
    {
      title: '字段名', dataIndex: 'field_name', key: 'field_name', width: 150,
      render: (value: string | null, row: FieldView) => (
        <Button className="field-select-button" size="small" type="link"
          aria-pressed={row.field_id === selectedFieldId}
          onClick={(event) => { event.stopPropagation(); onSelectField(row.field_id); }}>
          {value ?? '（未识别）'}
        </Button>
      ),
    },
    {
      title: '原始文本', dataIndex: 'raw_text', key: 'raw_text', width: 140,
      render: (value: string | null) => <code className="cell-text">{value ?? '—'}</code>,
    },
    {
      title: '归一化值（文本）', dataIndex: 'normalized_value', key: 'normalized_value', width: 150,
      render: (value: string | null) => <code className="cell-text">{value ?? '—'}</code>,
    },
    { title: '单位', dataIndex: 'unit', key: 'unit', width: 80, render: (v: string | null) => v ?? '—' },
    {
      title: '限定符', dataIndex: 'value_qualifier', key: 'value_qualifier', width: 80,
      render: (v: string | null) => v ?? '—',
    },
    {
      title: '不确定度', dataIndex: 'value_uncertainty', key: 'value_uncertainty', width: 110,
      render: (value: string | null, row: FieldView) => (
        <span>
          <code className="cell-text">{value ?? '—'}</code>
          {row.uncertainty_invalid ? <Tag bordered={false} color="red">无效</Tag> : null}
        </span>
      ),
    },
    {
      title: '置信度', dataIndex: 'confidence', key: 'confidence', width: 100,
      render: (value: number | null) => confidenceTone(value) === 'unknown' ? '待核查' : value,
    },
    {
      title: '复核状态', key: 'review', width: 260,
      render: (_value: unknown, row: FieldView) => {
        const reasons = reviewReasons(row);
        if (reasons.length === 0) return <span className="muted">无需复核提示</span>;
        return (
          <div className="review-cell">
            <Tag bordered={false} color="orange">待复核</Tag>
            <span className="review-reasons">{reasons.join('；')}</span>
          </div>
        );
      },
    },
    {
      title: '定位', key: 'locatable', width: 120,
      render: (_value: unknown, row: FieldView) => (row.locatable && row.bbox
        ? <span className="muted">可定位（ORIG）</span>
        : <span className="muted">不可定位（无有效坐标）</span>),
    },
  ];

  return (
    <Card
      className="field-panel"
      title={<span className="panel-title">字段只读表 <Tag bordered={false} color="orange">模拟识别 / 合成演示</Tag></span>}
      extra={pageNo === null ? null : <span className="muted">第 {pageNo} 页</span>}
    >
      <p className="panel-hint">本表为只读展示，不提供确认、修改或写回入口；数值按文本原样渲染（如 &lt;0.05 不会显示为 0.05）。</p>
      <Table<FieldView>
        rowKey="field_id"
        size="small"
        columns={columns}
        dataSource={fields}
        rowClassName={(row) => row.field_id === selectedFieldId ? 'field-row-selected' : ''}
        onRow={(row) => ({ onClick: () => onSelectField(row.field_id) })}
        pagination={false}
        scroll={{ x: 1100 }}
        locale={{ emptyText: '该页没有字段记录。' }}
      />
    </Card>
  );
}
