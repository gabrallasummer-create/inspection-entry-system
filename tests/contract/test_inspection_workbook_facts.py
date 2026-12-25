"""Synthetic candidate and ZIP fixtures only, never a private workbook or record."""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from copy import deepcopy

import pytest

from scripts import apply_workbook_facts as cli
from src.application import inspection_workbook_facts as mod
from src.application.inspection_workbook_profile import inspect_workbook_profile


def _source(cell, raw, decimal=False):
    out = {"cell": cell, "raw": raw}
    if decimal:
        out["decimal_text"] = raw
    return out


def _candidate():
    c = {
        "column": "G",
        "header": _source("F4", "Merged parent"),
        "parent_labels": [_source("F4", "Merged parent")],
        "unit_or_bin": {"cell": "G5", "raw": "mm", "kind": "unit"},
        "unit_raw": "mm",
        "bin_raw": None,
        "customer": {
            "lsl": _source("G6", "1", True),
            "usl": _source("G7", "2", True),
            "lower_closed": None,
            "upper_closed": None,
        },
        "internal": {**_source("G19", "1.5", True), "direction": None},
        "item_code": None,
        "ocr_field_name": None,
        "unresolved": sorted(
            [
                "CUSTOMER_LOWER_CLOSED_UNRESOLVED",
                "CUSTOMER_UPPER_CLOSED_UNRESOLVED",
                "INTERNAL_DIRECTION_UNRESOLVED",
                "ITEM_CODE_UNRESOLVED",
            ]
        ),
    }
    s = {
        "sheet_name": "DEMO",
        "title": _source("A1", "Synthetic"),
        "revision_note": _source("A2", None),
        "metadata_header": _source("A20", "date"),
        "model_id": None,
        "spec_version": None,
        "formal_effective_date": None,
        "date_mapping": {"column": "A", "maps_to_detection_date": True},
        "columns": [c],
        "unresolved": ["SPEC_VERSION_UNRESOLVED"],
    }
    return {
        "schema_version": 1,
        "source_sha256": "a" * 64,
        "layout_sha256": "b" * 64,
        "authority_status": "UNPUBLISHED_CANDIDATE",
        "execution_eligible": False,
        "source_rules_trusted": False,
        "sheets": [s],
        "unresolved": [
            {"code": code, "sheet": "DEMO", "cell": cell}
            for code, cell in [
                ("CUSTOMER_LOWER_CLOSED_UNRESOLVED", "G6"),
                ("CUSTOMER_UPPER_CLOSED_UNRESOLVED", "G7"),
                ("INTERNAL_DIRECTION_UNRESOLVED", "G19"),
                ("CONNECTIONS_IGNORED_UNTRUSTED", None),
                ("SPEC_VERSION_UNRESOLVED", None),
                ("UNKNOWN_FUTURE", "G6"),
            ]
        ],
    }


def _texts(c=None, kinds=("customer_bounds_inclusive", "internal_bare_numeric_upper_inclusive")):
    c = _candidate() if c is None else c
    text = json.dumps(c, ensure_ascii=False)
    facts = {
        "schema_version": 1,
        "candidate_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "source_sha256": c["source_sha256"],
        "layout_sha256": c["layout_sha256"],
        "facts": [
            {
                "fact_id": f"fact-{i}",
                "source_ref": "synthetic-not-authorization",
                "sheet_name": c["sheets"][0]["sheet_name"],
                "column": "G",
                "kind": kind,
                "value": True,
            }
            for i, kind in enumerate(kinds)
        ],
    }
    return text, facts


def _apply(c=None, kinds=("customer_bounds_inclusive", "internal_bare_numeric_upper_inclusive")):
    text, facts = _texts(c, kinds)
    return json.loads(
        mod.apply_confirmed_workbook_facts(candidate_json=text, facts_json=json.dumps(facts))
    )


def _reject(text, facts, code):
    with pytest.raises(mod.WorkbookFactsError) as e:
        mod.apply_confirmed_workbook_facts(candidate_json=text, facts_json=json.dumps(facts))
    assert str(e.value) == code


def test_preserve_evidence_three_flags_and_exact_diagnostics():
    c = _candidate()
    saved = deepcopy(c)
    r = _apply(c)
    assert r["candidate"] == saved == c
    assert r["execution_eligible"] is False and r["source_rules_trusted"] is False
    assert r["authority_status"] == "UNPUBLISHED_CANDIDATE"
    p = r["projection"][0]
    assert p["customer"] == {"lower_closed": True, "upper_closed": True}
    assert p["internal"] == {"operator": "LE", "closed": True, "decimal_text": "1.5"}
    assert p["status"] == "PENDING"
    assert p["remaining_unresolved"] == ["ITEM_CODE_UNRESOLVED"]
    assert {t["code"] for t in r["remaining_unresolved"]} == {
        "CONNECTIONS_IGNORED_UNTRUSTED",
        "SPEC_VERSION_UNRESOLVED",
        "UNKNOWN_FUTURE",
    }
    assert r["candidate"]["sheets"][0]["unresolved"] == ["SPEC_VERSION_UNRESOLVED"]


@pytest.mark.parametrize("missing", ["lsl", "usl"])
def test_single_customer_side_remains_applicable(missing):
    c = _candidate()
    b = c["sheets"][0]["columns"][0]["customer"][missing]
    b.update(raw=None, decimal_text=None)
    p = _apply(c)["projection"][0]
    assert p["customer"]["lower_closed" if missing == "lsl" else "upper_closed"] is None
    assert p["customer"]["upper_closed" if missing == "lsl" else "lower_closed"] is True


@pytest.mark.parametrize("raw", ["1", "-2", "+0", "1.25e-3", ".2", "0"])
def test_bare_numeric_le(raw):
    c = _candidate()
    c["sheets"][0]["columns"][0]["internal"].update(raw=raw, decimal_text=raw)
    assert _apply(c)["projection"][0]["internal"] == {
        "operator": "LE",
        "closed": True,
        "decimal_text": raw,
    }


@pytest.mark.parametrize("raw", [None, "", "≤1", ">2", "1-2", "2 mg", "NaN", "Infinity"])
def test_non_bare_not_applicable(raw):
    c = _candidate()
    c["sheets"][0]["columns"][0]["internal"].update(raw=raw, decimal_text=None)
    p = _apply(c)["projection"][0]
    assert p["internal"]["operator"] is None
    assert "INTERNAL_DIRECTION_UNRESOLVED" in p["remaining_unresolved"]
    assert p["facts"][1]["result"] == "NOT_APPLICABLE"


@pytest.mark.parametrize("n", [1, 3, 7])
def test_defer_counts_arbitrary_n(n):
    c = _candidate()
    s = c["sheets"][0]
    for i in range(1, n):
        other = deepcopy(s)
        other["sheet_name"] = f"S{i}"
        c["sheets"].append(other)
    r = _apply(c, ("defer_column", "customer_bounds_inclusive"))
    assert r["counts"] == {"total": n, "deferred": 1, "pending": n - 1}
    p = next(p for p in r["projection"] if p["sheet_name"] == "DEMO")
    assert p["status"] == "DEFERRED" and p["reason"] == "USER_DEFERRED"
    assert "ITEM_CODE_UNRESOLVED" in p["remaining_unresolved"]


@pytest.mark.parametrize("field", ["candidate_sha256", "source_sha256", "layout_sha256"])
def test_wrong_binding_rejected(field):
    t, f = _texts()
    f[field] = "c" * 64
    _reject(t, f, "BINDING")


@pytest.mark.parametrize("value", [False, 0, 1, "true", None])
def test_fact_true_is_strict(value):
    t, f = _texts()
    f["facts"][0]["value"] = value
    _reject(t, f, "FACTS_INVALID")


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "publish"),
        ("column", "H"),
        ("fact_id", ""),
        ("fact_id", "a" * 65),
        ("source_ref", "bad\nref"),
    ],
)
def test_invalid_fact_rejected(field, value):
    t, f = _texts()
    f["facts"][0][field] = value
    _reject(t, f, "FACTS_INVALID")


def test_duplicate_fact_and_id_rejected():
    t, f = _texts()
    f["facts"].append(deepcopy(f["facts"][0]))
    _reject(t, f, "FACTS_INVALID")
    t, f = _texts()
    f["facts"][1]["fact_id"] = f["facts"][0]["fact_id"]
    _reject(t, f, "FACTS_INVALID")


@pytest.mark.parametrize("bad", ['{"x":1,"x":2}', "NaN", "Infinity", "[" * 40 + "]" * 40, "{}"])
def test_malformed_or_wrong_candidate(bad):
    _, f = _texts()
    _reject(bad, f, "INPUT_JSON")


@pytest.mark.parametrize(
    "change",
    [
        "true_schema",
        "extra",
        "published",
        "decimal",
        "duplicate",
        "coordinate",
        "wrong_unit",
        "known_id",
    ],
)
def test_invalid_candidate_structure(change):
    c = _candidate()
    col = c["sheets"][0]["columns"][0]
    if change == "true_schema":
        c["schema_version"] = True
    elif change == "extra":
        c["extra"] = 1
    elif change == "published":
        c["execution_eligible"] = True
    elif change == "decimal":
        col["customer"]["lsl"]["decimal_text"] = "99"
    elif change == "duplicate":
        c["sheets"].append(deepcopy(c["sheets"][0]))
    elif change == "coordinate":
        col["internal"]["cell"] = "XFE19"
    elif change == "wrong_unit":
        col["unit_raw"] = "g"
    else:
        col["item_code"] = "guessed"
    t, f = _texts(c)
    _reject(t, f, "INPUT_JSON")


def test_deterministic_and_source_label_not_accessed(monkeypatch):
    t, f = _texts()
    f["facts"][0]["source_ref"] = "https://invalid.test/no-access"
    a = mod.apply_confirmed_workbook_facts(candidate_json=t, facts_json=json.dumps(f))
    f["facts"].reverse()
    assert mod.apply_confirmed_workbook_facts(candidate_json=t, facts_json=json.dumps(f)) == a
    assert mod.__all__ == ["WorkbookFactsError", "apply_confirmed_workbook_facts"]


def test_actual_existing_parser_positive_control():
    m = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    p = "http://schemas.openxmlformats.org/package/2006/relationships"
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/xl/workbook.xml"'
            ' ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.'
            'main+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{p}">'
            f'<Relationship Id="b" Type="{rel}/officeDocument" Target="xl/workbook.xml"/>'
            f"</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{m}" xmlns:r="{rel}">'
            f"<sheets>"
            f'<sheet name="DEMO" r:id="s"/>'
            f"</sheets>"
            f"</workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{p}">'
            f'<Relationship Id="s" Type="{rel}/worksheet" Target="worksheets/s.xml"/>'
            f"</Relationships>"
        ),
        "xl/worksheets/s.xml": (
            f'<worksheet xmlns="{m}">'
            f"<sheetData>"
            f"<row>"
            f'<c r="G4" t="inlineStr">'
            f"<is>"
            f"<t>Metric</t>"
            f"</is>"
            f"</c>"
            f'<c r="G7">'
            f"<v>2</v>"
            f"</c>"
            f"</row>"
            f"</sheetData>"
            f"</worksheet>"
        ),
    }
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for name, data in parts.items():
            z.writestr(name, data)
    data = b.getvalue()
    spec = {
        "sheet_name": "DEMO",
        "title_cell": "A1",
        "revision_note_cell": "A2",
        "name_row": 4,
        "unit_or_bin_row": 5,
        "lsl_row": 6,
        "usl_row": 7,
        "internal_row": 19,
        "metadata_header_row": 20,
        "metric_columns": ["G"],
        "merged_parent_ranges": [],
        "production_date_column": "A",
        "production_date_maps_to_detection_date": True,
        "column_kinds": {"G": "unit"},
    }
    t = inspect_workbook_profile(
        workbook_bytes=data,
        layout_json=json.dumps(
            {
                "schema_version": 1,
                "expected_workbook_sha256": hashlib.sha256(data).hexdigest(),
                "sheets": [spec],
            }
        ),
    )
    c = json.loads(t)
    _, f = _texts(c)
    f["candidate_sha256"] = hashlib.sha256(t.encode()).hexdigest()
    r = json.loads(mod.apply_confirmed_workbook_facts(candidate_json=t, facts_json=json.dumps(f)))
    assert r["projection"][0]["customer"] == {"lower_closed": None, "upper_closed": True}


def _files(tmp_path):
    tmp_path = tmp_path.resolve()
    t, f = _texts()
    a = tmp_path / "c.json"
    b = tmp_path / "f.json"
    a.write_text(t)
    b.write_text(json.dumps(f))
    return a, b


def test_cli_success(tmp_path, capsys):
    a, b = _files(tmp_path)
    assert cli.main(["--candidate", str(a), "--facts", str(b)]) == 0
    capture = capsys.readouterr()
    assert capture.err == ""
    assert json.loads(capture.out)["execution_eligible"] is False


@pytest.mark.parametrize(
    "mode", ["missing", "symlink", "directory", "fifo", "utf8", "huge", "parentlink"]
)
def test_cli_file_guard(tmp_path, capsys, mode):
    a, b = _files(tmp_path)
    if mode == "missing":
        a.unlink()
    elif mode == "symlink":
        a.unlink()
        a.symlink_to(b)
    elif mode == "directory":
        a.unlink()
        a.mkdir()
    elif mode == "fifo":
        a.unlink()
        os.mkfifo(a)
    elif mode == "utf8":
        a.write_bytes(b"\xff")
    elif mode == "huge":
        with a.open("wb") as out:
            out.truncate(8 * 1024 * 1024 + 1)
    else:
        link = tmp_path.resolve() / "linked"
        link.symlink_to(tmp_path.resolve(), target_is_directory=True)
        a = link / a.name
    assert cli.main(["--candidate", str(a), "--facts", str(b)]) == 3
    capture = capsys.readouterr()
    assert capture.out == "" and capture.err == "INPUT_FILE\n"


def test_cli_observed_read_change(tmp_path, capsys, monkeypatch):
    a, b = _files(tmp_path)
    original = os.read
    changed = False

    def read(fd, n):
        nonlocal changed
        data = original(fd, n)
        if data and not changed:
            changed = True
            a.write_text(a.read_text() + " ")
        return data

    monkeypatch.setattr(cli.os, "read", read)
    assert cli.main(["--candidate", str(a), "--facts", str(b)]) == 3
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "argv", [[], ["--force"], ["--candidate", "https://invalid.test/a", "--facts", "x"]]
)
def test_cli_fixed_error_no_echo(argv, capsys):
    assert cli.main(argv) in (2, 3)
    c = capsys.readouterr()
    assert c.out == "" and c.err in ("USAGE\n", "INPUT_FILE\n")


def test_cli_binding_error(tmp_path, capsys):
    a, b = _files(tmp_path)
    a.write_text(a.read_text() + " ")
    assert cli.main(["--candidate", str(a), "--facts", str(b)]) == 5
    c = capsys.readouterr()
    assert c.out == "" and c.err == "BINDING\n"


def test_top_same_code_other_sheet_and_null_cell_survive():
    c = _candidate()
    other = deepcopy(c["sheets"][0])
    other["sheet_name"] = "OTHER"
    c["sheets"].append(other)
    c["unresolved"] += [
        {"sheet": "OTHER", "cell": "G6", "code": "CUSTOMER_LOWER_CLOSED_UNRESOLVED"},
        {"sheet": "DEMO", "cell": None, "code": "CUSTOMER_LOWER_CLOSED_UNRESOLVED"},
    ]
    r = _apply(c)
    assert {"sheet": "OTHER", "cell": "G6", "code": "CUSTOMER_LOWER_CLOSED_UNRESOLVED"} in r[
        "remaining_unresolved"
    ]
    assert {"sheet": "DEMO", "cell": None, "code": "CUSTOMER_LOWER_CLOSED_UNRESOLVED"} in r[
        "remaining_unresolved"
    ]


@pytest.mark.parametrize("target", ["input", "output"])
def test_size_limits_are_fixed_errors(monkeypatch, target):
    t, f = _texts()
    monkeypatch.setattr(mod, "_MAX_INPUT" if target == "input" else "_MAX_OUTPUT", 10)
    _reject(t, f, "INPUT_JSON" if target == "input" else "OUTPUT_LIMIT")


@pytest.mark.parametrize("identifier", ["x", "a" * 64])
def test_fact_id_exact_limits(identifier):
    t, f = _texts()
    f["facts"][0]["fact_id"] = identifier
    assert json.loads(
        mod.apply_confirmed_workbook_facts(candidate_json=t, facts_json=json.dumps(f))
    )["projection"]


def test_nonfinite_and_duplicate_facts_json_rejected():
    t, f = _texts()
    for raw in ["NaN", '{"a":1,"a":2}']:
        with pytest.raises(mod.WorkbookFactsError, match="^INPUT_JSON$"):
            mod.apply_confirmed_workbook_facts(candidate_json=t, facts_json=raw)


@pytest.mark.parametrize("where", ["diagnostic_sheet", "surrogate", "parent", "too_many_sheets"])
def test_malformed_shapes_fail_fixed_error(where):
    c = _candidate()
    if where == "diagnostic_sheet":
        c["unresolved"][0]["sheet"] = []
    elif where == "surrogate":
        c["sheets"][0]["title"]["raw"] = "\ud800"
    elif where == "parent":
        c["sheets"][0]["columns"][0]["parent_labels"] = "bad"
    else:
        c["sheets"] *= 33
    if where == "surrogate":
        t = json.dumps(c)
        _, f = _texts()
    else:
        t, f = _texts(c)
    _reject(t, f, "INPUT_JSON")


def test_no_side_effect_entry_points(monkeypatch):
    import builtins
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected side effect")

    t, f = _texts()
    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    result = mod.apply_confirmed_workbook_facts(candidate_json=t, facts_json=json.dumps(f))
    assert json.loads(result)["source_rules_trusted"] is False


def test_fact_source_ref_invalid_unicode_rejected():
    t, f = _texts()
    f["facts"][0]["source_ref"] = "\ud800"
    _reject(t, f, "FACTS_INVALID")


@pytest.mark.parametrize("control", ["\u0085", "\u009b", "\u009f"])
def test_source_ref_c1_controls_rejected(control):
    text, facts = _texts()
    facts["facts"][0]["source_ref"] = "ref" + control
    _reject(text, facts, "FACTS_INVALID")


def test_defer_keeps_status_while_other_facts_apply():
    candidate = _candidate()
    original = deepcopy(candidate)
    result = _apply(
        candidate,
        ("defer_column", "customer_bounds_inclusive", "internal_bare_numeric_upper_inclusive"),
    )
    projected = result["projection"][0]
    assert projected["status"] == "DEFERRED"
    assert projected["reason"] == "USER_DEFERRED"
    assert projected["customer"] == {"lower_closed": True, "upper_closed": True}
    assert projected["internal"] == {"operator": "LE", "closed": True, "decimal_text": "1.5"}
    assert projected["resolved_fact_codes"] == sorted(
        [
            "CUSTOMER_LOWER_CLOSED_UNRESOLVED",
            "CUSTOMER_UPPER_CLOSED_UNRESOLVED",
            "INTERNAL_DIRECTION_UNRESOLVED",
        ]
    )
    assert projected["remaining_unresolved"] == ["ITEM_CODE_UNRESOLVED"]
    assert all(fact["result"] == "APPLIED" for fact in projected["facts"])
    assert result["candidate"] == original == candidate
    assert result["counts"] == {"total": 1, "deferred": 1, "pending": 0}
    assert result["execution_eligible"] is False
    assert result["source_rules_trusted"] is False
    assert {d["code"] for d in result["remaining_unresolved"]} == {
        "CONNECTIONS_IGNORED_UNTRUSTED",
        "SPEC_VERSION_UNRESOLVED",
        "UNKNOWN_FUTURE",
    }
