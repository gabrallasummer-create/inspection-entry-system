"""M4-a2 §5 / §12 / §13 / §14 的常驻用例 —— **先红后绿**的红侧证据。

被测 `src/application/judgment_service.py` 当前**不存在**，本文件此刻必然红
（`ModuleNotFoundError`）；红本身就是「先补失败用例」阶段的产物。

本文件只测该模块的**纯函数**（不连数据库、不跑迁移、不起 HTTP）：输入投影 §5.1、
记录分组 §12、判重 §13.2、缺项 §13.1、FORMULA 变量供给 §14。

三条必须在这里钉死的口径：

* `project_measurement` 是一次**不筛选**的映射：`needs_review=True` 必须原样带出
  （裁不裁是内核第 0 步的事）；这里提前过滤会让重复录入在界面上被显示成
  「低置信未确认」而不是「重复，转查重」，§13.2 点出的正是这个坑。
* `Decimal` 一律由**源文本**构造（`Decimal(str)`），绝不经 float。`Decimal("0.1")`
  与 `Decimal(0.1)` 是两个值，后者是二进制近似。
* 缺读数走 `missing_reading_measurement`，产出一条 `numeric=None` 的 `Measurement`：
  跳过该项 = 批次被聚合成「全合格」，这是绝对禁止的。

约定（与 `tests/unit/test_judgment_*.py` 同系列一致）：

* 一律用合成命名：`syn-field` / `syn-code` / `syn-group`；
* 断言不只打一项：映射打取值 + 类型 + 文本，判重打「命中」与「不命中」两个方向。
"""

# 被测模块 `src/application/judgment_service.py` 尚不存在，ruff 的 isort 因此无法把它
# 判定为 first-party（会把它与同一段的 `src.domain` 拆开）。下面的 import 段按**实现
# 落地后**的形态书写；落地后本行抑制即失效、可删，届时 `ruff check` 仍应全绿。
# ruff: noqa: I001

from collections.abc import Mapping, Sequence
from decimal import Decimal

from src.application.judgment_service import (
    Reading,
    duplicate_record_keys,
    formula_environment,
    missing_reading_measurement,
    project_measurement,
    record_key_of,
)
from src.domain.extraction.types import Qualifier
from src.domain.extraction.validation import ANOMALY_DUPLICATE_FIELD
from src.domain.judgment.types import Measurement

#: 「未提供归一化值」哨兵：默认跟着 `raw_text`；显式 `None` 表示「原文在、读不出数」。
_UNSET = object()

#: 字段名 → 标准项编码的注入映射（N-7：由调用方注入，缺省为空 ⇒ fail-closed）。
_FIELD_ITEM_MAP: Mapping[str, str] = {
    "syn-trusted": "a",
    "syn-review": "b",
    "syn-unparsed": "c",
    "syn-uncertain": "d",
    "syn-duplicate": "e",
}


# --------------------------------------------------------------------------- #
# fixture 工厂（全关键字传参；`Reading` 是 NamedTuple）                          #
# --------------------------------------------------------------------------- #


def reading(
    *,
    page_no: int = 1,
    field_name: str = "syn-field",
    raw_text: str = "12.5",
    normalized_value: object = _UNSET,
    unit: str | None = None,
    value_qualifier: str = "none",
    value_uncertainty: str | None = None,
    uncertainty_invalid: bool = False,
    needs_review: bool = False,
    review_reasons: tuple[str, ...] = (),
    group_key: str | None = None,
    record_no: int | None = None,
) -> Reading:
    """一条合成读数（对应 join 后的 `extracted_field` + `scan_page` 行）。

    `normalized_value` 用哨兵而不是直接用 `None` 作默认：`None` 携带的是
    「原文读得到、解析不出数」这个事实（§5.3 第 1 条），必须**显式**传入才成立，
    不能因为漏传参数而静默落到同一个分支。

    默认 `raw_text="12.5"` 与默认 `normalized_value` 一致：读数正常时的形态。
    """
    value_text: str | None
    if normalized_value is _UNSET:
        value_text = raw_text
    elif normalized_value is None:
        value_text = None
    else:
        value_text = str(normalized_value)
    return Reading(
        page_no=page_no,
        field_name=field_name,
        raw_text=raw_text,
        normalized_value=value_text,
        unit=unit,
        value_qualifier=value_qualifier,
        value_uncertainty=value_uncertainty,
        uncertainty_invalid=uncertainty_invalid,
        needs_review=needs_review,
        review_reasons=review_reasons,
        group_key=group_key,
        record_no=record_no,
    )


def _environment(
    readings: Sequence[Reading], *, declared: tuple[str, ...]
) -> Mapping[str, Decimal]:
    """统一的变量环境构造入口（共享 `_FIELD_ITEM_MAP`，避免逐用例重抄映射表）。"""
    return formula_environment(readings, declared=declared, field_item_map=_FIELD_ITEM_MAP)


# --------------------------------------------------------------------------- #
# §12 记录分组：两级优先                                                        #
# --------------------------------------------------------------------------- #


def test_key_uses_group_and_record_when_both_are_present() -> None:
    key = record_key_of(group_key="syn-group", record_no=3, page_no=7)

    assert "syn-group" in key
    assert "3" in key


def test_key_falls_back_to_page_when_record_no_is_missing() -> None:
    """回落分支的产物必须带页号，且**不含**「None」字样 —— 把 None 拼进 key
    会让所有回落的读数塌缩成同一个身份（`str(None)` 是不区分对象的哨兵字符串）。"""
    key = record_key_of(group_key="syn-group", record_no=None, page_no=7)

    assert "7" in key
    assert "None" not in key


def test_key_falls_back_to_page_when_group_key_is_missing() -> None:
    key = record_key_of(group_key=None, record_no=3, page_no=7)

    assert "7" in key
    assert "None" not in key


def test_key_falls_back_to_page_when_both_are_missing() -> None:
    key = record_key_of(group_key=None, record_no=None, page_no=7)

    assert "7" in key
    assert "None" not in key


def test_the_same_group_and_record_on_different_pages_are_two_records() -> None:
    """首轮返修 P1-2 修掉的缺陷：优先分支原先**不含页身份**（`g:g|r:3`），
    第 7 页与第 8 页的「同组 / 同记录」塌缩成同一个 key；而回落分支 `p:7` 反而有
    页身份 —— 两级优先里重要的那一级反而更松。

    判重键含 `page_no` ⇒ 跨页不会被判重；`_plan_items` 又取第一条 ⇒ 第 8 页的读数
    **根本没进判定**，这是一条完整的漏判路径。两个分支都必须含页身份。"""
    first = record_key_of(group_key="syn-group", record_no=3, page_no=7)
    second = record_key_of(group_key="syn-group", record_no=3, page_no=8)

    assert first != second, f"跨页塌缩成同一个 key：{first!r}"
    assert first == "p:7|g:syn-group|r:3"
    assert second == "p:8|g:syn-group|r:3"


def test_the_preferred_branch_still_merges_readings_of_one_page() -> None:
    """同一页上的「同组 / 同记录」仍是**一条**记录（分组口径没被 P1-2 改掉，
    改掉的只是「跨页也合并」这一条）。"""
    first = record_key_of(group_key="syn-group", record_no=3, page_no=7)
    second = record_key_of(group_key="syn-group", record_no=3, page_no=7)

    assert first == second == "p:7|g:syn-group|r:3"


def test_different_record_no_on_the_same_page_yields_different_keys() -> None:
    first = record_key_of(group_key="syn-group", record_no=3, page_no=7)
    second = record_key_of(group_key="syn-group", record_no=4, page_no=7)

    assert first != second


def test_different_group_keys_never_collide() -> None:
    assert record_key_of(group_key="syn-a", record_no=1, page_no=7) != record_key_of(
        group_key="syn-b", record_no=1, page_no=7
    )


# --------------------------------------------------------------------------- #
# §5.1 输入投影：`ExtractedField` 行 → `Measurement`                            #
# --------------------------------------------------------------------------- #


def test_numeric_value_is_a_decimal_built_from_the_source_text() -> None:
    got = project_measurement(
        reading(raw_text="12.5", normalized_value="12.5"), item_code="syn-code"
    )

    assert got.numeric is not None
    assert isinstance(got.numeric.value, Decimal)
    assert got.numeric.value == Decimal("12.5")
    assert got.numeric.raw_text == "12.5"


def test_unit_is_projected_verbatim_and_is_never_folded() -> None:
    """单位**原样**带出：折叠（换算到规范单位）是 `convert` 的职责，叠两次会错。"""
    got = project_measurement(reading(raw_text="12.5", unit="syn-unit"), item_code="syn-code")

    numeric = got.numeric
    assert numeric is not None
    assert numeric.unit == "syn-unit"


def test_qualifier_is_parsed_from_the_column() -> None:
    got = project_measurement(reading(raw_text="12.5", value_qualifier="<="), item_code="syn-code")

    numeric = got.numeric
    assert numeric is not None
    assert numeric.qualifier is Qualifier.LE


def test_uncertainty_is_built_from_the_source_text() -> None:
    got = project_measurement(
        reading(raw_text="12.5", value_uncertainty="0.10"), item_code="syn-code"
    )

    numeric = got.numeric
    assert numeric is not None
    assert numeric.uncertainty == Decimal("0.10")
    assert str(numeric.uncertainty) == "0.10"
    assert numeric.uncertainty_invalid is False


def test_uncertainty_invalid_flag_is_projected_verbatim() -> None:
    """「写了不确定度但用不了」（`None + True`）与「根本没写」（`None + False`）
    是两种事实，不能合并成一个 false 值。"""
    got = project_measurement(
        reading(raw_text="12.5", value_uncertainty=None, uncertainty_invalid=True),
        item_code="syn-code",
    )

    numeric = got.numeric
    assert numeric is not None
    assert numeric.uncertainty is None
    assert numeric.uncertainty_invalid is True


def test_needs_review_is_projected_verbatim_and_is_not_filtered_out() -> None:
    """「低置信」由内核第 0 步短路成 `NOT_JUDGED / untrusted_value`，**不需要**投影层
    提前替它做决定；这里若把它过滤掉，重复录入的处置动作会从「查重」退化成「重扫」。"""
    got = project_measurement(
        reading(raw_text="12.5", needs_review=True, review_reasons=("syn-low-confidence",)),
        item_code="syn-code",
    )

    assert got.needs_review is True
    assert got.review_reasons == ("syn-low-confidence",)


# --------------------------------------------------------------------------- #
# §5.3 坑 1： qualifier 为 "none" ≠ 有值                                        #
# --------------------------------------------------------------------------- #


def test_missing_normalized_value_yields_none_value_even_with_a_none_qualifier() -> None:
    """不可解析时该列**仍然写着** `"none"` —— 判断「有没有数值」必须看
    `normalized_value`，**不能**看 `value_qualifier`：当它有值会得到假结论，
    整条丢弃则让该检测项从记录里消失（批次被聚合成全合格）。"""
    got = project_measurement(
        reading(raw_text="-", normalized_value=None, value_qualifier="none"),
        item_code="syn-code",
    )

    assert got.numeric is not None
    assert got.numeric.value is None
    assert got.numeric.qualifier is Qualifier.NONE
    assert got.numeric.raw_text == "-"


# --------------------------------------------------------------------------- #
# §5.1 坑 2：`Decimal` 禁止走 float                                            #
# --------------------------------------------------------------------------- #


def test_decimal_is_never_built_through_float() -> None:
    """`Decimal(0.1)` 是 float（二进制）路径 ⇒ `0.10000000000000000555…`；
    源文本路径 `Decimal("0.1")` 必须与之**不等**，否则实现已退化。"""
    got = project_measurement(reading(raw_text="0.1", normalized_value="0.1"), item_code="syn-code")

    numeric = got.numeric
    assert numeric is not None
    assert str(numeric.value) == "0.1"
    assert numeric.value != Decimal(0.1)
    assert not isinstance(numeric.value, float)


def test_scale_of_the_source_text_is_preserved() -> None:
    """尾随零也是事实：`"2.500"` 不能变成 `2.5`（§11 同源的不变量）。"""
    got = project_measurement(
        reading(raw_text="2.500", normalized_value="2.500"), item_code="syn-code"
    )

    numeric = got.numeric
    assert numeric is not None
    assert str(numeric.value) == "2.500"


# --------------------------------------------------------------------------- #
# §13.1 缺项（标准里有、读数没有）                                              #
# --------------------------------------------------------------------------- #


def test_missing_reading_measurement_is_fielded_but_has_no_numeric() -> None:
    """缺读数**不能**跳过：产出一条 `numeric=None` 的 `Measurement`，
    让内核走 `NOT_JUDGED / result_missing`，判定结果里看得见缺的是哪一项。"""
    got = missing_reading_measurement(item_code="syn-code")

    assert got.field_name == "syn-code"
    assert got.raw_text == ""
    assert got.numeric is None


def test_missing_reading_measurement_is_a_measurement_instance() -> None:
    """类型也是契约：它不是 `None`、不是空元组，而是一个合法 `Measurement`。"""
    got = missing_reading_measurement(item_code="syn-code")

    assert isinstance(got, Measurement)
    assert got.needs_review is False


# --------------------------------------------------------------------------- #
# §13.2 判重：先判重，再判定                                                    #
# --------------------------------------------------------------------------- #


def test_duplicate_key_is_reported_for_the_same_ownership_tuple() -> None:
    """判据沿用 `validation.py:201` 的 `(page_no, group_key, record_no, field_name)`。"""
    first = reading(page_no=2, field_name="syn-field", group_key="syn-group", record_no=3)
    second = reading(page_no=2, field_name="syn-field", group_key="syn-group", record_no=3)

    got = duplicate_record_keys((first, second))

    assert isinstance(got, frozenset)
    assert got
    assert all(isinstance(key, str) for key in got)


def test_the_same_field_name_on_another_page_is_not_a_duplicate() -> None:
    """不同页 ⇒ 不同记录：把 `page_no` 吃掉的「跨页合并」会把无关记录并成一条。"""
    first = reading(page_no=2, field_name="syn-field", group_key="syn-group", record_no=3)
    second = reading(page_no=3, field_name="syn-field", group_key="syn-group", record_no=3)

    got = duplicate_record_keys((first, second))

    assert got == frozenset()


def test_another_field_name_in_the_same_record_is_not_a_duplicate() -> None:
    first = reading(page_no=2, field_name="syn-first", group_key="syn-group", record_no=3)
    second = reading(page_no=2, field_name="syn-second", group_key="syn-group", record_no=3)

    got = duplicate_record_keys((first, second))

    assert got == frozenset()


def test_distinct_records_in_one_batch_report_nothing() -> None:
    """同一页上的多条记录互不干扰（这里四列齐全 ⇒ 走 §12 的优先分支）。"""
    readings = tuple(
        reading(page_no=1, field_name="syn-field", group_key="syn-group", record_no=index)
        for index in range(3)
    )

    got = duplicate_record_keys(readings)

    assert got == frozenset()


# --------------------------------------------------------------------------- #
# §14 FORMULA 变量供给的可信性                                                  #
# --------------------------------------------------------------------------- #


def test_trusted_reading_is_supplied_as_decimal_from_the_source_text() -> None:
    got = _environment(
        (reading(field_name="syn-trusted", raw_text="2.500", normalized_value="2.500"),),
        declared=("a",),
    )

    assert "a" in got
    assert isinstance(got["a"], Decimal)
    assert got["a"] == Decimal("2.500")
    assert str(got["a"]) == "2.500"


def test_reading_flagged_for_review_is_not_supplied() -> None:
    got = _environment(
        (reading(field_name="syn-review", normalized_value="1.0", needs_review=True),),
        declared=("b",),
    )

    assert "b" not in got
    assert dict(got) == {}


def test_reading_without_normalized_value_is_not_supplied() -> None:
    got = _environment(
        (reading(field_name="syn-unparsed", raw_text="-", normalized_value=None),),
        declared=("c",),
    )

    assert "c" not in got
    assert got.get("c") is None


def test_reading_with_invalid_uncertainty_is_not_supplied() -> None:
    got = _environment(
        (
            reading(
                field_name="syn-uncertain",
                normalized_value="1.0",
                value_uncertainty=None,
                uncertainty_invalid=True,
            ),
        ),
        declared=("d",),
    )

    assert "d" not in got
    assert dict(got) == {}


def test_reading_flagged_as_duplicate_is_not_supplied() -> None:
    """重复录入的数**不能**进公式：补进去等于用一份多余的读数参与判定结论本身。"""
    got = _environment(
        (
            reading(
                field_name="syn-duplicate",
                normalized_value="1.0",
                review_reasons=(ANOMALY_DUPLICATE_FIELD,),
            ),
        ),
        declared=("e",),
    )

    assert "e" not in got
    assert got.get("e") is None


def test_untrusted_variables_are_absent_rather_than_filled_with_zero() -> None:
    """「环境里没有这个键」与「这个键的值是 0」是两件极其不同的事：
    补 0 会让 `FORMULA` 拿假数算出结论，而缺键会让内核报
    `FORMULA_UNKNOWN_VARIABLE` ⇒ `NOT_JUDGED`（§14 明令禁止补 0 / 补空串 / 用旧值）。"""
    got = _environment(
        (
            reading(field_name="syn-trusted", raw_text="2.500", normalized_value="2.500"),
            reading(field_name="syn-review", normalized_value="1.0", needs_review=True),
            reading(field_name="syn-unparsed", raw_text="-", normalized_value=None),
        ),
        declared=("a", "b", "c"),
    )

    assert "a" in got
    assert got["a"] == Decimal("2.500")
    assert "b" not in got
    assert "c" not in got
    assert len(got) == 1


# --------------------------------------------------------------------------- #
# N-7 缺映射 fail-closed                                                       #
# --------------------------------------------------------------------------- #


def test_no_injected_mapping_yields_an_empty_environment() -> None:
    """`field_item_map={}` ⇒ 一律不供给（不猜、不按下标对应）。

    每个变量都缺 ⇒ 内核报 `FORMULA_UNKNOWN_VARIABLE` ⇒ `NOT_JUDGED`；这是 fail-closed，
    把它做成「按出现顺序配上声明顺序」会得到一份看着合理、实则编造的公式环境。
    """
    got = formula_environment(
        (reading(field_name="syn-trusted", normalized_value="2.500"),),
        declared=("a",),
        field_item_map={},
    )

    assert isinstance(got, Mapping)
    assert dict(got) == {}
    assert "a" not in got
