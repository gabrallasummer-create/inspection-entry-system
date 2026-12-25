"""M4-a 消费时运行身份检查：`ConsumptionRunPinnedPointer` 契约件。

分组对照 Codex 审核 v1 第 7 条 a–i（组名 → 本件测试名前缀）：

* a 身份分别不符（只换 id／只换摘要／两者都换）⇒ `test_a*`
* b 0 条／多条 current 夹非 current 行：不折叠、保序、不重选 ⇒ `test_b*`
* c blocked／空记录 × 身份匹配／不符（含 blocked 且 count==0）⇒ `test_c*`
* d 身份不符 × L1 三种命中形态：新入口先 `RUN_NO_CURRENT`、零增量 ⇒ `test_d*`
* e 身份匹配时 L1 三种保持 ⇒ `test_e*`
* f P1.5 第二次读取：换 id／同 id 换摘要／变多条 ⇒ `test_f*`
* g `replay` 不读指针 ⇒ `test_g*`
* h 构造与 `batch_id` 类型格式、初始／异常／累计计数、快照独立 ⇒ `test_h*`
* i 每合法调用 `inner` 恰一次、不重查、不缓存、不改 rows ⇒ `test_i*`
* j （静态）模块源码无 IO 与服务／认领耦合 ⇒ `test_j*`
* s 服务级 P0 交叉（0／多 current、blocked×count0、空化即 `RUN_NO_CURRENT`）⇒ `test_s*`

**形态注明**：走通认领与发送的用例用手写 `SyncRequest`，`requires_human_confirmation` 取
dataclass 缺省 `False`（`wps_sync_service.py:209`），因此 M-1 确认门禁（`:370-383`）不触发。
M-3 装配工厂出厂件恒 `(True, False, "")`，在同一服务上会被 M-1 阻断：本件**不**声称 M-3 出厂件
能成功发送，两者形态区别就在这一位标志上。

服务级用例只用离线 mock（`MockSheetAdapter` + `tmp_path` 下临时 sqlite），观察窗口在**装载／
提交完成之后**才取基线，用前后差值证明零认领尝试、零目标读写、零发送。P0 之前不读目标，
所以 P0 拒绝类断言「读／写／行数」三项差值全等；走到 P1.5 的用例只断言「写次数与行数」为 0
（L2 候选门禁在认领**之前**已经读过一次目标，那是既有行为，不在本件收紧）。夹具只写
`tmp_path`，不碰真实 WPS、凭据或生产库。

节点数不锁死：本件按合同行为清单写，实际节点数以收集结果为准，不以任何历史数字为目标。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import WpsSyncOperation, create_wps_sync_tables
from src.application.wps_consumption_run_binding import (
    BoundRunIdentity,
    ConsumptionRunPinnedPointer,
    PinObservation,
)
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    SyncRequest,
    WpsSyncService,
)

T0 = datetime(2026, 10, 9, 5, 0, 0)
LEASE_SECONDS = 30
FILE_ID = "file-aaa"
SHEET_ID = "sheet-1"
MAP_VERSION = "map-v1"
BATCH_ID = "batch-1"
RECONCILE_KEY_COLUMN = "记录键"
VALUES = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}
VALUES_OTHER = {"批号": "B1", "包号": "P1", "粒径": "99.9", "记录键": "rec-1"}
COLUMNS = ("包号", "批号", "粒径", "记录键")

#: 摘要取「恰 64 位小写十六进制」形态：`BoundRunIdentity` 构造期只认这个形状。
DIGEST_A = "a1" * 32
DIGEST_B = "b2" * 32

NOT_READ = "PIN_NOT_READ"
PASS = "PIN_PASS"
SHAPE = "PIN_POINTER_SHAPE_NOT_SINGLE"
BUSINESS = "PIN_BUSINESS_PASSTHROUGH"
IDENTITY_NOT_CURRENT = "RUN_IDENTITY_NOT_CURRENT"
INNER_ERROR = "PIN_INNER_ERROR"


# --------------------------------------------------------------------- 夹具
class _FakePointer:
    """可编程 `RunPointerSource`：本次读取返回 `.rows`，只累计调用次数。"""

    def __init__(self, rows: tuple[RunPointer, ...] = ()) -> None:
        self.rows = rows
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self.rows


class _SwitchPointer:
    """第 1 次读取返回 `.first`，其后都返回 `.second`（制造「发送前翻针」）。"""

    def __init__(self, first: tuple[RunPointer, ...], second: tuple[RunPointer, ...]) -> None:
        self.first = first
        self.second = second
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self.first if self.calls == 1 else self.second


class _FaultPointer:
    """每次读取都抛同一个异常对象：钉住「原对象、原类型、不吞、不重试」。"""

    def __init__(self, fault: BaseException) -> None:
        self.fault = fault
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        raise self.fault


class _NoMethod:
    """没有 `current_runs` 的内层，供构造期可调用性守卫用例。"""


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService


def _run(
    run_id: str = "run-1",
    digest: str = DIGEST_A,
    status: str = "active",
    record_count: int = 1,
    is_current: bool = True,
) -> RunPointer:
    return RunPointer(run_id, digest, status, record_count, is_current)


def _identity(run_id: str = "run-1", digest: str = DIGEST_A) -> BoundRunIdentity:
    return BoundRunIdentity(run_id, digest)


def _wrap(
    inner: object, run_id: str = "run-1", digest: str = DIGEST_A
) -> ConsumptionRunPinnedPointer:
    return ConsumptionRunPinnedPointer(inner, expected=_identity(run_id, digest))


def _build(tmp_path: Path, run_pointer: object, *, db: str = "wps.sqlite") -> _Env:
    engine = create_engine(f"sqlite:///{tmp_path / db}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    adapter = MockSheetAdapter(
        MockTargetConfig(
            platform="kdocs",
            sheet_kind="ksheet_v1",
            file_id=FILE_ID,
            sheet_id=SHEET_ID,
            columns=COLUMNS,
            mapping_version=MAP_VERSION,
        ),
        tmp_path / "target.json",
    )
    return _Env(
        session=session,
        adapter=adapter,
        service=_service(session, adapter, run_pointer),
    )


def _service(session: Session, adapter: MockSheetAdapter, run_pointer: object) -> WpsSyncService:
    """在同一 session／adapter／临时库上再挂一个服务：注入件与未注入件才能共用现场做对照。"""
    return WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=run_pointer,
        probe=adapter,
        clock=lambda: T0,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )


def _request(values: dict[str, str] | None = None) -> SyncRequest:
    return SyncRequest(
        batch_id=BATCH_ID,
        platform="kdocs",
        principal_id="tenant-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key="rec-1",
        op_kind="append",
        operation_discriminator="",
        values=dict(VALUES if values is None else values),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
    )


def _claim_rows(session: Session) -> int:
    return int(session.scalar(select(func.count()).select_from(WpsSyncOperation)) or 0)


def _target_state(adapter: MockSheetAdapter) -> tuple[int, int, int]:
    """(读次数, 写次数, 目标行数)：P0 拒绝类用例要求三项差值全等。"""
    return (adapter.read_call_count(), adapter.write_call_count(), adapter.row_count())


def _sent_state(adapter: MockSheetAdapter) -> tuple[int, int]:
    """(写次数, 目标行数)：走到 P1.5 的用例只断言「没发送」。"""
    return (adapter.write_call_count(), adapter.row_count())


def _obs(wrapper: ConsumptionRunPinnedPointer) -> tuple[int, int, int, str]:
    obs = wrapper.observation
    return (obs.invocations, obs.pass_through, obs.mismatch, obs.last_reason)


def _seed_inflight(tmp_path: Path) -> _Env:
    """留下**一条** `CLAIMED` 进行中行（键取 run-1）：P0 放行、P1.5 翻针拒绝。"""
    env = _build(tmp_path, _SwitchPointer((_run("run-1", DIGEST_A),), (_run("run-2", DIGEST_A),)))
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_POINTER_CHANGED"
    assert _claim_rows(env.session) == 1
    return env


# --------------------------------------------------------- 组 a：身份分别不符
def test_a1_only_run_id_differs_empties_pointer() -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    wrapper = _wrap(inner, run_id="run-2")
    assert wrapper.current_runs(BATCH_ID) == ()
    assert _obs(wrapper) == (1, 0, 1, IDENTITY_NOT_CURRENT)


def test_a2_only_input_digest_differs_empties_pointer() -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B),))
    wrapper = _wrap(inner, run_id="run-1")
    assert wrapper.current_runs(BATCH_ID) == ()
    assert _obs(wrapper) == (1, 0, 1, IDENTITY_NOT_CURRENT)


def test_a3_both_identity_parts_differ_empties_pointer() -> None:
    inner = _FakePointer((_run("run-9", DIGEST_B),))
    wrapper = _wrap(inner, run_id="run-1")
    assert wrapper.current_runs(BATCH_ID) == ()
    assert _obs(wrapper) == (1, 0, 1, IDENTITY_NOT_CURRENT)


def test_a4_identical_id_and_digest_passes_through() -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    wrapper = _wrap(inner)
    assert wrapper.current_runs(BATCH_ID) is inner.rows
    assert _obs(wrapper) == (1, 1, 0, PASS)


# ------------------------------------------------ 组 b：0／多 current 不折叠、保序
def test_b1_zero_current_returns_original_rows_not_empty_tuple() -> None:
    rows = (_run(is_current=False), _run("run-2", is_current=False))
    inner = _FakePointer(rows)
    wrapper = _wrap(inner, run_id="run-1", digest=DIGEST_B)
    result = wrapper.current_runs(BATCH_ID)
    assert len(result) == 2
    assert all(a is b for a, b in zip(result, rows, strict=True))
    assert _obs(wrapper) == (1, 1, 0, SHAPE)


def test_b2_multiple_current_with_interleaved_non_current_keeps_order() -> None:
    rows = (
        _run("run-0", is_current=False),
        _run("run-1"),
        _run("run-2", is_current=False),
        _run("run-3"),
    )
    inner = _FakePointer(rows)
    wrapper = _wrap(inner, run_id="run-7", digest=DIGEST_B)
    result = wrapper.current_runs(BATCH_ID)
    assert result is rows
    assert [row.judgment_run_id for row in result] == ["run-0", "run-1", "run-2", "run-3"]
    assert _obs(wrapper) == (1, 1, 0, SHAPE)


def test_b3_three_current_is_not_folded_to_one() -> None:
    rows = (_run("run-1"), _run("run-2"), _run("run-3"))
    wrapper = _wrap(_FakePointer(rows), run_id="run-1")
    assert len(wrapper.current_runs(BATCH_ID)) == 3
    assert _obs(wrapper) == (1, 1, 0, SHAPE)


# --------------------------------------------- 组 c：blocked／空记录先透传（交叉优先级）
def test_c1_blocked_matching_identity_passes_through() -> None:
    rows = (_run(status="blocked"),)
    wrapper = _wrap(_FakePointer(rows))
    assert wrapper.current_runs(BATCH_ID) is rows
    assert _obs(wrapper) == (1, 1, 0, BUSINESS)


def test_c2_blocked_with_mismatched_identity_still_passes_through() -> None:
    rows = (_run("run-1", DIGEST_B, "blocked"),)
    wrapper = _wrap(_FakePointer(rows), run_id="run-1")
    assert wrapper.current_runs(BATCH_ID) is rows
    assert _obs(wrapper) == (1, 1, 0, BUSINESS)


def test_c3_zero_count_with_mismatched_identity_still_passes_through() -> None:
    rows = (_run("run-1", DIGEST_B, record_count=0),)
    wrapper = _wrap(_FakePointer(rows), run_id="run-1")
    assert wrapper.current_runs(BATCH_ID) is rows
    assert _obs(wrapper) == (1, 1, 0, BUSINESS)


def test_c4_blocked_and_zero_count_with_mismatch_passes_through() -> None:
    rows = (_run("run-1", DIGEST_B, "blocked", 0),)
    wrapper = _wrap(_FakePointer(rows), run_id="run-1")
    assert wrapper.current_runs(BATCH_ID) is rows
    assert _obs(wrapper) == (1, 1, 0, BUSINESS)


def test_c5_non_current_blocked_row_does_not_take_the_business_branch() -> None:
    """blocked 行没被标 current 时属于「形状不符」，不是「业务不可写」：诊断码不同。"""
    rows = (_run("run-1", DIGEST_A, "blocked", 1, False), _run("run-2"), _run("run-3"))
    wrapper = _wrap(_FakePointer(rows), run_id="run-9", digest=DIGEST_B)
    assert wrapper.current_runs(BATCH_ID) is rows
    assert _obs(wrapper) == (1, 1, 0, SHAPE)


# ------------------------------------------------------- 组 i：调用次数与不缓存
def test_i1_each_legal_call_invokes_inner_exactly_once() -> None:
    inner = _FakePointer((_run(),))
    wrapper = _wrap(inner)
    for _ in range(3):
        wrapper.current_runs(BATCH_ID)
    assert inner.calls == 3
    assert _obs(wrapper) == (3, 3, 0, PASS)


def test_i2_mismatch_does_not_cache_first_rows_across_reads() -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B),))
    wrapper = _wrap(inner, run_id="run-1")
    assert wrapper.current_runs(BATCH_ID) == ()
    inner.rows = (_run("run-1", DIGEST_A),)
    assert wrapper.current_runs(BATCH_ID) is inner.rows
    assert inner.calls == 2
    assert _obs(wrapper) == (2, 1, 1, PASS)


def test_i3_p0_and_p15_each_query_inner_once_without_cache(tmp_path: Path) -> None:
    """P0 与 P1.5 各读一次：`inner` 恰两次；第二次读到新 rows 才判翻针。"""
    inner = _SwitchPointer((_run("run-1", DIGEST_A),), (_run("run-2", DIGEST_A),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_POINTER_CHANGED"
    assert inner.calls == 2
    assert _obs(wrapper) == (2, 1, 1, IDENTITY_NOT_CURRENT)


# ----------------------------------------------------------- 组 h：守卫与观测
def test_h1_non_string_batch_id_raises_before_inner_and_keeps_counters() -> None:
    inner = _FakePointer((_run(),))
    wrapper = _wrap(inner)
    for bad in (None, 1, ["batch-1"]):
        with pytest.raises(TypeError):
            wrapper.current_runs(bad)
    assert inner.calls == 0
    assert _obs(wrapper) == (0, 0, 0, NOT_READ)


def test_h2_empty_batch_id_raises_valueerror_before_inner() -> None:
    inner = _FakePointer((_run(),))
    wrapper = _wrap(inner)
    with pytest.raises(ValueError):
        wrapper.current_runs("")
    assert inner.calls == 0
    assert _obs(wrapper) == (0, 0, 0, NOT_READ)


def test_h3_guard_messages_do_not_echo_the_rejected_value() -> None:
    wrapper = _wrap(_FakePointer((_run(),)))
    with pytest.raises(TypeError) as exc:
        wrapper.current_runs(None)
    assert "None" not in str(exc.value)
    with pytest.raises(ValueError) as empty_exc:
        wrapper.current_runs("")
    assert '""' not in str(empty_exc.value)


def test_h4_identity_guard_order_is_run_id_before_digest() -> None:
    with pytest.raises(TypeError) as exc:
        BoundRunIdentity(123, "not-hex")
    assert "judgment_run_id" in str(exc.value)
    with pytest.raises(ValueError) as empty_exc:
        BoundRunIdentity("", "not-hex")
    assert "judgment_run_id" in str(empty_exc.value)


def test_h5_digest_shape_accepts_only_64_lowercase_hex() -> None:
    for bad in ("", "a1" * 31, "a1" * 33, "A1" * 32, "g1" * 32, "a1" * 31 + "z"):
        with pytest.raises(ValueError):
            BoundRunIdentity("run-1", bad)
    with pytest.raises(TypeError) as exc:
        BoundRunIdentity("run-1", 1)
    assert "input_digest" in str(exc.value)
    assert BoundRunIdentity("run-1", DIGEST_A).input_digest == DIGEST_A


def test_h6_constructor_checks_expected_before_inner() -> None:
    with pytest.raises(TypeError) as exc:
        ConsumptionRunPinnedPointer(_NoMethod(), expected="run-1")
    assert "expected" in str(exc.value)
    inner = _FakePointer((_run(),))
    with pytest.raises(TypeError) as expected_exc:
        ConsumptionRunPinnedPointer(inner, expected=None)
    assert "expected" in str(expected_exc.value)
    assert inner.calls == 0


def test_h7_constructor_checks_inner_callability_without_calling_it() -> None:
    with pytest.raises(TypeError) as exc:
        ConsumptionRunPinnedPointer(_NoMethod(), expected=_identity())
    assert "current_runs" in str(exc.value)
    inner = _FakePointer((_run(),))
    ConsumptionRunPinnedPointer(inner, expected=_identity())
    assert inner.calls == 0


def test_h8_inner_fault_keeps_object_type_and_counts_only_invocation() -> None:
    fault = RuntimeError("inner exploded")
    inner = _FaultPointer(fault)
    wrapper = _wrap(inner)
    with pytest.raises(RuntimeError) as exc:
        wrapper.current_runs(BATCH_ID)
    assert exc.value is fault
    assert inner.calls == 1
    assert _obs(wrapper) == (1, 0, 0, INNER_ERROR)


def test_h9_counters_accumulate_across_mixed_read_kinds() -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B),))
    wrapper = _wrap(inner, run_id="run-1")
    wrapper.current_runs(BATCH_ID)
    inner.rows = (_run("run-1", DIGEST_A),)
    wrapper.current_runs(BATCH_ID)
    inner.rows = (_run("run-1"), _run("run-2"))
    wrapper.current_runs(BATCH_ID)
    assert _obs(wrapper) == (3, 2, 1, SHAPE)
    assert wrapper.observation.invocations == (
        wrapper.observation.pass_through + wrapper.observation.mismatch
    )


def test_h10_observation_is_a_fresh_frozen_snapshot_each_read() -> None:
    wrapper = _wrap(_FakePointer((_run(),)))
    first = wrapper.observation
    second = wrapper.observation
    assert isinstance(first, PinObservation)
    assert first is not second
    assert first == second
    assert (first.invocations, first.pass_through, first.mismatch) == (0, 0, 0)
    assert first.last_reason == NOT_READ
    wrapper.current_runs(BATCH_ID)
    assert wrapper.observation.invocations == 1
    assert first.invocations == 0


def test_h11_snapshot_has_no_row_values_or_identity_strings() -> None:
    inner = _FakePointer((_run("run-secret-id", DIGEST_A),))
    wrapper = _wrap(inner, run_id="run-other")
    wrapper.current_runs("batch-secret")
    text = repr(wrapper.observation)
    for leak in ("run-secret-id", "run-other", DIGEST_A, "batch-secret"):
        assert leak not in text


# ------------------------------- 组 j：静态源码面（读断言，不代表跑测覆盖运行时行为）
def test_j1_module_source_has_no_io_or_service_coupling() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "src/application/wps_consumption_run_binding.py").read_text(encoding="utf-8")
    code = text.split('"""', 2)[2]
    for forbidden in (
        "create_engine",
        "Session",
        "sqlite",
        "select(",
        "open(",
        "datetime",
        "socket",
        "subprocess",
        "threading",
        "WpsSyncService",
        "new_sync",
        "replay",
        "ClaimRequest",
        "mark_sent",
        "select_spec_version",
        "select_by_exact_version",
    ):
        assert forbidden not in code, forbidden
    assert "from src.application.wps_sync_service import" in code
    assert "__all__" in code


# -------------------------- 组 s：服务级 P0 交叉与前置拒绝（注入件 vs 旧入口）
def test_s1_matching_identity_reaches_terminal_write(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    env = _build(tmp_path, _wrap(inner, run_id="run-1"))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.judgment_run_id == "run-1"
    assert report.write_calls == 1
    assert _claim_rows(env.session) == 1
    assert env.adapter.row_count() == 1


def test_s2_mismatch_at_p0_is_run_no_current_with_zero_deltas(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    before_claims, before_target = _claim_rows(env.session), _target_state(env.adapter)
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_NO_CURRENT"
    assert report.judgment_run_id == ""
    assert report.write_calls == 0
    assert report.target_rows == 0
    assert _obs(wrapper) == (1, 0, 1, IDENTITY_NOT_CURRENT)
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target


def test_s3_blocked_with_mismatch_reports_run_blocked(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B, "blocked"),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_BLOCKED"
    assert report.judgment_run_id == "run-1"
    assert _obs(wrapper) == (1, 1, 0, BUSINESS)


def test_s4_blocked_and_zero_count_still_reports_run_blocked(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B, "blocked", 0),))
    env = _build(tmp_path, _wrap(inner, run_id="run-1"))
    assert env.service.new_sync(_request()).error_code == "RUN_BLOCKED"


def test_s5_zero_count_with_mismatch_reports_run_empty(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B, record_count=0),))
    env = _build(tmp_path, _wrap(inner, run_id="run-1"))
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_EMPTY"
    assert report.judgment_run_id == "run-1"


def test_s6_zero_current_passthrough_reaches_run_no_current(tmp_path: Path) -> None:
    inner = _FakePointer((_run(is_current=False),))
    wrapper = _wrap(inner, run_id="run-1", digest=DIGEST_B)
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_NO_CURRENT"
    assert _obs(wrapper) == (1, 1, 0, SHAPE)


def test_s7_multiple_current_with_mismatch_reaches_run_multiple_current(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_B), _run("run-2", DIGEST_B)))
    wrapper = _wrap(inner, run_id="run-3")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_MULTIPLE_CURRENT"
    assert _claim_rows(env.session) == 0
    assert _target_state(env.adapter) == (0, 0, 0)
    assert _obs(wrapper) == (1, 1, 0, SHAPE)


# ------------------------------------ 组 d：身份不符 × L1 三形态（新入口先拒 + 对照）
def test_d1_identity_mismatch_precedes_l1_terminal_receipt(tmp_path: Path) -> None:
    """同 id 摘要变更：旧入口返回原终态回执，注入件在 P0 先给 `RUN_NO_CURRENT`。"""
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    env = _build(tmp_path, inner)
    seeded = env.service.new_sync(_request())
    assert seeded.status is SyncStatus.CONFIRMED_WRITTEN
    env.session.commit()
    inner.rows = (_run("run-1", DIGEST_B),)

    wrapper = _wrap(inner, run_id="run-1")
    wrapped = _service(env.session, env.adapter, wrapper)
    before_claims, before_target = _claim_rows(env.session), _target_state(env.adapter)
    refused = wrapped.new_sync(_request())
    assert refused.status is SyncStatus.NOT_SENT
    assert refused.error_code == "RUN_NO_CURRENT"
    assert refused.receipt is None
    assert _obs(wrapper) == (1, 0, 1, IDENTITY_NOT_CURRENT)
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target

    control = _service(env.session, env.adapter, inner)
    hit = control.new_sync(_request())
    assert hit.status is SyncStatus.CONFIRMED_WRITTEN
    assert hit.operation_key == seeded.operation_key
    assert hit.receipt is not None
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target


def test_d2_identity_mismatch_precedes_l1_conflicted_in_flight(tmp_path: Path) -> None:
    env = _seed_inflight(tmp_path)
    stale = _FakePointer((_run("run-1", DIGEST_B),))
    wrapper = _wrap(stale, run_id="run-1")
    wrapped = _service(env.session, env.adapter, wrapper)
    before_claims, before_target = _claim_rows(env.session), _target_state(env.adapter)
    refused = wrapped.new_sync(_request())
    assert refused.status is SyncStatus.NOT_SENT
    assert refused.error_code == "RUN_NO_CURRENT"
    assert _obs(wrapper) == (1, 0, 1, IDENTITY_NOT_CURRENT)
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target

    control = _service(env.session, env.adapter, stale)
    inflight = control.new_sync(_request())
    assert inflight.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert inflight.receipt is None
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target


def test_d3_identity_mismatch_precedes_l1_payload_conflict(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    env = _build(tmp_path, inner)
    assert env.service.new_sync(_request()).status is SyncStatus.CONFIRMED_WRITTEN
    env.session.commit()

    stale = _FakePointer((_run("run-1", DIGEST_B),))
    wrapper = _wrap(stale, run_id="run-1")
    wrapped = _service(env.session, env.adapter, wrapper)
    before_claims, before_target = _claim_rows(env.session), _target_state(env.adapter)
    refused = wrapped.new_sync(_request(values=VALUES_OTHER))
    assert refused.status is SyncStatus.NOT_SENT
    assert refused.error_code == "RUN_NO_CURRENT"
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target

    control = _service(env.session, env.adapter, stale)
    conflict = control.new_sync(_request(values=VALUES_OTHER))
    assert conflict.status is SyncStatus.PAYLOAD_CONFLICT


# ----------------------------------------- 组 e：身份匹配时 L1 三形态保持（注入件）
def test_e1_matching_identity_keeps_l1_terminal_receipt(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    first = env.service.new_sync(_request())
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    env.session.commit()

    before_claims, before_target = _claim_rows(env.session), _target_state(env.adapter)
    again = env.service.new_sync(_request())
    assert again.operation_key == first.operation_key
    assert again.status is SyncStatus.CONFIRMED_WRITTEN
    assert again.receipt is not None
    assert _claim_rows(env.session) == before_claims
    assert _target_state(env.adapter) == before_target
    assert _obs(wrapper) == (4, 4, 0, PASS)
    # 4 次读取的构成是既有服务行为：首趟 P0 + P1.5 + 发送后再查（`:443-452`，`C8-8` 的
    # 第三次读取），第二趟只读 P0 后由 L1 命中返回。本件不改变这个次数。


def test_e2_matching_identity_keeps_l1_conflicted_in_flight(tmp_path: Path) -> None:
    env = _seed_inflight(tmp_path)
    fresh = _FakePointer((_run("run-1", DIGEST_A),))
    wrapper = _wrap(fresh, run_id="run-1")
    wrapped = _service(env.session, env.adapter, wrapper)
    report = wrapped.new_sync(_request())
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert report.receipt is None
    assert _obs(wrapper) == (1, 1, 0, PASS)


def test_e3_matching_identity_keeps_l1_payload_conflict(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    env = _build(tmp_path, inner)
    assert env.service.new_sync(_request()).status is SyncStatus.CONFIRMED_WRITTEN
    env.session.commit()

    wrapper = _wrap(inner, run_id="run-1")
    wrapped = _service(env.session, env.adapter, wrapper)
    report = wrapped.new_sync(_request(values=VALUES_OTHER))
    assert report.status is SyncStatus.PAYLOAD_CONFLICT
    assert _obs(wrapper) == (1, 1, 0, PASS)


# -------------------------------------------------- 组 f：P1.5 第二次读取独立比较
def test_f1_run_id_changed_at_p15_blocks_send(tmp_path: Path) -> None:
    inner = _SwitchPointer((_run("run-1", DIGEST_A),), (_run("run-2", DIGEST_A),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_POINTER_CHANGED"
    assert "CLAIM_LEFT_CLAIMED" in report.diagnostics
    assert report.write_calls == 0
    assert _sent_state(env.adapter) == (0, 0)
    assert _claim_rows(env.session) == 1
    assert _obs(wrapper) == (2, 1, 1, IDENTITY_NOT_CURRENT)


def test_f2_same_id_with_changed_digest_at_p15_blocks_send(tmp_path: Path) -> None:
    inner = _SwitchPointer((_run("run-1", DIGEST_A),), (_run("run-1", DIGEST_B),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_POINTER_CHANGED"
    assert _sent_state(env.adapter) == (0, 0)
    assert _claim_rows(env.session) == 1
    assert _obs(wrapper) == (2, 1, 1, IDENTITY_NOT_CURRENT)


def test_f3_extra_current_at_p15_passes_through_and_service_refuses(tmp_path: Path) -> None:
    inner = _SwitchPointer(
        (_run("run-1", DIGEST_A),),
        (_run("run-1", DIGEST_A), _run("run-2", DIGEST_A)),
    )
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.error_code == "RUN_POINTER_CHANGED"
    assert _sent_state(env.adapter) == (0, 0)
    assert _obs(wrapper) == (2, 2, 0, SHAPE)


def test_f4_inner_fault_at_p0_propagates_without_retry(tmp_path: Path) -> None:
    """服务调用链上的 `inner` 异常原样上抛：不吞、不重试、不伪装成业务拒绝。"""
    fault = RuntimeError("pointer read failed")
    wrapper = _wrap(_FaultPointer(fault), run_id="run-1")
    env = _build(tmp_path, wrapper)
    with pytest.raises(RuntimeError) as exc:
        env.service.new_sync(_request())
    assert exc.value is fault
    assert _obs(wrapper) == (1, 0, 0, INNER_ERROR)
    assert _claim_rows(env.session) == 0
    assert _target_state(env.adapter) == (0, 0, 0)


# ------------------------------------------------------------- 组 g：replay 不读指针
def test_g1_replay_does_not_read_the_wrapped_pointer(tmp_path: Path) -> None:
    inner = _FakePointer((_run("run-1", DIGEST_A),))
    wrapper = _wrap(inner, run_id="run-1")
    env = _build(tmp_path, wrapper)
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    calls_before, obs_before = inner.calls, wrapper.observation
    replayed = env.service.replay(report.operation_key)
    assert inner.calls == calls_before
    assert wrapper.observation == obs_before
    assert replayed.status is SyncStatus.CONFIRMED_WRITTEN


# M4b：同一 run 变为业务不可写态，按发生在发送前/发送后分别处置。
class _BusinessTransitionPointer:
    def __init__(self, after: RunPointer, switch_at: int) -> None:
        self.after = after
        self.switch_at = switch_at
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return (_run(),) if self.calls < self.switch_at else (self.after,)


@pytest.mark.parametrize("pinned", [False, True], ids=["legacy", "pinned"])
@pytest.mark.parametrize("changed_digest", [False, True], ids=["same_digest", "changed_digest"])
@pytest.mark.parametrize("business", ["blocked", "empty", "both"])
@pytest.mark.parametrize("switch_at", [2, 3], ids=["before_send", "after_send"])
def test_m4b_same_run_business_transition_preserves_send_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pinned: bool,
    changed_digest: bool,
    business: str,
    switch_at: int,
) -> None:
    """P1.5 变化拒绝发送；P3.5 变化只加诊断，不能把已发送事实改成未发送。"""
    after = _run(
        digest=DIGEST_B if changed_digest else DIGEST_A,
        status="blocked" if business in {"blocked", "both"} else "active",
        record_count=0 if business in {"empty", "both"} else 1,
    )
    inner = _BusinessTransitionPointer(after, switch_at)
    pointer = _wrap(inner) if pinned else inner
    env = _build(tmp_path, pointer)
    calls = {"mark_sent": 0, "append_rows": 0}
    mark_sent = env.service._repo.mark_sent
    append_rows = env.adapter.append_rows

    def observed_mark_sent(*args, **kwargs):
        calls["mark_sent"] += 1
        return mark_sent(*args, **kwargs)

    def observed_append_rows(*args, **kwargs):
        calls["append_rows"] += 1
        return append_rows(*args, **kwargs)

    monkeypatch.setattr(env.service._repo, "mark_sent", observed_mark_sent)
    monkeypatch.setattr(env.adapter, "append_rows", observed_append_rows)
    claims_before = _claim_rows(env.session)
    sent_before = _sent_state(env.adapter)
    calls_before = calls.copy()
    try:
        report = env.service.new_sync(_request())
        assert "RUN_POINTER_CHANGED" in report.diagnostics
        assert report.judgment_run_id == "run-1"
        assert _claim_rows(env.session) == claims_before + 1
        row = env.session.scalar(
            select(WpsSyncOperation).where(WpsSyncOperation.operation_key == report.operation_key)
        )
        assert row is not None
        if switch_at == 2:
            assert report.status is SyncStatus.NOT_SENT
            assert report.error_code == "RUN_POINTER_CHANGED"
            assert "CLAIM_LEFT_CLAIMED" in report.diagnostics
            assert report.receipt is None
            assert report.write_calls == 0
            assert row.status == "CLAIMED"
            assert row.claim_token == "tok-A"
            assert row.claim_expires_at > T0
            assert row.attempt_count == 1
            assert calls == calls_before
            assert _sent_state(env.adapter) == sent_before
            assert inner.calls == 2
        else:
            assert report.status is SyncStatus.CONFIRMED_WRITTEN
            assert report.error_code == "CONFIRMED_WRITTEN"
            assert report.receipt is not None
            assert row.status == "CONFIRMED_WRITTEN"
            assert calls["mark_sent"] == calls_before["mark_sent"] + 1
            assert calls["append_rows"] == calls_before["append_rows"] + 1
            assert _sent_state(env.adapter) == (sent_before[0] + 1, sent_before[1] + 1)
            assert inner.calls == 3
    finally:
        engine = env.session.get_bind()
        env.session.close()
        engine.dispose()
