import { useRef, useState } from 'react';
import { Alert, Button, Card, Tag } from 'antd';
import { ApiError, errorText, fetchSyntheticBytes, listSyntheticPages, readAsBase64, uploadPages } from './api';
import type { SyntheticPageMeta, UploadResponse } from './types';

interface PendingPage {
  id: string;
  file_name: string;
  data_base64: string;
  byte_size: number;
  registered: boolean;
}

interface UploadPanelProps {
  onUploaded: (response: UploadResponse) => void;
  realOcr?: boolean;
}

const STATUS_TEXT: Record<string, string> = {
  uploaded: '处理中', preprocessing: '处理中', ocr: '处理中',
  reviewing: '待复核', done: '编排完成', failed: '失败',
};

function decodedBytes(base64: string): number {
  return Math.floor(base64.length * 3 / 4);
}

const OCR_MAX_WIDTH = 2200;
const OCR_MAX_SLICE_HEIGHT = 2400;
const OCR_MAX_SINGLE_PIXELS = 5_500_000;
const OCR_PAD_PX = 40;
const OCR_HEADER_REPEAT_PX = 180;

function canvasToPngBlob(canvas: HTMLCanvasElement): Promise<Blob> {
  return new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((out) => (out ? resolve(out) : reject(new Error('PNG 编码失败'))), 'image/png');
  });
}

async function prepareImageForOcr(file: File): Promise<{ fileName: string; blob: Blob }[]> {
  const baseName = file.name.replace(/\.(jpe?g|png)$/i, '');
  const singlePngName = `${baseName || file.name}.png`;
  const bitmap = typeof createImageBitmap === 'function'
    ? await createImageBitmap(file)
    : await new Promise<HTMLImageElement>((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('图片解码失败')); };
      img.src = url;
    });

  try {
    const srcW = bitmap.width;
    const srcH = bitmap.height;
    const scale = Math.min(1, OCR_MAX_WIDTH / Math.max(srcW, 1));
    const scaledW = Math.max(1, Math.round(srcW * scale));
    const scaledH = Math.max(1, Math.round(srcH * scale));
    const fitsSinglePage = scaledH <= OCR_MAX_SLICE_HEIGHT
      && scaledW * scaledH <= OCR_MAX_SINGLE_PIXELS;

    if (fitsSinglePage) {
      const canvas = document.createElement('canvas');
      canvas.width = scaledW + OCR_PAD_PX * 2;
      canvas.height = scaledH + OCR_PAD_PX * 2;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('浏览器不支持 Canvas 转码');
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(bitmap, 0, 0, srcW, srcH, OCR_PAD_PX, OCR_PAD_PX, scaledW, scaledH);
      return [{ fileName: singlePngName, blob: await canvasToPngBlob(canvas) }];
    }

    const maxBodyH = Math.min(
      OCR_MAX_SLICE_HEIGHT,
      Math.max(600, Math.floor(OCR_MAX_SINGLE_PIXELS / scaledW)),
    );
    const headerH = Math.min(OCR_HEADER_REPEAT_PX, Math.floor(scaledH * 0.25));
    const results: { fileName: string; blob: Blob }[] = [];
    let y = 0;
    let sliceIdx = 1;
    while (y < scaledH) {
      const includeHeader = sliceIdx > 1 && headerH > 0;
      const availH = includeHeader ? Math.max(400, maxBodyH - headerH) : maxBodyH;
      const bodyH = Math.min(availH, scaledH - y);
      const canvas = document.createElement('canvas');
      canvas.width = scaledW + OCR_PAD_PX * 2;
      canvas.height = (includeHeader ? headerH : 0) + bodyH + OCR_PAD_PX * 2;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('浏览器不支持 Canvas 切片');
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      let dstY = OCR_PAD_PX;
      if (includeHeader) {
        const srcHeaderH = Math.max(1, Math.round(headerH / scale));
        ctx.drawImage(bitmap, 0, 0, srcW, srcHeaderH, OCR_PAD_PX, dstY, scaledW, headerH);
        dstY += headerH;
      }
      const srcY = Math.round(y / scale);
      const srcSliceH = Math.max(1, Math.min(srcH - srcY, Math.round(bodyH / scale)));
      ctx.drawImage(bitmap, 0, srcY, srcW, srcSliceH, OCR_PAD_PX, dstY, scaledW, bodyH);
      results.push({
        fileName: `${baseName || file.name}-p${sliceIdx}.png`,
        blob: await canvasToPngBlob(canvas),
      });
      y += bodyH;
      sliceIdx += 1;
    }
    return results;
  } finally {
    if ('close' in bitmap && typeof bitmap.close === 'function') bitmap.close();
  }
}

export default function UploadPanel({ onUploaded, realOcr = false }: UploadPanelProps) {
  const [pages, setPages] = useState<PendingPage[]>([]);
  const [detectionDate, setDetectionDate] = useState('');
  const [loading, setLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<UploadResponse | null>(null);
  const fileInput = useRef<HTMLInputElement | null>(null);

  const loadSyntheticPages = async () => {
    setLoading(true);
    setError(null);
    try {
      const metas: SyntheticPageMeta[] = await listSyntheticPages();
      if (metas.length === 0) {
        setError('服务端没有登记任何合成演示页，无法演示上传。');
        return;
      }
      const loaded: PendingPage[] = [];
      for (const meta of metas) {
        const blob = await fetchSyntheticBytes(meta.key);
        const base64 = await readAsBase64(blob);
        loaded.push({
          id: `syn:${meta.key}`,
          file_name: meta.file_name,
          data_base64: base64,
          byte_size: decodedBytes(base64),
          registered: true,
        });
      }
      setPages(loaded);
      setResult(null);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  };

  const pickLocalFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setError(null);
    const loaded: PendingPage[] = [];
    try {
      for (const file of Array.from(files)) {
        const isImage = file.type === 'image/jpeg'
          || file.type === 'image/png'
          || /\.(jpe?g|png)$/i.test(file.name);
        if (realOcr && isImage) {
          const prepared = await prepareImageForOcr(file);
          for (const part of prepared) {
            const base64 = await readAsBase64(part.blob);
            loaded.push({
              id: `local:${part.fileName}:${part.blob.size}:${Date.now()}-${loaded.length}`,
              file_name: part.fileName,
              data_base64: base64,
              byte_size: decodedBytes(base64),
              registered: false,
            });
          }
          continue;
        }
        const base64 = await readAsBase64(file);
        loaded.push({
          id: `local:${file.name}:${file.size}:${Date.now()}-${loaded.length}`,
          file_name: file.name,
          data_base64: base64,
          byte_size: decodedBytes(base64),
          registered: false,
        });
      }
      setPages((prev) => [...prev, ...loaded]);
      setResult(null);
    } catch (err) {
      setError(errorText(err));
    }
  };

  const submit = async () => {
    setError(null);
    if (!detectionDate) {
      setError('请先填写检测日期：本单元要求显式输入，不会用今天代替。');
      return;
    }
    if (pages.length === 0) {
      setError('请先加载合成演示页，或选择本地文件后再上传。');
      return;
    }
    setUploading(true);
    try {
      const response = await uploadPages(
        detectionDate,
        pages.map((page) => ({ file_name: page.file_name, data_base64: page.data_base64 })),
      );
      setResult(response);
      onUploaded(response);
    } catch (err) {
      if (err instanceof ApiError && err.code === 'SYNTHETIC_FIXTURE_REQUIRED') {
        const names = pages.map((page) => page.file_name).join('、');
        setError(`本单元只接受已注册的合成演示页：${names} 未登记，已整批拒绝（未写入任何数据）。请使用『加载合成演示页』。`);
      } else {
        setError(errorText(err));
      }
      setResult(null);
    } finally {
      setUploading(false);
    }
  };

  return (
    <Card className="upload-panel" title={<span className="panel-title">上传入口 <Tag bordered={false} color={realOcr ? 'green' : 'orange'}>{realOcr ? '离线真实 OCR' : '模拟识别 / 合成演示'}</Tag></span>}>
      <div className="upload-controls">
        <Button type="primary" loading={loading} onClick={() => { void loadSyntheticPages(); }}>
          加载合成演示页
        </Button>
        <Button onClick={() => fileInput.current?.click()}>选择本地文件</Button>
        <input
          ref={fileInput}
          className="hidden-file-input"
          type="file"
          multiple
          accept=".pdf,.png,.jpg,.jpeg,.tif"
          onChange={(event) => { void pickLocalFiles(event.target.files); event.target.value = ''; }}
        />
        <label className="date-field">
          <span>检测日期（必填）</span>
          <input
            type="date"
            value={detectionDate}
            onChange={(event) => setDetectionDate(event.target.value)}
            onInput={(event) => setDetectionDate(event.currentTarget.value)}
          />
        </label>
        <Button disabled={pages.length === 0} loading={uploading} onClick={() => { void submit(); }}>
          上传（{pages.length} 页）
        </Button>
        <Button disabled={pages.length === 0} onClick={() => { setPages([]); setResult(null); }}>
          清空
        </Button>
      </div>

      <ul className="pending-list">
        {pages.map((page, index) => (
          <li key={page.id}>
            <span className="page-order">第 {index + 1} 页</span>
            <code>{page.file_name}</code>
            <span className="page-size">{page.byte_size} 字节</span>
            {page.registered
              ? <Tag bordered={false} color="green">已注册合成页</Tag>
              : <Tag bordered={false} color={realOcr ? 'blue' : undefined}>
                  {realOcr ? '本地扫描件（离线真实 OCR）' : '本地选择（由服务端校验合成页登记）'}
                </Tag>}
          </li>
        ))}
      </ul>
      {pages.length === 0 && (
        <p className="panel-hint">
          {realOcr
            ? '支持上传真实 PDF、PNG 或 JPG 扫描件（单份 PDF 或多页图片；JPG 将自动无损转为 PNG）。'
            : '尚未选择页面。本单元只接受已注册的合成 PNG 演示页。'}
        </p>
      )}

      {error && <Alert className="panel-alert" type="error" showIcon message="上传未成功" description={error} />}

      {result && (
        <div className="upload-result">
          <div className="result-row">
            <span>批次号</span><code>{result.batch_id ?? '（无）'}</code>
          </div>
          <div className="result-row">
            <span>状态</span>
            <Tag bordered={false} color={result.status === 'failed' ? 'red' : result.status === 'done' ? 'green' : 'blue'}>
              {STATUS_TEXT[result.status ?? ''] ?? result.status ?? '未知'}
            </Tag>
          </div>
          <div className="result-row">
            <span>复用 / 冲突</span>
            <span>
              {result.reused ? <Tag bordered={false} color="blue">复用已有批次</Tag> : null}
              {result.conflict ? <Tag bordered={false} color="red">上下文冲突：{result.conflict_reason ?? '未知原因'}</Tag> : null}
              {!result.reused && !result.conflict ? <span className="muted">新建批次</span> : null}
            </span>
          </div>
          {result.existing_detection_date || result.requested_detection_date ? (
            <div className="result-row">
              <span>日期对照</span>
              <span>已有 {result.existing_detection_date ?? '—'} / 本次 {result.requested_detection_date ?? '—'}</span>
            </div>
          ) : null}
          {result.failed_stage || result.failure_reason ? (
            <Alert
              className="panel-alert"
              type="error"
              showIcon
              message="编排失败"
              description={`处理失败（阶段：${result.failed_stage ?? '未知'}）：${result.failure_reason ?? '未给出原因'}。本页不提供自动恢复。`}
            />
          ) : null}
          {result.differences.length > 0 && (
            <ul className="difference-list">
              {result.differences.map((diff) => (
                <li key={diff.field_name}>
                  {diff.field_name}：保留「{diff.retained ?? '—'}」，本次请求「{diff.requested ?? '—'}」
                </li>
              ))}
            </ul>
          )}
          <details className="trace-details"><summary>查看追踪编号</summary>
            <code>batch: {result.batch_trace_id}</code>
            <code>request: {result.request_trace_id}</code>
          </details>
        </div>
      )}
    </Card>
  );
}
