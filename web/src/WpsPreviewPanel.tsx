import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Card, Select, Table, Tag } from 'antd';
import { confirmWpsPlan, errorText, getCurrentWpsPlan, previewReviewWps } from './api';
import type { WpsPreview, WpsPreviewCell, WpsPreviewColumn, WpsPlanReceipt } from './api';
import type { ReviewField, ReviewView } from './types';

const ISSUE_TEXT: Record<string, string> = {
  PRODUCTION_DATE_REQUIRED: '请单独填写实际生产日期，保存身份后重新确认数据。',
  IDENTITY_REQUIRED: '请补齐批号与包号，保存身份后重新确认数据。',
  DETECTION_DATE_REQUIRED: '请明确实际检测日期，保存后重新确认数据。',
  FIELD_MAPPING_REQUIRED: '请选择这项检测结果在正式工作表中的目标列。',
  MEASUREMENT_REVIEW_REQUIRED: '该结果仍需校对，或包含限定符、不确定度，当前不能作为普通数值写回。',
  UNIT_CONFIRMATION_REQUIRED: '当前单位与目标列不同，请先核实测量单位；系统不会自动换算。',
  INVALID_MEASUREMENT: '当前数值无法用于写回，请回到原图校对。',
};

const BLOCKER_TEXT: Record<string, string> = {
  LIVE_LAYOUT_AND_FORMULAS_RECHECK_REQUIRED: '正式发送前仍需核对工作表当前列位和公式。',
  IDENTITY_AND_DATE_ROUNDTRIP_REQUIRED: '编号与日期在 WPS 中原样保存的验证尚未完成。',
  DUPLICATE_CHECK_AND_WRITE_READBACK_REQUIRED: '正式表的查重、写入及回读流程尚未接通。',
};

export default function WpsPreviewPanel({ view, disabled }: { view: ReviewView; disabled: boolean }) {
  const [columns, setColumns] = useState<WpsPreviewColumn[]>([]);
  const [bindings, setBindings] = useState<Record<string, string>>({});
  const [plan, setPlan] = useState<WpsPreview | null>(null);
  const [saved, setSaved] = useState<WpsPlanReceipt | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const generation = useRef(0);
  // The parent keys this component by batch and review digest. Never show a late
  // response after another version, batch or login session replaces this panel.
  useEffect(() => () => { generation.current += 1; }, []);

  async function preview() {
    if (disabled || pending || !view.data_confirmed) return;
    const current = ++generation.current;
    setPending(true); setError(null); setPlan(null); setSaved(undefined);
    try {
      const latest = await getCurrentWpsPlan(view);
      const choices = columns.length === 0 && latest?.plan ? latest.plan.field_columns : bindings;
      const result = await previewReviewWps(view, choices);
      if (generation.current === current) {
        setColumns(result.available_columns); setPlan(result); setSaved(latest); setBindings(choices);
      }
    } catch (err) {
      if (generation.current === current) setError(errorText(err));
    } finally {
      if (generation.current === current) setPending(false);
    }
  }

  async function save() {
    if (disabled || pending || !plan?.mapping_complete || saved === undefined) return;
    const current = ++generation.current;
    setPending(true); setError(null);
    try {
      const receipt = await confirmWpsPlan(view, plan, saved?.plan_id ?? null);
      if (generation.current === current) setSaved(receipt);
    } catch (err) {
      if (generation.current === current) { setError(errorText(err)); setPlan(null); setSaved(undefined); }
    } finally {
      if (generation.current === current) setPending(false);
    }
  }

  const fieldLabel = (id: string) => view.fields.find(f => f.field_id === id)?.field_name || '未识别字段';
  return <Card size="small" title={<>正式表写回预览 <Tag>尚未发送</Tag></>}>
    <p>目标：{view.identity.target_sheet || '请先确认目标工作表'}。生产日期、包号、批号分别对应 A、C、D 列。
      检测日期用于选取标准，不代填生产日期。</p>
    {!view.data_confirmed && <Alert type="info" showIcon message="先完成身份与数据校对确认，再选择正式表的检测列。" />}
    <Button disabled={disabled || pending || !view.data_confirmed} loading={pending}
      onClick={() => { void preview(); }}>
      {columns.length ? '生成正式表写回预览' : '载入正式表列并检查记录'}
    </Button>
    {error && <Alert type="error" showIcon message={error} />}
    {columns.length > 0 && <>
      <p>请逐项选择目标列。没有提供的结果保持空白；同一列只能选一次。修改数据或目标列后须重新生成预览。</p>
      <Table<ReviewField> rowKey="field_id" dataSource={view.fields} pagination={false} size="small"
        scroll={{ x: true }} columns={[
          { title: '检测项目', dataIndex: 'field_name', render: value => value || '未识别字段' },
          { title: '当前值', render: (_, field) => field.normalized_value === null ? '未提供有效数值'
            : `${field.qualifier === 'none' ? '' : field.qualifier}${field.normalized_value}${field.uncertainty === null ? '' : `±${field.uncertainty}`}` },
          { title: '当前单位', dataIndex: 'unit' },
          { title: '正式表目标列', render: (_, field) => <Select
            aria-label={`${fieldLabel(field.field_id)}的正式表目标列`} style={{ minWidth: 260 }}
            value={bindings[field.field_id]} placeholder="请明确选择" allowClear
            disabled={disabled || pending} options={columns.map(c => ({
              value: c.column, label: `${c.column} · ${c.title}（${c.unit}）`,
              disabled: Object.entries(bindings).some(([id, value]) => id !== field.field_id && value === c.column),
            }))} onChange={(value: string | undefined) => {
              const next = { ...bindings };
              if (value) next[field.field_id] = value; else delete next[field.field_id];
              setBindings(next); setPlan(null); setError(null);
            }} /> },
        ]} />
    </>}
    {saved?.status === 'stale_review' && !disabled && <Alert type="warning" showIcon
      message="已保存的列选择属于旧版记录，请按当前数据重新选择并确认。" />}
    {plan && !disabled && <>
      <Alert type={plan.mapping_complete ? 'info' : 'warning'} showIcon
        message={plan.mapping_complete ? '本次列选择与数据已生成预览，尚未写入 WPS' : '预览存在待处理项'}
        description="预览不代表写入成功，也不代表质量合格或放行。" />
      {plan.issues.length > 0 && <ul>{plan.issues.map((issue, index) => <li key={index}>
        {issue.field_id ? `${fieldLabel(issue.field_id)}：` : ''}
        {ISSUE_TEXT[issue.code] || '该项需要进一步核对。'}
        {issue.expected_unit ? `目标单位：${issue.expected_unit}。` : ''}
      </li>)}</ul>}
      <Table<WpsPreviewCell> rowKey="column" dataSource={plan.cells} pagination={false} size="small"
        columns={[
          { title: '目标列', dataIndex: 'column' },
          { title: '内容', dataIndex: 'title' },
          { title: '拟写入值', dataIndex: 'value' },
          { title: '单位', dataIndex: 'unit' },
          { title: '来源', render: (_, cell) => cell.kind === 'derived' ? '实测比表 − 0.5（公式仍需核验）'
            : cell.source_field_id ? fieldLabel(cell.source_field_id) : '操作员确认的身份信息' },
        ]} />
      {plan.omitted_field_ids.length > 0 && <p>保持空白：{plan.omitted_field_ids.map(fieldLabel).join('、')}。</p>}
      <Button disabled={disabled || pending || !plan.mapping_complete || saved === undefined
          || (saved?.status === 'current' && saved.plan_digest === plan.plan_digest)}
        onClick={() => { void save(); }}>
        确认本次列选择并留审计
      </Button>
      {saved?.status === 'current' && saved.plan_digest === plan.plan_digest && <Alert type="info" showIcon
        message="本次列选择已保存，尚未写入 WPS"
        description={`确认人：${saved.actor}。修改记录或重新选择列后需要再次确认。`} />}
      <ul>{plan.execution_blockers.map(code => <li key={code}>{BLOCKER_TEXT[code] || '正式接入仍有待验证事项。'}</li>)}</ul>
    </>}
  </Card>;
}
