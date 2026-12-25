"""Offline fact projection, never a standard or an authorization credential.

Inputs are bounded immutable JSON texts. Source evidence remains nested unchanged;
only the separate projection can record user facts. No IO, clock or database calls.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn

__all__ = ["WorkbookFactsError", "apply_confirmed_workbook_facts"]

_MAX_INPUT = 8 * 1024 * 1024
_MAX_OUTPUT = 24 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_COL = re.compile(r"[A-Z]{1,3}\Z")
_CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
_NUM = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_KINDS = frozenset(
    ("customer_bounds_inclusive", "internal_bare_numeric_upper_inclusive", "defer_column")
)


class WorkbookFactsError(Exception):
    """Fixed error code only; does not echo candidate content or paths."""


def _fail(code: str) -> NoReturn:
    raise WorkbookFactsError(code) from None


def _obj(x: Any, keys: str, code: str = "INPUT_JSON") -> dict[str, Any]:
    if not isinstance(x, dict) or set(x) != set(keys.split()):
        _fail(code)
    return x


def _text(x: Any, limit: int = 4096, *, nullable: bool = False) -> None:
    if nullable and x is None:
        return
    if not isinstance(x, str) or len(x) > limit:
        _fail("INPUT_JSON")
    try:
        x.encode("utf-8")
    except UnicodeError:
        _fail("INPUT_JSON")


def _strings(x: Any) -> None:
    if not isinstance(x, list) or len(x) > 4096:
        _fail("INPUT_JSON")
    for t in x:
        _text(t, 128)
        if not t:
            _fail("INPUT_JSON")
    if x != sorted(set(x)):
        _fail("INPUT_JSON")


def _column(x: Any) -> str:
    if not isinstance(x, str) or not _COL.fullmatch(x):
        _fail("INPUT_JSON")
    n = 0
    for c in x:
        n = n * 26 + ord(c) - 64
    if n > 16384:
        _fail("INPUT_JSON")
    return x


def _cell(x: Any) -> str:
    if not isinstance(x, str) or not (m := _CELL.fullmatch(x)):
        _fail("INPUT_JSON")
    col = _column(m[1])
    if int(m[2]) > 1048576:
        _fail("INPUT_JSON")
    return col


def _source(x: Any, extra: str = "", col: str | None = None) -> dict[str, Any]:
    d = _obj(x, "cell raw " + extra)
    if _cell(d["cell"]) != col and col is not None:
        _fail("INPUT_JSON")
    _text(d["raw"], nullable=True)
    if "decimal_text" in d:
        _text(d["decimal_text"], 128, nullable=True)
        raw, dec = d["raw"], d["decimal_text"]
        if dec is not None and (_number(raw) is None or _number(dec) != _number(raw)):
            _fail("INPUT_JSON")
    return d


def _number(x: Any) -> Decimal | None:
    if not isinstance(x, str) or len(x) > 128 or not _NUM.fullmatch(x):
        return None
    try:
        d = Decimal(x)
        exponent = d.as_tuple().exponent
        if not d.is_finite() or not isinstance(exponent, int) or abs(exponent) > 10000:
            return None
        return d
    except (InvalidOperation, ValueError):
        return None


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in items:
        if k in out:
            _fail("INPUT_JSON")
        out[k] = v
    return out


def _constant(_: str) -> NoReturn:
    _fail("INPUT_JSON")


def _load(text: str) -> Any:
    if not isinstance(text, str):
        _fail("INPUT_JSON")
    try:
        if len(text.encode("utf-8")) > _MAX_INPUT:
            _fail("INPUT_JSON")
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant)
        stack = [(value, 0)]
        while stack:
            x, depth = stack.pop()
            if depth > 32:
                _fail("INPUT_JSON")
            if isinstance(x, dict):
                stack.extend((v, depth + 1) for v in x.values())
            elif isinstance(x, list):
                stack.extend((v, depth + 1) for v in x)
        return value
    except (ValueError, RecursionError, UnicodeError):
        _fail("INPUT_JSON")


def _candidate(value: Any) -> dict[tuple[str, str], dict[str, Any]]:
    d = _obj(
        value,
        "schema_version source_sha256 layout_sha256 authority_status "
        "execution_eligible source_rules_trusted sheets unresolved",
    )
    if type(d["schema_version"]) is not int or d["schema_version"] != 1:
        _fail("INPUT_JSON")
    if (
        d["authority_status"] != "UNPUBLISHED_CANDIDATE"
        or d["execution_eligible"] is not False
        or d["source_rules_trusted"] is not False
    ):
        _fail("INPUT_JSON")
    for k in ("source_sha256", "layout_sha256"):
        if not isinstance(d[k], str) or not _HEX.fullmatch(d[k]):
            _fail("INPUT_JSON")
    sheets = d["sheets"]
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= 32:
        _fail("INPUT_JSON")
    result: dict[tuple[str, str], dict[str, Any]] = {}
    names: set[str] = set()
    for s in sheets:
        _obj(
            s,
            "sheet_name title revision_note metadata_header model_id spec_version "
            "formal_effective_date date_mapping columns unresolved",
        )
        name = s["sheet_name"]
        _text(name, 256)
        if not name or name in names:
            _fail("INPUT_JSON")
        names.add(name)
        for k in ("title", "revision_note", "metadata_header"):
            _source(s[k])
        if any(s[k] is not None for k in ("model_id", "spec_version", "formal_effective_date")):
            _fail("INPUT_JSON")
        dm = _obj(s["date_mapping"], "column maps_to_detection_date")
        _column(dm["column"])
        if type(dm["maps_to_detection_date"]) is not bool:
            _fail("INPUT_JSON")
        _strings(s["unresolved"])
        if not isinstance(s["columns"], list) or not 1 <= len(s["columns"]) <= 512:
            _fail("INPUT_JSON")
        for c in s["columns"]:
            _obj(
                c,
                "column header parent_labels unit_or_bin unit_raw bin_raw customer "
                "internal ocr_field_name item_code unresolved",
            )
            col = _column(c["column"])
            if (name, col) in result or len(result) >= 4096:
                _fail("INPUT_JSON")
            result[name, col] = c
            _source(c["header"])
            if not isinstance(c["parent_labels"], list) or len(c["parent_labels"]) > 512:
                _fail("INPUT_JSON")
            for parent in c["parent_labels"]:
                _source(parent)
            unit = _source(c["unit_or_bin"], "kind", col)
            if unit["kind"] not in ("unit", "bin", "unspecified"):
                _fail("INPUT_JSON")
            for k, kind in (("unit_raw", "unit"), ("bin_raw", "bin")):
                _text(c[k], nullable=True)
                if c[k] != (unit["raw"] if unit["kind"] == kind else None):
                    _fail("INPUT_JSON")
            cust = _obj(c["customer"], "lsl usl lower_closed upper_closed")
            for k in ("lsl", "usl"):
                _source(cust[k], "decimal_text", col)
            if cust["lower_closed"] is not None or cust["upper_closed"] is not None:
                _fail("INPUT_JSON")
            internal = _source(c["internal"], "decimal_text direction", col)
            if internal["direction"] is not None:
                _fail("INPUT_JSON")
            if c["item_code"] is not None or c["ocr_field_name"] is not None:
                _fail("INPUT_JSON")
            _strings(c["unresolved"])
    if not isinstance(d["unresolved"], list) or len(d["unresolved"]) > 131072:
        _fail("INPUT_JSON")
    seen: set[tuple[str, str, str | None]] = set()
    for diagnostic in d["unresolved"]:
        t = _obj(diagnostic, "code sheet cell")
        _text(t["code"], 128)
        _text(t["sheet"], 256)
        if not t["code"] or t["sheet"] not in names:
            _fail("INPUT_JSON")
        if t["cell"] is not None:
            _cell(t["cell"])
        key = (t["code"], t["sheet"], t["cell"])
        if key in seen:
            _fail("INPUT_JSON")
        seen.add(key)
    return result


def _facts(
    value: Any, candidate: dict[str, Any], text: str, columns: dict[tuple[str, str], dict[str, Any]]
) -> dict[tuple[str, str], list[Any]]:
    d = _obj(
        value, "schema_version candidate_sha256 source_sha256 layout_sha256 facts", "FACTS_INVALID"
    )
    if type(d["schema_version"]) is not int or d["schema_version"] != 1:
        _fail("FACTS_INVALID")
    expected = {
        "candidate_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "source_sha256": candidate["source_sha256"],
        "layout_sha256": candidate["layout_sha256"],
    }
    if any(d[k] != v for k, v in expected.items()):
        _fail("BINDING")
    if not isinstance(d["facts"], list) or len(d["facts"]) > 12288:
        _fail("FACTS_INVALID")
    ids: set[str] = set()
    keys: set[tuple[str, str, str]] = set()
    grouped: dict[tuple[str, str], list[Any]] = {}
    for f in d["facts"]:
        _obj(f, "fact_id source_ref sheet_name column kind value", "FACTS_INVALID")
        if not isinstance(f["fact_id"], str) or not _ID.fullmatch(f["fact_id"]):
            _fail("FACTS_INVALID")
        ref = f["source_ref"]
        if (
            not isinstance(ref, str)
            or not 1 <= len(ref) <= 256
            or any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in ref)
        ):
            _fail("FACTS_INVALID")
        try:
            ref.encode("utf-8")
        except UnicodeError:
            _fail("FACTS_INVALID")
        if not isinstance(f["kind"], str) or f["kind"] not in _KINDS or f["value"] is not True:
            _fail("FACTS_INVALID")
        if not isinstance(f["sheet_name"], str) or not isinstance(f["column"], str):
            _fail("FACTS_INVALID")
        key = (f["sheet_name"], f["column"])
        triple = (*key, f["kind"])
        if key not in columns or f["fact_id"] in ids or triple in keys:
            _fail("FACTS_INVALID")
        ids.add(f["fact_id"])
        keys.add(triple)
        grouped.setdefault(key, []).append(f)
    return grouped


def apply_confirmed_workbook_facts(*, candidate_json: str, facts_json: str) -> str:
    """Project bounded facts without publishing, guessing identities or changing evidence."""
    candidate = _load(candidate_json)
    columns = _candidate(candidate)
    grouped = _facts(_load(facts_json), candidate, candidate_json, columns)
    projection: list[dict[str, Any]] = []
    resolved: set[tuple[str, str, str]] = set()
    owners: dict[tuple[str, str, str], int] = {}
    for (sheet, _), c in columns.items():
        for side, code in (
            ("lsl", "CUSTOMER_LOWER_CLOSED_UNRESOLVED"),
            ("usl", "CUSTOMER_UPPER_CLOSED_UNRESOLVED"),
        ):
            key = (sheet, c["customer"][side]["cell"], code)
            owners[key] = owners.get(key, 0) + 1
        key = (sheet, c["internal"]["cell"], "INTERNAL_DIRECTION_UNRESOLVED")
        owners[key] = owners.get(key, 0) + 1
    for (sheet, col), c in sorted(columns.items()):
        remaining = set(c["unresolved"])
        done: set[str] = set()
        applied: list[dict[str, Any]] = []
        cust: dict[str, bool | None] = {"lower_closed": None, "upper_closed": None}
        internal: dict[str, Any] = {"operator": None, "closed": None, "decimal_text": None}
        deferred = False
        for fact in sorted(grouped.get((sheet, col), []), key=lambda f: f["fact_id"]):
            applicable = False
            if fact["kind"] == "customer_bounds_inclusive":
                for side, target, code in (
                    ("lsl", "lower_closed", "CUSTOMER_LOWER_CLOSED_UNRESOLVED"),
                    ("usl", "upper_closed", "CUSTOMER_UPPER_CLOSED_UNRESOLVED"),
                ):
                    b = c["customer"][side]
                    if b["decimal_text"] is not None and _number(b["raw"]) is not None:
                        applicable = True
                        cust[target] = True
                        remaining.discard(code)
                        done.add(code)
                        resolved.add((sheet, b["cell"], code))
            elif fact["kind"] == "internal_bare_numeric_upper_inclusive":
                b = c["internal"]
                if b["decimal_text"] is not None and _number(b["raw"]) is not None:
                    applicable = True
                    internal = {"operator": "LE", "closed": True, "decimal_text": b["decimal_text"]}
                    code = "INTERNAL_DIRECTION_UNRESOLVED"
                    remaining.discard(code)
                    done.add(code)
                    resolved.add((sheet, b["cell"], code))
            else:
                applicable = True
                deferred = True
            applied.append(
                {
                    "fact_id": fact["fact_id"],
                    "source_ref": fact["source_ref"],
                    "kind": fact["kind"],
                    "result": "APPLIED" if applicable else "NOT_APPLICABLE",
                }
            )
        projection.append(
            {
                "sheet_name": sheet,
                "column": col,
                "status": "DEFERRED" if deferred else "PENDING",
                "reason": "USER_DEFERRED" if deferred else "NOT_EXECUTION_ELIGIBLE",
                "customer": cust,
                "internal": internal,
                "facts": applied,
                "resolved_fact_codes": sorted(done),
                "remaining_unresolved": sorted(remaining),
            }
        )
    remaining_global = []
    for t in candidate["unresolved"]:
        key = (t["sheet"], t["cell"], t["code"])
        if key not in resolved or owners.get(key) != 1:
            remaining_global.append(t)
    ambiguous = sorted(
        {(s, cell, code) for s, cell, code in resolved if owners.get((s, cell, code)) != 1}
    )
    deferred_count = sum(p["status"] == "DEFERRED" for p in projection)
    out = {
        "schema_version": 1,
        "kind": "WORKBOOK_FACTS_PROJECTION",
        "authority_status": "UNPUBLISHED_CANDIDATE",
        "execution_eligible": False,
        "source_rules_trusted": False,
        "candidate_sha256": hashlib.sha256(candidate_json.encode("utf-8")).hexdigest(),
        "candidate": candidate,
        "projection": projection,
        "remaining_unresolved": remaining_global,
        "projection_diagnostics": [
            {"code": "AMBIGUOUS_DIAGNOSTIC_SCOPE", "sheet": s, "cell": cell, "original_code": code}
            for s, cell, code in ambiguous
        ],
        "counts": {
            "total": len(projection),
            "deferred": deferred_count,
            "pending": len(projection) - deferred_count,
        },
    }
    result = json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    if len(result.encode("utf-8")) > _MAX_OUTPUT:
        _fail("OUTPUT_LIMIT")
    return result
