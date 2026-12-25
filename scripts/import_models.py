"""Import model master data from CSV files.

M2 scope and guarantees:

* ``--apply`` is **off** by default: a plain run only validates and reports;
* the whole file is validated **before** any write, so one bad row aborts the batch;
* an existing primary key is never silently overwritten — identical content is
  skipped, different content is reported as a conflict with row numbers and
  field-level diffs (overwriting requires the explicit ``--allow-update``);
* audit columns ``source`` / ``created_by`` / ``created_at`` are always filled;
* history is preserved: nothing is deleted, a model is retired through ``status``.
"""

import argparse
import csv
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from config.settings import load_settings
from src.domain.model.normalize import normalize_loose
from src.infrastructure.db.model_tables import (
    ModelAlias,
    ModelFieldTemplate,
    ModelMaster,
    ModelPattern,
)

KIND_MASTER = "master"
KIND_ALIAS = "alias"
KIND_PATTERN = "pattern"
KIND_FIELD_TEMPLATE = "field_template"

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    KIND_MASTER: ("id", "model_code", "name", "category", "status", "effective_from"),
    KIND_ALIAS: ("id", "alias", "model_id"),
    KIND_PATTERN: ("id", "model_id", "pattern", "priority", "kind"),
    KIND_FIELD_TEMPLATE: ("id", "model_id", "field_name", "field_type", "required", "sort_order"),
}
OPTIONAL_COLUMNS: dict[str, tuple[str, ...]] = {
    KIND_MASTER: ("effective_to",),
    KIND_ALIAS: (),
    KIND_PATTERN: (),
    KIND_FIELD_TEMPLATE: ("unit",),
}
DATE_COLUMNS = frozenset({"effective_from", "effective_to"})
INT_COLUMNS = frozenset({"priority", "sort_order"})
BOOL_COLUMNS = frozenset({"required"})
TRUE_VALUES = frozenset({"1", "true", "yes", "y"})
FALSE_VALUES = frozenset({"0", "false", "no", "n"})
MODEL_STATUSES = frozenset({"enabled", "disabled"})

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_USAGE = 2


@dataclass(frozen=True, slots=True)
class Issue:
    """A blocking validation or conflict finding, always carrying its row number."""

    row: int | None
    code: str
    detail: str


@dataclass(slots=True)
class Report:
    """Counters plus findings printed at the end of the run."""

    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    conflicts: int = 0
    issues: list[Issue] = field(default_factory=list)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    report = Report()
    rows: list[tuple[int, dict[str, str]]] = []
    header: tuple[str, ...] = ()

    if not args.file.is_file():
        report.issues.append(Issue(None, "missing_file", f"file not found: {args.file}"))
    else:
        header, rows = _read_rows(args.file)
        report.issues.extend(_validate_columns(args.kind, header))
        if rows and not _validate_columns(args.kind, header):
            conversion_issues = _validate_conversions(args.kind, rows)
            report.issues.extend(conversion_issues)
            # Batch-level checks parse the values, so they only run on a clean file.
            if not conversion_issues:
                report.issues.extend(_validate_batch(args.kind, rows))

    if report.issues:
        _print_report(args, report)
        return EXIT_OK if not args.apply else EXIT_BLOCKED

    engine = create_engine(load_settings().db_url.get_secret_value())
    session = Session(engine)
    try:
        report.issues.extend(_validate_against_database(session, args.kind, rows))
        if report.issues:
            _print_report(args, report)
            return EXIT_OK if not args.apply else EXIT_BLOCKED
        _plan(session, args.kind, rows, args.allow_update, report, args.source, args.actor)
        if args.apply:
            if report.conflicts:
                _print_report(args, report)
                return EXIT_BLOCKED
            session.commit()
        else:
            session.rollback()
    except OperationalError as error:
        print(f"[import_models] database error: {error}")
        print("[import_models] hint: run `make migrate` (alembic upgrade head) first")
        return EXIT_BLOCKED
    finally:
        session.close()
        engine.dispose()

    _print_report(args, report)
    return EXIT_OK


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="scripts.import_models",
        description="Import model master data from a CSV file (dry-run by default).",
    )
    parser.add_argument("--file", required=True, type=Path, help="path to the CSV file")
    parser.add_argument(
        "--kind",
        required=True,
        choices=sorted(REQUIRED_COLUMNS),
        help="target master-data table",
    )
    parser.add_argument("--apply", action="store_true", help="actually write; without it, dry-run")
    parser.add_argument(
        "--source", default="csv-import", help="value for the audit column `source`"
    )
    parser.add_argument(
        "--actor", default="import_models", help="value for the audit column `created_by`"
    )
    parser.add_argument(
        "--allow-update",
        action="store_true",
        help="overwrite existing rows when content differs (never implicit)",
    )
    return parser.parse_args(argv)


def _read_rows(path: Path) -> tuple[tuple[str, ...], list[tuple[int, dict[str, str]]]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        header = tuple(reader.fieldnames or ())
        rows = [
            (number, {key: (value or "").strip() for key, value in row.items() if key is not None})
            for number, row in enumerate(reader, start=2)
        ]
    return header, rows


def _validate_columns(kind: str, header: tuple[str, ...]) -> list[Issue]:
    missing = [name for name in REQUIRED_COLUMNS[kind] if name not in header]
    if not missing:
        return []
    return [Issue(None, "missing_columns", f"required columns absent: {', '.join(missing)}")]


def _validate_conversions(kind: str, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    issues: list[Issue] = []
    for row_no, row in rows:
        for name in REQUIRED_COLUMNS[kind]:
            if not row.get(name, ""):
                issues.append(Issue(row_no, "missing_value", f"column {name!r} is empty"))
        for name in (*REQUIRED_COLUMNS[kind], *OPTIONAL_COLUMNS[kind]):
            value = row.get(name, "")
            if not value:
                continue
            try:
                _convert_field(name, value)
            except ValueError as error:
                issues.append(Issue(row_no, "bad_value", f"column {name!r}: {error}"))
        if kind == KIND_MASTER and row.get("status", "") not in MODEL_STATUSES:
            issues.append(
                Issue(
                    row_no,
                    "bad_status",
                    f"status={row.get('status', '')!r} not in {sorted(MODEL_STATUSES)}",
                )
            )
        if kind == KIND_PATTERN and row.get("pattern", ""):
            issues.extend(_validate_pattern(row_no, row["pattern"]))
    return issues


def _validate_pattern(row_no: int, pattern: str) -> list[Issue]:
    try:
        re.compile(pattern)
    except re.error as error:
        return [Issue(row_no, "bad_regex", f"pattern={pattern!r} does not compile: {error}")]
    return []


def _validate_batch(kind: str, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    issues: list[Issue] = []
    seen_ids: dict[str, int] = {}
    seen_natural: dict[tuple[str, ...], int] = {}
    for row_no, row in rows:
        identifier = row.get("id", "")
        if identifier in seen_ids:
            issues.append(
                Issue(
                    row_no,
                    "duplicate_id",
                    f"id={identifier!r} already used by row {seen_ids[identifier]}",
                )
            )
        else:
            seen_ids[identifier] = row_no
        natural = _natural_key(kind, row)
        if natural in seen_natural:
            issues.append(
                Issue(
                    row_no,
                    "duplicate_key",
                    f"{_natural_label(kind)}={natural} already used by row {seen_natural[natural]}",
                )
            )
        else:
            seen_natural[natural] = row_no
    if kind == KIND_MASTER:
        issues.extend(_validate_ranges(rows))
    return issues


def _validate_ranges(rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    issues: list[Issue] = []
    parsed = [
        (row_no, row["model_code"], _as_date(row["effective_from"]), _as_date(row["effective_to"]))
        for row_no, row in rows
        if row.get("effective_from", "")
    ]
    for index, (row_no, code, start, end) in enumerate(parsed):
        for other_row, other_code, other_start, other_end in parsed[index + 1 :]:
            if other_code != code or not _overlaps(start, end, other_start, other_end):
                continue
            issues.append(
                Issue(
                    row_no,
                    "overlapping_range",
                    f"model_code={code!r} range [{start}, {end}] overlaps row {other_row} "
                    f"[{other_start}, {other_end}]",
                )
            )
    return issues


def _validate_against_database(
    session: Session,
    kind: str,
    rows: list[tuple[int, dict[str, str]]],
) -> list[Issue]:
    issues: list[Issue] = []
    if kind != KIND_MASTER:
        issues.extend(_validate_model_ids(session, rows))
    if kind == KIND_MASTER:
        issues.extend(_validate_master_rows(session, rows))
    if kind == KIND_ALIAS:
        issues.extend(_validate_alias_rows(session, rows))
    if kind == KIND_PATTERN:
        issues.extend(_validate_pattern_rows(session, rows))
    if kind == KIND_FIELD_TEMPLATE:
        issues.extend(_validate_field_rows(session, rows))
    return issues


def _validate_model_ids(session: Session, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    wanted = {row["model_id"] for _, row in rows if row.get("model_id", "")}
    if not wanted:
        return []
    known = set(session.scalars(select(ModelMaster.id).where(ModelMaster.id.in_(wanted))).all())
    issues: list[Issue] = []
    for row_no, row in rows:
        model_id = row.get("model_id", "")
        if model_id and model_id not in known:
            issues.append(
                Issue(row_no, "missing_model_id", f"model_id={model_id!r} does not exist")
            )
    return issues


def _validate_master_rows(session: Session, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    codes = {row["model_code"] for _, row in rows if row.get("model_code", "")}
    existing = (
        tuple(session.scalars(select(ModelMaster).where(ModelMaster.model_code.in_(codes))).all())
        if codes
        else ()
    )
    issues: list[Issue] = []
    for row_no, row in rows:
        code = row.get("model_code", "")
        start = _as_date(row.get("effective_from", ""))
        end = _as_date(row.get("effective_to", ""))
        for other in existing:
            if other.model_code != code or other.id == row.get("id", ""):
                continue
            if other.effective_from == start:
                issues.append(
                    Issue(
                        row_no,
                        "duplicate_key",
                        f"(model_code, effective_from)=({code!r}, {start}) already stored as "
                        f"id={other.id!r}",
                    )
                )
            elif _overlaps(start, end, other.effective_from, other.effective_to):
                issues.append(
                    Issue(
                        row_no,
                        "overlapping_range",
                        f"model_code={code!r} range [{start}, {end}] overlaps "
                        f"stored id={other.id!r} [{other.effective_from}, {other.effective_to}]",
                    )
                )
    return issues


def _validate_alias_rows(session: Session, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    """Alias uniqueness is checked on the **normalised** form.

    ``A-100`` / ``A100`` / ``ａ１００`` collapse to the same key, so they are the same
    alias and must not point at two different models.
    """
    values = {row["alias"] for _, row in rows if row.get("alias", "")}
    if not values:
        return []
    # The alias table is bounded master data; normalisation cannot be done in SQL, so
    # the comparison is done in Python on the loaded rows.
    stored = tuple(session.scalars(select(ModelAlias)).all())
    by_key = {normalize_loose(item.alias): item for item in stored}
    issues: list[Issue] = []
    for row_no, row in rows:
        alias = row.get("alias", "")
        other = by_key.get(normalize_loose(alias))
        if other is not None and other.id != row.get("id", ""):
            issues.append(
                Issue(
                    row_no,
                    "alias_conflict",
                    f"alias={alias!r} normalises to the already stored alias={other.alias!r} "
                    f"pointing to model_id={other.model_id!r} (row id={other.id!r})",
                )
            )
    return issues


def _validate_pattern_rows(session: Session, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    pairs = {(row["model_id"], row["pattern"]) for _, row in rows if row.get("pattern", "")}
    existing = (
        tuple(
            session.scalars(
                select(ModelPattern).where(
                    ModelPattern.model_id.in_({pair[0] for pair in pairs}),
                    ModelPattern.pattern.in_({pair[1] for pair in pairs}),
                )
            ).all()
        )
        if pairs
        else ()
    )
    stored = {(item.model_id, item.pattern): item for item in existing}
    issues: list[Issue] = []
    for row_no, row in rows:
        key = (row.get("model_id", ""), row.get("pattern", ""))
        other = stored.get(key)
        if other is not None and other.id != row.get("id", ""):
            issues.append(
                Issue(
                    row_no,
                    "duplicate_key",
                    f"(model_id, pattern)={key} already stored as id={other.id!r}",
                )
            )
    return issues


def _validate_field_rows(session: Session, rows: list[tuple[int, dict[str, str]]]) -> list[Issue]:
    pairs = {(row["model_id"], row["field_name"]) for _, row in rows if row.get("field_name", "")}
    existing = (
        tuple(
            session.scalars(
                select(ModelFieldTemplate).where(
                    ModelFieldTemplate.model_id.in_({pair[0] for pair in pairs}),
                    ModelFieldTemplate.field_name.in_({pair[1] for pair in pairs}),
                )
            ).all()
        )
        if pairs
        else ()
    )
    stored = {(item.model_id, item.field_name): item for item in existing}
    issues: list[Issue] = []
    for row_no, row in rows:
        key = (row.get("model_id", ""), row.get("field_name", ""))
        other = stored.get(key)
        if other is not None and other.id != row.get("id", ""):
            issues.append(
                Issue(
                    row_no,
                    "duplicate_key",
                    f"(model_id, field_name)={key} already stored as id={other.id!r}",
                )
            )
    return issues


def _plan(
    session: Session,
    kind: str,
    rows: list[tuple[int, dict[str, str]]],
    allow_update: bool,
    report: Report,
    source: str,
    actor: str,
) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    for row_no, row in rows:
        existing = session.get(_model_for(kind), row["id"])
        if existing is None:
            session.add(_build(kind, row, now, source, actor))
            report.inserted += 1
            continue
        diffs = _diff(existing, kind, row)
        if not diffs:
            report.skipped += 1
            continue
        if not allow_update:
            report.conflicts += 1
            report.issues.append(
                Issue(
                    row_no,
                    "conflict",
                    f"id={row['id']!r} exists with different content: " + "; ".join(diffs),
                )
            )
            continue
        for name in (*REQUIRED_COLUMNS[kind], *OPTIONAL_COLUMNS[kind]):
            setattr(existing, name, _convert_field(name, row.get(name, "")))
        existing.source = source
        existing.created_by = actor
        existing.updated_at = now
        report.updated += 1


def _build(kind: str, row: dict[str, str], now: datetime, source: str, actor: str) -> object:
    """Build a new ORM row; called only after the whole file validated successfully."""
    if kind == KIND_MASTER:
        return ModelMaster(
            id=row["id"],
            model_code=row["model_code"],
            name=row["name"],
            category=row["category"],
            status=row["status"],
            effective_from=_as_date(row["effective_from"]),
            effective_to=_as_date(row.get("effective_to", "")),
            source=source,
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
    if kind == KIND_ALIAS:
        return ModelAlias(
            id=row["id"],
            alias=row["alias"],
            model_id=row["model_id"],
            source=source,
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
    if kind == KIND_PATTERN:
        return ModelPattern(
            id=row["id"],
            model_id=row["model_id"],
            pattern=row["pattern"],
            priority=int(row["priority"]),
            kind=row["kind"],
            source=source,
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
    return ModelFieldTemplate(
        id=row["id"],
        model_id=row["model_id"],
        field_name=row["field_name"],
        field_type=row["field_type"],
        unit=row.get("unit", "") or None,
        required=_as_bool(row["required"]),
        sort_order=int(row["sort_order"]),
        source=source,
        created_by=actor,
        created_at=now,
        updated_at=now,
    )


def _model_for(kind: str) -> type:
    """Return the ORM class of a kind; used for primary-key lookups only."""
    if kind == KIND_MASTER:
        return ModelMaster
    if kind == KIND_ALIAS:
        return ModelAlias
    if kind == KIND_PATTERN:
        return ModelPattern
    return ModelFieldTemplate


def _diff(existing: object, kind: str, row: dict[str, str]) -> list[str]:
    diffs: list[str] = []
    for name in (*REQUIRED_COLUMNS[kind], *OPTIONAL_COLUMNS[kind]):
        incoming = _convert_field(name, row.get(name, ""))
        current = getattr(existing, name)
        if incoming != current:
            diffs.append(f"{name}: stored={current!r} incoming={incoming!r}")
    return diffs


def _natural_key(kind: str, row: dict[str, str]) -> tuple[str, ...]:
    if kind == KIND_MASTER:
        return (row.get("model_code", ""), row.get("effective_from", ""))
    if kind == KIND_ALIAS:
        # Uniqueness is on the loose alias form, not on the raw text.
        return (normalize_loose(row.get("alias", "")),)
    if kind == KIND_PATTERN:
        return (row.get("model_id", ""), row.get("pattern", ""))
    return (row.get("model_id", ""), row.get("field_name", ""))


def _natural_label(kind: str) -> str:
    if kind == KIND_MASTER:
        return "(model_code, effective_from)"
    if kind == KIND_ALIAS:
        return "alias"
    if kind == KIND_PATTERN:
        return "(model_id, pattern)"
    return "(model_id, field_name)"


def _convert_field(name: str, raw: str) -> object:
    text = raw.strip()
    if name in DATE_COLUMNS:
        return _as_date(text)
    if name in INT_COLUMNS:
        if not text:
            return 0
        return int(text)
    if name in BOOL_COLUMNS:
        return _as_bool(text)
    if name == "unit":
        return text or None
    return text


def _as_date(raw: str) -> date | None:
    text = raw.strip()
    if not text:
        return None
    return date.fromisoformat(text)


def _as_bool(raw: str) -> bool:
    text = raw.strip().lower()
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES or text == "":
        return False
    raise ValueError(f"expected one of {sorted(TRUE_VALUES | FALSE_VALUES)}, got {raw!r}")


def _overlaps(
    start: date | None,
    end: date | None,
    other_start: date | None,
    other_end: date | None,
) -> bool:
    left_open = end is None or other_start is None or end >= other_start
    right_open = other_end is None or start is None or other_end >= start
    return left_open and right_open


def _print_report(args: argparse.Namespace, report: Report) -> None:
    mode = "apply" if args.apply else "dry-run"
    print(f"[import_models] kind={args.kind} file={args.file} mode={mode} source={args.source}")
    print(
        f"[import_models] inserted={report.inserted} updated={report.updated} "
        f"skipped={report.skipped} conflicts={report.conflicts}"
    )
    for issue in report.issues:
        location = "-" if issue.row is None else f"row {issue.row}"
        print(f"[import_models] issue {location} code={issue.code} detail={issue.detail}")
    if report.issues:
        print("[import_models] result=blocked (nothing written)")
    else:
        print("[import_models] result=ok")


if __name__ == "__main__":
    sys.exit(main())
