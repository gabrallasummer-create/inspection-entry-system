import { useState } from 'react';
import { Alert, Button, Card, Checkbox, Input } from 'antd';
import {
  errorText, findDetectionOverLimit, getDetectionCapability, getDetectionFailureRanking,
  getDetectionModelSummary, getDetectionSpc, searchDetectionResults,
} from './api';
import type {
  DetectionCapability, DetectionFailureRanking, DetectionModelSummary, DetectionOverLimit, DetectionResults,
} from './api';

import type { DetectionSpc, DetectionSpcInput } from './types';

const example = '2026-09-01 至 2026-09-30 的不合格检测记录';
const overLimitExample = '把 2026-09-20 批次里 A03 项超差的记录列出来。';
const percent = new Intl.NumberFormat('zh-CN', {style: 'percent', maximumFractionDigits: 1});
const labels: Record<string, string> = {
  pass: '合格',
  fail: '不合格',
  not_judged: '未判定',
  pending_review: '待复核',
};

const capabilityNumber = new Intl.NumberFormat('zh-CN', {
  notation: 'scientific', maximumSignificantDigits: 6,
});
const capabilityRegular = new Intl.NumberFormat('zh-CN', {
  maximumSignificantDigits: 6, useGrouping: false,
});

function CapabilityValue({ value }: { value: string | null }) {
  if (value === null) return <span>—</span>;
  const numeric = Number(value);
  const magnitude = Math.abs(numeric);
  const formatter = magnitude !== 0 && (magnitude < 0.001 || magnitude >= 1_000_000)
    ? capabilityNumber : capabilityRegular;
  return <span title={value}>{formatter.format(numeric)}</span>;
}

function CapabilityResults({ result, modelCode }: { result: DetectionCapability; modelCode: string }) {
  return (
    <section className="detection-capability" aria-label="过程能力">
      <h4>型号 {modelCode} 的过程能力</h4>
      <p>按所查日期统计合格和不合格的有效实测点。Pp、Ppk 使用整体标准差。</p>
      {result.series.length === 0 && <p role="status">暂无可计算的实测点。</p>}
      {result.excluded_items > 0 && <p>在支持的区间和单侧限值判定中，{result.excluded_items}
        {' '}条检测项因重复、区间读数或无法核对等原因未计入。</p>}
      {result.series.length > 0 && <ul className="detection-capability-list">
        {result.series.map(({ key, lower, upper, sample_count, below_reference_sample_size,
          mean, overall_sigma, pp, ppk }) => (
          <li key={JSON.stringify(key)}>
            <strong>{key.item_name || key.item_code}（{key.standard_kind === 'customer' ? '客户' : '内控'}）</strong>
            <div>标准 {key.spec_version} · {key.unit}</div>
            <div className="capability-revision" title={`标准摘要 ${key.spec_digest} · 判定策略 ${key.policy_version}`}>
              标准摘要 {key.spec_digest.slice(0, 12)} · 判定策略 {key.policy_version.slice(0, 12)}
            </div>
            <dl>
              <div><dt>样本数</dt><dd>{sample_count}</dd></div>
              <div><dt>下限</dt><dd>{lower ?? '—'}</dd></div>
              <div><dt>上限</dt><dd>{upper ?? '—'}</dd></div>
              <div><dt>均值</dt><dd><CapabilityValue value={mean} /></dd></div>
              <div><dt>整体标准差</dt><dd><CapabilityValue value={overall_sigma} /></dd></div>
              <div><dt>Pp</dt><dd><CapabilityValue value={pp} /></dd></div>
              <div><dt>Ppk</dt><dd><CapabilityValue value={ppk} /></dd></div>
            </dl>
            {below_reference_sample_size && <p>样本不足，仅供参考。</p>}
            {ppk === null && <p>至少需要两个实测点且标准差大于零，才能计算指数。</p>}
            {ppk !== null && pp === null && <p>单侧限值仅计算 Ppk。</p>}
          </li>
        ))}
      </ul>}
    </section>
  );
}

const spcRuleLabels = [
  '1 点离中心超过 3σ',
  '连续 9 点严格位于中心线同一侧',
  '连续 6 点严格递增或递减',
  '连续 14 点的相邻变化方向逐次交替',
  '连续 3 点中至少 2 点在同一侧且离中心超过 2σ',
  '连续 5 点中至少 4 点在同一侧且离中心超过 1σ',
  '连续 15 点离中心不超过 1σ',
  '连续 8 点离中心都超过 1σ，且上下两侧均有点',
];

const spcFields = [
  { field: 'modelCode', label: '型号编码', type: 'text', maxLength: 128 },
  { field: 'startDate', label: '检测开始日期', type: 'date' },
  { field: 'endDate', label: '检测结束日期', type: 'date' },
  { field: 'centerLine', label: '中心线', type: 'text', maxLength: 80 },
  { field: 'sigma', label: '标准差 σ', type: 'text', maxLength: 80 },
] as const;

function SpcResults({ result }: { result: DetectionSpc }) {
  return <div aria-label="SPC 试算结果">
    <p role="status">{result.series.length ? `已试算 ${result.series.length} 个序列。` : '暂无可试算的序列。'}</p>
    {result.excluded_items > 0 && <p>另有 {result.excluded_items} 项因重复、区间读数或无法核对等原因未计入。</p>}
    <ul className="detection-capability-list">
      {result.series.map(({ key, observation_count, missing_count, signals }) => (
        <li key={JSON.stringify(key)}>
          <strong>{key.item_name || key.item_code}（{key.standard_kind === 'customer' ? '客户' : '内控'}）</strong>
          <div>标准 {key.spec_version} · {key.unit}</div>
          <div className="capability-revision" title={`标准摘要 ${key.spec_digest} · 判定策略 ${key.policy_version}`}>
            标准摘要 {key.spec_digest.slice(0, 12)} · 判定策略 {key.policy_version.slice(0, 12)}
          </div>
          <p>观测点 {observation_count} · 空读数 {missing_count}</p>
          {signals.length ? <details className="spc-signals" open>
            <summary>{signals.length} 处命中</summary>
            <ul>
              {signals.map(signal => <li key={`${signal.rule}-${signal.point_index}`}>
                规则 {signal.rule} · 命中点索引 {signal.point_index} · 窗口 {signal.start_index} 至 {signal.end_index}
              </li>)}
            </ul>
          </details> : <p>未命中已启用的规则。</p>}
        </li>
      ))}
    </ul>
  </div>;
}

function SpcTrial() {
  const [input, setInput] = useState<DetectionSpcInput>({
    modelCode: '', startDate: '', endDate: '', centerLine: '', sigma: '',
    rules: spcRuleLabels.map((_, index) => index + 1),
  });
  const [result, setResult] = useState<DetectionSpc | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  function update(next: DetectionSpcInput) {
    setInput(next);
    setResult(null);
    setError('');
  }

  async function runTrial() {
    if (busy) return;
    setBusy(true);
    setResult(null);
    setError('');
    try {
      setResult(await getDetectionSpc(input));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return <section className="detection-spc" aria-labelledby="spc-title">
    <h3 id="spc-title">SPC 判异试算（可配置八大规则）</h3>
    <p id="spc-baseline">试算基线由人工输入，生产接入前仍须核实采样顺序与控制基线。中心线和标准差按各序列显示的单位分别应用。</p>
    <p>检测日期仅用于筛选。试算索引从 0 开始，按批次编号和记录键排列。</p>
    <form onSubmit={event => { event.preventDefault(); void runTrial(); }} aria-describedby="spc-baseline">
      <div className="spc-fields">
        {spcFields.map(({ field, label, type, ...limits }) => (
          <div key={field}>
            <label htmlFor={`spc-${field}`}>{label}</label>
            <Input id={`spc-${field}`} type={type} {...limits} value={input[field]} required disabled={busy}
              onChange={event => update({ ...input, [field]: event.target.value })} />
          </div>
        ))}
      </div>
      <fieldset className="spc-rules" disabled={busy}>
        <legend>启用规则</legend>
        {spcRuleLabels.map((label, index) => {
          const rule = index + 1;
          return <Checkbox key={rule} checked={input.rules.includes(rule)} disabled={busy}
            onChange={event => update({
              ...input,
              rules: event.target.checked ? [...input.rules, rule] : input.rules.filter(value => value !== rule),
            })}>{rule}．{label}</Checkbox>;
        })}
      </fieldset>
      <Button htmlType="submit" loading={busy} disabled={busy}>开始试算</Button>
    </form>
    {error && <Alert type="error" message={error} />}
    {result && <SpcResults result={result} />}
  </section>;
}

export default function DetectionSearch({ openBatch }: { openBatch: (id: string) => Promise<void> }) {
  const [question, setQuestion] = useState('');
  const [overLimitMode, setOverLimitMode] = useState(false);
  const [overLimit, setOverLimit] = useState<DetectionOverLimit | null>(null);
  const [results, setResults] = useState<DetectionResults | null>(null);
  const [submitted, setSubmitted] = useState('');
  const [page, setPage] = useState(1);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [opening, setOpening] = useState(false);
  const [ranking, setRanking] = useState<DetectionFailureRanking | null>(null);
  const [rankingBusy, setRankingBusy] = useState(false);
  const [rankingError, setRankingError] = useState('');
  const [modelCode, setModelCode] = useState<string | null>(null);
  const [modelGroups, setModelGroups] = useState<DetectionModelSummary[] | null>(null);
  const [modelsBusy, setModelsBusy] = useState(false);
  const [modelsError, setModelsError] = useState('');
  const [capability, setCapability] = useState<DetectionCapability | null>(null);
  const [capabilityBusy, setCapabilityBusy] = useState(false);
  const [capabilityError, setCapabilityError] = useState('');
  const busy = loading || rankingBusy || modelsBusy || capabilityBusy;

  async function search(text: string, nextPage: number, nextModel: string | null, fresh = false) {
    if (!text || busy) return;
    setLoading(true);
    setError('');
    if (fresh) {
      setResults(null);
      setModelGroups(null);
      setModelsError('');
    }
    if (fresh || nextModel !== modelCode) {
      setCapability(null);
      setCapabilityError('');
    }
    if (nextPage === 1) {
      setRanking(null);
      setRankingError('');
    }
    try {
      setResults(await searchDetectionResults(text, nextPage, nextModel));
      setModelCode(nextModel);
      setSubmitted(text);
      setPage(nextPage);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }

  function changeMode(next: boolean) {
    setOverLimitMode(next);
    setQuestion('');
    setError('');
    setResults(null);
    setOverLimit(null);
  }

  async function searchOverLimit(text: string) {
    if (!text || busy) return;
    setLoading(true);
    setError('');
    setOverLimit(null);
    try {
      setOverLimit(await findDetectionOverLimit(text));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }

  function showBatch(id: string) {
    setOpening(true);
    void openBatch(id).finally(() => setOpening(false));
  }

  async function rankFailures() {
    if (!submitted || busy) return;
    setRankingBusy(true);
    setRankingError('');
    setRanking(null);
    try {
      setRanking(await getDetectionFailureRanking(submitted, modelCode));
    } catch (err) {
      setRankingError(errorText(err));
    } finally {
      setRankingBusy(false);
    }
  }

  async function loadModelGroups() {
    if (!submitted || busy) return;
    setModelsBusy(true);
    setModelsError('');
    try {
      setModelGroups(await getDetectionModelSummary(submitted));
    } catch (err) {
      setModelsError(errorText(err));
    } finally {
      setModelsBusy(false);
    }
  }

  async function loadCapability() {
    if (!submitted || !modelCode || busy) return;
    setCapabilityBusy(true);
    setCapabilityError('');
    setCapability(null);
    try {
      setCapability(await getDetectionCapability(submitted, modelCode));
    } catch (err) {
      setCapabilityError(errorText(err));
    } finally {
      setCapabilityBusy(false);
    }
  }

  const summary = results?.summary;
  const judged = summary ? summary.passed + summary.failed : 0;
  return (
    <Card title="查询检测结果" className="batch-panel">
      <div role="group" aria-label="查询类型">
        <Button aria-pressed={!overLimitMode} disabled={busy}
          onClick={() => { if (overLimitMode) changeMode(false); }}>检测记录</Button>
        <Button aria-pressed={overLimitMode} disabled={busy}
          onClick={() => { if (!overLimitMode) changeMode(true); }}>项目超差</Button>
      </div>
      <form onSubmit={event => {
        event.preventDefault();
        if (overLimitMode) void searchOverLimit(question.trim());
        else void search(question.trim(), 1, null, true);
      }}>
        <label htmlFor="detection-question">{overLimitMode
          ? '输入检测日期和项目编码' : '输入检测日期范围和状态'}</label>
        <Input id="detection-question" value={question} maxLength={overLimitMode ? 280 : 128}
          placeholder={overLimitMode ? overLimitExample : example}
          onChange={event => setQuestion(event.target.value)} disabled={busy} />
        {overLimitMode
          ? <p>示例：{overLimitExample} 可在「批次」后填入完整批次编号，缩小到单个批次。</p>
          : <p>示例：{example}。支持全部、合格、不合格、待复核和未判定。</p>}
        <Button htmlType="submit" loading={loading} disabled={!question.trim() || busy}>查询</Button>
      </form>
      {error && <Alert type="error" message={error} />}
      {overLimit && <section className="detection-query-details" aria-label="项目超差结果">
        <h4>{overLimit.detection_date} · {overLimit.item_code}</h4>
        <p>{overLimit.batch_id ?? '当天本人全部批次'}</p>
        {overLimit.records.length === 0 && <p role="status">暂无可核对的超差记录。</p>}
        {overLimit.unmapped_items > 0 && <p>另有 {overLimit.unmapped_items}
          {' '}项数值超差候选无法核对标准，未计入结果。</p>}
        {overLimit.records.length > 0 && <ul>{overLimit.records.map(row => (
          <li key={JSON.stringify([row.batch_id, row.record_key, row.standard_kind, row.spec_version, row.item_name])}>
            {overLimit.batch_id === null && <>{row.batch_id} · </>}
            {row.record_key} · {row.item_name || overLimit.item_code}
            {' '}（{row.standard_kind === 'customer' ? '客户' : '内控'}标准 {row.spec_version}）
            <Button type="link" disabled={opening} onClick={() => showBatch(row.batch_id)}>打开批次</Button>
          </li>
        ))}</ul>}
      </section>}
      {results && (
        <>
          {summary && <section aria-label="日期范围汇总">
            <h4>{modelCode === null ? '日期范围汇总' : `型号 ${modelCode} 汇总`}</h4>
            <p>共 {summary.total} 条：合格 {summary.passed}，不合格 {summary.failed}，未判定 {summary.not_judged}。</p>
            <p>{judged ? `合格率 ${percent.format(summary.passed / judged)}（按 ${judged} 条已判定记录计算）。`
              : '暂无已判定记录，无法计算合格率。'}</p>
          </section>}
          <Button disabled={busy} loading={modelsBusy}
            onClick={() => void loadModelGroups()}>按型号查看</Button>
          {modelsError && <Alert type="error" message={modelsError} />}
          {modelGroups && <section aria-label="标准型号汇总">
            <h4>按判定标准所属型号</h4>
            {modelCode !== null && <Button disabled={busy}
              onClick={() => void search(submitted, 1, null)}>返回全部型号</Button>}
            {modelGroups.length > 0 ? <ul>{modelGroups.map(group => (
              <li key={group.model_code === null ? 'unlinked' : JSON.stringify(group.model_code)}>
                {group.model_code === null ? '未关联型号' : <Button type="link" disabled={busy}
                  aria-pressed={modelCode === group.model_code}
                  onClick={() => void search(submitted, 1, group.model_code)}>{group.model_code}</Button>}
                · 共 {group.total} 条，合格 {group.passed}，不合格 {group.failed}，未判定 {group.not_judged}
              </li>
            ))}</ul> : <p>所选日期内暂无判定记录。</p>}
          </section>}
          <Button disabled={busy} loading={rankingBusy}
            onClick={() => void rankFailures()}>查看不合格项排名</Button>
          {rankingError && <Alert type="error" message={rankingError} />}
          {ranking && <section aria-label="不合格项排名">
            <h4>{modelCode === null ? '所选日期内不合格项前 5 名' : `型号 ${modelCode} 不合格项前 5 名`}</h4>
            {ranking.items.length > 0 ? <ol>{ranking.items.map(item => (
              <li key={JSON.stringify([item.standard_kind, item.item_code, item.item_name])}>
                {item.item_name || item.item_code}（{item.standard_kind === 'customer' ? '客户' : '内控'}）
                · {item.count} 条记录
              </li>
            ))}</ol> : <p>暂无可排名的不合格项。</p>}
            {ranking.unmapped_failures > 0 && <p>另有 {ranking.unmapped_failures} 条次不合格
              无法核对标准快照，未计入排名。</p>}
          </section>}
          {modelCode !== null && <>
            <Button disabled={busy} loading={capabilityBusy}
              onClick={() => void loadCapability()}>查看过程能力</Button>
            {capabilityError && <Alert type="error" message={capabilityError} />}
            {capability && <CapabilityResults result={capability} modelCode={modelCode} />}
          </>}
          <p role="status">{results.records.length || page > 1
            ? `第 ${page} 页，共 ${results.records.length} 条本页记录。`
            : '未找到匹配的检测记录。'}</p>
          <ul>
            {results.records.map(row => (
              <li key={JSON.stringify([row.batch_id, row.record_key])}>
                {row.detection_date} · {row.record_key} · {labels[row.quality_status] ?? row.quality_status}
                {row.workflow_status === 'pending_review' && ' · 待复核'}
                <Button type="link" disabled={opening} onClick={() => showBatch(row.batch_id)}>打开批次</Button>
              </li>
            ))}
          </ul>
          {page > 1 && <Button disabled={busy} onClick={() => {
            void search(submitted, page - 1, modelCode);
          }}>上一页</Button>}
          {results.has_next && <Button disabled={busy} onClick={() => {
            void search(submitted, page + 1, modelCode);
          }}>下一页</Button>}
        </>
      )}
      <SpcTrial />
    </Card>
  );
}
