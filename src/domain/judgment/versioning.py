"""Spec version selection (`src/domain/judgment/versioning.py`).

A judgment must be reproducible: the same measurement on the same detection date has to
land on the same standard, forever. Three rules follow from that and are implemented here
as pure functions (no clock, no config, no newest-wins fallback):

* **half-open window** — ``effective_from <= detection_date < effective_to``. ``None``
  means "open-ended", never "unknown so treat as usable";
* **``model_id`` filters first** — versions of different models are unrelated. Counting
  them together would turn "each model has one live version" into a phantom ambiguity (F6);
* **lifecycle decides participation** — ``DRAFT`` never participates; ``EFFECTIVE`` and
  ``RETIRED`` both do, because a retired standard still governs the history it was in force
  for (business rule §4: 废止不影响历史判定记录). ``RETIRED`` therefore needs no
  ``include_retired`` switch — a knob a caller forgets to pass is a worse failure mode than
  a lifecycle that says what it means.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import NamedTuple

from src.domain.judgment.types import SPEC_VERSION_AMBIGUOUS, SPEC_VERSION_NOT_FOUND


class SpecVersionStatus(Enum):
    """标准的生命周期。只有 `DRAFT` 被排除在自动判定之外。"""

    DRAFT = "draft"
    EFFECTIVE = "effective"
    RETIRED = "retired"


@dataclass(frozen=True, slots=True)
class SpecVersion:
    """一个标准版本。纯数据，不含「哪条生效」的判断（判断在 :func:`select_spec_version`）。"""

    spec_version: str
    model_id: str
    version_no: str
    status: SpecVersionStatus
    effective_from: date
    effective_to: date | None
    published_by: str


class VersionSelection(NamedTuple):
    """版本选择的结果（`version=None` 时 `reason_code` 必非 `None`）。

    `matched` 保留**所有**命中项，让调用方/审计能看见「为什么」；`version` 只在唯一
    命中时非空。二者都不做隐式取舍。
    """

    version: SpecVersion | None
    matched: tuple[SpecVersion, ...]
    reason_code: str | None
    reason: str


def _is_in_force(version: SpecVersion, detection_date: date) -> bool:
    """半开区间 `[effective_from, effective_to)`；`effective_to=None` ⇒ 持续有效。"""
    if detection_date < version.effective_from:
        return False
    return version.effective_to is None or detection_date < version.effective_to


def select_spec_version(
    versions: Sequence[SpecVersion],
    *,
    model_id: str,
    detection_date: date,
) -> VersionSelection:
    """按「型号 + 检测日期」选唯一生效版本；0 条 ⇒ NOT_FOUND，>1 ⇒ AMBIGUOUS。**

    `model_id` 是必填：不同型号的版本混在一起统计，会把「两个型号各有一个生效版本」
    误报成伪歧义（F6）。本函数**不**回退到「取最新一条」—— 歧义必须被看见。
    """
    matched = tuple(
        version
        for version in versions
        if version.model_id == model_id
        and version.status is not SpecVersionStatus.DRAFT
        and _is_in_force(version, detection_date)
    )
    if not matched:
        return VersionSelection(
            None,
            (),
            SPEC_VERSION_NOT_FOUND,
            f"{model_id!r} 在检测日期 {detection_date.isoformat()} 上没有生效中的标准版本",
        )
    if len(matched) > 1:
        return VersionSelection(
            None,
            matched,
            SPEC_VERSION_AMBIGUOUS,
            f"{model_id!r} 在检测日期 {detection_date.isoformat()} 上有 {len(matched)} 个"
            f"同时生效的版本：{tuple(item.spec_version for item in matched)}",
        )
    return VersionSelection(
        matched[0], matched, None, f"命中唯一生效版本 {matched[0].spec_version}"
    )


def select_by_exact_version(
    versions: Sequence[SpecVersion],
    *,
    spec_version: str,
) -> VersionSelection:
    """按显式 `spec_version` 精确取一条（rejudge 用）。

    不接受 `model_id` 之外的过滤，也不按生命周期过滤 —— 显式指定即信任调用方。
    同一 `spec_version` 出现多条 ⇒ 数据损坏 ⇒ `SPEC_VERSION_AMBIGUOUS`。
    """
    matched = tuple(version for version in versions if version.spec_version == spec_version)
    if not matched:
        return VersionSelection(
            None,
            (),
            SPEC_VERSION_NOT_FOUND,
            f"不存在指定的标准版本 {spec_version!r}",
        )
    if len(matched) > 1:
        return VersionSelection(
            None,
            matched,
            SPEC_VERSION_AMBIGUOUS,
            f"指定的标准版本 {spec_version!r} 有 {len(matched)} 条记录（数据损坏）",
        )
    return VersionSelection(matched[0], matched, None, f"精确命中版本 {spec_version}")


__all__: tuple[str, ...] = (
    "SpecVersion",
    "SpecVersionStatus",
    "VersionSelection",
    "select_by_exact_version",
    "select_spec_version",
)
