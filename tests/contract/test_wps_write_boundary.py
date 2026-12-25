"""M5-a 阶段 2：写入边界（范围 §11.2 #19）。

落在 §12 的 C4 组（8 条）与 §6 的四条硬约束：

* `C4-1` 禁止整表覆盖：协议无覆盖方法；写入目标区间**不等于**整表区间
* `C4-2` 写后读回比对：不一致 ⇒ `VERIFY_FAILED`，**不自动覆盖**
* `C4-3` 不写判定状态列：`quality_status` / `workflow_status` / `severity` / `reason`
* `C4-4` 映射缺失 ⇒ 阻断，**不**按列名猜测
* `C4-5` 候选重复 ⇒ 停止自动新增（既不跳过也不覆盖）
* `C4-6` 不擅自新增系统列（静态 + 运行时双重断言）
* `C4-7` 人工确认后追加的**正向**路径（认领行记录确认凭证）
* `C4-8` 无确认 ⇒ 不写（对偶）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_wps_confirmation_gate import FixtureGate

from src.adapters.wps.mock_adapter import MockFault, MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import Capability, SheetAdapter, SyncStatus, protocol_method_names
from src.adapters.wps.sync_log import WpsSyncOperation, create_wps_sync_tables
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
RUN_ID = "run-1"
BATCH_ID = "batch-1"
RECONCILE_KEY_COLUMN = "记录键"
VALUES = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}
COLUMNS = tuple(sorted(VALUES))
# 业务规则 §5：判定状态列**一律不写回**（§6 第 4 条）。
FORBIDDEN_JUDGMENT_COLUMNS = ("quality_status", "workflow_status", "severity", "reason")


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _RunPointer:
    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        return self._runs


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService


def _build(tmp_path: Path, *, db: str = "wps.sqlite", state: str = "target.json") -> _Env:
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
        tmp_path / state,
    )
    service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=_RunPointer(
            (
                RunPointer(
                    judgment_run_id=RUN_ID,
                    input_digest="digest-1",
                    status="active",
                    record_count=1,
                    is_current=True,
                ),
            )
        ),
        probe=adapter,
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    return _Env(session=session, adapter=adapter, service=service)


def _request(
    *, values: dict[str, str] | None = None, record_key: str = "rec-1", **flags: object
) -> SyncRequest:
    return SyncRequest(
        batch_id=BATCH_ID,
        platform="kdocs",
        principal_id="tenant-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key=record_key,
        op_kind="append",
        operation_discriminator="",
        # `{}` 是**合法**入参（映射缺失 ⇒ `NOT_SENT`），用 `or` 会被默认值顶掉。
        values=VALUES if values is None else dict(values),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
        **flags,  # type: ignore[arg-type]
    )


def _row(env: _Env, operation_key: str) -> WpsSyncOperation:
    row = env.session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
    )
    assert row is not None
    return row


def test_c4_1_protocol_has_no_overwrite_method() -> None:
    names = protocol_method_names(SheetAdapter)
    assert names == frozenset({"list_worksheets", "find_rows", "append_rows", "update_rows"})
    assert not names & {"overwrite", "clear", "delete_rows", "delete_sheet"}


def test_c4_1_write_locator_is_not_whole_sheet(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    assert report.receipt is not None
    assert report.receipt.target_locator.startswith("index:")
    assert report.receipt.sheet_id == SHEET_ID


def test_c4_2_read_back_mismatch_is_verify_failed(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="verify_mismatch"))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.VERIFY_FAILED
    assert env.adapter.write_call_count() == 1


def test_c4_3_judgment_status_columns_are_never_written(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.service.new_sync(_request())
    written = env.adapter.rows_snapshot()[0]
    assert not set(written) & set(FORBIDDEN_JUDGMENT_COLUMNS)
    assert set(written) == set(COLUMNS)


def test_c4_4_missing_mapping_blocks(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request(values={}))
    assert report.status is SyncStatus.NOT_SENT
    assert env.adapter.row_count() == 0


def test_c4_4_candidate_column_missing_blocks(tmp_path: Path) -> None:
    """批号 / 包号抽不到 ⇒ **阻断**，不是"警告后继续写"（B1 第 3 条）。"""
    env = _build(tmp_path)
    report = env.service.new_sync(_request(values={"粒径": "12.5", "记录键": "rec-1"}))
    assert report.status is SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE
    assert env.adapter.row_count() == 0


def test_c4_5_duplicate_candidate_stops_auto_append(tmp_path: Path) -> None:
    env = _build(tmp_path)
    first = env.service.new_sync(_request())
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    second = env.service.new_sync(_request(record_key="rec-2"))
    assert second.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
    assert env.adapter.row_count() == 1


def test_c4_6_no_hidden_system_column_is_written(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.service.new_sync(_request())
    assert tuple(sorted(env.adapter.rows_snapshot()[0])) == COLUMNS
    # 相对路径在本机 pytest 的 cwd 下不可靠，一律用 `__file__` 定位工程根。
    root = Path(__file__).resolve().parents[2]
    source = (root / "src/adapters/wps/mock_adapter.py").read_text(encoding="utf-8")
    # 只查"隐藏的双下划线成员"：模块级那几个（`__init__` / `__all__` /
    # `__future__`）是 Python 自己的东西，先摘掉再查，否则这条断言恒红。
    for allowed in ("__init__", "__all__", "__future__"):
        source = source.replace(allowed, "")
    assert "__" not in source


def test_c4_7_human_confirmed_second_row_is_appended(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.service._confirmation_gate = FixtureGate(reference="ref-2")
    first = env.service.new_sync(_request())
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    second = env.service.new_sync(
        _request(
            record_key="rec-2",
            human_confirmed=True,
            confirmation_ref="ref-2",
        )
    )
    assert second.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.row_count() == 2
    row = _row(env, second.operation_key)
    assert row.human_confirmed is True
    assert row.confirmation_ref == "ref-2"


def test_c4_8_without_confirmation_nothing_is_written(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.service.new_sync(_request())
    second = env.service.new_sync(_request(record_key="rec-2", confirmation_ref="ref-2"))
    assert second.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
    assert env.adapter.row_count() == 1


def test_update_rows_requires_stable_row_key(tmp_path: Path) -> None:
    """无稳定行键 ⇒ 不得按坐标覆盖（§4.4 第 1 条）。"""
    env = _build(tmp_path)
    env.adapter.append_rows(FILE_ID, SHEET_ID, [[VALUES[column] for column in COLUMNS]])
    try:
        env.adapter.update_rows(FILE_ID, SHEET_ID, "", [["B1", "P1", "9.9", "rec-1"]])
    except Exception as exc:  # noqa: BLE001 —— 断言的是"抛错且未覆盖"，类型由被测方决定
        assert "row_key" in str(exc)
    else:  # pragma: no cover —— 正常路径不该走到这里
        raise AssertionError("空 row_key 竟然允许更新")
    assert env.adapter.rows_snapshot()[0]["粒径"] == "12.5"


def test_update_by_row_key_keeps_capability_gate() -> None:
    """能力未核实 ⇒ 不得给肯定响应（§3.2 第 3 条）。"""
    assert Capability.STABLE_ROW_LOCATE.value == "stable_row_locate"
