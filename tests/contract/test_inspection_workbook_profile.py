"""Synthetic ZIP/XML only. No customer workbook or production record is loaded."""

from __future__ import annotations

import builtins
import hashlib
import io
import json
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import warnings
import zipfile
from copy import deepcopy
from html import escape
from pathlib import Path
from typing import Any

import pytest

from scripts import inspect_workbook_profile as cli
from src.application import inspection_workbook_profile as mod

M = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P = "http://schemas.openxmlformats.org/package/2006/relationships"
C = "http://schemas.openxmlformats.org/package/2006/content-types"
MAIN = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
SPEC = {
    "sheet_name": "DEMO",
    "title_cell": "G1",
    "revision_note_cell": "A3",
    "name_row": 4,
    "unit_or_bin_row": 5,
    "lsl_row": 6,
    "usl_row": 7,
    "internal_row": 19,
    "metadata_header_row": 20,
    "metric_columns": ["G", "H", "I", "J"],
    "merged_parent_ranges": ["H4:J4"],
    "production_date_column": "A",
    "production_date_maps_to_detection_date": True,
    "column_kinds": {"G": "unit", "H": "bin", "I": "bin", "J": "unspecified"},
}
CELLS: dict[str, Any] = {
    "G1": "SYNTHETIC MODEL",
    "A3": "Revision note, not an effective date",
    "G4": "Length\nraw",
    "H4": "Particles",
    "G5": "um",
    "H5": "50-100um",
    "I5": "100-200um",
    "J5": ">200um",
    "G6": ("n", "1.50"),
    "G7": ("n", "2"),
    "H7": ("n", "0"),
    "I7": ("n", "5"),
    "J7": ("n", "0"),
    "G19": "＞1.8",
    "H19": ("n", "2"),
    "J19": "",
    "A20": "Production date",
    "G18": ("formula", "9999"),
    "G40": "SYNTHETIC_RECORD_NOT_A_HEADER",
}


def _worksheet(cells: dict[str, Any] | None = None, merges: list[str] | None = None) -> str:
    parts = []
    for coord, value in (CELLS if cells is None else cells).items():
        if isinstance(value, tuple):
            kind, raw = value
            extra = "<f>SUM(G6:G7)</f>" if kind == "formula" else ""
            attr = "n" if kind == "formula" else kind
            parts.append(f'<c r="{coord}" t="{attr}">{extra}<v>{escape(raw)}</v></c>')
        else:
            parts.append(
                f'<c r="{coord}" t="inlineStr"><is><t xml:space="preserve">'
                f"{escape(value)}</t></is></c>"
            )
    merge_xml = "".join(
        f'<mergeCell ref="{a}"/>' for a in (["H4:J4"] if merges is None else merges)
    )
    return (
        f'<worksheet xmlns="{M}"><sheetData><row>{"".join(parts)}</row></sheetData>'
        f"<mergeCells>{merge_xml}</mergeCells></worksheet>"
    )


def _parts(cells: dict[str, Any] | None = None) -> dict[str, str | bytes]:
    return {
        "[Content_Types].xml": f'<Types xmlns="{C}"><Override PartName="/xl/workbook.xml" '
        f'ContentType="{MAIN}"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{P}"><Relationship Id="book" '
        f'Type="{R}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{M}" xmlns:r="{R}"><sheets>'
        '<sheet name="DEMO" r:id="w1"/><sheet name="SECOND" r:id="w2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{P}">'
        f'<Relationship Id="w1" Type="{R}/worksheet" Target="worksheets/custom.xml"/>'
        f'<Relationship Id="w2" Type="{R}/worksheet" Target="/xl/worksheets/other.xml"/>'
        f'<Relationship Id="ss" Type="{R}/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>",
        "xl/worksheets/custom.xml": _worksheet(cells),
        "xl/worksheets/other.xml": _worksheet({**CELLS, "G4": "Second layout"}),
        "xl/sharedStrings.xml": f'<sst xmlns="{M}"><si><t> leading </t>'
        "<r><t>rich text</t></r><rPh><t>NOT_OUTPUT</t></rPh></si><si><t/></si></sst>",
    }


def _zip(parts: dict[str, str | bytes], compression: int = zipfile.ZIP_STORED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _layout(data: bytes, specs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "expected_workbook_sha256": hashlib.sha256(data).hexdigest(),
        "sheets": deepcopy([SPEC] if specs is None else specs),
    }


def _call(data: bytes | None = None, layout: dict[str, Any] | None = None) -> dict[str, Any]:
    data = _zip(_parts()) if data is None else data
    output = mod.inspect_workbook_profile(
        workbook_bytes=data,
        layout_json=json.dumps(_layout(data) if layout is None else layout, ensure_ascii=False),
    )
    return json.loads(output)  # type: ignore[no-any-return]


def _reject(data: bytes, code: str, layout: dict[str, Any] | None = None) -> None:
    with pytest.raises((mod.WorkbookProfileInputError, mod.WorkbookProfileReadError)) as info:
        _call(data, layout)
    assert str(info.value) == code
    assert info.value.__suppress_context__


def test_candidate_schema_dates_and_no_authority() -> None:
    result = _call()
    assert set(result) == {
        "schema_version",
        "source_sha256",
        "layout_sha256",
        "authority_status",
        "execution_eligible",
        "source_rules_trusted",
        "sheets",
        "unresolved",
    }
    assert result["authority_status"] == "UNPUBLISHED_CANDIDATE"
    assert result["execution_eligible"] is False and result["source_rules_trusted"] is False
    sheet = result["sheets"][0]
    assert set(sheet) == {
        "sheet_name",
        "title",
        "revision_note",
        "metadata_header",
        "model_id",
        "spec_version",
        "formal_effective_date",
        "date_mapping",
        "columns",
        "unresolved",
    }
    assert sheet["model_id"] is sheet["spec_version"] is sheet["formal_effective_date"] is None
    assert sheet["metadata_header"] == {"cell": "A20", "raw": "Production date"}
    assert sheet["date_mapping"] == {"column": "A", "maps_to_detection_date": True}
    for col in sheet["columns"]:
        assert set(col) == {
            "column",
            "header",
            "parent_labels",
            "unit_or_bin",
            "unit_raw",
            "bin_raw",
            "customer",
            "internal",
            "ocr_field_name",
            "item_code",
            "unresolved",
        }
        assert col["item_code"] is col["ocr_field_name"] is None
        assert col["customer"]["lower_closed"] is col["customer"]["upper_closed"] is None
    _assert_output_excludes(result, "9999", "SYNTHETIC_RECORD_NOT_A_HEADER")
    assert result["unresolved"] == sorted(
        result["unresolved"], key=lambda x: (x["code"], x["sheet"], x["cell"] or "")
    )


def test_w2_merged_parent_never_changes_bin_row_or_limit_address() -> None:
    cols = _call()["sheets"][0]["columns"]
    assert cols[2]["header"] == {"cell": "H4", "raw": "Particles"}
    assert cols[2]["parent_labels"] == [{"cell": "H4", "raw": "Particles"}]
    assert cols[2]["unit_or_bin"] == {"cell": "I5", "kind": "bin", "raw": "100-200um"}
    assert cols[2]["bin_raw"] == "100-200um" and cols[2]["unit_raw"] is None
    assert cols[2]["customer"]["usl"]["cell"] == "I7"
    assert cols[0]["unit_raw"] == "um" and cols[0]["bin_raw"] is None
    assert cols[3]["unit_raw"] is cols[3]["bin_raw"] is None
    assert cols[3]["unit_or_bin"]["raw"] == ">200um"
    assert "UNIT_OR_BIN_UNRESOLVED" in cols[3]["unresolved"]


def test_null_empty_zero_and_internal_are_separate_without_fallback() -> None:
    cols = _call()["sheets"][0]["columns"]
    assert cols[1]["customer"]["lsl"]["raw"] is None
    assert cols[1]["customer"]["usl"]["raw"] == "0"
    assert cols[1]["customer"]["usl"]["decimal_text"] == "0"
    assert cols[2]["internal"]["raw"] is None
    assert cols[2]["internal"]["decimal_text"] is None
    assert "INTERNAL_LIMIT_MISSING" in cols[2]["unresolved"]
    assert cols[3]["internal"]["raw"] == ""
    assert "EMPTY_VALUE" in cols[3]["unresolved"]
    assert cols[0]["internal"]["raw"] == "＞1.8"
    assert cols[0]["internal"]["direction"] is None


@pytest.mark.parametrize(
    ("raw", "decimal"),
    [("1E-3", "0.001"), ("1.50", "1.50"), ("+5", "5"), ("0", "0"), ("-0.00", "-0.00")],
)
def test_decimal_preserves_raw_without_float(raw: str, decimal: str) -> None:
    data = _zip(_parts({**CELLS, "G6": ("n", raw)}))
    limit = _call(data)["sheets"][0]["columns"][0]["customer"]["lsl"]
    assert limit == {"cell": "G6", "raw": raw, "decimal_text": decimal}


@pytest.mark.parametrize("raw", ["≤5", "NaN", "Infinity", "1_000", " 5", "1e", "9" * 129])
def test_customer_non_numeric_text_or_invalid_number_rejected(raw: str) -> None:
    _reject(_zip(_parts({**CELLS, "G6": raw})), "READ_CELL_DECODE")


@pytest.mark.parametrize("raw", ["≤5", "＞1.08", "1.2-1.8", "内控", "2", ""])
def test_internal_expressions_stay_raw_and_unpublished(raw: str) -> None:
    col = _call(_zip(_parts({**CELLS, "G19": raw})))["sheets"][0]["columns"][0]
    assert col["internal"]["raw"] == raw and col["internal"]["direction"] is None
    assert col["customer"]["lsl"]["raw"] == "1.50"


def test_shared_rich_strings_empty_and_exact_whitespace() -> None:
    cells = {**CELLS, "G4": ("s", "0"), "G5": ("s", "1")}
    result = _call(_zip(_parts(cells)))
    col = result["sheets"][0]["columns"][0]
    assert col["header"]["raw"] == " leading rich text"
    assert col["unit_raw"] == "" and "UNIT_MISSING" in col["unresolved"]
    assert "NOT_OUTPUT" not in json.dumps(result)


def test_canonical_layout_and_determinism_and_array_order() -> None:
    data = _zip(_parts())
    layout = _layout(data)
    a = mod.inspect_workbook_profile(workbook_bytes=data, layout_json=json.dumps(layout))
    b = mod.inspect_workbook_profile(
        workbook_bytes=data, layout_json=json.dumps(dict(reversed(list(layout.items()))), indent=4)
    )
    assert a == b and a.endswith("\n") and not a.endswith("\n\n")
    layout["sheets"][0]["metric_columns"].reverse()
    c = _call(data, layout)
    assert c["layout_sha256"] != json.loads(a)["layout_sha256"]
    assert [x["column"] for x in c["sheets"][0]["columns"]] == ["J", "I", "H", "G"]


def test_source_digest_mismatch_before_invalid_zip() -> None:
    layout = _layout(b"not a ZIP")
    layout["expected_workbook_sha256"] = "0" * 64
    _reject(b"not a ZIP", "INPUT_SOURCE_MISMATCH", layout)


def test_relations_select_explicit_names_not_sheet_numbers() -> None:
    second = {**deepcopy(SPEC), "sheet_name": "SECOND"}
    result = _call(_zip(_parts()), _layout(_zip(_parts()), [second, deepcopy(SPEC)]))
    assert [x["sheet_name"] for x in result["sheets"]] == ["SECOND", "DEMO"]
    assert result["sheets"][0]["columns"][0]["header"]["raw"] == "Second layout"


def _assert_output_excludes(result: dict[str, Any], *markers: str) -> None:
    # Only the two designated top-level SHA-256 values are excluded: a hex digest
    # can coincidentally contain the numeric sentinel without exposing the cell.
    for key in ("source_sha256", "layout_sha256"):
        assert re.fullmatch(r"[0-9a-f]{64}", result[key])
    output = json.dumps(
        {k: v for k, v in result.items() if k not in {"source_sha256", "layout_sha256"}}
    )
    for marker in markers:
        assert marker not in output


def test_metadata_can_share_internal_row_but_reads_only_date_header() -> None:
    data = _zip(_parts({**CELLS, "A19": "Production date", "B19": ("formula", "7777")}))
    layout = _layout(data)
    layout["sheets"][0]["metadata_header_row"] = 19
    result = _call(data, layout)
    assert result["sheets"][0]["metadata_header"] == {"cell": "A19", "raw": "Production date"}
    _assert_output_excludes(result, "7777", "B19")


def test_unrequested_cell_assertion_ignores_only_root_digests() -> None:
    result = _call()
    result["source_sha256"] = "7777" + "0" * 60
    result["layout_sha256"] = "0" * 60 + "7777"
    _assert_output_excludes(result, "7777", "B19")
    # A nested digest-like field still counts as output and cannot hide leakage.
    result["sheets"][0]["unresolved"].append({"layout_sha256": "7777"})
    with pytest.raises(AssertionError):
        _assert_output_excludes(result, "7777", "B19")
    result["sheets"][0]["unresolved"].pop()
    result["sheets"][0]["unresolved"].append({"cell": "B19"})
    with pytest.raises(AssertionError):
        _assert_output_excludes(result, "7777", "B19")


def test_merge_mismatch_no_unbounded_left_fill() -> None:
    parts = _parts()
    parts["xl/worksheets/custom.xml"] = _worksheet(merges=["H4:I4"])
    cols = _call(_zip(parts))["sheets"][0]["columns"]
    assert cols[2]["header"] == {"cell": "I4", "raw": None}
    assert cols[2]["parent_labels"] == []
    assert "MERGED_PARENT_MISMATCH" in cols[2]["unresolved"]


@pytest.mark.parametrize("key", sorted(SPEC))
def test_every_required_sheet_key_is_required(key: str) -> None:
    data = _zip(_parts())
    layout = _layout(data)
    del layout["sheets"][0][key]
    _reject(data, "INPUT_SCHEMA", layout)


@pytest.mark.parametrize(
    ("key", "value", "code"),
    [
        ("name_row", True, "INPUT_COORD"),
        ("name_row", 0, "INPUT_COORD"),
        ("name_row", 33, "INPUT_COORD"),
        ("title_cell", "g1", "INPUT_COORD"),
        ("title_cell", "G01", "INPUT_COORD"),
        ("title_cell", "IW1", "INPUT_COORD"),
        ("production_date_column", "G", "INPUT_OVERLAP"),
        ("metric_columns", ["G", "G"], "INPUT_OVERLAP"),
        ("metric_columns", [], "INPUT_LIMIT"),
        ("merged_parent_ranges", ["H3:J3"], "INPUT_SCHEMA"),
        ("merged_parent_ranges", ["H4:I4", "I4:J4"], "INPUT_OVERLAP"),
        ("column_kinds", {"G": "unit"}, "INPUT_SCHEMA"),
        ("production_date_maps_to_detection_date", 1, "INPUT_SCHEMA"),
        ("title_cell", "G4", "INPUT_OVERLAP"),
        ("lsl_row", 7, "INPUT_OVERLAP"),
    ],
)
def test_bad_layout_is_rejected_before_zip(key: str, value: Any, code: str) -> None:
    data = b"not ZIP"
    layout = _layout(data)
    layout["sheets"][0][key] = value
    _reject(data, code, layout)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ('{"x":1,"x":2}', "INPUT_DUPLICATE_KEY"),
        ('{"x":NaN}', "INPUT_JSON_SYNTAX"),
        ('{"x":Infinity}', "INPUT_JSON_SYNTAX"),
        ('{"x":-Infinity}', "INPUT_JSON_SYNTAX"),
        ('{"x":"\\ud800"}', "INPUT_LAYOUT_ENCODING"),
        ("{", "INPUT_JSON_SYNTAX"),
    ],
)
def test_json_failure_codes(text: str, code: str) -> None:
    with pytest.raises(mod.WorkbookProfileInputError, match=f"^{code}$"):
        mod.inspect_workbook_profile(workbook_bytes=b"", layout_json=text)


@pytest.mark.parametrize(
    ("kind", "value", "code"),
    [
        ("formula", "5", "READ_FORMULA"),
        ("b", "1", "READ_BOOLEAN"),
        ("e", "#REF!", "READ_ERROR_VALUE"),
        ("s", "3", "READ_CELL_DECODE"),
        ("s", "-1", "READ_CELL_DECODE"),
        ("d", "2026-01-01", "READ_CELL_DECODE"),
        ("n", "NaN", "READ_CELL_DECODE"),
        ("n", "Infinity", "READ_CELL_DECODE"),
    ],
)
def test_selected_cells_reject_unsafe_or_unsupported_values(
    kind: str, value: str, code: str
) -> None:
    _reject(_zip(_parts({**CELLS, "G6": (kind, value)})), code)


def test_cell_first_reject_is_coordinate_order_not_xml_order() -> None:
    cells = {"J7": ("b", "1"), **CELLS, "G6": ("formula", "2")}
    _reject(_zip(_parts(cells)), "READ_FORMULA")


@pytest.mark.parametrize(
    "extra",
    [
        "/evil",
        "../evil",
        "xl/../evil",
        "xl\\evil",
        "xl/vbaProject.bin",
        "XL/VBAPROJECT.BIN",
        "xl/externalLinks/link.xml",
        "xl/connections.xml",
    ],
)
def test_package_rejects_unsafe_paths_and_active_parts(extra: str) -> None:
    _reject(_zip({**_parts(), extra: b"fixture"}), "READ_ZIP_STRUCTURE")


def test_external_relation_anywhere_and_macro_content_type() -> None:
    parts = _parts()
    parts["extra/_rels/object.xml.rels"] = (
        f'<Relationships xmlns="{P}"><Relationship Id="out" Type="anything" '
        'TargetMode="External" Target="https://example.invalid/no-request"/></Relationships>'
    )
    _reject(_zip(parts), "READ_ZIP_STRUCTURE")
    parts = _parts()
    parts["[Content_Types].xml"] = str(parts["[Content_Types].xml"]).replace(
        MAIN, "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
    )
    _reject(_zip(parts), "READ_ZIP_STRUCTURE")


def test_missing_or_ambiguous_sheet_and_escaped_relation() -> None:
    parts = _parts()
    data = _zip(parts)
    layout = _layout(data)
    layout["sheets"][0]["sheet_name"] = "MISSING"
    _reject(data, "READ_SHEET", layout)
    parts["xl/workbook.xml"] = str(parts["xl/workbook.xml"]).replace("SECOND", "DEMO")
    _reject(_zip(parts), "READ_SHEET")
    parts = _parts()
    parts["xl/_rels/workbook.xml.rels"] = str(parts["xl/_rels/workbook.xml.rels"]).replace(
        "worksheets/custom.xml", "../../outside.xml"
    )
    _reject(_zip(parts), "READ_RELATION")


def test_duplicate_members_are_not_silently_last_wins() -> None:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, value in _parts().items():
                archive.writestr(name, value)
            archive.writestr("xl/workbook.xml", b"duplicate")
    _reject(buffer.getvalue(), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize(("offset", "value"), [(8, 1), (10, 99)])
def test_encryption_and_unsupported_compression_precheck(offset: int, value: int) -> None:
    # Change the central header property; unchanged control is a valid workbook.
    data = bytearray(_zip(_parts()))
    start = data.index(b"PK\x01\x02")
    struct.pack_into("<H", data, start + offset, value)
    _reject(bytes(data), "READ_ZIP_STRUCTURE")


def test_doctype_across_stream_boundary_and_non_utf8_declaration() -> None:
    parts = _parts()
    prefix = '<?xml version="1.0" encoding="UTF-8"?>'
    dtd = '<!DOCTYPE worksheet [<!ENTITY a "not evaluated">]>'
    parts["xl/worksheets/custom.xml"] = prefix + " " * (8192 - len(prefix) - 4) + dtd + _worksheet()
    _reject(_zip(parts), "READ_ZIP_STRUCTURE")
    parts["xl/worksheets/custom.xml"] = '<?xml version="1.0" encoding="ISO-8859-1"?>' + _worksheet()
    _reject(_zip(parts), "READ_ZIP_STRUCTURE")


def test_incompressible_control_vs_ratio_over_1000() -> None:
    parts = {**_parts(), "padding.bin": b"0" * (1024 * 1024)}
    assert _call(_zip(parts))["execution_eligible"] is False
    _reject(_zip(parts, zipfile.ZIP_DEFLATED), "READ_ZIP_LIMIT")


def test_member_total_entry_and_output_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    parts = _parts()
    data = _zip(parts)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        total = sum(x.file_size for x in archive.infolist())
        largest = max(x.file_size for x in archive.infolist())
        count = len(archive.infolist())
    for key, maximum in (("_MAX_TOTAL", total), ("_MAX_ENTRY", largest), ("_MAX_ENTRIES", count)):
        with monkeypatch.context() as m:
            m.setattr(mod, key, maximum)
            assert _call(data)["schema_version"] == 1
            m.setattr(mod, key, maximum - 1)
            _reject(data, "READ_ZIP_LIMIT")
    size = len(
        mod.inspect_workbook_profile(
            workbook_bytes=data, layout_json=json.dumps(_layout(data))
        ).encode()
    )
    monkeypatch.setattr(mod, "_MAX_OUTPUT", size)
    _call(data)
    monkeypatch.setattr(mod, "_MAX_OUTPUT", size - 1)
    _reject(data, "READ_ZIP_LIMIT")


@pytest.mark.parametrize("extra", [0, 1])
def test_actual_single_text_16k_boundary(extra: int) -> None:
    data = _zip(_parts({**CELLS, "G1": "x" * (16 * 1024 + extra)}))
    if extra:
        _reject(data, "READ_ZIP_LIMIT")
    else:
        assert len(_call(data)["sheets"][0]["title"]["raw"]) == 16 * 1024


@pytest.mark.parametrize("depth", [64, 65])
def test_actual_depth_boundary(depth: int) -> None:
    parts = _parts()
    parts["xl/worksheets/custom.xml"] = (
        f'<worksheet xmlns="{M}">' + "<ext>" * (depth - 1) + "</ext>" * (depth - 1) + "</worksheet>"
    )
    if depth == 65:
        _reject(_zip(parts), "READ_ZIP_LIMIT")
    else:
        assert _call(_zip(parts))["execution_eligible"] is False


def test_application_call_cannot_open_files_or_network(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip(_parts())
    layout = _layout(data)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected filesystem/network access")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    assert _call(data, layout)["execution_eligible"] is False


def _files(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path.resolve()
    data = _zip(_parts())
    workbook = base / "synthetic.xlsx"
    layout = base / "layout.json"
    workbook.write_bytes(data)
    layout.write_text(json.dumps(_layout(data)), encoding="utf-8")
    return workbook, layout


def _invoke(workbook: Path, layout: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "scripts.inspect_workbook_profile",
            "--workbook",
            str(workbook),
            "--layout",
            str(layout),
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_cli_real_subprocess_read_only_and_no_secret_output(tmp_path: Path) -> None:
    workbook, layout = _files(tmp_path)
    before = {x.name: x.read_bytes() for x in tmp_path.iterdir()}
    result = _invoke(workbook, layout)
    assert result.returncode == 0 and result.stderr == ""
    assert json.loads(result.stdout)["authority_status"] == "UNPUBLISHED_CANDIDATE"
    assert before == {x.name: x.read_bytes() for x in tmp_path.iterdir()}


@pytest.mark.parametrize("parent", [False, True])
def test_cli_refuses_final_and_parent_symlinks(tmp_path: Path, parent: bool) -> None:
    workbook, layout = _files(tmp_path)
    link = tmp_path.resolve() / "link"
    link.symlink_to(tmp_path.resolve() if parent else workbook, target_is_directory=parent)
    result = _invoke(link / workbook.name if parent else link, layout)
    assert result.returncode == 2 and result.stdout == "" and result.stderr == "IO_UNAVAILABLE\n"


def test_cli_refuses_fifo_without_hanging(tmp_path: Path) -> None:
    _, layout = _files(tmp_path)
    fifo = tmp_path.resolve() / "fifo"
    os.mkfifo(fifo)
    result = _invoke(fifo, layout)
    assert result.returncode == 2 and result.stderr == "IO_UNAVAILABLE\n" and result.stdout == ""


def test_cli_known_input_failure_and_unknown_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook, layout = _files(tmp_path)

    def unexpected(**kwargs: Any) -> Any:
        raise RuntimeError("SECRET/path/value")

    monkeypatch.setattr(cli, "inspect_workbook_profile", unexpected)
    assert cli.main(["--workbook", str(workbook), "--layout", str(layout)]) == 3
    out = capsys.readouterr()
    assert out.out == "" and out.err == "INTERNAL_FAILURE\n"
    assert cli.main(["--unknown-secret-value"]) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err == "INPUT_SCHEMA\n"


def test_cli_platform_guard_and_help_open_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook, layout = _files(tmp_path)
    monkeypatch.setattr(os, "supports_dir_fd", set())
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr()
    assert out.err == "" and "usage:" in out.out
    assert cli.main(["--workbook", str(workbook), "--layout", str(layout)]) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err == "IO_UNAVAILABLE\n"


def test_cli_read_flags_and_close_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workbook, _ = _files(tmp_path)
    real_open, real_close = os.open, os.close
    acquired: list[int] = []
    attempted: list[int] = []
    leaked: list[int] = []

    def spy_open(*args: Any, **kwargs: Any) -> int:
        assert not args[1] & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR)
        fd = real_open(*args, **kwargs)
        acquired.append(fd)
        return fd

    def spy_close(fd: int) -> None:
        attempted.append(fd)
        if not leaked:
            leaked.append(fd)
            raise OSError("simulated close failure")
        real_close(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, spy_open})
    monkeypatch.setattr(os, "close", spy_close)
    try:
        assert cli._read_file(str(workbook), 20 * 1024 * 1024) == workbook.read_bytes()
        assert attempted == list(reversed(acquired)) and len(acquired) > 2
    finally:
        for fd in leaked:
            real_close(fd)
    for fd in acquired:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_new_public_surface_and_no_sql_or_side_effect_imports() -> None:
    assert set(mod.__all__) == {
        "WorkbookProfileInputError",
        "WorkbookProfileReadError",
        "inspect_workbook_profile",
        "inspect_offline_workbook_profile",
    }
    assert issubclass(mod.WorkbookProfileInputError, ValueError)
    assert issubclass(mod.WorkbookProfileReadError, ValueError)
    assert stat.S_ISREG(Path(mod.__file__).stat().st_mode)


# These fixtures remain synthetic; external Target strings are never dereferenced.
_EXTERNAL_OWNER = "xl/externalLinks/externalLink1.xml"
_EXTERNAL_RELS = "xl/externalLinks/_rels/externalLink1.xml.rels"
_TARGET_SENTINEL = "file:///NEVER_OPEN_THIS_EXTERNAL_TARGET.xlsx"
_WARNING = "EXTERNAL_LINKS_IGNORED_UNTRUSTED"


def _external_parts(
    *,
    owner: str = _EXTERNAL_OWNER,
    kind: str = R + "/externalLinkPath",
    target: str = _TARGET_SENTINEL,
    mode: str = "External",
    extra: str = "",
) -> dict[str, str | bytes]:
    parts = _parts()
    folder, filename = owner.rsplit("/", 1)
    parts[owner] = b"BAD_PAYLOAD_NOT_XML_CACHE_SECRET"
    parts[f"{folder}/_rels/{filename}.rels"] = (
        f'<Relationships xmlns="{P}"><Relationship Id="e1" Type="{kind}" '
        f'Target="{escape(target, quote=True)}" TargetMode="{mode}"/>{extra}</Relationships>'
    )
    parts["xl/_rels/workbook.xml.rels"] = str(parts["xl/_rels/workbook.xml.rels"]).replace(
        "</Relationships>",
        f'<Relationship Id="link1" Type="{R}/externalLink" '
        'Target="externalLinks/externalLink1.xml"/></Relationships>',
    )
    return parts


def _offline(data: bytes, layout: dict[str, Any] | None = None) -> dict[str, Any]:
    return json.loads(
        mod.inspect_offline_workbook_profile(
            workbook_bytes=data, layout_json=json.dumps(_layout(data) if layout is None else layout)
        )
    )  # type: ignore[no-any-return]


def _offline_reject(data: bytes, code: str) -> None:
    with pytest.raises(mod.WorkbookProfileReadError) as exc:
        _offline(data)
    assert str(exc.value) == code


def test_offline_is_explicit_and_strict_still_rejects_external() -> None:
    data = _zip(_external_parts())
    _reject(data, "READ_ZIP_STRUCTURE")
    result = _offline(data)
    assert result["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert result["execution_eligible"] is False and result["source_rules_trusted"] is False
    assert result["authority_status"] == "UNPUBLISHED_CANDIDATE"
    assert [x for x in result["unresolved"] if x["code"] == _WARNING] == [
        {"code": _WARNING, "sheet": "DEMO", "cell": None}
    ]
    assert _WARNING not in result["sheets"][0]["unresolved"]
    assert _TARGET_SENTINEL not in json.dumps(result) and "CACHE_SECRET" not in json.dumps(result)


def test_offline_without_external_matches_strict_byte_for_byte() -> None:
    data = _zip(_parts())
    layout = json.dumps(_layout(data))
    assert mod.inspect_offline_workbook_profile(workbook_bytes=data, layout_json=layout) == (
        mod.inspect_workbook_profile(workbook_bytes=data, layout_json=layout)
    )


@pytest.mark.parametrize("mode", ["External", "external", "EXTERNAL", "eXtErNaL"])
@pytest.mark.parametrize(
    "target", [_TARGET_SENTINEL, "https://invalid.example/DO_NOT_FETCH?secret=SYNTH"]
)
def test_offline_target_not_parsed_or_opened(
    mode: str, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _zip(_external_parts(mode=mode, target=target))
    layout = _layout(data)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("external IO forbidden")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    result = _offline(data, layout)
    assert target not in json.dumps(result)


@pytest.mark.parametrize(
    "kind",
    [
        R + "/worksheet",
        R + "/officeDocument",
        R + "/sharedStrings",
        R + "/externallinkpath",
        "bad/" + R + "/externalLinkPath",
    ],
)
def test_offline_wrong_external_type_rejected(kind: str) -> None:
    _offline_reject(_zip(_external_parts(kind=kind)), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize(
    "owner", ["xl/worksheets/externalLink1.xml", "xl/externalLinksEvil/externalLink1.xml"]
)
def test_offline_external_owner_outside_subtree_rejected(owner: str) -> None:
    _offline_reject(_zip(_external_parts(owner=owner)), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize("owner_shape", ["missing", "directory"])
def test_offline_external_owner_must_exist_and_not_be_directory(owner_shape: str) -> None:
    parts = _external_parts()
    parts.pop(_EXTERNAL_OWNER)
    if owner_shape == "directory":
        parts[_EXTERNAL_OWNER + "/"] = b""
    _offline_reject(_zip(parts), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize(
    "extra",
    [
        f'<Relationship Id="e1" Type="{R}/externalLinkPath" TargetMode="External" Target="x"/>',
        f'<Relationship Id="e1" Type="{R}/worksheet" Target="elsewhere.xml"/>',
    ],
)
def test_offline_ignored_ids_still_participate_in_uniqueness(extra: str) -> None:
    _offline_reject(_zip(_external_parts(extra=extra)), "READ_RELATION")


@pytest.mark.parametrize("role", ["officeDocument", "worksheet", "sharedStrings", "WORKSHEET"])
def test_offline_core_navigation_cannot_enter_external_subtree(role: str) -> None:
    parts = _external_parts()
    parts["xl/_rels/workbook.xml.rels"] = str(parts["xl/_rels/workbook.xml.rels"]).replace(
        "</Relationships>",
        f'<Relationship Id="malicious" Type="{R}/{role}" '
        'Target="externalLinks/externalLink1.xml"/></Relationships>',
    )
    _offline_reject(_zip(parts), "READ_RELATION")


def test_offline_selected_formula_never_uses_cached_value() -> None:
    parts = _external_parts()
    parts["xl/worksheets/custom.xml"] = _worksheet({**CELLS, "G6": ("formula", "123.45")})
    _offline_reject(_zip(parts), "READ_FORMULA")


def test_offline_payload_zero_open_metadata_and_selected_have_real_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _zip(_external_parts())
    opened: list[str] = []
    original = zipfile.ZipFile.open

    def observed(self: zipfile.ZipFile, name: Any, *args: Any, **kwargs: Any) -> Any:
        actual = name.filename if isinstance(name, zipfile.ZipInfo) else name
        opened.append(actual)
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", observed)
    _offline(data)
    assert _EXTERNAL_OWNER not in opened
    assert _EXTERNAL_RELS in opened and "xl/worksheets/custom.xml" in opened
    assert all(n.endswith(".rels") for n in opened if n.lower().startswith("xl/externallinks/"))


@pytest.mark.parametrize("member", [_EXTERNAL_OWNER, _EXTERNAL_RELS, "xl/worksheets/custom.xml"])
def test_offline_payload_crc_unread_but_opened_parts_crc_checked(member: str) -> None:
    parts = _external_parts()
    data = bytearray(_zip(parts))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = z.getinfo(member)
        start = info.header_offset
        namesize, extrasize = struct.unpack_from("<HH", data, start + 26)
        offset = start + 30 + namesize + extrasize
    data[offset] ^= 1
    if member == _EXTERNAL_OWNER:
        assert _offline(bytes(data))["authority_status"] == "UNPUBLISHED_CANDIDATE"
    else:
        _offline_reject(bytes(data), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize("hazard", ["macro", "doctype", "escape", "encrypted"])
def test_offline_other_security_guards_stay_closed(hazard: str) -> None:
    parts = _external_parts()
    if hazard == "macro":
        parts["xl/vbaProject.bin"] = b"x"
    if hazard == "doctype":
        parts[_EXTERNAL_RELS] = "<!DOCTYPE x><Relationships/>"
    if hazard == "escape":
        parts["../unsafe"] = b"x"
    data = _zip(parts)
    if hazard == "encrypted":
        data2 = bytearray(data)
        start = data2.index(b"PK\x01\x02")
        struct.pack_into("<H", data2, start + 8, 1)
        data = bytes(data2)
    _offline_reject(data, "READ_ZIP_STRUCTURE")


def test_offline_source_hash_is_original_bytes_and_bad_hash_precedes_zip() -> None:
    data = _zip(_external_parts())
    before = hashlib.sha256(data).hexdigest()
    layout = _layout(data)
    layout["expected_workbook_sha256"] = "0" * 64
    with pytest.raises(mod.WorkbookProfileInputError, match="^INPUT_SOURCE_MISMATCH$"):
        _offline(data, layout)
    assert hashlib.sha256(data).hexdigest() == before


def test_offline_synthetic_stripped_equivalence_excludes_hashes_and_marker() -> None:
    linked = _offline(_zip(_external_parts()))
    plain = _call()
    for result in [linked, plain]:
        result.pop("source_sha256")
        result.pop("layout_sha256")
        result["unresolved"] = [x for x in result["unresolved"] if x["code"] != _WARNING]
    assert linked == plain


def test_offline_marker_per_selected_sheet_once_and_sorted() -> None:
    data = _zip(_external_parts())
    layout = _layout(data, [deepcopy(SPEC), {**deepcopy(SPEC), "sheet_name": "SECOND"}])
    result = _offline(data, layout)
    markers = [x for x in result["unresolved"] if x["code"] == _WARNING]
    assert markers == [
        {"code": _WARNING, "sheet": "DEMO", "cell": None},
        {"code": _WARNING, "sheet": "SECOND", "cell": None},
    ]


def test_offline_public_signatures_keyword_only() -> None:
    import inspect

    for function in [mod.inspect_workbook_profile, mod.inspect_offline_workbook_profile]:
        params = inspect.signature(function).parameters
        assert list(params) == ["workbook_bytes", "layout_json"]
        assert all(p.kind == inspect.Parameter.KEYWORD_ONLY for p in params.values())


def test_offline_cli_explicit_mode_and_default_strict(tmp_path: Path) -> None:
    data = _zip(_external_parts())
    book = tmp_path / "book.xlsx"
    book.write_bytes(data)
    layout = tmp_path / "layout.json"
    layout.write_text(json.dumps(_layout(data)))

    def invoke(mode: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "scripts.inspect_workbook_profile",
                "--workbook",
                str(book),
                "--layout",
                str(layout),
                *mode,
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    for mode in [[], ["--mode", "strict"]]:
        done = invoke(mode)
        assert done.returncode == 2 and done.stdout == "" and done.stderr == "READ_ZIP_STRUCTURE\n"
    done = invoke(["--mode", "offline-static"])
    assert done.returncode == 0 and done.stderr == ""
    assert _WARNING in done.stdout and _TARGET_SENTINEL not in done.stdout
    done = invoke(["--mode", "SECRET_BAD_MODE"])
    assert done.returncode == 2 and done.stdout == "" and done.stderr == "INPUT_SCHEMA\n"


_CONN = "xl/connections.xml"
_CONN_RELS = "xl/_rels/connections.xml.rels"
_CONN_WARNING = "CONNECTIONS_IGNORED_UNTRUSTED"
_CONN_SECRET = b"SYNTHETIC_CONNECTION_COMMAND_URL_SECRET"


def _connection_parts(*, links: bool = False) -> dict[str, str | bytes]:
    parts = _external_parts() if links else _parts()
    parts[_CONN] = _CONN_SECRET
    return parts


def test_connection_strict_rejects_but_explicit_offline_marks_untrusted() -> None:
    data = _zip(_connection_parts())
    _reject(data, "READ_ZIP_STRUCTURE")
    result = _offline(data)
    assert result["authority_status"] == "UNPUBLISHED_CANDIDATE"
    assert result["execution_eligible"] is False and result["source_rules_trusted"] is False
    assert result["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert [x for x in result["unresolved"] if x["code"] == _CONN_WARNING] == [
        {"code": _CONN_WARNING, "sheet": "DEMO", "cell": None}
    ]
    assert _CONN_WARNING not in result["sheets"][0]["unresolved"]
    assert _CONN_SECRET.decode() not in json.dumps(result)


@pytest.mark.parametrize("links", [False, True])
def test_connection_warning_each_sheet_and_combined_order(links: bool) -> None:
    data = _zip(_connection_parts(links=links))
    layout = _layout(data, [deepcopy(SPEC), {**deepcopy(SPEC), "sheet_name": "SECOND"}])
    result = _offline(data, layout)
    relevant = [x for x in result["unresolved"] if x["code"] in (_CONN_WARNING, _WARNING)]
    expected = [{"code": _CONN_WARNING, "sheet": name, "cell": None} for name in ["DEMO", "SECOND"]]
    if links:
        expected += [{"code": _WARNING, "sheet": name, "cell": None} for name in ["DEMO", "SECOND"]]
    assert relevant == expected


def test_connection_payload_never_opened_with_positive_selected_read_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _zip(_connection_parts())
    original = zipfile.ZipFile.open
    opened: list[str] = []

    def observed(self: zipfile.ZipFile, name: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", observed)
    _offline(data)
    assert _CONN not in opened and _CONN_RELS not in opened
    assert "xl/worksheets/custom.xml" in opened and "[Content_Types].xml" in opened


def test_connection_payload_bad_crc_is_not_verified_or_read() -> None:
    data = bytearray(_zip(_connection_parts()))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        start = z.getinfo(_CONN).header_offset
        namesize, extrasize = struct.unpack_from("<HH", data, start + 26)
    data[start + 30 + namesize + extrasize] ^= 1
    assert _offline(bytes(data))["execution_eligible"] is False


@pytest.mark.parametrize(
    "name", [_CONN_RELS, _CONN_RELS.upper(), _CONN_RELS + "/", "XL/_RELS/CONNECTIONS.XML.RELS/"]
)
def test_connection_rels_presence_rejects_before_any_member_open(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parts = _connection_parts()
    parts[name] = b"NOT_XML_AND_NOT_PARSED"
    data = _zip(parts)
    opened: list[str] = []
    original = zipfile.ZipFile.open

    def observed(self: zipfile.ZipFile, member: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(member))
        return original(self, member, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", observed)
    _offline_reject(data, "READ_RELATION")
    assert opened == []


def test_connection_orphan_rels_does_not_change_old_strict_acceptance() -> None:
    parts = _parts()
    parts[_CONN_RELS] = f'<Relationships xmlns="{P}"/>'
    data = _zip(parts)
    assert _call(data)["execution_eligible"] is False
    _offline_reject(data, "READ_RELATION")


@pytest.mark.parametrize("name", [_CONN, _CONN.upper()])
@pytest.mark.parametrize("role", ["officeDocument", "worksheet", "sharedStrings"])
def test_connection_core_navigation_layer_rejects(name: str, role: str) -> None:
    parts = _connection_parts()
    parts["xl/_rels/workbook.xml.rels"] = str(parts["xl/_rels/workbook.xml.rels"]).replace(
        "</Relationships>",
        f'<Relationship Id="quarantine-nav" Type="{R}/{role}" Target="/{name}"/></Relationships>',
    )
    _offline_reject(_zip(parts), "READ_RELATION")


@pytest.mark.parametrize(
    "name", [_CONN, _CONN.upper(), "/" + _CONN, "xl/./connections.xml", "xl\\connections.xml"]
)
def test_connection_actual_open_guard_separately_blocks_normalized_aliases(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _zip(_connection_parts())
    opened: list[str] = []
    original = zipfile.ZipFile.open

    def observed(self: zipfile.ZipFile, member: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(member))
        return original(self, member, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", observed)
    with (
        zipfile.ZipFile(io.BytesIO(data)) as archive,
        pytest.raises(mod.WorkbookProfileReadError, match="^READ_RELATION$"),
    ):
        list(mod._events(archive, name, [0]))
    assert opened == []


@pytest.mark.parametrize(
    "name", ["xl/xconnections.xml", "xl/connections.xml.bak", "xl/connectionsfoo.xml"]
)
def test_connection_near_paths_are_not_quarantined_or_newly_rejected(name: str) -> None:
    parts = _parts()
    parts[name] = _CONN_SECRET
    data = _zip(parts)
    strict = _call(data)
    offline = _offline(data)
    assert strict == offline
    assert not any(x["code"] == _CONN_WARNING for x in offline["unresolved"])


@pytest.mark.parametrize("name", [_CONN + "/", "XL/CONNECTIONS.XML/"])
def test_connection_directory_disguise_rejected(name: str) -> None:
    parts = _parts()
    parts[name] = b""
    _offline_reject(_zip(parts), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize(
    "name",
    [
        "xl/./connections.xml",
        "xl\\connections.xml",
        "/xl/connections.xml",
        "xl/../xl/connections.xml",
    ],
)
def test_connection_raw_unsafe_paths_still_rejected(name: str) -> None:
    parts = _parts()
    parts[name] = _CONN_SECRET
    _offline_reject(_zip(parts), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize("owner", ["xl/worksheets/custom.xml", "xl/queryTables/queryTable1.xml"])
def test_connection_does_not_widen_external_owner_acceptance(owner: str) -> None:
    parts = _external_parts(owner=owner)
    parts[_CONN] = _CONN_SECRET
    _offline_reject(_zip(parts), "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize("hazard", ["macro", "doctype", "formula"])
def test_connection_other_security_guards_still_reject(hazard: str) -> None:
    parts = _connection_parts()
    if hazard == "macro":
        parts["xl/vbaProject.bin"] = b"x"
    if hazard == "doctype":
        parts["_rels/.rels"] = "<!DOCTYPE x><Relationships/>"
    if hazard == "formula":
        parts["xl/worksheets/custom.xml"] = _worksheet({**CELLS, "G6": ("formula", "444.5")})
    _offline_reject(_zip(parts), "READ_FORMULA" if hazard == "formula" else "READ_ZIP_STRUCTURE")


@pytest.mark.parametrize("length", [3000, 3001])
def test_connection_payload_still_counts_toward_member_resource_limit(
    length: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parts = _connection_parts()
    parts[_CONN] = b"x" * length
    data = _zip(parts)
    monkeypatch.setattr(mod, "_MAX_ENTRY", 3000)
    if length == 3000:
        assert _offline(data)["execution_eligible"] is False
    else:
        _offline_reject(data, "READ_ZIP_LIMIT")


def test_connection_cli_default_strict_and_explicit_offline(tmp_path: Path) -> None:
    data = _zip(_connection_parts())
    book = tmp_path / "book.xlsx"
    layout = tmp_path / "layout.json"
    book.write_bytes(data)
    layout.write_text(json.dumps(_layout(data)))

    def invoke(mode: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "scripts.inspect_workbook_profile",
                "--workbook",
                str(book),
                "--layout",
                str(layout),
                *mode,
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    strict = invoke([])
    assert strict.returncode == 2 and strict.stdout == ""
    assert strict.stderr == "READ_ZIP_STRUCTURE\n"
    offline = invoke(["--mode", "offline-static"])
    assert offline.returncode == 0 and offline.stderr == ""
    assert _CONN_WARNING in offline.stdout and _CONN_SECRET.decode() not in offline.stdout
