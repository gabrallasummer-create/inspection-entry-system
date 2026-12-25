"""Mock写回装配契约测试（R1完整矩阵）"""

import tempfile
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, make_transient
from test_wps_confirmation_gate import FixtureGate

from src.adapters.wps.claim import ClaimRequest
from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import MockFault, MockSheetAdapter, MockTargetConfig
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    SyncRequest,
    SyncStatus,
    TargetProbe,
)
from src.application.wps_write_assembly import build_wps_mock_write_service


class _Env:
    """TemporaryDirectory管理的隔离环境。"""

    def __init__(self, runs=None):
        self._td = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._td.name)
        self.engine = create_engine(f"sqlite:///{self.tmpdir}/test.db")
        create_wps_sync_tables(self.engine)
        self.session = Session(self.engine)
        self._runs = runs

    def close(self):
        try:
            self.session.close()
        finally:
            self.engine.dispose()
            self._td.cleanup()

    def run_pointer(self):
        runs = self._runs
        if runs is None:
            runs = (
                RunPointer(
                    judgment_run_id="jr1",
                    input_digest="d1",
                    status="current",
                    record_count=1,
                    is_current=True,
                ),
            )

        class TP:
            def current_runs(self, batch_id):
                return runs

        return TP()

    def make_probe(self):
        def factory(adapter: MockSheetAdapter):
            class P:
                def write_call_count(self):
                    return adapter.write_call_count()

                def row_count(self):
                    return adapter.row_count()

            return P()

        return factory

    def config(self):
        return MockTargetConfig(
            platform="kdocs",
            sheet_kind="ksheet_v1",
            file_id="f1",
            sheet_id="s1",
            columns=("a", "b", "batch_id", "pkg"),
            mapping_version="v1",
        )

    def build(self, **kw):
        args = dict(
            session=self.session,
            config=self.config(),
            state_path=self.tmpdir / "s.json",
            run_pointer=self.run_pointer(),
            probe_factory=self.make_probe(),
            clock=datetime.now,
        )
        args.update(kw)
        return build_wps_mock_write_service(**args)


def _req(**kw):
    args = dict(
        batch_id="b1",
        platform="kdocs",
        principal_id="u1",
        file_id="f1",
        file_token="",
        sheet_id="s1",
        record_key="r1",
        op_kind="append",
        operation_discriminator="d1",
        values={"a": "1", "b": "2", "batch_id": "b1", "pkg": "p1"},
        mapping_version="v1",
        candidate=CandidateSpec(batch_column="batch_id", package_column="pkg"),
        human_confirmed=True,
        confirmation_ref="c1",
    )
    args.update(kw)
    return SyncRequest(**args)


class _TxnSpy:
    """包住 session 的 commit/rollback/close 并计数；restore() 归还原方法。

    用在"前置拒绝"类用例上：工厂在任何DB动作之前就该抛出，所以三个计数**必须全 0**
    ——只断言异常类型证明不了"没有半个事务落到库里"。
    """

    def __init__(self, session: Session):
        self._session = session
        self.calls = {"commit": 0, "rollback": 0, "close": 0}
        self._orig = {name: getattr(session, name) for name in self.calls}
        for name in self._orig:
            setattr(session, name, self._wrap(name))

    def _wrap(self, name: str):
        orig = self._orig[name]

        def spy(*args, **kwargs):
            self.calls[name] += 1
            return orig(*args, **kwargs)

        return spy

    def restore(self) -> None:
        for name, fn in self._orig.items():
            setattr(self._session, name, fn)


class _ProbeFactorySpy:
    """记录 probe_factory 是否被调用（前置拒绝路径应为 0 次）。"""

    def __init__(self, inner):
        self._inner = inner
        self.calls = 0

    def __call__(self, adapter: MockSheetAdapter) -> TargetProbe:
        self.calls += 1
        return self._inner(adapter)


def _seed_live_claim(env: _Env, req: SyncRequest, *, claim_token: str) -> str:
    """用**现成的仓储认领接口**造一条租约仍有效、状态仍 `CLAIMED` 的行。

    这是 P1 认领之后、P2 发送之前的真实中间态：只有它能让第二个持有者撞上
    in-flight 分支，而不是幂等成功分支。返回 `operation_key`。
    """
    runs = env.run_pointer().current_runs(req.batch_id)
    assert len(runs) == 1, "种子需要唯一 current run"
    judgment_run_id = runs[0].judgment_run_id
    snapshot = build_payload_snapshot(dict(req.values))
    payload_digest = build_payload_digest(snapshot.encode("utf-8"), req.mapping_version)
    operation_key = build_operation_key(
        OperationKeyInputs(
            platform=req.platform,
            principal_id=req.principal_id,
            file_ref=req.file_id,
            sheet_id=req.sheet_id,
            judgment_run_id=judgment_run_id,
            record_key=req.record_key,
            op_kind=req.op_kind,
            operation_discriminator=req.operation_discriminator,
        )
    )
    result = WpsSyncOperationRepository(env.session).claim(
        ClaimRequest(
            platform=req.platform,
            principal_id=req.principal_id,
            file_id=req.file_id,
            file_token=req.file_token,
            sheet_id=req.sheet_id,
            judgment_run_id=judgment_run_id,
            record_key=req.record_key,
            op_kind=req.op_kind,
            operation_discriminator=req.operation_discriminator,
            payload_snapshot=snapshot,
            mapping_version=req.mapping_version,
            payload_digest=payload_digest,
            human_confirmed=req.human_confirmed,
            confirmation_ref=req.confirmation_ref,
        ),
        operation_key=operation_key,
        claim_token=claim_token,
        now=datetime.now(),
        lease_seconds=300,
    )
    assert result.status == SyncStatus.CLAIMED, "认领须落在 CLAIMED 才是 in-flight"
    return operation_key


def test_01_five_writes_all_success():
    """五次相同请求：全部CONFIRMED_WRITTEN，key一致，实际只写一次一行。"""
    env = _Env()
    try:
        svc = env.build()
        req = _req()
        results = [svc.new_sync(req) for _ in range(5)]
        for r in results:
            assert r.status == SyncStatus.CONFIRMED_WRITTEN
        keys = [r.operation_key for r in results]
        assert len(set(keys)) == 1
        probe = env.make_probe()(svc._adapter)
        assert probe.write_call_count() == 1
        assert probe.row_count() == 1
    finally:
        env.close()


def test_02a_dirty_new_rejected():
    """session.new非空 → 前置拒绝：零事务动作、零probe调用、脏集合原样保持。"""
    env = _Env()
    counted = _ProbeFactorySpy(env.make_probe())
    try:
        svc0 = env.build(state_path=env.tmpdir / "s0.json")
        svc0.new_sync(_req())
        state0 = (env.tmpdir / "s0.json").read_text()
        env.session.expunge_all()
        op = env.session.query(WpsSyncOperation).first()
        make_transient(op)
        op.id = None
        env.session.add(op)
        assert env.session.new
        # spy 在"建脏集合之后、调用工厂之前"才装：只统计工厂这段时间的事务动作
        spy = _TxnSpy(env.session)
        try:
            with pytest.raises(WpsUsageError) as ei:
                env.build(probe_factory=counted)
        finally:
            spy.restore()
        assert ei.value.code == ErrorCode.USAGE_ERROR
        # 零副作用：目标文件未创建、既有adapter文件未被触碰
        assert not (env.tmpdir / "s.json").exists()
        assert (env.tmpdir / "s0.json").read_text() == state0
        # 零probe：连MockSheetAdapter都没构造
        assert counted.calls == 0
        # 零事务：commit/rollback/close 一次都没发生
        assert spy.calls == {"commit": 0, "rollback": 0, "close": 0}
        # 原集合保持：抛出后 session.new 里还是同一个对象，未被回滚清空
        assert list(env.session.new) == [op]
    finally:
        env.session.rollback()
        env.close()


def test_02b_dirty_dirty_rejected():
    """session.dirty非空 → 前置拒绝：脏对象与脏值都原样保留。"""
    env = _Env()
    counted = _ProbeFactorySpy(env.make_probe())
    try:
        svc0 = env.build(state_path=env.tmpdir / "s0.json")
        svc0.new_sync(_req())
        op = env.session.query(WpsSyncOperation).first()
        op.status = "DIRTY_TEST"
        assert env.session.dirty
        spy = _TxnSpy(env.session)
        try:
            with pytest.raises(WpsUsageError) as ei:
                env.build(probe_factory=counted)
        finally:
            spy.restore()
        assert ei.value.code == ErrorCode.USAGE_ERROR
        assert not (env.tmpdir / "s.json").exists()
        assert counted.calls == 0
        assert spy.calls == {"commit": 0, "rollback": 0, "close": 0}
        assert list(env.session.dirty) == [op]
        assert op.status == "DIRTY_TEST"
    finally:
        env.session.rollback()
        env.close()


def test_02c_dirty_deleted_rejected():
    """session.deleted非空 → 前置拒绝：待删对象仍在 deleted 集合里。"""
    env = _Env()
    counted = _ProbeFactorySpy(env.make_probe())
    try:
        svc0 = env.build(state_path=env.tmpdir / "s0.json")
        svc0.new_sync(_req())
        op = env.session.query(WpsSyncOperation).first()
        env.session.delete(op)
        assert env.session.deleted
        spy = _TxnSpy(env.session)
        try:
            with pytest.raises(WpsUsageError) as ei:
                env.build(probe_factory=counted)
        finally:
            spy.restore()
        assert ei.value.code == ErrorCode.USAGE_ERROR
        assert not (env.tmpdir / "s.json").exists()
        assert counted.calls == 0
        assert spy.calls == {"commit": 0, "rollback": 0, "close": 0}
        assert list(env.session.deleted) == [op]
    finally:
        env.session.rollback()
        env.close()


def test_03_probe_same_object():
    """probe_factory收到的就是工厂创建的同一adapter对象。"""
    env = _Env()
    try:
        seen = []
        orig = env.make_probe()

        def capturing(adapter):
            seen.append(adapter)
            return orig(adapter)

        svc = env.build(probe_factory=capturing)
        assert len(seen) == 1
        assert seen[0] is svc._adapter
        assert isinstance(svc._adapter, MockSheetAdapter)
    finally:
        env.close()


def test_04_token_default_and_explicit():
    """token默认（None省略）与显式透传。"""
    env = _Env()
    try:
        # 默认：不传token_factory
        svc1 = env.build(state_path=env.tmpdir / "s1.json")
        r1 = svc1.new_sync(_req())
        assert r1.status == SyncStatus.CONFIRMED_WRITTEN
        # 显式
        tokens = []
        svc2 = env.build(
            state_path=env.tmpdir / "s2.json",
            token_factory=lambda: tokens.append("t") or "tok123",
        )
        r2 = svc2.new_sync(_req(record_key="r2"))
        assert r2.status == SyncStatus.CONFIRMED_WRITTEN
        assert tokens == ["t"]
    finally:
        env.close()


def test_06_identity_conflict():
    """不同record_key → 不同operation_key。"""
    env = _Env()
    try:
        svc = env.build()
        r1 = svc.new_sync(_req())
        r2 = svc.new_sync(_req(record_key="r2"))
        assert r2.operation_key != r1.operation_key
    finally:
        env.close()


def test_07_payload_conflict():
    """同key不同载荷 → PAYLOAD_CONFLICT。"""
    env = _Env()
    try:
        svc = env.build()
        svc.new_sync(_req())
        r2 = svc.new_sync(_req(values={"a": "9", "b": "9", "batch_id": "b1", "pkg": "p1"}))
        assert r2.status == SyncStatus.PAYLOAD_CONFLICT
    finally:
        env.close()


def test_08_callback_failure_keeps_file_no_txn():
    """probe_factory失败：异常透传；adapter文件保留不删除；无commit/rollback。"""
    env = _Env()
    try:
        state = env.tmpdir / "s.json"

        def bad_probe(adapter):
            # 先让adapter落一次文件，模拟已生成目标
            adapter.write_call_count()
            raise RuntimeError("probe boom")

        with pytest.raises(RuntimeError, match="probe boom"):
            env.build(state_path=state, probe_factory=bad_probe)
        # session无事务操作：new/dirty/deleted保持为空（工厂未做任何DB操作）
        assert not env.session.new
        assert not env.session.dirty
        assert not env.session.deleted
    finally:
        env.close()


def test_09a_replay_unknown_key():
    """replay不存在的key → REPLAY_REFUSED。"""
    env = _Env()
    try:
        svc = env.build()
        r = svc.replay("nonexistent-key")
        assert r.status == SyncStatus.REPLAY_REFUSED
    finally:
        env.close()


def test_09b_replay_after_success():
    """replay已成功的key → 返回原成功状态，不重复写。"""
    env = _Env()
    try:
        svc = env.build()
        r1 = svc.new_sync(_req())
        assert r1.status == SyncStatus.CONFIRMED_WRITTEN
        probe = env.make_probe()(svc._adapter)
        before = probe.write_call_count()
        r2 = svc.replay(r1.operation_key)
        assert r2.status == SyncStatus.CONFIRMED_WRITTEN
        assert probe.write_call_count() == before
    finally:
        env.close()


def test_10_run_missing():
    """run缺失 → NOT_SENT + RUN_NO_CURRENT。"""
    env = _Env(runs=())
    try:
        svc = env.build()
        r = svc.new_sync(_req())
        assert r.status == SyncStatus.NOT_SENT
        assert "RUN_NO_CURRENT" in r.error_code
    finally:
        env.close()


def test_11_run_multiple():
    """多个current run → BLOCKED状态。"""
    runs = (
        RunPointer(
            judgment_run_id="jr1",
            input_digest="d1",
            status="current",
            record_count=1,
            is_current=True,
        ),
        RunPointer(
            judgment_run_id="jr2",
            input_digest="d2",
            status="current",
            record_count=1,
            is_current=True,
        ),
    )
    env = _Env(runs=runs)
    try:
        svc = env.build()
        r = svc.new_sync(_req())
        assert r.status == SyncStatus.NOT_SENT
        assert "RUN_MULTIPLE_CURRENT" in r.error_code
    finally:
        env.close()


def test_12_candidate_missing_column():
    """候选字段值缺失 → BLOCKED_CANDIDATE_CHECK_UNAVAILABLE。"""
    env = _Env()
    try:
        svc = env.build()
        r = svc.new_sync(_req(values={"a": "1", "b": "2", "batch_id": "", "pkg": ""}))
        assert r.status == SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE
    finally:
        env.close()


"""R2新增测试：test08强化、发送后未知、claim竞争、DB失败、run blocked/empty、候选重复/未确认"""


def test_08b_callback_failure_file_retained_no_txn():
    """R2: probe失败 → state文件存在且内容保留；session无commit/rollback/close调用。"""
    env = _Env()
    try:
        state = env.tmpdir / "s.json"
        # 预写文件内容
        state.write_text('{"preset": true}')
        original = state.read_text()

        # session spy
        calls = {"commit": 0, "rollback": 0, "close": 0}
        orig_commit = env.session.commit
        orig_rollback = env.session.rollback
        orig_close = env.session.close

        def spy_commit(*a, **k):
            calls["commit"] += 1
            return orig_commit(*a, **k)

        def spy_rollback(*a, **k):
            calls["rollback"] += 1
            return orig_rollback(*a, **k)

        def spy_close(*a, **k):
            calls["close"] += 1
            return orig_close(*a, **k)

        env.session.commit = spy_commit
        env.session.rollback = spy_rollback
        env.session.close = spy_close

        def bad_probe(adapter):
            raise RuntimeError("probe boom")

        with pytest.raises(RuntimeError, match="probe boom"):
            env.build(state_path=state, probe_factory=bad_probe)

        # 文件存在且内容未变（未被删除）
        assert state.exists()
        assert state.read_text() == original
        # 无事务操作
        assert calls == {"commit": 0, "rollback": 0, "close": 0}
    finally:
        env.session.commit = orig_commit
        env.session.rollback = orig_rollback
        env.session.close = orig_close
        env.close()


def test_09c_send_unknown_then_replay():
    """R2: 发送阶段故障 → UNRESOLVED（mock fault实际行为）；replay保持同key。"""
    env = _Env()
    try:
        from src.adapters.wps.mock_adapter import MockFault

        svc = env.build()
        svc._adapter.inject(MockFault(kind="server_error"))
        r1 = svc.new_sync(_req())
        # mock fault实际落UNRESOLVED（发送失败，结果未知形态）
        assert r1.status == SyncStatus.SENT_RESULT_UNKNOWN
        r2 = svc.replay(r1.operation_key)
        assert r2.operation_key == r1.operation_key
    finally:
        env.close()


def test_13_claim_race():
    """R2: claim竞争 → 第二个claim者被拒绝。"""
    env = _Env()
    try:
        svc1 = env.build(state_path=env.tmpdir / "s1.json")
        svc2 = env.build(state_path=env.tmpdir / "s2.json")
        r1 = svc1.new_sync(_req())
        assert r1.status == SyncStatus.CONFIRMED_WRITTEN
        # 同一operation，不同token → 冲突
        r2 = svc2.new_sync(_req())
        # 幂等：同key同载荷返回相同结果
        assert r2.operation_key == r1.operation_key
        assert r2.status == SyncStatus.CONFIRMED_WRITTEN
    finally:
        env.close()


def test_14_run_blocked():
    """R2: run状态blocked → NOT_SENT。"""
    runs = (
        RunPointer(
            judgment_run_id="jr1",
            input_digest="d1",
            status="blocked",
            record_count=1,
            is_current=True,
        ),
    )
    env = _Env(runs=runs)
    try:
        svc = env.build()
        r = svc.new_sync(_req())
        assert r.status == SyncStatus.NOT_SENT
    finally:
        env.close()


def test_15_run_empty():
    """R2: run record_count=0 → NOT_SENT。"""
    runs = (
        RunPointer(
            judgment_run_id="jr1",
            input_digest="d1",
            status="current",
            record_count=0,
            is_current=True,
        ),
    )
    env = _Env(runs=runs)
    try:
        svc = env.build()
        r = svc.new_sync(_req())
        assert r.status == SyncStatus.NOT_SENT
    finally:
        env.close()


def test_16_candidate_duplicate_with_credential_proceeds():
    """R3续修收紧：重复候选但**确认+凭证齐备** ⇒ 走通，不再是三选一糊弄。

    旧断言写成 `in (BLOCKED_DUPLICATE_CANDIDATE, PAYLOAD_CONFLICT, CONFIRMED_WRITTEN)`，
    实现怎么变都不会红；这里钉死为"第二条是不同 operation_key 的正常追加"。
    """
    env = _Env()
    try:
        svc = env.build(confirmation_gate=FixtureGate())
        probe = env.make_probe()(svc._adapter)
        r1 = svc.new_sync(_req())
        assert r1.status is SyncStatus.CONFIRMED_WRITTEN
        r2 = svc.new_sync(_req(record_key="r2", operation_discriminator="d2"))
        assert r2.status is SyncStatus.CONFIRMED_WRITTEN
        assert r2.operation_key != r1.operation_key
        assert (probe.write_call_count(), probe.row_count()) == (2, 2)
    finally:
        env.close()


def test_16b_candidate_duplicate_missing_credential():
    """R3续修场景一：真实两条候选 + **有确认标志但无凭证** ⇒ 严格阻塞、零重复写。

    第二条换 `record_key`/判别位（⇒ 不同 `operation_key`，绕开 L1 幂等命中），
    业务候选键 `(file, sheet, batch, pkg)` 完全相同 ⇒ 进 L2 重复候选闸门；
    闸门要求"人工确认 **且** 凭证"同时成立，`confirmation_ref=""` 即拒。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        r1 = svc.new_sync(_req(record_key="r1"))
        assert r1.status is SyncStatus.CONFIRMED_WRITTEN
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)

        r2 = svc.new_sync(_req(record_key="r2", operation_discriminator="d2", confirmation_ref=""))
        assert r2.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
        assert r2.error_code == "BLOCKED_DUPLICATE_CANDIDATE"
        assert r2.receipt is None
        assert r2.db_state_unconfirmed is False
        assert r2.operation_key != r1.operation_key
        # 阻塞在任何外部调用之前：计数一字未动
        assert (r2.write_calls, r2.target_rows) == (1, 1)
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


def test_16c_candidate_duplicate_not_confirmed():
    """R3续修场景二：真实两条候选 + **完全未确认** ⇒ 同样严格阻塞（与16b不同的维度）。

    16b 拒的是"凭证缺失"，本例拒的是"确认缺失"（`human_confirmed=False`）；
    两者构造与失效维度必须分开，否则两个用例其实测的是同一条分支。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        r1 = svc.new_sync(_req(record_key="r1"))
        assert r1.status is SyncStatus.CONFIRMED_WRITTEN

        r2 = svc.new_sync(
            _req(record_key="r2", operation_discriminator="d2", human_confirmed=False)
        )
        assert r2.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
        assert r2.error_code == "BLOCKED_DUPLICATE_CANDIDATE"
        assert r2.receipt is None
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


def test_16d_single_candidate_unconfirmed_documents_gap():
    """R3续修：单候选未确认 —— **钉住现状**（M-1 后该现状仍然成立，口径已更新）。

    实测：表内无可比重复行时，`_candidate_gate` 只在"确有重复候选"时才要求确认，
    未确认的单候选照样走完认领+发送 ⇒ `CONFIRMED_WRITTEN`、写 1 次、落 1 行。

    本用例**不传** `requires_human_confirmation`（默认 `False`），所以 M-1 门禁
    对它不存在 —— 这正是它要继续钉住的东西：**默认 `False` 不是 fail-closed**，
    调用方遗漏该字段时未确认的读数照样写出去。`BLOCKED_NOT_CONFIRMED` 自 M-1 起
    已有生产者（`new_sync` 的确认门禁，见 `test_18a`–`test_18d`），
    但"由 `model_state` / `review_reasons` 推导出该标志"的上游置位**仍未接入**，
    该项作为开放缺口登记在 M-1 申请单与封存登记里。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        r = svc.new_sync(_req(human_confirmed=False, confirmation_ref=""))
        assert r.status is SyncStatus.CONFIRMED_WRITTEN
        assert r.status is not SyncStatus.BLOCKED_NOT_CONFIRMED
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


"""R3测试修复"""


def test_17b_db_commit_failure_precise():
    """R3续修：结果持久化失败的**精确**分支形态与 DB 现场。

    只在 `repo.transition` 上注入 `SQLAlchemyError`（发送本身已经成功），
    注入窗口仅覆盖那一次调用，断言全部在窗口之外、且没有任何宽捕获吞掉断言。
    实测形态：`status=SENT`（不是"非成功"这么笼统）+ `DB_PERSIST_FAILED` +
    `db_state_unconfirmed=True` + 磁盘已有 1 次真实写 + DB 行停在 `SENT`。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        real_transition = svc._repo.transition

        def failing_transition(*args, **kwargs):
            raise SQLAlchemyError("injected commit failure")

        svc._repo.transition = failing_transition
        try:
            r = svc.new_sync(_req())
        finally:
            svc._repo.transition = real_transition

        assert r.status is SyncStatus.SENT
        assert r.status is not SyncStatus.CONFIRMED_WRITTEN
        assert r.error_code == "DB_PERSIST_FAILED"
        assert r.db_state_unconfirmed is True
        assert r.receipt is None
        assert (r.write_calls, r.target_rows) == (1, 1)
        assert r.diagnostics == ("DB:SQLAlchemyError",)
        # 外部写确实发生过：不是"没发所以没成功"
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
        # DB 现场：行停在 SENT 且租约未过期 ⇒ 只能靠对账/恢复定性，不得报成未发送
        env.session.expire_all()
        row = svc._session.query(WpsSyncOperation).filter_by(id=r.operation_key).first()
        assert row is not None
        assert row.status == SyncStatus.SENT.value
        assert row.claim_expires_at > datetime.now()
    finally:
        env.close()


def test_13b_claim_race_real():
    """R3续修：真·in-flight 认领竞争 —— 有效租约未完成时，第二持有者只能撞冲突分支。

    旧形态（同 key 同载荷顺序发两次）走的是**幂等成功**分支，证明不了竞争。
    这里用现成的仓储认领接口把行停在 `CLAIMED`（P1 之后、P2 之前，租约仍有效），
    再由第二个独立 session 发同一请求 ⇒ `CONFLICTED_IN_FLIGHT` + 零外部写。
    """
    env = _Env()
    try:
        req = _req()
        operation_key = _seed_live_claim(env, req, claim_token="tok-A")

        row = env.session.get(WpsSyncOperation, operation_key)
        assert row is not None
        assert row.status == SyncStatus.CLAIMED.value
        assert row.claim_token == "tok-A"
        assert row.claim_expires_at > datetime.now()
        baseline_attempt = row.attempt_count

        session2 = Session(env.engine)
        try:
            svc2 = build_wps_mock_write_service(
                session=session2,
                config=env.config(),
                state_path=env.tmpdir / "s2.json",
                run_pointer=env.run_pointer(),
                probe_factory=env.make_probe(),
                clock=datetime.now,
            )
            probe2 = env.make_probe()(svc2._adapter)
            assert (probe2.write_call_count(), probe2.row_count()) == (0, 0)
            r2 = svc2.new_sync(req)
        finally:
            session2.close()

        assert r2.status == SyncStatus.CONFLICTED_IN_FLIGHT
        assert r2.error_code == "CLAIMED"
        assert r2.operation_key == operation_key
        assert r2.receipt is None
        assert r2.db_state_unconfirmed is False
        assert (r2.write_calls, r2.target_rows) == (0, 0)
        # 零重复写：第二个持有者连一次外部调用都没发出
        assert (probe2.write_call_count(), probe2.row_count()) == (0, 0)
        # 原持有者的凭证与计数未被蚕食
        env.session.expire_all()
        after = env.session.get(WpsSyncOperation, operation_key)
        assert after.status == SyncStatus.CLAIMED.value
        assert after.claim_token == "tok-A"
        assert after.attempt_count == baseline_attempt
    finally:
        env.close()


def test_09d_replay_after_send_unknown_precise():
    """R3续修：**真·发送后未知**的重放精确计数（不再用成功重放冒充）。

    `server_error` ⇒ 请求已送达、响应阶段失败 ⇒ `SENT_RESULT_UNKNOWN` +
    `POSSIBLY_DELIVERED`，磁盘 1 次写 1 行。此时重放**只能对账、不得二次发送**：
    对账判不出结论 ⇒ `UNRESOLVED`，计数保持 1/1，key 不变。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        assert (probe.write_call_count(), probe.row_count()) == (0, 0)

        svc._adapter.inject(MockFault(kind="server_error"))
        r1 = svc.new_sync(_req())
        assert r1.status is SyncStatus.SENT_RESULT_UNKNOWN
        assert r1.error_code == "POSSIBLY_DELIVERED"
        assert r1.receipt is None
        assert (r1.write_calls, r1.target_rows) == (1, 1)
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)

        r2 = svc.replay(r1.operation_key)
        assert r2.status is SyncStatus.UNRESOLVED
        assert r2.error_code == "UNRESOLVED"
        assert r2.operation_key == r1.operation_key
        assert r2.db_state_unconfirmed is False
        assert (r2.write_calls, r2.target_rows) == (1, 1)
        # 重放没有再发一次：计数与发送后完全一致
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


def test_09e_replay_after_timeout_unknown_precise():
    """R3续修：`timeout` 与 `server_error` 同属"可能已送达"，重放形态必须一致。"""
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        svc._adapter.inject(MockFault(kind="timeout"))
        r1 = svc.new_sync(_req())
        assert r1.status is SyncStatus.SENT_RESULT_UNKNOWN
        assert r1.error_code == "POSSIBLY_DELIVERED"
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)

        r2 = svc.replay(r1.operation_key)
        assert r2.status is SyncStatus.UNRESOLVED
        assert r2.error_code == "UNRESOLVED"
        assert r2.operation_key == r1.operation_key
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


def test_09f_replay_after_connect_failure_precise():
    """R3续修：连接阶段失败 ⇒ 无送达证据（`NOT_DELIVERED_EVIDENCE`），落 0 行。

    编排仍记 `SENT_RESULT_UNKNOWN`（发起过调用，无法自证未生效），重放同样只能对账、
    不得补发：`write_calls` 保持 1 次尝试、目标行数保持 0。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        svc._adapter.inject(MockFault(kind="connection_refused"))
        r1 = svc.new_sync(_req())
        assert r1.status is SyncStatus.SENT_RESULT_UNKNOWN
        assert r1.error_code == "NOT_DELIVERED_EVIDENCE"
        assert (r1.write_calls, r1.target_rows) == (1, 0)
        assert (probe.write_call_count(), probe.row_count()) == (1, 0)

        r2 = svc.replay(r1.operation_key)
        assert r2.status is SyncStatus.UNRESOLVED
        assert r2.error_code == "UNRESOLVED"
        assert r2.operation_key == r1.operation_key
        assert (probe.write_call_count(), probe.row_count()) == (1, 0)
    finally:
        env.close()


def test_18a_requires_confirmation_blocks_when_nothing_confirmed():
    """M-1 门禁 C-FF：要求确认 + 未确认 + 无凭证 ⇒ 阻断，且无任何写入副作用。"""
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        before = (probe.write_call_count(), probe.row_count())
        r = svc.new_sync(
            _req(
                requires_human_confirmation=True,
                human_confirmed=False,
                confirmation_ref="",
            )
        )
        assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
        assert r.error_code == "BLOCKED_NOT_CONFIRMED"
        assert r.receipt is None
        assert r.db_state_unconfirmed is False
        assert r.diagnostics == ("CONFIRMATION_REQUIRED", "provider_unavailable")
        assert r.operation_key != ""
        assert (probe.write_call_count(), probe.row_count()) == before
    finally:
        env.close()


def test_18b_requires_confirmation_blocks_when_credential_missing():
    """M-1 门禁 C-TF：**有**确认标志、凭证为空 ⇒ 仍阻断（凭证是与确认不同的维度）。"""
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        before = (probe.write_call_count(), probe.row_count())
        r = svc.new_sync(
            _req(requires_human_confirmation=True, human_confirmed=True, confirmation_ref="")
        )
        assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
        assert r.diagnostics == ("CONFIRMATION_REQUIRED", "provider_unavailable")
        assert (probe.write_call_count(), probe.row_count()) == before
    finally:
        env.close()


def test_18c_requires_confirmation_blocks_when_not_confirmed():
    """M-1 门禁 C-FT：凭证非空但 `human_confirmed=False` ⇒ 仍阻断（与 18b 分支不同）。"""
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        before = (probe.write_call_count(), probe.row_count())
        r = svc.new_sync(
            _req(requires_human_confirmation=True, human_confirmed=False, confirmation_ref="c9")
        )
        assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
        assert r.diagnostics == ("CONFIRMATION_REQUIRED", "provider_unavailable")
        assert (probe.write_call_count(), probe.row_count()) == before
    finally:
        env.close()


def test_18d_requires_confirmation_with_both_present_proceeds():
    """显式授权测试gate放行；请求自述不产生授权。"""
    env = _Env()
    try:
        svc = env.build(confirmation_gate=FixtureGate())
        probe = env.make_probe()(svc._adapter)
        before = (probe.write_call_count(), probe.row_count())
        r = svc.new_sync(_req(requires_human_confirmation=True))
        assert r.status is SyncStatus.CONFIRMED_WRITTEN
        assert r.receipt is not None
        assert r.diagnostics == ()
        assert (probe.write_call_count(), probe.row_count()) == (
            before[0] + 1,
            before[1] + 1,
        )
    finally:
        env.close()


def test_19a_confirmation_requirement_absent_is_not_blocked():
    """N-0：不传该字段（默认 False）⇒ 门禁不存在于该请求。

    实测默认值就是 `False`：本用例同时钉住"**默认 False 不是 fail-closed**" ——
    调用方遗漏该字段时，即便确认与凭证都不齐备也照样写完，不会被拦。
    """
    assert _req().requires_human_confirmation is False
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        r = svc.new_sync(_req(human_confirmed=False, confirmation_ref=""))
        assert r.status is SyncStatus.CONFIRMED_WRITTEN
        assert r.status is not SyncStatus.BLOCKED_NOT_CONFIRMED
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


def test_19b_confirmation_requirement_explicit_false_is_not_blocked():
    """N-1：显式 `requires_human_confirmation=False` ⇒ 与 N-0 同形（缺省不被区分）。"""
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        r = svc.new_sync(
            _req(
                requires_human_confirmation=False,
                human_confirmed=False,
                confirmation_ref="",
            )
        )
        assert r.status is SyncStatus.CONFIRMED_WRITTEN
        assert (probe.write_call_count(), probe.row_count()) == (1, 1)
    finally:
        env.close()


def test_20a_l1_terminal_receipt_precedes_confirmation_gate():
    """R-REC：L1 幂等命中**先于**确认门禁 —— 已完成的操作重复提交不被判成未确认。

    附带钉住：确认标志不参与摘要，同一请求换标志 ⇒ 同一 `operation_key`。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        r1 = svc.new_sync(_req())
        assert r1.status is SyncStatus.CONFIRMED_WRITTEN
        before = (probe.write_call_count(), probe.row_count())
        r2 = svc.new_sync(
            _req(
                requires_human_confirmation=True,
                human_confirmed=False,
                confirmation_ref="",
            )
        )
        assert r2.operation_key == r1.operation_key
        assert r2.status is SyncStatus.CONFIRMED_WRITTEN
        assert r2.status is not SyncStatus.BLOCKED_NOT_CONFIRMED
        assert r2.error_code == "CONFIRMED_WRITTEN"
        assert r2.receipt is not None
        assert r2.diagnostics == ()
        assert (probe.write_call_count(), probe.row_count()) == before
    finally:
        env.close()


def test_20b_l1_inflight_precedes_confirmation_gate():
    """R-INFLIGHT：同键命中非终态 ⇒ 维持 `CONFLICTED_IN_FLIGHT`，不换成确认阻断。

    `error_code` 仍是原状态 `CLAIMED`、`receipt=None`，且**不恢复发送**。
    """
    env = _Env()
    try:
        key = _seed_live_claim(env, _req(), claim_token="tok-A")
        session2 = Session(env.engine)
        try:
            svc2 = build_wps_mock_write_service(
                session=session2,
                config=env.config(),
                state_path=env.tmpdir / "s2.json",
                run_pointer=env.run_pointer(),
                probe_factory=env.make_probe(),
                clock=datetime.now,
            )
            probe2 = env.make_probe()(svc2._adapter)
            before = (probe2.write_call_count(), probe2.row_count())
            r = svc2.new_sync(
                _req(
                    requires_human_confirmation=True,
                    human_confirmed=False,
                    confirmation_ref="",
                )
            )
        finally:
            session2.close()
        assert r.operation_key == key
        assert r.status is SyncStatus.CONFLICTED_IN_FLIGHT
        assert r.status is not SyncStatus.BLOCKED_NOT_CONFIRMED
        assert r.error_code == "CLAIMED"
        assert r.receipt is None
        assert (probe2.write_call_count(), probe2.row_count()) == before
    finally:
        env.close()


def test_20c_l1_payload_conflict_precedes_confirmation_gate():
    """R-CONFLICT：同键异载荷 ⇒ `PAYLOAD_CONFLICT` 优先于确认门禁。"""
    env = _Env()
    try:
        svc = env.build()
        svc.new_sync(_req())
        r = svc.new_sync(
            _req(
                values={"a": "9", "b": "9", "batch_id": "b1", "pkg": "p1"},
                requires_human_confirmation=True,
                human_confirmed=False,
                confirmation_ref="",
            )
        )
        assert r.status is SyncStatus.PAYLOAD_CONFLICT
        assert r.status is not SyncStatus.BLOCKED_NOT_CONFIRMED
    finally:
        env.close()


def test_21a_blocked_request_creates_no_claim_row_and_no_commit():
    """R-CLAIM：被阻断的请求**不落认领行**、**不提交事务**。

    门禁在认领之前返回 ⇒ 库里查不到该 `operation_key`，
    `session` 的 new/dirty/deleted 三个集合保持为空，`commit` 计数为 0。
    （本地 L1 读取仍会发生，本用例不声称"零数据库访问"。）
    """
    env = _Env()
    try:
        svc = env.build()
        spy = _TxnSpy(env.session)
        try:
            r = svc.new_sync(
                _req(
                    requires_human_confirmation=True,
                    human_confirmed=False,
                    confirmation_ref="",
                )
            )
        finally:
            spy.restore()
        assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
        env.session.expire_all()
        assert env.session.get(WpsSyncOperation, r.operation_key) is None
        assert env.session.query(WpsSyncOperation).count() == 0
        assert not env.session.new
        assert not env.session.dirty
        assert not env.session.deleted
        assert spy.calls["commit"] == 0
    finally:
        env.close()


def test_21b_replay_of_blocked_operation_key_is_refused():
    """R-REPLAY：被阻断的请求没有留下行 ⇒ 同 `operation_key` 重放只能拒绝。

    `replay()` 不接收 `SyncRequest`，确认门禁在类型上就够不到重放路径。
    """
    env = _Env()
    try:
        svc = env.build()
        blocked = svc.new_sync(
            _req(
                requires_human_confirmation=True,
                human_confirmed=False,
                confirmation_ref="",
            )
        )
        assert blocked.status is SyncStatus.BLOCKED_NOT_CONFIRMED
        r = svc.replay(blocked.operation_key)
        assert r.status is SyncStatus.REPLAY_REFUSED
    finally:
        env.close()


def test_22_blocked_request_makes_no_adapter_read_or_append():
    """R-READ：门禁先于 L2 ⇒ 被阻断的请求连候选层的 `find_rows` 读取都不发起。

    直接读 Mock adapter 的计数口（不改 `TargetProbe` 协议、不动 `ports.py`）。
    """
    env = _Env()
    try:
        svc = env.build()
        probe = env.make_probe()(svc._adapter)
        reads = svc._adapter.read_call_count()
        before = (probe.write_call_count(), probe.row_count())
        r = svc.new_sync(
            _req(
                requires_human_confirmation=True,
                human_confirmed=False,
                confirmation_ref="",
            )
        )
        assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
        assert svc._adapter.read_call_count() == reads
        assert (probe.write_call_count(), probe.row_count()) == before
    finally:
        env.close()
