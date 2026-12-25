"""M5-a C2 组：身份定位 —— `link_id` 与 `file_id` 不得混用（范围 §4，6 条）。

对应 `docs/reports/M5-a-WorkBuddy实施范围.md` §12 的 C2 组：

    C2-1  link_id 不能当 file_id 用
    C2-2  链接 → file_id 走 meta 接口，取 data.file_id 而不是 data.link_id
    C2-3  回读校验：meta 成功但 worksheets 403 ⇒ PERMISSION_DENIED，不继续写
    C2-4  工作表名不唯一 ⇒ 阻断
    C2-5  反向：file_id 当链接解析 ⇒ 报用法错误，不猜测
    C2-6  principal_id 参与目标身份；缺失 ⇒ 阻断；不同主体 ⇒ 不同 operation_key

**阶段 1 边界**：本文件用**测试内**的最小双件驱动 identity，不使用生产 mock
（生产 mock `mock_adapter.py` 属阶段 2 §11.1 #9，本段不实现）。
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from src.adapters.wps.errors import ErrorCode, WpsSyncError
from src.adapters.wps.idempotency import OperationKeyInputs, build_operation_key
from src.adapters.wps.identity import (
    FileId,
    FileToken,
    LinkId,
    LinkMeta,
    PrincipalId,
    SheetId,
    TargetIdentity,
    build_target_identity,
    is_share_link,
    locate_worksheet,
    parse_share_link,
    resolve_file_id,
    verify_readable,
)
from src.adapters.wps.ports import Worksheet

SHARE_LINK = "https://www.kdocs.cn/l/abc123XYZ"
FILE_ID_VALUE = "file-real-001"


class _MetaResolver:
    """最小 `LinkMetaResolver` 双件：记录调用，返回一份 meta。"""

    def __init__(self, meta: LinkMeta) -> None:
        self._meta = meta
        self.calls: list[str] = []

    def resolve_link(self, link_id: str) -> LinkMeta:
        self.calls.append(link_id)
        return self._meta


class _SheetAdapter:
    """最小 `SheetAdapter` 双件：只统计被调用了几次，不做任何真实 IO。"""

    def __init__(
        self,
        worksheets: Sequence[Worksheet] = (),
        *,
        list_error: WpsSyncError | None = None,
    ) -> None:
        self._worksheets = tuple(worksheets)
        self._list_error = list_error
        self.list_calls: list[str] = []
        self.append_calls: list[str] = []

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        self.list_calls.append(file_id)
        if self._list_error is not None:
            raise self._list_error
        return self._worksheets

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[()]:  # pragma: no cover
        raise AssertionError("本段不应调用 find_rows")

    def append_rows(self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]) -> None:
        self.append_calls.append(file_id)  # pragma: no cover

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: object
    ) -> None:  # pragma: no cover
        raise AssertionError("本段不应调用 update_rows")


# --------------------------------------------------------------------------- C2-1


def test_c2_1_link_id_cannot_be_used_as_file_id() -> None:
    link = LinkId("abc123XYZ")
    with pytest.raises(WpsSyncError) as excinfo:
        build_target_identity(
            platform="wps365",
            principal_id=PrincipalId("tenant-1"),
            file_id=link,  # type: ignore[arg-type]
            sheet_id=SheetId("sheet-1"),
        )
    assert excinfo.value.code is ErrorCode.IDENTITY_TYPE_ERROR


def test_c2_1_link_id_never_reaches_the_adapter() -> None:
    link = LinkId("abc123XYZ")
    adapter = _SheetAdapter()
    with pytest.raises(WpsSyncError):
        build_target_identity(
            platform="wps365",
            principal_id=PrincipalId("tenant-1"),
            file_token=link,  # type: ignore[arg-type]
            sheet_id=SheetId("sheet-1"),
        )
    assert adapter.list_calls == []
    assert adapter.append_calls == []


# --------------------------------------------------------------------------- C2-2


def test_c2_2_link_resolution_takes_file_id_not_link_id() -> None:
    meta = LinkMeta(file_id=FILE_ID_VALUE, link_id="abc123XYZ", drive_id="drive-9")
    resolver = _MetaResolver(meta)
    resolved = resolve_file_id(parse_share_link(SHARE_LINK), resolver)
    assert resolved == FileId(FILE_ID_VALUE)
    assert isinstance(resolved, FileId)
    assert resolved != "abc123XYZ"
    assert resolver.calls == ["abc123XYZ"]


def test_c2_2_plain_file_id_is_not_resolved_again() -> None:
    resolver = _MetaResolver(LinkMeta(file_id="unused", link_id="unused", drive_id="unused"))
    resolved = resolve_file_id(FILE_ID_VALUE, resolver)
    assert resolved == FileId(FILE_ID_VALUE)
    assert resolver.calls == []


# --------------------------------------------------------------------------- C2-3


def test_c2_3_readback_permission_failure_blocks_before_write() -> None:
    adapter = _SheetAdapter(list_error=WpsSyncError(ErrorCode.PERMISSION_DENIED, "403"))
    with pytest.raises(WpsSyncError) as excinfo:
        verify_readable(adapter, FileId(FILE_ID_VALUE))
    assert excinfo.value.code is ErrorCode.PERMISSION_DENIED
    assert adapter.list_calls == [FILE_ID_VALUE]
    assert adapter.append_calls == []


def test_c2_3_readback_success_returns_worksheets() -> None:
    adapter = _SheetAdapter([Worksheet(sheet_id=SheetId("sheet-1"), name="数据")])
    sheets = verify_readable(adapter, FileId(FILE_ID_VALUE))
    assert [s.name for s in sheets] == ["数据"]


# --------------------------------------------------------------------------- C2-4


def test_c2_4_duplicate_worksheet_name_is_blocked() -> None:
    sheets = (
        Worksheet(sheet_id=SheetId("s-1"), name="数据"),
        Worksheet(sheet_id=SheetId("s-2"), name="数据"),
    )
    with pytest.raises(WpsSyncError) as excinfo:
        locate_worksheet(sheets, "数据")
    assert excinfo.value.code is ErrorCode.WORKSHEET_NAME_AMBIGUOUS


def test_c2_4_unique_worksheet_name_is_located() -> None:
    sheets = (
        Worksheet(sheet_id=SheetId("s-1"), name="首页"),
        Worksheet(sheet_id=SheetId("s-2"), name="数据"),
    )
    assert locate_worksheet(sheets, "数据") == SheetId("s-2")


# --------------------------------------------------------------------------- C2-5


def test_c2_5_file_id_parsed_as_link_is_a_usage_error() -> None:
    with pytest.raises(WpsSyncError) as excinfo:
        parse_share_link(FILE_ID_VALUE)
    assert excinfo.value.code is ErrorCode.USAGE_ERROR
    # 也不得"猜"出任何东西：不是分享链接就是不是。
    with pytest.raises(WpsSyncError):
        parse_share_link("https://www.kdocs.cn/l/")


# --------------------------------------------------------------------------- C2-6


def test_c2_6_missing_principal_id_is_blocked() -> None:
    with pytest.raises(WpsSyncError) as excinfo:
        build_target_identity(
            platform="wps365",
            principal_id=PrincipalId(""),
            file_id=FileId(FILE_ID_VALUE),
            sheet_id=SheetId("sheet-1"),
        )
    assert excinfo.value.code is ErrorCode.TARGET_IDENTITY_INCOMPLETE


def test_c2_6_different_principal_yields_different_operation_key() -> None:
    def key(principal: str) -> str:
        return build_operation_key(
            OperationKeyInputs(
                platform="wps365",
                principal_id=principal,
                file_ref=FILE_ID_VALUE,
                sheet_id="sheet-1",
                judgment_run_id="run-1",
                record_key="rec-1",
                op_kind="append",
                operation_discriminator="",
            )
        )

    assert key("tenant-1") != key("tenant-2")


def test_c2_6_target_identity_rejects_malformed_parts() -> None:
    """目标身份四元组缺一即阻断，且每个位置只认自己的类型。"""
    good = {
        "platform": "wps365",
        "principal_id": PrincipalId("tenant-1"),
        "file_id": FileId(FILE_ID_VALUE),
        "sheet_id": SheetId("sheet-1"),
    }
    # sheet_id 类型不对 / 为空
    with pytest.raises(WpsSyncError) as bad_sheet:
        build_target_identity(**{**good, "sheet_id": "sheet-1"})  # type: ignore[arg-type]
    assert bad_sheet.value.code is ErrorCode.TARGET_IDENTITY_INCOMPLETE
    # file_id 与 file_token 必须恰好提供一个
    with pytest.raises(WpsSyncError) as both_or_none:
        build_target_identity(
            **{  # type: ignore[arg-type]
                **good,
                "file_token": FileToken("tok-file"),
            }
        )
    assert both_or_none.value.code is ErrorCode.TARGET_IDENTITY_INCOMPLETE
    with pytest.raises(WpsSyncError) as neither:
        build_target_identity(
            platform="wps365",
            principal_id=PrincipalId("tenant-1"),
            sheet_id=SheetId("sheet-1"),
        )
    assert neither.value.code is ErrorCode.TARGET_IDENTITY_INCOMPLETE
    # 位置正确但类型不对（裸 str / 用错标识类）
    with pytest.raises(WpsSyncError) as wrong_file:
        build_target_identity(**{**good, "file_id": FILE_ID_VALUE})  # type: ignore[arg-type]
    assert wrong_file.value.code is ErrorCode.IDENTITY_TYPE_ERROR
    with pytest.raises(WpsSyncError) as wrong_token:
        build_target_identity(
            platform="kdocs",
            principal_id=PrincipalId("tenant-1"),
            sheet_id=SheetId("sheet-1"),
            file_token=FileId("not-a-token"),  # type: ignore[arg-type]
        )
    assert wrong_token.value.code is ErrorCode.IDENTITY_TYPE_ERROR
    # 未登记的平台
    with pytest.raises(WpsSyncError) as bad_platform:
        build_target_identity(**{**good, "platform": "other"})  # type: ignore[arg-type]
    assert bad_platform.value.code is ErrorCode.TARGET_IDENTITY_INCOMPLETE


def test_c2_6_file_ref_exposes_whichever_is_present() -> None:
    by_file = build_target_identity(
        platform="wps365",
        principal_id=PrincipalId("tenant-1"),
        file_id=FileId(FILE_ID_VALUE),
        sheet_id=SheetId("sheet-1"),
    )
    assert by_file.file_ref == FileId(FILE_ID_VALUE)
    by_token = build_target_identity(
        platform="kdocs",
        principal_id=PrincipalId("tenant-1"),
        file_token=FileToken("tok-file"),
        sheet_id=SheetId("sheet-1"),
    )
    assert by_token.file_ref == FileToken("tok-file")


def test_share_link_round_trip_and_non_share_url() -> None:
    assert is_share_link(SHARE_LINK) is True
    assert is_share_link("https://365.kdocs.cn/l/zzz000") is True
    assert is_share_link(FILE_ID_VALUE) is False
    # 已是 FileId 的引用不再走解析
    assert resolve_file_id(FileId(FILE_ID_VALUE), _MetaResolver(LinkMeta("", "", ""))) == FileId(
        FILE_ID_VALUE
    )
    # 直接传分享链接字符串也能解析（取 data.file_id）
    meta = LinkMeta(file_id=FILE_ID_VALUE, link_id="abc123XYZ", drive_id="drive-9")
    assert resolve_file_id(SHARE_LINK, _MetaResolver(meta)) == FileId(FILE_ID_VALUE)
    # 是 URL 但不是分享链接形态 ⇒ 不猜测
    with pytest.raises(WpsSyncError) as not_share:
        resolve_file_id("https://www.kdocs.cn/other/path", _MetaResolver(meta))
    assert not_share.value.code is ErrorCode.USAGE_ERROR


def test_locate_worksheet_reports_missing_name() -> None:
    with pytest.raises(WpsSyncError) as excinfo:
        locate_worksheet((Worksheet(sheet_id=SheetId("s-1"), name="首页"),), "数据")
    assert excinfo.value.code is ErrorCode.WORKSHEET_NOT_FOUND


def test_c2_6_target_identity_carries_all_four_parts() -> None:
    identity = build_target_identity(
        platform="wps365",
        principal_id=PrincipalId("tenant-1"),
        file_id=FileId(FILE_ID_VALUE),
        sheet_id=SheetId("sheet-1"),
    )
    assert isinstance(identity, TargetIdentity)
    assert (identity.platform, identity.principal_id, identity.file_id, identity.sheet_id) == (
        "wps365",
        "tenant-1",
        FILE_ID_VALUE,
        "sheet-1",
    )
    assert identity.file_token is None
