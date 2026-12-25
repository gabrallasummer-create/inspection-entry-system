import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Input } from 'antd';
import { ApiError, errorText, getManualFields, getSessionSnapshot, saveManualField } from './api';
import { sameManualUploadSession } from './manualScan';
import type { ManualScanDraft } from './manualScan';
import { addUnresolved, boxFromPoints, manualReloadNotice, resolveUnresolved } from './manualFields';
import type { ManualBox, ManualField, ManualFieldInput, ManualFieldList } from './manualFields';
import ManualCandidatePanel from './ManualCandidatePanel';

interface Pending { fieldId: string | null; revision: number; value: ManualFieldInput; key: string }
interface Point { x: number; y: number }

export default function ManualFieldsPanel({ draft }: { draft: ManualScanDraft }) {
  const [list, setList] = useState<ManualFieldList | null>(null);
  const [imageReady, setImageReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [note, setNote] = useState('');
  const [name, setName] = useState('');
  const [value, setValue] = useState('');
  const [unit, setUnit] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [box, setBox] = useState<ManualBox | null>(null);
  const [dragBox, setDragBox] = useState<ManualBox | null>(null);
  const [drawing, setDrawing] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [unresolved, setUnresolved] = useState<string[]>([]);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const stage = useRef<HTMLDivElement>(null);
  const start = useRef<Point | null>(null);
  const live = useRef(true);
  const lifetime = useRef(0);
  const busyRef = useRef(false);
  const requestVersion = useRef(0);
  const expected = useRef(getSessionSnapshot()).current;
  const valid = () => live.current && sameManualUploadSession(expected, getSessionSnapshot());

  useEffect(() => {
    live.current = true;
    const current = lifetime.current;
    const request = ++requestVersion.current;
    void getManualFields(draft, expected).then(data => {
      if (valid() && current === lifetime.current && request === requestVersion.current) setList(data);
    }).catch(err => {
      if (valid() && current === lifetime.current && request === requestVersion.current) { setError(errorText(err)); setNeedsRefresh(true); }
    });
    return () => { live.current = false; lifetime.current += 1; };
    // The parent remounts this panel for each draft/session.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function point(event: React.PointerEvent<HTMLDivElement>): Point | null {
    const rect = stage.current?.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) return null;
    return { x: (event.clientX - rect.left) * draft.width / rect.width,
      y: (event.clientY - rect.top) * draft.height / rect.height };
  }
  const locked = busy || pending !== null || needsRefresh || !list;
  function pointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (locked || !imageReady || event.button !== 0) return;
    const position = point(event);
    if (!position) return;
    start.current = position; setDrawing(true);
    event.currentTarget.setPointerCapture(event.pointerId);
    setDragBox(null);
  }
  function pointerMove(event: React.PointerEvent<HTMLDivElement>) {
    if (!start.current) return;
    const position = point(event);
    if (position) setDragBox(boxFromPoints(start.current.x, start.current.y, position.x, position.y, draft.width, draft.height));
  }
  function pointerEnd(event: React.PointerEvent<HTMLDivElement>) {
    if (!start.current) return;
    const position = point(event);
    const result = position && boxFromPoints(start.current.x, start.current.y, position.x, position.y, draft.width, draft.height);
    start.current = null; setDragBox(null); setDrawing(false);
    if (result) setBox(result);
  }
  function reset() { setSelectedId(null); setName(''); setValue(''); setUnit(''); setBox(null); setNote(''); }
  function choose(field: ManualField) {
    if (locked) return;
    setSelectedId(field.field_id); setName(field.name); setValue(field.value ?? ''); setUnit(field.unit ?? '');
    setBox(field.bbox); setNote('');
  }
  async function reload() {
    if (busyRef.current || !valid()) return;
    const current = lifetime.current;
    const hadPending = pending !== null || unresolved.length > 0;
    ++requestVersion.current;
    busyRef.current = true; setBusy(true); setError('');
    try {
      const fresh = await getManualFields(draft, expected);
      if (valid() && current === lifetime.current) {
        setList(fresh); setPending(null); setNeedsRefresh(false); reset();
        setNote(manualReloadNotice(hadPending));
      }
    } catch (err) { if (valid() && current === lifetime.current) { setError(errorText(err)); setNeedsRefresh(true); } }
    finally { busyRef.current = false; if (valid() && current === lifetime.current) setBusy(false); }
  }
  async function save() {
    if (busyRef.current || !valid() || !list || needsRefresh) return;
    const attempt = pending ?? (box && name.trim() ? {
      fieldId: selectedId, revision: list.revision,
      value: { name, value: value === '' ? null : value, unit: unit === '' ? null : unit, bbox: box },
      key: crypto.randomUUID(),
    } : null);
    if (!attempt) { setError('请填写字段名称，并在原图上框选位置。'); return; }
    if ((attempt.value.value !== null && !attempt.value.value.trim()) ||
      (attempt.value.unit !== null && !attempt.value.unit.trim())) { setError('结果或单位请填写内容，或者留空。'); return; }
    const current = lifetime.current;
    ++requestVersion.current;
    setPending(attempt); busyRef.current = true; setBusy(true); setError(''); setNote('');
    let confirmed = false;
    try {
      await saveManualField(draft, attempt.fieldId, attempt.revision, attempt.value, attempt.key, expected);
      if (!valid() || current !== lifetime.current) return;
      confirmed = true;
      setUnresolved(previous => resolveUnresolved(previous, attempt.key));
      // A receipt may be a replay while a later edit exists; always reload authoritative state.
      const fresh = await getManualFields(draft, expected);
      if (valid() && current === lifetime.current) {
        setList(fresh); setPending(null); setNeedsRefresh(false); reset(); setNote('已保存人工字段，请继续核对。');
      }
    } catch (err) {
      if (valid() && current === lifetime.current) {
        if (confirmed) {
          setPending(null); setNeedsRefresh(true);
          setError('保存已确认，但字段列表读取失败，请重新读取。');
        } else if (err instanceof ApiError && err.code === 'MANUAL_REVISION_CONFLICT') {
          setPending(null); setNeedsRefresh(true);
          setError('草稿已被修改，请重新读取并核对后再保存。');
        } else {
          setUnresolved(previous => addUnresolved(previous, attempt.key));
          setError(`${errorText(err)} 保存结果可能未知；建议先点击“重试相同保存”。重新读取后不再提供该请求的重试，且先前请求仍可能稍后完成。`);
        }
      }
    } finally { busyRef.current = false; if (valid() && current === lifetime.current) setBusy(false); }
  }
  const activeBox = dragBox ?? box;
  return <section className="manual-fields" aria-label="人工字段录入">
    <p>在原图拖动框选位置，然后输入人工读取的字段。所有结果均待核对，未判定、未写入 WPS。</p>
    <div className="manual-image-stage" ref={stage} onPointerDown={pointerDown} onPointerMove={pointerMove}
      onPointerUp={pointerEnd} onPointerCancel={() => { start.current = null; setDragBox(null); setDrawing(false); }}>
      <img src={draft.image_url} alt="人工扫描草稿原图" draggable={false}
        onLoad={event => {
          const matches = event.currentTarget.naturalWidth === draft.width && event.currentTarget.naturalHeight === draft.height;
          setImageReady(matches);
          if (!matches) setError('原图尺寸与草稿不一致，不能框选。');
        }}
        onError={() => { setImageReady(false); setError('原图无法读取，不能框选。'); }} />
      {activeBox && <div className="manual-selection" aria-label="当前选区" style={{left: `${100 * activeBox.x / draft.width}%`,
        top: `${100 * activeBox.y / draft.height}%`, width: `${100 * activeBox.width / draft.width}%`,
        height: `${100 * activeBox.height / draft.height}%`}} />}
    </div>
    <p className="panel-hint">{imageReady ? (box ? `已框选：${box.x.toFixed(1)}, ${box.y.toFixed(1)}，${box.width.toFixed(1)} × ${box.height.toFixed(1)}` : '请在原图上拖动框选。') : '正在校验原图尺寸；未通过时不能框选。'}</p>
    <div className="manual-field-form">
      <label>字段名称<Input aria-label="字段名称" value={name} maxLength={128} disabled={locked} onChange={e => setName(e.target.value)} /></label>
      <label>结果（可留空）<Input aria-label="结果（可留空）" value={value} maxLength={512} disabled={locked} onChange={e => setValue(e.target.value)} /></label>
      <label>单位（可留空）<Input aria-label="单位（可留空）" value={unit} maxLength={32} disabled={locked} onChange={e => setUnit(e.target.value)} /></label>
    </div>
    <div className="manual-scan-controls">
      <Button type="primary" loading={busy} disabled={needsRefresh || !list || (!pending && !imageReady)} onClick={() => void save()}>{pending ? '重试相同保存' : selectedId ? '保存修改' : '新增字段'}</Button>
      <Button disabled={locked} onClick={reset}>新建字段</Button>
      <Button disabled={busy} onClick={() => void reload()}>重新读取字段</Button>
    </div>
    {unresolved.length > 0 && <Alert className="panel-alert" type="warning" showIcon
      message="存在结果未确认的保存请求"
      description="先前请求可能稍后完成；重新读取只是当时的状态。若已重新读取，本页面不再提供原请求重试；后续保存可能发生版本冲突，请仔细核对。" />}
    {error && <Alert className="panel-alert" type="error" showIcon message="字段操作未确认" description={error} />}
    {note && <Alert className="panel-alert" type="info" showIcon message={note} />}
    <h3>人工字段（{list?.fields.length ?? 0}）</h3>
    {list && <p className="panel-hint">当前版本 {list.revision}；点击字段可查看位置并修改。</p>}
    <ul className="manual-field-list">{list?.fields.map(field => <li key={field.field_id}>
      <button type="button" disabled={locked} onClick={() => choose(field)}>{field.name}：{field.value ?? '未提供'} {field.unit ?? ''}</button>
    </li>)}</ul>
    {list && !locked && unresolved.length === 0 && !name && !value && !unit && !box && !drawing &&
      <ManualCandidatePanel key={`${draft.draft_id}-${list.revision}`} draft={draft} list={list} />}
  </section>;
}
