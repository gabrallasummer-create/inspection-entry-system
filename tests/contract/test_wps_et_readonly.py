"""M5-b-1 · S1：WPS365 普通表格（et）**离线只读**适配器的契约测试（M-1 ~ M-14）。

依据
----
* 实施单：`…/outputs/codex-m5-supervision/M5b-S1离线只读适配器-限定实施单.md`
* 范围：R2 申请文档（仓库 `docs/reports/`）§7.1 / §7bis / §7ter / §8.3

**合成 fixture 声明（重要）**
----------------------------
本文件里的每一个响应 JSON 都是**合成**的：它们是按 §2.4.1 / §2.4.2 取得的
官方 schema 字段**手工构造**的测试输入，**不是**任何真实响应的采样，
**不得**被当作"真实连通证据"或"字段取值域已核实"的依据。

零出网 / 零 DB / 零真实凭据
---------------------------
* `FakeTransport` 在本文件**内部**定义（不新增第 4 个文件，也不放生产目录）；
* 三个哨兵值是**测试专用字符串**，不是真实 token / secret；
* 不发任何网络请求（pytest `addopts` 里还有 `--disable-socket` 兜底）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsCapabilityUnverified,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.et_sheet_adapter import (
    EtRangeLimits,
    EtSheetAdapter,
    EtTargets,
    UnknownField,
)
from src.adapters.wps.et_transport import EtRequest, EtResponse
from src.adapters.wps.identity import FileId, LinkId
from src.adapters.wps.ports import Cell, Worksheet
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.retry import (
    REASON_EVIDENCE_MISSING,
    REASON_NO_RESPONSE_FACT,
    REASON_NOT_DELIVERED_EVIDENCE,
    REASON_POSSIBLY_DELIVERED,
    REASON_RATE_LIMITED,
    RetryClass,
    SendStage,
    classify,
    rejection_fact_of,
)

# --------------------------------------------------------------------------- 哨兵与常量
#
# 三个值**只**在内存里出现：`SENTINEL_ACCESS_TOKEN` 会出现在实际 Authorization
# Header 中（不出现则请求根本不能工作，§6.5 第 1 条），但**任何可观察面**
# （日志 / 异常文本 / repr / 落盘 / 对外 call 记录）都不得出现它。
SENTINEL_ACCESS_TOKEN = "SENTINEL-ACCESS-TOKEN-NOT-A-REAL-ONE"
SENTINEL_APP_SECRET = "SENTINEL-APP-SECRET-NOT-A-REAL-ONE"
SENTINEL_REFRESH_TOKEN = "SENTINEL-REFRESH-TOKEN-NOT-A-REAL-ONE"

FILE_ID = "file-1"
SHEET_ID = "1"
LOCATOR = "range:0:1:0:1"

#: 官方 schema 里 `data.range_data[]` 的 12 个键（§2.4.2）；**合成**用。
_RANGE_KEYS = (
    "cell_text",
    "col_from",
    "col_to",
    "is_cell_pic",
    "num_format",
    "original_cell_value",
    "pic_content",
    "pic_data",
    "row_from",
    "row_to",
    "sha1",
    "tag",
)


# --------------------------------------------------------------------------- 合成响应构造


def synthetic_cell(*, row: int, col: int, value: str, display: str, **overrides: object) -> Any:
    """**合成**一个 `data.range_data[]` 条目（字段取自 §2.4.2 官方 schema）。"""
    item: dict[str, object] = {
        "cell_text": display,
        "col_from": col,
        "col_to": col,
        "is_cell_pic": False,
        "num_format": "General",
        "original_cell_value": value,
        "pic_content": "",
        "pic_data": "",
        "row_from": row,
        "row_to": row,
        "sha1": "",
        "tag": "",
    }
    item.update(overrides)
    return item


def synthetic_range_response(
    *,
    cells: Sequence[Mapping[str, object]] = (),
    code: int = 0,
    extra_data: Mapping[str, object] | None = None,
    extra_item: Mapping[str, object] | None = None,
    drop: Sequence[str] = (),
) -> EtResponse:
    """**合成**一次 `range_data` 成功响应。drop=() 时可指定要**删掉**的官方必填键。"""
    items: list[dict[str, object]] = []
    for cell in cells:
        item = dict(cell)
        for key in drop:
            item.pop(key, None)
        if extra_item is not None:
            item.update(extra_item)
        items.append(item)
    data: dict[str, object] = {"range_data": items}
    if extra_data is not None:
        data.update(extra_data)
    return EtResponse(status_code=200, json_body={"code": code, "msg": "", "data": data})


def synthetic_sheet(*, sheet_id: int, name: str, **overrides: object) -> Any:
    """**合成**一个 `data.sheets[]` 条目（字段取自 §2.4.1 官方 schema）。"""
    item: dict[str, object] = {
        "active_area": {"col_from": 0, "col_to": 0, "row_from": 0, "row_to": 0},
        "empty": False,
        "hidden": False,
        "index": 0,
        "max_col": 10,
        "max_row": 100,
        "name": name,
        "resource_type": "et",
        "sheet_id": sheet_id,
    }
    item.update(overrides)
    return item


def synthetic_worksheets_response(
    *,
    sheets: Sequence[Mapping[str, object]] = (),
    code: int = 0,
    extra_item: Mapping[str, object] | None = None,
) -> EtResponse:
    """**合成**一次 `worksheets` 列表成功响应。"""
    items: list[dict[str, object]] = []
    for sheet in sheets:
        item = dict(sheet)
        if extra_item is not None:
            item.update(extra_item)
        items.append(item)
    return EtResponse(
        status_code=200,
        json_body={"code": code, "msg": "", "data": {"sheets": items}},
    )


# --------------------------------------------------------------------------- 测试替身


def _redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """对外 call 记录的脱敏：保留键名与"是否 Bearer"这类结构信息，值替换掉。"""
    redacted: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() == "authorization":
            redacted[key] = "Bearer ***" if value.startswith("Bearer ") else "***"
        else:
            redacted[key] = value
    return redacted


class FakeTransport:
    """**唯一**出网替身。

    * `_raw_requests`：原始请求（含 Authorization 原文），**只**供内存断言（§6.5 第 2 条）；
    * `calls`：**脱敏后**的对外记录（§6.5 第 2 条）；
    * `__repr__` / `__str__` **不得**含原文：否则 pytest 失败输出会把它打出来。
    """

    def __init__(
        self,
        responses: Sequence[EtResponse] | None = None,
        *,
        raise_on_send: BaseException | None = None,
    ) -> None:
        self._responses = list(responses or [])
        self._raise_on_send = raise_on_send
        self._raw_requests: list[EtRequest] = []
        self.calls: list[dict[str, object]] = []

    def __repr__(self) -> str:
        return f"FakeTransport(calls={len(self.calls)})"

    __str__ = __repr__

    @property
    def raw_requests(self) -> tuple[EtRequest, ...]:
        return tuple(self._raw_requests)

    def send(self, request: EtRequest) -> EtResponse:
        self._raw_requests.append(request)
        self.calls.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "headers": _redact_headers(request.headers),
            }
        )
        if self._raise_on_send is not None:
            raise self._raise_on_send
        if not self._responses:
            raise AssertionError("FakeTransport: 没有排队的响应（不该发生）")
        return self._responses.pop(0)


class ExplodingTransport:
    """调用即抛：用于证明适配器**不会绕过** transport（M-13）。"""

    def __init__(self) -> None:
        self.calls = 0

    def send(self, request: EtRequest) -> EtResponse:
        self.calls += 1
        raise RuntimeError("egress-not-allowed")


class FakeClock:
    """单调假时钟：不推进 ⇒ TokenBucket 不会自动补令牌。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingSleeper:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


# --------------------------------------------------------------------------- 装配


def make_limits() -> EtRangeLimits:
    """八项上限全部**显式注入**（§7bis.6）；缺一即构造失败。"""
    return EtRangeLimits(
        max_row_index=1_000_000,
        max_col_index=1_000_000,
        max_rows_per_read=1_000,
        max_cols_per_read=200,
        max_cells_per_read=10_000,
        max_worksheet_id=2_147_483_647,
        max_range_data_items=10_000,
        max_worksheet_items=1_000,
    )


def make_targets() -> EtTargets:
    return EtTargets(worksheets_by_file={FILE_ID: frozenset({1, 2})})


def make_bucket(*, clock: FakeClock, sleeper: RecordingSleeper) -> TokenBucket:
    return TokenBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=sleeper)


class Rig:
    """一次测试的装配：适配器 + 替身 + 限流器。"""

    def __init__(
        self,
        *,
        transport: FakeTransport | ExplodingTransport,
        targets: EtTargets | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.sleeper = RecordingSleeper()
        self.bucket = make_bucket(clock=self.clock, sleeper=self.sleeper)
        self.transport = transport
        self.adapter = EtSheetAdapter(
            targets=targets if targets is not None else make_targets(),
            transport=transport,  # type: ignore[arg-type]
            range_limits=make_limits(),
            limiter=self.bucket,
            headers={"Authorization": f"Bearer {SENTINEL_ACCESS_TOKEN}"},
        )


def rig_with(
    responses: Sequence[EtResponse] | None = None,
    *,
    raise_on_send: BaseException | None = None,
    targets: EtTargets | None = None,
) -> Rig:
    return Rig(
        transport=FakeTransport(responses, raise_on_send=raise_on_send),
        targets=targets,
    )


def assert_no_sentinel(*surfaces: str) -> None:
    """哨兵值在**可观察面**逐字不出现（§6.5 第 2 条）。"""
    for value in (SENTINEL_ACCESS_TOKEN, SENTINEL_APP_SECRET, SENTINEL_REFRESH_TOKEN):
        for surface in surfaces:
            assert value not in surface, f"可观察面泄漏了哨兵值：{surface[:120]!r}"


# --------------------------------------------------------------------------- M-1 白名单


def test_m1_a_empty_whitelist_is_rejected_at_construction() -> None:
    with pytest.raises(WpsUsageError) as excinfo:
        EtSheetAdapter(
            targets=EtTargets(worksheets_by_file={}),
            transport=FakeTransport(),  # type: ignore[arg-type]
            range_limits=make_limits(),
            limiter=make_bucket(clock=FakeClock(), sleeper=RecordingSleeper()),
            headers={},
        )
    assert excinfo.value.code is ErrorCode.USAGE_ERROR


def test_m1_b_file_outside_whitelist_sends_nothing_and_takes_no_token() -> None:
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsUsageError) as excinfo:
        rig.adapter.find_rows("file-not-listed", SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]
    assert rig.bucket.available() == 5.0  # 令牌余额不变（§7bis.7 顺序）


def test_m1_c_list_worksheets_also_checks_the_whitelist() -> None:
    rig = rig_with([synthetic_worksheets_response()])
    with pytest.raises(WpsUsageError):
        rig.adapter.list_worksheets("file-not-listed")
    assert rig.transport.calls == []  # type: ignore[union-attr]


# --------------------------------------------------------------------------- M-2 标识类型


def test_m2_link_id_as_file_id_is_an_identity_type_error() -> None:
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(LinkId("abc123"), SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.IDENTITY_TYPE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]
    assert rig.bucket.available() == 5.0


def test_m2_file_id_subclass_is_accepted() -> None:
    rig = rig_with(
        [synthetic_range_response(cells=[synthetic_cell(row=0, col=0, value="v", display="d")])]
    )
    cells = rig.adapter.find_rows(FileId(FILE_ID), SHEET_ID, "range:0:0:0:0")
    assert cells == (Cell(row=0, col=0, value="v", display="d"),)


# --------------------------------------------------------------------------- M-3 / M-4 拒绝事实


def test_m3_http_401_carries_a_rejection_fact() -> None:
    rig = rig_with([EtResponse(status_code=401, json_body={"code": 401000001})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    fact = rejection_fact_of(excinfo.value)
    assert fact is not None and fact.status_code == 401
    decision = classify(excinfo.value, SendStage.P2)
    assert decision.klass is RetryClass.RETRYABLE_AFTER_REFRESH


def test_m3_bare_auth_failed_without_fact_is_blocked_at_p2() -> None:
    bare = WpsSyncError(ErrorCode.AUTH_FAILED, "no response fact")
    decision = classify(bare, SendStage.P2)
    assert decision.klass is RetryClass.NOT_RETRYABLE
    assert decision.reason_code == REASON_NO_RESPONSE_FACT


def test_m4_http_429_carries_retry_after() -> None:
    rig = rig_with(
        [EtResponse(status_code=429, headers={"Retry-After": "2"}, json_body={"code": 429000001})]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    fact = rejection_fact_of(excinfo.value)
    assert fact is not None and fact.status_code == 429
    assert fact.retry_after_seconds == 2.0
    decision = classify(excinfo.value, SendStage.P2)
    assert decision.klass is RetryClass.RETRYABLE
    assert decision.reason_code == REASON_RATE_LIMITED


def test_m4_429_without_retry_after_header_is_not_invented() -> None:
    rig = rig_with([EtResponse(status_code=429, json_body={"code": 429000001})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    fact = rejection_fact_of(excinfo.value)
    assert fact is not None and fact.retry_after_seconds is None


# --------------------------------------------------------------------------- M-5 / M-6 传输层


def test_m5_timeout_is_must_reconcile_and_propagated_unchanged() -> None:
    boom = WpsTransportError(
        TransportCode.TIMEOUT, possibly_delivered=True, evidence="read timed out after 5s"
    )
    rig = rig_with(raise_on_send=boom)
    with pytest.raises(WpsTransportError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value is boom
    decision = classify(excinfo.value, SendStage.P2)
    assert decision.klass is RetryClass.MUST_RECONCILE
    assert decision.reason_code == REASON_POSSIBLY_DELIVERED


def test_m5_http_500_is_must_reconcile() -> None:
    rig = rig_with([EtResponse(status_code=503, json_body={"code": 500000004})])
    with pytest.raises(WpsTransportError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.possibly_delivered is True
    assert excinfo.value.evidence
    assert classify(excinfo.value, SendStage.P2).klass is RetryClass.MUST_RECONCILE


def test_m6_connection_refused_is_retryable_with_evidence() -> None:
    boom = WpsTransportError(
        TransportCode.CONNECTION_REFUSED,
        possibly_delivered=False,
        evidence="connect refused: 127.0.0.1:443",
    )
    rig = rig_with(raise_on_send=boom)
    with pytest.raises(WpsTransportError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    decision = classify(excinfo.value, SendStage.P2)
    assert decision.klass is RetryClass.RETRYABLE
    assert decision.reason_code == REASON_NOT_DELIVERED_EVIDENCE


def test_m6_false_without_evidence_is_refused() -> None:
    boom = WpsTransportError(
        TransportCode.CONNECTION_REFUSED, possibly_delivered=False, evidence="   "
    )
    decision = classify(boom, SendStage.P2)
    assert decision.klass is RetryClass.NOT_RETRYABLE
    assert decision.reason_code == REASON_EVIDENCE_MISSING


# --------------------------------------------------------------------------- M-7 限流注入点


def test_m7_successful_read_takes_exactly_one_token_before_sending() -> None:
    rig = rig_with([synthetic_range_response()])
    assert rig.bucket.available() == 5.0
    rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert rig.bucket.available() == 4.0
    assert rig.sleeper.sleeps == []


def test_m7_rejected_reads_consume_no_token() -> None:
    rig = rig_with([synthetic_range_response()])
    for call in (
        lambda: rig.adapter.find_rows("file-not-listed", SHEET_ID, LOCATOR),
        lambda: rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:1:0"),
        lambda: rig.adapter.find_rows(LinkId("x"), SHEET_ID, LOCATOR),
    ):
        with pytest.raises(WpsSyncError):
            call()
    assert rig.bucket.available() == 5.0
    assert rig.transport.calls == []  # type: ignore[union-attr]


def test_m7_bucket_requires_an_explicit_sleeper() -> None:
    with pytest.raises(TypeError):
        TokenBucket(clock=FakeClock())  # type: ignore[call-arg]


# --------------------------------------------------------------------------- M-8 秘密两个值


def test_m8_a_sentinel_token_is_present_in_the_actual_header() -> None:
    rig = rig_with([synthetic_range_response()])
    rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    request = rig.transport.raw_requests[-1]  # type: ignore[union-attr]
    assert request.headers["Authorization"] == f"Bearer {SENTINEL_ACCESS_TOKEN}"


def test_m8_b_no_sentinel_on_any_observable_surface(tmp_path: Any) -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d")],
                extra_item={"brand_new_key": "x"},
            )
        ]
    )
    rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    transport = rig.transport
    assert isinstance(transport, FakeTransport)
    dumped = tmp_path / "calls.json"
    dumped.write_text(json.dumps(transport.calls, ensure_ascii=False), encoding="utf-8")
    assert_no_sentinel(
        repr(transport.calls),
        str(transport.calls),
        repr(transport),
        str(transport),
        dumped.read_text(encoding="utf-8"),
    )


def test_m8_b_exception_text_carries_no_sentinel() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d")], drop=("cell_text",)
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert_no_sentinel(str(excinfo.value), repr(excinfo.value), excinfo.value.detail)


def test_m8_c_fake_transport_repr_has_no_sentinel() -> None:
    rig = rig_with([synthetic_range_response()])
    rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert_no_sentinel(repr(rig.transport), str(rig.transport))


# --------------------------------------------------------------------------- M-9 字段映射


def test_m9_value_and_display_come_from_two_distinct_fields() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[
                    synthetic_cell(row=0, col=0, value="0.5", display="50%"),
                    synthetic_cell(row=0, col=1, value="2", display="2"),
                ]
            )
        ]
    )
    cells = rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:1")
    assert cells == (
        Cell(row=0, col=0, value="0.5", display="50%"),
        Cell(row=0, col=1, value="2", display="2"),
    )
    # formula 恒为 None：禁止把 original_cell_value 塞进 formula（§7ter.2）。
    assert all(cell.formula is None for cell in cells)


def test_m9_value_never_overwrites_display() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=1, col=1, value="raw", display="shown")]
            )
        ]
    )
    (cell,) = rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:1:1:1:1")
    assert cell.value == "raw" and cell.display == "shown"


# --------------------------------------------------------------------------- M-10 locator 严格语法


@pytest.mark.parametrize(
    "locator",
    [
        "",
        "range",
        "range:0:0:0",
        "range:0:0:0:0:0",
        "RANGE:0:0:0:0",
        "range:00:1:0:0",
        "range:0:+1:0:0",
        "range:0:1:0:-1",
        "range:0:1:0:3.0",
        "range:0:1:0:0 ",
        "range:0:1:0:٣",  # 非 ASCII 数字
        "range:1:0:0:0",  # r1 < r0
        "range:0:0:1:0",  # c1 < c0
        "range:0:1000001:0:0",  # 超 MAX_ROW_INDEX
        "range:0:2000:0:0",  # 超 MAX_ROWS_PER_READ
        "range:0:0:0:201",  # 超 MAX_COLS_PER_READ
        "range:0:99:0:199",  # 100 × 200 = 20000 > MAX_CELLS_PER_READ
    ],
)
def test_m10_invalid_locators_are_rejected_before_sending(locator: str) -> None:
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsUsageError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, locator)
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]
    assert rig.bucket.available() == 5.0


@pytest.mark.parametrize(
    "sheet_id", ["", " 1", "01", "+1", "1.0", "1e0", "2147483648", "-1", "1_0"]
)
def test_m10_worksheet_id_must_be_strict_decimal(sheet_id: str) -> None:
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsUsageError) as excinfo:
        rig.adapter.find_rows(FILE_ID, sheet_id, LOCATOR)
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]


def test_m10_bool_is_not_an_integer() -> None:
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsUsageError) as excinfo:
        rig.adapter.find_rows(FILE_ID, True, LOCATOR)  # type: ignore[arg-type]
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]


# --------------------------------------------------------------------------- M-11 两级白名单


def test_m11_file_hits_but_sheet_does_not() -> None:
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsUsageError) as excinfo:
        rig.adapter.find_rows(FILE_ID, "99", LOCATOR)
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]


def test_m11_list_worksheets_is_file_level_only() -> None:
    rig = rig_with(
        [
            synthetic_worksheets_response(
                sheets=[
                    synthetic_sheet(sheet_id=1, name="Sheet1"),
                    synthetic_sheet(sheet_id=2, name="Sheet2"),
                ]
            )
        ]
    )
    sheets = rig.adapter.list_worksheets(FILE_ID)
    assert sheets == (
        Worksheet(sheet_id="1", name="Sheet1"),
        Worksheet(sheet_id="2", name="Sheet2"),
    )


def test_m11_empty_range_is_not_the_same_as_a_missing_sheet() -> None:
    """空范围（0 条）返回空元组；不存在的 sheet 是**错误**（两者必须分开）。"""
    rig = rig_with([synthetic_range_response(cells=[])])
    assert rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR) == ()
    with pytest.raises(WpsUsageError):
        rig.adapter.find_rows(FILE_ID, "99", LOCATOR)


# --------------------------------------------------------------- M-12 跨格 / 重复 / 重叠


def test_m12_spanning_item_is_rejected() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d", row_to=2)]
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:2:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_m12_duplicate_coordinates_are_rejected() -> None:
    cell = synthetic_cell(row=0, col=0, value="v", display="d")
    rig = rig_with([synthetic_range_response(cells=[cell, dict(cell)])])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.BLOCKED_DUPLICATE_CANDIDATE


def test_m12_partial_overlap_is_rejected() -> None:
    """部分重叠必然先表现为**跨格**条目 ⇒ 跨格规则先命中（`SERVER_ERROR`）。

    顺序说明：跨格是**单条目**级判定、重叠是**条目间**判定，本实现先判跨格。
    因此"部分重叠"落到 `SERVER_ERROR`；**条目间**的重合守卫由
    `test_m12_duplicate_coordinates_are_rejected`（`BLOCKED_DUPLICATE_CANDIDATE`）覆盖。
    两种情形的共同点是**阻断**，而不是返回一份缺格的"正常"元组。
    """
    first = synthetic_cell(row=0, col=0, value="v", display="d", col_to=1)
    second = synthetic_cell(row=0, col=1, value="v", display="d", col_to=2)
    rig = rig_with([synthetic_range_response(cells=[first, second])])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:2")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_m12_cell_picture_is_rejected() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d", is_cell_pic=True)]
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_m12_too_many_items_is_a_failure_not_a_truncation() -> None:
    """响应条目数超注入上限 ⇒ 判失败，**不**截断成"只取前 N 条"。"""
    cell = synthetic_cell(row=0, col=0, value="v", display="d")
    rig = rig_with([synthetic_range_response(cells=[dict(cell), dict(cell, row_from=1)])])
    limits = EtRangeLimits(
        max_row_index=10,
        max_col_index=10,
        max_rows_per_read=10,
        max_cols_per_read=10,
        max_cells_per_read=100,
        max_worksheet_id=10,
        max_range_data_items=1,
        max_worksheet_items=10,
    )
    adapter = EtSheetAdapter(
        targets=make_targets(),
        transport=rig.transport,  # type: ignore[arg-type]
        range_limits=limits,
        limiter=rig.bucket,
        headers={},
    )
    with pytest.raises(WpsSyncError) as excinfo:
        adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


# --------------------------------------------------------------- M-13 transport 是唯一出网口


def test_m13_no_read_path_bypasses_the_transport() -> None:
    transport = ExplodingTransport()
    rig = Rig(transport=transport)
    with pytest.raises(RuntimeError):
        rig.adapter.list_worksheets(FILE_ID)
    with pytest.raises(RuntimeError):
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert transport.calls == 2


def test_m13_write_methods_are_refused_before_the_transport() -> None:
    transport = ExplodingTransport()
    rig = Rig(transport=transport)
    with pytest.raises(WpsCapabilityUnverified) as excinfo:
        rig.adapter.append_rows(FILE_ID, SHEET_ID, (("a", "b"),))
    with pytest.raises(WpsCapabilityUnverified):
        rig.adapter.update_rows(FILE_ID, SHEET_ID, "row-key", (("a", "b"),))
    assert excinfo.value.code is ErrorCode.CAPABILITY_UNVERIFIED
    assert transport.calls == 0  # 禁写方法在**传输前**拒绝


# --------------------------------------------------------------------------- M-14 兼容策略三类分治


def test_m14_unknown_key_is_registered_not_fatal() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[
                    synthetic_cell(
                        row=0, col=0, value="v", display="d", brand_new_key={"nested": 1}
                    )
                ]
            )
        ]
    )
    cells = rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert len(cells) == 1
    unknown = rig.adapter.take_unknown_fields()
    assert unknown == (
        UnknownField(path="data.range_data[]", key="brand_new_key", type_name="dict"),
    )
    # 登记后清空：不得被当成"已理解字段"反复使用。
    assert rig.adapter.take_unknown_fields() == ()


def test_m14_missing_known_key_is_a_failure() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d")],
                drop=("original_cell_value",),
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_m14_wrong_type_for_a_known_key_is_a_failure() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d", row_from="0")]
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_m14_non_carried_keys_may_be_absent() -> None:
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d")],
                drop=("num_format", "pic_content", "pic_data", "sha1", "tag"),
            )
        ]
    )
    cells = rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert cells == (Cell(row=0, col=0, value="v", display="d"),)


def test_m14_missing_range_data_key_is_a_failure() -> None:
    rig = rig_with([EtResponse(status_code=200, json_body={"code": 0, "msg": "", "data": {}})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


# --------------------------------------------------------------------------- 判成败只看 code


def test_http_200_with_non_zero_code_is_not_masked() -> None:
    rig = rig_with([synthetic_range_response(code=403000001)])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.PERMISSION_DENIED


def test_http_200_with_unparseable_body_is_a_failure() -> None:
    rig = rig_with([EtResponse(status_code=200, json_body=None)])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_request_shape_matches_the_official_contract() -> None:
    rig = rig_with([synthetic_range_response()])
    rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:2:5:1:3")
    request = rig.transport.raw_requests[-1]  # type: ignore[union-attr]
    assert request.method == "GET"
    assert request.path == f"/v7/sheets/{FILE_ID}/worksheets/1/range_data"
    assert request.query == {"row_from": "2", "row_to": "5", "col_from": "1", "col_to": "3"}
    assert rig.adapter.take_unknown_fields() == ()


def test_injected_limits_are_mandatory() -> None:
    with pytest.raises(TypeError):
        EtRangeLimits(  # type: ignore[call-arg]
            max_row_index=1,
            max_col_index=1,
            max_rows_per_read=1,
            max_cols_per_read=1,
            max_cells_per_read=1,
            max_worksheet_id=1,
        )


def test_injected_headers_are_snapshotted_at_construction() -> None:
    """注入的 headers 在构造时被快照：调用方事后改自己的字典**改不动**已装配的头。"""
    headers = {"Authorization": "Bearer original"}
    transport = FakeTransport([synthetic_range_response()])
    adapter = EtSheetAdapter(
        targets=make_targets(),
        transport=transport,  # type: ignore[arg-type]
        range_limits=make_limits(),
        limiter=make_bucket(clock=FakeClock(), sleeper=RecordingSleeper()),
        headers=headers,
    )
    headers["Authorization"] = "Bearer mutated-after-construction"
    adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert transport.raw_requests[-1].headers["Authorization"] == "Bearer original"


# ------------------------------------------------- 覆盖缺口补齐（128 号逐行缺口）
#
# 每一条对应 128 号证据里 `et_sheet_adapter.py` 的一行未覆盖分支；行号写在
# docstring 首行，便于复核方按行定位。**只**新增用例，不改任何生产实现。


def limits_with(**overrides: object) -> EtRangeLimits:
    """八项上限的**显式**构造助手（缺一即 TypeError，与 §7bis.6 同纪律）。"""
    base: dict[str, object] = {
        "max_row_index": 10,
        "max_col_index": 10,
        "max_rows_per_read": 10,
        "max_cols_per_read": 10,
        "max_cells_per_read": 100,
        "max_worksheet_id": 10,
        "max_range_data_items": 10,
        "max_worksheet_items": 10,
    }
    base.update(overrides)
    return EtRangeLimits(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [0, -1, True, 1.0, "1"])
def test_gap_limits_reject_non_positive_integers(bad: object) -> None:
    """158：八项上限必须是正整数；0 / 负 / bool / 非整数一律构造失败。"""
    with pytest.raises(ValueError):
        limits_with(max_row_index=bad)


def test_gap_missing_row_from_is_a_failure() -> None:
    """202：`data.range_data[]` 缺官方必填键 ⇒ 判失败，不补默认值。"""
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d")],
                drop=("row_from",),
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_sheet_name_must_be_a_string() -> None:
    """213：`data.sheets[].name` 非 string ⇒ 判失败。"""
    rig = rig_with([synthetic_worksheets_response(sheets=[synthetic_sheet(sheet_id=1, name=1)])])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_missing_is_cell_pic_is_a_failure() -> None:
    """220：`is_cell_pic` 缺失 ⇒ 判失败（不按『非真即假』兜底）。"""
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d")],
                drop=("is_cell_pic",),
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_is_cell_pic_must_be_a_bool() -> None:
    """222：`is_cell_pic` 非 boolean（含字符串 "false"）⇒ 判失败。"""
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d", is_cell_pic="false")]
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_retry_after_non_numeric_is_not_invented() -> None:
    """247-248：`Retry-After` 解不出数字 ⇒ None，不自造等待时长。"""
    rig = rig_with([EtResponse(status_code=429, headers={"Retry-After": "soon"})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    fact = rejection_fact_of(excinfo.value)
    assert fact is not None and fact.retry_after_seconds is None


def test_gap_retry_after_negative_is_clamped_to_zero() -> None:
    """249 的另一支：负值不往下传，钳到 0.0。"""
    rig = rig_with([EtResponse(status_code=429, headers={"Retry-After": "-1"})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    fact = rejection_fact_of(excinfo.value)
    assert fact is not None and fact.retry_after_seconds == 0.0


def test_gap_locator_must_be_text() -> None:
    """409：locator 不是文本 ⇒ 用法错误，不发请求、不取令牌。"""
    rig = rig_with([synthetic_range_response()])
    with pytest.raises(WpsUsageError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, 123)  # type: ignore[arg-type]
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]
    assert rig.bucket.available() == 5.0


def test_gap_non_integer_code_is_a_failure() -> None:
    """443：`code` 不是整数 ⇒ 判失败（成败只看 code，`code` 缺失同样失败）。"""
    rig = rig_with([EtResponse(status_code=200, json_body={"code": "0", "msg": "", "data": {}})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_worksheets_without_data_is_a_failure() -> None:
    """452：`list_worksheets` 响应缺 `data` ⇒ 判失败。"""
    rig = rig_with([EtResponse(status_code=200, json_body={"code": 0, "msg": ""})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_sheets_not_a_list_is_a_failure() -> None:
    """456：`data.sheets` 不是数组 ⇒ 判失败。"""
    rig = rig_with(
        [EtResponse(status_code=200, json_body={"code": 0, "msg": "", "data": {"sheets": {}}})]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_too_many_worksheets_is_a_failure() -> None:
    """458：`data.sheets` 条目数超注入上限 ⇒ 判失败（不截断）。"""
    rig = rig_with(
        [
            synthetic_worksheets_response(
                sheets=[
                    synthetic_sheet(sheet_id=1, name="a"),
                    synthetic_sheet(sheet_id=2, name="b"),
                ]
            )
        ]
    )
    adapter = EtSheetAdapter(
        targets=make_targets(),
        transport=rig.transport,  # type: ignore[arg-type]
        range_limits=limits_with(max_worksheet_items=1),
        limiter=rig.bucket,
        headers={},
    )
    with pytest.raises(WpsSyncError) as excinfo:
        adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_sheet_item_not_an_object_is_a_failure() -> None:
    """466：`data.sheets[]` 元素不是对象 ⇒ 判失败。"""
    rig = rig_with(
        [EtResponse(status_code=200, json_body={"code": 0, "msg": "", "data": {"sheets": [1]}})]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_range_data_without_data_is_a_failure() -> None:
    """479：`find_rows` 响应缺 `data` ⇒ 判失败（与『空范围』分开）。"""
    rig = rig_with([EtResponse(status_code=200, json_body={"code": 0, "msg": ""})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_range_data_item_not_an_object_is_a_failure() -> None:
    """494：`data.range_data[]` 元素不是对象 ⇒ 判失败。"""
    rig = rig_with(
        [
            EtResponse(
                status_code=200,
                json_body={"code": 0, "msg": "", "data": {"range_data": ["x"]}},
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_http_403_is_permission_denied() -> None:
    """543：HTTP 403 ⇒ PERMISSION_DENIED（复用既有码，不新增 ErrorCode）。"""
    rig = rig_with([EtResponse(status_code=403, json_body={"code": 403000001})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.PERMISSION_DENIED


def test_gap_http_400_is_bad_request() -> None:
    """545：HTTP 4xx（非 401 / 403 / 429）⇒ BAD_REQUEST。"""
    rig = rig_with([EtResponse(status_code=400, json_body={"code": 400000001})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.BAD_REQUEST


def test_gap_unexpected_status_is_a_failure_not_a_redirect() -> None:
    """552：3xx 等未预期状态码 ⇒ 判失败，**不跟随重定向**。"""
    rig = rig_with([EtResponse(status_code=302, headers={"Location": "https://example.invalid"})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_code_401_on_http_200_carries_a_rejection_fact() -> None:
    """559：HTTP 200 而 `code` 前三位是 401 ⇒ 出示 401 拒绝事实（不被 200 掩盖）。"""
    rig = rig_with([synthetic_range_response(code=401000001)])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    fact = rejection_fact_of(excinfo.value)
    assert fact is not None and fact.status_code == 401
    assert classify(excinfo.value, SendStage.P2).klass is RetryClass.RETRYABLE_AFTER_REFRESH


def test_gap_code_429_on_http_200_is_rate_limited() -> None:
    """563：HTTP 200 而 `code` 前三位是 429 ⇒ 可重试（限流），带 reason。"""
    rig = rig_with([synthetic_range_response(code=429000001)])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    decision = classify(excinfo.value, SendStage.P2)
    assert decision.klass is RetryClass.RETRYABLE
    assert decision.reason_code == REASON_RATE_LIMITED


def test_gap_code_400_on_http_200_is_bad_request() -> None:
    """571：HTTP 200 而 `code` 前三位是 400 ⇒ BAD_REQUEST。"""
    rig = rig_with([synthetic_range_response(code=400000001)])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.BAD_REQUEST


def test_gap_code_5xx_on_http_200_is_must_reconcile() -> None:
    """573-578：HTTP 200 而 `code` 前三位 ≥500 ⇒ possibly_delivered，必须核对。"""
    rig = rig_with([synthetic_range_response(code=500000004)])
    with pytest.raises(WpsTransportError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.possibly_delivered is True
    assert classify(excinfo.value, SendStage.P2).klass is RetryClass.MUST_RECONCILE


def test_gap_unmapped_code_is_server_error() -> None:
    """579：`code` 非 0 且不落在任何已映射族 ⇒ SERVER_ERROR，不猜语义。

    取前三位 402：不属于 401 / 403 / 429 / 400，`<500` 也不进 possibly_delivered，
    只能落到兜底分支。（用 9xx 会先进 5xx 族，覆盖不到这一行。）
    """
    rig = rig_with([synthetic_range_response(code=402000001)])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_gap_write_refusal_survives_a_matrix_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    """352 / 363：即便能力矩阵被改判为『支持』，写两法仍**显式**阻断且不发送。

    这两行在能力矩阵为 UNSUPPORTED 时不可达（`require_capability` 先抛）；
    用 monkeypatch 让它变成 no-op，才能证明第二道闸门**真的存在**，
    而不是一段永远走不到的死代码。
    """
    monkeypatch.setattr(
        "src.adapters.wps.et_sheet_adapter.require_capability", lambda *args, **kwargs: None
    )
    transport = ExplodingTransport()
    rig = Rig(transport=transport)
    with pytest.raises(WpsCapabilityUnverified):
        rig.adapter.append_rows(FILE_ID, SHEET_ID, (("a",),))
    with pytest.raises(WpsCapabilityUnverified):
        rig.adapter.update_rows(FILE_ID, SHEET_ID, "row-key", (("a",),))
    assert transport.calls == 0


@pytest.mark.parametrize("locator", ["range:0:6:0:0", "range:0:0:0:6"])
def test_gap_locator_endpoint_limit_is_independent(locator: str) -> None:
    """417：端点上限与『跨度上限』是**两条独立**约束，不能被彼此遮蔽。

    默认注入里 `max_row_index`(1e6) 远大于 `max_rows_per_read`(1000)，
    越界 locator 会**先**被跨度上限拦下 ⇒ 端点上限那一行根本走不到
    （129 号 mut-14 正是因此存活）。这里反过来注入 `max_*_index=5` 而
    `max_*_per_read=100`：`range:0:6:0:0` 跨度 7 行合法，但端点 6 > 5
    ⇒ 必须在**端点**处拒绝。
    """
    rig = rig_with([synthetic_range_response()])
    adapter = EtSheetAdapter(
        targets=make_targets(),
        transport=rig.transport,  # type: ignore[arg-type]
        range_limits=limits_with(
            max_row_index=5, max_col_index=5, max_rows_per_read=100, max_cols_per_read=100
        ),
        limiter=rig.bucket,
        headers={},
    )
    with pytest.raises(WpsUsageError) as excinfo:
        adapter.find_rows(FILE_ID, SHEET_ID, locator)
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    assert rig.transport.calls == []  # type: ignore[union-attr]
    assert rig.bucket.available() == 5.0


# ------------------------------------------- 独立探针反例（Codex 施工中反馈）
#
# 来源：`outputs/codex-m5-supervision/S1施工中-独立响应探针反馈.md`
#     + `S1只读-响应完整性独立探针.json`。两组都是**真缺口**（探针里 accepted=true）：
#   ① 工作表九字段 / `active_area` 四坐标没有严格已知类型与缺失校验；
#   ② 响应矩形可以是负坐标或逆序，仍产出"看起来正常"的 Cell。
# 下面的用例**先红**（实现未修时失败），修完转绿。


@pytest.mark.parametrize(
    "drop", ["active_area", "empty", "hidden", "index", "max_col", "max_row", "resource_type"]
)
def test_probe_sheet_missing_required_key_is_a_failure(drop: str) -> None:
    """探针①：九字段任一**缺失** ⇒ 判失败（§7ter.6，不是『缺了也照读』）。"""
    item = synthetic_sheet(sheet_id=1, name="a")
    item.pop(drop)
    rig = rig_with([synthetic_worksheets_response(sheets=[item])])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


@pytest.mark.parametrize(
    "overrides",
    [
        {"active_area": "not-an-object"},
        {"active_area": {"row_from": 0, "row_to": 0, "col_from": 0}},
        {"active_area": {"row_from": 0, "row_to": 0, "col_from": 0, "col_to": "0"}},
        {"active_area": {"row_from": 0, "row_to": 0, "col_from": 0, "col_to": True}},
        {"max_row": "100"},
        {"max_col": 1.0},
        {"empty": "false"},
        {"hidden": 0},
        {"index": 1.0},
        {"resource_type": 1},
    ],
)
def test_probe_sheet_wrong_type_is_a_failure(overrides: Mapping[str, object]) -> None:
    """探针①：九字段与 `active_area` 四坐标**类型不符** ⇒ 判失败。

    `max_row` / `max_col` 只**校验整数类型**，不解释"最后业务行"端点语义。
    """
    rig = rig_with(
        [synthetic_worksheets_response(sheets=[synthetic_sheet(sheet_id=1, name="a", **overrides)])]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.list_worksheets(FILE_ID)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_probe_missing_msg_is_a_failure() -> None:
    """探针①附：`msg` 不参与成败分支，但**必填字符串结构**与语言无关。"""
    rig = rig_with([EtResponse(status_code=200, json_body={"code": 0, "data": {"range_data": []}})])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_probe_non_string_msg_is_a_failure() -> None:
    """探针①附：`msg` 不是字符串 ⇒ 判失败（不拿它做分支，但结构必须成立）。"""
    rig = rig_with(
        [EtResponse(status_code=200, json_body={"code": 0, "msg": 0, "data": {"range_data": []}})]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, LOCATOR)
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


@pytest.mark.parametrize(
    "overrides",
    [
        {"row_from": -1},
        {"col_from": -1},
        {"row_to": -1},
        {"col_to": -1},
        {"row_from": 2, "row_to": 1},
        {"col_from": 2, "col_to": 1},
        {"row_to": 3},
        {"col_to": 3},
        # 下面两条是**非负**约束的独立形态：两端相等（−1 == −1）却全为负，
        # 只有非负那一行能拦住它（129 号 mut-17 正是因此存活过一次）。
        {"row_from": -1, "row_to": -1},
        {"col_from": -1, "col_to": -1},
    ],
)
def test_probe_rectangle_must_be_one_non_negative_cell(overrides: Mapping[str, object]) -> None:
    """探针②：单格承载要求四坐标**非负**且**两端相等**，不只查『起 ≤ 止』。

    「非负」与「两端相等」是**两条独立**约束：只写后者会让 `-1 == -1`
    这种全负单格通过，所以两条都要有各自的反例。
    """
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="x", display="x", **overrides)]
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:9:0:9")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_probe_bad_item_among_good_ones_fails_the_whole_read() -> None:
    """探针②：坏项混入正常项 ⇒ **整次失败**，绝不返回"只含好项"的部分结果。"""
    good = synthetic_cell(row=0, col=0, value="ok", display="ok")
    bad = synthetic_cell(row=1, col=1, value="x", display="x", row_from=-1)
    rig = rig_with([synthetic_range_response(cells=[good, bad])])
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:1:0:1")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR


def test_probe_response_outside_requested_range_is_recorded_not_verified() -> None:
    """探针③（**登记**，不改判）：响应坐标是否必须落在请求范围内**未取证**。

    本实现**不判**——不把未核实形态判成失败。本用例是活文档：断定当前行为是
    "接受并原样返回 row=99"。将来取得官方语义后，这里必须改成断言失败，
    并同步 §7bis 的留白登记。**不得**据此声称"响应落在请求范围内已验证"。
    """
    rig = rig_with(
        [synthetic_range_response(cells=[synthetic_cell(row=99, col=0, value="x", display="x")])]
    )
    cells = rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert cells == (Cell(row=99, col=0, value="x", display="x"),)


def test_probe_non_carried_keys_are_not_type_checked_either() -> None:
    """§7ter.5 澄清：五不承载字段**存在时也不校验类型**（值不被使用）。

    缺失例外（已有用例）**不扩大**为必填；这里补上"存在但类型异常也不报错"，
    把类型策略说完整：五个字段的存在、缺失、类型一概不影响成败。
    """
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[
                    synthetic_cell(
                        row=0,
                        col=0,
                        value="v",
                        display="d",
                        tag=1,
                        num_format=2,
                        pic_content=3,
                        pic_data=4,
                        sha1=5,
                    )
                ]
            )
        ]
    )
    cells = rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert cells == (Cell(row=0, col=0, value="v", display="d"),)


def test_gap_boolean_is_not_an_integer() -> None:
    """203 的 bool 支：`row_from=True` **不是** integer（bool 是 int 子类）⇒ 判失败。"""
    rig = rig_with(
        [
            synthetic_range_response(
                cells=[synthetic_cell(row=0, col=0, value="v", display="d", row_from=True)]
            )
        ]
    )
    with pytest.raises(WpsSyncError) as excinfo:
        rig.adapter.find_rows(FILE_ID, SHEET_ID, "range:0:0:0:0")
    assert excinfo.value.code is ErrorCode.SERVER_ERROR
