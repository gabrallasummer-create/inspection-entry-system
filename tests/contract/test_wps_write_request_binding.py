"""M-3 离线只读预检 / 请求装配（``src/application/wps_write_request_binding.py``）的契约件。

覆盖验收计划 V1–V14（含 V4a–d、V8a/b 拆分节点）与真值表 T1 行 1–25 的每一条首拒出口。
命名口径：``test_v*`` 钉验收计划编号，``test_t1*`` 钉真值表行，``test_shape_order*`` 钉步 0b 的
**检查先后**（用「两种违例同时存在时抛出的是哪一个类型」来证顺序，不靠文案）。同一条主张只在
最合适处断言一次。

夹具纪律（与 ``tests/contract/test_wps_run_source.py`` 同口径）：

* 一次性 ``tmp_path`` sqlite + ``create_all``；``wps_sync_operation`` 属独立的 ``WpsSyncBase``，
  本文件**显式**建表，只为其行数做绝对计数。
* 装载与提交一律发生在任何测量窗口**之外**（夹具语句不计入窗口）。
* 两条观察缝：① ``before_cursor_execute`` 的语句全文与分类计数；② ``Session.execute`` 与七个
  事务性入口的 monkeypatch spy（后者记录调用与 ``session.autoflush`` 采样）。除此之外没有第三条
  缝 —— 认领与目标读写不在本模块行为面内，改由 AST 静态依赖断言承担（方案 §四第 1 条）。
* 假指针 / 假 G1 只用于「顺序」与「跨语句翻转（W1）」两类夹具；``SQL ≤ 2``、零副作用等计数主张
  一律在**真指针 + 真库**上断言。
* 覆盖限制（如实登记）：W1 由假指针 + 假 G1 复现「两条只读语句之间 ``is_current`` 翻转」，
  **不**代表真实 SQLite 并发提交下已观察到该形态；W2（出厂之后指针变化）不属本单元可闭合范围。
"""

from __future__ import annotations

import ast
import dataclasses
import os
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.wps.errors import WpsDigestFieldNone, WpsPayloadInvalid
from src.adapters.wps.idempotency import build_payload_digest, build_payload_snapshot
from src.adapters.wps.sync_log import WpsSyncBase, WpsSyncOperation
from src.application import wps_write_request_binding as binding
from src.application.judgment_service import Reading, _canonical_input_of
from src.application.wps_confirmation_context import (
    ConfirmationPolicy,
    ConfirmationScope,
    ConfirmationSubject,
)
from src.application.wps_run_source import (
    RunSourceFacts,
    RunSourceReadError,
    RunSourceRejection,
    RunSourceRejectionReason,
    RunSourceUsageError,
)
from src.application.wps_sync_service import CandidateSpec, RunPointer, SyncRequest
from src.application.wps_write_request_binding import (
    BindingBlocked,
    BindingInputs,
    BindingRejectionReason,
    BindingRequest,
    DatabaseRunPointer,
    PointerReadError,
    bind_write_request,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import JudgmentRecord, JudgmentRun

NOW = datetime(2026, 10, 16, 0, 0, 0)

#: 必须与快照内嵌的 ``batch_id`` 相同，否则步 6 先落 ``snapshot_batch_mismatch``（那是另一条线）。
BATCH = "batch-1"
OTHER_BATCH = "batch-2"
RUN = "syn-m3-run"
OTHER_RUN = "syn-m3-run-b"
ABSENT_RUN = "syn-m3-run-absent"
RECORD_KEY = "p:1"
CONTEXT = '{"policy": "syn", "spec_items": []}'
PLATFORM = "kdocs"
PRINCIPAL = "principal-1"
FILE_REF = "file-1"
SHEET = "sheet-1"
OP_KIND = "append"
DISCRIMINATOR = "d1"
MAPPING_VERSION = "map-v1"
BATCH_COLUMN = "检测批号"
PACKAGE_COLUMN = "送检包号"
VALUES: dict[str, str] = {BATCH_COLUMN: "b-01", "检测值": "1.23"}

POLICY = ConfirmationPolicy(
    version="confirm-policy-1",
    scopes=frozenset({ConfirmationScope.REVIEW_REASONS}),
    risk_review_reasons=frozenset({"low_confidence", "unparseable_numeric", "unresolved_record"}),
    risk_model_states=frozenset({"pending_model", "human_review"}),
    known_model_states=frozenset({"auto", "pending_model", "human_review"}),
)

#: 列名合法非空；``values`` 里没有这两个键 ⇒ 预检必须放行（结构性检查只判列名）。
CANDIDATE = CandidateSpec(batch_column=BATCH_COLUMN, package_column=PACKAGE_COLUMN)


def digest_of(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _reading(field_name: str, *, needs_review: bool = False) -> Reading:
    """与 M-2 契约件同形的读数：``group_key`` / ``record_no`` 皆空 ⇒ 回落 ``record_key="p:1"``。"""
    return Reading(
        page_no=1,
        field_name=field_name,
        raw_text="1.23",
        normalized_value="1.23",
        unit="mm",
        value_qualifier="",
        value_uncertainty=None,
        uncertainty_invalid=False,
        needs_review=needs_review,
        review_reasons=("low_confidence",) if needs_review else (),
        group_key=None,
        record_no=None,
    )


def _snapshot(batch_id: str = BATCH, *, needs_review: bool = False) -> str:
    return _canonical_input_of(
        batch_id=batch_id,
        readings=[_reading("field_2", needs_review=needs_review), _reading("field_5")],
        field_item_map={},
        spec_version="sv-1",
        policy_version="pd" + "0" * 62,
        spec_digest="sd" + "0" * 62,
    )


SNAPSHOT_CLEAN = _snapshot()
DIGEST_CLEAN = digest_of(SNAPSHOT_CLEAN)
SNAPSHOT_RISK = _snapshot(needs_review=True)
DIGEST_RISK = digest_of(SNAPSHOT_RISK)
#: 快照行内自洽（摘要正确）但内嵌批次是**另一个**批号 ⇒ 步 6 的 ``snapshot_batch_mismatch``。
SNAPSHOT_WRONG_BATCH = _snapshot(batch_id=OTHER_BATCH)
DIGEST_WRONG_BATCH = digest_of(SNAPSHOT_WRONG_BATCH)
EMPTY_SNAPSHOT = ""
EMPTY_SNAPSHOT_DIGEST = digest_of(EMPTY_SNAPSHOT)


def payload_digest_of(values: Mapping[str, str], mapping_version: str) -> str:
    return build_payload_digest(
        build_payload_snapshot(dict(values)).encode("utf-8"), mapping_version
    )


#: 空载荷的摘要：T1 行 25 的出厂值必须是这个 64 位十六进制串，而不是空串。
EMPTY_PAYLOAD_DIGEST = payload_digest_of({}, MAPPING_VERSION)


# --------------------------------------------------------------------------- #
# 夹具与行构造                                                                 #
# --------------------------------------------------------------------------- #


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = create_engine(f"sqlite:///{tmp_path / 'm3-binding.db'}")
    Base.metadata.create_all(eng)
    WpsSyncBase.metadata.create_all(
        eng, tables=[WpsSyncBase.metadata.tables[WpsSyncOperation.__tablename__]]
    )
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _batch_row(batch_id: str = BATCH) -> ScanBatch:
    return ScanBatch(
        id=batch_id,
        source="upload",
        uploaded_by="syn-tester",
        file_name="syn.png",
        file_digest=f"syn-digest-{batch_id}",
        ingest_identity=f"syn-identity-{batch_id}",
        digest_protocol="page-bundle-v1",
        byte_size=64,
        page_count=1,
        status="done",
        attempt_count=1,
        failed_stage=None,
        failure_reason=None,
        detection_date=None,
        detection_date_source=None,
        trace_id=f"syn-trace-{batch_id}",
        attempt_token=f"syn-token-{batch_id}",
        created_at=NOW,
        updated_at=NOW,
    )


def _run_row(
    *,
    run_id: str = RUN,
    batch_id: str = BATCH,
    status: str = "ok",
    snapshot: str = SNAPSHOT_CLEAN,
    record_count: int = 1,
    is_current: bool = True,
) -> JudgmentRun:
    """行内自洽：``input_digest`` 一律由 ``input_snapshot`` 现算，绝不用字面量冒充。"""
    return JudgmentRun(
        id=run_id,
        batch_id=batch_id,
        spec_version="sv-1",
        policy_version="pd" + "0" * 62,
        input_digest=digest_of(snapshot),
        input_snapshot=snapshot,
        context_snapshot=CONTEXT,
        status=status,
        blocked_code=None if status == "ok" else "syn-block",
        blocked_detail=None if status == "ok" else "synthetic block",
        record_count=record_count,
        is_current=is_current,
        started_at=NOW,
        finished_at=NOW,
    )


def _record_row(
    *,
    record_id: str = "syn-m3-rec-row-1",
    batch_id: str = BATCH,
    run_id: str = RUN,
    record_key: str = RECORD_KEY,
    digest: str = DIGEST_CLEAN,
) -> JudgmentRecord:
    return JudgmentRecord(
        id=record_id,
        batch_id=batch_id,
        record_key=record_key,
        run_id=run_id,
        spec_version="sv-1",
        policy_version="pd" + "0" * 62,
        input_digest=digest,
        quality_status="pass",
        workflow_status="pass",
        duplicate=False,
        ctq_veto=False,
        reason_code=None,
        reason="",
        created_at=NOW,
        updated_at=NOW,
    )


def _seed(factory: sessionmaker[Session], *rows: Any) -> None:
    with factory() as session:
        session.add_all(list(rows))
        session.commit()


@pytest.fixture
def happy(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    """一次成功装配的最小库状态：批次 + 唯一 current 且自洽的运行 + 成员记录行。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    return factory


def _inputs(**overrides: Any) -> BindingInputs:
    merged: dict[str, Any] = {
        "batch_id": BATCH,
        "judgment_run_id": RUN,
        "record_key": RECORD_KEY,
        "expected_input_digest": DIGEST_CLEAN,
        "platform": PLATFORM,
        "principal_id": PRINCIPAL,
        "file_id": FILE_REF,
        "file_token": None,
        "sheet_id": SHEET,
        "op_kind": OP_KIND,
        "operation_discriminator": DISCRIMINATOR,
        "mapping_version": MAPPING_VERSION,
        "values": dict(VALUES),
        "candidate": CANDIDATE,
        "policy": POLICY,
    }
    merged.update(overrides)
    return BindingInputs(**merged)


def _call(
    session: Session,
    *,
    inputs: BindingInputs | None = None,
    pointer: Any = None,
) -> BindingBlocked | BindingRequest:
    """``pointer=None`` 走模块内建的 ``DatabaseRunPointer``（真库路径）。"""
    return bind_write_request(session, inputs if inputs is not None else _inputs(), pointer=pointer)


def _facts(**overrides: Any) -> RunSourceFacts:
    merged: dict[str, Any] = {
        "judgment_run_id": RUN,
        "batch_id": BATCH,
        "spec_version": "sv-1",
        "policy_version": "pd" + "0" * 62,
        "input_digest": DIGEST_CLEAN,
        "input_snapshot": SNAPSHOT_CLEAN,
        "context_snapshot": CONTEXT,
        "status": "ok",
        "blocked_code": None,
        "record_count": 1,
        "is_current": True,
        "record_in_run": True,
    }
    merged.update(overrides)
    return RunSourceFacts(**merged)


def _pointer_row(**overrides: Any) -> RunPointer:
    merged: dict[str, Any] = {
        "judgment_run_id": RUN,
        "input_digest": DIGEST_CLEAN,
        "status": "ok",
        "record_count": 1,
        "is_current": True,
    }
    merged.update(overrides)
    return RunPointer(**merged)


class _FakePointer:
    """受控指针夹具：如实返回给定行，并记录调用次数与入参（不访问 DB）。"""

    def __init__(self, rows: Sequence[RunPointer] = ()) -> None:
        self._rows = tuple(rows)
        self.calls: list[str] = []

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls.append(batch_id)
        return self._rows

    @property
    def call_count(self) -> int:
        return len(self.calls)


class _CountingG1:
    """假 G1：记录调用次数，返回给定结论（只用于顺序 / W1 / 夹具型断言）。"""

    def __init__(self, outcome: RunSourceFacts | RunSourceRejection) -> None:
        self._outcome = outcome
        self.calls = 0
        self.kwargs: dict[str, Any] = {}

    def __call__(self, session: Session, **kwargs: Any) -> RunSourceFacts | RunSourceRejection:
        self.calls += 1
        self.kwargs = kwargs
        return self._outcome


class _CountingExit:
    """包一层**真的** ``to_sync_request_fields``（原件在打桩前捕获），只数调用次数。"""

    def __init__(self) -> None:
        self._original = binding.to_sync_request_fields
        self.calls = 0

    def __call__(self, outcome: Any) -> Any:
        self.calls += 1
        return self._original(outcome)


def _install_g1(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> _CountingG1:
    spy = _CountingG1(outcome)
    monkeypatch.setattr(binding, "load_run_for_confirmation", spy)
    return spy


def _install_exit_spy(monkeypatch: pytest.MonkeyPatch) -> _CountingExit:
    spy = _CountingExit()
    monkeypatch.setattr(binding, "to_sync_request_fields", spy)
    return spy


# --------------------------------------------------------------------------- #
# 插桩：SQL 事件窗口 + 七个事务性入口 spy + 语句执行瞬间的 autoflush 采样          #
# --------------------------------------------------------------------------- #

#: 只 spy **真实存在**的 Session 公开入口（与 ``test_wps_run_source.py`` 同一名单）。
_SESSION_SIDE_EFFECTS: tuple[str, ...] = (
    "commit",
    "rollback",
    "close",
    "flush",
    "expire",
    "expire_all",
    "refresh",
)

_WRITE_KEYWORDS = ("INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "DROP", "ALTER", "TRUNCATE")


def _statement_kind(statement: str) -> str:
    head = statement.strip().upper()
    if head.startswith("SELECT") or head.startswith("WITH"):
        return "READ"
    if any(head.startswith(keyword) for keyword in _WRITE_KEYWORDS):
        return "WRITE"
    return "OTHER"


class _Instrument:
    """一次插桩、多处共用：语句全文 + 分类计数 + ``Session`` spy + autoflush 采样。"""

    def __init__(self, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        self.statements: list[str] = []
        self.side_effects: list[str] = []
        self.autoflush_flags: list[bool] = []
        self.active = False
        event.listen(engine, "before_cursor_execute", self._on_execute)
        for name in _SESSION_SIDE_EFFECTS:
            monkeypatch.setattr(Session, name, self._wrap(name, getattr(Session, name)))
        monkeypatch.setattr(Session, "execute", self._wrap_execute(Session.execute))

    def _on_execute(self, conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if self.active:
            self.statements.append(statement)

    def _wrap(self, name: str, original: Any) -> Any:
        def wrapper(session: Session, *args: Any, **kwargs: Any) -> Any:
            if self.active:
                self.side_effects.append(name)
            return original(session, *args, **kwargs)

        return wrapper

    def _wrap_execute(self, original: Any) -> Any:
        def wrapper(session: Session, *args: Any, **kwargs: Any) -> Any:
            if self.active:
                self.autoflush_flags.append(bool(session.autoflush))
            return original(session, *args, **kwargs)

        return wrapper

    def reads(self) -> list[str]:
        return [s for s in self.statements if _statement_kind(s) == "READ"]

    def writes(self) -> list[str]:
        return [s for s in self.statements if _statement_kind(s) == "WRITE"]

    def detach(self, engine: Engine) -> None:
        event.remove(engine, "before_cursor_execute", self._on_execute)


@pytest.fixture
def instr(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Instrument]:
    instrument = _Instrument(engine, monkeypatch)
    yield instrument
    instrument.detach(engine)


@contextmanager
def _window(instrument: _Instrument) -> Iterator[_Instrument]:
    instrument.statements.clear()
    instrument.side_effects.clear()
    instrument.autoflush_flags.clear()
    instrument.active = True
    try:
        yield instrument
    finally:
        instrument.active = False


def _sync_op_count(factory: sessionmaker[Session]) -> int:
    """用**另开**的只读 Session 计数，不混入受控窗口。"""
    with factory() as session:
        return int(session.execute(select(func.count()).select_from(WpsSyncOperation)).scalar())


def _identities(session: Session) -> tuple[tuple[str, ...], ...]:
    """``new`` / ``dirty`` / ``deleted`` 三集合的实体身份快照，供逐项前后比对。"""

    def key(items: Any) -> tuple[str, ...]:
        return tuple(f"{type(item).__name__}:{id(item)}" for item in items)

    return key(session.new), key(session.dirty), key(session.deleted)


def _dirty(session: Session, form: str) -> list[Any]:
    """按三种既有形态把会话弄脏，返回**脏之前**就存在于该集合里的那些对象。"""
    if form == "new":
        pending = _record_row(record_id="syn-m3-pending")
        session.add(pending)
        return [pending]
    if form == "dirty":
        loaded = session.get(JudgmentRun, RUN)
        assert loaded is not None
        loaded.record_count = 99
        return [loaded]
    doomed = session.get(JudgmentRecord, "syn-m3-rec-row-1")
    assert doomed is not None
    session.delete(doomed)
    return [doomed]


# --------------------------------------------------------------------------- #
# 正例基线：真指针 + 真库 ⇒ 一次成功装配（V5 / V7 / V8a 的共同锚点）                #
# --------------------------------------------------------------------------- #


def test_v5_happy_path_issues_exactly_two_business_reads(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """T1 行 22：0a–7 全通过 ⇒ ``BindingRequest``；全程业务 SELECT 恰 2 条、WRITE 0 条。"""
    with happy() as session, _window(instr):
        result = _call(session)
    assert isinstance(result, BindingRequest), result
    assert len(instr.reads()) == 2
    assert instr.writes() == []
    assert instr.autoflush_flags == [False, False]
    assert instr.side_effects == []


def test_v5_pointer_statement_is_explicit_columns_without_order_by_or_limit(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """μ1 的锚：指针那条语句是显式列 ``select``，无 ``ORDER BY`` / ``LIMIT``，也不 ``SELECT *``。"""
    with happy() as session, _window(instr):
        _call(session)
    pointer_sql = instr.reads()[0]
    split = re.match(r"\s*SELECT\s+(.*?)\s+FROM\s", pointer_sql, re.DOTALL)
    assert split is not None, pointer_sql
    columns = [item.strip() for item in split.group(1).split(",")]
    assert columns == [
        "judgment_run.id",
        "judgment_run.input_digest",
        "judgment_run.status",
        "judgment_run.record_count",
        "judgment_run.is_current",
    ]
    assert "ORDER BY" not in pointer_sql.upper()
    assert "LIMIT" not in pointer_sql.upper()
    assert "*" not in pointer_sql
    tail = pointer_sql[split.end() :]
    assert "judgment_run.batch_id" in tail
    assert "is_current" in tail


def test_v5_autoflush_is_disabled_at_execution_and_restored_after(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """μ13 的锚：两条语句**执行瞬间** ``session.autoflush`` 均为 ``False``，调用后回到 ``True``。"""
    with happy() as session:
        assert session.autoflush is True
        with _window(instr):
            _call(session)
        assert instr.autoflush_flags == [False, False]
        assert session.autoflush is True


def test_v5_dialect_begin_and_pragma_are_reported_separately(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """``autobegin`` 与方言自发的 ``BEGIN`` / ``PRAGMA`` 属 OTHER，既不并入也不清零业务
    SELECT 计数。"""
    with happy() as session, _window(instr):
        _call(session)
    non_read = [s for s in instr.statements if _statement_kind(s) != "READ"]
    assert len(instr.reads()) == 2
    assert instr.writes() == []
    assert all(_statement_kind(s) == "OTHER" for s in non_read), non_read


@pytest.mark.parametrize("state", ["clean", "risk"])
def test_v8a_clean_and_risk_both_ship_the_conservative_triple(
    factory: sessionmaker[Session], instr: _Instrument, state: str
) -> None:
    """V8a：``CLEAN`` 与 ``RISK_PRESENT`` 都出厂，且确认三元组恒 ``(True, False, "")``
    （μ6 的锚）。"""
    snapshot = SNAPSHOT_CLEAN if state == "clean" else SNAPSHOT_RISK
    digest = digest_of(snapshot)
    _seed(factory, _batch_row(), _run_row(snapshot=snapshot), _record_row(digest=digest))
    with factory() as session, _window(instr):
        result = _call(session, inputs=_inputs(expected_input_digest=digest))
    assert isinstance(result, BindingRequest), result
    shipped = result.request
    assert shipped.requires_human_confirmation is True
    assert shipped.human_confirmed is False
    assert shipped.confirmation_ref == ""
    assert isinstance(shipped, SyncRequest)
    assert isinstance(result.subject, ConfirmationSubject)
    assert result.facts.record_in_run is True
    assert result.subject.input_digest == digest


# --------------------------------------------------------------------------- #
# V1 / T1 行 8–12：主体段不可用 ⇒ 零 SQL，指针与 G1 一次都没被调用                 #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("overrides", "expected_reasons", "expected_empty_segment"),
    [
        ({"file_id": "", "file_token": ""}, ("subject_incomplete",), "file_ref"),
        ({"operation_discriminator": ""}, ("subject_incomplete",), "operation_discriminator"),
        ({"expected_input_digest": "Z" * 64}, ("subject_segment_shape_invalid",), ""),
        (
            {"expected_input_digest": ""},
            ("subject_incomplete", "subject_segment_shape_invalid"),
            "input_digest",
        ),
    ],
    ids=["file_ref_empty", "discriminator_empty", "digest_shape_only", "digest_empty_both_codes"],
)
def test_v1_subject_unavailable_emits_zero_sql_with_real_pointer(
    happy: sessionmaker[Session],
    instr: _Instrument,
    overrides: dict[str, Any],
    expected_reasons: tuple[str, ...],
    expected_empty_segment: str,
) -> None:
    """真指针路径下步 1 早拒：窗口内一条语句都没有 ⇒ 指针语句根本没发出（μ15 的锚）。"""
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(**overrides))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.SUBJECT_UNAVAILABLE
    assert result.source_reason == ""
    assert result.context_reasons == expected_reasons
    if expected_empty_segment:
        assert expected_empty_segment in dict(result.detail)["segment_names"]
    assert instr.statements == []


def test_v1_subject_unavailable_never_calls_injected_pointer_or_run_source(
    happy: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V1 的计数形态：假指针 ``current_runs`` 调用次数 = 0，假 G1 调用次数 = 0（绝对计数）。"""
    g1 = _install_g1(monkeypatch, _facts())
    pointer = _FakePointer([_pointer_row()])
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(file_id="", file_token=""), pointer=pointer)
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.SUBJECT_UNAVAILABLE
    assert pointer.call_count == 0
    assert g1.calls == 0
    assert instr.statements == []


def test_t1_row10_file_id_and_file_token_both_none_raises_digest_field_none(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """两个都 ``None`` ⇒ ``WpsDigestFieldNone`` 原样上抛：不折成空串、不转业务拒绝。"""
    with happy() as session, _window(instr), pytest.raises(WpsDigestFieldNone):
        _call(session, inputs=_inputs(file_id=None, file_token=None))
    assert instr.statements == []


# --------------------------------------------------------------------------- #
# V2 / T1 行 14–16：指针三形态不折叠                                             #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("rows", "expected_count"),
    [
        ((), "0"),
        ((_pointer_row(), _pointer_row(judgment_run_id=OTHER_RUN)), "2"),
        ((_pointer_row(judgment_run_id=OTHER_RUN),), "1"),
    ],
    ids=["zero_current", "two_current", "one_but_other_run"],
)
def test_v2_pointer_shapes_are_not_collapsed(
    happy: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
    rows: tuple[RunPointer, ...],
    expected_count: str,
) -> None:
    """三形态各给一条结论，``observed_count`` 如实 0 / 2 / 1；不出现服务侧 P0 文案（μ4 的锚）。"""
    g1 = _install_g1(monkeypatch, _facts())
    with happy() as session, _window(instr):
        result = _call(session, pointer=_FakePointer(rows))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.POINTER_NOT_SINGLE_CURRENT
    detail = dict(result.detail)
    assert detail["observed_count"] == expected_count
    assert detail["declared_judgment_run_id"] == RUN
    assert detail["batch_id"] == BATCH
    assert g1.calls == 0
    rendered = repr(result)
    assert "RUN_MULTIPLE_CURRENT" not in rendered
    assert "RUN_NO_CURRENT" not in rendered


def test_v2_two_current_runs_in_db_are_reported_as_two(
    factory: sessionmaker[Session], instr: _Instrument
) -> None:
    """真库两行 current ⇒ 如实 2 条，且指针只发一条语句（有 ``limit(1)`` 就会报 1 条）。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(),
        _run_row(run_id=OTHER_RUN, snapshot=SNAPSHOT_RISK),
        _record_row(),
    )
    with factory() as session, _window(instr):
        result = _call(session)
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.POINTER_NOT_SINGLE_CURRENT
    assert dict(result.detail)["observed_count"] == "2"
    assert len(instr.reads()) == 1


# --------------------------------------------------------------------------- #
# V3 / C3：``PointerReadError`` 的合同                                           #
# --------------------------------------------------------------------------- #


def test_v3_pointer_read_error_is_a_plain_constructible_exception() -> None:
    """① 普通 ``Exception`` 子类；② 单参可构造；③ ``str`` 为固定文本；④ 不是 dataclass。"""
    assert issubclass(PointerReadError, Exception)
    assert dataclasses.is_dataclass(PointerReadError) is False
    error = PointerReadError(binding._POINTER_READ_ERROR_TEXT)
    assert str(error) == "POINTER_READ_FAILED"
    assert error.__cause__ is None


def test_v3_pointer_statement_failure_fails_closed_with_suppressed_cause(
    factory: sessionmaker[Session],
    engine: Engine,
    instr: _Instrument,
) -> None:
    """表缺失 ⇒ 指针语句抛错即 ``PointerReadError``：不返回结论、不替调用方收尾（μ3 的锚）。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE judgment_run"))
    with factory() as session, _window(instr), pytest.raises(PointerReadError) as excinfo:
        _call(session)
    assert excinfo.value.__cause__ is None
    assert str(excinfo.value) == "POINTER_READ_FAILED"
    assert len(instr.reads()) == 1
    assert instr.side_effects == []


# --------------------------------------------------------------------------- #
# V4a–d：两层洁净守卫与「首拒是谁」                                              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("form", ["new", "dirty", "deleted"])
def test_v4a_bind_rejects_dirty_session_with_zero_sql_and_keeps_the_sets(
    happy: sessionmaker[Session], instr: _Instrument, form: str
) -> None:
    """步 0a：三种脏形态各自 ``RunSourceUsageError`` 上抛、零 SQL，且脏集合原样保留。"""
    with happy() as session:
        expected = _dirty(session, form)
        with _window(instr), pytest.raises(RunSourceUsageError) as excinfo:
            _call(session)
        assert instr.statements == []
        assert instr.autoflush_flags == []
        # 必须在会话作用域**之内**判：``close()`` 会清空 new / dirty / deleted，
        # 作用域之外读到空集会把「集合被保留」这条主张证成假阴性。
        assert list(getattr(session, form)) == expected
    assert "not clean" in str(excinfo.value)


@pytest.mark.parametrize("form", ["new", "dirty", "deleted"])
def test_v4b_database_run_pointer_has_its_own_guard(
    happy: sessionmaker[Session], instr: _Instrument, form: str
) -> None:
    """V4b：适配器**自身**那层守卫单独证 —— 直接调 ``current_runs`` 也即抛、零 SQL。"""
    with happy() as session:
        _dirty(session, form)
        pointer = DatabaseRunPointer(session)
        with _window(instr), pytest.raises(RunSourceUsageError):
            pointer.current_runs(BATCH)
        assert instr.statements == []


def test_v4c_dirty_session_wins_over_invalid_subject(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """脏会话 + 主体无效：首拒是 ``RunSourceUsageError``，**不是** ``BindingBlocked``
    （μ2 的锚）。"""
    with happy() as session:
        _dirty(session, "new")
        with _window(instr), pytest.raises(RunSourceUsageError):
            _call(session, inputs=_inputs(file_id="", file_token=""))
        assert instr.statements == []


def test_v4d_cleanliness_guard_runs_before_any_pointer_call(
    happy: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0a 先于任何指针调用：注入的假指针调用次数 = 0（不把洁净保证委托给注入对象）。"""
    g1 = _install_g1(monkeypatch, _facts())
    pointer = _FakePointer([_pointer_row()])
    with happy() as session:
        _dirty(session, "new")
        with _window(instr), pytest.raises(RunSourceUsageError):
            _call(session, pointer=pointer)
        assert pointer.call_count == 0
        assert g1.calls == 0
        assert instr.statements == []


def test_v4a_cleanliness_runs_before_the_pointer_identity_check(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """0a 先于 0b：脏会话 + 跨会话指针同时存在时抛 ``RunSourceUsageError``，而不是
    ``TypeError``。"""
    with happy() as session, happy() as other:
        _dirty(session, "new")
        foreign = DatabaseRunPointer(other)
        with _window(instr), pytest.raises(RunSourceUsageError):
            _call(session, pointer=foreign)
        assert instr.statements == []


# --------------------------------------------------------------------------- #
# V6 / T1 行 19–20：步 4 先于步 5，四列比较按固定列序                              #
# --------------------------------------------------------------------------- #


def test_v6_is_current_flip_reports_source_row_not_current_first(
    happy: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W1 夹具：指针说 current、G1 说非 current ⇒ 首拒 ``SOURCE_ROW_NOT_CURRENT``（μ5 的锚）。

    夹具同时让 ``status`` 与 ``record_count`` 两列不一致：只翻 ``is_current`` 时步 4 与步 5
    谁先都给同一结论，钉不住顺序；两个条件并存才证明「复核先于比较」。

    覆盖限制：本夹具证明的是**判定顺序**，不证明真实并发提交下已观察到该形态。
    """
    _install_g1(monkeypatch, _facts(is_current=False, status="blocked", record_count=2))
    with happy() as session, _window(instr):
        result = _call(session, pointer=_FakePointer([_pointer_row()]))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.SOURCE_ROW_NOT_CURRENT
    assert result.reason is not BindingRejectionReason.SOURCE_POINTER_DISAGREE
    assert dict(result.detail)["judgment_run_id"] == RUN
    assert result.context_reasons == ()


def test_t1_row20_four_column_mismatch_groups_in_fixed_column_order(
    happy: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``is_current`` 相符而 ``status`` / ``record_count`` 不符 ⇒ 按白名单列序给三元组分组。"""
    _install_g1(monkeypatch, _facts(status="blocked", record_count=2))
    with happy() as session, _window(instr):
        result = _call(session, pointer=_FakePointer([_pointer_row()]))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.SOURCE_POINTER_DISAGREE
    assert result.detail == (
        ("column", "status"),
        ("pointer_value", "ok"),
        ("row_value", "blocked"),
        ("column", "record_count"),
        ("pointer_value", "1"),
        ("row_value", "2"),
    )


def test_t1_row17_source_rejection_transcribes_g1_reason_without_new_keys(
    factory: sessionmaker[Session], instr: _Instrument
) -> None:
    """真库：G1 判 ``RUN_STATUS_NOT_OK`` ⇒ ``SOURCE_REJECTED`` + 原码 + 键去重、上限 4。"""
    _seed(factory, _batch_row(), _run_row(status="blocked"), _record_row())
    with factory() as session, _window(instr):
        result = _call(session)
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.SOURCE_REJECTED
    assert result.source_reason == str(RunSourceRejectionReason.RUN_STATUS_NOT_OK)
    keys = [key for key, _ in result.detail]
    assert keys[0] == "judgment_run_id"
    assert keys.count("judgment_run_id") == 1
    assert len(result.detail) <= 4
    assert len(instr.reads()) == 2


def test_t1_row18_run_source_read_error_propagates(
    factory: sessionmaker[Session],
    engine: Engine,
    instr: _Instrument,
) -> None:
    """T1 行 18：G1 侧底层失败 ⇒ ``RunSourceReadError`` 原样上抛，不降级为 ``BindingBlocked``。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE judgment_record"))
    with factory() as session, _window(instr), pytest.raises(RunSourceReadError):
        _call(session)
    assert instr.side_effects == []
    assert len(instr.reads()) == 2


# --------------------------------------------------------------------------- #
# V7：所有权                                                                    #
# --------------------------------------------------------------------------- #


def test_v7_existing_transaction_is_neither_ended_nor_replaced(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """调用方已存在的事务：同一对象、仍 active；七个副作用入口调用计数前后恒为 0（μ12 的锚）。"""
    with happy() as session:
        session.execute(text("SELECT 1"))
        txn_before = session.get_transaction()
        loaded = session.get(JudgmentRun, RUN)
        assert txn_before is not None and loaded is not None
        sets_before = _identities(session)
        with _window(instr):
            result = _call(session)
        assert isinstance(result, BindingRequest), result
        assert instr.side_effects == []
        txn_after = session.get_transaction()
        assert txn_after is txn_before
        assert txn_after.is_active is True
        assert session.in_transaction() is True
        assert _identities(session) == sets_before


def test_v7_loaded_entity_attributes_are_not_expired(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """已加载实体的属性不因本单元被刷新：调用之后再读属性**不发出任何 SQL**。"""
    with happy() as session:
        loaded = session.get(JudgmentRun, RUN)
        assert loaded is not None
        with _window(instr):
            _call(session)
        assert len(instr.reads()) == 2
        with _window(instr):
            assert loaded.input_snapshot == SNAPSHOT_CLEAN
            assert loaded.record_count == 1
            assert loaded.is_current is True
        assert instr.statements == []


def test_v7_allows_autobegin_and_leaves_the_session_usable(
    factory: sessionmaker[Session], instr: _Instrument
) -> None:
    """无事务 → autobegin 只读事务是唯一允许的会话状态变化；调用后会话仍可用且未被 close。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session:
        assert session.get_transaction() is None
        with _window(instr):
            result = _call(session)
        assert isinstance(result, BindingRequest), result
        assert instr.side_effects == []
        assert session.in_transaction() is True
        assert session.get_transaction() is not None
        with _window(instr):
            assert session.execute(text("SELECT 1")).scalar() == 1
        assert instr.side_effects == []


def test_v7_underlying_failure_does_not_clean_up_for_the_caller(
    factory: sessionmaker[Session],
    engine: Engine,
    instr: _Instrument,
) -> None:
    """底层失败时不 ``rollback()``、不 ``close()``、不重发语句：恢复由调用方拥有。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE judgment_run"))
    with factory() as session:
        with _window(instr), pytest.raises(PointerReadError):
            _call(session)
        assert instr.side_effects == []
        assert len(instr.reads()) == 1
        assert session.in_transaction() is True
        # 「没被 close」写成**可观察行为**而不是属性断言：``Session`` 没有 ``is_closed``，
        # 窗口外再发一条只读语句仍成功、且失败窗口内的语句数不增长，才同时证明
        # 「未关闭」「未重发」「事务归属仍在调用方」。
        assert session.execute(text("SELECT 1")).scalar() == 1
        assert len(instr.reads()) == 1
        assert instr.side_effects == []


# --------------------------------------------------------------------------- #
# V8b / C1：步 6 不可用一律早拒，不调出口、不构造请求                             #
# --------------------------------------------------------------------------- #


def test_v8b_context_unavailable_ships_nothing_and_never_calls_the_exit(
    factory: sessionmaker[Session], instr: _Instrument, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真库：快照自洽但内嵌另一个批号 ⇒ ``CONTEXT_UNAVAILABLE`` + 出口调用计数 0（μ10 的锚）。"""
    _seed(factory, _batch_row(), _run_row(snapshot=SNAPSHOT_WRONG_BATCH), _record_row())
    exit_spy = _install_exit_spy(monkeypatch)
    with factory() as session, _window(instr):
        result = _call(session, inputs=_inputs(expected_input_digest=DIGEST_WRONG_BATCH))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.CONTEXT_UNAVAILABLE
    assert result.context_reasons == ("snapshot_batch_mismatch",)
    assert result.source_reason == ""
    assert hasattr(result, "request") is False
    assert exit_spy.calls == 0
    assert len(instr.reads()) == 2


def test_v8b_policy_not_configured_is_also_an_early_reject(
    happy: sessionmaker[Session], instr: _Instrument, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略空集合 ⇒ ``policy_not_configured``：同样早拒，detail 给的是策略版本本身。"""
    exit_spy = _install_exit_spy(monkeypatch)
    unconfigured = dataclasses.replace(POLICY, scopes=frozenset(), risk_review_reasons=frozenset())
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(policy=unconfigured))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.CONTEXT_UNAVAILABLE
    assert "policy_not_configured" in result.context_reasons
    assert dict(result.detail)["policy_version"] == unconfigured.version
    assert exit_spy.calls == 0


def test_v8b_empty_snapshot_facts_reach_snapshot_empty_early_reject(
    happy: sessionmaker[Session], instr: _Instrument, monkeypatch: pytest.MonkeyPatch
) -> None:
    """假 G1 给「快照为空但行内自洽」：步 6 早拒 ``snapshot_empty``，出口调用计数 0。"""
    _install_g1(
        monkeypatch,
        _facts(input_snapshot=EMPTY_SNAPSHOT, input_digest=EMPTY_SNAPSHOT_DIGEST),
    )
    exit_spy = _install_exit_spy(monkeypatch)
    pointer_row = _pointer_row(input_digest=EMPTY_SNAPSHOT_DIGEST)
    inputs = _inputs(expected_input_digest=EMPTY_SNAPSHOT_DIGEST)
    with happy() as session, _window(instr):
        result = _call(session, inputs=inputs, pointer=_FakePointer([pointer_row]))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.CONTEXT_UNAVAILABLE
    assert result.context_reasons == ("snapshot_empty",)
    assert exit_spy.calls == 0


# --------------------------------------------------------------------------- #
# V9：values 复制语义与主体同源                                                  #
# --------------------------------------------------------------------------- #


def test_v9_caller_mutation_after_the_call_does_not_reach_the_shipped_request(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """「先改再比」：返回后原地改入参字典，出厂 ``values`` 与 ``payload_digest`` 仍是进入时的值。"""
    caller_values = dict(VALUES)
    digest_before = payload_digest_of(caller_values, MAPPING_VERSION)
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(values=caller_values))
    assert isinstance(result, BindingRequest), result
    caller_values[BATCH_COLUMN] = "已改动"
    caller_values["新键"] = "x"
    assert result.request.values == VALUES
    assert result.request.values is not caller_values
    assert result.subject.payload_digest == digest_before
    assert payload_digest_of(result.request.values, result.request.mapping_version) == digest_before


def test_v9_payload_digest_has_exactly_one_source_and_no_third_read(
    happy: sessionmaker[Session], factory: sessionmaker[Session], instr: _Instrument
) -> None:
    """μ8 的锚：摘要只有一个来源（步 0c 那份复制），装配层不反读既有操作行 ⇒ 全程 2 条读。"""
    with happy() as session, _window(instr):
        result = _call(session)
    assert isinstance(result, BindingRequest), result
    assert len(instr.reads()) == 2
    assert result.subject.payload_digest == payload_digest_of(
        dict(result.request.values), result.request.mapping_version
    )
    assert result.subject.file_ref == result.request.file_id
    assert _sync_op_count(factory) == 0


# --------------------------------------------------------------------------- #
# V10 / T1 行 22–25：候选列结构检查只判列名，不替服务预判缺键                     #
# --------------------------------------------------------------------------- #


def test_v10_empty_candidate_column_is_rejected(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(candidate=CandidateSpec("", PACKAGE_COLUMN)))
    assert isinstance(result, BindingBlocked)
    assert result.reason is BindingRejectionReason.CANDIDATE_COLUMN_UNREACHABLE
    assert result.detail == (("column_name", "batch_column"), ("violation", "empty"))
    assert len(instr.reads()) == 2


def test_v10_missing_value_keys_are_not_prejudged_and_still_ship(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """列名合法但 ``values`` 缺这两个键 ⇒ 预检放行（μ11 的锚；服务侧观察到的仍是确认门禁）。"""
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(values={"无关列": "1"}))
    assert isinstance(result, BindingRequest), result
    assert set(result.request.values) == {"无关列"}


def test_t1_row25_empty_values_ships_a_request_with_a_valid_payload_digest(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """``values={}`` ∧ 判别键非空 ⇒ 仍出厂；``payload_digest`` 是空载荷的 64 位十六进制摘要。"""
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(values={}))
    assert isinstance(result, BindingRequest), result
    assert result.request.values == {}
    assert result.subject.payload_digest == EMPTY_PAYLOAD_DIGEST
    assert len(result.subject.payload_digest) == 64


# --------------------------------------------------------------------------- #
# V11：拒绝路径零副作用（绝对计数）+ 静态依赖断言                                 #
# --------------------------------------------------------------------------- #


class _Case:
    """一条拒绝形态：种子行 + 入参覆盖 +（可选）假指针行 / 假 G1 结论。"""

    def __init__(
        self,
        *,
        rows: tuple[Any, ...],
        overrides: dict[str, Any],
        pointer_rows: tuple[RunPointer, ...] | None = None,
        g1_outcome: RunSourceFacts | RunSourceRejection | None = None,
    ) -> None:
        self.rows = rows
        self.overrides = overrides
        self.pointer_rows = pointer_rows
        self.g1_outcome = g1_outcome


_BASE_ROWS = (_batch_row(), _run_row(), _record_row())

_REJECTION_CASES: dict[str, _Case] = {
    "subject_unavailable": _Case(rows=_BASE_ROWS, overrides={"file_id": "", "file_token": ""}),
    "pointer_not_single_current": _Case(rows=_BASE_ROWS, overrides={"judgment_run_id": ABSENT_RUN}),
    "source_rejected": _Case(
        rows=(_batch_row(), _run_row(status="blocked"), _record_row()), overrides={}
    ),
    "source_row_not_current": _Case(
        rows=_BASE_ROWS,
        overrides={},
        pointer_rows=(_pointer_row(),),
        g1_outcome=_facts(is_current=False),
    ),
    "source_pointer_disagree": _Case(
        rows=_BASE_ROWS,
        overrides={},
        pointer_rows=(_pointer_row(),),
        g1_outcome=_facts(status="blocked", record_count=2),
    ),
    "context_unavailable": _Case(
        rows=(_batch_row(), _run_row(snapshot=SNAPSHOT_WRONG_BATCH), _record_row()),
        overrides={"expected_input_digest": DIGEST_WRONG_BATCH},
    ),
    "candidate_column_unreachable": _Case(
        rows=_BASE_ROWS, overrides={"candidate": CandidateSpec("", PACKAGE_COLUMN)}
    ),
}


@pytest.mark.parametrize("shape", sorted(_REJECTION_CASES))
def test_v11_every_rejection_is_side_effect_free(
    factory: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    """七条拒绝各自：WRITE 语句绝对计数为 0、``wps_sync_operation`` 行数前后相等、
    零事务入口调用。"""
    case = _REJECTION_CASES[shape]
    _seed(factory, *case.rows)
    rows_before = _sync_op_count(factory)
    pointer = None if case.pointer_rows is None else _FakePointer(case.pointer_rows)
    if case.g1_outcome is not None:
        _install_g1(monkeypatch, case.g1_outcome)
    session = factory()
    try:
        with _window(instr):
            result = _call(session, inputs=_inputs(**case.overrides), pointer=pointer)
    finally:
        session.close()
    assert isinstance(result, BindingBlocked), result
    assert instr.writes() == []
    assert instr.side_effects == []
    assert _sync_op_count(factory) == rows_before


def test_v11_module_references_no_service_adapter_or_repository_symbols() -> None:
    """静态依赖断言：AST 的名字 / 属性 / 导入里不出现服务、适配器、仓储或认领符号。"""
    source = Path(binding.__file__).read_text(encoding="utf-8")
    forbidden = {
        "WpsSyncService",
        "new_sync",
        "replay",
        "find_rows",
        "TargetProbe",
        "WpsSyncOperationRepository",
        "MockAdapter",
        "claim",
        "adapter",
    }
    names: set[str] = set()
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            imported.add(str(node.module))
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    unexpected = sorted(names & forbidden)
    assert unexpected == [], unexpected
    assert imported.isdisjoint(
        {"src.adapters.wps.ports", "src.adapters.wps.mock_adapter", "src.adapters.wps.sync_log"}
    )
    service_symbols = {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module == "src.application.wps_sync_service"
        for alias in node.names
    }
    assert service_symbols == {"CandidateSpec", "RunPointer", "RunPointerSource", "SyncRequest"}


# --------------------------------------------------------------------------- #
# V12：公开面恰为 7 个名字，两个结果对象 frozen                                   #
# --------------------------------------------------------------------------- #

_PUBLIC_SURFACE = {
    "BindingRejectionReason",
    "PointerReadError",
    "BindingInputs",
    "BindingBlocked",
    "BindingRequest",
    "DatabaseRunPointer",
    "bind_write_request",
}


def test_v12_public_surface_is_exactly_seven_names() -> None:
    assert set(binding.__all__) == _PUBLIC_SURFACE
    assert len(binding.__all__) == 7
    _privates = ("_POINTER_READ_ERROR_TEXT", "_clip", "_validate_blocked", "_DETAIL_VALUE_LIMIT")
    for private in _privates:
        assert private not in binding.__all__
        assert hasattr(binding, private) is True


def test_v12_rejection_reason_domain_is_exactly_seven_values() -> None:
    assert {str(item) for item in BindingRejectionReason} == {
        "SUBJECT_UNAVAILABLE",
        "POINTER_NOT_SINGLE_CURRENT",
        "SOURCE_ROW_NOT_CURRENT",
        "SOURCE_POINTER_DISAGREE",
        "SOURCE_REJECTED",
        "CONTEXT_UNAVAILABLE",
        "CANDIDATE_COLUMN_UNREACHABLE",
    }
    assert len(BindingRejectionReason) == 7


def test_v12_result_objects_reject_attribute_assignment(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    with happy() as session, _window(instr):
        shipped = _call(session)
        blocked = _call(session, inputs=_inputs(file_id="", file_token=""))
    assert isinstance(shipped, BindingRequest)
    assert isinstance(blocked, BindingBlocked)
    with pytest.raises(dataclasses.FrozenInstanceError):
        shipped.pointer_run_id = "syn-other"
    with pytest.raises(dataclasses.FrozenInstanceError):
        blocked.reason = BindingRejectionReason.SOURCE_REJECTED


def test_v12_blocked_contract_validator_refuses_unknown_combinations() -> None:
    """``BindingBlocked`` 不接受半成品：``source_reason`` 取值域、``context_reasons`` 序、键序。"""
    with pytest.raises(AssertionError):
        BindingBlocked(BindingRejectionReason.SOURCE_REJECTED, "NOT_A_G1_REASON", (), ())
    with pytest.raises(AssertionError):
        BindingBlocked(
            BindingRejectionReason.CONTEXT_UNAVAILABLE,
            "",
            ("snapshot_empty", "subject_incomplete"),
            (("declared_judgment_run_id", RUN), ("policy_version", POLICY.version)),
        )
    with pytest.raises(AssertionError):
        BindingBlocked(
            BindingRejectionReason.SUBJECT_UNAVAILABLE,
            "",
            ("subject_incomplete",),
            (("declared_judgment_run_id", RUN), ("segment_names", "file_ref")),
        )


# --------------------------------------------------------------------------- #
# V13 / T1 行 2–7：输入形状 → 错误类型（断类型，不断文案）                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"values": [1, 2]}, TypeError),
        ({"values": {"k": 1}}, WpsPayloadInvalid),
        ({"values": {1: "v"}}, WpsPayloadInvalid),
        ({"candidate": None}, TypeError),
        ({"candidate": "x"}, TypeError),
        ({"policy": None}, TypeError),
        ({"platform": 12}, TypeError),
        ({"batch_id": ""}, ValueError),
        ({"judgment_run_id": 12}, ValueError),
        ({"record_key": None}, ValueError),
        ({"mapping_version": None}, WpsDigestFieldNone),
    ],
    ids=[
        "values_not_mapping",
        "value_not_str",
        "key_not_str",
        "candidate_none",
        "candidate_str",
        "policy_none",
        "platform_int",
        "batch_id_empty",
        "run_id_int",
        "record_key_none",
        "mapping_version_none",
    ],
)
def test_v13_input_shapes_reach_the_documented_error_before_any_sql(
    happy: sessionmaker[Session],
    instr: _Instrument,
    overrides: dict[str, Any],
    expected_error: type[Exception],
) -> None:
    with happy() as session, _window(instr), pytest.raises(expected_error):
        _call(session, inputs=_inputs(**overrides))
    assert instr.statements == []


def test_v13_candidate_none_raises_type_error_not_attribute_error(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """R4 第 2 条：``candidate=None`` 必须是显式 ``TypeError``，不许让 ``AttributeError`` 泄漏。"""
    with happy() as session, _window(instr), pytest.raises(TypeError) as excinfo:
        _call(session, inputs=_inputs(candidate=None))
    assert not isinstance(excinfo.value, AttributeError)
    assert instr.statements == []


# --------------------------------------------------------------------------- #
# R1：两个候选列名是严格 `str`（`None` 不再作为「合法类型」放行到 0b 之后）          #
# --------------------------------------------------------------------------- #


def _candidate_with(column: str, bad_value: object) -> CandidateSpec:
    """只把一个列名换成坏值，另一个保持合法 —— 让断言唯一归因到该列。"""
    if column == "batch_column":
        return CandidateSpec(bad_value, PACKAGE_COLUMN)  # type: ignore[arg-type]
    return CandidateSpec(BATCH_COLUMN, bad_value)  # type: ignore[arg-type]


def _candidate_pair(batch_value: object, package_value: object) -> CandidateSpec:
    """两列分别给定：用于「一列 `None` + 另一列空 `str`」这类同时违例的组合。"""
    return CandidateSpec(batch_value, package_value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("batch_column", None),
        ("package_column", None),
        ("batch_column", 7),
        ("package_column", 7),
        ("batch_column", True),
        ("package_column", True),
        ("batch_column", ["x"]),
        ("package_column", ("x",)),
    ],
    ids=[
        "batch_none",
        "package_none",
        "batch_int",
        "package_int",
        "batch_bool",
        "package_bool",
        "batch_list",
        "package_tuple",
    ],
)
def test_r1_non_str_candidate_column_is_type_error_before_any_sql(
    happy: sessionmaker[Session],
    instr: _Instrument,
    monkeypatch: pytest.MonkeyPatch,
    column: str,
    bad_value: object,
) -> None:
    """R1 缺陷锚：候选列名凡非 `str`（**含 `None`**）⇒ 步 0b 显式 `TypeError`，且零 SQL、
    指针调用 0、G1 调用 0。空 `str` 不属于本条（那是取值问题，仍由步 7 值拒绝）。"""
    g1 = _install_g1(monkeypatch, _facts())
    pointer = _FakePointer([_pointer_row()])
    with happy() as session, _window(instr), pytest.raises(TypeError) as excinfo:
        _call(
            session,
            inputs=_inputs(candidate=_candidate_with(column, bad_value)),
            pointer=pointer,
        )
    assert column in str(excinfo.value)
    assert instr.statements == []
    assert pointer.call_count == 0
    assert g1.calls == 0


@pytest.mark.parametrize("column", ["batch_column", "package_column"])
def test_r1_candidate_column_none_precedes_the_subject_rejection(
    happy: sessionmaker[Session], instr: _Instrument, column: str
) -> None:
    """同时给「列名 `None`」与「主体无效（`file_ref` 为空）」⇒ 首拒是 0b 的 `TypeError`，
    不是步 1 的 `SUBJECT_UNAVAILABLE`（候选形状检查优先，审核 v1 第三节）。"""
    with happy() as session, _window(instr), pytest.raises(TypeError):
        _call(
            session,
            inputs=_inputs(candidate=_candidate_with(column, None), file_id="", file_token=""),
        )
    assert instr.statements == []


@pytest.mark.parametrize("column", ["batch_column", "package_column"])
def test_r1_candidate_column_none_precedes_the_empty_sibling_value_rejection(
    happy: sessionmaker[Session], instr: _Instrument, column: str
) -> None:
    """形状先于取值：一列 `None`、另一列空 `str` ⇒ `TypeError`，不是步 7 的
    `CANDIDATE_COLUMN_UNREACHABLE`。"""
    other = "package_column" if column == "batch_column" else "batch_column"
    bad: dict[str, object] = {column: None, other: ""}
    with happy() as session, _window(instr), pytest.raises(TypeError) as excinfo:
        _call(
            session,
            inputs=_inputs(candidate=_candidate_pair(bad["batch_column"], bad["package_column"])),
        )
    assert column in str(excinfo.value)
    assert instr.statements == []


def test_r1_both_columns_none_reports_batch_column_first(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """0b 序 ④ 固定：两列同时非 `str` 时报的是 `batch_column`（先检它），不是 `package_column`。"""
    with happy() as session, _window(instr), pytest.raises(TypeError) as excinfo:
        _call(session, inputs=_inputs(candidate=CandidateSpec(None, None)))  # type: ignore[arg-type]
    message = str(excinfo.value)
    assert "batch_column" in message
    assert "package_column" not in message
    assert instr.statements == []


@pytest.mark.parametrize("column", ["batch_column", "package_column"])
def test_r1_empty_candidate_column_is_still_the_step_seven_value_rejection(
    happy: sessionmaker[Session], instr: _Instrument, column: str
) -> None:
    """修形状不许顺手动取值：空 `str` 仍在步 7 给 `CANDIDATE_COLUMN_UNREACHABLE`，
    `violation` 仍为 `empty`（R1 只把 `None` 从「合法类型」里拿出来）。"""
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(candidate=_candidate_with(column, "")))
    assert isinstance(result, BindingBlocked), result
    assert result.reason is BindingRejectionReason.CANDIDATE_COLUMN_UNREACHABLE
    assert dict(result.detail) == {"column_name": column, "violation": "empty"}
    assert len(instr.reads()) == 2
    assert instr.writes() == []


@pytest.mark.parametrize("form", ["new", "dirty", "deleted"])
def test_r1_dirty_session_still_rejected_before_the_column_shape_guard(
    happy: sessionmaker[Session], instr: _Instrument, form: str
) -> None:
    """次序不变：脏会话 + `batch_column=None` 的首拒仍是 0a 的 `RunSourceUsageError`，
    形状修复不得把 0b 提到 0a 之前。"""
    with happy() as session:
        _dirty(session, form)
        with _window(instr), pytest.raises(RunSourceUsageError):
            _call(session, inputs=_inputs(candidate=_candidate_with("batch_column", None)))
        assert instr.statements == []


def test_shape_order_0b_type_guard_runs_before_0c_encoder(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """同时违例时抛的是**更早**那一步的类型：0b（``TypeError``）先于 0c
    （``WpsPayloadInvalid``）。"""
    with happy() as session, _window(instr), pytest.raises(TypeError):
        _call(session, inputs=_inputs(candidate=None, values={"k": 1}))


def test_shape_order_0b_value_guard_runs_before_0c_encoder(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    with happy() as session, _window(instr), pytest.raises(ValueError):
        _call(session, inputs=_inputs(batch_id="", values={"k": 1}))


def test_shape_order_0b_runs_before_step_one_blocking(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """0b 类型错误先于步 1 业务拒绝：同时给 ``platform=12`` 与空 ``file_ref`` ⇒ ``TypeError``。"""
    with happy() as session, _window(instr), pytest.raises(TypeError):
        _call(session, inputs=_inputs(platform=12, file_id="", file_token=""))


def test_v13_cross_session_pointer_is_type_error(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    with happy() as session, happy() as other:
        with _window(instr), pytest.raises(TypeError):
            _call(session, pointer=DatabaseRunPointer(other))
        assert instr.statements == []


def test_v13_non_session_first_argument_is_type_error(
    factory: sessionmaker[Session],
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with pytest.raises(TypeError):
        bind_write_request("not-a-session", _inputs())  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# V14：``file_id`` / ``file_token`` 的唯一策略与反例                             #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("file_id", "file_token", "expected_shipped"),
    [("A", "B", "A"), ("", "B", "B"), (None, "B", "B")],
    ids=["both_given", "empty_id", "none_id"],
)
def test_v14_file_token_is_always_empty_and_id_carries_the_effective_ref(
    happy: sessionmaker[Session],
    instr: _Instrument,
    file_id: str | None,
    file_token: str | None,
    expected_shipped: str,
) -> None:
    """出厂恒 ``file_token == ""``；``file_id`` 携带 ``file_id or file_token`` 的结果
    （取值不变）。"""
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(file_id=file_id, file_token=file_token))
    assert isinstance(result, BindingRequest), result
    assert result.request.file_id == expected_shipped
    assert result.request.file_token == ""
    assert result.subject.file_ref == expected_shipped
    assert (result.request.file_id or result.request.file_token) == expected_shipped


# --------------------------------------------------------------------------- #
# detail 脱敏：长度与内容                                                        #
# --------------------------------------------------------------------------- #


def test_detail_values_are_clipped_and_never_leak_sql_or_snapshot(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """超长声明值截成 160 字符前缀 + 省略号（终值 163）；detail 不含 SQL 文本与快照原文。"""
    long_run = "R" * 300
    with happy() as session, _window(instr):
        result = _call(session, inputs=_inputs(judgment_run_id=long_run))
    assert isinstance(result, BindingBlocked)
    detail = dict(result.detail)
    assert detail["declared_judgment_run_id"] == "R" * 160 + "..."
    assert len(detail["declared_judgment_run_id"]) == 163
    assert all(len(value) <= 163 for value in detail.values())
    rendered = repr(result)
    assert "SELECT" not in rendered
    assert SNAPSHOT_CLEAN[:32] not in rendered


# --------------------------------------------------------------------------- #
# μ14 专项：``-O`` 下不变量仍然是显式 raise                                      #
# --------------------------------------------------------------------------- #


def test_mu14_same_source_invariant_raise_survives_python_o(
    happy: sessionmaker[Session], instr: _Instrument
) -> None:
    """显式 ``raise AssertionError`` 而非 ``assert``：``python -O`` 下仍必须生效（T1 行 24）。

    ``-O`` 是否真生效由哨兵证明：期望值经 ``M3_EXPECT_OPTIMIZE`` 传入，``sys.flags.optimize``
    与哨兵不符即失败 ⇒ 常规跑期望 0、``python -O`` 跑期望 1。绿 / 红两个正控都在 μ14 的执行
    记录里（变异后 ``-O`` 跑必须变红，否则说明 ``-O`` 没生效或本节点是空测试）。

    本节点**全部判定写成显式 ``raise``**，一条裸 ``assert`` 都不用：``-O`` 会剥掉 `assert`
    语句，裸 `assert` 在这里等于没有断言。``pytest.raises`` 是上下文管理器、不受 ``-O`` 影响。
    """
    expected_optimize = int(os.environ.get("M3_EXPECT_OPTIMIZE", "0"))
    if sys.flags.optimize != expected_optimize:
        raise AssertionError(
            f"optimize sentinel mismatch: sys.flags.optimize={sys.flags.optimize} "
            f"expected={expected_optimize}"
        )
    with happy() as session, _window(instr):
        shipped = _call(session)
    if not isinstance(shipped, BindingRequest):
        raise AssertionError(f"happy fixture must ship a request, got {shipped!r}")
    with pytest.raises(AssertionError):
        dataclasses.replace(shipped, pointer_run_id=OTHER_RUN)
    tampered_request = dataclasses.replace(
        shipped.request, values={**shipped.request.values, "追加键": "z"}
    )
    with pytest.raises(AssertionError):
        BindingRequest(
            request=tampered_request,
            subject=shipped.subject,
            facts=shipped.facts,
            pointer_run_id=shipped.pointer_run_id,
            pointer_input_digest=shipped.pointer_input_digest,
        )
