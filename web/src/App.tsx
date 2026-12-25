import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { Alert, Button, Card, Tag } from 'antd';
import { errorText, getBatch, getDocuments, getFields, getPages, getSession, getSessionSnapshot, subscribeSession } from './api';
import type { BatchDetail, DocumentView, FieldView, PageView, SessionRole, UploadResponse } from './types';
import AuditLogsPanel from './AuditLogsPanel';
import { workspaceAccess } from './sessionRole';
import DetectionSearch from './DetectionSearch';
import UploadPanel from './UploadPanel';
import ManualScanPanel from './ManualScanPanel';
import EvidenceView from './EvidenceView';
import ExcelAutofillPanel from './ExcelAutofillPanel';
import FieldTable from './FieldTable';
import SessionPanel from './SessionPanel';
import { batchLinkTarget } from './batchLink';
import JudgmentPanel from './JudgmentPanel';
import ReviewPanel from './ReviewPanel';
import BatchListPanel from './BatchListPanel';

type Connection = 'checking' | 'connected' | 'unavailable';
const worksheets = ['TG8L-D · 500', 'TG8L-D · 350', 'TN10-C4 · 500', 'TN10-C4 · 450'];

export default function App() {
  const session = useSyncExternalStore(subscribeSession, getSessionSnapshot, getSessionSnapshot);
  useEffect(() => {
    const timer = window.setTimeout(() => { void getSession(); }, 0);
    return () => { window.clearTimeout(timer); };
  }, []);
  return <><SessionPanel session={session} />
    <InspectionWorkspace key={session.generation} role={session.role}
      signedIn={session.phase === 'authenticated'} />
  </>;
}

function InspectionWorkspace({ role, signedIn }: { role: SessionRole | null; signedIn: boolean }) {
  const access = workspaceAccess(role);
  const authorized = access !== 'restricted';
  const [connection, setConnection] = useState<Connection>('checking');
  const [ocrEngine, setOcrEngine] = useState('');
  const [traceId, setTraceId] = useState('');
  const activeRequest = useRef<AbortController | null>(null);
  const check = useCallback(async () => {
    activeRequest.current?.abort();
    const controller = new AbortController();
    activeRequest.current = controller;
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch('/readyz', { signal: controller.signal });
      const body: unknown = await response.json();
      if (!response.ok || typeof body !== 'object' || body === null
          || !('status' in body) || body.status !== 'ready') {
        throw new Error('Service is not ready');
      }
      if (activeRequest.current === controller) {
        setConnection('connected');
        const integrations = 'integrations' in body && typeof body.integrations === 'object' && body.integrations !== null
          ? (body.integrations as Record<string, unknown>) : null;
        setOcrEngine(typeof integrations?.ocr === 'string' ? integrations.ocr : '');
        setTraceId(response.headers.get('x-trace-id') ?? '');
      }
    } catch {
      if (activeRequest.current === controller) setConnection('unavailable');
    } finally {
      window.clearTimeout(timeout);
    }
  }, []);

  useEffect(() => {
    // Deferred one tick: an effect must not set state synchronously, and the
    // probe resolves after the await below, so scheduling keeps mount cheap.
    const timer = window.setTimeout(() => { void check(); }, 0);
    return () => {
      window.clearTimeout(timer);
      activeRequest.current?.abort();
      activeRequest.current = null;
    };
  }, [check]);

  const [batch, setBatch] = useState<BatchDetail | null>(null);
  const [documents, setDocuments] = useState<DocumentView[]>([]);
  const [pages, setPages] = useState<PageView[]>([]);
  const [pageIndex, setPageIndex] = useState(0);
  const [fields, setFields] = useState<FieldView[]>([]);
  const [selectedFieldId, setSelectedFieldId] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reviewRevision, setReviewRevision] = useState(0);

  const batchRequest = useRef(0);
  const openedFromLink = useRef(false);
  const clearBatch = useCallback(() => {
    setBatch(null);
    setLoadError(null);
    setFields([]);
    setSelectedFieldId(null);
    setPages([]);
    setDocuments([]);
    setPageIndex(0);
  }, []);
  const loadBatch = useCallback(async (batchId: string, fromLink = false) => {
    openedFromLink.current = fromLink;
    const request = ++batchRequest.current;
    clearBatch();
    try {
      const detail = await getBatch(batchId);
      if (request !== batchRequest.current) return;
      const [docs, pageList] = await Promise.all([getDocuments(batchId), getPages(batchId)]);
      if (request !== batchRequest.current) return;
      setBatch(detail);
      setDocuments(docs);
      setPages(pageList);
    } catch (err) {
      if (request !== batchRequest.current) return;
      setBatch(null);
      setLoadError(errorText(err));
    }
  }, [clearBatch]);

  useEffect(() => {
    if (!authorized) return;
    const openLinkedBatch = () => {
      const batchId = batchLinkTarget(window.location.hash);
      if (batchId !== null) {
        void loadBatch(batchId, true);
      } else if (openedFromLink.current) {
        openedFromLink.current = false;
        ++batchRequest.current;
        clearBatch();
      }
    };
    const timer = window.setTimeout(openLinkedBatch, 0);
    window.addEventListener('hashchange', openLinkedBatch);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener('hashchange', openLinkedBatch);
    };
  }, [authorized, clearBatch, loadBatch]);

  const handleUploaded = useCallback((response: UploadResponse) => {
    if (response.batch_id) void loadBatch(response.batch_id);
    else {
      ++batchRequest.current;
      clearBatch();
    }
  }, [clearBatch, loadBatch]);

  const handlePageIndexChange = useCallback((index: number) => {
    setPageIndex(index);
    setFields([]);
    setSelectedFieldId(null);
  }, []);

  useEffect(() => {
    if (!batch) return;
    const page = pages[pageIndex];
    if (!page) return;
    let cancelled = false;
    void (async () => {
      try {
        const list = await getFields(batch.batch_id, page.page_no);
        if (!cancelled) setFields(list);
      } catch (err) {
        if (!cancelled) setLoadError(errorText(err));
      }
    })();
    return () => { cancelled = true; };
  }, [batch, pages, pageIndex, reviewRevision]);

  const realOcr = Boolean(
    ocrEngine && !ocrEngine.startsWith('synthetic-mock') && ocrEngine !== 'not_implemented' && ocrEngine !== 'not_checked',
  );
  const ocrTag = realOcr ? '离线真实 OCR（支持 PDF / PNG / JPG）' : '模拟识别 / 合成演示';

  return (
    <div className="app-shell">
      <header className="topbar">
        <a className="brand" href="/" aria-label="检测数据录入系统首页">
          <span className="brand-mark" aria-hidden="true">检</span>
          <span>检测数据录入系统</span>
        </a>
        <div className="topbar-tags">
          <Tag bordered={false} color={realOcr ? 'green' : 'orange'}>{ocrTag}</Tag>
          <Tag bordered={false}>本地预览</Tag>
          <Tag bordered={false} color="blue">人工校对</Tag>
        </div>
      </header>

      <div className="demo-banner" role="note">
        {realOcr ? (
          <>当前已启用 <b>{ocrTag}</b>（<code>{ocrEngine}</code>）：可直接上传真实扫描 <b>PDF、PNG 或 JPG</b>，
          识别结果会保留原图坐标与置信度，经人工复核与确认后留审计；质量判定与写入状态分别记录。</>
        ) : (
          <>本单元为<b>模拟识别 / 合成演示</b>：只接受已注册的合成 PNG 演示页，识别结果来自 mock provider，
          <b>不是真实 OCR 判定</b>；人工校对与数据确认会留审计，质量判定和写入状态分别记录。</>
        )}
      </div>

      <main>
        <div className="intro">
          <div className="eyebrow">亿纬包装 · 首批接入</div>
          <h1>让每一条检测记录<br />都有据可查。</h1>
          <p>从纸面记录到协作表格，逐步建立清晰、可复核的数据录入流程。</p>
        </div>
        <section className="status-grid" aria-label="系统准备情况">
          <Card className="connection-card">
            <div className="card-label">服务连接</div>
            <div role="status" aria-live="polite" className="connection-status">
              <span className={`status-dot ${connection}`} />
              <h2>{connection === 'connected' ? '基础服务已就绪'
                : connection === 'checking' ? '正在检查连接' : '暂时无法连接'}</h2>
            </div>
            <p>{connection === 'connected' ? '页面与服务已连通，可以继续后续功能建设。'
              : connection === 'checking' ? '正在确认本地服务的运行状态。'
              : '与服务断开连接。请确认本地服务已启动，再重新检查。'}</p>
            <Button onClick={() => { setConnection('checking'); setTraceId(''); void check(); }}
              loading={connection === 'checking'}>
              重新检查
            </Button>
            {traceId && <details className="trace-details"><summary>查看本次检查编号</summary>
              <code>{traceId}</code></details>}
          </Card>
          <Card>
            <div className="card-label">当前建设阶段</div>
            <h2>上传、证据追溯与人工校对</h2>
            <p>首批覆盖四张亿纬包装工作表；当前为 mock 演示，尚非真实目标表验收。</p>
            <div className="sheet-tags">{worksheets.map((name) => <Tag key={name}>{name}</Tag>)}</div>
          </Card>
        </section>

        {access === 'restricted' && (
          <Alert className="panel-alert" type="info" showIcon
            message={signedIn ? '工作台访问受限' : '工作台需要登录'}
            description={signedIn ? '请在登录状态面板确认角色授权。' : '登录并确认角色后可使用工作台。'} />
        )}
        {access === 'readonly' && (
          <Alert className="panel-alert" type="info" showIcon message="只读模式"
            description="可查询获授权的检测记录和审计日志。上传、人工复核、标准维护及写回入口已停用。" />
        )}
        {access === 'write' && <UploadPanel onUploaded={handleUploaded} realOcr={realOcr} />}
        {access === 'write' && <ManualScanPanel />}
        {authorized && <DetectionSearch openBatch={loadBatch} />}
        {authorized && <BatchListPanel openBatch={batchId => {
          window.location.hash = `batch=${encodeURIComponent(batchId)}`;
          void loadBatch(batchId);
        }} />}
        {role && <AuditLogsPanel />}

        {loadError && (
          <Alert className="panel-alert" type="error" showIcon
            message="读取失败（未以空列表或成功提示掩盖）" description={loadError} />
        )}

        {batch && (
          <Card className="batch-panel" title={<span className="panel-title">批次只读信息 <Tag bordered={false} color={realOcr ? 'green' : 'orange'}>{ocrTag}</Tag></span>}>
            <div className="result-row"><span>批次号</span><code>{batch.batch_id}</code></div>
            <div className="result-row"><span>状态</span><code>{batch.status} / {batch.status_label}</code></div>
            <div className="result-row"><span>检测日期</span><span>{batch.detection_date ?? '—'}（{batch.detection_date_source ?? '—'}）</span></div>
            <div className="result-row"><span>页数 / 文档数</span><span>{batch.page_count} / {documents.length}</span></div>
            <div className="result-row"><span>上传主体</span><code>{batch.uploaded_by}</code></div>
            <div className="result-row"><span>摘要协议</span><code>{batch.digest_protocol}</code></div>
            {batch.status === 'failed' && (
              <Alert className="panel-alert" type="error" showIcon
                message="编排失败"
                description={`处理失败（阶段：${batch.failed_stage ?? '未知'}）：${batch.failure_reason ?? '未给出原因'}。本页不提供自动恢复，也不提供重试入口。`} />
            )}
            <details className="trace-details"><summary>查看批次追踪编号</summary>
              <code>{batch.trace_id}</code></details>
          </Card>
        )}

        {access === 'write' && batch && <ExcelAutofillPanel key={`excel-${batch.batch_id}`} batchId={batch.batch_id} />}
        {access === 'write' && batch && <ReviewPanel key={batch.batch_id} batchId={batch.batch_id}
          onChanged={review => {
            setBatch(current => current?.batch_id === review.batch_id ? { ...current,
              detection_date: review.detection_date,
              detection_date_source: review.identity.model_id ? 'manual' : current.detection_date_source,
            } : current);
            setReviewRevision(previous => previous + 1);
          }} />}
        {authorized && batch && <JudgmentPanel key={`${batch.batch_id}-${reviewRevision}`} batchId={batch.batch_id} />}

        <EvidenceView
          batchId={batch?.batch_id ?? ''}
          pages={pages}
          pageIndex={pageIndex}
          fields={fields}
          selectedFieldId={selectedFieldId}
          onPageIndexChange={handlePageIndexChange}
        >
          <FieldTable fields={fields} pageNo={pages[pageIndex]?.page_no ?? null}
            selectedFieldId={selectedFieldId} onSelectField={setSelectedFieldId} />
        </EvidenceView>

        <p className="footnote">
          检测数据录入与质量放行分别记录。编排完成（done）不等于质量放行；待复核、缺模板、未知型号与不可定位都会明确展示。
        </p>
      </main>
      <footer>检测数据治理 · 人工校对与证据追溯（{ocrTag}）</footer>
    </div>
  );
}
