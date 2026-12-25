import type { JudgmentRunDiff } from './types';

export function parseJudgmentDiff(value: unknown, batchId: string, leftRunId: string,
  rightRunId: string): JudgmentRunDiff | null {
  if (typeof value !== 'object' || value === null) return null;
  const row = value as Partial<JudgmentRunDiff>;
  if (row.batch_id !== batchId || row.from_run_id !== leftRunId || row.to_run_id !== rightRunId
    || typeof row.spec_version_equal !== 'boolean' || typeof row.spec_digest_equal !== 'boolean'
    || typeof row.policy_version_equal !== 'boolean' || !Array.isArray(row.records)
    || !Array.isArray(row.ambiguous_items) || !Array.isArray(row.counts) || row.counts.length !== 5
    || !row.counts.every(count => Number.isSafeInteger(count) && count >= 0)
    || typeof row.input !== 'object' || row.input === null
    || !Array.isArray(row.input.input_change_scope)) return null;
  return row as JudgmentRunDiff;
}
