import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Card, Tag } from 'antd';
import {
  autofillExcelWorkbook,
  errorText,
  getBatchExtractedRows,
  inspectExcelWorkbook,
  readAsBase64,
} from './api';
import type {
  ExcelAutofillResponse,
  ExcelSheetInspectInfo,
  ExtractedTableColumn,
} from './api';
import { pickBestSheet } from './excelAutofill';

interface EditableRow {
  id: string;
  selected: boolean;
  pageNo: number;
  confidenceAvg: number;
  lowConfidenceFields: string[];
  values: Record<string, string>;
}

const DEFAULT_COLUMNS: ExtractedTableColumn[] = [
  { key: 'production_date', label: '生产日期', numeric: false },
  { key: 'shift', label: '班组', numeric: false },
  { key: 'package_no', label: '包号/釜号', numeric: false },
  { key: 'batch_no', label: '批号', numeric: false },
  { key: 'd00', label: 'D00', numeric: true },
  { key: 'd10', label: 'D10', numeric: true },
  { key: 'd50', label: 'D50', numeric: true },
  { key: 'd90', label: 'D90', numeric: true },
  { key: 'd100', label: 'D100', numeric: true },
  { key: 'tap_density', label: '振实密度', numeric: true },
  { key: 'ssa', label: '比表面积', numeric: true },
  { key: 'magnetic', label: '磁性物', numeric: true },
  { key: 'fixed_carbon', label: '固定碳', numeric: true },
  { key: 'ash', label: '灰分', numeric: true },
  { key: 'moisture', label: '水分', numeric: true },
];

function triggerDownload(base64: string, fileName: string) {
  const binary = window.atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  const blob = new Blob([bytes], {
    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = fileName;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export default function ExcelAutofillPanel({ batchId }: { batchId: string }) {
  const [loadingRows, setLoadingRows] = useState(false);
  const [columns, setColumns] = useState<ExtractedTableColumn[]>([]);
  const [rows, setRows] = useState<EditableRow[]>([]);
  const [rotations, setRotations] = useState<Record<string, number>>({});
  const [warnings, setWarnings] = useState<string[]>([]);
  const [extractError, setExtractError] = useState<string | null>(null);

  const [workbookName, setWorkbookName] = useState('');
  const [workbookBase64, setWorkbookBase64] = useState('');
  const [inspecting, setInspecting] = useState(false);
  const [sheets, setSheets] = useState<ExcelSheetInspectInfo[]>([]);
  const [selectedSheet, setSelectedSheet] = useState('');
  const [excelError, setExcelError] = useState<string | null>(null);

  const [filling, setFilling] = useState(false);
  const [fillResult, setFillResult] = useState<ExcelAutofillResponse | null>(null);
  const fileInput = useRef<HTMLInputElement | null>(null);

  const loadExtracted = useCallback(async () => {
    setLoadingRows(true);
    setExtractError(null);
    try {
      const table = await getBatchExtractedRows(batchId);
      setColumns(table.columns.length > 0 ? table.columns : DEFAULT_COLUMNS);
      setRotations(table.detected_rotations);
      setWarnings(table.warnings);
      setRows(
        table.rows.map((row) => ({
          id: row.row_id,
          selected: true,
          pageNo: row.page_no,
          confidenceAvg: row.confidence_avg,
          lowConfidenceFields: row.low_confidence_fields,
          values: { ...row.values },
        })),
      );
    } catch (err) {
      setExtractError(errorText(err));
    } finally {
      setLoadingRows(false);
    }
  }, [batchId]);

  useEffect(() => {
    const timer = window.setTimeout(() => { void loadExtracted(); }, 0);
    return () => window.clearTimeout(timer);
  }, [loadExtracted]);

  const activeKeys = useMemo(() => {
    const keys = new Set<string>();
    for (const row of rows) {
      if (!row.selected) continue;
      for (const [k, v] of Object.entries(row.values)) {
        if (v.trim()) keys.add(k);
      }
    }
    if (keys.size === 0) {
      for (const col of columns) keys.add(col.key);
    }
    return keys;
  }, [rows, columns]);

  const currentSheet = useMemo(
    () => sheets.find((sheet) => sheet.name === selectedSheet) ?? null,
    [sheets, selectedSheet],
  );

  const selectedRows = useMemo(
    () => rows.filter((row) => row.selected && Object.values(row.values).some((v) => v.trim())),
    [rows],
  );

  const handleWorkbookSelected = async (files: FileList | null) => {
    const file = files?.[0];
    if (!file) return;
    setExcelError(null);
    setFillResult(null);
    setInspecting(true);
    try {
      if (!file.name.toLowerCase().endsWith('.xlsx')) {
        throw new Error('请选择标准 .xlsx 格式的 Excel 统计文件。');
      }
      const b64 = await readAsBase64(file);
      const inspected = await inspectExcelWorkbook(file.name, b64);
      setWorkbookName(file.name);
      setWorkbookBase64(b64);
      setSheets(inspected.sheets);
      setSelectedSheet(pickBestSheet(inspected.sheets, activeKeys));
    } catch (err) {
      setWorkbookName('');
      setWorkbookBase64('');
      setSheets([]);
      setSelectedSheet('');
      setExcelError(errorText(err));
    } finally {
      setInspecting(false);
    }
  };

  const updateCell = (rowId: string, key: string, value: string) => {
    setRows((prev) =>
      prev.map((row) =>
        row.id === rowId ? { ...row, values: { ...row.values, [key]: value } } : row,
      ),
    );
    setFillResult(null);
  };

  const toggleRow = (rowId: string) => {
    setRows((prev) =>
      prev.map((row) => (row.id === rowId ? { ...row, selected: !row.selected } : row)),
    );
    setFillResult(null);
  };

  const toggleAllRows = (checked: boolean) => {
    setRows((prev) => prev.map((row) => ({ ...row, selected: checked })));
    setFillResult(null);
  };

  const addBlankRow = () => {
    const nextCols = columns.length > 0 ? columns : DEFAULT_COLUMNS;
    if (columns.length === 0) setColumns(nextCols);
    setRows((prev) => [
      ...prev,
      {
        id: `manual-${Date.now()}-${prev.length}`,
        selected: true,
        pageNo: 1,
        confidenceAvg: 1,
        lowConfidenceFields: [],
        values: {},
      },
    ]);
    setFillResult(null);
  };

  const handleAutofill = async () => {
    if (!workbookBase64 || !selectedSheet || selectedRows.length === 0) return;
    setExcelError(null);
    setFilling(true);
    try {
      const response = await autofillExcelWorkbook(batchId, {
        file_name: workbookName,
        workbook_base64: workbookBase64,
        sheet_name: selectedSheet,
        rows: selectedRows.map((row) => row.values),
      });
      setFillResult(response);
      triggerDownload(response.output_base64, response.output_file_name);
    } catch (err) {
      setExcelError(errorText(err));
    } finally {
      setFilling(false);
    }
  };

  const allSelected = rows.length > 0 && rows.every((row) => row.selected);
  const rotationEntries = Object.entries(rotations).filter(([, deg]) => deg !== 0);

  return (
    <Card
      className="excel-autofill-panel"
      title={
        <span className="panel-title">
          扫描件数值自动填入 Excel 统计表{' '}
          <Tag bordered={false} color="blue">不修改原文件 · 自动回读校验</Tag>
        </span>
      }
    >
      <div className="autofill-step">
        <div className="autofill-step-header">
          <strong>步骤 1：核对自动提取的扫描件数据（{selectedRows.length}/{rows.length} 行已勾选）</strong>
          <div className="autofill-actions">
            {rotationEntries.length > 0 && (
              <Tag bordered={false} color="purple">
                已自动纠偏方向：{rotationEntries.map(([p, deg]) => `第${p}页 ${deg}°`).join('、')}
              </Tag>
            )}
            <Button size="small" onClick={() => { void loadExtracted(); }} loading={loadingRows}>
              重新提取
            </Button>
            <Button size="small" onClick={addBlankRow}>新增一行</Button>
          </div>
        </div>

        {extractError && (
          <Alert className="panel-alert" type="error" showIcon message="自动提取失败" description={extractError} />
        )}
        {warnings.length > 0 && (
          <Alert
            className="panel-alert"
            type="warning"
            showIcon
            message={`提取提示（${warnings.length} 条，请核对后再填入）`}
            description={
              <ul className="autofill-warnings">
                {warnings.slice(0, 6).map((w, idx) => <li key={idx}>{w}</li>)}
              </ul>
            }
          />
        )}

        {rows.length > 0 ? (
          <div className="autofill-table-wrap">
            <table className="autofill-table">
              <thead>
                <tr>
                  <th>
                    <input
                      type="checkbox"
                      aria-label="全选行"
                      checked={allSelected}
                      onChange={(e) => toggleAllRows(e.target.checked)}
                    />
                  </th>
                  <th>页/置信度</th>
                  {columns.map((col) => (
                    <th key={col.key}>{col.label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id} className={row.selected ? '' : 'autofill-row-muted'}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`选择行 ${row.id}`}
                        checked={row.selected}
                        onChange={() => toggleRow(row.id)}
                      />
                    </td>
                    <td className="autofill-meta">
                      P{row.pageNo} · {Math.round(row.confidenceAvg * 100)}%
                    </td>
                    {columns.map((col) => {
                      const isLow = row.lowConfidenceFields.includes(col.key);
                      return (
                        <td key={col.key}>
                          <input
                            className={`autofill-cell-input${isLow ? ' low-confidence' : ''}`}
                            aria-label={`${row.id}-${col.key}`}
                            value={row.values[col.key] ?? ''}
                            onChange={(e) => updateCell(row.id, col.key, e.target.value)}
                          />
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : !loadingRows ? (
          <p className="panel-hint">暂未从当前扫描件自动识别出表格行，可点击「新增一行」手动补充。</p>
        ) : null}
      </div>

      <div className="autofill-step">
        <div className="autofill-step-header">
          <strong>步骤 2：上传 Excel 数据统计文件（.xlsx）</strong>
        </div>
        <div className="autofill-controls">
          <Button onClick={() => fileInput.current?.click()} loading={inspecting}>
            选择 Excel 统计表（.xlsx）
          </Button>
          <input
            ref={fileInput}
            className="hidden-file-input"
            type="file"
            accept=".xlsx"
            onChange={(event) => {
              void handleWorkbookSelected(event.target.files);
              event.target.value = '';
            }}
          />
          {workbookName && <code>{workbookName}</code>}
          {sheets.length > 0 && (
            <label className="autofill-select-label">
              目标工作表：
              <select
                aria-label="目标工作表"
                value={selectedSheet}
                onChange={(e) => {
                  setSelectedSheet(e.target.value);
                  setFillResult(null);
                }}
              >
                {sheets.map((sheet) => (
                  <option key={sheet.name} value={sheet.name}>
                    {sheet.name}（第 {sheet.next_data_row} 行起追加，匹配 {sheet.mapped_columns.length} 列）
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>

        {currentSheet && (
          <div className="autofill-mapping">
            <div className="result-row">
              <span>追加起始行</span>
              <span>
                第 <strong>{currentSheet.next_data_row}</strong> 行
                （表头行：{currentSheet.header_rows.join(' / ') || '—'}，已有数据至第{' '}
                {currentSheet.last_populated_row || 0} 行）
              </span>
            </div>
            <div className="autofill-chip-row">
              {currentSheet.mapped_columns.map((col) => (
                <Tag key={`${col.key}-${col.column}`} bordered={false} color={activeKeys.has(col.key) ? 'green' : undefined}>
                  {col.label} → {col.column}列
                </Tag>
              ))}
              {currentSheet.reported_ssa_formula_offset === -0.5 && (
                <Tag bordered={false} color="gold">报告比表自动写入 =比表列-0.5 公式</Tag>
              )}
            </div>
          </div>
        )}

        {excelError && (
          <Alert className="panel-alert" type="error" showIcon message="Excel 处理失败" description={excelError} />
        )}
      </div>

      <div className="autofill-step">
        <div className="autofill-step-header">
          <strong>步骤 3：自动填入并下载更新后的统计表</strong>
          <div className="autofill-actions">
            <Button
              type="primary"
              disabled={!workbookBase64 || !selectedSheet || selectedRows.length === 0}
              loading={filling}
              onClick={() => { void handleAutofill(); }}
            >
              自动填入并下载 Excel
            </Button>
            {fillResult && (
              <Button onClick={() => triggerDownload(fillResult.output_base64, fillResult.output_file_name)}>
                重新下载已填入文件
              </Button>
            )}
          </div>
        </div>

        {fillResult && (
          <div className="autofill-result">
            <Alert
              className="panel-alert"
              type="success"
              showIcon
              message={`已校验回读通过：写入「${fillResult.sheet_name}」第 ${fillResult.start_row}–${fillResult.end_row} 行（共 ${fillResult.filled_cells.length} 个单元格）`}
              description={
                <>
                  已生成下载文件 <code>{fillResult.output_file_name}</code>（SHA-256 前 16 位：
                  <code>{fillResult.output_sha256.slice(0, 16)}</code>），原文件未被修改。
                  {fillResult.skipped_fields.length > 0 && (
                    <> 未在目标工作表找到对应列而跳过的字段：<code>{fillResult.skipped_fields.join(', ')}</code>。</>
                  )}
                </>
              }
            />
            <div className="autofill-table-wrap">
              <table className="autofill-table">
                <thead>
                  <tr>
                    <th>单元格</th>
                    <th>字段</th>
                    <th>写入值 / 公式</th>
                  </tr>
                </thead>
                <tbody>
                  {fillResult.filled_cells.slice(0, 80).map((cell) => (
                    <tr key={cell.cell}>
                      <td><code>{cell.cell}</code></td>
                      <td>{cell.field_label}</td>
                      <td>
                        {cell.formula ? (
                          <><code>{cell.formula}</code> <span className="muted">（计算预览：{cell.value}）</span></>
                        ) : (
                          String(cell.value)
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {fillResult.filled_cells.length > 80 && (
              <p className="panel-hint">预览仅显示前 80 个单元格，完整数据已全部写入下载文件。</p>
            )}
          </div>
        )}
      </div>
    </Card>
  );
}
