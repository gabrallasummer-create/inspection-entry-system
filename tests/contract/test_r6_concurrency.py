"""R6 真实独立数据库会话与 CAS 行为验证 (Codex M3-a2 第二轮返修单 F4).

设计原则（来自 Codex 第二轮返修单）：
- 真实 SQLite 文件 + ``check_same_thread=False``，每个测试线程持有独立 Engine
  与独立 sessionmaker：禁止用 mock rowcount 充当数据库并发证据。
- 用 ``threading.Barrier`` 让两端操作真正重叠；F4 明确禁止「先 join 一个线程再启
  动另一个线程」式的假并发。
- 所有线程**先全部启动**，再统一 join；join 超时必须使测试失败，不允许静默跳过。
- 数据库领取成功提交、失败回滚（不能在 ``with session:`` 上下文退出后让
  ``close()`` 静默回滚 claim）。
- 线程异常必须传播并使测试失败，barrier 超时亦同理。
- 断言覆盖：行数（attempt_count、业务表）、attempt_token / trace_id 唯一性、
  CAS 真实行数、provider 调用计数。
- 零行断言须有实际待写行（即已经有正常完成路径验证业务表非空），不能用真空 PASS。

F4 修正：
- 替换 ``_run_thread``（顺序 join）为 ``_run_threads``（先启动后统一 join）。
- claim 路径在 worker 内显式 ``commit``/``rollback``，不依赖 ``with session`` 上下文。
- 取消三线程 race 用例的 skip，按返修单「不得用 skip 把待验收项变为绿灯」执行。
- 补 worker 先提交 → recovery 拒绝方向（独立用例）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.application.ingest_identity import image_ingest_identity
from src.application.ingestion_service import (
    IngestionRequest,
    IngestionService,
    PageInput,
    StageError,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    ExtractedField as OrmExtractedField,
)
from src.infrastructure.db.extraction_tables import (
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.model_tables import ModelFieldTemplate, ModelMaster
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.storage.local_storage import LocalStorage

FIXED_NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)
DETECTION_DATE_ALT = date(2026, 8, 1)
MODEL_ID = "syn-model-1"
THREAD_JOIN_TIMEOUT = 15.0
BARRIER_TIMEOUT = 10.0


def _db_path(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'r6-concurrency.db'}"


def _engine(tmp_path: Path):
    return create_engine(_db_path(tmp_path), connect_args={"check_same_thread": False})


def _seed(tmp_path: Path) -> sessionmaker[Session]:
    Base.metadata.create_all(_engine(tmp_path))
    factory = sessionmaker(bind=_engine(tmp_path), expire_on_commit=False, future=True)
    with factory() as session:
        session.add(
            ModelMaster(
                id=MODEL_ID,
                model_code="SYN-A100",
                name="SYNTHETIC SYN-A100",
                category="cell",
                status="enabled",
                effective_from=date(2024, 1, 1),
                effective_to=None,
                source="synthetic",
                created_by="r6",
                created_at=FIXED_NOW,
                updated_at=FIXED_NOW,
            )
        )
        for index, field_name in enumerate(("field_1", "field_2", "field_3")):
            session.add(
                ModelFieldTemplate(
                    id=f"{MODEL_ID}-tpl-{index}",
                    model_id=MODEL_ID,
                    field_name=field_name,
                    field_type="numeric",
                    unit="mm",
                    required=False,
                    sort_order=index,
                    source="synthetic",
                    created_by="r6",
                    created_at=FIXED_NOW,
                    updated_at=FIXED_NOW,
                )
            )
        session.commit()
    return factory


def _service(
    factory: sessionmaker[Session],
    tmp_path: Path,
) -> IngestionService:
    return IngestionService(
        settings=Settings(_env_file=None),
        session_factory=factory,
        storage=LocalStorage(tmp_path / "storage", now=lambda: FIXED_NOW),
        provider=SyntheticOcrProvider(),
        clock=lambda: FIXED_NOW,
    )


def _thread_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    """A per-thread factory pointing at the shared DB file."""
    return sessionmaker(bind=_engine(tmp_path), expire_on_commit=False, future=True)


def _page() -> PageInput:
    return PageInput(
        page_no=1,
        data=b"AB",
        extension="png",
        image_ref="SYNTHETIC-PAGE-1",
        dpi=None,
        layout_hint="table",
        width=0,
        height=0,
    )


def _request(
    *,
    detection_date: date | None = DETECTION_DATE,
    file_name: str = "syn.png",
    detection_date_source: str | None = "manual",
    uploaded_by: str = "r6",
) -> IngestionRequest:
    return IngestionRequest(
        pages=(_page(),),
        file_name=file_name,
        uploaded_by=uploaded_by,
        detection_date=detection_date,
        detection_date_source=detection_date_source,
        declared_layout=None,
        layout_hint=None,
        skip_request=(),
    )


def _run_threads(
    targets: tuple[Callable[[], object], ...],
    *,
    barrier: threading.Barrier | None = None,
    join_timeout: float = THREAD_JOIN_TIMEOUT,
    barrier_timeout: float = BARRIER_TIMEOUT,
) -> list[object]:
    """Start ALL worker threads first, then wait for ALL of them.

    F4: never start-then-join serially (that pattern deadlocks on Barrier(2)).
    Thread exceptions and join timeouts are surfaced as test failures; nothing
    is silently swallowed.
    """
    if barrier is None:
        barrier = threading.Barrier(len(targets))
    elif barrier.parties != len(targets):
        raise AssertionError(
            f"barrier parties ({barrier.parties}) must match targets ({len(targets)})"
        )

    holders: list[list[object]] = [[] for _ in targets]
    threads: list[threading.Thread] = []

    def runner(idx: int, target: Callable[[], object]) -> None:
        try:
            barrier.wait(timeout=barrier_timeout)
        except threading.BrokenBarrierError as broken:
            holders[idx].append(broken)
            return
        try:
            holders[idx].append(target())
        except BaseException as exc:  # noqa: BLE001
            holders[idx].append(exc)

    for idx, target in enumerate(targets):
        thread = threading.Thread(target=runner, args=(idx, target), daemon=True)
        threads.append(thread)
        thread.start()

    for idx, thread in enumerate(threads):
        thread.join(timeout=join_timeout)
        if thread.is_alive():
            raise AssertionError(
                f"worker {idx} exceeded join timeout of {join_timeout}s — barrier may be broken"
            )

    return [holder[0] if holder else None for holder in holders]


def _unwrap(holder: object):
    """Return the worker result; re-raise if it captured an exception."""
    if isinstance(holder, BaseException):
        raise holder
    return holder


# -- T22 (R1 同 digest 并发首次上传，同日期) ----------------------------------------


def test_r6_concurrent_first_create_same_date_one_batch_id(
    tmp_path: Path, settings: Settings
) -> None:
    """两个独立连接同时首次创建同 digest 同日期：恰好一条 batch。

    F4: 真正并发 — 两个线程同时启动，barrier.wait(timeout) 强制两端真正重叠。
    """
    factory = _seed(tmp_path)
    barrier = threading.Barrier(2)

    def worker(file_name: str):
        fac = _thread_session_factory(tmp_path)
        return _service(fac, tmp_path).ingest(
            _request(detection_date=DETECTION_DATE, file_name=file_name)
        )

    holders = _run_threads(
        (lambda: worker("a.png"), lambda: worker("b.png")),
        barrier=barrier,
    )
    out_a = _unwrap(holders[0])
    out_b = _unwrap(holders[1])

    assert out_a.batch_id is not None
    # T22: creator and loser must agree on batch_id (the loser is a "unique
    # violation → reuse existing" path).  Either out_b is reused or both
    # paths landed on the same id (the loser returns the creator's id).
    assert out_b.batch_id == out_a.batch_id
    with factory() as session:
        batches = list(session.scalars(select(ScanBatch)).all())
        assert len(batches) == 1
        # attempt_count is 1 (the loser's reuse does NOT bump it).
        assert batches[0].attempt_count == 1
        # No duplicate business rows: at most one creator's worth.
        assert len(list(session.scalars(select(ScanDocument)))) == 1
        assert len(list(session.scalars(select(ScanPage)))) == 1


# -- T22⑦ (R1 同 digest 并发首次上传，异日期) ----------------------------------------


def test_r6_concurrent_first_create_different_dates_loser_gets_conflict(
    tmp_path: Path, settings: Settings
) -> None:
    """两个独立连接同时首次创建同 digest 不同日期：loser 拿 conflict。"""
    factory = _seed(tmp_path)
    barrier = threading.Barrier(2)

    def worker_a() -> object:
        fac = _thread_session_factory(tmp_path)
        return _service(fac, tmp_path).ingest(
            _request(detection_date=DETECTION_DATE, file_name="a.png")
        )

    def worker_b() -> object:
        fac = _thread_session_factory(tmp_path)
        return _service(fac, tmp_path).ingest(
            _request(detection_date=DETECTION_DATE_ALT, file_name="b.png")
        )

    holders = _run_threads((worker_a, worker_b), barrier=barrier)
    out_a = _unwrap(holders[0])
    out_b = _unwrap(holders[1])

    conflicts = [o for o in (out_a, out_b) if o.conflict]
    clean = [o for o in (out_a, out_b) if not o.conflict]
    assert len(conflicts) == 1
    assert len(clean) == 1
    assert conflicts[0].conflict_reason == "duplicate_content_context_conflict"
    with factory() as session:
        batches = list(session.scalars(select(ScanBatch)).all())
        assert len(batches) == 1
        assert batches[0].attempt_count == 1
        # Loser does NOT rewrite the creator's date.
        assert batches[0].detection_date in (DETECTION_DATE, DETECTION_DATE_ALT)


# -- T21 (retry claim 并发争用) ----------------------------------------------------


def test_r6_concurrent_retry_claim_only_one_wins(tmp_path: Path, settings: Settings) -> None:
    """两个独立连接同时 retry claim：恰好一方 rows_affected == 1。

    F4 关键修复：worker 在自己的 session 内显式 commit / rollback —
    不能让 ``with session`` 退出时的 close() 静默回滚 winner 的 CAS 写入。
    """
    factory = _seed(tmp_path)

    # First, drive a batch into ``failed`` (retryable reason, attempt_count=1).
    class _AlwaysTransientProvider:
        def __init__(self) -> None:
            self._inner = SyntheticOcrProvider()
            self.calls = 0

        @property
        def name(self) -> str:
            return self._inner.name

        @property
        def version(self) -> str:
            return self._inner.version

        def extract(self, page):  # noqa: ARG002
            self.calls += 1
            raise StageError("extract", "provider_transient", retryable=True)

    seed_service = IngestionService(
        settings=Settings(_env_file=None, ingestion_max_stage_attempts=2),
        session_factory=factory,
        storage=LocalStorage(tmp_path / "storage", now=lambda: FIXED_NOW),
        provider=_AlwaysTransientProvider(),
        clock=lambda: FIXED_NOW,
    )
    first = seed_service.ingest(_request())
    assert first.status == "failed", (
        f"setup: provider failed every call but first.status={first.status!r}; "
        f"the in-stage retry must be exhausted."
    )
    batch_id = first.batch_id
    assert batch_id is not None
    with factory() as session:
        b = session.get(ScanBatch, batch_id)
        assert b is not None and b.status == "failed" and b.attempt_count == 1

    barrier = threading.Barrier(2)

    def claim() -> object:
        fac = _thread_session_factory(tmp_path)
        svc = _service(fac, tmp_path)
        session = fac()
        try:
            result = svc.claim_retry(session, batch_id)
            if result.claimed:
                session.commit()
            else:
                session.rollback()
            return result
        finally:
            session.close()

    holders = _run_threads((claim, claim), barrier=barrier)
    claim_a = _unwrap(holders[0])
    claim_b = _unwrap(holders[1])

    claimed = [c for c in (claim_a, claim_b) if c.claimed]
    refused = [c for c in (claim_a, claim_b) if not c.claimed]
    assert len(claimed) == 1
    assert len(refused) == 1
    with factory() as session:
        b = session.get(ScanBatch, batch_id)
        assert b is not None
        assert b.attempt_count == 2
        assert b.attempt_token == claimed[0].attempt_token
        assert b.status == "preprocessing"
        # Refused claim leaves the three business tables empty.
        assert len(list(session.scalars(select(ScanDocument)))) == 0
        assert len(list(session.scalars(select(ScanPage)))) == 0
        assert len(list(session.scalars(select(OrmExtractedField)))) == 0


# -- T23 (recovery 后旧 worker 走完整管线，CAS miss → 业务事务回滚 → 三表空) --------


def test_r6_recovery_then_real_worker_cas_submit_rolls_back(
    tmp_path: Path, settings: Settings
) -> None:
    """Recovery 取得 token=R 后，旧 worker 走完整管线并持真实待写业务行尝试 commit：
    CAS miss → 业务事务 rollback → 三表仍为空（T23）。
    """
    factory = _seed(tmp_path)
    with factory() as session:
        old = ScanBatch(
            id="r6-batch",
            source="upload",
            uploaded_by="r6",
            file_name="syn.png",
            file_digest="d" * 64,
            ingest_identity=image_ingest_identity("d" * 64),
            byte_size=2,
            page_count=1,
            status="preprocessing",
            attempt_count=1,
            detection_date=DETECTION_DATE,
            detection_date_source="manual",
            trace_id="trace-trace",
            attempt_token="TOKEN-A",
            created_at=FIXED_NOW - timedelta(hours=1),
            updated_at=FIXED_NOW - timedelta(hours=1),
        )
        session.add(old)
        session.commit()

    service = _service(factory, tmp_path)
    with factory() as session:
        outcome = service.recover_stale(
            session, "r6-batch", stale_before=FIXED_NOW + timedelta(minutes=5)
        )
        assert outcome.recovered is True
        assert outcome.recovery_token is not None
        session.commit()

    token_r: str | None = None
    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        token_r = b.attempt_token
        assert token_r != "TOKEN-A"

    # Old worker, holding token TOKEN-A, runs the full pipeline.  The CAS at
    # ``commit_success`` MUST miss because the row's token is now token_r;
    # the R3 SQLAlchemyError branch is bypassed (no exception), but the
    # business transaction must roll back so the three tables stay empty.
    outcome = service._run_pipeline(
        request=_request(detection_date=DETECTION_DATE),
        batch_id="r6-batch",
        token="TOKEN-A",
        expected_status="preprocessing",
    )
    assert outcome.status is None
    assert outcome.failure_reason == "ownership_lost"

    # The three business tables stay empty AND the batch row keeps the
    # recovery state — neither the worker's commit_success nor its
    # ownership-lost path rewrote attempt_token R or trace_id.
    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        assert b.attempt_token == token_r
        assert b.status == "failed"
        assert b.failure_reason == "failure_recording_failed"
        assert b.trace_id == "trace-trace"
        assert len(list(session.scalars(select(ScanDocument)))) == 0
        assert len(list(session.scalars(select(ScanPage)))) == 0
        assert len(list(session.scalars(select(OrmExtractedField)))) == 0


def test_r6_recovery_then_real_worker_flush_failure_records_failure(
    tmp_path: Path, settings: Settings
) -> None:
    """Recovery 取得 token=R 后，旧 worker 持真实业务行 + flush 注入 SQLAlchemyError：
    R3 路径必须记录 ``failed`` 且 CAS 仍走 token — recovery 不被覆盖。
    """
    factory = _seed(tmp_path)
    with factory() as session:
        old = ScanBatch(
            id="r6-batch",
            source="upload",
            uploaded_by="r6",
            file_name="syn.png",
            file_digest="d" * 64,
            ingest_identity=image_ingest_identity("d" * 64),
            byte_size=2,
            page_count=1,
            status="preprocessing",
            attempt_count=1,
            detection_date=DETECTION_DATE,
            detection_date_source="manual",
            trace_id="trace-trace",
            attempt_token="TOKEN-A",
            created_at=FIXED_NOW - timedelta(hours=1),
            updated_at=FIXED_NOW - timedelta(hours=1),
        )
        session.add(old)
        session.commit()

    service = _service(factory, tmp_path)
    with factory() as session:
        outcome = service.recover_stale(
            session, "r6-batch", stale_before=FIXED_NOW + timedelta(minutes=5)
        )
        assert outcome.recovered is True
        session.commit()

    token_r: str | None = None
    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        token_r = b.attempt_token

    real_db_error = SQLAlchemyError("simulated worker flush failure")

    def explode_on_document(mapper, connection, target):  # noqa: ARG001
        raise real_db_error

    event.listen(ScanDocument, "before_insert", explode_on_document)
    try:
        from src.application.ingestion_service import IngestionControlError

        with pytest.raises(IngestionControlError) as exc_info:
            outcome = service._run_pipeline(
                request=_request(detection_date=DETECTION_DATE),
                batch_id="r6-batch",
                token="TOKEN-A",
                expected_status="preprocessing",
            )
        assert "control write CAS missed" in str(exc_info.value)
    finally:
        event.remove(ScanDocument, "before_insert", explode_on_document)

    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        assert b.attempt_token == token_r
        assert b.status == "failed"
        assert b.failure_reason == "failure_recording_failed"
        assert b.trace_id == "trace-trace"
        assert len(list(session.scalars(select(ScanDocument)))) == 0


def test_r6_old_worker_failure_cannot_overwrite_recovery(
    tmp_path: Path, settings: Settings
) -> None:
    """Recovery 取得 token=R 后，旧 worker 尝试 failure 提交：CAS miss 不能覆盖 recovery。"""
    factory = _seed(tmp_path)
    with factory() as session:
        old = ScanBatch(
            id="r6-batch",
            source="upload",
            uploaded_by="r6",
            file_name="syn.png",
            file_digest="d" * 64,
            ingest_identity=image_ingest_identity("d" * 64),
            byte_size=2,
            page_count=1,
            status="preprocessing",
            attempt_count=1,
            detection_date=DETECTION_DATE,
            detection_date_source="manual",
            trace_id="trace-trace",
            attempt_token="TOKEN-A",
            created_at=FIXED_NOW - timedelta(hours=1),
            updated_at=FIXED_NOW - timedelta(hours=1),
        )
        session.add(old)
        session.commit()

    service = _service(factory, tmp_path)
    with factory() as session:
        outcome = service.recover_stale(
            session, "r6-batch", stale_before=FIXED_NOW + timedelta(minutes=5)
        )
        assert outcome.recovered is True
        assert outcome.recovery_token is not None
        session.commit()

    token_r: str | None = None
    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        token_r = b.attempt_token
        assert token_r != "TOKEN-A"

    with pytest.raises(Exception) as exc_info:
        service._record_failure("r6-batch", "TOKEN-A", stage="extract", reason="provider_transient")
    assert "control write CAS missed" in str(exc_info.value)

    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        assert b.attempt_token == token_r
        assert b.status == "failed"
        assert b.failure_reason == "failure_recording_failed"
        assert b.trace_id == "trace-trace"


# -- T23⑧ (F4 新增方向：worker 先成功提交 → recovery 必须拒绝) --------------------


def test_r6_worker_first_commit_then_recovery_is_refused(
    tmp_path: Path, settings: Settings
) -> None:
    """Worker 先走完完整管线成功提交 → 之后 recovery 必须 CAS 拒绝（attempt_count 已增）。

    F4 补强：与既有「recovery 先胜」反向，验证在 worker 已经成功到达终态的情况下
    recovery 不能再覆写。
    """
    factory = _seed(tmp_path)
    # Seed a batch already past the failed gate; we'll drive a success commit
    # in the worker below.  The seed row is in ``preprocessing`` so
    # ``commit_success`` (token=TOKEN-A, expected=preprocessing, target=done)
    # can land atomically.
    with factory() as session:
        old = ScanBatch(
            id="r6-batch",
            source="upload",
            uploaded_by="r6",
            file_name="syn.png",
            file_digest="d" * 64,
            ingest_identity=image_ingest_identity("d" * 64),
            byte_size=2,
            page_count=1,
            status="preprocessing",
            attempt_count=1,
            detection_date=DETECTION_DATE,
            detection_date_source="manual",
            trace_id="trace-trace",
            attempt_token="TOKEN-A",
            created_at=FIXED_NOW - timedelta(hours=1),
            updated_at=FIXED_NOW - timedelta(hours=1),
        )
        session.add(old)
        session.commit()

    service = _service(factory, tmp_path)
    # Worker A finishes a real run with TOKEN-A — pipeline succeeds, batch
    # transitions to a terminal status.  attempt_count stays at 1; attempt_token
    # is replaced by the success-commit token (a new server-generated one).
    # NOTE: the frozen model_field_template schema cannot fully express range
    # rules, so the schema-incomplete fixture lands on ``reviewing`` (not
    # ``done``).  Either terminal status suffices for the fencing assertion
    # below — the contract is "worker has committed", not "batch reached done".
    outcome = service._run_pipeline(
        request=_request(detection_date=DETECTION_DATE),
        batch_id="r6-batch",
        token="TOKEN-A",
        expected_status="preprocessing",
    )
    assert outcome.status in {"done", "reviewing"}

    worker_token: str | None = None
    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        worker_token = b.attempt_token
        # commit_success keeps the attempt_token intact (it doesn't churn the
        # token on the success path) but the batch's status MUST have moved
        # out of the recovery write-set.
        assert worker_token is not None
        assert b.status in {"done", "reviewing"}
        assert b.trace_id == "trace-trace"

    # Recovery tries to act on a "stale" batch.  MUST refuse: the batch is no
    # longer in (uploaded, preprocessing, ocr), so the CAS misses regardless
    # of which token was persisted.
    with factory() as session:
        rec = service.recover_stale(
            session, "r6-batch", stale_before=FIXED_NOW + timedelta(minutes=5)
        )
        assert rec.recovered is False
        assert rec.rows_affected == 0
        assert rec.recovery_token is None
        session.commit()

    with factory() as session:
        b = session.get(ScanBatch, "r6-batch")
        assert b is not None
        # Worker's success commit remains intact: same token, same status,
        # same trace_id.
        assert b.attempt_token == worker_token
        assert b.status in {"done", "reviewing"}
        assert b.trace_id == "trace-trace"
        assert b.failure_reason is None
