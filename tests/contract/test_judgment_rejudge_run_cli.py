"""M4-a3 阶段二 `scripts/rejudge.py run` 的**子进程**契约（§7.2 B8 / B9 + §4.8.6 契约六）。

为什么另起一个文件
------------------

阶段一那份 CLI 契约（`test_judgment_rejudge_cli.py`）造的库只有 `judgment_run` 行 + 快照，
跑得动 `replay` / `diff`，但**跑不动 `run`** —— `run` 要真的读批次、读数、标准版本并落库。
本文件自己造一份**可运行**的一次性库（批次 + 读数 + 两个标准版本 + 标准项）。

不登记 F11（`EXPECTED_TEST_FILES` 清单），照 N-4 先例：那份清单守卫**单测**文件集合，
契约测试另算一类。

与 B1–B7 / B9 的分工：那些是**服务层**（`tests/unit/test_judgment_rejudge_spec_version.py`），
本文件钉的是**进程级**的东西 —— 退出码、一份 JSON、基线捕获发生在重判之前。

启动方式：必须 `python -m scripts.rejudge`
--------------------------------------------

早先这里写的是 `[sys.executable, "scripts/rejudge.py", ...]`（**按脚本路径**起）。
那条命令**根本跑不起来**：解释器会把 `sys.path[0]` 设成 `scripts/` 目录本身，
于是 `from config.settings import load_settings` 找不到工程根 ⇒ 进程在 import 阶段就崩，
退出码恒为 **1**，而 1 不是契约里任何一个码 —— 8 条用例因此全红，且**看不到 stderr**，
真因一度查不出来（这不是被测代码的缺陷，是夹具写错了）。

改成 `-m`（模块搜索路径）+ 工程根进 `PYTHONPATH`，与阶段一那份契约**同一套环境配置**。
本文件**不**为了诊断而临时加任何环境变量：`PYTHONPATH` / `PYTHONDONTWRITEBYTECODE`
是两侧共用的固定配置，不是某一轮调试留下的开关。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

import scripts.rejudge as rejudge_module
from src.api.deps import default_judgment_policy
from src.application.judgment_service import JudgmentService
from src.application.spec_codec import encode_criterion
from src.domain.judgment.types import UnilateralUpper
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.judgment_tables import (
    JudgmentRecord,
    JudgmentRun,
    SpecItem,
    SpecVersion,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

BATCH = "cli-run-batch"
MODEL = "cli-run-model"
V1 = "CLI-RUN-V1"
V2 = "CLI-RUN-V2"
ITEM = "cli_run_item"
FIELD = "cli-run-field"
UNIT = "mm"

# V1 严（usl=0.05，读数 0.09 ⇒ FAIL）／V2 宽（usl=0.50 ⇒ PASS）：
# 两个版本必须**判出不同结果**，否则"跨版本重判有差异"这条断言是空的。
USL_BY_VERSION = {V1: "0.05", V2: "0.50"}

# 映射必须在**所有**调用里一致：它是 `input_digest` 的六类输入之一，
# 前后不一致就没法命中复用（也就测不到"复用另一条历史运行"那条路径）。
MAPPING_JSON = json.dumps({FIELD: ITEM})

NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_RUN_NOT_FOUND = 3
EXIT_RUN_BLOCKED = 4
EXIT_DIFF_FAILED = 5
EXIT_BASELINE_UNAVAILABLE = 6


# --------------------------------------------------------------------------- #
# 一次性库                                                                      #
# --------------------------------------------------------------------------- #


def _seed(db_path: Path) -> None:
    """造一个**跑得动**的批次：一份文档 / 一页 / 一条读数 + 两个标准版本 + 标准项。"""
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    page_id = f"{BATCH}-page-1"
    with factory() as session:
        session.add(
            ScanBatch(
                id=BATCH,
                source="upload",
                uploaded_by="syn-tester",
                file_name="cli-run.png",
                file_digest=f"cli-run-digest-{BATCH}",
                ingest_identity=f"cli-run-identity-{BATCH}",
                digest_protocol="page-bundle-v1",
                byte_size=64,
                page_count=1,
                status="done",
                attempt_count=1,
                failed_stage=None,
                failure_reason=None,
                detection_date=DETECTION_DATE,
                detection_date_source="manual",
                trace_id=f"cli-run-trace-{BATCH}",
                attempt_token=f"cli-run-token-{BATCH}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ScanDocument(
                id=f"{BATCH}-doc-0",
                batch_id=BATCH,
                slot_no=0,
                file_name="cli-run.png",
                storage_prefix=f"{BATCH}/doc-0",
                mime="image/png",
                extension="png",
                byte_size=64,
                page_count=1,
                digest=f"cli-run-doc-{BATCH}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ScanPage(
                id=page_id,
                document_id=f"{BATCH}-doc-0",
                page_no=1,
                orig_path=f"{BATCH}/doc-0/orig/page-1.png",
                page_digest=f"cli-run-page-{BATCH}",
                byte_size=64,
                width=800,
                height=600,
                layout_type="table",
                transform_ref="identity",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ExtractedField(
                id=f"{BATCH}-field-0",
                page_id=page_id,
                field_name=FIELD,
                raw_text="0.09",
                normalized_value="0.09",
                unit=UNIT,
                value_qualifier="none",
                value_uncertainty=None,
                uncertainty_invalid=False,
                confidence=0.95,
                provider="syn-provider",
                provider_version="syn-1",
                source="table_cell",
                group_key=None,
                record_no=None,
                needs_review=False,
                review_reasons="[]",
                anomalies="[]",
                suggestions="[]",
                model_bound_id=MODEL,
                model_state="bound",
                model_binding_basis="exact",
                model_template_applied=False,
                model_evidence=None,
                model_guard=None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for row_id, version, start, end in (
            ("cli-run-ver-v1", V1, date(2026, 1, 1), date(2026, 6, 1)),
            ("cli-run-ver-v2", V2, date(2026, 6, 1), None),
        ):
            encoded = encode_criterion(
                UnilateralUpper(usl=Decimal(USL_BY_VERSION[version]), closed=True)
            )
            session.add(
                SpecVersion(
                    id=row_id,
                    spec_version=version,
                    model_id=MODEL,
                    version_no="V1",
                    status="effective",
                    effective_from=start,
                    effective_to=end,
                    published_by="syn-tester",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.add(
                SpecItem(
                    id=f"{row_id}-item",
                    spec_item_id=f"{row_id}-spec-item",
                    spec_version=version,
                    standard_kind="customer",
                    item_code=ITEM,
                    item_name=f"SYNTHETIC {ITEM}",
                    unit=UNIT,
                    is_ctq=False,
                    compare_target="measured",
                    criterion_type=encoded.criterion_type,
                    criterion_payload=encoded.payload,
                    criterion_digest=encoded.digest,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        session.commit()
    engine.dispose()


def _factory_of(db_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{db_path}")
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _bootstrap(db_path: Path, *, spec_version: str | None = None) -> str:
    """造出**第一条**运行（基线）；返回它的 run id。

    `run` 是**重判**命令 —— 没有基线时它**拒绝写库**（退出码 6，§4.7.5 的口径：
    不先写库再把它解释成首次判定成功）。所以契约用例必须先把基线造出来，而造它的
    正当入口是**服务层**（与 API 侧的首次判定同源），不是"再调一次 CLI" ——
    那会把被测对象当成自己的夹具，也让"基线捕获发生在重判之前"这条失去意义。
    """
    factory = _factory_of(db_path)
    outcome = JudgmentService(session_factory=factory, policy=default_judgment_policy()).run_batch(
        batch_id=BATCH, field_item_map={FIELD: ITEM}, spec_version=spec_version
    )
    assert outcome.blocked_code is None, f"bootstrap 不该被阻断：{outcome.reason}"
    assert outcome.reused is False
    return outcome.run_id


def _run_ids(db_path: Path) -> tuple[str, ...]:
    factory = _factory_of(db_path)
    with factory() as session:
        rows = tuple(
            session.scalars(select(JudgmentRun.id).where(JudgmentRun.batch_id == BATCH)).all()
        )
    return tuple(rows)


def _blocked_run_id(db_path: Path) -> str:
    factory = _factory_of(db_path)
    with factory() as session:
        rows = tuple(
            session.scalars(
                select(JudgmentRun.id).where(
                    JudgmentRun.batch_id == BATCH, JudgmentRun.blocked_code.is_not(None)
                )
            ).all()
        )
    assert len(rows) == 1, rows
    return str(rows[0])


def _force_all_current(db_path: Path) -> None:
    """把该批次所有运行都置成 `is_current=True` —— 造出"多条 current"这种损坏态。

    库上**没有**唯一约束（F6），所以这个状态是插得进去的；正因为它插得进去，
    CLI 才必须显式拒绝而不是静默取一条。
    """
    factory = _factory_of(db_path)
    with factory() as session:
        session.execute(
            update(JudgmentRun).where(JudgmentRun.batch_id == BATCH).values(is_current=True)
        )
        session.commit()


def _record_count_of(db_path: Path, run_id: str) -> int:
    factory = _factory_of(db_path)
    with factory() as session:
        rows = tuple(
            session.scalars(
                select(JudgmentRecord.id).where(
                    JudgmentRecord.batch_id == BATCH, JudgmentRecord.run_id == run_id
                )
            ).all()
        )
    return len(rows)


# --------------------------------------------------------------------------- #
# 子进程：统一环境配置 + 失败诊断                                                #
# --------------------------------------------------------------------------- #

_ENV = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1"}


def _cli(db_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    """真起一个进程跑 `run`；**保留 `CompletedProcess`**，调用方自己挑字段断言。"""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.rejudge",
            "--db-url",
            f"sqlite:///{db_path}",
            *argv,
        ],
        cwd=str(REPO_ROOT),
        env=_ENV,
        capture_output=True,
        text=True,
        check=False,
    )


def _diagnose(done: subprocess.CompletedProcess[str]) -> str:
    """断言失败时**三件套全给**：退出码 + stdout + stderr。

    只断言退出码时，一次"进程 import 就崩"与一次"契约真的被违反"长得一模一样
    （都是码不符）⇒ 只剩 stderr 能区分。把它塞进断言消息，失败时不用再手工复跑。
    """
    return (
        f"\n退出码 = {done.returncode}\n"
        f"--- stdout ---\n{done.stdout}\n"
        f"--- stderr ---\n{done.stderr}\n"
        f"--- end ---"
    )


def _json_of(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """整份 stdout 必须**一次** `json.loads` 成功（§4.9 第 1 条）。"""
    loaded: Any = json.loads(done.stdout)
    assert isinstance(loaded, dict), _diagnose(done)
    return loaded


def _run(db_path: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return _cli(
        db_path,
        "run",
        "--batch-id",
        BATCH,
        "--field-item-map",
        MAPPING_JSON,
        *extra,
    )


# --------------------------------------------------------------------------- #
# B8 / B9：基线捕获与复用报告                                                    #
# --------------------------------------------------------------------------- #


def test_b8_baseline_captured_before_rejudge(tmp_path: Path) -> None:
    """B8：重判前捕获的 baseline ≠ 重判后的 run_id，且 diff 的 `from` 是**重判前**那次。

    这是"零差异假信号"的关键守卫：若先重判再回头读基线，读到的就是新那次
    ⇒ baseline 恒等于 new_run_id ⇒ 差异永远为零。
    """
    db_path = tmp_path / "cli-run.db"
    _seed(db_path)
    baseline = _bootstrap(db_path)

    done = _run(db_path, "--spec-version", V2, "--json")
    assert done.returncode == EXIT_OK, _diagnose(done)
    payload = _json_of(done)

    assert payload["baseline_run_id"] == baseline
    new_run_id = payload["new_run_id"]
    assert baseline != new_run_id, "基线必须来自重判**之前**"

    difference = payload["diff"]
    assert isinstance(difference, dict), _diagnose(done)
    assert difference["from_run_id"] == baseline
    assert difference["to_run_id"] == new_run_id
    assert payload["spec_version"] == V2
    # 两个版本判出不同结果 ⇒ 差异非空（否则这条断言测的是"什么都没发生"）。
    assert difference["counts"][2] >= 1, _diagnose(done)


def test_run_json_is_one_document(tmp_path: Path) -> None:
    """`run --json` 输出**一份**完整 JSON（含 `replay` 恒为 null 的嵌套 diff）。"""
    db_path = tmp_path / "cli-run-json.db"
    _seed(db_path)
    _bootstrap(db_path)
    done = _run(db_path, "--spec-version", V2, "--json")
    assert done.returncode == EXIT_OK, _diagnose(done)
    # 混进任何散文行，整份 stdout 就不再是「一份」JSON（§4.9 第 1 条）。
    assert done.stdout.count("\n") == 1, _diagnose(done)
    payload = _json_of(done)
    assert payload["baseline_run_id"] is not None
    assert payload["reused"] is False
    assert payload["rejudge_committed"] is True
    assert payload["new_run_created"] is True


def test_run_reuse_reports_all_three(tmp_path: Path) -> None:
    """命中复用时三条必须齐全：`reused=True` + 实际 run_id + 「未产生新结果」那句话。"""
    db_path = tmp_path / "cli-run-reuse.db"
    _seed(db_path)
    baseline = _bootstrap(db_path)

    done = _run(db_path, "--spec-version", V1, "--json")
    assert done.returncode == EXIT_OK, _diagnose(done)
    payload = _json_of(done)
    assert payload["reused"] is True
    assert payload["new_run_id"] == baseline
    assert payload["new_run_created"] is False
    note = payload["note"]
    assert isinstance(note, str)
    assert "复用既有运行" in note
    assert "未产生新结果" in note
    # 复用的是**基线那次** ⇒ 两侧相等 ⇒ 没有差异可比（§4.7.1 的自比较禁令）。
    assert payload["diff"] is None


def test_run_reuse_of_another_historical_run(tmp_path: Path) -> None:
    """复用的是**另一条历史运行**（不是基线那次）—— 运行数不增加，差异两端仍然分明。

    §4.8.6 原来写「两值必须不等」，那是**新建运行**时的判据；命中复用时相等是**合法**
    情形。这条用例钉的是第三种组合：有基线、且复用了一条**别的**历史运行
    ⇒ `reused=True` 但两侧**不等** ⇒ 差异照样要出，两端分别是「基线」与「被复用那次」。
    """
    db_path = tmp_path / "cli-run-reuse-other.db"
    _seed(db_path)
    first = _bootstrap(db_path)  # V1（自动选择）

    to_v2 = _run(db_path, "--spec-version", V2, "--json")
    assert to_v2.returncode == EXIT_OK, _diagnose(to_v2)
    second = _json_of(to_v2)["new_run_id"]
    assert second != first

    # 再切回 V1 ⇒ 五列幂等键与**第一条**运行完全一致 ⇒ 复用它，不是复用当前那条。
    back = _run(db_path, "--spec-version", V1, "--json")
    assert back.returncode == EXIT_OK, _diagnose(back)
    payload = _json_of(back)

    assert payload["reused"] is True
    assert payload["new_run_id"] == first, "必须返回被复用的**历史运行**的真实 id"
    assert payload["baseline_run_id"] == second, "基线仍是重判前那次（V2）"
    assert payload["new_run_created"] is False
    # 复用不新增运行：库里仍只有两条 `judgment_run`。
    assert len(_run_ids(db_path)) == 2, _run_ids(db_path)
    note = payload["note"]
    assert isinstance(note, str)
    assert "复用既有运行" in note
    assert "不是基线那次" in note

    difference = payload["diff"]
    assert isinstance(difference, dict), _diagnose(back)
    assert difference["from_run_id"] == second
    assert difference["to_run_id"] == first


# --------------------------------------------------------------------------- #
# 退出码：4 / 3 / 2                                                            #
# --------------------------------------------------------------------------- #


def test_run_blocked_exit_code(tmp_path: Path) -> None:
    """指定一个不存在的版本 ⇒ 退出码 4，正文带 `blocked_code` 与原因。

    基线检查**先于**重判（§4.7.5），所以这条用例必须先造出基线 —— 否则拿到的是 6
    （没有比较基准），而 6 与 4 是两种事实，不能互相顶替。
    """
    db_path = tmp_path / "cli-run-blocked.db"
    _seed(db_path)
    _bootstrap(db_path)
    done = _run(db_path, "--spec-version", "CLI-RUN-NOPE", "--json")
    assert done.returncode == EXIT_RUN_BLOCKED, _diagnose(done)
    payload = _json_of(done)
    assert payload["error"] == "run_blocked"
    assert "SPEC_VERSION_NOT_FOUND" in str(payload["detail"])


def test_run_batch_not_found_exit_code(tmp_path: Path) -> None:
    """批次不存在 ⇒ 退出码 3（与"这个批次还没判过"分开，后者是 6）。"""
    db_path = tmp_path / "cli-run-missing.db"
    _seed(db_path)
    done = _cli(
        db_path,
        "run",
        "--batch-id",
        "cli-run-nope",
        "--field-item-map",
        MAPPING_JSON,
        "--json",
    )
    assert done.returncode == EXIT_RUN_NOT_FOUND, _diagnose(done)
    assert _json_of(done)["error"] == "batch_not_found"


@pytest.mark.parametrize("raw", ["{not json", '{"a": 1'])
def test_run_malformed_json_exit_code(tmp_path: Path, raw: str) -> None:
    """连 JSON 都不是 ⇒ 同样是用法错误 2。"""
    db_path = tmp_path / "cli-run-malformed.db"
    _seed(db_path)
    done = _cli(db_path, "run", "--batch-id", BATCH, "--field-item-map", raw)
    assert done.returncode == EXIT_USAGE, _diagnose(done)


def test_run_field_item_map_not_an_object_exit_code(tmp_path: Path) -> None:
    """`--field-item-map` 不是 JSON 对象 ⇒ 用法错误 2（**不**静默变成全项 NOT_JUDGED）。"""
    db_path = tmp_path / "cli-run-badmap.db"
    _seed(db_path)
    done = _cli(db_path, "run", "--batch-id", BATCH, "--field-item-map", "[1,2]", "--json")
    assert done.returncode == EXIT_USAGE, _diagnose(done)
    assert _json_of(done)["error"] == "bad_field_item_map"


@pytest.mark.parametrize(
    "raw",
    [
        '{"cli-run-field": 1}',
        '{"cli-run-field": true}',
        '{"cli-run-field": null}',
        '{"cli-run-field": ["cli_run_item"]}',
        '{"cli-run-field": {"a": "b"}}',
    ],
)
def test_run_field_item_map_non_string_value_is_rejected(tmp_path: Path, raw: str) -> None:
    """映射的**值**必须逐个是字符串；`str(value)` 强转被禁止。

    `str(value)` 会把 `1` / `true` / `null` / 数组 / 对象都变成一个"看起来正常"的
    item_code，而它指向的标准项**根本不存在** ⇒ 全项 `NOT_JUDGED`。那不是 fail-closed，
    是把一次手误伪装成一次"判定过了、只是都没过"的结论 —— 两者处置完全不同。
    """
    db_path = tmp_path / f"cli-run-badvalue-{abs(hash(raw))}.db"
    _seed(db_path)
    before = len(_run_ids(db_path))

    done = _cli(db_path, "run", "--batch-id", BATCH, "--field-item-map", raw, "--json")
    assert done.returncode == EXIT_USAGE, _diagnose(done)
    payload = _json_of(done)
    assert payload["error"] == "bad_field_item_map"
    # 服务**没被调用** ⇒ 一行都没写（既没有结论行也没有审计行）。
    assert len(_run_ids(db_path)) == before, _run_ids(db_path)


# --------------------------------------------------------------------------- #
# 退出码 6：基线不可用（写库之前就被发现）                                        #
# --------------------------------------------------------------------------- #


def test_run_without_baseline_refuses_before_writing(tmp_path: Path) -> None:
    """没有比较基准 ⇒ **在重判之前**明确报告，且不写库。

    旧实现先跑重判、落一整套行，再回头用一句 note 说"库里没有基线运行"
    ⇒ "没有可比对象"被显示成"首次判定成功"。重判的前提是有得可重判；
    首次判定走服务 / API 入口，不在这个口子里。
    """
    db_path = tmp_path / "cli-run-nobaseline.db"
    _seed(db_path)
    assert _run_ids(db_path) == ()

    done = _run(db_path, "--json")
    assert done.returncode == EXIT_BASELINE_UNAVAILABLE, _diagnose(done)
    payload = _json_of(done)
    assert payload["error"] == "no_baseline"
    assert "没有比较基准" in str(payload["detail"])
    assert payload["rejudge_committed"] is False
    # 关键：一次都没写。基线必须在写库**之前**就被发现不可用。
    assert _run_ids(db_path) == (), _run_ids(db_path)


def test_run_ambiguous_current_baseline_refuses(tmp_path: Path) -> None:
    """多条 `is_current=True` ⇒ 阻断，**不**静默取第一条。

    「同批次只允许一个 current」是服务事务的**维护目标**，库上**没有唯一约束**（F6）
    ⇒ 这个状态插得进去。旧实现取 `current[0]`，而注释写着"歧义必须被看见" ——
    那是把一句纪律写成注释，再用一行代码把它否掉。取哪一条都会让"跟谁比"变成一次
    无人知晓的选择。
    """
    db_path = tmp_path / "cli-run-ambiguous.db"
    _seed(db_path)
    _bootstrap(db_path)
    _run(db_path, "--spec-version", V2, "--json")
    assert len(_run_ids(db_path)) == 2
    _force_all_current(db_path)

    done = _run(db_path, "--spec-version", V1, "--json")
    assert done.returncode == EXIT_BASELINE_UNAVAILABLE, _diagnose(done)
    payload = _json_of(done)
    assert payload["error"] == "ambiguous_current_baseline"
    assert payload["rejudge_committed"] is False
    # 拒绝发生在写库之前 ⇒ 运行数**不**增加。
    assert len(_run_ids(db_path)) == 2, _run_ids(db_path)


def test_run_explicit_baseline_is_used(tmp_path: Path) -> None:
    """`--baseline-run-id` 显式给定 ⇒ 用它，而不是自动捕获的那条。"""
    db_path = tmp_path / "cli-run-explicit.db"
    _seed(db_path)
    first = _bootstrap(db_path)
    _run(db_path, "--spec-version", V2, "--json")  # 当前变成 V2 那次

    done = _run(db_path, "--spec-version", V1, "--baseline-run-id", first, "--json")
    assert done.returncode == EXIT_OK, _diagnose(done)
    payload = _json_of(done)
    assert payload["baseline_run_id"] == first
    # 显式基线 == 被复用的那条 ⇒ 两侧相等 ⇒ 无差异可比。
    assert payload["reused"] is True
    assert payload["diff"] is None


def test_run_explicit_baseline_not_found_refuses(tmp_path: Path) -> None:
    """显式基线在本批次里读不到 ⇒ 6（`baseline_not_found`）。"""
    db_path = tmp_path / "cli-run-explicit-missing.db"
    _seed(db_path)
    _bootstrap(db_path)
    done = _run(db_path, "--baseline-run-id", "cli-run-no-such-run", "--json")
    assert done.returncode == EXIT_BASELINE_UNAVAILABLE, _diagnose(done)
    assert _json_of(done)["error"] == "baseline_not_found"


def test_run_explicit_baseline_not_comparable_refuses(tmp_path: Path) -> None:
    """显式基线是一次**阻断**运行 ⇒ 6（`baseline_not_comparable`）。

    拿阻断运行当基线，`diff` 的一端没有记录行 ⇒ 差异全是 `added`，那不是
    "重判带来的变化"，而是"基线本来就什么都没有"。
    """
    db_path = tmp_path / "cli-run-explicit-blocked.db"
    _seed(db_path)
    _bootstrap(db_path)
    blocked = _cli(
        db_path,
        "run",
        "--batch-id",
        BATCH,
        "--field-item-map",
        MAPPING_JSON,
        "--spec-version",
        "CLI-RUN-NOPE",
        "--json",
    )
    assert blocked.returncode == EXIT_RUN_BLOCKED, _diagnose(blocked)
    blocked_run_id = _blocked_run_id(db_path)

    done = _run(db_path, "--spec-version", V2, "--baseline-run-id", blocked_run_id, "--json")
    assert done.returncode == EXIT_BASELINE_UNAVAILABLE, _diagnose(done)
    assert _json_of(done)["error"] == "baseline_not_comparable"


# --------------------------------------------------------------------------- #
# 退出码 5：重判已落库、差异没算出来                                            #
# --------------------------------------------------------------------------- #


def _boom(*_args: object, **_kwargs: object) -> None:
    raise RuntimeError("差异计算被刻意打坏（反例夹具）")


def test_run_diff_failure_still_reports_the_committed_rejudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """差异失败 ⇒ 退出码 5，正文必须**如实说明重判已经生效**。

    最危险的误读是把 5 当成"这次操作没生效" ⇒ 调用方重试。重试**不会**把差异补出来：
    `reused=False` 时幂等键已变，只会再产生一次运行；`reused=True` 时只是再命中一次
    复用。所以正文必须**分开写**两件事 —— 「重判已提交」（`rejudge_committed` /
    `new_run_created` / 实际 `run_id` / `reused`）与「差异失败原因」（`diff_error`）。

    这条用例在**进程内**跑（不在子进程里），因为要 `monkeypatch` 掉 `diff_runs`：
    子进程里没有注入点，而"差异调用抛异常"这条路径此前根本没收口。
    """
    db_path = tmp_path / "cli-run-difffail.db"
    _seed(db_path)
    baseline = _bootstrap(db_path)

    monkeypatch.setattr(rejudge_module, "diff_runs", _boom)
    code = rejudge_module.main(
        [
            "--db-url",
            f"sqlite:///{db_path}",
            "run",
            "--batch-id",
            BATCH,
            "--field-item-map",
            MAPPING_JSON,
            "--spec-version",
            V2,
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == EXIT_DIFF_FAILED, captured.out + captured.err

    payload_loaded: Any = json.loads(captured.out)
    assert isinstance(payload_loaded, dict), captured.out
    assert payload_loaded["error"] == "diff_failed"
    assert payload_loaded["rejudge_committed"] is True
    assert payload_loaded["new_run_created"] is True
    assert payload_loaded["reused"] is False
    assert payload_loaded["baseline_run_id"] == baseline
    new_run_id = payload_loaded["new_run_id"]
    assert new_run_id != baseline
    assert "RuntimeError" in str(payload_loaded["diff_error"])
    assert "差异计算失败" in str(payload_loaded["note"])
    assert payload_loaded["diff"] is None

    monkeypatch.undo()
    # **新判定仍已保存**：那次运行的结论行在库里，且不是复用出来的。
    assert _record_count_of(db_path, str(new_run_id)) >= 1


def test_run_diff_failure_payload_stays_one_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """差异失败时正文**同样**是一份 JSON（`--json` 不因为出错就退回散文）。"""
    db_path = tmp_path / "cli-run-difffail-json.db"
    _seed(db_path)
    _bootstrap(db_path)
    monkeypatch.setattr(rejudge_module, "diff_runs", _boom)
    code = rejudge_module.main(
        [
            "--db-url",
            f"sqlite:///{db_path}",
            "run",
            "--batch-id",
            BATCH,
            "--field-item-map",
            MAPPING_JSON,
            "--spec-version",
            V2,
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == EXIT_DIFF_FAILED, captured.out
    assert captured.out.count("\n") == 1, captured.out
    assert json.loads(captured.out)["error"] == "diff_failed"


def test_run_text_mode_reports_the_same_facts(tmp_path: Path) -> None:
    """**文本模式**（`--json` 是开关，**不带才是默认形态**）必须同样印出重判状态。

    只测 JSON 是不够的：`_emit_run` 的 JSON 分支只要一行 `json.dumps`，
    文本分支是逐 key `print` 的一条循环 —— 两个分支**不是同一段代码**。
    若把 `rejudge_committed` / `new_run_created` 只写进 JSON 分支，
    "只看文本的人"在差异失败时会拿到一份看起来正常的成功报告，
    而那正是 §4.8.6「差异失败要走口语实说明」要防的误读。

    本条同时补上覆盖率缺口：第二轮实测 `scripts/rejudge.py` 91%，
    缺的全部是这段文本渲染（所有契约用例此前都带 `--json`）。
    """
    db_path = tmp_path / "cli-run-text.db"
    _seed(db_path)
    baseline = _bootstrap(db_path)

    done = _run(db_path, "--spec-version", V2)
    assert done.returncode == EXIT_OK, _diagnose(done)
    stdout = done.stdout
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
        assert f"{key}: " in stdout, f"{key} 在文本模式下没印出来\n{_diagnose(done)}"
    assert f"baseline_run_id: {baseline}" in stdout
    assert "rejudge_committed: True" in stdout
    assert "new_run_created: True" in stdout
    # 成功路径**不**出现 `error` / `diff_error` —— 它们只在差异失败时才有。
    # 这里**不能**只查 `"error:" not in stdout`：差异渲染会印 `input_parse_error: …`，
    # 它是同一个子串 ⇒ 会把"成功"误判成"出错"（子串计数的老坑）。
    assert "diff_error:" not in stdout, _diagnose(done)
    assert "error: diff_failed" not in stdout, _diagnose(done)
    assert "input_parse_error:" not in stdout, _diagnose(done)
    # 有差异 ⇒ 文本模式下差异照样印（不是空转）。
    assert "diff:" in stdout, _diagnose(done)


def test_run_diff_failure_text_mode_says_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """文本模式下差异失败：必须是**一段说清楚的话**，而不是一个失败的静默。"""
    db_path = tmp_path / "cli-run-difffail-text.db"
    _seed(db_path)
    _bootstrap(db_path)
    monkeypatch.setattr(rejudge_module, "diff_runs", _boom)
    code = rejudge_module.main(
        [
            "--db-url",
            f"sqlite:///{db_path}",
            "run",
            "--batch-id",
            BATCH,
            "--field-item-map",
            MAPPING_JSON,
            "--spec-version",
            V2,
        ]
    )
    captured = capsys.readouterr()
    assert code == EXIT_DIFF_FAILED, captured.out
    out = captured.out
    assert "error: diff_failed" in out, out
    assert "rejudge_committed: True" in out, out
    assert "new_run_created: True" in out, out
    assert "diff_error: diff_runs 抛出 RuntimeError" in out, out
    # note 里那句"不得当成未生效而重试"必须到达终端 —— 它是给**人**看的。
    assert "不得" in out, out
