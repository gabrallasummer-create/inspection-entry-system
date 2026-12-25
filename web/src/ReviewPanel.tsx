import { useEffect, useState } from 'react';
import { Alert, Button, Card, Checkbox, Input, Modal, Select, Space, Table, Tag } from 'antd';
import { compareReviewMock, decideReviewMock, errorText, getReview, getReviewModels, getReviewModelCandidates, judgeReview, saveReviewStandard, updateReview, writeReviewMock } from './api';
import type { MockComparison, MockWriteResult } from './api';
import type { ReviewField, ReviewModel, ReviewView } from './types';
import StandardsPanel from './StandardsPanel';
import WpsPreviewPanel from './WpsPreviewPanel';
import ModelConfirmPanel from './ModelConfirmPanel';
import type { ReviewModelCandidate, ReviewModelCandidates } from './types';
import { catalogOptionMatches, effectiveIdentitySelection } from './modelConfirmLogic';

const SHEETS = ['示例DEMO-A-500', '示例DEMO-A-350', '示例DEMO-B-500', '示例DEMO-B-450'];

const WRITE_DIAGNOSTIC_TEXT = {
  RUN_POINTER_CHANGED: '发送后当前复核版本已变化，请重新读取确认。',
  RUN_POINTER_CHECK_FAILED_AFTER_SEND: '发送后无法核对当前复核版本，请重新读取确认。',
  CONFIRMATION_CHANGED_AFTER_SEND: '发送后数据确认状态已变化，请重新核对。',
  CONFIRMATION_CHECK_FAILED_AFTER_SEND: '发送后无法复核数据确认状态，请重新核对。',
};

function columnLabel(column: string): string {
  const identity: Record<string, string> = { batch_no: '批号', package_no: '包号',
    model_code: '型号', detection_date: '检测日期' };
  if (identity[column]) return identity[column];
  const [kind, ...name] = column.split(':');
  const labels: Record<string, string> = { measurement: '实测值', unit: '单位', reported: '报告值',
    reported_lower: '报告区间下限', reported_upper: '报告区间上限',
    reported_lower_closed: '报告下限含端点', reported_upper_closed: '报告上限含端点',
    derivation: '报告值派生关系', derivation_spec: '派生所用标准版本' };
  return labels[kind] ? `${labels[kind]} · ${name.join(':')}` : column;
}

function displayValue(field: ReviewField): string {
  if (field.normalized_value === null) return '';
  return `${field.qualifier === 'none' ? '' : field.qualifier}${field.normalized_value}`
    + (field.uncertainty === null ? '' : `±${field.uncertainty}`);
}

function IdentityForm({ view, models, busy, submit, selected, clearSelected }: {
  view: ReviewView; models: ReviewModel[]; busy: boolean;
  selected: {model_id: string; target_sheet: string} | null;
  clearSelected: () => void;
  submit: (body: Record<string, unknown>) => void;
}) {
  const [model, setModel] = useState(view.identity.model_id ?? '');
  const [sheet, setSheet] = useState(view.identity.target_sheet ?? '');
  const [date, setDate] = useState(view.detection_date ?? '');
  const [productionDate, setProductionDate] = useState(view.identity.production_date ?? '');
  const [batch, setBatch] = useState(view.identity.batch_no ?? '');
  const [pack, setPack] = useState(view.identity.package_no ?? '');
  const [singlePack, setSinglePack] = useState(false);
  const { model: effectiveModel, sheet: effectiveSheet } = effectiveIdentitySelection(selected, model, sheet);
  return <form onSubmit={event => {
    event.preventDefault();
    submit({ expected_revision: view.revision, model_id: effectiveModel,
      target_sheet: effectiveSheet,
      detection_date: date, production_date: productionDate || null, batch_no: batch, package_no: pack, single_package_confirmed: singlePack });
  }}>
    <Space wrap>
      <label>确认型号<Select aria-label="确认型号" showSearch
        filterOption={(input, option) => catalogOptionMatches(input, option?.label)}
        style={{ width: 220 }} value={effectiveModel || undefined}
        disabled={busy} placeholder="选择已登记型号" onChange={value => { clearSelected(); setModel(value); }}
        options={models.map(m => ({ value: m.model_id, label: `${m.name} · ${m.model_code}` }))} /></label>
      <label>目标工作表<Select aria-label="目标工作表" style={{ width: 200 }} value={effectiveSheet || undefined}
        disabled={busy} placeholder="明确选择目标表" onChange={value => { clearSelected(); setSheet(value); }}
        options={SHEETS.map(s => ({ value: s, label: s }))} /></label>
      <label>实际检测日期<Input aria-label="实际检测日期" type="date" required value={date}
        disabled={busy} onChange={e => setDate(e.target.value)} onInput={e => setDate(e.currentTarget.value)} /></label>
      <label>实际生产日期<Input aria-label="实际生产日期" type="date" value={productionDate}
        disabled={busy} onChange={e => setProductionDate(e.target.value)} /></label>
      <label>批号<Input aria-label="批号" required maxLength={64} value={batch}
        disabled={busy} onChange={e => setBatch(e.target.value)} /></label>
      <label>包号<Input aria-label="包号" required maxLength={64} value={pack}
        disabled={busy} onChange={e => setPack(e.target.value)} /></label>
      <Checkbox checked={singlePack} disabled={busy} onChange={e => setSinglePack(e.target.checked)}>
        我确认本批所有字段仅属于这一包；多包须分开复核，不能合并
      </Checkbox>
      <Button htmlType="submit" disabled={busy || !effectiveModel || !effectiveSheet}>保存身份与日期确认</Button>
    </Space>
    {models.length === 0 && <Alert type="warning" showIcon message="尚无可用的四表型号登记"
      description="不会猜测型号或临时造一个生效日期。须先由录入人员维护型号资料。" />}
  </form>;
}

function ModelForm({ busy, save }: { busy: boolean; save: (sheet: string, date: string) => void }) {
  const [sheet, setSheet] = useState('');
  const [date, setDate] = useState('');
  return <details><summary>维护四表型号资料（录入人员可提交）</summary>
    <p>只在尚未登记时新增。实际生效日期须明确填写，系统不采用今天或上传日期代填；已有版本不覆盖。</p>
    <form onSubmit={e => { e.preventDefault(); save(sheet, date); }}><Space wrap>
      <label>登记型号<Select aria-label="登记型号" style={{ width: 220 }} value={sheet || undefined}
        disabled={busy} onChange={setSheet} options={SHEETS.map(s => ({ value: s, label: s }))} /></label>
      <label>型号资料实际生效日期<Input type="date" aria-label="型号资料实际生效日期" required
        value={date} disabled={busy} onChange={e => setDate(e.target.value)} onInput={e => setDate(e.currentTarget.value)} /></label>
      <Button htmlType="submit" disabled={busy || !sheet}>提交型号登记并记审计</Button>
    </Space></form>
  </details>;
}

export default function ReviewPanel({ batchId, onChanged }: { batchId: string; onChanged: (review: ReviewView) => void }) {
  const [view, setView] = useState<ReviewView | null>(null);
  const [models, setModels] = useState<ReviewModel[]>([]);
  const [candidateData, setCandidateData] = useState<ReviewModelCandidates | null>(null);
  const [selectedCandidate, setSelectedCandidate] = useState<{model_id: string; target_sheet: string} | null>(null);
  const [decisionNote, setDecisionNote] = useState<string | null>(null);
  const [comparison, setComparison] = useState<MockComparison | null>(null);
  const [receipt, setReceipt] = useState<MockWriteResult | null>(null);
  const writeWarnings = Object.entries(WRITE_DIAGNOSTIC_TEXT)
    .filter(([code]) => receipt?.diagnostics?.includes(code))
    .map(([, message]) => message);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ack, setAck] = useState(false);
  const [editing, setEditing] = useState<ReviewField | null>(null);
  const [value, setValue] = useState('');
  const [unit, setUnit] = useState('');

  useEffect(() => {
    let active = true;
    void Promise.all([getReview(batchId), getReviewModels(batchId), getReviewModelCandidates(batchId)]).then(([data, choices, candidates]) => {
      if (active) { setView(data); setModels(choices); setCandidateData(candidates); setSelectedCandidate(null); setReceipt(null); setComparison(null); setDecisionNote(null); }
    }).catch(err => { if (active) setError(errorText(err)); });
    return () => { active = false; };
  }, [batchId]);

  async function reload() {
    setBusy(true); setError(null); setReceipt(null); setComparison(null); setDecisionNote(null);
    try {
      const [data, choices, candidates] = await Promise.all([getReview(batchId), getReviewModels(batchId), getReviewModelCandidates(batchId)]);
      setView(data); setModels(choices); setCandidateData(candidates); setSelectedCandidate(null); setAck(false); setEditing(null); onChanged(data);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  async function act(action: 'identity' | 'confirmations' | 'field' | 'models', body: Record<string, unknown>, fieldId?: string) {
    if (busy) return;
    setBusy(true); setError(null); setReceipt(null); setComparison(null); setDecisionNote(null);
    try {
      const data = await updateReview(batchId, action, body, fieldId);
      setView(data); setAck(false); setEditing(null); onChanged(data);
      if (action === 'models') setModels(await getReviewModels(batchId));
      setCandidateData(await getReviewModelCandidates(batchId));
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  async function writeMock() {
    if (busy || !view || !view.data_confirmed) return;
    setBusy(true); setError(null); setReceipt(null); setComparison(null); setDecisionNote(null);
    try { setReceipt(await writeReviewMock(view)); }
    catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  async function compare() {
    if (busy || !view) return;
    setBusy(true); setError(null);
    try { setComparison(await compareReviewMock(view)); }
    catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  async function decide(decision: 'keep_existing' | 'cancel_write') {
    if (busy || !view || !comparison) return;
    setBusy(true); setError(null);
    try {
      const fresh = await decideReviewMock(view, comparison, decision);
      setView(fresh); setComparison(null); setReceipt(null); setAck(false); onChanged(fresh);
      setDecisionNote(decision === 'keep_existing'
        ? '已记录保留已有数据，目标表未改动；本次写入已停止。'
        : '已记录取消本次写入，目标表未改动。');
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  async function judge() {
    if (busy || !view) return;
    setBusy(true); setError(null); setReceipt(null); setComparison(null); setDecisionNote(null);
    try {
      await judgeReview(view);
      const fresh = await getReview(batchId);
      setView(fresh); setCandidateData(await getReviewModelCandidates(batchId)); onChanged(fresh);
    } catch (err) {
      setError(errorText(err));
      // Blocked runs are also persisted and must appear in the history panel.
      onChanged(view);
    } finally { setBusy(false); }
  }

  async function writeStandard(body: Record<string, unknown>, draftId?: string, ending = false) {
    if (busy) return;
    setBusy(true); setError(null); setReceipt(null); setComparison(null); setDecisionNote(null);
    try {
      await saveReviewStandard(batchId, body, draftId, ending);
      const fresh = await getReview(batchId);
      setView(fresh); setCandidateData(await getReviewModelCandidates(batchId)); setAck(false); onChanged(fresh);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  return <Card className="panel-alert" title={<>人工校对与数据确认 <Tag color="orange">mock 演示</Tag></>}
    extra={<Button disabled={busy} onClick={() => { void reload(); }}>重新读取当前版本</Button>}>
    <p>原始识别文本与原图保留；每次保存记录修改前后值、当前登录人和追踪编号。并发修改会拒绝旧版本，不自动覆盖。</p>
    {error && <Alert type="error" showIcon message={error}
      description="未自动重试。网络异常时是否已保存可能未知，请先重新读取核对；重新读取会放弃尚未保存的输入。" />}
    {view && <>
      <ModelForm key={`model-${view.revision}`} busy={busy} save={(sheet, date) => {
        void act('models', { expected_revision: view.revision, target_sheet: sheet, effective_from: date });
      }} />
      <StandardsPanel batchId={batchId} view={view} models={models} busy={busy} write={writeStandard} />
      {candidateData && <ModelConfirmPanel data={candidateData} busy={busy} choose={(candidate: ReviewModelCandidate) => {
        if (candidate.model_id && candidate.target_sheet) setSelectedCandidate({model_id: candidate.model_id, target_sheet: candidate.target_sheet});
      }} />}
      <IdentityForm key={view.revision} view={view} models={models} busy={busy} selected={selectedCandidate}
        clearSelected={() => setSelectedCandidate(null)}
        submit={body => { void act('identity', body); }} />
      <Table<ReviewField> rowKey="field_id" dataSource={view.fields} pagination={false} size="small"
        columns={[
          { title: '字段', dataIndex: 'field_name', render: v => v ?? '未识别字段' },
          { title: '原始文本（保留）', dataIndex: 'raw_text' },
          { title: '当前校对值', render: (_, row) => displayValue(row) || '未提供结果' },
          { title: '单位', dataIndex: 'unit' },
          { title: '操作', render: (_, row) => <Button disabled={busy} onClick={() => {
            setEditing(row); setValue(displayValue(row)); setUnit(row.unit ?? '');
          }}>校对数值</Button> },
        ]} />
      <Alert type={view.data_confirmed ? 'success' : 'info'} showIcon
        message={view.data_confirmed ? `数据已校对确认 · 版本 ${view.revision}` : `数据尚未确认 · 版本 ${view.revision}`}
        description="数据确认不代表质量合格或放行。标准日期或水分上限未知仍须明确保留待定状态；修改任一字段或身份后必须重新确认。" />
      <Checkbox checked={ack} disabled={busy || view.data_confirmed} onChange={e => setAck(e.target.checked)}>
        我已核对本版本的原图、数值及身份；空白代表未提供结果，不以零补齐
      </Checkbox>
      <Button type="primary" disabled={busy || !ack || view.data_confirmed || !view.identity.model_id}
        onClick={() => { void act('confirmations', { expected_revision: view.revision,
          expected_digest: view.digest, acknowledged: true }); }}>确认已校对的数据</Button>
      <Button disabled={busy || !view.identity.model_id} onClick={() => { void judge(); }}>
        按当前生效标准进行质量判定
      </Button>
      <p>质量判定单独保存运行记录。缺标准会阻断判定；数据校对确认不会替代质量结论。</p>
      <WpsPreviewPanel key={`${view.batch_id}-${view.digest}`} view={view} disabled={busy} />
      <Button disabled={busy || !view.data_confirmed} onClick={() => { void writeMock(); }}>
        将已确认数据写入隔离 mock 表并核对回读
      </Button>
      <p>此处仅写模拟目标，不写生产 WPS。重复批包号会停等人工核对，不自动覆盖；写入成功不代表质量放行。</p>
      {receipt && <Alert showIcon type={receipt.readback_verified && writeWarnings.length === 0 ? 'success' : 'warning'}
        message={receipt.readback_verified ? '模拟表写入与回读已核对' : '模拟写入未获确认，请先核对'}
        description={`状态：${receipt.status}；错误码：${receipt.readback_verified ? '无' : (receipt.error_code || '无')}；目标 ${receipt.target_rows} 行，写调用 ${receipt.write_calls} 次。操作编号：${receipt.operation_key}${writeWarnings.length ? `。${writeWarnings.join('')}` : ''}`} />}
      <Button disabled={busy || !view.data_confirmed} onClick={() => { void compare(); }}>
        查看同批包号已有值与拟写入值
      </Button>
      {comparison && <Card size="small" title={`候选对照 · ${comparison.target_sheet}`}>
        <p>以下为本次读取的完整值。保留现有或取消本次均不会改目标表，并会记录操作人及审计；本页不提供覆盖操作。</p>
        <Table rowKey="column" pagination={false} size="small" scroll={{ x: true }}
          dataSource={[...new Set([...Object.keys(comparison.proposed), ...comparison.existing.flatMap(Object.keys)])]
            .sort().map(column => ({ column, proposed: comparison.proposed[column] ?? '（无此列）',
              ...Object.fromEntries(comparison.existing.map((row, n) => [`existing${n}`, row[column] ?? '（无此列）'])) }))}
          columns={[{ title: '数据项', dataIndex: 'column', render: columnLabel },
            ...comparison.existing.map((_, n) => ({ title: `已有候选 ${n + 1}`, dataIndex: `existing${n}` })),
            { title: '拟写入值', dataIndex: 'proposed' }]} />
        {comparison.existing.length === 0 ? <p>当前没有同批包号候选，尚未执行写入。</p> : <Space>
          <Button disabled={busy} onClick={() => { void decide('keep_existing'); }}>保留已有数据，停止本次写入并留审计</Button>
          <Button disabled={busy} onClick={() => { void decide('cancel_write'); }}>取消本次写入并留审计</Button>
        </Space>}
      </Card>}
      {decisionNote && <Alert type="info" showIcon message={decisionNote} />}
      {view.confirmed_by && <p>确认人：{view.confirmed_by}；质量结论请独立查看判定记录。</p>}
    </>}
    <Modal title={`校对数值 · ${editing?.field_name ?? ''}`} open={editing !== null}
      confirmLoading={busy} okText="保存并留审计" cancelText="取消" onCancel={() => { if (!busy) setEditing(null); }}
      onOk={() => { if (view && editing) void act('field', { expected_revision: view.revision,
        value, unit: unit || null }, editing.field_id); }}>
      <p>原始证据：{editing?.raw_text}。限定符（如 &lt;）与不确定度（±）会保留；空白保持缺失。</p>
      <label>校对值<Input aria-label="校对值" value={value} maxLength={512} disabled={busy}
        onChange={e => setValue(e.target.value)} /></label>
      <label>单位<Input aria-label="校对单位" value={unit} maxLength={32} disabled={busy}
        onChange={e => setUnit(e.target.value)} /></label>
    </Modal>
  </Card>;
}
