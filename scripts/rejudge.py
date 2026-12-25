"""PLAN M4 完成标准第二条点名的重判 / 差异脚本。

阶段一（一-A）两个子命令，**都只读**：

* ``replay`` —— 用当前代码复现一次历史运行，与已保存结果逐条比对；
* ``diff``   —— 比较两次运行**已保存**的结果有什么不同。

两者是**并列的两个能力**（第 3 版 W-3 / §4.1）：``diff`` 绝不消费重算结果，
``replay`` 的不一致也绝不改写 ``diff`` 的结论。CLI 的 ``diff`` 默认**不跑** replay，
需要时显式加 ``--with-replay``。

阶段二（授权范围二）新增一个子命令，**这是唯一会写库的那个**：

* ``run`` —— 捕获基线 → 指定版本重算 → 自动出差异（契约六 §4.8.6）。

退出码（契约 §4.9 / 阶段二 ``run`` 另有一套，见 §4.8.6）
--------------------------------------------------------

``replay`` / ``diff``（§4.9）：

==== ==================================================
0    完成（``diff`` **有差异也是 0**；``replay`` 得 reproduced）
1    复现不一致（replay 得 inconsistent）
2    用法错误（缺参 / ``from == to`` / 未知子命令 / 未知选项）
3    运行不存在（批次或 run 读不到）
4    无法复现（replay 得 unreproducible）
5    快照校验失败（能解析出来，但 C1–C5 对不上）
==== ==================================================

``run``（§4.8.6，**不复用上面 4 / 5 的含义**）：

==== ==========================================================
0    完成（**含命中复用**：没有新运行也没有结果变化，如实报告）
2    用法错误（``--field-item-map`` 不是 JSON 对象 / 值不是字符串 等）
3    批次不存在
4    **重判被阻断**（``blocked_code`` 非 None；正文带码与原因）
5    差异计算失败（**重判已成功落库**，但读不到某一侧运行）
6    **基线不可用**（无基线 / 多条 ``is_current=True`` / 显式基线读不到或不可比较）
==== ==========================================================

同一个数值在两个子命令里含义不同是不幸的，但改数值会让阶段一已封存的契约失效；
所以做法是：**数值沿用，含义在 §4.8.6 里单独写死**，调用方按子命令查表。
**6 是本版为 `run` 新增的**：基线不可用不是「批次不存在」（3），也不是「重判被阻断」
（4）—— 它在写库**之前**就被发现，单独成一个码才不会让调用方按错口径排查。

退出码与 ``--json`` **无关**：``--json`` 只改变正文形态。出错时**也必须给理由**
（``--json`` 下写在 ``error`` 键里），不允许只给码。

**5 与 6 都不意味着「什么都没发生」** —— 5 是**重判已经落库**、只是差异没算出来，
正文必须带实际 ``run_id`` / ``reused`` / 是否产生新运行；把 5 说成「未生效」会让
调用方盲目重试。6 才是「一次都没跑」。

怎么起这个脚本
--------------

必须**按模块**起，不能按脚本路径起：

    python -m scripts.rejudge --db-url sqlite:///... diff --from-run-id A --to-run-id B

``python scripts/rejudge.py`` 会把 ``sys.path[0]`` 设成 ``scripts/`` 目录本身，
``from config.settings import load_settings`` 因此找不到工程根 ⇒ 进程在 import 阶段
就崩（退出码 1，且**不是**本契约里任何一个码）。``-m`` 走的是模块搜索路径，
配合工程根在 ``PYTHONPATH`` 里才是**真实可执行**的入口。

    python -m scripts.rejudge run --batch-id B --spec-version V2 --json
    python -m scripts.rejudge run --batch-id B --baseline-run-id <run-id> --json

为什么 ``diff`` 有差异仍返回 0
------------------------------

"有差异"是**结论**，不是**故障**。把它变成非零会让调用方无法区分"比较成功了、
确实有差异"与"比较根本没跑成"。发现差异后的动作（要不要重判、要不要告警）
由调用方按内容决定，不由退出码决定。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config.settings import load_settings
from src.api.deps import default_judgment_policy
from src.application.judgment_diff import RunDifference, diff_runs
from src.application.judgment_query_service import JudgmentQueryService
from src.application.judgment_replay import (
    STATUS_INCONSISTENT,
    STATUS_UNREPRODUCIBLE,
    ReplayReport,
    replay_with_factory,
)
from src.application.judgment_service import BLOCK_BATCH_NOT_FOUND, JudgmentService

EXIT_OK = 0
EXIT_INCONSISTENT = 1
EXIT_USAGE = 2
EXIT_RUN_NOT_FOUND = 3
EXIT_UNREPRODUCIBLE = 4
EXIT_VERIFICATION_FAILED = 5

# `run` 子命令的退出码（§4.8.6）：数值沿用上面两个常量，但含义是 §4.8.6 那一张表里的
# 「重判被阻断 / 差异计算失败」，**不是** replay 的「无法复现 / 快照校验失败」。
EXIT_RUN_BLOCKED = EXIT_UNREPRODUCIBLE
EXIT_RUN_DIFF_FAILED = EXIT_VERIFICATION_FAILED
# 基线不可用。**只属于 `run`**（阶段二新增，不影响阶段一已封存的 0–5）：
# 无基线 / 多条 is_current=True / 显式指定的基线读不到或不属本批次 / 不是成功运行。
EXIT_BASELINE_UNAVAILABLE = 6


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rejudge",
        description="M4-a3 历史复现与已保存结果的差异比较（阶段一：只读）",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="覆盖配置里的数据库 URL（便于对一次性库跑契约用例）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    replay = sub.add_parser("replay", help="用当前代码复现一次历史运行")
    replay.add_argument("--batch-id", required=True)
    replay.add_argument("--run-id", required=True)
    replay.add_argument("--json", action="store_true", dest="as_json")

    diff = sub.add_parser("diff", help="比较两次运行已保存的结果")
    diff.add_argument("--batch-id", required=True)
    diff.add_argument("--from-run-id", required=True)
    diff.add_argument("--to-run-id", required=True)
    diff.add_argument(
        "--with-replay",
        action="store_true",
        help="额外跑一次复现检查（输出分栏，不参与差异判定）",
    )
    diff.add_argument("--json", action="store_true", dest="as_json")

    run = sub.add_parser(
        "run",
        help="指定版本重算一次并自动出差异（阶段二：**唯一会写库**的子命令）",
    )
    run.add_argument("--batch-id", required=True)
    run.add_argument(
        "--spec-version",
        default=None,
        help="显式指定标准版本；不给 ⇒ 走既有按「型号 + 检测日期」的自动选择",
    )
    run.add_argument(
        "--field-item-map",
        default=None,
        dest="field_item_map",
        help="JSON 对象（field_name → item_code）；不给 ⇒ 空映射 ⇒ 全项 NOT_JUDGED（N-7）",
    )
    run.add_argument(
        "--baseline-run-id",
        default=None,
        dest="baseline_run_id",
        help=(
            "显式指定基线运行（§4.7.1）；不给 ⇒ 自动捕获 is_current=True 那次。"
            "必须在写库之前存在、属于本批次、且是一次成功的运行"
        ),
    )
    run.add_argument("--json", action="store_true", dest="as_json")
    return parser


def _session_factory(db_url: str | None) -> sessionmaker[Any]:
    url = db_url if db_url is not None else load_settings().db_url.get_secret_value()
    engine = create_engine(url)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _emit(payload: dict[str, object], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return
    for key, value in payload.items():
        print(f"{key}: {value}")


def _error(reason: str, detail: str, *, as_json: bool) -> None:
    _emit({"error": reason, "detail": detail}, as_json=as_json)


# --------------------------------------------------------------------------- #
# 文本渲染                                                                      #
# --------------------------------------------------------------------------- #


def _diff_payload(
    difference: RunDifference,
    reports: Mapping[str, ReplayReport] | None,
) -> dict[str, object]:
    """`diff` 的**一份** JSON 正文：差异字段在根层，`replay` 是嵌套的一段。

    为什么必须合成一个文档
    ----------------------

    早先的写法是"先打印 diff 的 JSON，再打印一行中文标题，再打印每个 run 的 JSON"。
    那不是一份 JSON —— 是若干份被**非 JSON 文本**隔开拼起来的东西：
    `json.loads(stdout)` 会直接失败，调用方只能自己按行切分，而切分规则本身又成了
    一份口头契约。把它合成一个文档后，调用方只有一条路径：`json.loads(stdout)`。

    `replay` 为 `null` 表示"这次没跑复现"（默认就是这个：§4.1 的 diff 不消费重算）。
    跑了的场合键是两个 run id，**两侧都给** —— 只有一侧会让"另一侧怎么了"变成沉默。
    """
    payload: dict[str, object] = dict(dataclasses.asdict(difference))
    payload["replay"] = (
        None
        if reports is None
        else {run_id: dataclasses.asdict(report) for run_id, report in sorted(reports.items())}
    )
    return payload


def _emit_diff(
    difference: RunDifference,
    reports: Mapping[str, ReplayReport] | None,
    *,
    as_json: bool,
) -> None:
    if as_json:
        print(
            json.dumps(
                _diff_payload(difference, reports),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        )
        return
    _render_diff_text(difference)
    if reports is None:
        return
    print("replay: 复现检查（不参与差异判定）")
    for run_id in sorted(reports):
        print(f"replay[{run_id}]:")
        _render_replay_text(reports[run_id])


def _render_diff_text(difference: RunDifference) -> None:
    print(f"batch_id: {difference.batch_id}")
    print(f"from_run_id: {difference.from_run_id}")
    print(f"to_run_id: {difference.to_run_id}")
    comp = difference.input
    print(
        "input: "
        f"identity_digest_equal={comp.identity_digest_equal} "
        f"readings_digest_equal={comp.readings_digest_equal} "
        f"mapping_equal={comp.mapping_equal} "
        f"input_change_scope={list(comp.input_change_scope)}"
    )
    if comp.input_parse_error is not None:
        print(f"input_parse_error: {comp.input_parse_error}")
    print(
        "versions: "
        f"spec_version_equal={difference.spec_version_equal} "
        f"spec_digest_equal={difference.spec_digest_equal} "
        f"policy_version_equal={difference.policy_version_equal}"
    )
    batch = difference.batch
    if batch is not None:
        print(
            "batch: "
            f"{batch.before_quality_status} -> {batch.after_quality_status} | "
            f"{batch.before_workflow_status} -> {batch.after_workflow_status} | "
            f"ctq_veto {batch.before_ctq_veto} -> {batch.after_ctq_veto}"
        )
    added, removed, changed, unchanged, ambiguous = difference.counts
    print(
        "counts: "
        f"added={added} removed={removed} changed={changed} "
        f"unchanged={unchanged} ambiguous={ambiguous}"
    )
    for record in difference.records:
        print(
            f"  record[{record.change}] {record.record_key}: "
            f"{record.before_quality_status} -> {record.after_quality_status} | "
            f"{record.before_workflow_status} -> {record.after_workflow_status}"
        )
        for item in record.items:
            if item.ambiguity_reason is not None:
                print(f"    item[ambiguous] reason={item.ambiguity_reason}")
                continue
            print(
                f"    item[{item.change}] {item.item_code}/{item.standard_kind}: "
                f"{item.before_rule_status} -> {item.after_rule_status} "
                f"fields={list(item.changed_fields)}"
            )
    for item in difference.ambiguous_items:
        print(
            f"  ambiguous: record={item.record_key} "
            f"spec_item_id={item.before_spec_item_id or item.after_spec_item_id} "
            f"reason={item.ambiguity_reason}"
        )


def _render_replay(report: ReplayReport, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(dataclasses.asdict(report), ensure_ascii=False, sort_keys=True, default=str)
        )
        return
    _render_replay_text(report)


def _render_replay_text(report: ReplayReport) -> None:
    print(f"run_id: {report.run_id}")
    print(f"status: {report.status}")
    print(f"verification_ok: {report.verification_ok}")
    if report.failed_checks:
        print(f"failed_checks: {list(report.failed_checks)}")
    print(f"checked_items: {report.checked_items}")
    print(f"mismatched: {len(report.mismatched_items)}")
    for item in report.mismatched_items:
        print(
            f"  mismatch: {item.record_key}/{item.item_code} "
            f"{item.field}: saved={item.saved} recomputed={item.recomputed}"
        )
    print(f"consistent: {report.consistent}")
    saved_records, recomputed_records = report.record_counts
    saved_items, recomputed_items = report.item_counts
    print(f"record_counts: saved={saved_records} recomputed={recomputed_records}")
    print(f"item_counts: saved={saved_items} recomputed={recomputed_items}")


# --------------------------------------------------------------------------- #
# 子命令                                                                        #
# --------------------------------------------------------------------------- #


def _checks_are_verification(checks: Sequence[str]) -> bool:
    return any(check.startswith("c") and check[1:2].isdigit() for check in checks)


def _replay_exit_code(report: ReplayReport) -> int:
    """一份复现报告 ⇒ 它对应的退出码；区分「解析不出来」与「能解析但对不上」。

    后者是校验失败（5），前者是没法复现（4）—— 两者成因不同，处置也不同，
    压成一个码会让调用方无从分辨"该修数据"还是"该升级代码"。
    """
    if report.status == STATUS_UNREPRODUCIBLE:
        if not report.verification_ok and _checks_are_verification(report.failed_checks):
            return EXIT_VERIFICATION_FAILED
        return EXIT_UNREPRODUCIBLE
    if report.status == STATUS_INCONSISTENT:
        return EXIT_INCONSISTENT
    return EXIT_OK


def _run_replay(args: argparse.Namespace, factory: sessionmaker[Any]) -> int:
    report = replay_with_factory(factory, batch_id=args.batch_id, run_id=args.run_id)
    if report is None:
        _error(
            "run_not_found",
            f"batch_id={args.batch_id} run_id={args.run_id}",
            as_json=args.as_json,
        )
        return EXIT_RUN_NOT_FOUND
    _render_replay(report, args.as_json)
    return _replay_exit_code(report)


def _run_diff(args: argparse.Namespace, factory: sessionmaker[Any]) -> int:
    if args.from_run_id == args.to_run_id:
        _error(
            "same_run",
            "前后运行相同：自比较恒为无差异，拒绝执行（§4.7.1）",
            as_json=args.as_json,
        )
        return EXIT_USAGE
    difference = diff_runs(
        factory,
        batch_id=args.batch_id,
        from_run_id=args.from_run_id,
        to_run_id=args.to_run_id,
    )
    if difference is None:
        _error(
            "run_not_found",
            f"batch_id={args.batch_id} from={args.from_run_id} to={args.to_run_id}",
            as_json=args.as_json,
        )
        return EXIT_RUN_NOT_FOUND
    # `--with-replay` 时两侧都跑完再统一出参：早退会让"另一侧怎么样了"永远沉默。
    reports: dict[str, ReplayReport] | None = None
    exit_code = EXIT_OK
    if args.with_replay:
        reports = {}
        for run_id in (args.from_run_id, args.to_run_id):
            report = replay_with_factory(factory, batch_id=args.batch_id, run_id=run_id)
            if report is None:
                _error("run_not_found", f"run_id={run_id}", as_json=args.as_json)
                return EXIT_RUN_NOT_FOUND
            reports[run_id] = report
            # 退出码取**第一个非 0**（`from` 侧优先）：两侧都失败时也得给一个确定的码，
            # 而两份失败报告都完整留在正文里，调用方仍看得见另一侧出了什么事。
            if exit_code == EXIT_OK:
                exit_code = _replay_exit_code(report)
    _emit_diff(difference, reports, as_json=args.as_json)
    return exit_code


# --------------------------------------------------------------------------- #
# 阶段二：`run` —— 捕获基线 → 指定版本重算 → 自动出差异（§4.8.6 契约六）        #
# --------------------------------------------------------------------------- #


def _str_mapping_of(raw: Mapping[Any, Any], *, where: str) -> dict[str, str]:
    """**逐值**要求字符串；不做 `str(value)` 强转（与 codec 的 `_str_mapping_of` 同口径）。

    `str(value)` 的害处：`1` / `true` / `null` / `["a"]` 都会变成一个"看起来正常"的
    item_code，而它映射到的标准项**根本不存在** ⇒ 全项 `NOT_JUDGED`。那不是 fail-closed，
    那是把一次手误伪装成一次"判定过了、只是都没过"的结论 —— 而这两件事的处置完全不同。
    """
    built: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError(f"{where} 的键必须是字符串：{type(key).__name__}")
        if not isinstance(value, str):
            raise ValueError(f"{where}[{key!r}] 的值必须是字符串，实际是 {type(value).__name__}")
        built[key] = value
    return built


def _parse_field_item_map(raw: str | None) -> dict[str, str]:
    """解析 `--field-item-map`；**不给 ⇒ 空映射**，这不是"默认填充"。

    「不给」不是错误：映射由**调用方注入**（§4.3），空映射的后果是**全项
    `NOT_JUDGED`** —— 那是 N-7 既定的 fail-closed 语义，不是悄悄替调用方猜了一份映射。
    反过来，**给了却不是 JSON 对象、或值不是字符串** ⇒ 用法错误（退出码 2）：那是命令
    写错了，让它静默变成"全项 NOT_JUDGED"会把一次手误伪装成一次成功的判定。
    """
    if raw is None or raw.strip() == "":
        return {}
    loaded: Any = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError("--field-item-map 必须是 JSON 对象（field_name → item_code）")
    return _str_mapping_of(loaded, where="--field-item-map")


class _BaselineRefusal(NamedTuple):
    """基线不可用：**在写库之前**就被发现的拒绝，附带要说清的成因。"""

    reason: str
    detail: str


def _resolve_baseline(
    query: JudgmentQueryService,
    batch_id: str,
    explicit: str | None,
) -> str | _BaselineRefusal:
    """定基线（§4.7.1 / §4.7.5 第 ① 步）；返回 run id，或一条**拒绝**。

    三条硬规矩：

    1. **多 current 直接阻断，不静默取一条**。`is_current` 是**服务事务的维护目标**、
       库上**没有唯一约束**（F6）⇒ 读到多条 True 是数据损坏。早先这里「取第一条」，
       而注释却写着"歧义必须被看见" —— 那是把一句纪律写成了注释，然后用一行
       `current[0]` 把它否掉。取哪一条都会让"跟谁比"变成一次无人知晓的选择。
    2. **无基线 ⇒ 拒绝，不先写库再解释成首次判定成功**。`run` 是**重判**命令，
       没有比较基准时它无法完成"自动出差异"这一半；此时写一次判定并报 0，
       等于把"没有可比对象"显示成"首次判定成功"。首次判定走服务/API，不在这个口子。
    3. **基线必须是可比较的成功运行**：`status == "ok"` 且 `blocked_code is None`。
       拿一次阻断运行当基线，`diff` 的一端没有记录行 ⇒ 差异全是 `added`，
       那不是"重判带来的变化"，是"基线本来就什么都没有"。
    """
    runs = query.list_runs(batch_id)
    if explicit is not None:
        matched = [view for view in runs if view.run_id == explicit]
        if not matched:
            return _BaselineRefusal(
                "baseline_not_found",
                f"baseline_run_id={explicit} 在本批次 {batch_id} 里不存在",
            )
        view = matched[0]
        if view.status != "ok" or view.blocked_code is not None:
            return _BaselineRefusal(
                "baseline_not_comparable",
                f"baseline_run_id={explicit} 不是成功运行：status={view.status} "
                f"blocked_code={view.blocked_code}",
            )
        return explicit

    current = tuple(view.run_id for view in runs if view.is_current)
    if not current:
        return _BaselineRefusal(
            "no_baseline",
            f"批次 {batch_id} 还没有任何 is_current=True 的运行 ⇒ 没有比较基准；"
            f"重判不先写库再把它解释成首次判定成功。首次判定请用服务/API 入口",
        )
    if len(current) > 1:
        return _BaselineRefusal(
            "ambiguous_current_baseline",
            f"批次 {batch_id} 有 {len(current)} 条 is_current=True 的运行"
            f"（{list(current)}）⇒ 数据损坏，不静默取其中一条；"
            f"须先修 `judgment_run.is_current` 再重判",
        )
    view = next(item for item in runs if item.run_id == current[0])
    if view.status != "ok" or view.blocked_code is not None:
        return _BaselineRefusal(
            "baseline_not_comparable",
            f"当前运行 {current[0]} 不是成功运行：status={view.status} "
            f"blocked_code={view.blocked_code}",
        )
    return current[0]


def _run_payload(
    *,
    batch_id: str,
    baseline_run_id: str | None,
    new_run_id: str,
    reused: bool,
    spec_version: str | None,
    policy_version: str,
    note: str | None,
    difference: RunDifference | None,
) -> dict[str, object]:
    """`run` 的**一份** JSON 正文（照 §4.9 第 1 条：整份 stdout 必须能一次 `json.loads`）。

    `policy_version_equal` 在没有差异可比时是 `None` —— 「未知」与「不相等」是两件事，
    不填 `False` 冒充。

    `rejudge_committed` / `new_run_created` 与差异**无关**，只回答"重判有没有生效"。
    它们必须在**成功与差异失败两种情形下都在场**：差异失败时若只留一个 `error`，
    调用方无从判断"要不要重试"，而重试正是这里最该避免的动作。
    """
    return {
        "batch_id": batch_id,
        "baseline_run_id": baseline_run_id,
        "new_run_id": new_run_id,
        "reused": reused,
        "spec_version": spec_version,
        "policy_version": policy_version,
        "policy_version_equal": (None if difference is None else difference.policy_version_equal),
        "note": note,
        "diff": None if difference is None else _diff_payload(difference, None),
        "rejudge_committed": True,
        "new_run_created": not reused,
        "diff_error": None,
    }


def _diff_failure_payload(
    *,
    batch_id: str,
    baseline_run_id: str,
    new_run_id: str,
    reused: bool,
    spec_version: str | None,
    policy_version: str,
    detail: str,
) -> dict[str, object]:
    """**重判已落库、差异没算出来**时的正文（退出码 5）。

    这里最危险的一种误读，是把 5 当成"这次操作没生效" ⇒ 调用方重试。
    重试在 `reused=False` 时不会回滚任何东西（幂等键的第三/五列已变，会再产生一次
    运行），在 `reused=True` 时也只是再命中一次复用 —— 两种情形下重试都**不会**把
    差异补出来，只会让库里多一枚同义的审计行。所以正文必须把「重判已提交」与
    「差异失败」**分开写**，并明确说出实际 `run_id` 与是否产生新运行。
    """
    return {
        "batch_id": batch_id,
        "baseline_run_id": baseline_run_id,
        "new_run_id": new_run_id,
        "reused": reused,
        "spec_version": spec_version,
        "policy_version": policy_version,
        "policy_version_equal": None,
        "note": (
            "重判已提交：判定结果**已保存**，差异计算失败（diff 为 null）。"
            "已落库的重判不因差异失败而回滚，调用方**不得**把它当成「操作未生效」而重试"
        ),
        "diff": None,
        "rejudge_committed": True,
        "new_run_created": not reused,
        "diff_error": detail,
        "error": "diff_failed",
    }


def _emit_run(
    payload: Mapping[str, object],
    difference: RunDifference | None,
    *,
    as_json: bool,
) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))
        return
    for key in (
        "batch_id",
        "baseline_run_id",
        "new_run_id",
        "reused",
        "spec_version",
        "policy_version",
        "policy_version_equal",
        "rejudge_committed",
        "new_run_created",
    ):
        print(f"{key}: {payload[key]}")
    # `error` / `diff_error` 只在差异失败时出现；文本模式下它们必须**也**打印出来，
    # 否则"只看文本的人"拿到的就是一份看起来正常的成功报告。
    for key in ("error", "diff_error"):
        if payload.get(key) is not None:
            print(f"{key}: {payload[key]}")
    note = payload["note"]
    if note is not None:
        print(f"note: {note}")
    if difference is None:
        return
    print("diff: 与基线**已保存**结果之差（不消费重算结果，§4.1）")
    _render_diff_text(difference)


def _emit_baseline_refusal(refusal: _BaselineRefusal, batch_id: str, *, as_json: bool) -> None:
    """基线不可用（退出码 6）：正文必须说清是**哪一种**不可用。"""
    _emit(
        {
            "error": refusal.reason,
            "detail": refusal.detail,
            "batch_id": batch_id,
            "rejudge_committed": False,
        },
        as_json=as_json,
    )


def _run_run(args: argparse.Namespace, factory: sessionmaker[Any]) -> int:
    """阶段二：捕获基线 → 指定版本重算 → 自动出差异。

    这是**唯一会写库**的子命令（写新判定行与审计行）；`replay` / `diff` 仍只读。
    """
    try:
        field_item_map = _parse_field_item_map(args.field_item_map)
    except (json.JSONDecodeError, ValueError) as exc:
        _error("bad_field_item_map", str(exc), as_json=args.as_json)
        return EXIT_USAGE

    query = JudgmentQueryService(factory)
    # ⓪ 批次存在性 —— 必须在基线之前判：基线那一步只能看到"这个批次有没有运行"，
    #    分不清「批次不存在」与「批次还没判过」，而两者在契约里是**两个码**（3 / 6）。
    if query.get(args.batch_id) is None:
        _error("batch_not_found", f"batch_id={args.batch_id}", as_json=args.as_json)
        return EXIT_RUN_NOT_FOUND

    # ① 基线捕获 —— **必须在触发重判之前**（§4.7.5）。重判会翻转 `is_current` 指针，
    #    先重判再回头读，读到的就是新那次 ⇒ baseline 恒等于 new_run_id ⇒ 差异永远为零，
    #    而"零差异"是最容易让人放松警惕的一种假信号。
    baseline = _resolve_baseline(query, args.batch_id, args.baseline_run_id)
    if isinstance(baseline, _BaselineRefusal):
        _emit_baseline_refusal(baseline, args.batch_id, as_json=args.as_json)
        return EXIT_BASELINE_UNAVAILABLE
    baseline_run_id = baseline

    # ② 重算（阶段二契约四 §4.8.4）。policy 来自组合根的**默认快照**、不可按次覆盖
    #    ⇒ 指定版本重判用的是**当前** policy，不是历史 policy（§4.3）。
    service = JudgmentService(session_factory=factory, policy=default_judgment_policy())
    outcome = service.run_batch(
        batch_id=args.batch_id,
        field_item_map=field_item_map,
        spec_version=args.spec_version,
    )
    if outcome.blocked_code is not None:
        missing_batch = outcome.blocked_code == BLOCK_BATCH_NOT_FOUND
        detail = f"blocked_code={outcome.blocked_code} reason={outcome.reason}"
        if outcome.blocked_detail is not None:
            detail = f"{detail} detail={outcome.blocked_detail}"
        _error(
            "batch_not_found" if missing_batch else "run_blocked",
            detail,
            as_json=args.as_json,
        )
        return EXIT_RUN_NOT_FOUND if missing_batch else EXIT_RUN_BLOCKED

    reused = outcome.reused
    new_run_id = outcome.run_id

    # ③ 差异。两侧不等才比 —— 相等意味着这次什么都没产生（命中复用且复用的是基线那次）。
    difference: RunDifference | None = None
    note: str | None = None
    if baseline_run_id == new_run_id:
        # §4.4 的**三条**缺一不可：`reused=True` + 实际生效的 run_id + 那句话。
        note = f"复用既有运行 {new_run_id}，未产生新结果"
    else:
        if reused:
            # 复用的是**另一条历史运行**（不是基线那次）：运行数不会增加，但差异照样要出
            # —— 两端的语义变成「基准 vs 被复用的那次」，与"这次新算了什么"无关。
            note = f"复用既有运行 {new_run_id}（不是基线那次），未产生新运行"
        # 两条失败路径（抛异常 / 返回 None）都往这一个变量里写 ⇒ 必须在 try 之前
        # 显式声明成 `str | None`。不声明的话 mypy 会把「首次赋值处」的类型当变量类型，
        # 于是 else 分支再赋 None 就报 assignment 不兼容（`str` vs `str | None`）。
        failure_detail: str | None = None
        try:
            difference = diff_runs(
                factory,
                batch_id=args.batch_id,
                from_run_id=baseline_run_id,
                to_run_id=new_run_id,
            )
        except Exception as exc:
            # 收口：`diff_runs` 抛出的任何异常都不能越过 CLI 边界 —— 越过就是 traceback
            # 加退出码 1，调用方既拿不到契约里的码，也拿不到重判其实已经落库这件事。
            difference = None
            failure_detail = f"diff_runs 抛出 {type(exc).__name__}: {exc}"
        else:
            failure_detail = (
                None
                if difference is not None
                else f"读不到某一侧运行：batch_id={args.batch_id} "
                f"from={baseline_run_id} to={new_run_id}"
            )
        if failure_detail is not None:
            # 重判**已经落库**了；这里的失败只属于差异这一半。正文必须把两半分开写，
            # 否则调用方会把「差异没算出来」读成「重判没生效」⇒ 盲目重试。
            _emit_run(
                _diff_failure_payload(
                    batch_id=args.batch_id,
                    baseline_run_id=baseline_run_id,
                    new_run_id=new_run_id,
                    reused=reused,
                    spec_version=outcome.spec_version,
                    policy_version=outcome.policy_version,
                    detail=failure_detail,
                ),
                None,
                as_json=args.as_json,
            )
            return EXIT_RUN_DIFF_FAILED

    _emit_run(
        _run_payload(
            batch_id=args.batch_id,
            baseline_run_id=baseline_run_id,
            new_run_id=new_run_id,
            reused=reused,
            spec_version=outcome.spec_version,
            policy_version=outcome.policy_version,
            note=note,
            difference=difference,
        ),
        difference,
        as_json=args.as_json,
    )
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """入口；返回退出码（契约 §4.9；`run` 另按 §4.8.6）。"""
    args = _build_parser().parse_args(argv)
    factory = _session_factory(args.db_url)
    if args.command == "replay":
        return _run_replay(args, factory)
    if args.command == "run":
        return _run_run(args, factory)
    return _run_diff(args, factory)


if __name__ == "__main__":
    sys.exit(main())
