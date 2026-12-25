import { Alert, Button, Card, Space, Tag } from 'antd';
import type { ReviewModelCandidate, ReviewModelCandidates } from './types';
import { splitHighlightSegments } from './modelConfirmLogic';

function highlighted(text: string, match: string) {
  return <>{splitHighlightSegments(text, match).map((segment, index) => segment.highlighted
    ? <mark key={index}>{segment.text}</mark> : <span key={index}>{segment.text}</span>)}</>;
}

export default function ModelConfirmPanel({ data, busy, choose }: {
  data: ReviewModelCandidates; busy: boolean; choose: (candidate: ReviewModelCandidate) => void;
}) {
  return <section aria-label="型号候选与门禁提示">
    {data.recognition_status === 'empty_catalog' && <Alert type="warning" showIcon message="型号目录为空"
      description="当前没有已登记的型号，系统不会自动确认型号；请先登记实际型号和生效日期。" />}
    <h3>型号候选（仅供人工选择）</h3>
    <Space align="start" wrap>{data.candidates.map((candidate, index) => <Card key={`${candidate.model_id}-${index}`} size="small" title={`${candidate.model_code} · ${candidate.name}`}>
      <p>目标表：{candidate.target_sheet || '未绑定'} · 置信度：{candidate.confidence.toFixed(2)} · 层级：{candidate.level} · 来源页：{candidate.source_page_no}</p>
      <p>{highlighted(candidate.evidence_snippet, candidate.matched_text)}</p>
      <Button disabled={busy || !candidate.model_id || !candidate.target_sheet}
        onClick={() => choose(candidate)}>选用此候选</Button>
      {index === 0 && <Tag color="blue">优先参考</Tag>}
    </Card>)}</Space>
    <Alert className="panel-alert" type={data.gate_reasons.length ? 'warning' : 'success'} showIcon
      message="待处理门禁提示" description={data.gate_reasons.length
        ? <ul>{data.gate_reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>
        : '当前没有未处理的型号或数据确认门禁。质量判定仍以标准完整性为准。'} />
  </section>;
}
