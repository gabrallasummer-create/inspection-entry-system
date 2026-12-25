import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Input } from 'antd';
import { ApiError, confirmManualCandidate, errorText, getManualCandidate, getManualCatalog, getManualWpsPreview, getSessionSnapshot } from './api';
import { sameManualUploadSession } from './manualScan';
import type { ManualScanDraft } from './manualScan';
import type { ManualFieldList } from './manualFields';
import type { CandidateInput, ManualCandidate, ManualCatalog } from './manualCandidate';
import { canConfirmCandidate, candidateInput, candidateIssue } from './manualCandidateUi';
import type { CandidateForm, ManualConfirmationReceipt } from './manualCandidateUi';
import type { ManualWpsPreview } from './manualWpsPreview';

const blank = (): CandidateForm => ({model:'',sheet:'',detection:'',production:'',batch:'',package:'',singlePackage:false,columns:{}});

export default function ManualCandidatePanel({draft, list}: {draft: ManualScanDraft; list: ManualFieldList}) {
  const [form, setForm] = useState<CandidateForm>(blank);
  const [catalog, setCatalog] = useState<ManualCatalog | null>(null);
  const [result, setResult] = useState<{candidate: ManualCandidate; input: CandidateInput} | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const [confirmationPending, setConfirmationPending] = useState(false);
  const [receipt, setReceipt] = useState<ManualConfirmationReceipt | null>(null);
  const [wpsPlan, setWpsPlan] = useState<ManualWpsPreview | null>(null);
  const [wpsBusy, setWpsBusy] = useState(false);
  const [wpsError, setWpsError] = useState('');
  const [confirmError, setConfirmError] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const alive = useRef(true);
  const generation = useRef(0);
  const active = useRef(false);
  const expected = useRef(getSessionSnapshot()).current;
  const valid = () => alive.current && sameManualUploadSession(expected, getSessionSnapshot());

  useEffect(() => {
    alive.current = true;
    const generationAtStart = ++generation.current;
    void getManualCatalog(draft, expected).then(data => {
      if (!valid() || generation.current !== generationAtStart) return;
      if (data.draft_revision !== list.revision) { setError('草稿已变化，请重新读取字段。'); return; }
      setCatalog(data);
    }).catch(err => {
      if (valid() && generation.current === generationAtStart) setError(errorText(err));
    });
    return () => { alive.current = false; generation.current += 1; };
    // Parent remounts for each draft/revision and session.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function change(update: Partial<CandidateForm>) {
    if (confirmationPending) return;
    generation.current += 1;
    setResult(null); setReceipt(null); setAcknowledged(false); setConfirmError(''); setError('');
    setWpsPlan(null); setWpsError('');
    setForm(previous => ({...previous, ...update}));
  }

  async function preview() {
    if (!catalog || confirmationPending || active.current || !valid()) return;
    const input = candidateInput(list, form);
    if (!input) { setResult(null); setError('批号和包号不能只填空格，字段不能重复选择同一列。'); return; }
    const version = ++generation.current;
    setWpsPlan(null); setWpsError('');
    active.current = true; setBusy(true); setResult(null); setReceipt(null); setAcknowledged(false); setConfirmError(''); setError('');
    try {
      const response = await getManualCandidate(draft, list, input, catalog, expected);
      if (valid() && generation.current === version) setResult({candidate: response, input});
    } catch (err) {
      if (valid() && generation.current === version) setError(errorText(err));
    } finally { active.current = false; if (valid()) setBusy(false); }
  }

  async function confirm() {
    if (!result || !acknowledged || receipt || active.current || !valid()
      || !canConfirmCandidate(result.candidate.issues)) return;
    const version = generation.current;
    const isCurrent = () => valid() && generation.current === version;
    active.current = true;
    setConfirmationPending(true); setBusy(true); setConfirmError('');
    try {
      const response = await confirmManualCandidate(draft, result.input, result.candidate.candidate_digest, expected);
      if (isCurrent()) { setReceipt(response); setConfirmationPending(false); }
    } catch (err) {
      if (isCurrent()) {
        if (err instanceof ApiError && ['MANUAL_CANDIDATE_CHANGED', 'MANUAL_REVISION_CONFLICT',
          'MANUAL_CONFIRMATION_INCOMPLETE'].includes(err.code)) {
          setConfirmationPending(false); setResult(null); setAcknowledged(false);
          setConfirmError('草稿或复核条件已变化，请重新读取字段并生成候选。');
        } else {
          setConfirmError(`确认结果无法核实。可在此页重试，或重新生成完全相同的候选后找回回执。${errorText(err)}`);
        }
      }
    } finally {
      active.current = false;
      if (isCurrent()) setBusy(false);
    }
  }

  async function showWpsPreview() {
    if (!result || receipt?.status !== 'matches_current_context' || active.current || !valid()) return;
    const version = generation.current;
    const isCurrent = () => valid() && generation.current === version;
    active.current = true; setWpsBusy(true); setWpsPlan(null); setWpsError('');
    try {
      const plan = await getManualWpsPreview(draft, list, result.input, result.candidate, receipt, expected);
      if (isCurrent()) setWpsPlan(plan);
    } catch (err) {
      if (isCurrent()) {
        if (err instanceof ApiError && err.code === 'MANUAL_CONFIRMATION_CONTEXT_CHANGED') {
          generation.current += 1;
          setReceipt(null); setResult(null); setAcknowledged(false);
          setConfirmError('草稿或复核条件已变化，请重新读取字段并生成候选。');
        } else {
          setWpsError(errorText(err));
        }
      }
    } finally {
      active.current = false;
      if (valid()) setWpsBusy(false);
    }
  }

  const sheet = catalog?.sheets.find(item => item.sheet_name === form.sheet);
  const unknown = catalog && catalog.models.length === 0;
  return <section className="manual-candidate" aria-label="人工复核候选">
    <h3>人工复核候选</h3>
    <p>以下内容来自人工录入。选择型号、日期和目标列后，可检查待处理项并保存人工确认。</p>
    {unknown && <Alert type="warning" showIcon message="当前没有可选型号，请先维护型号资料。" />}
    {error && <Alert className="panel-alert" type="error" showIcon message="候选未生成" description={error} />}
    <div className="manual-candidate-form">
      <label>型号<select aria-label="型号" value={form.model} disabled={!catalog || confirmationPending}
        onChange={event => change({model:event.target.value})}><option value="">请选择</option>
        {catalog?.models.map(model => <option key={model.model_id} value={model.model_id}>{model.model_code} · {model.name}（{model.effective_from} 起{model.effective_to ? `至 ${model.effective_to} 前` : ''}）</option>)}
      </select></label>
      <label>目标表<select aria-label="目标表" value={form.sheet} disabled={!catalog || confirmationPending}
        onChange={event => change({sheet:event.target.value, columns:{}})}><option value="">请选择</option>
        {catalog?.sheets.map(item => <option key={item.sheet_name} value={item.sheet_name}>{item.sheet_name}</option>)}
      </select></label>
      <label>检测日期<input aria-label="检测日期" type="date" disabled={!catalog || confirmationPending} value={form.detection} onChange={event => change({detection:event.target.value})} /></label>
      <label>生产日期（单独填写）<input aria-label="生产日期（单独填写）" type="date" disabled={!catalog || confirmationPending} value={form.production} onChange={event => change({production:event.target.value})} /></label>
      <label>批号<Input aria-label="批号" value={form.batch} disabled={!catalog || confirmationPending} maxLength={64} onChange={event => change({batch:event.target.value})} /></label>
      <label>包号<Input aria-label="包号" value={form.package} disabled={!catalog || confirmationPending} maxLength={64} onChange={event => change({package:event.target.value})} /></label>
    </div>
    <label className="manual-single"><input type="checkbox" disabled={!catalog || confirmationPending} checked={form.singlePackage}
      onChange={event => change({singlePackage:event.target.checked})} /> 我确认本记录对应一个包</label>
    <h4>人工字段与目标列</h4>
    {list.fields.length === 0 && <p>当前没有人工字段。</p>}
    <div className="manual-mappings">{list.fields.map(field => <label key={field.field_id}>
      <span>{field.name}：{field.value ?? '未提供'} {field.unit ?? '单位未提供'}（原图 x {field.bbox.x.toFixed(1)}，y {field.bbox.y.toFixed(1)}）</span>
      <select aria-label={`${field.name} 的目标列`} value={form.columns[field.field_id] ?? ''} disabled={!sheet || confirmationPending}
        onChange={event => change({columns:{...form.columns,[field.field_id]:event.target.value}})}>
        <option value="">请选择目标列</option>
        {sheet?.columns.map(col => <option key={col.column} value={col.column}>{col.column} · {col.title}（{col.unit}）</option>)}
      </select>
    </label>)}</div>
    <Button type="primary" loading={busy} disabled={!catalog || busy || wpsBusy || confirmationPending} onClick={() => void preview()}>检查待处理项</Button>
    {confirmError && <Alert className="panel-alert" type="warning" showIcon message={confirmError} />}
    {result && <div className="manual-candidate-result">
      <p>{receipt ? '人工确认已记录。未判定、未写入 WPS。' : '检查完成。待人工确认，未判定、未写入 WPS。'}</p>
      <ul>{result.candidate.issues.map((issue,index) => {
        const field = list.fields.find(item => item.field_id === issue.field_id);
        return <li key={`${issue.code}-${issue.field_id ?? ''}-${index}`}>{field ? `${field.name}：` : ''}{candidateIssue(issue.code)}</li>;
      })}</ul>
      {receipt ? <p role="status">确认编号 <code>{receipt.confirmation_id}</code>。{receipt.status === 'matches_current_context'
        ? '回执返回时内容一致。' : '当前内容已有变化，请重新检查。'}</p>
        : canConfirmCandidate(result.candidate.issues) && <>
          <label className="manual-single"><input type="checkbox" checked={acknowledged}
            disabled={busy || confirmationPending} onChange={event => setAcknowledged(event.target.checked)} />
            我已核对本次候选及待处理事项</label>
          <Button disabled={!acknowledged || busy} loading={busy} onClick={() => void confirm()}>
            {confirmationPending ? '重试同一确认' : '保存人工确认'}
          </Button>
        </>}
      {receipt?.status === 'matches_current_context' && <Button loading={wpsBusy} disabled={wpsBusy}
        onClick={() => void showWpsPreview()}>查看写回预览</Button>}
      {wpsError && <Alert className="panel-alert" type="error" showIcon message="预览读取失败" description={wpsError} />}
      {wpsPlan && <section aria-label="WPS 写回预览">
        <h4>WPS 写回预览</h4>
        <p>目标表 {wpsPlan.target.sheet_name}，检测日期 {wpsPlan.detection_date}。</p>
        <dl className="manual-preview-cells">{wpsPlan.cells.map(cell => <div key={cell.column}>
          <dt>{cell.column} · {cell.title}</dt>
          <dd>{cell.value}{cell.unit ? ` ${cell.unit}` : ''}{cell.derivation ? `（${cell.derivation}）` : ''}</dd>
        </div>)}</dl>
        {wpsPlan.omitted_field_ids.length > 0 && <p>保持空白：{wpsPlan.omitted_field_ids
          .map(id => list.fields.find(field => field.field_id === id)?.name).join('、')}。</p>}
      </section>}
    </div>}
  </section>;
}
