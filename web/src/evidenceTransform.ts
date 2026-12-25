export type QuarterTurn = 0 | 90 | 180 | 270;

interface Dimensions {
  width: number;
  height: number;
}

interface Rect extends Dimensions {
  x: number;
  y: number;
}

interface PreviewBox extends Dimensions {
  padding: number;
}

export function rotateLeft(rotation: QuarterTurn): QuarterTurn {
  return rotateRight(rotateRight(rotateRight(rotation)));
}

export function rotateRight(rotation: QuarterTurn): QuarterTurn {
  switch (rotation) {
    case 0: return 90;
    case 90: return 180;
    case 180: return 270;
    case 270: return 0;
  }
}

function positiveFinite(value: number): boolean {
  return Number.isFinite(value) && value > 0;
}

export function rotatedDimensions(width: number, height: number, rotation: QuarterTurn): Dimensions {
  if (!positiveFinite(width) || !positiveFinite(height)) return { width: 0, height: 0 };
  return rotation === 90 || rotation === 270
    ? { width: height, height: width }
    : { width, height };
}

/** Intersect the ORIG-space box with the source page before rotating clockwise. */
export function rotateBbox(
  bbox: Rect | null, pageWidth: number, pageHeight: number, rotation: QuarterTurn,
): Rect | null {
  if (!bbox || !positiveFinite(pageWidth) || !positiveFinite(pageHeight)
    || !positiveFinite(bbox.width) || !positiveFinite(bbox.height)
    || !Number.isFinite(bbox.x) || !Number.isFinite(bbox.y)) return null;

  const left = Math.max(0, bbox.x);
  const top = Math.max(0, bbox.y);
  const right = Math.min(pageWidth, bbox.x + bbox.width);
  const bottom = Math.min(pageHeight, bbox.y + bbox.height);
  const width = right - left;
  const height = bottom - top;
  if (width <= 0 || height <= 0) return null;

  switch (rotation) {
    case 0: return { x: left, y: top, width, height };
    case 90: return { x: pageHeight - bottom, y: left, width: height, height: width };
    case 180: return { x: pageWidth - right, y: pageHeight - bottom, width, height };
    case 270: return { x: top, y: pageWidth - right, width: height, height: width };
  }
}

/** Padding is in source pixels. Fit the clipped crop within the preview in CSS pixels. */
export function cropPreviewStyle(
  bbox: Rect | null, pageWidth: number, pageHeight: number, rotation: QuarterTurn, previewBox: PreviewBox,
): (Dimensions & { crop: Rect; scale: number }) | null {
  const field = rotateBbox(bbox, pageWidth, pageHeight, rotation);
  const { width, height, padding } = previewBox;
  if (!field || !positiveFinite(width) || !positiveFinite(height)
    || !Number.isFinite(padding) || padding < 0) return null;

  const page = rotatedDimensions(pageWidth, pageHeight, rotation);
  const x = Math.max(0, field.x - padding);
  const y = Math.max(0, field.y - padding);
  const crop = {
    x,
    y,
    width: Math.min(page.width, field.x + field.width + padding) - x,
    height: Math.min(page.height, field.y + field.height + padding) - y,
  };
  const scale = Math.min(width / crop.width, height / crop.height);
  const displayWidth = crop.width * scale;
  const displayHeight = crop.height * scale;
  if (!positiveFinite(scale) || !positiveFinite(displayWidth) || !positiveFinite(displayHeight)) return null;
  return { crop, scale, width: displayWidth, height: displayHeight };
}

export function confidenceTone(confidence: number | null): 'high' | 'medium' | 'low' | 'unknown' {
  if (confidence === null || !Number.isFinite(confidence) || confidence < 0 || confidence > 1) return 'unknown';
  if (confidence >= 0.85) return 'high';
  if (confidence >= 0.60) return 'medium';
  return 'low';
}
