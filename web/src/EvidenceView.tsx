import { useEffect, useRef, useState } from 'react';
import type { CSSProperties, ReactNode } from 'react';
import { Alert, Button, Card, Tag } from 'antd';
import { confidenceTone, cropPreviewStyle, rotateBbox, rotatedDimensions, rotateLeft, rotateRight } from './evidenceTransform';
import type { QuarterTurn } from './evidenceTransform';
import type { FieldView, PageView } from './types';

interface EvidenceViewProps {
  batchId: string;
  pages: PageView[];
  pageIndex: number;
  fields: FieldView[];
  selectedFieldId: string | null;
  onPageIndexChange: (index: number) => void;
  children: ReactNode;
}

const ZOOM_MIN = 0.25;
const ZOOM_MAX = 4;
const PREVIEW_BOX = { width: 320, height: 180, padding: 12 };
const confidenceLabels = { high: '高', medium: '中', low: '低', unknown: '待核查' };

interface ImageSize {
  width: number;
  height: number;
}

/** A clockwise quarter turn about the source origin needs a translation into the rotated canvas. */
function imageStyle(
  image: ImageSize, rotation: QuarterTurn, viewport: ImageSize, cropX = 0, cropY = 0,
): CSSProperties {
  const originX = rotation === 90 ? image.height : rotation === 180 ? image.width : 0;
  const originY = rotation === 180 ? image.height : rotation === 270 ? image.width : 0;
  return {
    left: `${(originX - cropX) / viewport.width * 100}%`,
    top: `${(originY - cropY) / viewport.height * 100}%`,
    width: `${image.width / viewport.width * 100}%`,
    height: `${image.height / viewport.height * 100}%`,
    transform: `rotate(${rotation}deg)`,
  };
}

export default function EvidenceView({
  batchId, pages, pageIndex, fields, selectedFieldId, onPageIndexChange, children,
}: EvidenceViewProps) {
  const [zoom, setZoom] = useState(1);
  const [rotation, setRotation] = useState<QuarterTurn>(0);
  const [containerWidth, setContainerWidth] = useState(0);
  const [loadedImage, setLoadedImage] = useState<{ key: string; size: ImageSize | null } | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const selectedBoxRef = useRef<HTMLDivElement | null>(null);
  const lastLocated = useRef<string | null>(null);

  const page = pages[pageIndex] ?? null;
  const stageMounted = page !== null;
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const observer = new ResizeObserver(([entry]) => setContainerWidth(entry.contentRect.width));
    observer.observe(stage);
    return () => observer.disconnect();
  }, [stageMounted]);

  const src = page ? (page.orig_url ?? `/api/v1/batches/${batchId}/pages/${page.page_no}/orig`) : undefined;
  const imageKey = `${batchId}/${page?.page_id}/${src}`;
  const currentImage = loadedImage?.key === imageKey ? loadedImage : null;
  const natural = currentImage?.size ?? null;
  const imageFailed = currentImage !== null && natural === null;
  const pageWidth = page?.width ?? 0;
  const pageHeight = page?.height ?? 0;
  const image = natural ?? { width: pageWidth, height: pageHeight };
  const canvas = rotatedDimensions(image.width, image.height, rotation);
  const scale = canvas.width > 0 ? containerWidth * zoom / canvas.width : 0;
  const sizeMatches = natural !== null && natural.width === pageWidth && natural.height === pageHeight
    && canvas.width > 0;
  const sizeUsable = scale > 0 && sizeMatches;

  const currentFields = fields.filter((field) => field.page_no === page?.page_no);
  const selectedField = currentFields.find((field) => field.field_id === selectedFieldId);
  const boxes = currentFields.flatMap((field) => {
    const bbox = sizeUsable && field.locatable && field.bbox_space === 'ORIG'
      ? rotateBbox(field.bbox, pageWidth, pageHeight, rotation)
      : null;
    return bbox ? [{ field, bbox }] : [];
  });
  const activeBox = boxes.find(({ field }) => field.field_id === selectedFieldId)?.bbox;
  const { x, y, width, height } = activeBox ?? { x: 0, y: 0, width: 0, height: 0 };

  useEffect(() => {
    const stage = stageRef.current;
    const box = selectedBoxRef.current;
    if (!stage || !box) {
      lastLocated.current = null;
      return;
    }

    const bounds = stage.getBoundingClientRect();
    const target = box.getBoundingClientRect();
    stage.scrollTo({
      left: stage.scrollLeft + target.left - bounds.left - stage.clientLeft
        + (target.width - stage.clientWidth) / 2,
      top: stage.scrollTop + target.top - bounds.top - stage.clientTop
        + (target.height - stage.clientHeight) / 2,
    });
    if (lastLocated.current !== selectedFieldId) {
      box.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      lastLocated.current = selectedFieldId;
    }
  }, [selectedFieldId, x, y, width, height, scale, rotation]);

  const crop = selectedField && activeBox
    ? cropPreviewStyle(selectedField.bbox, pageWidth, pageHeight, rotation, PREVIEW_BOX)
    : null;
  const tone = confidenceTone(selectedField?.confidence ?? null);

  return (
    <div className={page ? 'evidence-workbench' : undefined}>
      <Card
        className="evidence-panel"
        title={<span className="panel-title">证据视图 <Tag bordered={false} color="orange">模拟识别 / 合成演示</Tag></span>}
        extra={page && <span className="muted">第 {page.page_no} / {pages.length} 页 · {pageWidth}×{pageHeight} px</span>}
      >
        {page ? <>
          <div className="evidence-toolbar">
            <Button size="small" disabled={pageIndex <= 0} onClick={() => onPageIndexChange(pageIndex - 1)}>上一页</Button>
            <Button size="small" disabled={pageIndex >= pages.length - 1} onClick={() => onPageIndexChange(pageIndex + 1)}>下一页</Button>
            <Button size="small" disabled={zoom >= ZOOM_MAX} onClick={() => setZoom((v) => Math.min(ZOOM_MAX, v * 1.25))}>放大</Button>
            <Button size="small" disabled={zoom <= ZOOM_MIN} onClick={() => setZoom((v) => Math.max(ZOOM_MIN, v / 1.25))}>缩小</Button>
            <Button size="small" onClick={() => setZoom(1)}>重置缩放</Button>
            <Button size="small" onClick={() => setRotation(rotateLeft)}>左旋 90°</Button>
            <Button size="small" onClick={() => setRotation(rotateRight)}>右旋 90°</Button>
            <Button size="small" disabled={rotation === 0} onClick={() => setRotation(0)}>重置方向</Button>
            <span className="muted">缩放 {Math.round(zoom * 100)}% · 方向 {rotation}°</span>
          </div>

          <div className="evidence-stage" ref={stageRef}>
            <div className="evidence-canvas" style={scale > 0
              ? { width: canvas.width * scale, height: canvas.height * scale }
              : undefined}>
              <img
                key={imageKey}
                className={scale > 0 ? 'evidence-image positioned' : 'evidence-image'}
                src={src}
                alt={`第 ${page.page_no} 页原图（模拟识别 / 合成演示）`}
                style={scale > 0 ? imageStyle(image, rotation, canvas) : undefined}
                onLoad={({ currentTarget }) => setLoadedImage({
                  key: imageKey, size: { width: currentTarget.naturalWidth, height: currentTarget.naturalHeight },
                })}
                onError={() => setLoadedImage({ key: imageKey, size: null })}
              />
              {boxes.map(({ field, bbox }) => {
                const selected = field.field_id === selectedFieldId;
                const label = field.field_name ?? '未命名字段';
                return (
                  <div
                    key={field.field_id}
                    ref={selected ? selectedBoxRef : undefined}
                    className={`evidence-box${field.bbox?.clipped ? ' clipped' : ''}${selected ? ' selected' : ''}`}
                    title={label}
                    style={{ left: bbox.x * scale, top: bbox.y * scale, width: bbox.width * scale, height: bbox.height * scale }}
                  >
                    <span className="evidence-box-label" style={bbox.y * scale < 18 ? { top: 0 } : undefined}>{label}</span>
                  </div>
                );
              })}
            </div>
          </div>

          {(imageFailed || (natural !== null && !sizeMatches)) && (
            <Alert className="panel-alert" type="warning" showIcon
              message={imageFailed ? '原图加载失败' : '页面尺寸与原图不匹配，无法定位字段'} />
          )}
          {sizeUsable && currentFields.length > boxes.length && (
            <Alert className="panel-alert" type="info" showIcon
              message={`${currentFields.length - boxes.length} 个字段缺少有效原图坐标`} />
          )}
        </> : <p className="panel-hint">还没有可展示的页面。请先在上方上传合成演示页。</p>}
      </Card>

      {children}

      {page && (
        <Card className="evidence-preview-panel" title="字段裁剪预览">
          {selectedField ? <>
            <h2>{selectedField.field_name ?? '未命名字段'}</h2>
            <span className={`confidence-tone ${tone}`}>置信度{confidenceLabels[tone]}
              {tone !== 'unknown' && ` · ${selectedField.confidence}`}
            </span>
            {crop ? (
              <div className="evidence-crop" style={{ width: crop.width, aspectRatio: `${crop.crop.width} / ${crop.crop.height}` }}>
                <img className="evidence-image positioned" src={src}
                  alt={`${selectedField.field_name ?? '所选字段'}的原图局部`}
                  style={imageStyle(image, rotation, crop.crop, crop.crop.x, crop.crop.y)} />
              </div>
            ) : <p className="panel-hint">{natural === null && !imageFailed ? '正在加载原图。' : '当前字段没有可用的原图裁剪。'}</p>}
            <dl className="evidence-field-values">
              <dt>原始文本</dt><dd>{selectedField.raw_text ?? '—'}</dd>
              <dt>归一化值</dt><dd>{selectedField.normalized_value ?? '—'}</dd>
              <dt>单位</dt><dd>{selectedField.unit ?? '—'}</dd>
            </dl>
          </> : <p className="panel-hint">选择字段查看原图局部、置信度和识别结果。</p>}
        </Card>
      )}
    </div>
  );
}
