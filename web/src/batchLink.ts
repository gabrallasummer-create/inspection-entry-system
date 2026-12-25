export function batchLinkTarget(hash: string): string | null {
  return /^#batch=([a-zA-Z0-9_-]{1,64})$/.exec(hash)?.[1] ?? null;
}
