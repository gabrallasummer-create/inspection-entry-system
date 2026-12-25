"""Observed business columns for preview, not a live write capability.

Source: relay/steps/step-28/字段映射.json. Only selected headers have also
been checked by API (step 31). Water content uses the confirmed % business unit.
Unknown/merged headers and their units intentionally have no input mapping.
"""

from dataclasses import dataclass

from src.adapters.wps.legacy_sheet_layout import LEGACY_LAYOUTS


@dataclass(frozen=True)
class PreviewColumn:
    column: str
    title: str
    unit: str


def preview_columns(sheet_name: str) -> tuple[PreviewColumn, ...]:
    layout = LEGACY_LAYOUTS[sheet_name]
    common = (
        PreviewColumn("G", "D00", "um"),
        PreviewColumn("H", "D10", "um"),
        PreviewColumn("I", "D50", "um"),
        PreviewColumn("J", "D90", "um"),
        PreviewColumn("K", "D100", "um"),
        PreviewColumn("L", "振实密度", "g/cm³"),
        PreviewColumn("M", "比表面积", "m²/g"),
        PreviewColumn("O", "磁性物", "ppm"),
        PreviewColumn("P", "固定碳", "%"),
        PreviewColumn("Q", "灰分", "%"),
        PreviewColumn("R", "水分", "%"),
        PreviewColumn("S", "电量", "mAh/g"),
        PreviewColumn("T", "首效", "%"),
    )
    metals = ("Fe", "Cr", "Ni", "Cu", "Zn", "Al", "S", "Na", "Ca", "Si", "Ti", "Zr")
    screens = ("筛上物Cu", "筛上物Zn", "筛上物Fe", "筛上物Cr")
    extra: tuple[PreviewColumn, ...] = (
        (PreviewColumn("U", "石墨化度", "%"),) if layout.metals_start_column == 21 else ()
    )
    for offset, name in enumerate(metals + screens):
        index = layout.metals_start_column + offset
        # All supported coordinates are in A..AZ, with zero-based layout indices.
        column = chr(65 + index) if index < 26 else "A" + chr(65 + index - 26)
        extra += (PreviewColumn(column, name, "ppm" if offset < len(metals) else "ppb"),)
    if layout.metals_start_column == 21:
        extra += (PreviewColumn("AP", "筛上物重量", "ppm"),)
    return common + extra
