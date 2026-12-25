export type IdentitySelection = { model_id: string; target_sheet: string } | null;

export function effectiveIdentitySelection(
  selected: IdentitySelection,
  model: string,
  sheet: string,
): { model: string; sheet: string } {
  return { model: selected?.model_id ?? model, sheet: selected?.target_sheet ?? sheet };
}

export function catalogOptionMatches(input: string, label: unknown): boolean {
  return String(label ?? '').toLowerCase().includes(input.trim().toLowerCase());
}

export function splitHighlightSegments(text: string, match: string): Array<{ text: string; highlighted: boolean }> {
  const at = match ? text.indexOf(match) : -1;
  if (at < 0) return [{ text, highlighted: false }];
  return [
    { text: text.slice(0, at), highlighted: false },
    { text: text.slice(at, at + match.length), highlighted: true },
    { text: text.slice(at + match.length), highlighted: false },
  ].filter(segment => segment.text.length > 0);
}
