"""M4-a3 `scripts/rejudge.py` 的**子进程**契约（§7.1 C 组：C1–C12 + A19 / A20）。

为什么必须是子进程
------------------

退出码是**进程级**的东西。`main()` 返回 5 与 `sys.exit(5)` 在被测代码里是同一条
`return`，只在**进程结束**时才变成调用方看到的码；在进程内调 `main()` 测的是
"函数返回值"，而 argparse 的用法错误根本不走 `return` —— 它 `raise SystemExit(2)`。
要验"调用方实际看到的退出码"，只能真起一个进程。

本文件不登记 F11（`EXPECTED_TEST_FILES` 清单），照 N-4 先例：那份清单守卫的是
**单测**文件集合，契约测试另算一类。

一次性库怎么来的
----------------

`--db-url` 指向 `tmp_path` 下的 sqlite 文件，库由本文件**自己**按生产落库口径造：
快照用 `_canonical_input_of` / `_canonical_context_of` 生成，项行用生产的
`_item_row` 生成。不用 fixture 库（fixture 库的快照是另一套手写串，解析不过）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src.application.judgment_service import (
    Reading,
    _canonical_context_of,
    _canonical_input_of,
    _compute,
    spec_digest_of,
)
from src.application.judgment_service import (
    _item_row as _production_item_row,
)
from src.domain.judgment.types import (
    DUPLICATE_RECORD,
    CompareTarget,
    JudgmentPolicy,
    SpecItem,
    StandardKind,
    UnilateralUpper,
    policy_digest,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import (
    JudgmentItem,
    JudgmentRecord,
    JudgmentRun,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

BATCH = "cli-batch"
SPEC_A = "CLI-V1"
SPEC_B = "CLI-V2"
ITEM_CODE = "cli_item"
FIELD = "cli-field"
NOW = datetime(2026, 1, 1)

POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table=None,
    unit_dimensions=None,
)
POLICY_VERSION = policy_digest(POLICY)

EXIT_OK = 0
EXIT_INCONSISTENT = 1
EXIT_USAGE = 2
EXIT_RUN_NOT_FOUND = 3
EXIT_UNREPRODUCIBLE = 4
EXIT_VERIFICATION_FAILED = 5


# --------------------------------------------------------------------------- #
# 一次性库                                                                      #
# --------------------------------------------------------------------------- #


def _spec_item(*, usl: str = "0.05", spec_version: str = SPEC_A) -> SpecItem:
    return SpecItem(
        spec_item_id=f"cli-spec-item-{usl}-{spec_version}",
        spec_version=spec_version,
        standard_kind=StandardKind.CUSTOMER,
        item_code=ITEM_CODE,
        item_name="CLI ITEM",
        unit="mm",
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=UnilateralUpper(usl=Decimal(usl), closed=True),
    )


def _reading(*, value: str = "0.01", record_no: int = 1) -> Reading:
    return Reading(
        page_no=1,
        field_name=FIELD,
        raw_text=value,
        normalized_value=value,
        unit="mm",
        value_qualifier="none",
        value_uncertainty=None,
        uncertainty_invalid=False,
        needs_review=False,
        review_reasons=(),
        group_key="g",
        record_no=record_no,
    )


def _texts(*, items: tuple[SpecItem, ...], readings: tuple[Reading, ...], spec_version: str):
    spec_digest = spec_digest_of(items)
    return (
        _canonical_input_of(
            batch_id=BATCH,
            readings=readings,
            field_item_map={FIELD: ITEM_CODE},
            spec_version=spec_version,
            policy_version=POLICY_VERSION,
            spec_digest=spec_digest,
        ),
        _canonical_context_of(
            policy=POLICY,
            spec_version=spec_version,
            spec_digest=spec_digest,
            spec_items=items,
        ),
    )


def _write_run(
    session: Session,
    *,
    run_id: str,
    items: tuple[SpecItem, ...],
    readings: tuple[Reading, ...],
    spec_version: str,
    tamper: dict[str, Any] | None = None,
    drop_context: bool = False,
) -> str:
    """按生产口径落一次运行；返回 `input_snapshot` 原文（便于后续篡改）。"""
    outcome = _compute(
        readings=readings, spec_items=items, field_item_map={FIELD: ITEM_CODE}, policy=POLICY
    )
    assert isinstance(outcome, tuple), "本夹具只接受成功运行"
    input_text, context_text = _texts(items=items, readings=readings, spec_version=spec_version)
    session.add(
        JudgmentRun(
            id=run_id,
            batch_id=BATCH,
            spec_version=spec_version,
            policy_version=POLICY_VERSION,
            input_digest=sha256(input_text.encode("utf-8")).hexdigest(),
            input_snapshot=input_text,
            context_snapshot="" if drop_context else context_text,
            status="ok",
            blocked_code=None,
            blocked_detail=None,
            record_count=len(outcome),
            is_current=run_id == "run-b",
            started_at=NOW,
            finished_at=NOW,
        )
    )
    for keyed in outcome:
        record_id = f"{run_id}-{keyed.record_key}"
        session.add(
            JudgmentRecord(
                id=record_id,
                batch_id=BATCH,
                record_key=keyed.record_key,
                run_id=run_id,
                spec_version=spec_version,
                policy_version=POLICY_VERSION,
                input_digest=sha256(input_text.encode("utf-8")).hexdigest(),
                quality_status=keyed.record.quality_status.value,
                workflow_status=keyed.record.workflow_status.value,
                duplicate=keyed.record.reason_code == DUPLICATE_RECORD,
                ctq_veto=keyed.record.ctq_veto,
                reason_code=keyed.record.reason_code,
                reason=keyed.record.reason,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for judgment in keyed.record.judgments:
            row: JudgmentItem = _production_item_row(
                record_id, judgment, spec_version, POLICY_VERSION, NOW
            )
            if tamper is not None:
                for name, value in tamper.items():
                    setattr(row, name, value)
            session.add(row)
    return input_text


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """同一批次下两次运行：`run-a`（标准 A）/ `run-b`（标准 B，判据更宽）。"""
    path = tmp_path / "cli-contract.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    with factory() as session:
        session.add(
            ScanBatch(
                id=BATCH,
                source="upload",
                uploaded_by="cli-tester",
                file_name="cli.png",
                file_digest="cli-digest",
                ingest_identity="cli-identity",
                digest_protocol="page-bundle-v1",
                byte_size=64,
                page_count=1,
                status="done",
                attempt_count=1,
                failed_stage=None,
                failure_reason=None,
                detection_date=None,
                detection_date_source=None,
                trace_id="cli-trace",
                attempt_token="cli-token",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        _write_run(
            session,
            run_id="run-a",
            items=(_spec_item(usl="0.05", spec_version=SPEC_A),),
            readings=(_reading(),),
            spec_version=SPEC_A,
        )
        _write_run(
            session,
            run_id="run-b",
            items=(_spec_item(usl="0.06", spec_version=SPEC_B),),
            readings=(_reading(),),
            spec_version=SPEC_B,
        )
        # 两个"复现不了一致"的运行另起一批 id，避免与上面的 diff 用例互相干扰。
        # 后三次运行的**读数各不相同**：同批次 + 同记录键 + 同版本 + 同输入摘要会撞
        # `uq_judgment_record_identity`（五列幂等键）—— 那不是"另一次运行"，是同一组行。
        _write_run(
            session,
            run_id="run-drift",
            items=(_spec_item(usl="0.05", spec_version=SPEC_A),),
            readings=(_reading(value="0.02"),),
            spec_version=SPEC_A,
            tamper={"usl": "0.09"},  # 只改**保存行**：快照说 0.05，库里写 0.09
        )
        _write_run(
            session,
            run_id="run-empty",
            items=(_spec_item(usl="0.05", spec_version=SPEC_A),),
            readings=(_reading(value="0.03"),),
            spec_version=SPEC_A,
            drop_context=True,
        )
        _write_run(
            session,
            run_id="run-tampered",
            items=(_spec_item(usl="0.05", spec_version=SPEC_A),),
            readings=(_reading(value="0.04"),),
            spec_version=SPEC_A,
        )
        row = session.get(JudgmentRun, "run-tampered")
        assert row is not None
        # 改一个**等长**的读数 ⇒ 长度前缀不变、仍然解析得出来，但 `input_digest`
        # 对不上 ⇒ 校验失败（5），不是"解析不出来"（4）。
        row.input_snapshot = row.input_snapshot.replace("0.04", "0.07", 1)
        session.commit()
    engine.dispose()
    return path


def _cli(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-m", "scripts.rejudge", "--db-url", f"sqlite:///{db_path}", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


# --------------------------------------------------------------------------- #
# C1–C12                                                                        #
# --------------------------------------------------------------------------- #


def test_c1_a_plain_diff_exits_zero(db_path: Path) -> None:
    """C1：两 run 都存在 ⇒ 退出码 0。"""
    done = _cli(
        db_path, "diff", "--batch-id", BATCH, "--from-run-id", "run-a", "--to-run-id", "run-b"
    )
    assert done.returncode == EXIT_OK, done.stderr


def test_c2_a_diff_with_differences_still_exits_zero(db_path: Path) -> None:
    """C2：**有差异也是 0** —— 有差异是结论，不是故障。"""
    done = _cli(
        db_path, "diff", "--batch-id", BATCH, "--from-run-id", "run-a", "--to-run-id", "run-b"
    )
    assert done.returncode == EXIT_OK, done.stderr
    assert "changed=1" in done.stdout, done.stdout
    assert "counts:" in done.stdout, done.stdout


def test_c3_a_reproduced_replay_exits_zero(db_path: Path) -> None:
    """C3：复现一致 ⇒ 0。"""
    done = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "run-a")
    assert done.returncode == EXIT_OK, done.stderr
    assert "status: reproduced" in done.stdout, done.stdout


def test_c4_an_inconsistent_replay_exits_one(db_path: Path) -> None:
    """C4：复现不一致 ⇒ 1。"""
    done = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "run-drift")
    assert done.returncode == EXIT_INCONSISTENT, done.stdout
    assert "status: inconsistent" in done.stdout, done.stdout


def test_c5_a_missing_run_argument_exits_two(db_path: Path) -> None:
    """C5：缺 `--from-run-id` ⇒ 2（argparse 的用法错误，不是"比较失败"）。"""
    done = _cli(db_path, "diff", "--batch-id", BATCH, "--to-run-id", "run-b")
    assert done.returncode == EXIT_USAGE, done.stdout


def test_c6_the_same_run_on_both_sides_exits_two(db_path: Path) -> None:
    """C6：`--from X --to X` ⇒ 2，且正文写明"前后运行相同"（不只给码）。"""
    done = _cli(
        db_path, "diff", "--batch-id", BATCH, "--from-run-id", "run-a", "--to-run-id", "run-a"
    )
    assert done.returncode == EXIT_USAGE, done.stdout
    assert "前后运行相同" in done.stdout, done.stdout


def test_c7_an_unknown_subcommand_exits_two(db_path: Path) -> None:
    """C7：未知子命令 ⇒ 2。"""
    done = _cli(db_path, "rebase", "--batch-id", BATCH)
    assert done.returncode == EXIT_USAGE, done.stdout


def test_c8_an_unknown_run_exits_three(db_path: Path) -> None:
    """C8：运行不存在 ⇒ 3。"""
    done = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "nope")
    assert done.returncode == EXIT_RUN_NOT_FOUND, done.stdout
    assert "run_not_found" in done.stdout, done.stdout


def test_c9_an_empty_snapshot_exits_four(db_path: Path) -> None:
    """C9：快照为空 ⇒ 4（无法复现），**不是** 5（5 是"能解析但对不上"）。"""
    done = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "run-empty")
    assert done.returncode == EXIT_UNREPRODUCIBLE, done.stdout
    assert "empty_snapshot" in done.stdout, done.stdout


def test_c10_a_tampered_snapshot_exits_five(db_path: Path) -> None:
    """C10：能解析但 `input_digest` 对不上 ⇒ 5。"""
    done = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "run-tampered")
    assert done.returncode == EXIT_VERIFICATION_FAILED, done.stdout
    assert "c1_input_digest" in done.stdout, done.stdout


def test_c11_json_does_not_change_the_exit_code(db_path: Path) -> None:
    """C11：`--json` 只换正文形态，不改退出码（C4 / C5 各跑一次对照）。"""
    plain = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "run-drift")
    as_json = _cli(db_path, "replay", "--batch-id", BATCH, "--run-id", "run-drift", "--json")
    assert plain.returncode == as_json.returncode == EXIT_INCONSISTENT

    plain_usage = _cli(db_path, "diff", "--batch-id", BATCH, "--to-run-id", "run-b")
    # 用法错误发生在 `parse_args`，`--json` 还没被读到 —— 两边都必须是 2。
    json_usage = _cli(db_path, "diff", "--batch-id", BATCH, "--to-run-id", "run-b", "--json")
    assert plain_usage.returncode == json_usage.returncode == EXIT_USAGE


def test_c12_an_error_always_carries_a_reason(db_path: Path) -> None:
    """C12：出错时**也给理由** —— `--json` 下 `error` 键非空。"""
    done = _cli(
        db_path,
        "replay",
        "--batch-id",
        BATCH,
        "--run-id",
        "nope",
        "--json",
    )
    assert done.returncode == EXIT_RUN_NOT_FOUND
    payload = json.loads(done.stdout)
    assert payload["error"] == "run_not_found"
    assert payload["detail"]


def test_a19_json_is_parseable_and_text_is_readable(db_path: Path) -> None:
    """A19：`--json` 可被 `json.loads`；不带 `--json` 出人类可读文本。"""
    as_json = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-a",
        "--to-run-id",
        "run-b",
        "--json",
    )
    payload = json.loads(as_json.stdout)
    assert payload["from_run_id"] == "run-a"
    assert payload["to_run_id"] == "run-b"

    text = _cli(
        db_path, "diff", "--batch-id", BATCH, "--from-run-id", "run-a", "--to-run-id", "run-b"
    )
    assert "batch_id:" in text.stdout
    assert "counts:" in text.stdout


def test_a20_replay_runs_only_when_asked(db_path: Path) -> None:
    """A20：`diff` 默认**不跑** replay；加 `--with-replay` 才出现，且分栏标注。"""
    plain = _cli(
        db_path, "diff", "--batch-id", BATCH, "--from-run-id", "run-a", "--to-run-id", "run-b"
    )
    assert "replay:" not in plain.stdout

    with_replay = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-a",
        "--to-run-id",
        "run-b",
        "--with-replay",
    )
    assert "复现检查（不参与差异判定）" in with_replay.stdout
    assert "status: reproduced" in with_replay.stdout


# --------------------------------------------------------------------------- #
# C13 – C16：`--json --with-replay` 必须是**一份** JSON                          #
# --------------------------------------------------------------------------- #
#
# 早先的实现是"打印 diff 的 JSON → 打印一行中文标题 → 再打印每个 run 的 JSON"。
# stdout 因此不是一份 JSON 文档，而是若干份被非 JSON 文本隔开的东西：
# `json.loads(stdout)` 直接失败，调用方只能自己按行切 —— 而切分规则本身又成了新的
# 口头契约。下面四条把"一次输出完整 JSON"钉成可执行断言。


def _json_of(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """**整份** stdout 必须是一份合法 JSON —— 不容许多行拼接、不容许混入文本行。"""
    payload: dict[str, Any] = json.loads(done.stdout)
    return payload


def test_c13_diff_json_with_replay_is_a_single_document(db_path: Path) -> None:
    """C13：`diff --json --with-replay` ⇒ stdout 一次 `json.loads` 成功，两侧报告都在。"""
    done = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-a",
        "--to-run-id",
        "run-b",
        "--with-replay",
        "--json",
    )
    assert done.returncode == EXIT_OK, done.stderr
    payload = _json_of(done)
    # 差异字段仍在根层（`--json` 不带 `--with-replay` 时的形状不变）。
    assert payload["from_run_id"] == "run-a"
    assert payload["to_run_id"] == "run-b"
    assert payload["counts"]
    # 两侧复现报告嵌套在 `replay` 里，一次给全。
    assert payload["replay"] is not None
    assert set(payload["replay"]) == {"run-a", "run-b"}
    assert payload["replay"]["run-a"]["status"] == "reproduced"
    assert payload["replay"]["run-b"]["status"] == "reproduced"


def test_c14_json_output_carries_no_prose_lines(db_path: Path) -> None:
    """C14：`--json` 下**不允许**出现非 JSON 行 —— 那行中文标题只能出现在文本模式。"""
    as_json = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-a",
        "--to-run-id",
        "run-b",
        "--with-replay",
        "--json",
    )
    plain = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-a",
        "--to-run-id",
        "run-b",
        "--with-replay",
    )
    assert "复现检查" not in as_json.stdout, as_json.stdout
    assert "复现检查（不参与差异判定）" in plain.stdout
    # 每一行都能各自解析成 JSON 的时代已经结束了：现在只有**一行**。
    assert len(as_json.stdout.strip().splitlines()) == 1


def test_c15_both_sides_failing_are_both_reported(db_path: Path) -> None:
    """C15：两侧都失败 ⇒ **一份** JSON 里两份报告都在，退出码取 `from` 侧。"""
    done = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-empty",
        "--to-run-id",
        "run-tampered",
        "--with-replay",
        "--json",
    )
    # from 侧是 empty_snapshot（4），to 侧是校验失败（5）⇒ 码取**第一个非 0** ⇒ 4。
    assert done.returncode == EXIT_UNREPRODUCIBLE, done.stdout
    payload = _json_of(done)
    assert set(payload["replay"]) == {"run-empty", "run-tampered"}
    # 两侧各自的失败原因都留下来了 —— 不能因为一侧先失败就让另一侧沉默。
    assert payload["replay"]["run-empty"]["status"] == "unreproducible"
    assert "empty_snapshot" in payload["replay"]["run-empty"]["failed_checks"]
    assert "c1_input_digest" in payload["replay"]["run-tampered"]["failed_checks"]


def test_c16_without_replay_the_replay_key_is_null(db_path: Path) -> None:
    """C16：不带 `--with-replay` ⇒ `replay` 恒为 `null`（diff 默认不消费重算 §4.1）。"""
    done = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-a",
        "--to-run-id",
        "run-b",
        "--json",
    )
    payload = _json_of(done)
    assert payload["replay"] is None


def test_c17_an_inconsistent_side_still_exits_one_with_both_reports(db_path: Path) -> None:
    """C17：`from` 侧复现不一致 ⇒ 退出码 1，且**另一侧**的报告照样在正文里。"""
    done = _cli(
        db_path,
        "diff",
        "--batch-id",
        BATCH,
        "--from-run-id",
        "run-drift",
        "--to-run-id",
        "run-a",
        "--with-replay",
        "--json",
    )
    assert done.returncode == EXIT_INCONSISTENT, done.stdout
    payload = _json_of(done)
    assert payload["replay"]["run-drift"]["status"] == "inconsistent"
    assert payload["replay"]["run-a"]["status"] == "reproduced"
    # 完整性计数也随报告一并给出（`--json` 与文本同内容）。
    assert payload["replay"]["run-a"]["record_counts"]
    assert payload["replay"]["run-a"]["item_counts"]
