export interface ManualScanDraft {
  draft_id: string;
  source_sha256: string;
  width: number;
  height: number;
  revision: number;
  status: 'manual_draft';
  execution_eligible: false;
  quality_release: false;
  image_url: string;
}

export function parseManualDraft(raw: unknown, expectedId?: string, expectedSha?: string): ManualScanDraft | null {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return null;
  const value = raw as Record<string, unknown>;
  if (typeof value.draft_id !== 'string' || !/^[0-9a-f]{32}$/.test(value.draft_id)
    || (expectedId !== undefined && value.draft_id !== expectedId)
    || typeof value.source_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(value.source_sha256)
    || (expectedSha !== undefined && value.source_sha256 !== expectedSha)
    || !Number.isSafeInteger(value.width) || !Number.isSafeInteger(value.height)
    || (value.width as number) <= 0 || (value.height as number) <= 0
    || (value.width as number) > 10_000 || (value.height as number) > 10_000
    || (value.width as number) * (value.height as number) > 20_000_000
    || !Number.isSafeInteger(value.revision) || (value.revision as number) < 0
    || value.status !== 'manual_draft' || value.execution_eligible !== false
    || value.quality_release !== false
    || value.image_url !== `/api/v1/manual-scans/${value.draft_id}/image`) return null;
  return value as unknown as ManualScanDraft;
}

export interface ManualUploadSession {
  readonly generation: number;
  readonly phase: string;
  readonly id: string | null;
  readonly companyId: string | null;
}

export function sameManualUploadSession(expected: ManualUploadSession, current: ManualUploadSession): boolean {
  return expected.phase === 'authenticated' && current.phase === 'authenticated'
    && expected.id !== null && expected.companyId !== null
    && expected.generation === current.generation && expected.id === current.id
    && expected.companyId === current.companyId;
}

/** A changing session or unmounted view invalidates work at every await boundary. */
export async function manualImageDigest(
  read: () => Promise<ArrayBuffer>, digest: (bytes: ArrayBuffer) => Promise<ArrayBuffer>,
  valid: () => boolean,
): Promise<string | null> {
  if (!valid()) return null;
  const bytes = await read();
  if (!valid()) return null;
  const hash = await digest(bytes);
  if (!valid()) return null;
  return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
}
