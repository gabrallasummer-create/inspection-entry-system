"""Explicit-layout, unpublished XLSX candidates; no filesystem or business authority.

Only selected header/limit coordinates are decoded. Other worksheet XML still goes
through well-formedness and resource checks. Content hashes are not authentication.
"""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import IO, Any, NamedTuple, NoReturn, cast

__all__ = (
    "WorkbookProfileInputError",
    "WorkbookProfileReadError",
    "inspect_workbook_profile",
    "inspect_offline_workbook_profile",
)


class WorkbookProfileInputError(ValueError):
    """A fixed input code; never includes caller content."""


class WorkbookProfileReadError(ValueError):
    """A fixed package/cell code; never includes parser details."""


_MAX_SOURCE = 20 * 1024 * 1024
_MAX_LAYOUT = 256 * 1024
_MAX_ENTRIES = 2048
_MAX_ENTRY = 64 * 1024 * 1024
_MAX_TOTAL = 128 * 1024 * 1024
_MAX_RATIO = 1000
_MAX_ELEMENTS = 2_000_000
_MAX_DEPTH = 64
_MAX_TEXT = 16 * 1024
_MAX_RETAINED = 4 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024
_M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_P = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_C = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_CELL = re.compile(r"([A-Z]+)([1-9][0-9]*)\Z")
_FIELDS = {
    "sheet_name",
    "title_cell",
    "revision_note_cell",
    "name_row",
    "unit_or_bin_row",
    "lsl_row",
    "usl_row",
    "internal_row",
    "metadata_header_row",
    "metric_columns",
    "merged_parent_ranges",
    "production_date_column",
    "production_date_maps_to_detection_date",
    "column_kinds",
}
_ROWS = ("name_row", "unit_or_bin_row", "lsl_row", "usl_row", "internal_row")


def _input(code: str) -> NoReturn:
    raise WorkbookProfileInputError(code) from None


def _read(code: str) -> NoReturn:
    raise WorkbookProfileReadError(code) from None


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _input("INPUT_DUPLICATE_KEY")
        result[key] = value
    return result


def _constant(_value: str) -> NoReturn:
    _input("INPUT_JSON_SYNTAX")


def _column(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{1,2}", value):
        _input("INPUT_COORD")
    number = 0
    for char in value:
        number = number * 26 + ord(char) - 64
    if number > 256:
        _input("INPUT_COORD")
    return number


def _coordinate(value: Any) -> tuple[int, int]:
    match = _CELL.fullmatch(value) if isinstance(value, str) else None
    if match is None or len(match[2]) > 2 or int(match[2]) > 32:
        _input("INPUT_COORD")
    return int(match[2]), _column(match[1])


def _column_text(number: int) -> str:
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _range(value: Any, spec: dict[str, Any]) -> list[str]:
    if not isinstance(value, str) or value.count(":") != 1:
        _input("INPUT_COORD")
    left, right = value.split(":")
    row, first = _coordinate(left)
    last_row, last = _coordinate(right)
    if row != spec["name_row"] or last_row != row or first >= last:
        _input("INPUT_SCHEMA")
    columns = [_column_text(c) for c in range(first, last + 1)]
    if not set(columns) <= set(spec["metric_columns"]):
        _input("INPUT_SCHEMA")
    return [f"{col}{row}" for col in columns]


def _selected(spec: dict[str, Any]) -> set[str]:
    cells = {f"{col}{spec[key]}" for key in _ROWS for col in spec["metric_columns"]}
    cells.update((spec["title_cell"], spec["revision_note_cell"]))
    cells.add(f"{spec['production_date_column']}{spec['metadata_header_row']}")
    return cells


def _layout(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant)
    except WorkbookProfileInputError:
        raise
    except (ValueError, RecursionError):
        _input("INPUT_JSON_SYNTAX")
    # Also rejects escaped lone surrogates, not only literal surrogates in input.
    try:
        _canonical(value).encode("utf-8")
    except UnicodeError:
        _input("INPUT_LAYOUT_ENCODING")
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "expected_workbook_sha256",
        "sheets",
    }:
        _input("INPUT_SCHEMA")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        _input("INPUT_SCHEMA")
    digest = value["expected_workbook_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        _input("INPUT_SCHEMA")
    sheets = value["sheets"]
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= 8:
        _input("INPUT_LIMIT" if isinstance(sheets, list) else "INPUT_SCHEMA")
    names: set[str] = set()
    total = 0
    for spec in sheets:
        if not isinstance(spec, dict) or set(spec) != _FIELDS:
            _input("INPUT_SCHEMA")
        name = spec["sheet_name"]
        if not isinstance(name, str) or not name or name in names:
            _input("INPUT_SCHEMA")
        names.add(name)
        for key in (*_ROWS, "metadata_header_row"):
            if type(spec[key]) is not int or not 1 <= spec[key] <= 32:
                _input("INPUT_COORD")
        if len({spec[key] for key in _ROWS}) != len(_ROWS):
            _input("INPUT_OVERLAP")
        columns = spec["metric_columns"]
        if not isinstance(columns, list):
            _input("INPUT_SCHEMA")
        if not 1 <= len(columns) <= 64:
            _input("INPUT_LIMIT")
        for col in columns:
            _column(col)
        if len(set(columns)) != len(columns):
            _input("INPUT_OVERLAP")
        total += len(columns)
        _column(spec["production_date_column"])
        if spec["production_date_column"] in columns:
            _input("INPUT_OVERLAP")
        if type(spec["production_date_maps_to_detection_date"]) is not bool:
            _input("INPUT_SCHEMA")
        kinds = spec["column_kinds"]
        if not isinstance(kinds, dict) or set(kinds) != set(columns):
            _input("INPUT_SCHEMA")
        if any(
            not isinstance(k, str) or k not in ("unit", "bin", "unspecified")
            for k in kinds.values()
        ):
            _input("INPUT_SCHEMA")
        title, revision = spec["title_cell"], spec["revision_note_cell"]
        _coordinate(title)
        _coordinate(revision)
        occupied = {f"{c}{spec[k]}" for c in columns for k in _ROWS}
        occupied.add(f"{spec['production_date_column']}{spec['metadata_header_row']}")
        if title == revision or title in occupied or revision in occupied:
            _input("INPUT_OVERLAP")
        ranges = spec["merged_parent_ranges"]
        if not isinstance(ranges, list):
            _input("INPUT_SCHEMA")
        parents: set[str] = set()
        for area in ranges:
            cells = set(_range(area, spec))
            if parents & cells:
                _input("INPUT_OVERLAP")
            parents.update(cells)
    if total > 256:
        _input("INPUT_LIMIT")
    return cast(dict[str, Any], value)


class _XmlStream:
    """Bounded UTF-8 member stream, with forbidden tokens checked across reads."""

    def __init__(self, stream: IO[bytes], budget: list[int]) -> None:
        self.stream = stream
        self.budget = budget
        self.size = 0
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.tail = ""
        self.prefix = ""
        self.prefix_done = False
        self.finished = False

    def read(self, size: int = -1) -> bytes:
        if self.finished:
            return b""
        block = self.stream.read(min(size, 8192) if size > 0 else 8192)
        self.size += len(block)
        self.budget[0] += len(block)
        if self.size > _MAX_ENTRY or self.budget[0] > _MAX_TOTAL:
            _read("READ_ZIP_LIMIT")
        try:
            text = self.decoder.decode(block, final=not block)
        except UnicodeError:
            _read("READ_ZIP_STRUCTURE")
        scan = (self.tail + text).upper()
        if "<!DOCTYPE" in scan or "<!ENTITY" in scan:
            _read("READ_ZIP_STRUCTURE")
        self.tail = scan[-16:]
        if not self.prefix_done:
            self.prefix += text
            clean = self.prefix.lstrip("\ufeff")
            if clean.startswith("<?xml"):
                if "?>" not in clean and len(clean) > 1024:
                    _read("READ_ZIP_STRUCTURE")
                if "?>" in clean:
                    declaration = clean.split("?>", 1)[0]
                    encoding = re.search(r"encoding\s*=\s*['\"]([^'\"]+)['\"]", declaration)
                    if encoding and encoding[1].lower() not in ("utf-8", "utf8"):
                        _read("READ_ZIP_STRUCTURE")
                    self.prefix_done = True
            elif len(clean) >= 5 or not block:
                self.prefix_done = True
            if self.prefix_done:
                self.prefix = ""
        self.finished = not block
        return block


def _guard_member_name(name: str) -> str:
    """Recognition for rejection only; archive raw-path checks remain mandatory."""
    return posixpath.normpath(name.replace("\\", "/")).lstrip("/").lower()


def _is_connection_member(name: str) -> bool:
    return _guard_member_name(name) == "xl/connections.xml"


def _is_connection_rels(name: str) -> bool:
    return _guard_member_name(name) == "xl/_rels/connections.xml.rels"


def _is_external_part(name: str) -> bool:
    return name.lower().startswith("xl/externallinks/")


def _events(
    archive: zipfile.ZipFile, name: str, budget: list[int], hold: set[str] | None = None
) -> Iterator[tuple[str, ET.Element]]:
    if _is_connection_member(name):
        _read("READ_RELATION")
    # Relationship metadata is the sole external-subtree read exception.
    if _is_external_part(name) and not name.endswith(".rels"):
        _read("READ_RELATION")
    stack: list[ET.Element] = []
    count = 0
    protected = hold or set()
    try:
        with archive.open(name, "r") as member:
            stream = _XmlStream(member, budget)
            for event, elem in ET.iterparse(stream, events=("start", "end")):
                if event == "start":
                    count += 1
                    stack.append(elem)
                    if count > _MAX_ELEMENTS or len(stack) > _MAX_DEPTH:
                        _read("READ_ZIP_LIMIT")
                    yield event, elem
                else:
                    yield event, elem
                    # A complete cell/si is decoded before releasing its children.
                    if not any(parent.tag in protected for parent in stack[:-1]):
                        if len(stack) > 1:
                            stack[-2].remove(elem)
                        elem.clear()
                    stack.pop()
    except (
        ET.ParseError,
        UnicodeError,
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        RuntimeError,
        NotImplementedError,
        KeyError,
        OSError,
    ):
        _read("READ_ZIP_STRUCTURE")


def _archive_check(archive: zipfile.ZipFile, *, offline: bool = False) -> set[str]:
    infos = archive.infolist()
    if len(infos) > _MAX_ENTRIES:
        _read("READ_ZIP_LIMIT")
    names: set[str] = set()
    total = 0
    for info in sorted(infos, key=lambda x: x.filename):
        name = info.orig_filename
        normal = posixpath.normpath(name)
        if (
            not name
            or name.startswith("/")
            or "\\" in name
            or "\x00" in name
            or ".." in name.split("/")
            or ":" in name
            or normal in (".", "")
            or normal in names
            or info.flag_bits & 1
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ):
            _read("READ_ZIP_STRUCTURE")
        names.add(normal)
        total += info.file_size
        if (
            info.file_size > _MAX_ENTRY
            or total > _MAX_TOTAL
            or info.file_size > max(info.compress_size, 1) * _MAX_RATIO
        ):
            _read("READ_ZIP_LIMIT")
        lower = normal.lower()
        if (
            lower == "xl/vbaproject.bin"
            or (lower.startswith("xl/externallinks/") and not offline)
            or (_is_connection_member(normal) and (not offline or info.is_dir()))
        ):
            _read("READ_ZIP_STRUCTURE")
        if normal != name.rstrip("/"):
            _read("READ_ZIP_STRUCTURE")
        if offline and _is_connection_rels(normal):
            _read("READ_RELATION")
    return names


def _target(owner: str, target: str) -> str:
    if not target or "\\" in target or "\x00" in target or ":" in target:
        _read("READ_RELATION")
    parts = [] if target.startswith("/") else posixpath.dirname(owner).split("/")
    parts = [p for p in parts if p]
    for segment in target.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                _read("READ_RELATION")
            parts.pop()
        else:
            parts.append(segment)
    if not parts:
        _read("READ_RELATION")
    return "/".join(parts)


def _rels_owner(name: str) -> str:
    if name == "_rels/.rels":
        return ""
    folder, base = posixpath.split(name)
    if posixpath.basename(folder) != "_rels" or not base.endswith(".rels"):
        _read("READ_RELATION")
    return posixpath.join(posixpath.dirname(folder), base[:-5])


def _metadata(
    archive: zipfile.ZipFile, names: set[str], budget: list[int], *, offline: bool = False
) -> tuple[str, dict[str, tuple[str, str]], str | None]:
    if "[Content_Types].xml" not in names or "_rels/.rels" not in names:
        _read("READ_RELATION")
    types: dict[str, str] = {}
    first = True
    for event, elem in _events(archive, "[Content_Types].xml", budget):
        if first:
            if elem.tag != _C + "Types":
                _read("READ_RELATION")
            first = False
        if event == "end" and elem.tag in (_C + "Default", _C + "Override"):
            content_type = elem.get("ContentType", "")
            if "macroenabled" in content_type.lower():
                _read("READ_ZIP_STRUCTURE")
            if elem.tag == _C + "Override":
                path = _target("", elem.get("PartName", ""))
                if path in types:
                    _read("READ_RELATION")
                types[path] = content_type
    relations: dict[str, dict[str, tuple[str, str]]] = {}
    for name in sorted(x for x in names if x.endswith(".rels")):
        owner = _rels_owner(name)
        rels: dict[str, tuple[str, str]] = {}
        seen_ids: set[str] = set()
        first = True
        for event, elem in _events(archive, name, budget):
            if first:
                if elem.tag != _P + "Relationships":
                    _read("READ_RELATION")
                first = False
            if event == "end" and elem.tag == _P + "Relationship":
                mode = elem.get("TargetMode", "Internal")
                ident, kind = elem.get("Id", ""), elem.get("Type", "")
                if mode.lower() == "external":
                    if not offline:
                        _read("READ_ZIP_STRUCTURE")
                    if not ident or ident in seen_ids or not kind:
                        _read("READ_RELATION")
                    seen_ids.add(ident)
                    try:
                        owner_is_payload = not archive.getinfo(owner).is_dir()
                    except KeyError:
                        owner_is_payload = False
                    if not (
                        kind == _REL + "externalLinkPath"
                        and _is_external_part(owner)
                        and not owner.endswith(".rels")
                        and owner in names
                        and owner_is_payload
                    ):
                        _read("READ_ZIP_STRUCTURE")
                    # No Target lookup, navigation entry, cache read or dereference.
                    continue
                if mode.lower() != "internal":
                    _read("READ_RELATION")
                if not ident or ident in seen_ids or not kind:
                    _read("READ_RELATION")
                seen_ids.add(ident)
                target = _target(owner, elem.get("Target", ""))
                if (
                    offline
                    and kind.lower()
                    in {
                        (_REL + role).lower()
                        for role in ("officeDocument", "worksheet", "sharedStrings")
                    }
                    and (_is_external_part(target) or _is_connection_member(target))
                ):
                    _read("READ_RELATION")
                rels[ident] = (target, kind)
        relations[owner] = rels
    roots = [
        path for path, kind in relations.get("", {}).values() if kind == _REL + "officeDocument"
    ]
    if len(roots) != 1 or roots[0] not in names or types.get(roots[0]) != _MAIN_TYPE:
        _read("READ_RELATION")
    workbook = roots[0]
    rels = relations.get(workbook, {})
    shared = [path for path, kind in rels.values() if kind == _REL + "sharedStrings"]
    if len(shared) > 1 or (shared and shared[0] not in names):
        _read("READ_RELATION")
    return workbook, rels, shared[0] if shared else None


def _sheets(
    archive: zipfile.ZipFile,
    workbook: str,
    rels: dict[str, tuple[str, str]],
    names: set[str],
    budget: list[int],
    layout: dict[str, Any],
) -> list[str]:
    sheets: dict[str, str] = {}
    first = True
    for event, elem in _events(archive, workbook, budget):
        if first:
            if elem.tag != _M + "workbook":
                _read("READ_RELATION")
            first = False
        if event == "end" and elem.tag == _M + "sheet":
            name, ident = elem.get("name", ""), elem.get(_R + "id", "")
            if not name or name in sheets or ident not in rels:
                _read("READ_SHEET")
            path, kind = rels[ident]
            if kind != _REL + "worksheet" or path not in names:
                _read("READ_RELATION")
            sheets[name] = path
    if any(spec["sheet_name"] not in sheets for spec in layout["sheets"]):
        _read("READ_SHEET")
    return [sheets[spec["sheet_name"]] for spec in layout["sheets"]]


class _RawCell(NamedTuple):
    kind: str
    formula: bool
    value: str | None


class _Decoded(NamedTuple):
    raw: str | None
    decimal: str | None


def _text(elem: ET.Element) -> str:
    parts: list[str] = []
    for child in elem:
        if child.tag == _M + "t":
            parts.append(child.text or "")
        elif child.tag == _M + "r":
            parts.extend(c.text or "" for c in child if c.tag == _M + "t")
    return "".join(parts)


def _retain(text: str | None, quota: list[int]) -> None:
    if text is not None:
        try:
            size = len(text.encode("utf-8"))
        except UnicodeError:
            _read("READ_CELL_DECODE")
        quota[0] += size
        if size > _MAX_TEXT or quota[0] > _MAX_RETAINED:
            _read("READ_ZIP_LIMIT")


def _sheet_cells(
    archive: zipfile.ZipFile,
    path: str,
    spec: dict[str, Any],
    budget: list[int],
    quota: list[int],
) -> tuple[dict[str, _RawCell], list[str]]:
    wanted = _selected(spec)
    cells: dict[str, _RawCell] = {}
    merges: list[str] = []
    first = True
    for event, elem in _events(archive, path, budget, {_M + "c"}):
        if first:
            if elem.tag != _M + "worksheet":
                _read("READ_SHEET")
            first = False
        if event != "end":
            continue
        if elem.tag == _M + "mergeCell":
            area = elem.get("ref", "")
            if len(area) > 64:
                _read("READ_ZIP_LIMIT")
            # Only same-name-row merges relevant to requested columns are retained.
            if any(
                _source_in_area(c, area) for c in wanted if _coordinate(c)[0] == spec["name_row"]
            ):
                merges.append(area)
                if len(merges) > 256:
                    _read("READ_ZIP_LIMIT")
        elif elem.tag == _M + "c" and elem.get("r") in wanted:
            coordinate = cast(str, elem.get("r"))
            if coordinate in cells:
                _read("READ_CELL_DECODE")
            kind = elem.get("t", "n")
            value_node = elem.find(_M + "v")
            inline = elem.find(_M + "is")
            value = (
                (_text(inline) if inline is not None else None)
                if kind == "inlineStr"
                else (value_node.text if value_node is not None else None)
            )
            _retain(value, quota)
            cells[coordinate] = _RawCell(kind, elem.find(_M + "f") is not None, value)
    return cells, merges


def _source_in_area(cell: str, area: str) -> bool:
    ends = area.split(":")
    if len(ends) != 2:
        _read("READ_CELL_DECODE")
    matches = [_CELL.fullmatch(c) for c in (*ends, cell)]
    if any(m is None for m in matches):
        _read("READ_CELL_DECODE")
    points: list[tuple[int, int]] = []
    for match in matches:
        assert match is not None
        if len(match[1]) > 3 or len(match[2]) > 7:
            _read("READ_CELL_DECODE")
        col = 0
        for char in match[1]:
            col = col * 26 + ord(char) - 64
        points.append((int(match[2]), col))
    (a, b), (c, d), (row, col) = points
    if a > c or b > d:
        _read("READ_CELL_DECODE")
    return a <= row <= c and b <= col <= d


def _shared(
    archive: zipfile.ZipFile,
    path: str | None,
    refs: set[int],
    budget: list[int],
    quota: list[int],
) -> dict[int, str]:
    result: dict[int, str] = {}
    if not refs or path is None:
        return result
    index = 0
    first = True
    for event, elem in _events(archive, path, budget, {_M + "si"}):
        if first:
            if elem.tag != _M + "sst":
                _read("READ_CELL_DECODE")
            first = False
        if event == "end" and elem.tag == _M + "si":
            if index in refs:
                value = _text(elem)
                _retain(value, quota)
                result[index] = value
            index += 1
    return result


def _decimal(value: str) -> str:
    if len(value) > 128 or not _DECIMAL.fullmatch(value):
        _read("READ_CELL_DECODE")
    try:
        number = Decimal(value)
        if not number.is_finite():
            _read("READ_CELL_DECODE")
        return str(number)
    except (InvalidOperation, ValueError):
        _read("READ_CELL_DECODE")


def _decode(cell: _RawCell | None, strings: dict[int, str]) -> _Decoded:
    if cell is None:
        return _Decoded(None, None)
    if cell.formula:
        _read("READ_FORMULA")
    if cell.kind == "b":
        _read("READ_BOOLEAN")
    if cell.kind == "e":
        _read("READ_ERROR_VALUE")
    value = cell.value
    if cell.kind == "s":
        if value is None or len(value) > 10 or not re.fullmatch(r"[0-9]+", value):
            _read("READ_CELL_DECODE")
        if int(value) not in strings:
            _read("READ_CELL_DECODE")
        return _Decoded(strings[int(value)], None)
    if cell.kind in ("inlineStr", "str"):
        return _Decoded(value, None)
    if cell.kind == "n":
        return _Decoded(value, _decimal(value) if value is not None else None)
    _read("READ_CELL_DECODE")


def _result_sheet(
    spec: dict[str, Any],
    cells: dict[str, _Decoded],
    merges: list[str],
    global_missing: list[tuple[str, str, str | None]],
) -> dict[str, Any]:
    name = cast(str, spec["sheet_name"])
    sheet_missing = {"MODEL_ID_UNRESOLVED", "SPEC_VERSION_UNRESOLVED", "EFFECTIVE_DATE_UNRESOLVED"}
    for code in sorted(sheet_missing):
        global_missing.append((code, name, None))

    def cell_at(address: str) -> _Decoded:
        return cells.get(address, _Decoded(None, None))

    def source(address: str) -> dict[str, Any]:
        return {"cell": address, "raw": cell_at(address).raw}

    def note(address: str, code: str) -> dict[str, Any]:
        obj = source(address)
        if obj["raw"] in (None, ""):
            sheet_missing.add(code)
            global_missing.append((code, name, address))
        if obj["raw"] == "":
            sheet_missing.add("EMPTY_VALUE")
            global_missing.append(("EMPTY_VALUE", name, address))
        return obj

    columns: list[dict[str, Any]] = []
    for col in spec["metric_columns"]:
        missing: set[str] = set()
        header_cell = f"{col}{spec['name_row']}"
        relevant = [
            area for area in spec["merged_parent_ranges"] if header_cell in _range(area, spec)
        ]
        actual = [area for area in merges if _source_in_area(header_cell, area)]
        parents: list[dict[str, Any]] = []
        if relevant and actual == relevant:
            header_cell = relevant[0].split(":")[0]
            parents.append(source(header_cell))
            if cell_at(header_cell).raw in (None, ""):
                missing.add("MERGED_PARENT_MISMATCH")
        elif relevant or actual:
            missing.add("MERGED_PARENT_MISMATCH")
        header = source(header_cell)
        if header["raw"] in (None, ""):
            missing.add("HEADER_MISSING")
        unit_cell = f"{col}{spec['unit_or_bin_row']}"
        unit = cell_at(unit_cell).raw
        kind = spec["column_kinds"][col]
        if kind == "unspecified":
            missing.add("UNIT_OR_BIN_UNRESOLVED")
        elif unit in (None, ""):
            missing.add("UNIT_MISSING" if kind == "unit" else "BIN_LABEL_MISSING")
        limits: dict[str, Any] = {}
        for bound, row_key in (("lsl", "lsl_row"), ("usl", "usl_row")):
            address = f"{col}{spec[row_key]}"
            value = cell_at(address)
            raw = value.raw
            dec = _decimal(raw) if raw is not None and raw != "" else None
            limits[bound] = {"cell": address, "raw": value.raw, "decimal_text": dec}
            if dec is not None:
                missing.add(
                    "CUSTOMER_LOWER_CLOSED_UNRESOLVED"
                    if bound == "lsl"
                    else "CUSTOMER_UPPER_CLOSED_UNRESOLVED"
                )
        if all(limits[b]["raw"] in (None, "") for b in ("lsl", "usl")):
            missing.add("CUSTOMER_LIMIT_MISSING")
        internal_cell = f"{col}{spec['internal_row']}"
        internal = cell_at(internal_cell).raw
        internal_decimal = _decimal(internal) if internal and _DECIMAL.fullmatch(internal) else None
        missing.add(
            "INTERNAL_LIMIT_MISSING" if internal in (None, "") else "INTERNAL_DIRECTION_UNRESOLVED"
        )
        missing.update(("OCR_FIELD_UNRESOLVED", "ITEM_CODE_UNRESOLVED"))
        for address in (
            header_cell,
            unit_cell,
            f"{col}{spec['lsl_row']}",
            f"{col}{spec['usl_row']}",
            internal_cell,
        ):
            if cell_at(address).raw == "":
                missing.add("EMPTY_VALUE")
        # One deterministic anchor per column-level diagnostic, never a guessed cell.
        anchors = {
            "UNIT_MISSING": unit_cell,
            "BIN_LABEL_MISSING": unit_cell,
            "UNIT_OR_BIN_UNRESOLVED": unit_cell,
            "CUSTOMER_LOWER_CLOSED_UNRESOLVED": f"{col}{spec['lsl_row']}",
            "CUSTOMER_UPPER_CLOSED_UNRESOLVED": f"{col}{spec['usl_row']}",
            "INTERNAL_LIMIT_MISSING": internal_cell,
            "INTERNAL_DIRECTION_UNRESOLVED": internal_cell,
        }
        for code in sorted(missing):
            global_missing.append((code, name, anchors.get(code, header_cell)))
        columns.append(
            {
                "column": col,
                "header": header,
                "parent_labels": parents,
                "unit_or_bin": {"cell": unit_cell, "raw": unit, "kind": kind},
                "unit_raw": unit if kind == "unit" else None,
                "bin_raw": unit if kind == "bin" else None,
                "customer": {**limits, "lower_closed": None, "upper_closed": None},
                "internal": {
                    "cell": internal_cell,
                    "raw": internal,
                    "decimal_text": internal_decimal,
                    "direction": None,
                },
                "ocr_field_name": None,
                "item_code": None,
                "unresolved": sorted(missing),
            }
        )
    return {
        "sheet_name": name,
        "title": note(spec["title_cell"], "TITLE_MISSING"),
        "revision_note": note(spec["revision_note_cell"], "REVISION_NOTE_MISSING"),
        "metadata_header": note(
            f"{spec['production_date_column']}{spec['metadata_header_row']}",
            "METADATA_HEADER_MISSING",
        ),
        "model_id": None,
        "spec_version": None,
        "formal_effective_date": None,
        "date_mapping": {
            "column": spec["production_date_column"],
            "maps_to_detection_date": spec["production_date_maps_to_detection_date"],
        },
        "columns": columns,
        "unresolved": sorted(sheet_missing),
    }


def inspect_workbook_profile(*, workbook_bytes: bytes, layout_json: str) -> str:
    """Return unpublished candidates from exact declared coordinates, never records.

    This is not a semantic authority, Excel calculation engine, or OS memory sandbox.
    A caller must declare real header positions; arbitrary layouts are not certified.
    """
    return _inspect(workbook_bytes=workbook_bytes, layout_json=layout_json, offline=False)


def inspect_offline_workbook_profile(*, workbook_bytes: bytes, layout_json: str) -> str:
    """Read local static headers while quarantining unused external-link payloads.

    This neither opens external targets nor validates external cache contents.
    """
    return _inspect(workbook_bytes=workbook_bytes, layout_json=layout_json, offline=True)


def _inspect(*, workbook_bytes: bytes, layout_json: str, offline: bool) -> str:
    if not isinstance(workbook_bytes, bytes) or not isinstance(layout_json, str):
        _input("INPUT_SCHEMA")
    if len(workbook_bytes) > _MAX_SOURCE:
        _input("INPUT_LIMIT")
    try:
        encoded = layout_json.encode("utf-8")
    except UnicodeError:
        _input("INPUT_LAYOUT_ENCODING")
    if len(encoded) > _MAX_LAYOUT:
        _input("INPUT_LIMIT")
    layout = _layout(layout_json)
    digest = hashlib.sha256(workbook_bytes).hexdigest()
    if digest != layout["expected_workbook_sha256"]:
        _input("INPUT_SOURCE_MISMATCH")
    budget, quota = [0], [0]
    try:
        with zipfile.ZipFile(io.BytesIO(workbook_bytes), "r") as archive:
            names = _archive_check(archive, offline=offline)
            workbook, rels, shared_path = _metadata(archive, names, budget, offline=offline)
            paths = _sheets(archive, workbook, rels, names, budget, layout)
            raw = [
                _sheet_cells(archive, path, spec, budget, quota)
                for path, spec in zip(paths, layout["sheets"], strict=True)
            ]
            refs = {
                int(cell.value)
                for cells, _ in raw
                for cell in cells.values()
                if cell.kind == "s"
                and cell.value is not None
                and len(cell.value) <= 10
                and re.fullmatch(r"[0-9]+", cell.value)
                and not cell.formula
            }
            strings = _shared(archive, shared_path, refs, budget, quota)
            missing: list[tuple[str, str, str | None]] = []
            if offline and any(
                _is_external_part(info.filename) and not info.is_dir()
                for info in archive.infolist()
            ):
                missing.extend(
                    ("EXTERNAL_LINKS_IGNORED_UNTRUSTED", spec["sheet_name"], None)
                    for spec in layout["sheets"]
                )
            if offline and any(
                _is_connection_member(info.filename) and not info.is_dir()
                for info in archive.infolist()
            ):
                missing.extend(
                    ("CONNECTIONS_IGNORED_UNTRUSTED", spec["sheet_name"], None)
                    for spec in layout["sheets"]
                )
            sheets = []
            for spec, (cells, merges) in zip(layout["sheets"], raw, strict=True):
                decoded = {
                    address: _decode(cells[address], strings)
                    for address in sorted(cells, key=_coordinate)
                }
                sheets.append(_result_sheet(spec, decoded, merges, missing))
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError):
        _read("READ_ZIP_STRUCTURE")
    result = {
        "schema_version": 1,
        "source_sha256": digest,
        "layout_sha256": hashlib.sha256(_canonical(layout).encode("utf-8")).hexdigest(),
        "authority_status": "UNPUBLISHED_CANDIDATE",
        "execution_eligible": False,
        "source_rules_trusted": False,
        "sheets": sheets,
        "unresolved": [
            {"code": code, "sheet": sheet, "cell": cell}
            for code, sheet, cell in sorted(set(missing), key=lambda x: (x[0], x[1], x[2] or ""))
        ],
    }
    output = _canonical(result) + "\n"
    if len(output.encode("utf-8")) > _MAX_OUTPUT:
        _read("READ_ZIP_LIMIT")
    return output
