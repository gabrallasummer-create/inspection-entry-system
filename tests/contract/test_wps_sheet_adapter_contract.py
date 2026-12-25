"""M5-a C1 组：后端差异 —— 不为了统一接口而虚构能力（范围 §3，5 条）。

对应 `docs/reports/M5-a-WorkBuddy实施范围.md` §12 的 C1 组：

    C1-1  协议方法集不含覆盖 / 清空
    C1-2  追加路径如实标注（et ⇒ range_write；airsheet ⇒ native_append）
    C1-3  未核实能力不给出肯定响应
    C1-4  追加能力 ≠ 稳定定位能力
    C1-5  外部条件写 / 幂等写未核实 ⇒ 不得选"依赖外部幂等"方案

**阶段 1 边界**：本文件只验证**协议与能力矩阵的静态契约**，不实现生产 mock
（`mock_adapter.py` 属阶段 2 §11.1 #9），不发任何真实请求。
"""

from __future__ import annotations

import dataclasses

import pytest

from src.adapters.wps.errors import ErrorCode, WpsCapabilityUnverified, WpsSyncError
from src.adapters.wps.ports import (
    CAPABILITY_MATRIX,
    VIA_NATIVE_APPEND,
    VIA_RANGE_WRITE,
    Capability,
    CapabilityState,
    SheetAdapter,
    SyncStatus,
    WriteReceipt,
    append_via,
    capability_state,
    protocol_method_names,
    require_capability,
)

BACKENDS = (("wps365", "et"), ("wps365", "airsheet"), ("kdocs", "ksheet_v1"))
FORBIDDEN_METHODS = ("overwrite", "overwrite_sheet", "clear", "clear_range", "delete_sheet")


# --------------------------------------------------------------------------- C1-1


def test_c1_1_protocol_has_no_overwrite_or_clear_methods() -> None:
    names = protocol_method_names(SheetAdapter)
    for forbidden in FORBIDDEN_METHODS:
        assert forbidden not in names, forbidden
    # 协议方法集就是这四个（§3.2 第 1 条），不得多也不得少。
    assert names == frozenset({"list_worksheets", "find_rows", "append_rows", "update_rows"}), (
        sorted(names)
    )


# --------------------------------------------------------------------------- C1-2


def test_c1_2_append_path_is_reported_truthfully() -> None:
    assert append_via("wps365", "et") == VIA_RANGE_WRITE
    assert append_via("wps365", "airsheet") == VIA_NATIVE_APPEND
    assert append_via("kdocs", "ksheet_v1") == VIA_NATIVE_APPEND
    # 两者不得混写为"都没有原生追加"。
    assert append_via("wps365", "et") != append_via("wps365", "airsheet")


def test_c1_2_via_is_mandatory_on_the_receipt() -> None:
    field_names = {f.name for f in dataclasses.fields(WriteReceipt)}
    assert "via" in field_names
    via_field = next(f for f in dataclasses.fields(WriteReceipt) if f.name == "via")
    assert via_field.default is dataclasses.MISSING
    assert via_field.default_factory is dataclasses.MISSING
    with pytest.raises(TypeError):
        WriteReceipt(  # type: ignore[call-arg]
            sheet_id="sheet-1",
            row_key=None,
            target_locator="A2:C2",
            written_values=("1",),
            payload_digest="d" * 64,
        )


# --------------------------------------------------------------------------- C1-3


def test_c1_3_unverified_capability_never_answers_positively() -> None:
    unverified_found = 0
    for platform, sheet_kind in BACKENDS:
        for capability, state in CAPABILITY_MATRIX[(platform, sheet_kind)].items():
            if state is not CapabilityState.UNVERIFIED:
                continue
            unverified_found += 1
            with pytest.raises(WpsCapabilityUnverified) as excinfo:
                require_capability(platform, sheet_kind, capability)
            assert excinfo.value.code is ErrorCode.CAPABILITY_UNVERIFIED
    assert unverified_found > 0, "能力矩阵里应当存在未核实项"


def test_c1_3_supported_capability_passes() -> None:
    # 已核实为「有」的能力不得被误报为未核实。
    require_capability("kdocs", "ksheet_v1", Capability.STABLE_ROW_LOCATE)
    require_capability("wps365", "airsheet", Capability.ROW_APPEND)


# --------------------------------------------------------------------------- C1-4


def test_c1_4_append_does_not_imply_stable_row_location() -> None:
    assert capability_state("wps365", "airsheet", Capability.ROW_APPEND) is (
        CapabilityState.SUPPORTED
    )
    assert capability_state("wps365", "airsheet", Capability.STABLE_ROW_LOCATE) is (
        CapabilityState.UNVERIFIED
    )
    with pytest.raises(WpsCapabilityUnverified) as excinfo:
        require_capability("wps365", "airsheet", Capability.UPDATE_BY_ROW_KEY)
    # UNVERIFIED ⇒ UNRESOLVED，不得退化为"按坐标覆盖"（§3.2 第 3 条 / §4.4）。
    assert excinfo.value.disposition is SyncStatus.UNRESOLVED
    assert excinfo.value.disposition is not SyncStatus.CLAIMED


def test_c1_4_et_has_no_stable_row_location_at_all() -> None:
    assert capability_state("wps365", "et", Capability.STABLE_ROW_LOCATE) is (
        CapabilityState.UNSUPPORTED
    )
    with pytest.raises(WpsSyncError):
        require_capability("wps365", "et", Capability.UPDATE_BY_ROW_KEY)


# --------------------------------------------------------------------------- C1-5


def test_unregistered_backend_is_reported_not_guessed() -> None:
    """未登记的表类型组合不得凭空给答案（§3.1：`dbsheet` 未进矩阵）。"""
    with pytest.raises(WpsSyncError) as state_error:
        capability_state("wps365", "dbsheet", Capability.ROW_APPEND)
    assert state_error.value.code is ErrorCode.USAGE_ERROR
    with pytest.raises(WpsCapabilityUnverified) as via_error:
        append_via("wps365", "dbsheet")
    assert via_error.value.disposition is SyncStatus.UNRESOLVED


def test_c1_5_external_conditional_write_is_unverified_everywhere() -> None:
    for backend in BACKENDS:
        state = capability_state(backend[0], backend[1], Capability.EXTERNAL_CONDITIONAL_WRITE)
        assert state is CapabilityState.UNVERIFIED, backend
    # 这是 §5.7 选"接管者只对账、不自动重发"的依据：三格全未核实 ⇒ 无外部能力可依赖。
    with pytest.raises(WpsCapabilityUnverified):
        require_capability("wps365", "et", Capability.EXTERNAL_CONDITIONAL_WRITE)
