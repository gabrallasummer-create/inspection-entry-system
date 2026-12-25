export interface ExcelMappedColumn {
  key: string;
  label: string;
  column: string;
  header_text: string;
  header_row: number;
}

export interface ExcelSheetInspectInfo {
  name: string;
  header_rows: number[];
  first_data_row: number;
  last_populated_row: number;
  next_data_row: number;
  mapped_columns: ExcelMappedColumn[];
  reported_ssa_formula_offset: number | null;
}

export function pickBestSheet(
  sheets: ExcelSheetInspectInfo[],
  activeKeys: Set<string>,
): string {
  if (sheets.length === 0) return '';
  let best = sheets[0];
  let bestScore = -1;
  for (const sheet of sheets) {
    const overlap = sheet.mapped_columns.filter((col) => activeKeys.has(col.key)).length;
    const score = overlap * 10 + sheet.mapped_columns.length;
    if (score > bestScore) {
      bestScore = score;
      best = sheet;
    }
  }
  return best.name;
}

export function buildSelectedAutofillRows<T extends { selected: boolean; values: Record<string, string> }>(
  rows: T[],
): Record<string, string>[] {
  return rows
    .filter((row) => row.selected && Object.values(row.values).some((val) => val.trim()))
    .map((row) => ({ ...row.values }));
}
