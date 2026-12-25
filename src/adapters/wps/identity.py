"""M5-a 身份定位：四个标识类型分离 + 解析链 + 回读校验（范围 §4）。

**为什么要类型分离**（§4.1）：`link_id` / `file_id` / `file_token` / `sheet_id`
分别来自不同接口、填进不同路径参数，**同一个 `str` 在不同位置复用**是这类接入最
常见也最难查的事故来源。所以本模块给四个标识各一个**独立的 `str` 子类**：
它们仍然是 `str`（可以直接拼路径、算摘要），但 `isinstance` 可区分，
把 `LinkId` 填进 `file_id` 会在构造 `TargetIdentity` 时**当场报错**，
而不是等到发出一个 404 才知道。

**任何一步失败都不得猜测**（§4.2）：链接解析不出来就报用法错误，
工作表名不唯一就阻断，**不取第一条**、**不造默认映射**。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from src.adapters.wps.errors import (
    ErrorCode,
    WpsIdentityError,
    WpsSyncError,
    WpsUsageError,
)
from src.adapters.wps.ports import (
    LinkMeta,
    LinkMetaResolver,
    Platform,
    SheetAdapter,
    Worksheet,
)

__all__ = [
    "FileId",
    "FileToken",
    "LinkId",
    "LinkMeta",
    "LinkMetaResolver",
    "PrincipalId",
    "SheetId",
    "TargetIdentity",
    "build_target_identity",
    "is_share_link",
    "locate_worksheet",
    "parse_share_link",
    "resolve_file_id",
    "verify_readable",
]

# 分享链接形态：/l/{link_id}（域名可能是 www.kdocs.cn 或 365.kdocs.cn，不限定 host）。
_SHARE_LINK_PATH = re.compile(r"^/l/([A-Za-z0-9_-]+)$")


class _Identifier(str):
    """四个标识的公共基类：仍是 `str`，但彼此 `isinstance` 可区分。"""

    __slots__ = ()


class LinkId(_Identifier):
    """分享链接里的 id。**只用于**换 `file_id` / 打开分享页。"""

    __slots__ = ()


class FileId(_Identifier):
    """WPS 365 的云文档文件 id：读写单元格的路径参数。"""

    __slots__ = ()


class FileToken(_Identifier):
    """金山文档开放平台（`kdocs`）的文档 ID。与 `FileId` 不可互换。"""

    __slots__ = ()


class SheetId(_Identifier):
    """工作表 id。"""

    __slots__ = ()


class PrincipalId(_Identifier):
    """授权主体／租户标识：同一张表在不同主体下是**不同目标**（§4.3）。"""

    __slots__ = ()


@dataclass(frozen=True)
class TargetIdentity:
    """写入目标四元组（§4.3）：缺一即阻断。

    `file_id` 与 `file_token` **互斥且必有其一**，二者不可互换（§4.1）。
    """

    platform: Platform
    principal_id: PrincipalId
    sheet_id: SheetId
    file_id: FileId | None = None
    file_token: FileToken | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.principal_id, PrincipalId) or not self.principal_id:
            raise WpsIdentityError(
                ErrorCode.TARGET_IDENTITY_INCOMPLETE, "principal_id 缺失或类型不对"
            )
        if not isinstance(self.sheet_id, SheetId) or not self.sheet_id:
            raise WpsIdentityError(ErrorCode.TARGET_IDENTITY_INCOMPLETE, "sheet_id 缺失或类型不对")
        # C2-1：link_id 绝不可填进写路径。
        if isinstance(self.file_id, LinkId) or isinstance(self.file_token, LinkId):
            raise WpsIdentityError(ErrorCode.IDENTITY_TYPE_ERROR, "link_id 不得作为写入目标")
        if (self.file_id is None) == (self.file_token is None):
            raise WpsIdentityError(
                ErrorCode.TARGET_IDENTITY_INCOMPLETE,
                "file_id 与 file_token 必须**恰好**提供一个",
            )
        if self.file_id is not None and not isinstance(self.file_id, FileId):
            raise WpsIdentityError(ErrorCode.IDENTITY_TYPE_ERROR, "file_id 类型不对")
        if self.file_token is not None and not isinstance(self.file_token, FileToken):
            raise WpsIdentityError(ErrorCode.IDENTITY_TYPE_ERROR, "file_token 类型不对")
        if self.platform not in ("wps365", "kdocs"):
            raise WpsIdentityError(
                ErrorCode.TARGET_IDENTITY_INCOMPLETE, f"未登记的平台：{self.platform}"
            )

    @property
    def file_ref(self) -> FileId | FileToken:
        """`file_id` 或 `file_token`，供摘要与路径使用。"""
        value = self.file_id if self.file_id is not None else self.file_token
        assert value is not None  # __post_init__ 已保证恰好其一
        return value


def parse_share_link(url: str) -> LinkId:
    """从分享链接里抽取 `link_id`。不是分享链接形态 ⇒ 报用法错误，**不猜**（C2-5）。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"不是分享链接：{url!r}")
    matched = _SHARE_LINK_PATH.match(parsed.path)
    if matched is None:
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"路径不是 /l/{{link_id}} 形态：{url!r}")
    return LinkId(matched.group(1))


def is_share_link(value: str) -> bool:
    try:
        parse_share_link(value)
    except WpsUsageError:
        return False
    return True


def resolve_file_id(reference: str | LinkId | FileId, meta: LinkMetaResolver) -> FileId:
    """把"链接 或 file_id"统一成 `FileId`（§4.2 解析链）。

    关键：`data.link_id` **只用于**打开分享链接，**绝不可**当 `file_id` 用。
    """
    if isinstance(reference, FileId):
        return reference
    if isinstance(reference, LinkId):
        link_id = str(reference)
    elif is_share_link(str(reference)):
        link_id = str(parse_share_link(str(reference)))
    else:
        if str(reference).startswith(("http://", "https://")):
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR, f"是链接但不是分享链接形态，不猜测：{reference!r}"
            )
        return FileId(str(reference))
    resolved = meta.resolve_link(link_id)
    return FileId(resolved.file_id)


def verify_readable(adapter: SheetAdapter, file_id: FileId) -> tuple[Worksheet, ...]:
    """回读校验：`worksheets` 能列出来 ⇒ 该 file_id 对本 token 可读（§4.2）。

    403 之类的权限错误由适配层带着 `PERMISSION_DENIED` 抛出，本函数**不吞**，
    也不得在失败后继续往下走。
    """
    return tuple(adapter.list_worksheets(str(file_id)))


def locate_worksheet(worksheets: tuple[Worksheet, ...], name: str) -> SheetId:
    """按名字定位工作表；**名字不唯一 ⇒ 阻断**，不取第一条（§4.2）。"""
    matches = [sheet for sheet in worksheets if sheet.name == name]
    if not matches:
        raise WpsSyncError(ErrorCode.WORKSHEET_NOT_FOUND, f"找不到名为 {name!r} 的工作表")
    if len(matches) > 1:
        raise WpsSyncError(
            ErrorCode.WORKSHEET_NAME_AMBIGUOUS,
            f"名为 {name!r} 的工作表有 {len(matches)} 个，不得取第一条",
        )
    return SheetId(matches[0].sheet_id)


def build_target_identity(
    *,
    platform: Platform,
    principal_id: PrincipalId,
    sheet_id: SheetId,
    file_id: FileId | None = None,
    file_token: FileToken | None = None,
) -> TargetIdentity:
    """构造并校验目标身份四元组。任何一项不对都在**这里**报错，不等到发请求。"""
    return TargetIdentity(
        platform=platform,
        principal_id=principal_id,
        sheet_id=sheet_id,
        file_id=file_id,
        file_token=file_token,
    )
