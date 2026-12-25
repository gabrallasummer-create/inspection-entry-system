"""G1 运行出处绑定（``src/application/wps_run_source.py``）的契约件。

覆盖方案 §5 真值表 S1–S13 + X1、§9 验收 A1–A13，另加审核 §7 点名的两条负控
（``Session.get`` 回退、``no_autoflush`` 保险丝）。命名规则：``test_s*`` 钉「库里怎么摆 →
返回什么」，``test_a*`` 钉结构性主张（语句条数、谓词形状、借用对象不变、公开面），
``test_nc_*`` 钉负控，``test_p*`` 钉零 SQL 前置。同一条主张只在最合适处断言一次。

环境纪律（全部由测试自建自关）：``tmp_path`` 下一次性 sqlite 文件 + ``create_all``；
合成数据由本文件的三个构造器固定 batch / run / record 三段；零真实数据库、零业务数据、
零网络（``--disable-socket`` 由 pytest 配置承担）。
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, ClassVar

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from src.application import wps_run_source
from src.application.wps_run_source import (
    RunSourceFacts,
    RunSourceReadError,
    RunSourceRejection,
    RunSourceRejectionReason,
    RunSourceUsageError,
    load_run_for_confirmation,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import JudgmentRecord, JudgmentRun

NOW = datetime(2026, 10, 16, 0, 0, 0)
BATCH = "syn-batch-1"
OTHER_BATCH = "syn-batch-2"
RUN = "syn-run-1"
OTHER_RUN = "syn-run-2"
RECORD = "syn-record-1"
SPEC_VERSION = "syn-spec-v1"
POLICY_VERSION = "syn-policy-v1"

#: 一份合法输入文本；摘要一律由它现算，绝不用字面量冒充。
SNAPSHOT = "SYNTHETIC-INPUT|syn-batch-1|syn-record-1"
#: 另一份**同样合法**的输入文本：S9 / A4 用它证明 R4 比的是主体声明，不是「有没有哈希」。
OTHER_SNAPSHOT = "SYNTHETIC-INPUT|syn-batch-1|syn-record-OTHER"
CONTEXT = '{"policy": "syn", "spec_items": []}'


def digest_of(text_value: str) -> str:
    return sha256(text_value.encode("utf-8")).hexdigest()


EXPECTED = digest_of(SNAPSHOT)
OTHER_EXPECTED = digest_of(OTHER_SNAPSHOT)


# --------------------------------------------------------------------------- #
# 夹具与行构造（一次性 sqlite 的形状照 tests/unit/test_judgment_replay_diff.py）     #
# --------------------------------------------------------------------------- #


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = create_engine(f"sqlite:///{tmp_path / 'g1-source.db'}")
    Base.metadata.create_all(eng)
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
    snapshot: str = SNAPSHOT,
    digest: str = EXPECTED,
    blocked_code: str | None = None,
    record_count: int = 1,
    is_current: bool = True,
) -> JudgmentRun:
    return JudgmentRun(
        id=run_id,
        batch_id=batch_id,
        spec_version=SPEC_VERSION,
        policy_version=POLICY_VERSION,
        input_digest=digest,
        input_snapshot=snapshot,
        context_snapshot=CONTEXT,
        status=status,
        blocked_code=blocked_code,
        blocked_detail=None if blocked_code is None else "synthetic block",
        record_count=record_count,
        is_current=is_current,
        started_at=NOW,
        finished_at=NOW,
    )


def _record_row(
    *,
    record_id: str = "syn-rec-row-1",
    batch_id: str = BATCH,
    run_id: str = RUN,
    record_key: str = RECORD,
    digest: str = EXPECTED,
) -> JudgmentRecord:
    return JudgmentRecord(
        id=record_id,
        batch_id=batch_id,
        record_key=record_key,
        run_id=run_id,
        spec_version=SPEC_VERSION,
        policy_version=POLICY_VERSION,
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
    """建库：装载与提交都发生在任何测量窗口**之外**（审核 §3：fixture 语句不计入窗口）。"""
    with factory() as session:
        session.add_all(list(rows))
        session.commit()


def _call(
    session: Session,
    *,
    batch_id: str = BATCH,
    judgment_run_id: str = RUN,
    record_key: str = RECORD,
    expected_input_digest: str = EXPECTED,
) -> RunSourceFacts | RunSourceRejection:
    return load_run_for_confirmation(
        session,
        batch_id=batch_id,
        judgment_run_id=judgment_run_id,
        record_key=record_key,
        expected_input_digest=expected_input_digest,
    )


def _reason(result: RunSourceFacts | RunSourceRejection) -> RunSourceRejectionReason:
    assert isinstance(result, RunSourceRejection), f"expected rejection, got {result!r}"
    return result.reason


def _detail(result: RunSourceFacts | RunSourceRejection) -> dict[str, str]:
    assert isinstance(result, RunSourceRejection)
    return dict(result.detail)


# --------------------------------------------------------------------------- #
# 插桩：完整 SQL 事件窗口 + 借用 Session 的七个事务性入口 spy                        #
# --------------------------------------------------------------------------- #

#: 只 spy **真实存在**的 Session 公开入口。``populate_existing`` 是执行选项、
#: ``InstanceState.refresh`` 不是 Session 入口，二者一律不 spy（审核 §2 的口径纠正）；
#: 「未改写借用对象」由 A11 / A13 的值不变与身份集合不变共同证明。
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
    """一次插桩、多处共用：既数语句条数，也保留语句全文给 A7 做谓词断言。

    窗口语义（审核 §3）：``_window`` 之内才是被测调用发起的 SQL；事件**全文保留**后
    再分类计数，因此第二条读取（``SELECT`` / ``WITH``）与任何一条 ``UPDATE`` 都躲不掉，
    同时方言自发的 ``BEGIN`` / ``PRAGMA`` 一类不会被误判成业务写入。
    """

    def __init__(self, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        self.statements: list[str] = []
        self.side_effects: list[str] = []
        self.active = False
        event.listen(engine, "before_cursor_execute", self._on_execute)
        for name in _SESSION_SIDE_EFFECTS:
            monkeypatch.setattr(Session, name, self._wrap(name, getattr(Session, name)))

    def _on_execute(
        self,
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if self.active:
            self.statements.append(statement)

    def _wrap(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(session: Session, *args: Any, **kwargs: Any) -> Any:
            if self.active:
                self.side_effects.append(name)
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
    instrument.active = True
    try:
        yield instrument
    finally:
        instrument.active = False


# --------------------------------------------------------------------------- #
# 前置：三条零 SQL（P1 身份 / P2 摘要格式 / P3 脏 Session）                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("batch_id", "judgment_run_id", "record_key"),
    [
        ("", RUN, RECORD),
        (None, RUN, RECORD),
        (BATCH, "", RECORD),
        (BATCH, None, RECORD),
        (BATCH, RUN, ""),
        (BATCH, RUN, None),
        (BATCH, RUN, 12),
    ],
)
def test_p1_identity_segments_must_be_non_empty_str(
    factory: sessionmaker[Session],
    instr: _Instrument,
    batch_id: Any,
    judgment_run_id: Any,
    record_key: Any,
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session, _window(instr):
        with pytest.raises(RunSourceUsageError):
            _call(
                session, batch_id=batch_id, judgment_run_id=judgment_run_id, record_key=record_key
            )
        assert instr.statements == []


@pytest.mark.parametrize(
    "expected",
    [
        None,
        "",
        EXPECTED.upper(),
        EXPECTED[:-1] + "Z",
        "g" * 64,
        EXPECTED[:63],
        EXPECTED + "0",
        12,
        EXPECTED[:64] + "\n",
    ],
)
def test_x1_p2_expected_digest_format_rejects_before_any_sql(
    factory: sessionmaker[Session],
    instr: _Instrument,
    expected: Any,
) -> None:
    """X1 / 审核必修点 1：格式非法的 ``expected_input_digest`` 一律零 SQL 地落在 P2。

    这条同时钉住 μ7 的反面：实现**不得**先把值拿来比对再判格式（那会走出一条 SELECT），
    也不得在缺失时用哨兵值代替。
    """
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session, _window(instr):
        with pytest.raises(RunSourceUsageError):
            _call(session, expected_input_digest=expected)
        assert instr.statements == []


def test_p1_error_message_does_not_echo_values(
    factory: sessionmaker[Session],
) -> None:
    """前置消息只写「哪一段 + 违例类别」：不回显身份、不回显摘要。"""
    leaky_key = "LEAK-CANARY-RECORD-KEY"
    # 非 str 的身份段：值里带金丝雀，消息只准出现段名。
    with factory() as session, pytest.raises(RunSourceUsageError) as p1:
        _call(session, record_key=[leaky_key])
    message_p1 = str(p1.value)
    assert "record_key" in message_p1
    assert leaky_key not in message_p1

    # 格式非法的摘要声明：整串都是金丝雀，消息只准说「期望什么形状」。
    leaky_digest = "leak-canary-" + "0" * 52
    with factory() as session, pytest.raises(RunSourceUsageError) as p2:
        _call(session, expected_input_digest=leaky_digest)
    message_p2 = str(p2.value)
    assert "expected_input_digest" in message_p2
    assert leaky_digest not in message_p2
    assert EXPECTED not in message_p2 + message_p1
    assert SNAPSHOT not in message_p2 + message_p1


# --------------------------------------------------------------------------- #
# S1–S10：库里怎么摆 → 返回什么                                                  #
# --------------------------------------------------------------------------- #


def test_s1_missing_run_row_rejects_without_falling_back_to_other_rows(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """S1：同批次里**有别的** run，也不能被当成答案 —— 只按主键取。"""
    _seed(factory, _batch_row(), _run_row(run_id=OTHER_RUN), _record_row(run_id=OTHER_RUN))
    with factory() as session, _window(instr):
        result = _call(session, judgment_run_id=RUN)
    assert _reason(result) is RunSourceRejectionReason.RUN_ROW_NOT_FOUND
    assert result.detail == (("judgment_run_id", RUN),)
    assert len(instr.reads()) == 1
    assert instr.writes() == []


def test_s2_run_row_belongs_to_another_batch(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    _seed(factory, _batch_row(OTHER_BATCH), _run_row(batch_id=OTHER_BATCH), _record_row())
    with factory() as session, _window(instr):
        result = _call(session, batch_id=BATCH)
    assert _reason(result) is RunSourceRejectionReason.RUN_BATCH_MISMATCH
    assert _detail(result) == {
        "judgment_run_id": RUN,
        "request_batch_id": BATCH,
        "row_batch_id": OTHER_BATCH,
    }
    assert len(instr.reads()) == 1


def test_s3_blocked_run_rejected_even_though_its_snapshot_is_self_consistent(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """S3：阻断路径确实写了快照（写侧取证事实），所以摘要绿不能替代 status 判定。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(status="blocked", blocked_code="SPEC_NOT_EFFECTIVE", record_count=0),
    )
    with factory() as session, _window(instr):
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RUN_STATUS_NOT_OK
    assert _detail(result) == {
        "judgment_run_id": RUN,
        "status": "blocked",
        "blocked_code": "SPEC_NOT_EFFECTIVE",
    }


@pytest.mark.parametrize("status", ["unknown-state", "OK", "", "running"])
def test_s3_any_status_other_than_lowercase_ok_is_rejected(
    factory: sessionmaker[Session],
    status: str,
) -> None:
    """S3 的「含任何未知 status 字面串」：连大写 ``OK`` 也不算通过。"""
    _seed(factory, _batch_row(), _run_row(status=status, blocked_code=None))
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RUN_STATUS_NOT_OK
    assert _detail(result)["status"] == status


def test_s4_ok_run_with_no_record_rows_is_a_membership_rejection(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """S4：空 run 不引入新码、也不在本单元判 ``RUN_EMPTY`` —— 归写回侧 P0。"""
    _seed(factory, _batch_row(), _run_row(record_count=0))
    with factory() as session, _window(instr):
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RECORD_NOT_IN_RUN
    assert len(instr.reads()) == 1


def test_s5_historical_non_current_run_reads_facts_but_grants_nothing(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """S5 / §3.3：``is_current=False`` 允许读出事实；读出事实 ≠ 重新获得写回授权。"""
    _seed(factory, _batch_row(), _run_row(is_current=False), _record_row())
    with factory() as session, _window(instr):
        result = _call(session)
    assert isinstance(result, RunSourceFacts)
    assert result.is_current is False
    assert result.record_in_run is True
    assert result.status == "ok"
    assert result.input_snapshot == SNAPSHOT
    assert result.input_digest == EXPECTED
    assert result.context_snapshot == CONTEXT
    assert result.spec_version == SPEC_VERSION
    assert result.policy_version == POLICY_VERSION
    assert result.record_count == 1
    assert result.blocked_code is None


def test_s6_empty_snapshot_with_empty_digest(factory: sessionmaker[Session]) -> None:
    """S6：迁移 ``96e4164b5838`` 补列产生的历史空行，出处侧先判。"""
    _seed(factory, _batch_row(), _run_row(snapshot="", digest=""), _record_row())
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.SNAPSHOT_EMPTY
    assert _detail(result) == {"judgment_run_id": RUN, "row_digest_nonempty": "false"}


def test_s7_empty_snapshot_with_non_empty_digest_still_reports_empty(
    factory: sessionmaker[Session],
) -> None:
    """S7（v2 反转项）：空快照 + 非空摘要 **仍**落 SNAPSHOT_EMPTY，不得用哈希不匹配掩盖。"""
    _seed(factory, _batch_row(), _run_row(snapshot="", digest=EXPECTED), _record_row())
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.SNAPSHOT_EMPTY
    assert _detail(result) == {"judgment_run_id": RUN, "row_digest_nonempty": "true"}
    assert result.reason is not RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH


def test_s8_row_internally_contradictory_snapshot_and_digest(
    factory: sessionmaker[Session],
) -> None:
    """S8：R3 是唯一能抓「改了快照没改摘要（或反之）」的检查。"""
    _seed(factory, _batch_row(), _run_row(digest="0" * 64), _record_row())
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH
    assert _detail(result) == {"judgment_run_id": RUN, "row_digest": "0" * 64}


def test_s9_self_consistent_row_that_is_not_the_declared_input(
    factory: sessionmaker[Session],
) -> None:
    """S9：行自洽，但主体点名的不是这一次输入 ⇒ R4，而不是「快照坏了」。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(snapshot=OTHER_SNAPSHOT, digest=OTHER_EXPECTED),
        _record_row(),
    )
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.SUBJECT_RUN_DIGEST_MISMATCH
    assert _detail(result) == {
        "judgment_run_id": RUN,
        "row_digest": OTHER_EXPECTED,
        "expected_digest": EXPECTED,
    }


def test_s10_record_key_belongs_to_a_different_run_of_the_same_batch(
    factory: sessionmaker[Session],
) -> None:
    """S10：只比 ``batch_id`` 会放过去 —— R5 必须三键并比。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(),
        _record_row(run_id=OTHER_RUN),
    )
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RECORD_NOT_IN_RUN
    assert _detail(result) == {
        "judgment_run_id": RUN,
        "record_key": RECORD,
        "request_batch_id": BATCH,
    }


# --------------------------------------------------------------------------- #
# A1 R1：两种「找不着」分开报，且拒绝路径零事务副作用                                  #
# --------------------------------------------------------------------------- #


def test_a1_rejections_never_touch_the_borrowed_session_transactions(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    _seed(
        factory,
        _batch_row(),
        _batch_row(OTHER_BATCH),
        _run_row(batch_id=OTHER_BATCH),
        _run_row(run_id=OTHER_RUN, status="blocked", blocked_code="syn-blocked"),
        _record_row(),
    )
    with factory() as session, _window(instr):
        missing = _call(session, judgment_run_id="syn-run-does-not-exist")
        cross_batch = _call(session)
        wrong_status = _call(session, judgment_run_id=OTHER_RUN)
    assert _reason(missing) is RunSourceRejectionReason.RUN_ROW_NOT_FOUND
    assert _reason(cross_batch) is RunSourceRejectionReason.RUN_BATCH_MISMATCH
    assert _reason(wrong_status) is RunSourceRejectionReason.RUN_STATUS_NOT_OK
    assert instr.side_effects == []
    assert instr.writes() == []


# --------------------------------------------------------------------------- #
# A2 R2：两列必来自同一次行观察                                                     #
# --------------------------------------------------------------------------- #


def test_a2_snapshot_and_digest_cannot_be_borrowed_from_a_sibling_row(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """故意错配两行：X = (快照X, 摘要Y)、Y = (快照Y, 摘要X)。

    任何「从 A 行取快照、从 B 行取摘要」的实现都会在这里读到自洽而放行；单条显式列
    SELECT 让这种搭桥结构上不可能，于是**两行都**报行内摘要不符。
    """
    _seed(
        factory,
        _batch_row(),
        _run_row(run_id="syn-run-X", snapshot=SNAPSHOT, digest=OTHER_EXPECTED),
        _run_row(run_id="syn-run-Y", snapshot=OTHER_SNAPSHOT, digest=EXPECTED),
        _record_row(run_id="syn-run-X"),
        _record_row(
            record_id="syn-rec-row-2",
            run_id="syn-run-Y",
            record_key="syn-record-OTHER",
            digest=OTHER_EXPECTED,
        ),
    )
    with factory() as session, _window(instr):
        result_x = _call(session, judgment_run_id="syn-run-X")
        result_y = _call(session, judgment_run_id="syn-run-Y", record_key="syn-record-OTHER")
        result_z = _call(session, judgment_run_id="syn-run-X", expected_input_digest=EXPECTED)
    assert _reason(result_x) is RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH
    assert _reason(result_y) is RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH
    # 各条只搬运**本行**摘要：X 行带的是摘要Y，Y 行带的是摘要X —— 没有互相借用。
    assert _detail(result_x)["row_digest"] == OTHER_EXPECTED
    assert _detail(result_y)["row_digest"] == EXPECTED
    assert _detail(result_z)["row_digest"] == OTHER_EXPECTED
    assert len(instr.reads()) == 3


# --------------------------------------------------------------------------- #
# A3 R3：两个方向单独改，都归同一码；两处都改到自洽则交给 R4                          #
# --------------------------------------------------------------------------- #


def test_a3_either_side_of_the_row_can_be_the_tampered_one(factory: sessionmaker[Session]) -> None:
    """只改快照、只改摘要：都是行内摘要不符（R3 抓得住的正是「行内两边不一致」）。"""
    _seed(factory, _batch_row(), _run_row(snapshot=OTHER_SNAPSHOT), _record_row())
    _seed(factory, _run_row(run_id="syn-run-digest-only", digest="f" * 64))
    with factory() as session:
        snapshot_side = _call(session)
        digest_side = _call(session, judgment_run_id="syn-run-digest-only")
    assert _reason(snapshot_side) is RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH
    assert _reason(digest_side) is RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH


def test_a3_both_sides_replaced_by_another_fully_consistent_input(
    factory: sessionmaker[Session],
) -> None:
    """两处一起改成**另一份合法输入**：R3 必然放过，此时必须由 R4 抓住（配套 μ1 / μ7）。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(snapshot=OTHER_SNAPSHOT, digest=OTHER_EXPECTED),
        _record_row(),
    )
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.SUBJECT_RUN_DIGEST_MISMATCH


# --------------------------------------------------------------------------- #
# A4 R4：唯一左值是主体声明                                                        #
# --------------------------------------------------------------------------- #


def test_a4_the_run_row_is_the_only_source_of_the_compared_digest(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """记录行自称的摘要**不能**当 R4 的左值。

    摆法：run 行自洽于 ``EXPECTED``；同 run 的记录行 ``input_digest`` 写成
    ``OTHER_EXPECTED``；主体声明传 ``OTHER_EXPECTED``。若实现改从记录行反推 expected
    （μ7 的一种），这里会当成通过 —— 正确实现必须落 S6。
    """
    _seed(
        factory,
        _batch_row(),
        _run_row(),
        _record_row(digest=OTHER_EXPECTED),
    )
    with factory() as session, _window(instr):
        result = _call(session, expected_input_digest=OTHER_EXPECTED)
    assert _reason(result) is RunSourceRejectionReason.SUBJECT_RUN_DIGEST_MISMATCH
    assert _detail(result)["row_digest"] == EXPECTED
    assert _detail(result)["expected_digest"] == OTHER_EXPECTED


def test_a4_valid_row_still_passes_when_expected_matches(factory: sessionmaker[Session]) -> None:
    """对照组：同一条记录行的 ``input_digest`` 与 run 行不同，也不影响通过。

    这一条把「G1 不比记录行内容」写成断言：成员判据只看三键，内容一致性归写侧约定。
    """
    _seed(factory, _batch_row(), _run_row(), _record_row(digest=OTHER_EXPECTED))
    with factory() as session:
        result = _call(session)
    assert isinstance(result, RunSourceFacts)
    assert result.input_digest == EXPECTED


def test_a4_malformed_expected_wins_over_every_library_fact(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """库里行内矛盾 + expected 格式非法 ⇒ 仍先落 P2，零 SQL（A4 与 μ7 的配对断言）。"""
    _seed(factory, _batch_row(), _run_row(digest="1" * 64), _record_row())
    with factory() as session, _window(instr), pytest.raises(RunSourceUsageError):
        _call(session, expected_input_digest=EXPECTED.upper())
    assert instr.statements == []


# --------------------------------------------------------------------------- #
# A5 R5：成员关系的两种miss开法                                                    #
# --------------------------------------------------------------------------- #


def test_a5_membership_is_compared_on_all_three_keys(factory: sessionmaker[Session]) -> None:
    """A5 之一：``record_key`` 属于同 batch 的**另一次** run。"""
    _seed(factory, _batch_row(), _run_row(), _record_row(run_id=OTHER_RUN))
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RECORD_NOT_IN_RUN
    assert _detail(result)["record_key"] == RECORD


def test_a5_same_key_and_run_id_under_a_different_batch(factory: sessionmaker[Session]) -> None:
    """A5 之二：批次、run、键三列里只有键对得上 ⇒ 同码、detail 不同（不同批次值入 detail）。"""
    _seed(
        factory,
        _batch_row(BATCH),
        _batch_row(OTHER_BATCH),
        _run_row(batch_id=OTHER_BATCH),
        _record_row(batch_id=BATCH, run_id="syn-run-nowhere"),
    )
    with factory() as session:
        result = _call(session, batch_id=OTHER_BATCH)
    assert _reason(result) is RunSourceRejectionReason.RECORD_NOT_IN_RUN
    assert _detail(result) == {
        "judgment_run_id": RUN,
        "record_key": RECORD,
        "request_batch_id": OTHER_BATCH,
    }


def test_a5_membership_survives_a_matching_batch_and_run_only(
    factory: sessionmaker[Session],
) -> None:
    """正向对照：三键齐备才放行，``record_key`` 前缀相同也不放。"""
    suffix_key = RECORD + "-SUFFIX"
    _seed(factory, _batch_row(), _run_row(), _record_row(record_key=suffix_key))
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RECORD_NOT_IN_RUN
    with factory() as session:
        assert isinstance(_call(session, record_key=suffix_key), RunSourceFacts)


# --------------------------------------------------------------------------- #
# A6 首拒顺序：四条**分开**写（不得并成一条测试）                                     #
# --------------------------------------------------------------------------- #


def test_a6_1_blocked_run_with_records_and_consistent_snapshot_still_rejects_on_status(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """专治「只看 record_count 或只看摘要」的实现：blocked 且行有成员、快照自洽、摘要匹配。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(
            status="blocked",
            blocked_code="DETECTION_DATE_MISSING",
            record_count=3,
        ),
        _record_row(),
        _record_row(record_id="syn-rec-row-2", record_key="syn-record-2"),
        _record_row(record_id="syn-rec-row-3", record_key="syn-record-3"),
    )
    with factory() as session, _window(instr):
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.RUN_STATUS_NOT_OK
    assert len(instr.reads()) == 1


def test_a6_2_the_same_data_under_status_ok_passes(factory: sessionmaker[Session]) -> None:
    """防第 1 条实现得过度拦截：同样的行、历史指针、status=ok ⇒ 必须通过。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(status="ok", record_count=3, is_current=False),
        _record_row(),
    )
    with factory() as session:
        result = _call(session)
    assert isinstance(result, RunSourceFacts)
    assert result.record_count == 3
    assert result.is_current is False


def test_a6_3_empty_snapshot_with_empty_digest(factory: sessionmaker[Session]) -> None:
    _seed(factory, _batch_row(), _run_row(snapshot="", digest=""), _record_row())
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.SNAPSHOT_EMPTY
    assert _detail(result)["row_digest_nonempty"] == "false"


def test_a6_4_empty_snapshot_with_non_empty_digest_keeps_the_empty_code(
    factory: sessionmaker[Session],
) -> None:
    _seed(factory, _batch_row(), _run_row(snapshot="", digest="2" * 64), _record_row())
    with factory() as session:
        result = _call(session)
    assert _reason(result) is RunSourceRejectionReason.SNAPSHOT_EMPTY
    assert _detail(result)["row_digest_nonempty"] == "true"


def test_a6_first_reject_reports_exactly_one_reason_not_a_set(
    factory: sessionmaker[Session],
) -> None:
    """blocked + 空快照 + 摘要不匹配同时成立 ⇒ 只报状态这一条，且不承诺多码。"""
    _seed(
        factory,
        _batch_row(),
        _run_row(status="blocked", blocked_code="X", snapshot="", digest="3" * 64),
    )
    with factory() as session:
        result = _call(session)
    assert isinstance(result, RunSourceRejection)
    assert result.reason is RunSourceRejectionReason.RUN_STATUS_NOT_OK
    assert {key for key, _ in result.detail}.isdisjoint(
        {"row_digest_nonempty", "row_digest", "expected_digest"}
    )


# --------------------------------------------------------------------------- #
# A7 + A12：语句形状（谓词分层）与单语句性                                            #
# --------------------------------------------------------------------------- #


def test_a7_statement_predicates_are_primary_key_and_three_membership_keys_only(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """A7：外层只按主键选行、子查询恰为三键；``is_current`` 允许在选择列表、不得参与选行。"""
    _seed(factory, _batch_row(), _run_row(is_current=False), _record_row())
    with factory() as session, _window(instr):
        result = _call(session)
    assert isinstance(result, RunSourceFacts)

    assert len(instr.reads()) == 1
    sql = instr.reads()[0]
    upper = sql.upper()
    # (iii) 全文无 ORDER BY / LIMIT —— 结构上无法「按 current / 最新 / 第一条」重选。
    assert "ORDER BY" not in upper
    assert "LIMIT" not in upper

    # (ii) 外层 WHERE 恰为主键等值，尾部一字不多。
    outer_where = sql[sql.index("WHERE judgment_run.id") :]
    assert outer_where.strip() == "WHERE judgment_run.id = ?"
    # (iv) is_current 出现在外层 WHERE **之前**（选择列表里），且外层谓词不含它。
    assert "judgment_run.is_current" in sql
    assert sql.index("judgment_run.is_current") < sql.index("WHERE judgment_run.id")
    assert "is_current" not in outer_where

    # (v) EXISTS 子查询恰为 (batch_id, run_id, record_key) 三列等值，用绑定参数。
    inner = re.search(
        r"EXISTS \(SELECT judgment_record\.record_key\s+FROM judgment_record\s+"
        r"WHERE (?P<where>.*?)\)\s+AS record_in_run",
        sql,
        re.DOTALL,
    )
    assert inner is not None, sql
    assert inner.group("where").strip() == (
        "judgment_record.batch_id = ? AND judgment_record.run_id = ? "
        "AND judgment_record.record_key = ?"
    )
    # (i) 一次调用恰一条语句；成员事实与快照/摘要同处这一条的选择列表。
    assert sql.count("judgment_run.input_snapshot") == 1
    assert sql.count("judgment_run.input_digest") == 1
    assert sql.count("FROM judgment_run") == 1


def test_a12_normal_path_emits_exactly_one_read_and_no_writes(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session, _window(instr):
        facts = _call(session)
    assert isinstance(facts, RunSourceFacts)
    assert len(instr.statements) == 1
    assert instr.reads() == instr.statements
    assert instr.writes() == []


def test_a12_rejection_paths_also_emit_one_read(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """S1–S10 每一条库侧拒绝都是「1 条读语句」，没有第二条补查。"""
    _seed(factory, _batch_row(), _run_row())
    probes: tuple[dict[str, Any], ...] = (
        {"judgment_run_id": "syn-run-absent"},
        {"batch_id": OTHER_BATCH},
        {"expected_input_digest": OTHER_EXPECTED},
        {"record_key": "syn-record-absent"},
    )
    for probe in probes:
        with factory() as session, _window(instr):
            result = _call(session, **probe)
        assert isinstance(result, RunSourceRejection)
        assert len(instr.statements) == 1, probe


# --------------------------------------------------------------------------- #
# A8 / S11：脏 Session 三类，各自零 SQL、原集合保留                                   #
# --------------------------------------------------------------------------- #


def test_s11_a8_pending_new_objects_reject_with_zero_sql(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    pending = _record_row(record_id="syn-pending-new")
    with factory() as session:
        session.add(pending)
        assert session.new
        with _window(instr), pytest.raises(RunSourceUsageError) as excinfo:
            _call(session)
        assert instr.statements == []
        assert list(session.new) == [pending]
    assert "not clean" in str(excinfo.value)


def test_s11_a8_dirty_objects_reject_with_zero_sql(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session:
        loaded = session.get(JudgmentRun, RUN)
        assert loaded is not None
        loaded.record_count = 99
        assert list(session.dirty) == [loaded]
        with _window(instr), pytest.raises(RunSourceUsageError):
            _call(session)
        assert instr.statements == []
        assert list(session.dirty) == [loaded]
        assert loaded.record_count == 99


def test_s11_a8_deleted_objects_reject_with_zero_sql(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row(record_id="syn-to-delete"))
    with factory() as session:
        doomed = session.get(JudgmentRecord, "syn-to-delete")
        assert doomed is not None
        session.delete(doomed)
        assert list(session.deleted) == [doomed]
        with _window(instr), pytest.raises(RunSourceUsageError):
            _call(session)
        assert instr.statements == []
        assert list(session.deleted) == [doomed]


# --------------------------------------------------------------------------- #
# A9 / S13：fail-closed                                                          #
# --------------------------------------------------------------------------- #


def test_s13_a9_underlying_failure_raises_and_does_not_clean_up_for_the_caller(
    factory: sessionmaker[Session],
    engine: Engine,
    instr: _Instrument,
) -> None:
    """表缺失 ⇒ ``RunSourceReadError``：不返回 facts、不返回 None、不替调用方 rollback/close。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE judgment_record"))

    with factory() as session, _window(instr), pytest.raises(RunSourceReadError) as excinfo:
        _call(session)
    assert str(excinfo.value) == "RUN_SOURCE_READ_FAILED"
    assert excinfo.value.__cause__ is None
    assert not isinstance(excinfo.value, SQLAlchemyError)
    assert instr.side_effects == []
    assert instr.writes() == []


def test_a9_exception_message_carries_no_sql_or_snapshot(
    factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE judgment_run"))
    with factory() as session, pytest.raises(RunSourceReadError) as excinfo:
        _call(session)
    rendered = str(excinfo.value)
    assert rendered == "RUN_SOURCE_READ_FAILED"
    assert SNAPSHOT not in rendered
    assert "SELECT" not in rendered
    assert BATCH not in rendered


# --------------------------------------------------------------------------- #
# A10：公开面与字段清单                                                            #
# --------------------------------------------------------------------------- #

#: ``src/application/wps_run_source.py`` 里**正常导入**的符号：审核 §1 明确它们不算
#: 业务新增 API，因此公开面断言先把这一层减掉，而不是把整个 ``dir()`` 当账。
_IMPORTED_NAMES = {
    "RUN_STATUS_OK",
    "JudgmentRecord",
    "JudgmentRun",
    "SQLAlchemyError",
    "Session",
    "dataclass",
    "enum",
    "re",
    "select",
    "sha256",
    # ``from __future__ import annotations`` 也会在模块面上留一个公共绑定。
    "annotations",
}


def test_a10_public_surface_is_exactly_six_names() -> None:
    """``__all__`` 划公开面；减去导入符号之后的模块公共面孔必须恰为 6 个业务名。"""
    expected = [
        "RunSourceRejectionReason",
        "RunSourceFacts",
        "RunSourceRejection",
        "RunSourceUsageError",
        "RunSourceReadError",
        "load_run_for_confirmation",
    ]
    assert wps_run_source.__all__ == expected
    module_public = {name for name in dir(wps_run_source) if not name.startswith("_")}
    assert module_public - _IMPORTED_NAMES == set(expected)


def test_a10_reason_enum_has_exactly_seven_literals_in_declared_order() -> None:
    literals = [
        "RUN_ROW_NOT_FOUND",
        "RUN_BATCH_MISMATCH",
        "RUN_STATUS_NOT_OK",
        "SNAPSHOT_EMPTY",
        "RUN_SNAPSHOT_DIGEST_MISMATCH",
        "SUBJECT_RUN_DIGEST_MISMATCH",
        "RECORD_NOT_IN_RUN",
    ]
    members = list(RunSourceRejectionReason)
    assert [member.name for member in members] == literals
    assert [member.value for member in members] == literals
    assert all(isinstance(member, str) for member in members)
    assert RunSourceRejectionReason("SNAPSHOT_EMPTY") is RunSourceRejectionReason.SNAPSHOT_EMPTY


def test_a10_fact_and_rejection_field_lists_are_pinned() -> None:
    assert [f.name for f in dataclasses.fields(RunSourceFacts)] == [
        "judgment_run_id",
        "batch_id",
        "spec_version",
        "policy_version",
        "input_digest",
        "input_snapshot",
        "context_snapshot",
        "status",
        "blocked_code",
        "record_count",
        "is_current",
        "record_in_run",
    ]
    assert [f.name for f in dataclasses.fields(RunSourceRejection)] == [
        "reason",
        "judgment_run_id",
        "detail",
    ]
    for cls in (RunSourceFacts, RunSourceRejection):
        assert cls.__dataclass_params__.frozen is True
        assert hasattr(cls, "__slots__")


def test_a10_results_are_immutable_values(factory: sessionmaker[Session]) -> None:
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session:
        facts = _call(session)
    assert isinstance(facts, RunSourceFacts)
    with pytest.raises(dataclasses.FrozenInstanceError):
        facts.input_snapshot = "TAMPERED"  # type: ignore[misc]
    assert facts.input_snapshot == SNAPSHOT
    # slots + frozen：新增属性同样被拒，结果对象不会长出第四个面孔。
    with pytest.raises(TypeError):
        facts.nope = 1  # type: ignore[attr-defined]
    assert not hasattr(facts, "nope")


def test_a10_detail_never_leaks_the_snapshot_or_context(factory: sessionmaker[Session]) -> None:
    """detail 白名单：任何一条拒绝的 detail 里都不出现快照原文、context、SQL 文本。"""
    _seed(factory, _batch_row(), _run_row(digest="4" * 64), _record_row())
    with factory() as session:
        result = _call(session)
    assert isinstance(result, RunSourceRejection)
    blob = repr(result.detail)
    assert SNAPSHOT not in blob
    assert CONTEXT not in blob
    assert "SELECT" not in blob
    assert all(len(value) <= 163 for value in dict(result.detail).values())


# --------------------------------------------------------------------------- #
# A11 / S12：clean-but-stale —— 借用的旧对象一字未动，返回值取自库                    #
# --------------------------------------------------------------------------- #


def test_s12_a11_a_clean_but_stale_session_still_returns_library_values(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """本仓四处 ``expire_on_commit=False`` 下的常态：借来的 Session 干净、但身份缓存里留着旧对象。

    摆法：Session-1 先把目标 run 行读成**实体**并提交（不关闭，旧实体留在它的身份缓存里）；
    Session-2 再提交一次更正（``record_count`` 与 ``context_snapshot`` 都改）。G1 用列查询
    观察库的新值，而那个陈旧实体保持原样 —— 这就是「不 ``expire_all`` / 不 ``refresh`` /
    不 ``populate_existing``」的反向证明，也正是「值取自库、不取自实体缓存」的正向证明。
    """
    _seed(factory, _batch_row(), _run_row(record_count=1), _record_row())

    session_one = factory()
    try:
        stale = session_one.get(JudgmentRun, RUN)
        assert stale is not None
        session_one.commit()
        assert stale.record_count == 1
        assert any(value is stale for value in session_one.identity_map.values())

        with factory() as session_two:
            target = session_two.get(JudgmentRun, RUN)
            assert target is not None
            target.record_count = 7
            target.context_snapshot = '{"policy": "syn", "spec_items": ["UPDATED"]}'
            session_two.commit()
        assert stale.record_count == 1

        stale_dict_before = dict(stale.__dict__)
        with _window(instr):
            result = _call(session_one)
        assert isinstance(result, RunSourceFacts)
        assert result.record_count == 7
        assert result.context_snapshot.endswith('"UPDATED"]}')
        assert stale.__dict__ == stale_dict_before
        assert stale.record_count == 1
        assert any(value is stale for value in session_one.identity_map.values())
        assert not session_one.new and not session_one.dirty and not session_one.deleted
        assert len(instr.reads()) == 1
    finally:
        session_one.close()


def test_a13_borrowed_session_state_is_untouched(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """A13：三个公开集合、身份缓存的键与元素 ``id()``、以及七个入口的调用记录，全部不变。"""
    _seed(factory, _batch_row(), _run_row(), _record_row())
    with factory() as session:
        loaded = session.get(JudgmentRun, RUN)
        assert loaded is not None
        session.commit()

        new_before = {id(item) for item in session.new}
        dirty_before = {id(item) for item in session.dirty}
        deleted_before = {id(item) for item in session.deleted}
        map_keys_before = set(session.identity_map.keys())
        map_ids_before = {id(item) for item in session.identity_map.values()}
        loaded_state_before = dict(loaded.__dict__)

        with _window(instr):
            result = _call(session)

        assert isinstance(result, RunSourceFacts)
        assert instr.side_effects == []
        assert {id(item) for item in session.new} == new_before
        assert {id(item) for item in session.dirty} == dirty_before
        assert {id(item) for item in session.deleted} == deleted_before
        assert set(session.identity_map.keys()) == map_keys_before
        assert {id(item) for item in session.identity_map.values()} == map_ids_before
        assert loaded.__dict__ == loaded_state_before


# --------------------------------------------------------------------------- #
# 负控（审核 §7 点名）：两条探针各自能检出对应的回退实现                                #
# --------------------------------------------------------------------------- #


class _BeltProbe(Session):
    """只在 ``execute`` 的当下抄录公共属性 ``autoflush``，其余行为一字不动地转发。

    这条负控要的正是「去掉 ``no_autoflush`` 之后有没有可观察的差别」：洁净 Session 下
    P3 照常放行，于是抄到的值就是 G1 发语句时**是否处在** ``no_autoflush`` 上下文里。
    """

    seen: ClassVar[list[bool]]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen = []

    def execute(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self.seen.append(self.autoflush)
        return super().execute(*args, **kwargs)


def test_nc_autoflush_belt_is_observable_at_the_statement(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """``no_autoflush`` 是**可观测**的：语句发出时 ``session.autoflush`` 为 ``False``。

    去掉那行 ``with`` 之后本用例必须转红 —— 这是审核 §7 要求的负控之一。
    """
    _seed(factory, _batch_row(), _run_row(), _record_row())
    session = _BeltProbe(bind=engine, expire_on_commit=False)
    try:
        assert session.autoflush is True
        result = _call(session)
    finally:
        session.close()
    assert isinstance(result, RunSourceFacts)
    assert session.seen == [False]


def test_nc_entity_load_would_be_caught_by_the_stale_and_count_probes(
    factory: sessionmaker[Session],
    instr: _Instrument,
) -> None:
    """另一条负控：若实现退回 ``session.get(JudgmentRun, …)`` + 独立成员查询。

    这里把「实体加载路径拿不到库的新值」直接演一遍：Session-1 拿着旧实体，``get`` 命中
    身份缓存 ⇒ 读回的是**库里已被改掉**的那个旧值；而 A11/A12 的两条断言（库值 + 恰
    一条读语句）各自都能把这种回退抓出来。本用例是**对照说明**，不测 G1。
    """
    _seed(factory, _batch_row(), _run_row(record_count=1), _record_row())
    session_one = factory()
    try:
        stale = session_one.get(JudgmentRun, RUN)
        assert stale is not None
        session_one.commit()

        with factory() as session_two:
            target = session_two.get(JudgmentRun, RUN)
            assert target is not None
            target.record_count = 7
            session_two.commit()

        # 身份缓存命中：`get` 不重新问库，因此拿到的是旧实体（零 SQL，不是「必然再查」）。
        with _window(instr):
            again = session_one.get(JudgmentRun, RUN)
        assert again is not None
        assert again is stale
        assert again.record_count == 1
        assert instr.statements == []
    finally:
        session_one.close()
    # 于是「按实体取数 + 再补一条成员查询」的两语句实现会让 A12 的 reads()==1 转红，
    # 而「按实体取数、值取自缓存」的实现会让 A11 的 record_count==7 转红。
    with factory() as fresh, _window(instr):
        facts = _call(fresh)
    assert isinstance(facts, RunSourceFacts)
    assert facts.record_count == 7
    assert len(instr.reads()) == 1
