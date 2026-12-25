"""M4d 常驻组合契约件：把 M4c 已独立复现的跨模块组合行为固化为 pytest 回归。

链条上的每一件都是**真实件**（没有任何假通过函数替换）：

* 编码器 ``src.application.judgment_service._canonical_input_of`` / ``Reading``
* 来源 G1 ``src.application.wps_run_source.load_run_for_confirmation``（由 M-3 内部调用）
* 分析 M-2 ``src.application.wps_confirmation_context``
* 装配 M-3 ``bind_write_request`` + 库侧真指针 ``DatabaseRunPointer``
* 包装指针 M-4 ``ConsumptionRunPinnedPointer``
* 服务 M-4b ``WpsSyncService``（P0 → L1 → 确认门禁 → …）
* 认领 ``sync_log.WpsSyncOperationRepository``、目标 ``mock_adapter.MockSheetAdapter``（兼 probe）

分组（组名 → 测试名前缀）：

* **A** 真实链条出厂保守三元组 ``(True, False, "")``，原样进注入包装器的服务后停在确认门禁；
  零认领、零目标读写、零 operation 行；同一 request 的无包装器对照同样被门禁阻断 ⇒ `test_a*`
* **B** 来源摘要不符／记录不属该 run／上下文不可得／主体段不完整：真实拒绝，
  没有 request 就一次也不进入服务入口 ⇒ `test_b*`
* **C** 装配之后由**第二独立 Session 真实提交**把 current 从 A 切到 B ⇒ 包装入口在 P0 拒绝，
  无包装器对照改绑 B（换 run ⇒ 换操作身份）⇒ `test_c*`
* **D** 同 id 摘要漂移：新鲜会话上的包装入口仍拒绝，对照仍绑该 run；
  同一事务内的重复读取只登记为观察限制，**不**当作实时库证据 ⇒ `test_d*`
* **E** 预置历史终态 **fixture**（明确不是真实授权）：身份匹配先命中 L1 并回原回执，
  身份不符先由 P0 拒绝；``replay`` 不重走预检、不读 ``judgment_run``、不补发 ⇒ `test_e*`
* **F** 零增量口径负控：行集合（而非行数）能识破「改行不改数」；重复阻断调用仍零写入；
  消费不改写厂出请求对象与保守语义 ⇒ `test_f*`

夹具出处与复用声明（避免依赖旧测试执行顺序）：常量、行构造与快照编码同形于
``tests/contract/test_wps_write_request_binding.py``（``NOW``／``BATCH``／``RUN``／``CONTEXT``／
``POLICY``／``_reading``／``_snapshot``／``_batch_row``／``_run_row``／``_record_row``），
服务装配、目标三元组与 spy-delegating 形态同形于
``tests/contract/test_wps_consumption_run_binding.py``（``T0``／``LEASE_SECONDS``／``_build``／
``_service``／``_target_state``）。本件**不 import** 这两个模块、不引用任何 qoder-inbox 脚本、
不依赖 ``/tmp`` 旧目录，也不读系统当前时间（时间一律取模块常量 ``NOW``／``T0``）。

临时 SQLite 的 WAL 与 ``busy_timeout`` 只是**本件测试配置**（第二 Session 要在另一连接里提交），
不改动工程配置；所有 Session／engine／监听器由 ``env`` fixture 的 finalizer 关闭、移除并还原 spy。

全称口径按 Codex 审核限定：来源匹配且未命中 L1 的新操作才停在确认门禁；预置历史终态会先返回
L1（见组 E）。节点数以实际收集为准，不凑固定数量。
"""

from __future__ import annotations

import collections
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker

from src.adapters.wps.claim import CasOutcome, ClaimRequest
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application import wps_write_request_binding as binding_module
from src.application.judgment_service import Reading, _canonical_input_of
from src.application.wps_confirmation_context import ConfirmationPolicy, ConfirmationScope
from src.application.wps_consumption_run_binding import (
    BoundRunIdentity,
    ConsumptionRunPinnedPointer,
)
from src.application.wps_sync_service import (
    CandidateSpec,
    Stage2Code,
    SyncRequest,
    WpsSyncService,
)
from src.application.wps_write_request_binding import (
    BindingBlocked,
    BindingInputs,
    BindingRequest,
    DatabaseRunPointer,
    bind_write_request,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import JudgmentRecord, JudgmentRun

# ------------------------------------------------------------------ 常量（固定，无系统时间）
NOW = datetime(2026, 10, 16, 0, 0, 0)
T0 = datetime(2026, 10, 16, 1, 0, 0)
LEASE_SECONDS = 30
BATCH = "batch-1"
OTHER_BATCH = "batch-2"
RUN = "syn-m4d-run"
OTHER_RUN = "syn-m4d-run-b"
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
VALUES: dict[str, str] = {BATCH_COLUMN: "b-01", PACKAGE_COLUMN: "p-01", "检测值": "1.23"}
CANDIDATE = CandidateSpec(batch_column=BATCH_COLUMN, package_column=PACKAGE_COLUMN)

#: 历史终态 fixture 的确认引用：字面声明它不是真实授权。
FIXTURE_CONFIRMATION_REF = "fixture-history-ref-not-real-authorization"

POLICY = ConfirmationPolicy(
    version="confirm-policy-1",
    scopes=frozenset({ConfirmationScope.REVIEW_REASONS}),
    risk_review_reasons=frozenset({"low_confidence", "unparseable_numeric", "unresolved_record"}),
    risk_model_states=frozenset({"pending_model", "human_review"}),
    known_model_states=frozenset({"auto", "pending_model", "human_review"}),
)

GATE_STATUS = "BLOCKED_NOT_CONFIRMED"
GATE_DIAGNOSTIC = "CONFIRMATION_REQUIRED"

#: 历史 fixture 自己经**唯一合法建行入口**留下的三次仓储调用。
#: 组 E 用它作相等口径：夹具落账三次，消费侧一步再多一次都不算零增量。
FIXTURE_WRITE_CALLS = {"fixture.claim": 1, "fixture.mark_sent": 1, "fixture.transition": 1}


def digest_of(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _reading(field_name: str, *, needs_review: bool = False) -> Reading:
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
SNAPSHOT_WRONG_BATCH = _snapshot(batch_id=OTHER_BATCH)
DIGEST_WRONG_BATCH = digest_of(SNAPSHOT_WRONG_BATCH)


def _batch_row(batch_id: str = BATCH) -> ScanBatch:
    return ScanBatch(
        id=batch_id,
        source="upload",
        uploaded_by="syn-m4d",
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
    snapshot: str = SNAPSHOT_CLEAN,
    record_count: int = 1,
    is_current: bool = True,
) -> JudgmentRun:
    """行内自洽：``input_digest`` 一律由 ``input_snapshot`` 现算，不用字面量冒充。"""
    return JudgmentRun(
        id=run_id,
        batch_id=batch_id,
        spec_version="sv-1",
        policy_version="pd" + "0" * 62,
        input_digest=digest_of(snapshot),
        input_snapshot=snapshot,
        context_snapshot=CONTEXT,
        status="ok",
        blocked_code=None,
        blocked_detail=None,
        record_count=record_count,
        is_current=is_current,
        started_at=NOW,
        finished_at=NOW,
    )


def _record_row(
    *,
    record_id: str = "syn-m4d-rec-1",
    run_id: str = RUN,
    record_key: str = RECORD_KEY,
    digest: str = DIGEST_CLEAN,
) -> JudgmentRecord:
    return JudgmentRecord(
        id=record_id,
        batch_id=BATCH,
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


def op_key_of(request: SyncRequest, run_id: str) -> str:
    """用**权威编码器**复算 ``operation_key``（不是自拼字符串）。"""
    return build_operation_key(
        OperationKeyInputs(
            platform=request.platform,
            principal_id=request.principal_id,
            file_ref=str(request.file_id or request.file_token),
            sheet_id=request.sheet_id,
            judgment_run_id=run_id,
            record_key=request.record_key,
            op_kind=request.op_kind,
            operation_discriminator=request.operation_discriminator,
        )
    )


# ------------------------------------------------------------------------ 观察缝
_TABLE_RE = re.compile(r"\b(?:from|into|update)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)
_WRITE_KINDS = frozenset({"INSERT", "UPDATE", "DELETE"})
_WRITE_SPY_METHODS = frozenset(
    {"claim", "mark_sent", "transition", "takeover", "append_rows", "find_rows"}
)
_HEADS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "PRAGMA", "CREATE", "DROP"})


def _kind_of(statement: str) -> str:
    stripped = statement.strip()
    head = stripped.split(None, 1)[0].upper() if stripped else "EMPTY"
    return head if head in _HEADS else "OTHER"


def _tables_of(statement: str) -> list[str]:
    return sorted({m.group(1).lower() for m in _TABLE_RE.finditer(statement)})


_OP_COLUMNS = (
    WpsSyncOperation.operation_key,
    WpsSyncOperation.status,
    WpsSyncOperation.claim_token,
    WpsSyncOperation.claim_kind,
    WpsSyncOperation.attempt_count,
    WpsSyncOperation.judgment_run_id,
    WpsSyncOperation.human_confirmed,
    WpsSyncOperation.confirmation_ref,
    WpsSyncOperation.payload_digest,
    WpsSyncOperation.target_locator,
    WpsSyncOperation.via,
)
_OP_NAMES = (
    "operation_key",
    "status",
    "claim_token",
    "claim_kind",
    "attempt_count",
    "judgment_run_id",
    "human_confirmed",
    "confirmation_ref",
    "payload_digest",
    "target_locator",
    "via",
)


class _Env:
    """本测试独占的临时库、Mock 目标、SQL／事务／方法 spy；由 fixture finalizer 关闭。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
        self.calls: Counter[str] = collections.Counter()
        self.sql: dict[str, Counter[str]] = defaultdict(Counter)
        self.sampled: dict[str, list[list[str]]] = defaultdict(list)
        self.tx: dict[str, Counter[str]] = defaultdict(Counter)
        self.stage = "setup"
        self.sessions: list[Session] = []
        self.order: dict[str, int] = {}
        self.restored: list[tuple[Any, str, Any]] = []

        self._listeners: list[tuple[str, Any]] = []

        def _pragma(dbapi_conn: Any, _record: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

        def _watch_sql(conn: Any, cursor: Any, statement: str, *_args: Any) -> None:
            kind = _kind_of(statement)
            self.sql[self.stage][kind] += 1
            self.sampled[self.stage].append(_tables_of(statement))

        def _watch_tx(key: str):
            def listener(conn: Any) -> None:
                self.tx[self.stage][key] += 1

            return listener

        for name, fn in (
            ("connect", _pragma),
            ("before_cursor_execute", _watch_sql),
            ("begin", _watch_tx("begin")),
            ("commit", _watch_tx("commit")),
            ("rollback", _watch_tx("rollback")),
        ):
            event.listens_for(self.engine, name)(fn)
            self._listeners.append((name, fn))

        Base.metadata.create_all(self.engine)
        create_wps_sync_tables(self.engine)
        self.maker = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)
        self.adapter = MockSheetAdapter(
            MockTargetConfig(
                platform=PLATFORM,
                sheet_kind="ksheet_v1",
                file_id=FILE_REF,
                sheet_id=SHEET,
                columns=tuple(sorted(VALUES)),
                mapping_version=MAPPING_VERSION,
            ),
            tmp_path / "target.json",
        )

    # ---------------------------------------------------------------- 会话与计数
    def session(self, label: str) -> Session:
        session = self.maker()
        self.sessions.append(session)
        self.order[label] = len(self.sessions)
        return session

    def target_state(self) -> tuple[int, int, int]:
        """(读次数, 写次数, 目标行数)。"""
        return (
            self.adapter.read_call_count(),
            self.adapter.write_call_count(),
            self.adapter.row_count(),
        )

    def writes(self, stage: str) -> dict[str, int]:
        """该观察窗口内的**写入类** SQL 计数；无写入时为空字典。"""
        return {kind: n for kind, n in self.sql.get(stage, {}).items() if kind in _WRITE_KINDS}

    def touched(self, stage: str) -> set[str]:
        return {t for tables in self.sampled.get(stage, []) for t in tables}

    def write_spies(self) -> dict[str, int]:
        """认领类与目标读写 spy 的非零项；服务入口与 G1 计数另有其口径。"""
        return {
            k: v for k, v in self.calls.items() if v and k.rsplit(".", 1)[-1] in _WRITE_SPY_METHODS
        }

    # ---------------------------------------------------------------- spy 挂接
    def _spy_on(self, owner: Any, meth: str, key: str) -> None:
        original = getattr(owner, meth)

        def wrapper(*args: Any, _o=original, **kwargs: Any) -> Any:
            self.calls[key] += 1
            return _o(*args, **kwargs)

        setattr(owner, meth, wrapper)
        self.restored.append((owner, meth, original))

    def attach_repo_spies(self, repo: WpsSyncOperationRepository, label: str) -> None:
        for meth in ("claim", "mark_sent", "transition", "takeover"):
            self._spy_on(repo, meth, f"{label}.{meth}")

    def attach_adapter_spies(self) -> None:
        for meth in ("append_rows", "find_rows"):
            self._spy_on(self.adapter, meth, f"adapter.{meth}")

    def pointers(self, session: Session) -> list[dict[str, Any]]:
        rows = DatabaseRunPointer(session).current_runs(BATCH)
        return [
            {
                "judgment_run_id": r.judgment_run_id,
                "input_digest": r.input_digest,
                "status": r.status,
                "record_count": r.record_count,
                "is_current": r.is_current,
            }
            for r in rows
        ]

    # ---------------------------------------------------------------- 收尾
    def close(self) -> None:
        for owner, meth, original in self.restored:
            setattr(owner, meth, original)
        self.restored.clear()
        for name, fn in self._listeners:
            event.remove(self.engine, name, fn)
        self._listeners.clear()
        for session in self.sessions:
            session.close()
        self.sessions.clear()
        self.engine.dispose()
        for path in (
            self.tmp / "db.sqlite",
            self.tmp / "db.sqlite-wal",
            self.tmp / "db.sqlite-shm",
            self.tmp / "target.json",
        ):
            path.unlink(missing_ok=True)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:
    environment = _Env(tmp_path)
    for meth in ("new_sync", "replay"):
        original = getattr(WpsSyncService, meth)

        def wrapper(self: Any, *args: Any, _o=original, **kwargs: Any) -> Any:
            environment.calls[f"service.{_o.__name__}"] += 1
            return _o(self, *args, **kwargs)

        monkeypatch.setattr(WpsSyncService, meth, wrapper)

    g1_original = binding_module.load_run_for_confirmation

    def g1_wrapper(*args: Any, **kwargs: Any) -> Any:
        environment.calls["g1.load_run_for_confirmation"] += 1
        return g1_original(*args, **kwargs)

    monkeypatch.setattr(binding_module, "load_run_for_confirmation", g1_wrapper)
    environment.attach_adapter_spies()
    try:
        yield environment
    finally:
        environment.close()


# --------------------------------------------------------------------- 组合动作
def _seed(env: _Env, *rows: Any) -> None:
    env.stage = "seed"
    with env.session("seed") as session:
        session.add_all(list(rows))
        session.commit()


def _bind(env: _Env, label: str = "ship", **overrides: Any) -> BindingRequest | BindingBlocked:
    """真实 M-3 入口（``pointer=None`` ⇒ 内建 ``DatabaseRunPointer``，与借入会话同源）。"""
    env.stage = f"bind:{label}"
    with env.session(f"bind:{label}") as session:
        outcome = bind_write_request(session, _inputs(**overrides))
        session.commit()
    return outcome


def _ship(env: _Env) -> BindingRequest:
    outcome = _bind(env)
    assert isinstance(outcome, BindingRequest), f"装配未出厂：{outcome!r}"
    return outcome


def _service(
    env: _Env, label: str, *, expected: BoundRunIdentity | None = None
) -> tuple[WpsSyncService, ConsumptionRunPinnedPointer | None]:
    session = env.session(f"consume:{label}")
    inner = DatabaseRunPointer(session)
    if expected is None:
        pointer = None
        run_pointer: Any = inner
    else:
        pointer = ConsumptionRunPinnedPointer(inner, expected=expected)
        run_pointer = pointer
    repo = WpsSyncOperationRepository(session)
    service = WpsSyncService(
        session=session,
        adapter=env.adapter,
        run_pointer=run_pointer,
        probe=env.adapter,
        clock=lambda: T0,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        repository=repo,
        reconcile_key_column=None,
    )
    env.attach_repo_spies(repo, label)
    env.stage = f"consume:{label}"
    return service, pointer


def _consume(
    env: _Env, label: str, request: SyncRequest, *, expected: BoundRunIdentity | None = None
) -> Any:
    service, pointer = _service(env, label, expected=expected)
    return service.new_sync(request), pointer


def _pin(pointer: ConsumptionRunPinnedPointer) -> tuple[int, int, int, str]:
    obs = pointer.observation
    return (obs.invocations, obs.pass_through, obs.mismatch, obs.last_reason)


def _ops(env: _Env) -> list[dict[str, Any]]:
    """``wps_sync_operation`` 的**行集合**（不是行数）。"""
    env.stage = "observe"
    with env.session("observe") as session:
        rows = session.execute(select(*_OP_COLUMNS)).all()
    return [dict(zip(_OP_NAMES, row, strict=True)) for row in rows]


def _switch_current(env: _Env, from_run: str, to_run: str) -> None:
    """第二独立 Session：真实 UPDATE ×2 + 真实 COMMIT。"""
    env.stage = "switch"
    with env.session("writer") as writer:
        writer.execute(
            update(JudgmentRun).where(JudgmentRun.id == from_run).values(is_current=False)
        )
        writer.execute(update(JudgmentRun).where(JudgmentRun.id == to_run).values(is_current=True))
        writer.commit()


def _drift_digest(env: _Env) -> None:
    """第二独立 Session：同 id 改摘要并真实提交（行仍健康、仍唯一 current）。"""
    env.stage = "switch"
    with env.session("writer") as writer:
        writer.execute(
            update(JudgmentRun)
            .where(JudgmentRun.id == RUN)
            .values(input_snapshot=SNAPSHOT_RISK, input_digest=DIGEST_RISK)
        )
        writer.commit()


def _preset_history(env: _Env, request: SyncRequest, *, run_id: str = RUN) -> str:
    """预置历史终态 **fixture**：只经唯一合法建行入口造行，不直接构造行对象。

    本仓自己的静态守卫（``tests/contract/test_wps_claim_kind_guards.py`` 的
    ``test_no_construction_site_outside_adapters``）禁止任何测试/脚本直接
    ``WpsSyncOperation(...)`` —— 「测试夹具若想造行，必须走 ``claim()``」。因此这里走仓储三边：
    ``claim``（落 ``CLAIMED`` + ``claim_kind=original``）→ ``mark_sent``（``CLAIMED → SENT``）
    → ``transition``（``SENT → CONFIRMED_WRITTEN``，只写白名单结果列）。

    行上的 ``human_confirmed`` 与 ``confirmation_ref`` 由夹具显式给值，**不构成真实授权**；
    全程不调用服务、不触碰 Mock 目标，所以这一行也不是本轮任何外部写的结果。
    夹具自己三次仓储调用记在 ``fixture.*`` spy 键下，消费侧断言用「与夹具后快照相等」的前后差口径。
    """
    operation_key = op_key_of(request, run_id)
    snapshot = build_payload_snapshot(dict(request.values))
    digest = build_payload_digest(snapshot.encode("utf-8"), request.mapping_version)
    env.stage = "seed_history"
    with env.session("history") as history:
        repo = WpsSyncOperationRepository(history)
        env.attach_repo_spies(repo, "fixture")
        claim = repo.claim(
            ClaimRequest(
                platform=request.platform,
                principal_id=request.principal_id,
                file_id=request.file_id,
                file_token=request.file_token,
                sheet_id=request.sheet_id,
                judgment_run_id=run_id,
                record_key=request.record_key,
                op_kind=request.op_kind,
                operation_discriminator=request.operation_discriminator,
                payload_snapshot=snapshot,
                mapping_version=request.mapping_version,
                payload_digest=digest,
                human_confirmed=True,
                confirmation_ref=FIXTURE_CONFIRMATION_REF,
            ),
            operation_key=operation_key,
            claim_token="tok-history",
            now=T0,
            lease_seconds=LEASE_SECONDS,
        )
        assert claim.handle is not None, f"夹具认领未取得句柄：{claim.status}"
        marked = repo.mark_sent(claim.handle, now=T0 + timedelta(seconds=1))
        assert marked == CasOutcome.APPLIED, f"夹具发送前标记失败：{marked}"
        moved = repo.transition(
            operation_key=operation_key,
            claim_token="tok-history",
            expected_status=SyncStatus.SENT,
            new_status=SyncStatus.CONFIRMED_WRITTEN,
            now=T0 + timedelta(seconds=2),
            target_locator="index:1",
            via="append",
        )
        assert moved == CasOutcome.APPLIED, f"夹具终态迁移失败：{moved}"
    return operation_key


def _seed_and_ship(env: _Env) -> BindingRequest:
    """干净来源（批号行 + 唯一 current 运行行 + 属于该 run 的记录行）⇒ 真实装配出厂。"""
    _seed(env, _batch_row(), _run_row(), _record_row())
    return _ship(env)


# ========================================================== 组 A：出厂与确认门禁
def test_a_ships_the_conservative_triple_from_real_chain(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    request = outcome.request
    assert (
        request.requires_human_confirmation,
        request.human_confirmed,
        request.confirmation_ref,
    ) == (True, False, "")
    assert request.file_token == ""
    assert outcome.facts.record_in_run is True
    assert outcome.pointer_run_id == RUN


def test_a_wrapped_service_stops_at_the_confirmation_gate(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    report, pointer = _consume(
        env, "wrapped", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN)
    )
    assert str(report.status) == GATE_STATUS
    assert report.error_code == GATE_STATUS
    assert list(report.diagnostics) == [GATE_DIAGNOSTIC, "provider_unavailable"]
    assert report.judgment_run_id == RUN
    assert report.operation_key == op_key_of(outcome.request, RUN)
    assert report.receipt is None
    assert _pin(pointer) == (1, 1, 0, "PIN_PASS")


def test_a_blocked_consume_leaves_zero_increments(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    ops_before = _ops(env)
    report, _ = _consume(
        env, "wrapped", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN)
    )
    assert str(report.status) == GATE_STATUS
    assert env.writes("consume:wrapped") == {}
    assert env.write_spies() == {}
    assert env.target_state() == (0, 0, 0)
    assert _ops(env) == ops_before == []
    assert env.calls["service.new_sync"] == 1


def test_a_unwrapped_control_blocks_at_the_same_gate(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    request = outcome.request
    report, pointer = _consume(env, "control", request)
    assert pointer is None
    assert str(report.status) == GATE_STATUS
    assert _ops(env) == []
    assert env.write_spies() == {}
    assert env.target_state() == (0, 0, 0)
    assert outcome.request is request


# ============================================================= 组 B：拒绝域
_B_CASES: dict[str, dict[str, Any]] = {
    "source_digest_mismatch": {
        "rows": lambda: (_batch_row(), _run_row(), _record_row()),
        "overrides": {"expected_input_digest": DIGEST_RISK},
        "reason": "SOURCE_REJECTED",
        "source_reason": "SUBJECT_RUN_DIGEST_MISMATCH",
        "context_reasons": [],
        "g1_calls": 1,
    },
    "record_not_in_run": {
        "rows": lambda: (_batch_row(), _run_row(), _record_row()),
        "overrides": {"record_key": "p:9"},
        "reason": "SOURCE_REJECTED",
        "source_reason": "RECORD_NOT_IN_RUN",
        "context_reasons": [],
        "g1_calls": 1,
    },
    "context_unavailable": {
        "rows": lambda: (
            _batch_row(),
            _run_row(snapshot=SNAPSHOT_WRONG_BATCH),
            _record_row(digest=DIGEST_WRONG_BATCH),
        ),
        "overrides": {"expected_input_digest": DIGEST_WRONG_BATCH},
        "reason": "CONTEXT_UNAVAILABLE",
        "source_reason": "",
        "context_reasons": ["snapshot_batch_mismatch"],
        "g1_calls": 1,
    },
    "subject_incomplete": {
        "rows": lambda: (_batch_row(), _run_row(), _record_row()),
        "overrides": {"operation_discriminator": ""},
        "reason": "SUBJECT_UNAVAILABLE",
        "source_reason": "",
        "context_reasons": ["subject_incomplete"],
        # 步 0b 的结构守卫在**读来源之前**拦下空判别键 ⇒ G1 一次也不被调用。
        "g1_calls": 0,
    },
}


@pytest.mark.parametrize("tag", sorted(_B_CASES))
def test_b_rejection_never_enters_the_service(env: _Env, tag: str) -> None:
    case = _B_CASES[tag]
    _seed(env, *case["rows"]())
    ops_before = _ops(env)
    outcome = _bind(env, tag, **case["overrides"])
    assert isinstance(outcome, BindingBlocked), f"{tag} 应拒绝，实得 {outcome!r}"
    assert str(outcome.reason) == case["reason"]
    assert outcome.source_reason == case["source_reason"]
    assert list(outcome.context_reasons) == case["context_reasons"]
    assert not hasattr(outcome, "request")
    assert env.calls["service.new_sync"] == 0
    assert env.calls["service.replay"] == 0
    assert env.calls["g1.load_run_for_confirmation"] == case["g1_calls"]
    assert _ops(env) == ops_before == []
    assert env.write_spies() == {}
    assert env.target_state() == (0, 0, 0)


# ==================================================== 组 C：第二 Session 真实切针
def _seed_two_runs(env: _Env) -> BindingRequest:
    _seed(
        env,
        _batch_row(),
        _run_row(),
        _record_row(),
        _run_row(run_id=OTHER_RUN, snapshot=SNAPSHOT_RISK, is_current=False),
        _record_row(record_id="syn-m4d-rec-b", run_id=OTHER_RUN, digest=DIGEST_RISK),
    )
    return _ship(env)


def test_c_second_session_commit_switches_the_current_run(env: _Env) -> None:
    _seed_two_runs(env)
    _switch_current(env, RUN, OTHER_RUN)
    env.stage = "verify-switch"
    with env.session("verify-switch") as verifier:
        rows = env.pointers(verifier)
    assert rows == [
        {
            "judgment_run_id": OTHER_RUN,
            "input_digest": DIGEST_RISK,
            "status": "ok",
            "record_count": 1,
            "is_current": True,
        }
    ]
    assert env.writes("switch")["UPDATE"] == 2
    assert env.tx["switch"]["commit"] == 1


def test_c_wrapped_entry_rejects_after_the_switch_with_zero_increments(env: _Env) -> None:
    outcome = _seed_two_runs(env)
    _switch_current(env, RUN, OTHER_RUN)
    ops_before = _ops(env)
    report, pointer = _consume(
        env, "wrapped", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN)
    )
    assert str(report.status) == "NOT_SENT"
    assert report.error_code == Stage2Code.RUN_NO_CURRENT.value
    assert report.judgment_run_id == ""
    assert report.operation_key == ""
    assert report.receipt is None
    assert _pin(pointer) == (1, 0, 1, "RUN_IDENTITY_NOT_CURRENT")
    assert env.order["consume:wrapped"] > env.order["writer"]
    assert env.writes("consume:wrapped") == {}
    assert env.write_spies() == {}
    assert _ops(env) == ops_before == []
    assert env.target_state() == (0, 0, 0)
    assert env.calls["service.new_sync"] == 1


def test_c_unwrapped_control_binds_the_new_current_run(env: _Env) -> None:
    outcome = _seed_two_runs(env)
    _switch_current(env, RUN, OTHER_RUN)
    request = outcome.request
    report, _ = _consume(env, "control", request)
    assert str(report.status) == GATE_STATUS
    assert report.judgment_run_id == OTHER_RUN
    assert report.operation_key == op_key_of(request, OTHER_RUN)
    assert op_key_of(request, OTHER_RUN) != op_key_of(request, RUN)
    assert request.operation_discriminator == DISCRIMINATOR


# ==================================================== 组 D：同 id 摘要漂移
def test_d_wrapped_entry_rejects_same_id_digest_drift(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    _drift_digest(env)
    ops_before = _ops(env)
    report, pointer = _consume(
        env, "wrapped", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN)
    )
    assert str(report.status) == "NOT_SENT"
    assert report.error_code == Stage2Code.RUN_NO_CURRENT.value
    assert _pin(pointer) == (1, 0, 1, "RUN_IDENTITY_NOT_CURRENT")
    assert env.order["consume:wrapped"] > env.order["writer"]
    assert env.write_spies() == {}
    assert _ops(env) == ops_before == []
    assert env.target_state() == (0, 0, 0)


def test_d_control_still_binds_the_drifted_run(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    _drift_digest(env)
    report, _ = _consume(env, "control", outcome.request)
    assert str(report.status) == GATE_STATUS
    assert report.judgment_run_id == RUN
    assert report.operation_key == op_key_of(outcome.request, RUN)


def test_d_drift_evidence_uses_a_fresh_read_not_a_repeat_in_transaction(env: _Env) -> None:
    """新鲜会话确实读到漂移后的行；同事务重复读取只登记为观察限制，不当实时证据。"""
    outcome = _seed_and_ship(env)
    env.stage = "cache-t0"
    with env.session("cache") as cache:
        rows_t0 = env.pointers(cache)
        _drift_digest(env)
        env.stage = "cache-t1"
        rows_t1 = env.pointers(cache)
    env.stage = "fresh"
    with env.session("fresh") as fresh:
        rows_fresh = env.pointers(fresh)
    assert (
        outcome.request.requires_human_confirmation,
        outcome.request.human_confirmed,
        outcome.request.confirmation_ref,
    ) == (True, False, "")
    assert rows_t0[0]["input_digest"] == DIGEST_CLEAN
    assert rows_fresh == [
        {
            "judgment_run_id": RUN,
            "input_digest": DIGEST_RISK,
            "status": "ok",
            "record_count": 1,
            "is_current": True,
        }
    ]
    assert (rows_t1[0]["input_digest"] == DIGEST_CLEAN) or (rows_t1 == rows_fresh)


# ==================================================== 组 E：历史终态 fixture
def test_e_matching_identity_returns_the_l1_receipt_before_the_gate(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    request = outcome.request
    operation_key = _preset_history(env, request)
    digest = build_payload_digest(
        build_payload_snapshot(dict(request.values)).encode("utf-8"), request.mapping_version
    )
    ops_before = _ops(env)
    report, pointer = _consume(env, "match", request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN))
    assert str(report.status) == "CONFIRMED_WRITTEN"
    assert report.operation_key == operation_key
    assert report.receipt is not None
    assert report.receipt.payload_digest == digest
    assert report.receipt.target_locator == "index:1"
    assert report.receipt.via == "append"
    assert ops_before[0]["confirmation_ref"] == FIXTURE_CONFIRMATION_REF
    assert _pin(pointer) == (1, 1, 0, "PIN_PASS")
    assert env.write_spies() == FIXTURE_WRITE_CALLS
    assert env.target_state() == (0, 0, 0)
    assert _ops(env) == ops_before


def test_e_identity_mismatch_rejects_before_the_l1_lookup(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    operation_key = _preset_history(env, outcome.request)
    report, pointer = _consume(
        env, "mismatch", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_RISK)
    )
    assert str(report.status) == "NOT_SENT"
    assert report.error_code == Stage2Code.RUN_NO_CURRENT.value
    assert report.receipt is None
    assert report.operation_key != operation_key
    assert _pin(pointer) == (1, 0, 1, "RUN_IDENTITY_NOT_CURRENT")
    assert env.write_spies() == FIXTURE_WRITE_CALLS
    assert _ops(env)[0]["operation_key"] == operation_key


def test_e_replay_skips_precheck_and_never_resends(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    operation_key = _preset_history(env, outcome.request)
    ops_before = _ops(env)
    service, pointer = _service(env, "replay")
    g1_before = env.calls["g1.load_run_for_confirmation"]
    env.stage = "replay"
    replayed = service.replay(operation_key)
    assert str(replayed.status) == "CONFIRMED_WRITTEN"
    assert replayed.receipt is not None
    assert replayed.receipt.payload_digest == ops_before[0]["payload_digest"]
    assert pointer is None
    assert env.calls["g1.load_run_for_confirmation"] == g1_before
    assert env.calls["service.replay"] == 1
    assert env.calls["service.new_sync"] == 0
    assert "judgment_run" not in env.touched("replay")
    assert env.write_spies() == FIXTURE_WRITE_CALLS
    assert env.adapter.row_count() == 0
    assert _ops(env) == ops_before


def test_e_l1_hit_does_not_widen_the_shipped_request(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    request = outcome.request
    _preset_history(env, request)
    report, _ = _consume(env, "match", request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN))
    assert str(report.status) == "CONFIRMED_WRITTEN"
    assert (request.requires_human_confirmation, request.human_confirmed) == (True, False)
    assert request.confirmation_ref == ""
    assert env.calls["service.new_sync"] == 1


# ==================================================== 组 F：口径负控与语义未放宽
def test_f_row_set_detects_a_change_that_counting_misses(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    operation_key = _preset_history(env, outcome.request)
    before = _ops(env)
    env.stage = "mutate_history"
    with env.session("mutator") as mutator:
        mutator.execute(
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == operation_key)
            .values(status=SyncStatus.SENT_RESULT_UNKNOWN.value)
        )
        mutator.commit()
    after = _ops(env)
    env.stage = "count_only"
    with env.session("counter") as counter:
        row_count = counter.execute(select(WpsSyncOperation.operation_key)).all()
    assert len(row_count) == len(before) == 1
    assert after != before
    assert [r["status"] for r in before] == [SyncStatus.CONFIRMED_WRITTEN.value]
    assert [r["status"] for r in after] == [SyncStatus.SENT_RESULT_UNKNOWN.value]


def test_f_repeated_blocked_consume_stays_zero_increment(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    first, _ = _consume(
        env, "repeat1", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN)
    )
    second, _ = _consume(
        env, "repeat2", outcome.request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN)
    )
    assert [str(first.status), str(second.status)] == [GATE_STATUS, GATE_STATUS]
    assert env.calls["service.new_sync"] == 2
    assert env.write_spies() == {}
    assert env.writes("consume:repeat1") == {} and env.writes("consume:repeat2") == {}
    assert _ops(env) == []
    assert env.target_state() == (0, 0, 0)


def test_f_consume_does_not_mutate_the_shipped_request(env: _Env) -> None:
    outcome = _seed_and_ship(env)
    request = outcome.request
    shipped_values = dict(request.values)
    report, _ = _consume(env, "wrapped", request, expected=BoundRunIdentity(RUN, DIGEST_CLEAN))
    assert str(report.status) == GATE_STATUS
    assert dict(request.values) == shipped_values == VALUES
    assert request.operation_discriminator == DISCRIMINATOR
    assert request.mapping_version == MAPPING_VERSION
    assert (
        request.requires_human_confirmation,
        request.human_confirmed,
        request.confirmation_ref,
    ) == (
        True,
        False,
        "",
    )
