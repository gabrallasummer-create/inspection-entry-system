import { useEffect, useState } from 'react';
import { Alert, Button, Checkbox, Input, Select, Space, Tag } from 'antd';
import { errorText, getReviewStandards, getReviewStandardCatalog } from './api';
import type { ReviewModel, ReviewView, StandardDraft, PublishedStandard } from './types';
import { prefillStandardDraft, standardItems } from './standardDraftCopy';
import type { StandardLimits as Limits, StandardMetric as Metric } from './standardDraftCopy';

const blankLimits = (): Limits => ({ lower: '', upper: '', lower_closed: true, upper_closed: true });
const metric = (id: number): Metric => ({ id, field: '', unit: '', internalUnit: null, semantic: 'measurement', customer: blankLimits(), internal: blankLimits() });

function EndVersion({ version, revision, busy, write }: {
  version: PublishedStandard; revision: number; busy: boolean;
  write: (body: Record<string, unknown>, id?: string, ending?: boolean) => Promise<void>;
}) {
  const [end, setEnd] = useState('');
  return <form onSubmit={event => { event.preventDefault();
    void write({ expected_revision: revision, expected_effective_to: version.effective_to,
      effective_to: end }, version.spec_version, true);
  }}><Space wrap>
    <label>明确结束日期（不含）<Input type="date" aria-label={`结束${version.version_name}的日期`}
      required value={end} disabled={busy} onChange={e => setEnd(e.target.value)} onInput={e => setEnd(e.currentTarget.value)} /></label>
    <Button htmlType="submit" disabled={busy}>确认缩短旧版有效期并留审计</Button>
  </Space></form>;
}

function LimitInputs({ label, value, disabled, change }: {
  label: string; value: Limits; disabled: boolean; change: (limits: Limits) => void;
}) {
  return <fieldset disabled={disabled}><legend>{label}</legend><Space wrap>
    <label>下限<Input aria-label={`${label}下限`} value={value.lower} maxLength={128} placeholder="未明确，留空"
      onChange={e => change({ ...value, lower: e.target.value })} /></label>
    <Checkbox checked={value.lower_closed} onChange={e => change({ ...value, lower_closed: e.target.checked })}>包含下限</Checkbox>
    <label>上限<Input aria-label={`${label}上限`} value={value.upper} maxLength={128} placeholder="未明确，留空"
      onChange={e => change({ ...value, upper: e.target.value })} /></label>
    <Checkbox checked={value.upper_closed} onChange={e => change({ ...value, upper_closed: e.target.checked })}>包含上限</Checkbox>
  </Space></fieldset>;
}

export default function StandardsPanel({ batchId, view, models, busy, write }: {
  batchId: string; view: ReviewView; models: ReviewModel[]; busy: boolean;
  write: (body: Record<string, unknown>, draftId?: string, ending?: boolean) => Promise<void>;
}) {
  const [drafts, setDrafts] = useState<StandardDraft[]>([]);
  const [catalog, setCatalog] = useState<PublishedStandard[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [copyError, setCopyError] = useState('');
  const [copiedFrom, setCopiedFrom] = useState('');
  const [modelId, setModelId] = useState('');
  const [version, setVersion] = useState('');
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [metrics, setMetrics] = useState<Metric[]>([metric(0)]);
  useEffect(() => {
    let active = true;
    void Promise.all([getReviewStandards(batchId), getReviewStandardCatalog(batchId)]).then(([result, versions]) => {
      if (active) { setDrafts(result); setCatalog(versions); setError(null); }
    })
      .catch(err => { if (active) setError(errorText(err)); });
    return () => { active = false; };
  }, [batchId, view.revision]);
  const names = [...new Set([...view.fields.map(f => f.field_name), ...metrics.map(m => m.field)]
    .filter((s): s is string => Boolean(s)))];
  function copyDraft(draft: StandardDraft) {
    const values = prefillStandardDraft(draft);
    if (!values) {
      setCopyError('这份草稿缺少成对的标准项目或格式无法核实，请根据原始标准填写新草稿。');
      return;
    }
    setCopyError('');
    setCopiedFrom(draft.version_name);
    setModelId(draft.model_id);
    setVersion(draft.version_name);
    setStart(draft.effective_from ?? '');
    setEnd(draft.effective_to ?? '');
    setMetrics(values);
  }
  const update = (id: number, change: Partial<Metric>) => setMetrics(previous => previous.map(m => m.id === id ? { ...m, ...change } : m));
  return <details><summary>维护客户标准与内控限值（无需管理员审批）</summary>
    <Alert type="info" showIcon message="未知日期可存草稿，不会启用判定"
      description="实际生效日期必须由人员填写；水分正式上限仍待核，不能启用自动判定。版本重叠会阻断，旧版本及审计保留。" />
    {copiedFrom && <p role="status">已从「{copiedFrom}」带入内容。保存后会生成一份新草稿。</p>}
    <form onSubmit={e => {
      e.preventDefault();
      const items = standardItems(metrics);
      void write({ expected_revision: view.revision, model_id: modelId, version_name: version,
        effective_from: start || null, effective_to: end || null, items });
    }}><Space wrap>
      <label>标准所属型号<Select aria-label="标准所属型号" style={{ width: 220 }} value={modelId || undefined}
        disabled={busy} onChange={setModelId} options={models.map(m => ({ value: m.model_id, label: m.name }))} /></label>
      <label>版本名称<Input aria-label="标准版本名称" required value={version} maxLength={64}
        disabled={busy} onChange={e => setVersion(e.target.value)} /></label>
      <label>实际生效日期<Input aria-label="标准实际生效日期" type="date" value={start}
        disabled={busy} onChange={e => setStart(e.target.value)} onInput={e => setStart(e.currentTarget.value)} /></label>
      <label>结束日期（不含）<Input aria-label="标准结束日期" type="date" value={end}
        disabled={busy} onChange={e => setEnd(e.target.value)} onInput={e => setEnd(e.currentTarget.value)} /></label>
    </Space>
    {metrics.map((m, index) => <fieldset key={m.id} disabled={busy}><legend>检测项 {index + 1}</legend><Space wrap>
      <label>对应字段<Select aria-label={`标准检测字段${index + 1}`} style={{ width: 190 }} value={m.field || undefined}
        onChange={field => update(m.id, { field, unit: view.fields.find(f => f.field_name === field)?.unit ?? '',
          internalUnit: null, customer: { ...m.customer, itemName: field },
          internal: { ...m.internal, itemName: field } })}
        options={names.map(n => ({ value: n, label: n }))} /></label>
      <label>字段含义<Select aria-label={`标准字段含义${index + 1}`} style={{ width: 210 }} value={m.semantic}
        onChange={semantic => update(m.id, { semantic })} options={[
          { value: 'measurement', label: '其他检测数值' },
          { value: 'specific_surface_area', label: '比表（客户比较实测−0.5）' },
          { value: 'moisture', label: '水分（%）' },
        ]} /></label>
      <label>标准单位<Input aria-label={`标准单位${index + 1}`} required maxLength={32} value={m.unit}
        onChange={e => update(m.id, { unit: e.target.value })} /></label>
      {m.internalUnit !== null && <label>内控单位<Input aria-label={`内控标准单位${index + 1}`}
        maxLength={32} placeholder="留空沿用标准单位" value={m.internalUnit}
        onChange={e => update(m.id, { internalUnit: e.target.value })} /></label>}
      <Button disabled={metrics.length === 1} onClick={() => setMetrics(previous => previous.filter(row => row.id !== m.id))}>移除本项</Button>
    </Space>
      <LimitInputs label={`检测项${index + 1}客户标准`} value={m.customer} disabled={busy} change={customer => update(m.id, { customer })} />
      <LimitInputs label={`检测项${index + 1}内控标准`} value={m.internal} disabled={busy} change={internal => update(m.id, { internal })} />
    </fieldset>)}
    <Space><Button disabled={busy || metrics.length >= 50} onClick={() => setMetrics(previous => [...previous, metric(Math.max(...previous.map(m => m.id)) + 1)])}>添加检测项</Button>
      <Button htmlType="submit" disabled={busy || !modelId || metrics.some(m => !m.field)}>保存新版本草稿并留审计</Button></Space>
    </form>
    {error && <Alert type="error" showIcon message={error} />}
    <h4>我的待提交草稿</h4>
    {drafts.some(d => d.status === 'draft') && <p>复制会载入上方表单。请先保存表单中需要保留的内容。</p>}
    {copyError && <Alert type="error" showIcon message={copyError} />}
    <ul>{drafts.filter(d => d.status === 'draft').map(d => <li key={d.draft_id}><Space wrap>
      <strong>{d.version_name}</strong><Tag>{d.status === 'draft' ? '草稿' : '已生效'}</Tag>
      <span>生效：{d.effective_from ?? '待人员确认'}；结束：{d.effective_to ?? '未指定'}</span>
      <Button disabled={busy} onClick={() => copyDraft(d)}>复制为新草稿</Button>
      {d.status === 'draft' && <Button disabled={busy || !d.effective_from}
        onClick={() => { void write({ expected_revision: view.revision }, d.draft_id); }}>明确提交生效</Button>}
    </Space></li>)}</ul>
    <h4>四表标准版本目录</h4>
    <p>修改标准时先明确旧版结束日期，再提交不重叠的新版本；系统不会替你猜日期或覆盖旧版内容。</p>
    <ul>{catalog.map(v => <li key={v.spec_version}>
      <strong>{v.model_code} · {v.version_name}</strong>：{v.effective_from} 至 {v.effective_to ?? '开放结束日期'}（结束日不含），提交人 {v.published_by}
      <EndVersion key={`${v.spec_version}-${v.effective_to}`} version={v} revision={view.revision} busy={busy} write={write} />
    </li>)}</ul>
  </details>;
}
