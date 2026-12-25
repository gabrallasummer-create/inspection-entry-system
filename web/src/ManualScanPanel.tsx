import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Card, Input } from 'antd';
import { createManualScan, errorText, getManualScan, getSessionSnapshot } from './api';
import { manualImageDigest, sameManualUploadSession } from './manualScan';
import type { ManualScanDraft } from './manualScan';
import ManualFieldsPanel from './ManualFieldsPanel';

interface Pending { file: File; key: string }

export default function ManualScanPanel() {
  const [pending, setPending] = useState<Pending | null>(null);
  const [draft, setDraft] = useState<ManualScanDraft | null>(null);
  const [draftId, setDraftId] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const live = useRef(true);
  const lifetime = useRef(0);
  const busyRef = useRef(false);
  useEffect(() => { live.current = true; return () => { live.current = false; lifetime.current += 1; }; }, []);

  function select(file: File | undefined) {
    if (busyRef.current) return;
    setError('');
    setDraft(null);
    if (!file) { setPending(null); return; }
    if (!file.name.toLowerCase().endsWith('.png') || file.size === 0 || file.size > 8_000_000) {
      setPending(null);
      setError('请选择不超过 8 MB 的单张 PNG 图片。');
      return;
    }
    setPending({ file, key: crypto.randomUUID() });
  }

  async function upload() {
    if (!pending || busyRef.current) return;
    const expected = getSessionSnapshot();
    const activeLifetime = lifetime.current;
    const valid = () => live.current && lifetime.current === activeLifetime
      && sameManualUploadSession(expected, getSessionSnapshot());
    busyRef.current = true; setBusy(true); setError('');
    try {
      const sha = await manualImageDigest(
        () => pending.file.arrayBuffer(), bytes => crypto.subtle.digest('SHA-256', bytes), valid,
      );
      if (sha === null || !valid()) return;
      const saved = await createManualScan(pending.file, pending.key, sha, expected);
      if (valid()) { setDraft(saved); setDraftId(saved.draft_id); setPending(null); }
    } catch (err) { if (valid()) setError(errorText(err)); }
    finally { busyRef.current = false; if (valid()) setBusy(false); }
  }

  async function open() {
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setError(''); setDraft(null);
    try {
      const result = await getManualScan(draftId.trim());
      if (live.current) { setDraft(result); setPending(null); }
    } catch (err) { if (live.current) setError(errorText(err)); }
    finally { busyRef.current = false; if (live.current) setBusy(false); }
  }

  return <Card className="manual-scan-panel" title="人工扫描草稿">
    <p>选择已经转正的单张 PNG，保存后可在此查看原图。草稿尚未识别、判定或写入 WPS。</p>
    <div className="manual-scan-controls">
      <label>选择 PNG 图片 <input aria-label="选择 PNG 图片" type="file" accept="image/png,.png"
        disabled={busy} onChange={event => { select(event.currentTarget.files?.[0]); event.currentTarget.value = ''; }} /></label>
      <Button type="primary" disabled={!pending || busy} loading={busy} onClick={() => void upload()}>
        保存草稿
      </Button>
    </div>
    {pending && <p className="panel-hint">已选择 {pending.file.name}；保存未确认时，请在此页面再次点击保存；离开页面后无法使用本次重试。</p>}
    <div className="manual-scan-controls">
      <label htmlFor="manual-scan-id">打开已有草稿</label>
      <Input id="manual-scan-id" value={draftId} maxLength={32} disabled={busy}
        onChange={event => setDraftId(event.target.value)} placeholder="输入草稿编号" />
      <Button disabled={busy || !draftId.trim()} onClick={() => void open()}>打开草稿</Button>
    </div>
    {error && <Alert type="error" showIcon className="panel-alert" message="操作未确认" description={error} />}
    {draft && <div className="manual-scan-preview">
      <p>草稿编号：<code>{draft.draft_id}</code> · 未判定 · 未写入 WPS</p>
      <p className="panel-hint">请保留草稿编号，以便稍后重新打开。图片大小：{draft.width} × {draft.height}。</p>
      <ManualFieldsPanel key={`${draft.draft_id}-${draft.source_sha256}`} draft={draft} />
    </div>}
  </Card>;
}
