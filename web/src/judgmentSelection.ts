/** Pure per-panel state machine: request tickets are UI freshness, never authority. */
import type { JudgmentRunSummary, JudgmentRunList, JudgmentRunDetail } from './types';

export interface JudgmentSelection {
  readonly batchId: string;
  readonly listSeq: number;
  readonly detailSeq: number;
  readonly listPhase: 'loading' | 'ready' | 'error';
  readonly detailPhase: 'idle' | 'loading' | 'ready' | 'error';
  readonly runs: readonly JudgmentRunSummary[];
  readonly selectedRunId: string | null;
  readonly detail: JudgmentRunDetail | null;
  readonly listError: string;
  readonly detailError: string;
  readonly notice: string;
}
export type SelectionAction =
  | { type: 'LIST_START' }
  | { type: 'LIST_OK'; batchId: string; seq: number; data: JudgmentRunList }
  | { type: 'LIST_ERROR'; batchId: string; seq: number; code: string; message: string }
  | { type: 'SELECT'; runId: string }
  | { type: 'DETAIL_OK'; batchId: string; runId: string; seq: number; data: JudgmentRunDetail }
  | { type: 'DETAIL_ERROR'; batchId: string; runId: string; seq: number; code: string; message: string }
  | { type: 'BATCH_CHANGED'; batchId: string };

export function createSelection(batchId: string): JudgmentSelection {
  return { batchId, listSeq: 1, detailSeq: 0, listPhase: 'loading', detailPhase: 'idle',
    runs: [], selectedRunId: null, detail: null, listError: '', detailError: '', notice: '' };
}
export function selectionReducer(state: JudgmentSelection, action: SelectionAction): JudgmentSelection {
  switch (action.type) {
    case 'BATCH_CHANGED':
      return { ...createSelection(action.batchId), listSeq: state.listSeq + 1, detailSeq: state.detailSeq + 1 };
    case 'LIST_START':
      return { ...state, listSeq: state.listSeq + 1, detailSeq: state.detailSeq + 1,
        listPhase: 'loading', detailPhase: 'idle', detail: null, listError: '', detailError: '', notice: '' };
    case 'LIST_OK': {
      if (action.batchId !== state.batchId || action.seq !== state.listSeq
          || state.listPhase !== 'loading' || action.data.batch_id !== state.batchId) return state;
      const retained = state.selectedRunId !== null && action.data.runs.some(run => run.run_id === state.selectedRunId);
      return { ...state, runs: [...action.data.runs], listPhase: 'ready',
        selectedRunId: retained ? state.selectedRunId : null, detail: null,
        detailPhase: retained ? 'loading' : 'idle',
        notice: state.selectedRunId !== null && !retained ? '原选运行已不在列表中，请重新选择。' : '' };
    }
    case 'LIST_ERROR':
      if (action.batchId !== state.batchId || action.seq !== state.listSeq || state.listPhase !== 'loading' || action.code === 'SESSION_CHANGED') return state;
      return { ...state, listPhase: 'error', listError: action.message, runs: [], selectedRunId: null,
        detail: null, detailPhase: 'idle', detailSeq: state.detailSeq + 1 };
    case 'SELECT':
      if (state.listPhase !== 'ready' || !state.runs.some(run => run.run_id === action.runId)) return state;
      return { ...state, selectedRunId: action.runId, detailSeq: state.detailSeq + 1,
        detailPhase: 'loading', detail: null, detailError: '', notice: '' };
    case 'DETAIL_OK':
      if (action.batchId !== state.batchId || action.runId !== state.selectedRunId
          || action.seq !== state.detailSeq || state.listPhase !== 'ready' || state.detailPhase !== 'loading'
          || action.data.batch_id !== state.batchId || action.data.run.run_id !== state.selectedRunId) return state;
      return { ...state, detailPhase: 'ready', detail: action.data, detailError: '' };
    case 'DETAIL_ERROR':
      if (action.batchId !== state.batchId || action.runId !== state.selectedRunId
          || action.seq !== state.detailSeq || state.listPhase !== 'ready' || state.detailPhase !== 'loading' || action.code === 'SESSION_CHANGED') return state;
      return { ...state, detailPhase: 'error', detail: null, detailError: action.message };
  }
}
