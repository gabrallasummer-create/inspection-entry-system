"""M5-a：幂等身份四类分离 + 认领 / CAS / 过期 token / 同键异载荷（范围 §5.1–§5.3、§5.7）。

落在 `docs/reports/M5-a-WorkBuddy实施范围.md` §12 的这些条目：

* `C3-2`  认领竞争：唯一约束只放行一个，另一个 `CONFLICTED_IN_FLIGHT`，目标表 1 行
* `C3-5`  同键异载荷 ⇒ `PAYLOAD_CONFLICT`，不返回旧成功、不覆盖、不重写
* `C3-19` 过期持有者恢复：用旧 `claim_token` 提交 ⇒ 更新 0 行，行状态不被改写
* `C3-21` 状态更新必须 CAS：token / 期望状态 / 租约三者齐备才生效
* §5.3    命中且同载荷且 `CONFIRMED_WRITTEN` ⇒ 返回原回执，不写
* §5.7    发送许可的 CAS 必须**原子**检查租约 + 当前 claim_token + 期望状态

**阶段 1 边界**：不接编排、不接 mock、不接 token/限流/重试。
外部写调用计数类断言（`C3-20`/`C3-29` 的"外部写请求 0"）需要编排与 mock，
属阶段 2，本段**不冒充**；本段只断言**数据库层的门禁结果**。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.wps.claim import (
    CasOutcome,
    ClaimHandle,
    ClaimKind,
    ClaimRequest,
    ClaimResult,
    takeover_is_eligible,
)
from src.adapters.wps.errors import ErrorCode, WpsPayloadConflict, WpsSyncError
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.ports import VIA_RANGE_WRITE, SyncStatus
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)

T0 = datetime(2026, 10, 8, 3, 0, 0)
LEASE_SECONDS = 30


# ------------------------------------------------------------------------ 夹具


@pytest.fixture
def db_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{tmp_path / 'wps-sync.sqlite'}")
    create_wps_sync_tables(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    yield factory
    engine.dispose()


def _operation_key(**overrides: str) -> str:
    base = {
        "platform": "wps365",
        "principal_id": "tenant-1",
        "file_ref": "file-aaa",
        "sheet_id": "sheet-1",
        "judgment_run_id": "run-1",
        "record_key": "rec-1",
        "op_kind": "append",
        "operation_discriminator": "",
    }
    base.update(overrides)
    return build_operation_key(OperationKeyInputs(**base))  # type: ignore[arg-type]


def _request(
    *,
    record_key: str = "rec-1",
    op_kind: str = "append",
    discriminator: str = "",
    values: dict[str, str] | None = None,
    mapping_version: str = "map-v1",
) -> ClaimRequest:
    payload = build_payload_snapshot(values or {"粒径": "12.5"})
    return ClaimRequest(
        platform="wps365",
        principal_id="tenant-1",
        file_id="file-aaa",
        file_token=None,
        sheet_id="sheet-1",
        judgment_run_id="run-1",
        record_key=record_key,
        op_kind=op_kind,
        operation_discriminator=discriminator,
        payload_snapshot=payload,
        mapping_version=mapping_version,
        payload_digest=build_payload_digest(payload.encode("utf-8"), mapping_version),
        human_confirmed=False,
        confirmation_ref="",
    )


def _row(factory: sessionmaker[Session], operation_key: str) -> WpsSyncOperation:
    with factory() as session:
        row = session.scalar(
            select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
        )
        assert row is not None
        return row


def _row_count(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return len(session.scalars(select(WpsSyncOperation)).all())


def _claim_then_confirm(
    factory: sessionmaker[Session],
    *,
    operation_key: str,
    request: ClaimRequest,
    claim_token: str = "tok-A",
) -> None:
    """走到终态 `CONFIRMED_WRITTEN` 的**合法**路径。

    复核方点名：既有用例里"从 `CLAIMED` 直接转到 `CONFIRMED_WRITTEN`"是**夹具便利**，
    不能固化成生产能力 —— §5.2 要求 `SENT` 标记必须在外部调用之前**单独提交**，
    §5.9 亦据此把 W2 与 W3 的分界定在该次提交上。

    所以这里的顺序写死为：
    `claim()` ⇒ `mark_sent()`（`CLAIMED → SENT` 的唯一授权点）⇒ `transition(SENT → …)`。
    """  # noqa: D401
    with factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            request,
            operation_key=operation_key,
            claim_token=claim_token,
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    assert claimed.handle is not None
    with factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1)) is CasOutcome.APPLIED
        assert (
            repo.transition(
                operation_key=operation_key,
                claim_token=claim_token,
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.CONFIRMED_WRITTEN,
                now=T0 + timedelta(seconds=2),
            )
            is CasOutcome.APPLIED
        )


# ------------------------------------------------------------------- C3-2 认领竞争


def test_c3_2_claim_contention_only_one_wins(db_factory: sessionmaker[Session]) -> None:
    request = _request()
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        first = repo.claim(
            request, operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert first.status is SyncStatus.CLAIMED
    assert first.handle is not None

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        second = repo.claim(
            request,
            operation_key=key,
            claim_token="tok-B",
            now=T0 + timedelta(seconds=1),
            lease_seconds=LEASE_SECONDS,
        )
    assert second.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert second.handle is None
    assert second.existing_status is SyncStatus.CLAIMED
    assert _row_count(db_factory) == 1
    # 第二个调用者的 token 没有写进表里。
    assert _row(db_factory, key).claim_token == "tok-A"


def test_c3_2_different_record_key_gets_its_own_row(db_factory: sessionmaker[Session]) -> None:
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        repo.claim(
            _request(record_key="rec-1"),
            operation_key=_operation_key(record_key="rec-1"),
            claim_token="t1",
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        second = repo.claim(
            _request(record_key="rec-2"),
            operation_key=_operation_key(record_key="rec-2"),
            claim_token="t2",
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    assert second.status is SyncStatus.CLAIMED
    assert _row_count(db_factory) == 2


# --------------------------------------------------------------- C3-5 同键异载荷


def test_c3_5_same_key_different_payload_is_a_conflict(db_factory: sessionmaker[Session]) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        first = repo.claim(
            _request(values={"粒径": "12.5"}),
            operation_key=key,
            claim_token="tok-A",
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    assert first.status is SyncStatus.CLAIMED
    stored_digest = _row(db_factory, key).payload_digest

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        second = repo.claim(
            _request(values={"粒径": "13.0"}),
            operation_key=key,
            claim_token="tok-B",
            now=T0 + timedelta(seconds=1),
            lease_seconds=LEASE_SECONDS,
        )
    assert second.status is SyncStatus.PAYLOAD_CONFLICT
    assert second.handle is None
    # 不覆盖、不重写：原行的载荷与状态都没动。
    row = _row(db_factory, key)
    assert row.payload_digest == stored_digest
    assert row.status == SyncStatus.CLAIMED.value
    assert row.claim_token == "tok-A"
    assert _row_count(db_factory) == 1


def test_c3_5_conflict_does_not_return_the_old_success(db_factory: sessionmaker[Session]) -> None:
    """`PAYLOAD_CONFLICT` 的返回里不得带成功语义（§5.3 / §9）。"""
    key = _operation_key()
    # 走**合法**路径到终态：`CLAIMED` →（`mark_sent`）→ `SENT` → `CONFIRMED_WRITTEN`。
    _claim_then_confirm(db_factory, operation_key=key, request=_request())
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        conflict = repo.claim(
            _request(values={"粒径": "9.9"}),
            operation_key=key,
            claim_token="tok-C",
            now=T0 + timedelta(seconds=2),
            lease_seconds=LEASE_SECONDS,
        )
    assert conflict.status is SyncStatus.PAYLOAD_CONFLICT
    assert conflict.status is not SyncStatus.CONFIRMED_WRITTEN
    # 原行的终态没被冲掉。
    assert _row(db_factory, key).status == SyncStatus.CONFIRMED_WRITTEN.value


# --------------------------------------------------------- §5.3 命中终态返回原回执


def test_hit_confirmed_written_returns_original_receipt_without_writing(
    db_factory: sessionmaker[Session],
) -> None:
    key = _operation_key()
    _claim_then_confirm(db_factory, operation_key=key, request=_request())
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        again: ClaimResult = repo.claim(
            _request(),
            operation_key=key,
            claim_token="tok-B",
            now=T0 + timedelta(seconds=2),
            lease_seconds=LEASE_SECONDS,
        )
    assert again.status is SyncStatus.CONFIRMED_WRITTEN
    assert again.handle is None
    assert _row(db_factory, key).claim_token == "tok-A"
    assert _row_count(db_factory) == 1


# ------------------------------------------------------------------ C3-21 CAS


def test_c3_21_transition_needs_token_status_and_live_lease(
    db_factory: sessionmaker[Session],
) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        # `CLAIMED → SENT` **只能**由 `mark_sent()` 完成（§5.7 第 2 条、§5.9）。
        assert repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1)) is CasOutcome.APPLIED

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        # ① 期望状态不符 ⇒ 不生效。边本身是合法的（`SENT_RESULT_UNKNOWN → …`），
        #    但当前行还是 `SENT` ⇒ CAS 期望状态不符。
        #    （不能再用 `CLAIMED → …` 造这个反例：`CLAIMED` 没有出边，
        #     那种写法会先落在"非法边"上，测不到期望状态这条 CAS 条件。）
        assert (
            repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT_RESULT_UNKNOWN,
                new_status=SyncStatus.CONFIRMED_WRITTEN,
                now=T0 + timedelta(seconds=2),
            )
            is CasOutcome.WRONG_STATUS
        )
        # ② 三要素齐备 ⇒ 生效（SENT → SENT_RESULT_UNKNOWN，§5.2 法定边）
        assert (
            repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.SENT_RESULT_UNKNOWN,
                now=T0 + timedelta(seconds=2),
            )
            is CasOutcome.APPLIED
        )
        # ③ token 不匹配 ⇒ 不生效
        assert (
            repo.transition(
                operation_key=key,
                claim_token="tok-OTHER",
                expected_status=SyncStatus.SENT_RESULT_UNKNOWN,
                new_status=SyncStatus.CONFIRMED_WRITTEN,
                now=T0 + timedelta(seconds=3),
            )
            is CasOutcome.STALE_TOKEN
        )
        # ④ 租约过期 ⇒ 不生效（§5.3 末行：过期 claim_token 一律拒绝）
        assert (
            repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT_RESULT_UNKNOWN,
                new_status=SyncStatus.CONFIRMED_WRITTEN,
                now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
            )
            is CasOutcome.LEASE_EXPIRED
        )
    assert _row(db_factory, key).status == SyncStatus.SENT_RESULT_UNKNOWN.value


def test_c3_21_unknown_operation_key_is_reported(db_factory: sessionmaker[Session]) -> None:
    """未知 `operation_key` ⇒ `NOT_FOUND`。

    用**合法边**来测：`CLAIMED → SENT` 不在法定迁移表里，拿它造这个反例会先落到
    `ILLEGAL_TRANSITION`，测不到"未命中"这条路径。
    """
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert (
            repo.transition(
                operation_key=_operation_key(record_key="nope"),
                claim_token="tok",
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.CONFIRMED_WRITTEN,
                now=T0,
            )
            is CasOutcome.NOT_FOUND
        )


# ------------------------------------------------------- C3-19 过期持有者结果写回


def test_c3_19_stale_holder_cannot_write_results_back(
    db_factory: sessionmaker[Session],
) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1)) is CasOutcome.APPLIED
    expired_at = T0 + timedelta(seconds=LEASE_SECONDS + 1)

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        takeover = repo.takeover(
            operation_key=key,
            new_claim_token="tok-B",
            now=expired_at,
            lease_seconds=LEASE_SECONDS,
        )
    assert takeover.outcome is CasOutcome.APPLIED
    assert takeover.handle is not None
    assert takeover.handle.kind is ClaimKind.TAKEOVER

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        stale = repo.transition(
            operation_key=key,
            claim_token="tok-A",
            expected_status=SyncStatus.SENT,
            new_status=SyncStatus.CONFIRMED_WRITTEN,
            now=expired_at + timedelta(seconds=1),
        )
    assert stale is CasOutcome.STALE_TOKEN
    row = _row(db_factory, key)
    # 行状态没被 A 改写。
    assert row.status == SyncStatus.SENT.value
    assert row.claim_token == "tok-B"


def test_takeover_is_refused_while_the_lease_is_alive(db_factory: sessionmaker[Session]) -> None:
    """`CLAIMED` 且租约未过期 ⇒ 不得接管（可能只是慢，不是死，§5.7 第 1 条）。"""
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        early = repo.takeover(
            operation_key=key,
            new_claim_token="tok-B",
            now=T0 + timedelta(seconds=LEASE_SECONDS - 1),
            lease_seconds=LEASE_SECONDS,
        )
    assert early.outcome is CasOutcome.NOT_TAKEOVER_ELIGIBLE
    assert early.handle is None
    assert _row(db_factory, key).claim_token == "tok-A"


def test_takeover_is_refused_for_terminal_status(db_factory: sessionmaker[Session]) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert repo.mark_sent(claimed.handle, now=T0) is CasOutcome.APPLIED
        assert (
            repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.VERIFY_FAILED,
                now=T0 + timedelta(seconds=1),
            )
            is CasOutcome.APPLIED
        )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        late = repo.takeover(
            operation_key=key,
            new_claim_token="tok-B",
            now=T0 + timedelta(seconds=LEASE_SECONDS + 5),
            lease_seconds=LEASE_SECONDS,
        )
    assert late.outcome is CasOutcome.NOT_TAKEOVER_ELIGIBLE


# ------------------------------------------------- §5.7 发送许可的原子 CAS 门禁


def test_send_gate_grants_only_to_the_original_holder(db_factory: sessionmaker[Session]) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1)) is CasOutcome.APPLIED
    assert _row(db_factory, key).status == SyncStatus.SENT.value

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        # 第二次发送许可：状态已不是 CLAIMED ⇒ 拒绝
        assert (
            repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=2)) is CasOutcome.WRONG_STATUS
        )
    assert _row(db_factory, key).status == SyncStatus.SENT.value


def test_send_gate_denies_expired_lease(db_factory: sessionmaker[Session]) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert (
            repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=LEASE_SECONDS + 1))
            is CasOutcome.LEASE_EXPIRED
        )
    assert _row(db_factory, key).status == SyncStatus.CLAIMED.value


def test_send_gate_denies_stale_token(db_factory: sessionmaker[Session]) -> None:
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
        takeover = repo.takeover(
            operation_key=key,
            new_claim_token="tok-B",
            now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
            lease_seconds=LEASE_SECONDS,
        )
    assert claimed.handle is not None and takeover.outcome is CasOutcome.APPLIED
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        # 旧持有者的 handle 仍在租约内（它自己以为），但 token 已不是当前行的 token。
        assert (
            repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=LEASE_SECONDS + 2))
            is CasOutcome.STALE_TOKEN
        )
    assert _row(db_factory, key).status == SyncStatus.CLAIMED.value


def test_send_gate_denies_takeover_holder(db_factory: sessionmaker[Session]) -> None:
    """X1：接管者任何情况下不得发送（§5.7 第 3 条）。数据库层先拒绝。"""
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
        takeover = repo.takeover(
            operation_key=key,
            new_claim_token="tok-B",
            now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
            lease_seconds=LEASE_SECONDS,
        )
    assert takeover.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert (
            repo.mark_sent(takeover.handle, now=T0 + timedelta(seconds=LEASE_SECONDS + 2))
            is CasOutcome.SEND_DENIED_TAKEOVER
        )
    assert _row(db_factory, key).status == SyncStatus.CLAIMED.value


def test_send_gate_is_atomic_not_read_then_write(db_factory: sessionmaker[Session]) -> None:
    """租约检查必须落在同一条 UPDATE 的 WHERE 里，不能"先读再写"。

    可测形式：监听 engine 上真实执行的 SQL —— `mark_sent` 被拒时
    **不得**先发出针对 `wps_sync_operation` 的 SELECT，只允许一条 UPDATE。
    """
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None

    statements: list[str] = []
    engine = db_factory.kw["bind"]
    assert engine is not None

    @event.listens_for(engine, "before_cursor_execute")  # type: ignore[misc]
    def _capture(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        statements.append(statement)

    try:
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            outcome = repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1))
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert outcome is CasOutcome.APPLIED
    relevant = [s for s in statements if "wps_sync_operation" in s]
    assert [s.split()[0].upper() for s in relevant] == ["UPDATE"], relevant
    where_clause = relevant[0].upper()
    assert "CLAIM_TOKEN" in where_clause
    assert "CLAIM_EXPIRES_AT" in where_clause
    assert "STATUS" in where_clause


def test_claim_race_falls_back_to_the_unique_constraint(
    monkeypatch: pytest.MonkeyPatch, db_factory: sessionmaker[Session]
) -> None:
    """两个调用者同时认领时，真正兜底的是**唯一约束**，不是"先查一次"。

    故障注入：让第一次 `_get` 返回 None（模拟"读的时候还没有"），
    强制走到 `INSERT` 撞 `uq_wps_sync_operation_key` 的分支。
    """
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        first = repo.claim(
            _request(),
            operation_key=key,
            claim_token="tok-A",
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    assert first.status is SyncStatus.CLAIMED

    real_get = WpsSyncOperationRepository._get
    seen = {"calls": 0}

    def _blind_on_first_read(self: WpsSyncOperationRepository, operation_key: str) -> object:
        seen["calls"] += 1
        if seen["calls"] == 1:
            return None
        return real_get(self, operation_key)

    monkeypatch.setattr(WpsSyncOperationRepository, "_get", _blind_on_first_read)
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        second = repo.claim(
            _request(),
            operation_key=key,
            claim_token="tok-B",
            now=T0 + timedelta(seconds=1),
            lease_seconds=LEASE_SECONDS,
        )
    assert second.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert second.existing_status is SyncStatus.CLAIMED
    assert second.handle is None
    assert _row_count(db_factory) == 1
    assert _row(db_factory, key).claim_token == "tok-A"


def test_takeover_of_unknown_key_is_not_found(db_factory: sessionmaker[Session]) -> None:
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        result = repo.takeover(
            operation_key=_operation_key(record_key="ghost"),
            new_claim_token="tok-B",
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    assert result.outcome is CasOutcome.NOT_FOUND
    assert result.handle is None


def test_claim_rejects_a_key_that_does_not_match_its_fields(
    db_factory: sessionmaker[Session],
) -> None:
    """`operation_key` 必须与请求字段一致，防止"键与内容各说一套"。"""
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        with pytest.raises(WpsSyncError) as excinfo:
            repo.claim(
                _request(record_key="rec-1"),
                operation_key=_operation_key(record_key="rec-2"),
                claim_token="tok-A",
                now=T0,
                lease_seconds=LEASE_SECONDS,
            )
    assert excinfo.value.code is ErrorCode.OPERATION_KEY_MISMATCH
    assert _row_count(db_factory) == 0


def test_takeover_eligibility_rule(db_factory: sessionmaker[Session]) -> None:
    """§5.7 第 1 条：只有三个状态 + 租约已过才可接管。"""
    assert takeover_is_eligible(SyncStatus.CLAIMED, T0, T0 + timedelta(seconds=1)) is True
    assert takeover_is_eligible(SyncStatus.SENT, T0, T0 + timedelta(seconds=1)) is True
    assert (
        takeover_is_eligible(SyncStatus.SENT_RESULT_UNKNOWN, T0, T0 + timedelta(seconds=1)) is True
    )
    # 租约未过 ⇒ 不可接管
    assert takeover_is_eligible(SyncStatus.CLAIMED, T0 + timedelta(seconds=1), T0) is False
    # 终态 / 阻断态 ⇒ 不可接管
    for status in (SyncStatus.CONFIRMED_WRITTEN, SyncStatus.VERIFY_FAILED, SyncStatus.UNRESOLVED):
        assert takeover_is_eligible(status, T0, T0 + timedelta(seconds=1)) is False
    assert db_factory is not None


def test_send_gate_handles_are_typed(db_factory: sessionmaker[Session]) -> None:
    """`ClaimHandle` 必须区分"原持有者"与"接管者"，发送许可只认前者。"""
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    assert isinstance(claimed.handle, ClaimHandle)
    assert claimed.handle.kind is ClaimKind.ORIGINAL
    assert claimed.handle.operation_key == key


# ----------------------------------------- 复核方 P1-1：法定状态迁移表（返修新增）


def test_p1_1_sent_cannot_be_reset_to_claimed_and_resend_is_denied(
    db_factory: sessionmaker[Session],
) -> None:
    """复核方 P1-1 原样反例：`CLAIMED → SENT → CLAIMED → SENT` 必须被拦在第一步。

    原实测序列为 `first_send=applied / reset=applied / second_send=applied`；
    返修后：回退被拒 ⇒ 第二次发送许可自然也拿不到。
    """
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        first = repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1))
        assert first is CasOutcome.APPLIED
        rollback = repo.transition(
            operation_key=key,
            claim_token="tok-A",
            expected_status=SyncStatus.SENT,
            new_status=SyncStatus.CLAIMED,
            now=T0 + timedelta(seconds=2),
        )
    assert rollback is CasOutcome.ILLEGAL_TRANSITION
    assert _row(db_factory, key).status == SyncStatus.SENT.value

    # 关键：试过回退之后，第二次发送许可仍必须被拒。
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        second = repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=3))
    assert second is CasOutcome.WRONG_STATUS
    assert _row(db_factory, key).status == SyncStatus.SENT.value


def test_p1_1_claimed_to_sent_only_through_mark_sent(db_factory: sessionmaker[Session]) -> None:
    """`CLAIMED → SENT` 不得由通用 `transition()` 代劳（§5.7 第 2 条的授权点是唯一的）。"""
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        shortcut = repo.transition(
            operation_key=key,
            claim_token="tok-A",
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.SENT,
            now=T0 + timedelta(seconds=1),
        )
    assert shortcut is CasOutcome.ILLEGAL_TRANSITION
    assert _row(db_factory, key).status == SyncStatus.CLAIMED.value


def test_p1_1_terminal_status_cannot_be_reopened(db_factory: sessionmaker[Session]) -> None:
    """终态不得重新打开：既不退回 `CLAIMED`，也不再给发送许可。"""
    key = _operation_key()
    request = _request()
    _claim_then_confirm(db_factory, operation_key=key, request=request)

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        reopen = repo.transition(
            operation_key=key,
            claim_token="tok-A",
            expected_status=SyncStatus.CONFIRMED_WRITTEN,
            new_status=SyncStatus.CLAIMED,
            now=T0 + timedelta(seconds=3),
        )
    assert reopen is CasOutcome.ILLEGAL_TRANSITION
    row = _row(db_factory, key)
    assert row.status == SyncStatus.CONFIRMED_WRITTEN.value
    # 载荷与摘要也没被"顺手改写"。
    assert row.payload_snapshot == request.payload_snapshot
    assert row.payload_digest == request.payload_digest


def test_p1_1_legal_edges_from_sent_remain_open(db_factory: sessionmaker[Session]) -> None:
    """正向守卫：§5.2 法定边必须仍然走得通（防回退不得把合法确认/对账也堵死）。"""
    for index, new_status in enumerate(
        (
            SyncStatus.CONFIRMED_WRITTEN,
            SyncStatus.VERIFY_FAILED,
            SyncStatus.SENT_RESULT_UNKNOWN,
        ),
        start=1,
    ):
        record_key = f"rec-sent-{index}"
        key = _operation_key(record_key=record_key)
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            claimed = repo.claim(
                _request(record_key=record_key),
                operation_key=key,
                claim_token="tok-A",
                now=T0,
                lease_seconds=LEASE_SECONDS,
            )
        assert claimed.handle is not None
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1))
            outcome = repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT,
                new_status=new_status,
                now=T0 + timedelta(seconds=2),
            )
        assert outcome is CasOutcome.APPLIED, new_status
        assert _row(db_factory, key).status == new_status.value


def test_p1_1_legal_edges_from_sent_result_unknown_remain_open(
    db_factory: sessionmaker[Session],
) -> None:
    """§5.2：`SENT_RESULT_UNKNOWN` 对账后转 `CONFIRMED_WRITTEN`，无法确定转 `UNRESOLVED`。"""
    for index, new_status in enumerate(
        (SyncStatus.CONFIRMED_WRITTEN, SyncStatus.UNRESOLVED), start=1
    ):
        record_key = f"rec-unknown-{index}"
        key = _operation_key(record_key=record_key)
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            claimed = repo.claim(
                _request(record_key=record_key),
                operation_key=key,
                claim_token="tok-A",
                now=T0,
                lease_seconds=LEASE_SECONDS,
            )
        assert claimed.handle is not None
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1))
            repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.SENT_RESULT_UNKNOWN,
                now=T0 + timedelta(seconds=2),
            )
            outcome = repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT_RESULT_UNKNOWN,
                new_status=new_status,
                now=T0 + timedelta(seconds=3),
            )
        assert outcome is CasOutcome.APPLIED, new_status
        assert _row(db_factory, key).status == new_status.value


def test_p1_1_transition_fields_are_restricted(db_factory: sessionmaker[Session]) -> None:
    """`**fields` 不得借结果更新改写身份、载荷、摘要或认领凭证。"""
    key = _operation_key()
    request = _request()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            request, operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1))
    before = _row(db_factory, key)

    forbidden: dict[str, object] = {
        "id": "someone-else",
        "platform": "kdocs",
        "principal_id": "tenant-2",
        "file_id": "file-zzz",
        "sheet_id": "sheet-9",
        "judgment_run_id": "run-9",
        "record_key": "rec-9",
        "op_kind": "retest",
        "operation_discriminator": "seq-9",
        "payload_snapshot": '{"粒径":"0.0"}',
        "mapping_version": "map-v9",
        "payload_digest": "9" * 64,
        "claim_expires_at": T0 + timedelta(days=1),
        "human_confirmed": True,
        "created_at": T0 - timedelta(days=1),
        "confirmed_at": T0,  # 表里没有这一列；未知列同样必须被拒
    }
    # 注：`attempt_count`（重试计数）与 `target_locator` / `via` / 回执摘要等属
    # **结果侧**字段，允许随迁移写入，白名单见 `RESULT_UPDATABLE_FIELDS`，
    # 其正向守卫在 `test_p1_1_result_fields_can_still_be_written`。
    for column, value in forbidden.items():
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            outcome = repo.transition(
                operation_key=key,
                claim_token="tok-A",
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.SENT_RESULT_UNKNOWN,
                now=T0 + timedelta(seconds=2),
                **{column: value},
            )
        assert outcome is CasOutcome.FIELD_NOT_UPDATABLE, column
        row = _row(db_factory, key)
        assert row.status == SyncStatus.SENT.value, column
        assert row.payload_digest == before.payload_digest, column
        assert row.claim_token == before.claim_token, column
        assert row.operation_key == before.operation_key, column


def test_p1_1_result_fields_can_still_be_written(db_factory: sessionmaker[Session]) -> None:
    """结果字段（去向 / 回执摘要 / 错误码）仍须能随迁移写入，否则 CAS 就废了功能。"""
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        repo.mark_sent(claimed.handle, now=T0 + timedelta(seconds=1))
        outcome = repo.transition(
            operation_key=key,
            claim_token="tok-A",
            expected_status=SyncStatus.SENT,
            new_status=SyncStatus.CONFIRMED_WRITTEN,
            now=T0 + timedelta(seconds=2),
            target_locator="A1:C3",
            row_key="rk-1",
            via=VIA_RANGE_WRITE,
            request_hash="hash-1",
            response_digest="digest-1",
            last_error_stage="P4",
            last_error_code="VERIFY_FAILED",
            attempt_count=2,
        )
    assert outcome is CasOutcome.APPLIED
    row = _row(db_factory, key)
    assert row.target_locator == "A1:C3"
    assert row.row_key == "rk-1"
    assert row.via == VIA_RANGE_WRITE
    assert row.request_hash == "hash-1"
    assert row.response_digest == "digest-1"
    assert row.last_error_stage == "P4"
    assert row.attempt_count == 2


# ------------------------------------- 复核方 P1-2：认领入口核验摘要（返修新增）


def _forged_request(snapshot: dict[str, str], *, digest: str, mapping_version: str) -> ClaimRequest:
    """构造"快照/映射版本与摘要错配"的请求。入参逐条写明，不做缺省兜底。"""
    payload_snapshot = build_payload_snapshot(snapshot)
    return ClaimRequest(
        platform="wps365",
        principal_id="tenant-1",
        file_id="file-aaa",
        file_token=None,
        sheet_id="sheet-1",
        judgment_run_id="run-1",
        record_key="rec-1",
        op_kind="append",
        operation_discriminator="",
        payload_snapshot=payload_snapshot,
        mapping_version=mapping_version,
        payload_digest=digest,
        human_confirmed=False,
        confirmation_ref="",
    )


def test_p1_2_changed_snapshot_with_reused_digest_is_refused(
    db_factory: sessionmaker[Session],
) -> None:
    """复核方 P1-2 原样反例：快照改成 `{"x":"999"}`、沿用旧摘要 ⇒ 不得返回旧成功。"""
    key = _operation_key()
    original = _request()
    _claim_then_confirm(db_factory, operation_key=key, request=original)

    forged = _forged_request(
        {"粒径": "999"}, digest=original.payload_digest, mapping_version="map-v1"
    )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        with pytest.raises(WpsPayloadConflict) as excinfo:
            repo.claim(
                forged,
                operation_key=key,
                claim_token="tok-B",
                now=T0 + timedelta(seconds=3),
                lease_seconds=LEASE_SECONDS,
            )
    assert excinfo.value.code is ErrorCode.DIGEST_SNAPSHOT_MISMATCH
    row = _row(db_factory, key)
    assert row.status == SyncStatus.CONFIRMED_WRITTEN.value
    assert row.payload_snapshot == original.payload_snapshot
    assert _row_count(db_factory) == 1


def test_p1_2_changed_mapping_version_with_reused_digest_is_refused(
    db_factory: sessionmaker[Session],
) -> None:
    """同一种错配的另一形态：快照不变、映射版本变了，摘要却沿用旧值。"""
    key = _operation_key()
    original = _request()
    _claim_then_confirm(db_factory, operation_key=key, request=original)

    forged = _forged_request(
        {"粒径": "12.5"}, digest=original.payload_digest, mapping_version="map-v2"
    )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        with pytest.raises(WpsPayloadConflict) as excinfo:
            repo.claim(
                forged,
                operation_key=key,
                claim_token="tok-B",
                now=T0 + timedelta(seconds=3),
                lease_seconds=LEASE_SECONDS,
            )
    assert excinfo.value.code is ErrorCode.DIGEST_SNAPSHOT_MISMATCH
    assert _row_count(db_factory) == 1


def test_p1_2_fabricated_digest_is_refused(db_factory: sessionmaker[Session]) -> None:
    """随意填的摘要（既非旧值也非真值）同样被拒。"""
    key = _operation_key()
    original = _request()
    _claim_then_confirm(db_factory, operation_key=key, request=original)

    forged = _forged_request({"粒径": "12.5"}, digest="f" * 64, mapping_version="map-v1")
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        with pytest.raises(WpsPayloadConflict) as excinfo:
            repo.claim(
                forged,
                operation_key=key,
                claim_token="tok-B",
                now=T0 + timedelta(seconds=3),
                lease_seconds=LEASE_SECONDS,
            )
    assert excinfo.value.code is ErrorCode.DIGEST_SNAPSHOT_MISMATCH


def test_p1_2_existing_row_with_damaged_snapshot_is_refused(
    db_factory: sessionmaker[Session],
) -> None:
    """既有行用于"成功复用"之前，也要核验它自己的载荷不变量，不能只比两个摘要串。"""
    key = _operation_key()
    original = _request()
    _claim_then_confirm(db_factory, operation_key=key, request=original)

    # 绕过仓储直接把既有行的快照改坏（模拟存储层损坏 / 越权改写）。
    with db_factory() as session:
        session.execute(
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == key)
            .values(payload_snapshot='{"粒径":"被改坏了"}')
        )
        session.commit()

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        with pytest.raises(WpsPayloadConflict) as excinfo:
            repo.claim(
                original,  # 提交方自己的摘要是一致的
                operation_key=key,
                claim_token="tok-B",
                now=T0 + timedelta(seconds=3),
                lease_seconds=LEASE_SECONDS,
            )
    assert excinfo.value.code is ErrorCode.DIGEST_SNAPSHOT_MISMATCH
    assert _row_count(db_factory) == 1


def test_p1_2_legal_duplicate_still_returns_the_old_result(
    db_factory: sessionmaker[Session],
) -> None:
    """合法重复提交（快照与摘要一致）仍必须返回旧结果，不得被返修误伤。"""
    key = _operation_key()
    original = _request()
    _claim_then_confirm(db_factory, operation_key=key, request=original)

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        again = repo.claim(
            _request(),
            operation_key=key,
            claim_token="tok-B",
            now=T0 + timedelta(seconds=3),
            lease_seconds=LEASE_SECONDS,
        )
    assert again.status is SyncStatus.CONFIRMED_WRITTEN
    assert again.handle is None
    assert _row_count(db_factory) == 1


# ----------------------- 复核方 R2：接管后的恢复结果入口（第二轮返修新增）


def _claim_then_takeover(
    factory: sessionmaker[Session],
    *,
    operation_key: str,
    request: ClaimRequest,
    claim_token: str = "tok-A",
    takeover_token: str = "tok-B",
) -> ClaimHandle:
    """走到 §5.9 **W2** 那一格：租约过期并被接管，**磁盘状态仍是 `CLAIMED`**。

    顺序写死：`claim()` ⇒ 租约过期 ⇒ `takeover()`。接管**只换 token 与租约、
    不改状态**，所以此刻磁盘就是 `CLAIMED` —— 这正是 §5.9 W2 表里的那一格。

    返回的接管句柄 `kind is ClaimKind.TAKEOVER`，因此它**拿不到发送许可**（X1）。
    """
    with factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            request,
            operation_key=operation_key,
            claim_token=claim_token,
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
    assert claimed.handle is not None
    with factory() as session:
        repo = WpsSyncOperationRepository(session)
        taken = repo.takeover(
            operation_key=operation_key,
            new_claim_token=takeover_token,
            now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
            lease_seconds=LEASE_SECONDS,
        )
    assert taken.handle is not None
    assert taken.handle.kind is ClaimKind.TAKEOVER
    assert _row(factory, operation_key).status == SyncStatus.CLAIMED.value
    return taken.handle


def test_r2_takeover_can_record_unresolved_when_reconciliation_is_inconclusive(
    db_factory: sessionmaker[Session],
) -> None:
    """复核方 R2 点名的**范围内恢复路径**：接管后对账无结论 ⇒ 结果必须能落为 `UNRESOLVED`。

    依据：§5.7 第 3 条「接管者…先对账。对账成功 ⇒ `CONFIRMED_WRITTEN`；
    无法确定 ⇒ `UNRESOLVED` 转人工」与 §5.9 W2「已过期 ⇒ 接管者只对账、不得发送」。

    返修前的实测：接管 `applied`，但随后无论 `transition()` 还是任何入口都无法落
    `UNRESOLVED`（`illegal_transition` / 无入口）⇒ 操作永远停在 `CLAIMED`。
    """
    key = _operation_key()
    request = _request()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=request)
    now = T0 + timedelta(seconds=LEASE_SECONDS + 2)

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        outcome = repo.record_takeover_recovery(
            handle,
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.UNRESOLVED,
            now=now,
            last_error_code=ErrorCode.UNRESOLVED.value,
        )
    assert outcome is CasOutcome.APPLIED

    row = _row(db_factory, key)
    assert row.status == SyncStatus.UNRESOLVED.value
    # 落的是接管者自己那一行：token 与租约都对应当前持有者。
    assert row.claim_token == handle.claim_token
    # 身份 / 载荷 / 摘要一个字节都没被"顺手改写"。
    assert row.operation_key == key
    assert row.payload_snapshot == request.payload_snapshot
    assert row.payload_digest == request.payload_digest
    assert row.mapping_version == request.mapping_version


def test_r2_original_holder_cannot_use_the_recovery_entry(
    db_factory: sessionmaker[Session],
) -> None:
    """恢复入口**只认接管句柄**：原持有者（`ORIGINAL`）用它一律拒绝，状态不动。

    这条保证"入口不会被借去取得发送许可"：入口的目标集合里没有 `SENT`，
    而持有者身份也被挡在外面，所以它无法变成第 4 条发送路径。
    """
    key = _operation_key()
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            _request(), operation_key=key, claim_token="tok-A", now=T0, lease_seconds=LEASE_SECONDS
        )
    assert claimed.handle is not None
    assert claimed.handle.kind is ClaimKind.ORIGINAL

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        outcome = repo.record_takeover_recovery(
            claimed.handle,
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.UNRESOLVED,
            now=T0 + timedelta(seconds=1),
        )
    assert outcome is CasOutcome.RECOVERY_DENIED_ORIGINAL
    row = _row(db_factory, key)
    assert row.status == SyncStatus.CLAIMED.value
    assert row.claim_token == "tok-A"


def test_r2_stale_holder_token_updates_zero_rows(db_factory: sessionmaker[Session]) -> None:
    """复核方要求："原持有者旧 token 请求保存恢复结果 ⇒ 更新 0 行，状态不变"。

    这里故意再往前走一步：**连身份检查也绕过**（手工构造一个自称 `TAKEOVER`
    却持旧 token 的句柄），证明落到 SQL 之后 `claim_token` 这条 CAS 条件本身就生效。
    `kind` 是调用方声明的属性，**不是**唯一防线；二者的关系在 `claim.py` 里写明。
    """
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    now = T0 + timedelta(seconds=LEASE_SECONDS + 2)
    forged = ClaimHandle(
        operation_key=key,
        claim_token="tok-A",  # ← 已被接管替换掉的旧 token
        kind=ClaimKind.TAKEOVER,  # ← 自称接管者
        claim_expires_at=now + timedelta(seconds=LEASE_SECONDS),
    )

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        outcome = repo.record_takeover_recovery(
            forged,
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.UNRESOLVED,
            now=now,
        )
    assert outcome is CasOutcome.STALE_TOKEN
    row = _row(db_factory, key)
    assert row.status == SyncStatus.CLAIMED.value
    assert row.claim_token == handle.claim_token


def test_r2_takeover_is_denied_every_route_to_sent(
    db_factory: sessionmaker[Session],
) -> None:
    """复核方要求："接管者请求发送 ⇒ 被拒，外部写调用 0"。

    **本段的断言口径（如实说明，不冒充）**：阶段 1 只到数据库层，`C3-20`/`C3-29`
    那种"外部写请求计数 == 0"需要编排 + mock，属阶段 2。这里的等价形态是
    **发送许可没有授予**：① `mark_sent()` 直接拒绝接管者；
    ② 恢复入口拒绝把行写成 `SENT`。两者都成立时，编排层没有任何依据发出外部写调用。
    """
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    now = T0 + timedelta(seconds=LEASE_SECONDS + 2)

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        direct = repo.mark_sent(handle, now=now)
        via_entry = repo.record_takeover_recovery(
            handle,
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.SENT,  # ← 想借恢复入口拿到"已发送"标记
            now=now,
        )
    assert direct is CasOutcome.SEND_DENIED_TAKEOVER
    assert via_entry is CasOutcome.RECOVERY_ILLEGAL_TRANSITION
    row = _row(db_factory, key)
    assert row.status == SyncStatus.CLAIMED.value


def test_r2_unresolved_is_not_reopened_by_claim_or_takeover(
    db_factory: sessionmaker[Session],
) -> None:
    """复核方要求："`UNRESOLVED` 后再认领／接管 ⇒ 不重新打开、不取得发送许可"。"""
    key = _operation_key()
    request = _request()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=request)
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert (
            repo.record_takeover_recovery(
                handle,
                expected_status=SyncStatus.CLAIMED,
                new_status=SyncStatus.UNRESOLVED,
                now=T0 + timedelta(seconds=LEASE_SECONDS + 2),
            )
            is CasOutcome.APPLIED
        )

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        again = repo.claim(
            request,
            operation_key=key,
            claim_token="tok-C",
            now=T0 + timedelta(seconds=LEASE_SECONDS + 3),
            lease_seconds=LEASE_SECONDS,
        )
    assert again.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert again.handle is None  # ⇒ 没有发送许可

    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        late = repo.takeover(
            operation_key=key,
            new_claim_token="tok-D",
            now=T0 + timedelta(seconds=LEASE_SECONDS * 4),
            lease_seconds=LEASE_SECONDS,
        )
    assert late.outcome is CasOutcome.NOT_TAKEOVER_ELIGIBLE
    assert late.handle is None

    row = _row(db_factory, key)
    assert row.status == SyncStatus.UNRESOLVED.value
    assert row.claim_token == handle.claim_token
    assert _row_count(db_factory) == 1


def test_r2_recovery_entry_refuses_every_other_target(
    db_factory: sessionmaker[Session],
) -> None:
    """恢复入口**只有一条边**：除 `UNRESOLVED` 外的任何目标都必须在发 SQL 之前被拒。"""
    targets = (
        SyncStatus.SENT,
        SyncStatus.CLAIMED,
        SyncStatus.CONFIRMED_WRITTEN,
        SyncStatus.VERIFY_FAILED,
        SyncStatus.SENT_RESULT_UNKNOWN,
        SyncStatus.PAYLOAD_CONFLICT,
    )
    for index, new_status in enumerate(targets, start=1):
        record_key = f"rec-r2-target-{index}"
        key = _operation_key(record_key=record_key)
        handle = _claim_then_takeover(
            db_factory, operation_key=key, request=_request(record_key=record_key)
        )
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            outcome = repo.record_takeover_recovery(
                handle,
                expected_status=SyncStatus.CLAIMED,
                new_status=new_status,
                now=T0 + timedelta(seconds=LEASE_SECONDS + 2),
            )
        assert outcome is CasOutcome.RECOVERY_ILLEGAL_TRANSITION, new_status
        assert _row(db_factory, key).status == SyncStatus.CLAIMED.value, new_status


def test_r2_recovery_entry_requires_the_expected_status_to_be_claimed(
    db_factory: sessionmaker[Session],
) -> None:
    """期望状态必须是 `CLAIMED`；拿别的期望状态套同一个入口同样被拒（SQL 之前）。"""
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        outcome = repo.record_takeover_recovery(
            handle,
            expected_status=SyncStatus.SENT,  # 行其实是 CLAIMED，但这无所谓
            new_status=SyncStatus.UNRESOLVED,
            now=T0 + timedelta(seconds=LEASE_SECONDS + 2),
        )
    assert outcome is CasOutcome.RECOVERY_ILLEGAL_TRANSITION
    assert _row(db_factory, key).status == SyncStatus.CLAIMED.value


def test_r2_recovery_entry_denies_expired_lease(db_factory: sessionmaker[Session]) -> None:
    """接管后租约再过期 ⇒ 连恢复结果也不得再写（§5.3 末行的租约条件照旧生效）。"""
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        outcome = repo.record_takeover_recovery(
            handle,
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.UNRESOLVED,
            now=T0 + timedelta(seconds=LEASE_SECONDS * 2 + 2),
        )
    assert outcome is CasOutcome.LEASE_EXPIRED
    assert _row(db_factory, key).status == SyncStatus.CLAIMED.value


def test_r2_recovery_entry_fields_are_restricted(db_factory: sessionmaker[Session]) -> None:
    """恢复入口也不能借"更新结果"改写身份、载荷、摘要或认领凭证。"""
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    before = _row(db_factory, key)

    forbidden: dict[str, object] = {
        "payload_snapshot": '{"粒径":"0.0"}',
        "payload_digest": "9" * 64,
        "claim_token": "tok-hijack",
        "operation_key": "someone-else",
    }
    for column, value in forbidden.items():
        with db_factory() as session:
            repo = WpsSyncOperationRepository(session)
            outcome = repo.record_takeover_recovery(
                handle,
                expected_status=SyncStatus.CLAIMED,
                new_status=SyncStatus.UNRESOLVED,
                now=T0 + timedelta(seconds=LEASE_SECONDS + 2),
                **{column: value},
            )
        assert outcome is CasOutcome.FIELD_NOT_UPDATABLE, column
        row = _row(db_factory, key)
        assert row.status == SyncStatus.CLAIMED.value, column
        assert row.payload_digest == before.payload_digest, column
        assert row.claim_token == before.claim_token, column


def test_r2_recovery_result_fields_can_still_be_written(db_factory: sessionmaker[Session]) -> None:
    """正向守卫：结果侧字段仍须随恢复结论一起落盘，否则这个入口等于没用。"""
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        outcome = repo.record_takeover_recovery(
            handle,
            expected_status=SyncStatus.CLAIMED,
            new_status=SyncStatus.UNRESOLVED,
            now=T0 + timedelta(seconds=LEASE_SECONDS + 2),
            attempt_count=2,
            last_error_stage="P4",
            response_digest="digest-r2",
        )
    assert outcome is CasOutcome.APPLIED
    row = _row(db_factory, key)
    assert row.status == SyncStatus.UNRESOLVED.value
    assert row.attempt_count == 2
    assert row.last_error_stage == "P4"
    assert row.response_digest == "digest-r2"


def test_r2_terminal_row_is_not_reopened_by_the_recovery_entry(
    db_factory: sessionmaker[Session],
) -> None:
    """终态进去就出不来：`UNRESOLVED` 之后再拿同一句柄调恢复入口，仍然只能被拒。"""
    key = _operation_key()
    handle = _claim_then_takeover(db_factory, operation_key=key, request=_request())
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        assert (
            repo.record_takeover_recovery(
                handle,
                expected_status=SyncStatus.CLAIMED,
                new_status=SyncStatus.UNRESOLVED,
                now=T0 + timedelta(seconds=LEASE_SECONDS + 2),
            )
            is CasOutcome.APPLIED
        )
    with db_factory() as session:
        repo = WpsSyncOperationRepository(session)
        again = repo.record_takeover_recovery(
            handle,
            expected_status=SyncStatus.UNRESOLVED,
            new_status=SyncStatus.UNRESOLVED,
            now=T0 + timedelta(seconds=LEASE_SECONDS + 3),
        )
    assert again is CasOutcome.RECOVERY_ILLEGAL_TRANSITION
    assert _row(db_factory, key).status == SyncStatus.UNRESOLVED.value


def test_r2_recovery_table_has_exactly_one_edge() -> None:
    """表本身的守卫：防止有人"顺手"把 `SENT` 或别的边加进恢复表。

    这条用例不需要数据库 —— 它就是一张常量表，直接读即可。
    """
    from src.adapters.wps.claim import (  # 局部引入：对本轮新增符号保持引用
        TAKEOVER_RECOVERY_TRANSITIONS,
        takeover_recovery_is_allowed,
    )

    assert set(TAKEOVER_RECOVERY_TRANSITIONS) == {SyncStatus.CLAIMED}
    assert TAKEOVER_RECOVERY_TRANSITIONS[SyncStatus.CLAIMED] == (SyncStatus.UNRESOLVED,)
    assert takeover_recovery_is_allowed(SyncStatus.CLAIMED, SyncStatus.UNRESOLVED) is True
    for expected in SyncStatus:
        for new_status in SyncStatus:
            if (expected, new_status) == (SyncStatus.CLAIMED, SyncStatus.UNRESOLVED):
                continue
            assert takeover_recovery_is_allowed(expected, new_status) is False, (
                expected,
                new_status,
            )
