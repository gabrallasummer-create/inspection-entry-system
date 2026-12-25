"""`VERSIONING` 判定语义（`src/domain/judgment/versioning.py`）—— 全部 fixture 为**合成**，
未接真实标准值。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §10（标准版本收敛）、§11（`evaluate_or_raise`
的 F10 阻断）、`F6`（型号先过滤：不同型号的版本互不相干）、`D-5`（`RETIRED` 与 `EFFECTIVE`
同等参与，实现里**没有** `include_retired` 旋钮）。

约定（沿用同系列 `test_judgment_range.py` 的写法）：

* 所有标准版本串 / 检测日期 / 型号串都是**合成假值**，不接任何真实标准值（§15-1、§12.1）。
* 版本选择不产出 `Judgment`，因此没有 `exception_type` / `severity` 两列；每条断言按
  `status`（命中 / 未命中 / 歧义）/ `reason_code` / `matched` / `reason` 四项展开，命中的
  `SpecVersion` 再附加 `.status`（生命周期）一项。
* 断言一律**不只**打 `status`：`status` 与 `reason_code` 始终同现，命中 / 歧义路径再打 `matched`。
* 纯函数、无时钟、无 newest 兜底：候选顺序打乱后结论必须逐项不变。
"""

from datetime import date
from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue
from src.domain.judgment.engine import evaluate_or_raise
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    SPEC_MISSING,
    SPEC_VERSION_AMBIGUOUS,
    SPEC_VERSION_NOT_FOUND,
    CompareTarget,
    ExceptionType,
    JudgmentPolicy,
    Measurement,
    RangeCriterion,
    RuleStatus,
    Severity,
    SpecItem,
    SpecNotFoundError,
    StandardKind,
)
from src.domain.judgment.versioning import (
    SpecVersion,
    SpecVersionStatus,
    select_by_exact_version,
    select_spec_version,
)

#: 合成检测日期：落在下文所有版本的 `[effective_from, effective_to)` 窗口内。
_IN_DATE = date(2026, 4, 15)


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段通用，不绑定任何真实型号 / 检测项）                        #
# --------------------------------------------------------------------------- #


def version(
    *,
    spec_version: str = "syn-ver-1",
    model_id: str = "syn-model-a",
    version_no: str = "1",
    status: SpecVersionStatus = SpecVersionStatus.EFFECTIVE,
    effective_from: date = date(2026, 1, 1),
    effective_to: date | None = None,
    published_by: str = "syn-publisher",
) -> SpecVersion:
    """一个合成标准版本。默认 `EFFECTIVE` + 无右端（持续有效），供窗口无关用例使用。

    关键字传参是刻意的：`SpecVersion` 七列里最容易写错位置的是 `status`（枚举）与
    `effective_to`（可空日期），而「DRAFT 不参与」正是本题的口径。
    """
    return SpecVersion(
        spec_version=spec_version,
        model_id=model_id,
        version_no=version_no,
        status=status,
        effective_from=effective_from,
        effective_to=effective_to,
        published_by=published_by,
    )


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")},
        unit_dimensions={"mm": "L", "cm": "L", "kg": "M"},
    )


def measurement(*, text: str = "25.0", unit: str = "mm") -> Measurement:
    return Measurement(
        field_name="syn-field",
        raw_text=text,
        numeric=NumericValue(raw_text=text, value=Decimal(text), unit=unit),
    )


def spec(criterion: RangeCriterion, *, standard: StandardKind = StandardKind.CUSTOMER) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC width",
        unit="mm",
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def closed_range(low: str, high: str) -> RangeCriterion:
    """`20~30` 形态：两端闭合（业务规则 §4，无比较符号的区间包含两端）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


# --------------------------------------------------------------------------- #
# §10.1  命中数：0 / 1 / 2+                                                     #
# --------------------------------------------------------------------------- #


def test_no_candidate_is_not_found_and_carries_no_version() -> None:
    """空输入不算「合格」：0 命中 ⇒ `spec_version_not_found`，`version` 必为 `None`。"""
    got = select_spec_version((), model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND
    assert got.matched == ()
    assert got.reason  # NOT_FOUND 也要能回溯给审计/人查


def test_single_hit_returns_that_version() -> None:
    got = select_spec_version(
        (version(spec_version="syn-ver-1", effective_from=date(2026, 1, 1), effective_to=None),),
        model_id="syn-model-a",
        detection_date=_IN_DATE,
    )

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-1"
    assert got.version.status is SpecVersionStatus.EFFECTIVE
    assert got.reason_code is None  # 唯一命中没有异常码


def test_two_simultaneously_effective_versions_are_ambiguous_not_picked() -> None:
    """>1 命中**必须被看见**：既不给 `version`，也不静默取第一条（§10.1）。"""
    candidates = (
        version(spec_version="syn-ver-1", effective_from=date(2026, 1, 1), effective_to=None),
        version(
            spec_version="syn-ver-2",
            version_no="2",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_AMBIGUOUS
    assert len(got.matched) == 2  # 歧义也要保留全部命中，供审计看「为什么」
    assert {item.spec_version for item in got.matched} == {"syn-ver-1", "syn-ver-2"}
    assert got.reason


def test_three_hits_stay_ambiguous_and_report_their_count() -> None:
    candidates = tuple(
        version(
            spec_version=f"syn-ver-{no}",
            version_no=no,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        )
        for no in ("1", "2", "3")
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_AMBIGUOUS
    assert len(got.matched) == 3


# --------------------------------------------------------------------------- #
# §10.2  半开区间 `[effective_from, effective_to)`                               #
# --------------------------------------------------------------------------- #


def test_detection_on_the_effective_from_day_is_in_force() -> None:
    """左端**闭合**：`effective_from` 当天即可用（当天已归本版本管）。"""
    candidates = (
        version(
            spec_version="syn-ver-2",
            effective_from=date(2026, 3, 1),
            effective_to=date(2026, 6, 1),
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2026, 3, 1))

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-2"
    assert len(got.matched) == 1
    assert got.reason_code is None


def test_detection_on_the_effective_to_day_is_not_in_force() -> None:
    """右端**开**：`effective_to` 当天本版本已失效。

    这里刻意只放**一条**候选 —— 前面那条「`effective_from` 当天命中」用例已覆盖交接日
    会有版本接手；单条候选下 `effective_to` 当天只能落 `NOT_FOUND`。
    """
    candidates = (
        version(
            spec_version="syn-ver-1",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 3, 1),
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2026, 3, 1))

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND
    assert got.matched == ()


def test_detection_one_day_before_effective_from_is_not_in_force() -> None:
    candidates = (
        version(
            spec_version="syn-ver-2",
            effective_from=date(2026, 3, 1),
            effective_to=date(2026, 6, 1),
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2026, 2, 28))

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND


def test_detection_one_day_before_effective_to_is_still_in_force() -> None:
    candidates = (
        version(
            spec_version="syn-ver-1",
            effective_from=date(2026, 3, 1),
            effective_to=date(2026, 6, 1),
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2026, 5, 31))

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-1"
    assert len(got.matched) == 1
    assert got.reason_code is None


def test_none_effective_to_is_open_ended_not_unknown() -> None:
    """`effective_to=None` 的语义是「持续有效」，不是「未知 ⇒ 当作不可用」（§10.2）。"""
    candidates = (
        version(
            spec_version="syn-ver-3",
            version_no="3",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2027, 12, 31))

    assert got.version is not None
    assert got.version.effective_to is None
    assert got.reason_code is None
    assert len(got.matched) == 1


def test_open_ended_version_still_respects_its_effective_from() -> None:
    candidates = (
        version(
            spec_version="syn-ver-3",
            version_no="3",
            effective_from=date(2026, 3, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2026, 1, 1))

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND


# --------------------------------------------------------------------------- #
# §10.3  生命周期：DRAFT 永不参与，EFFECTIVE / RETIRED 同等参与（D-5）           #
# --------------------------------------------------------------------------- #


def test_draft_in_window_does_not_participate() -> None:
    candidates = (
        version(
            spec_version="syn-ver-draft",
            status=SpecVersionStatus.DRAFT,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
        version(
            spec_version="syn-ver-1",
            version_no="1",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-1"
    assert got.version.status is SpecVersionStatus.EFFECTIVE
    assert len(got.matched) == 1  # DRAFT 不计入命中数，否则会凭空造出歧义
    assert got.reason_code is None


def test_only_draft_in_window_is_not_found() -> None:
    candidates = (
        version(
            spec_version="syn-ver-draft",
            status=SpecVersionStatus.DRAFT,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND
    assert got.matched == ()


def test_retired_version_participates_exactly_like_effective() -> None:
    """`RETIRED` 仍管它生效过的历史（§4）：废止不影响历史判定，故同等参与（D-5）。

    实现里**没有** `include_retired` 旋钮 —— 少一个「调用方忘了传」的失败模式。
    """
    candidates = (
        version(
            spec_version="syn-ver-old",
            status=SpecVersionStatus.RETIRED,
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 6, 1),
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is not None
    assert got.version.status is SpecVersionStatus.RETIRED
    assert got.version.status.value == "retired"
    assert len(got.matched) == 1
    assert got.reason_code is None


def test_retired_and_effective_overlap_is_ambiguous_so_retired_cannot_be_dropped() -> None:
    candidates = (
        version(
            spec_version="syn-ver-retired",
            status=SpecVersionStatus.RETIRED,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
        version(
            spec_version="syn-ver-live",
            version_no="2",
            status=SpecVersionStatus.EFFECTIVE,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_AMBIGUOUS
    assert {item.status for item in got.matched} == {
        SpecVersionStatus.RETIRED,
        SpecVersionStatus.EFFECTIVE,
    }


def test_newer_draft_does_not_crowd_out_the_live_effective_version() -> None:
    """反 newest 兜底：候选里 newer 那条是 `DRAFT`。

    只要实现里藏了「取最新一条」，这条就会选到 `syn-ver-2`（version_no 更大）；
    正确结论是 `version_no` 更小的 `syn-ver-1`。
    """
    candidates = (
        version(
            spec_version="syn-ver-2",
            version_no="2",
            status=SpecVersionStatus.DRAFT,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
        version(
            spec_version="syn-ver-1",
            version_no="1",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-1"
    assert got.version.status is SpecVersionStatus.EFFECTIVE
    assert len(got.matched) == 1
    assert got.reason_code is None


def test_no_fallback_to_newest_when_older_version_is_the_only_one_in_force() -> None:
    candidates = (
        version(
            spec_version="syn-ver-1",
            version_no="1",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 3, 1),
        ),
        version(
            spec_version="syn-ver-2",
            version_no="2",
            effective_from=date(2026, 6, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=date(2026, 4, 15))

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND
    assert got.matched == ()


# --------------------------------------------------------------------------- #
# §10.4  `model_id` 先过滤（F6）：不同型号互不相干                                #
# --------------------------------------------------------------------------- #


def test_versions_of_other_models_do_not_create_phantom_ambiguity() -> None:
    candidates = (
        version(
            spec_version="syn-ver-a",
            model_id="syn-model-a",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
        version(
            spec_version="syn-ver-b",
            model_id="syn-model-b",
            version_no="2",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-a"
    assert got.version.status is SpecVersionStatus.EFFECTIVE
    assert len(got.matched) == 1  # 命中数只统计同型号，不得把两个型号叠成 2
    assert got.reason_code is None


def test_mixing_other_model_versions_does_not_change_the_result() -> None:
    """对照组：把同型号版本单独选一次、再把若干他型号版本混进去选一次，两次结论必须全等。"""
    own = version(
        spec_version="syn-ver-a",
        model_id="syn-model-a",
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )
    foreign = version(
        spec_version="syn-ver-b",
        model_id="syn-model-b",
        version_no="2",
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )
    foreign_second = version(
        spec_version="syn-ver-c",
        model_id="syn-model-c",
        version_no="3",
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )
    bare = select_spec_version((own,), model_id="syn-model-a", detection_date=_IN_DATE)
    mixed = select_spec_version(
        (foreign, own, foreign_second), model_id="syn-model-a", detection_date=_IN_DATE
    )

    assert bare.version == mixed.version
    assert bare.reason_code == mixed.reason_code
    assert len(bare.matched) == len(mixed.matched)
    assert bare.matched == mixed.matched
    assert foreign.status is SpecVersionStatus.EFFECTIVE


def test_selecting_another_model_afterwards_changes_the_version() -> None:
    """同一批候选换 `model_id` 就是另一条版本链，不允许跨型号串味。"""
    candidates = (
        version(
            spec_version="syn-ver-a",
            model_id="syn-model-a",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
        version(
            spec_version="syn-ver-b",
            model_id="syn-model-b",
            version_no="2",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_spec_version(candidates, model_id="syn-model-b", detection_date=_IN_DATE)

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-b"
    assert got.reason_code is None


# --------------------------------------------------------------------------- #
# §10.5  候选顺序不变性：证明没有 newest / first-wins 兜底                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "order",
    [
        (0, 1, 2),
        (0, 2, 1),
        (1, 0, 2),
        (1, 2, 0),
        (2, 0, 1),
        (2, 1, 0),
    ],
)
def test_shuffling_candidates_preserves_the_selected_version(order: tuple[int, int, int]) -> None:
    candidates = (
        version(
            spec_version="syn-ver-1",
            version_no="1",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 3, 1),
        ),
        version(
            spec_version="syn-ver-2",
            version_no="2",
            effective_from=date(2026, 3, 1),
            effective_to=date(2026, 6, 1),
        ),
        version(
            spec_version="syn-ver-3",
            version_no="3",
            effective_from=date(2026, 6, 1),
            effective_to=None,
        ),
    )
    shuffled = tuple(candidates[index] for index in order)
    got = select_spec_version(shuffled, model_id="syn-model-a", detection_date=_IN_DATE)

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-2"
    assert got.version.version_no == "2"
    assert got.reason_code is None


def test_shuffling_an_ambiguous_set_keeps_both_matched_and_no_version() -> None:
    candidates = (
        version(spec_version="syn-ver-1", effective_from=date(2026, 1, 1), effective_to=None),
        version(
            spec_version="syn-ver-2",
            version_no="2",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    forward = select_spec_version(candidates, model_id="syn-model-a", detection_date=_IN_DATE)
    reversed_ = select_spec_version(
        tuple(reversed(candidates)), model_id="syn-model-a", detection_date=_IN_DATE
    )

    assert forward.reason_code == reversed_.reason_code == SPEC_VERSION_AMBIGUOUS
    assert {item.spec_version for item in forward.matched} == {
        item.spec_version for item in reversed_.matched
    }
    assert forward.version is None and reversed_.version is None
    assert len(forward.matched) == len(reversed_.matched) == 2


# --------------------------------------------------------------------------- #
# §10.6  `select_by_exact_version`：rejudge 的精确入口                           #
# --------------------------------------------------------------------------- #


def test_select_by_exact_version_picks_the_named_one_ignoring_the_window() -> None:
    """精确选择不重算窗口：`effective_to` 已过期的版本也能被显式指定（rejudge 需要它）。"""
    candidates = (
        version(
            spec_version="syn-ver-1", effective_from=date(2026, 1, 1), effective_to=date(2026, 3, 1)
        ),
        version(
            spec_version="syn-ver-2",
            version_no="2",
            status=SpecVersionStatus.RETIRED,
            effective_from=date(2026, 3, 1),
            effective_to=None,
        ),
    )
    got = select_by_exact_version(candidates, spec_version="syn-ver-2")

    assert got.version is not None
    assert got.version.spec_version == "syn-ver-2"
    assert got.version.status is SpecVersionStatus.RETIRED
    assert len(got.matched) == 1
    assert got.reason_code is None


def test_select_by_exact_version_accepts_draft_because_explicit_selection_is_trusted() -> None:
    candidates = (
        version(
            spec_version="syn-ver-draft",
            status=SpecVersionStatus.DRAFT,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_by_exact_version(candidates, spec_version="syn-ver-draft")

    assert got.version is not None
    assert got.version.status is SpecVersionStatus.DRAFT
    assert got.reason_code is None


def test_select_by_exact_version_with_duplicated_spec_version_is_data_corruption() -> None:
    candidates = (
        version(spec_version="syn-ver-1", effective_from=date(2026, 1, 1), effective_to=None),
        version(
            spec_version="syn-ver-1",
            version_no="1-b",
            effective_from=date(2026, 1, 1),
            effective_to=None,
        ),
    )
    got = select_by_exact_version(candidates, spec_version="syn-ver-1")

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_AMBIGUOUS
    assert len(got.matched) == 2


def test_select_by_exact_version_unknown_is_not_found() -> None:
    got = select_by_exact_version((), spec_version="syn-ver-absent")

    assert got.version is None
    assert got.reason_code == SPEC_VERSION_NOT_FOUND
    assert got.matched == ()


# --------------------------------------------------------------------------- #
# §7.2 / F10  `evaluate_or_raise`：缺标准是**阻断**，不产出 `Judgment`            #
# --------------------------------------------------------------------------- #


def test_evaluate_or_raise_with_no_matching_spec_item_raises() -> None:
    candidates = (spec(closed_range("20", "30")),)
    with pytest.raises(SpecNotFoundError) as caught:
        evaluate_or_raise(
            measurement(),
            candidates,
            item_code="syn-absent",
            standard_kind=StandardKind.CUSTOMER,
            policy=policy(),
        )

    error = caught.value
    assert error.reason_code == SPEC_MISSING  # 异常的 reason_code ≠ Judgment 的那一列
    assert error.spec_version is None
    assert error.item_code == "syn-absent"
    assert error.standard_kind is StandardKind.CUSTOMER


def test_evaluate_or_raise_ambiguous_spec_item_also_raises_instead_of_picking_first() -> None:
    candidates = (spec(closed_range("20", "30")), spec(closed_range("40", "50")))
    with pytest.raises(SpecNotFoundError) as caught:
        evaluate_or_raise(
            measurement(),
            candidates,
            item_code="syn-code",
            standard_kind=StandardKind.CUSTOMER,
            policy=policy(),
        )

    error = caught.value
    assert error.reason_code == SPEC_MISSING
    assert error.spec_version == ""  # 多条命中时不隐瞒「不是单条」


def test_evaluate_or_raise_with_unique_hit_evaluates_through_the_full_chain() -> None:
    candidates = (spec(closed_range("20", "30")),)
    got = evaluate_or_raise(
        measurement(text="31.0"),
        candidates,
        item_code="syn-code",
        standard_kind=StandardKind.CUSTOMER,
        policy=policy(),
    )

    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR
