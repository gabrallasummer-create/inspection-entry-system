import { useEffect, useReducer, useRef, useState } from 'react';
import { Alert, Button, Card, Tag } from 'antd';
import { ApiError, diffJudgmentRuns, errorText, getJudgmentAlertPreview, getJudgmentRun, getJudgmentRuns } from './api';
import type { JudgmentAlertPreview } from './api';
import type { JudgmentRunDiff } from './types';
import { createSelection, selectionReducer } from './judgmentSelection';
import type { JudgmentRunDetail } from './types';

function readFailure(error: unknown): { code: string; message: string } {
  const code = error instanceof ApiError ? error.code : 'UNKNOWN';
  if (error instanceof ApiError && error.status === 404) return { code, message: '批次/运行不可用，请重新选择或刷新。' };
  if (error instanceof ApiError && error.status === 503) return { code, message: '本服务未启用或不可用登录上下文，无法读取判定运行。' };
  return { code, message: errorText(error) };
}
const text = (value: string | null) => value === null ? '未提供' : value;
const statusText = (value: string, known: readonly string[]) => known.includes(value) ? value : `未知状态：${value}`;

function RunDetail({ detail }: { detail: JudgmentRunDetail }) {
  const run = detail.run;
  return <section aria-label="指定运行详情">
    <h3>指定运行：{run.run_id}</h3>
    <p>{run.is_current ? '读时标记为当前运行' : '历史运行，不代表当前写回授权'}</p>
    <p>运行状态：{statusText(run.status, ['ok', 'blocked'])}</p>
    <p>运行摘要：<code>{run.input_digest}</code></p>
    <p>标准版本：{text(run.spec_version)}；策略版本：{run.policy_version}</p>
    <p>开始：{run.started_at}；完成：{run.finished_at}；记录计数：{run.record_count}</p>
    <p>阻断代码：{text(run.blocked_code)}</p><pre>阻断详情：{text(run.blocked_detail)}</pre>
    <p>质量状态：{statusText(detail.quality_status, ['pass', 'fail', 'not_judged'])}</p>
    <p>流程状态：{statusText(detail.workflow_status, ['pass', 'pending_review', 'not_judged'])}</p>
    <p>CTQ否决：{String(detail.ctq_veto)}；原因代码：{text(detail.reason_code)}；{detail.reason}</p>
    {run.record_count !== detail.records.length && <Alert type="warning" message="运行记录计数与返回记录数不一致；未补行或合成结论。" />}
    {detail.records.length === 0 && <p>该运行无记录结果；无结果不代表通过。</p>}
    {detail.records.map((record, index) => <article key={`${index}:${record.record_key}`}>
      <h4>记录：{record.record_key}</h4>
      <p>质量状态：{statusText(record.quality_status, ['pass', 'fail', 'not_judged'])}；
        流程状态：{statusText(record.workflow_status, ['pass', 'pending_review', 'not_judged'])}</p>
      <p>重复标记：{String(record.duplicate)}；CTQ否决：{String(record.ctq_veto)}</p>
      <p>原因代码：{text(record.reason_code)}；{record.reason}</p>
      {record.items.length === 0 ? <p>该记录无项目级判据行。</p> : record.items.map((item, itemIndex) => (
        <details key={`${itemIndex}:${item.spec_item_id}`}>
          <summary>项目 {item.spec_item_id}：{statusText(item.status, ['pass', 'fail', 'indeterminate', 'not_judged'])}</summary>
          <p>测量：{text(item.measured)}；测量下界：{text(item.measured_low)}（闭：{String(item.measured_low_closed)}）；
            测量上界：{text(item.measured_high)}（闭：{String(item.measured_high_closed)}）</p>
          <p>允许下界：{text(item.allowed_low)}（闭：{String(item.allowed_low_closed)}）；
            允许上界：{text(item.allowed_high)}（闭：{String(item.allowed_high_closed)}）</p>
          <p>标称：{text(item.nominal)}；偏差：{text(item.deviation)}；USL：{text(item.usl)}；LSL：{text(item.lsl)}</p>
          <p>标准类型：{item.standard_kind}；比较对象：{item.compare_target}；判据：{item.judgment_type}；
            CTQ：{String(item.is_ctq)}；严重度：{item.severity}</p>
          <p>原因代码：{text(item.reason_code)}；{item.reason}</p>
        </details>
      ))}
    </article>)}
  </section>;
}

function AlertPreview({ batchId }: { batchId: string }) {
  const [preview, setPreview] = useState<JudgmentAlertPreview | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  async function load() {
    if (loading) return;
    setLoading(true);
    setPreview(null);
    setError('');
    try {
      setPreview(await getJudgmentAlertPreview(batchId));
    } catch (reason) {
      const failure = readFailure(reason);
      if (failure.code !== 'SESSION_CHANGED') setError(failure.message);
    } finally {
      setLoading(false);
    }
  }

  return <section aria-label="批次告警预览">
    <Button loading={loading} disabled={loading} onClick={() => void load()}>查看告警预览</Button>
    {error && <Alert type="error" message={error} />}
    {preview?.status === 'unavailable' && <p role="status">当前没有可核对的已保存判定。</p>}
    {preview?.status === 'no_failure' && <p role="status">当前已保存判定无不合格记录。</p>}
    {preview?.candidate && <div>
      <Alert type="warning" showIcon message={preview.candidate.trigger === 'ctq_failed'
        ? '预览 · 关键项（CTQ）不合格' : '预览 · 批次判定不合格'}
        description={<>
          <div>当前已保存判定中，不合格 {preview.candidate.failed_records} 条，
            关键项不合格 {preview.candidate.ctq_failed_records} 条，
            标记重复 {preview.candidate.duplicate_records} 条。</div>
          <div>判定运行 <code>{preview.candidate.run_id}</code>。</div>
          <div>告警标识 <code>{preview.candidate.alert_key.slice(0, 12)}</code>。</div>
          <a href={`#batch=${encodeURIComponent(batchId)}`} target="_blank" rel="noopener">
            打开批次处理页（新窗口）
          </a>
        </>} />
    </div>}
  </section>;
}

export default function JudgmentPanel({ batchId }: { batchId: string }) {
  const [state, dispatch] = useReducer(selectionReducer, batchId, createSelection);
  useEffect(() => {
    if (state.listPhase !== 'loading') return;
    let active = true;
    const timer = window.setTimeout(() => {
      void getJudgmentRuns(state.batchId).then(data => {
        if (active) dispatch({ type: 'LIST_OK', batchId: state.batchId, seq: state.listSeq, data });
      }).catch(error => {
        const failure = readFailure(error);
        if (active && failure.code !== 'SESSION_CHANGED') dispatch({ type: 'LIST_ERROR', batchId: state.batchId, seq: state.listSeq, ...failure });
      });
    }, 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [state.batchId, state.listSeq, state.listPhase]);
  useEffect(() => {
    if (state.detailPhase !== 'loading' || state.listPhase !== 'ready' || state.selectedRunId === null) return;
    let active = true;
    const runId = state.selectedRunId;
    const timer = window.setTimeout(() => {
      void getJudgmentRun(state.batchId, runId).then(data => {
        if (active) dispatch({ type: 'DETAIL_OK', batchId: state.batchId, runId, seq: state.detailSeq, data });
      }).catch(error => {
        const failure = readFailure(error);
        if (active && failure.code !== 'SESSION_CHANGED') dispatch({ type: 'DETAIL_ERROR', batchId: state.batchId, runId, seq: state.detailSeq, ...failure });
      });
    }, 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [state.batchId, state.selectedRunId, state.detailSeq, state.detailPhase, state.listPhase]);
  const manyCurrent = state.runs.filter(run => run.is_current).length > 1;
  const [leftRunId, setLeftRunId] = useState('');
  const [rightRunId, setRightRunId] = useState('');
  const [diff, setDiff] = useState<JudgmentRunDiff | null>(null);
  const [diffError, setDiffError] = useState('');
  const [diffLoading, setDiffLoading] = useState(false);
  const diffRequest = useRef(0);
  const selectedLeftRunId = leftRunId || state.runs[0]?.run_id || '';
  const selectedRightRunId = rightRunId || state.runs[1]?.run_id || '';
  async function loadDiff() {
    if (!selectedLeftRunId || !selectedRightRunId || selectedLeftRunId === selectedRightRunId || diffLoading) return;
    const request = ++diffRequest.current;
    const runPair = [selectedLeftRunId, selectedRightRunId] as const;
    setDiffLoading(true); setDiffError(''); setDiff(null);
    try {
      const result = await diffJudgmentRuns(batchId, runPair[0], runPair[1]);
      if (request === diffRequest.current) setDiff(result);
    } catch (reason) {
      if (request === diffRequest.current) setDiffError(errorText(reason));
    } finally {
      if (request === diffRequest.current) setDiffLoading(false);
    }
  }
  return <Card title="判定运行与记录结果（只读）" aria-label="判定运行面板">
    <p>本页仅查询；不触发判定、确认或发送。历史通过与当前标记都不代表写回授权。</p>
    <p>此接口未提供人工确认理由集合；不得用抽取层 review_reasons 替代。</p>
    <Button onClick={() => dispatch({ type: 'LIST_START' })}>刷新运行列表</Button>
    <AlertPreview key={state.listSeq} batchId={state.batchId} />
    {state.listPhase === 'loading' && <p role="status">正在读取判定运行……</p>}
    {state.listPhase === 'error' && <Alert type="error" message={state.listError} />}
    {state.listPhase === 'ready' && state.runs.length === 0 && <p>尚无判定运行；无运行不代表通过。</p>}
    {manyCurrent && <Alert type="warning" message="异常数据：当前运行指针不唯一；仅展示，不裁定可写运行。" />}
    {state.listPhase === 'ready' && state.runs.length >= 2 && <section aria-label="版本差异对照">
      <h3>版本差异对照</h3>
      <p>只比较已保存结果；历史运行保持不可变。本查询不会重新判定或修改历史。</p>
      <label>基准运行<select aria-label="基准运行" value={selectedLeftRunId} onChange={event => {
        ++diffRequest.current; setDiffLoading(false);
        setLeftRunId(event.target.value); setDiff(null); setDiffError('');
      }}>
        {state.runs.map(run => <option key={run.run_id} value={run.run_id}>{run.run_id}</option>)}
      </select></label>
      <label>对比运行<select aria-label="对比运行" value={selectedRightRunId} onChange={event => {
        ++diffRequest.current; setDiffLoading(false);
        setRightRunId(event.target.value); setDiff(null); setDiffError('');
      }}>
        {state.runs.map(run => <option key={run.run_id} value={run.run_id}>{run.run_id}</option>)}
      </select></label>
      <Button disabled={selectedLeftRunId === selectedRightRunId} loading={diffLoading} onClick={() => void loadDiff()}>读取差异</Button>
      {diffError && <Alert type="error" message={diffError} />}
      {diff && <div><p>标准版本相同：{String(diff.spec_version_equal)}；策略版本相同：{String(diff.policy_version_equal)}</p>
        <p>输入变化范围：{diff.input.input_change_scope.join('、') || '无'}；项级计数：新增 {diff.counts[0]}、移除 {diff.counts[1]}、变化 {diff.counts[2]}、未变 {diff.counts[3]}、歧义 {diff.counts[4]}</p>
        <details><summary>查看记录、项级差异及两侧状态与原因</summary><pre>{JSON.stringify(diff, null, 2)}</pre></details>
      </div>}
    </section>}
    {state.notice && <Alert type="info" message={state.notice} />}
    {state.listPhase === 'ready' && state.runs.length > 0 && <label>
      选择判定运行
      <select aria-label="选择判定运行" value={state.selectedRunId ?? ''}
        onChange={event => { if (event.target.value) dispatch({ type: 'SELECT', runId: event.target.value }); }}>
        <option value="" disabled>请选择一次运行</option>
        {state.runs.map(run => <option key={run.run_id} value={run.run_id}>
          {run.run_id} · {run.is_current ? '读时当前' : '历史'} · {statusText(run.status, ['ok', 'blocked'])}
        </option>)}
      </select>
    </label>}
    {state.detailPhase === 'loading' && <p role="status">正在读取所选运行……</p>}
    {state.detailPhase === 'error' && <Alert type="error" message={state.detailError} />}
    {state.listPhase === 'ready' && state.runs.length > 0 && state.selectedRunId === null && <Tag>请选择运行后查看详情</Tag>}
    {state.detailPhase === 'ready' && state.detail && <RunDetail detail={state.detail} />}
  </Card>;
}
