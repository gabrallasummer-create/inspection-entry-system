"""Judgment trigger and judgment query endpoints (M4-a2 scope §7 / §9.3 / §15.3).

Two endpoints, one write and one read:

* ``POST /api/v1/batches/{batch_id}/judgments``                     — run a judgment;
* ``GET  /api/v1/batches/{batch_id}/judgments``                     — the **current** result;
* ``GET  /api/v1/batches/{batch_id}/judgments/runs``                — every run of the batch;
* ``GET  /api/v1/batches/{batch_id}/judgments/runs/{run_id}``       — one named run.

首轮返修（P1-5）把读端从「一个批次一把抓」改成「按运行身份隔离」：一个批次可能躺着好几次
运行留下的行（旧标准版本 / 旧策略 / 被阻断的那次），把它们一起汇总会让「当前结论」变成
历史与当前的混合体。所以：

* ``GET .../judgments`` 只汇总 ``is_current=True`` 的那次运行 —— 「当前」是**明确的指针**，
  不是「按时间取最新一条」；
* 历史运行走 ``runs`` / ``runs/{run_id}`` 单独取，与当前结果互不污染；
* 阻断的那次运行**也在** ``runs`` 列表里（带 ``blocked_code`` / ``blocked_detail`` /
  ``input_digest``）：复核方判「不通过」的第一条理由就是「阻断只返回 HTTP 错误 ⇒ 事后
  无从复查」。

Boundary rules enforced here:

* **the two columns are two fields** (D-9). Every level that carries a verdict carries
  ``quality_status`` and ``workflow_status`` separately; there is no synthesised ``status``
  and no ``fail_pending``-shaped string anywhere in either response;
* **the three refusals keep three codes** (§7) — spec missing / version not found /
  version ambiguous answer 409 and precision overflow answers 422. They are deliberately
  *not* collapsed into one generic 400 (``errors.py:154-156`` states the same discipline
  for the storage family);
* **messages are built from the stable code, never from ``str(exc)``** (``errors.py:8-9``).
  The only structured extra is ``ErrorResponse.detail``, which carries the service's
  ``blocked_detail`` (``field`` / ``digits`` / ``required`` / ``limit``);
* **existence failures are raised here, not in the service** — ``BATCH_NOT_FOUND`` follows
  ``batches.py:271-275``. The services answer ``None`` / empty tuples instead of raising;
* the read endpoint answers **200** for a batch that has not been judged yet, with both
  columns ``not_judged`` and ``records == []``. "No verdict" is not a 404 and not a ``pass``.

Composition: both services are built **once** in the composition root
(``src/api/deps.build_resources``) and handed to the router through
``get_judgment_service`` / ``get_judgment_query_service``. The router never assembles
them itself — the policy snapshot is a process-wide fact (swapping it changes
``policy_digest``, i.e. forks every persisted judgment row), so it belongs next to the
other lifecycle resources, not per request.
"""

import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from src.api.deps import (
    current_principal,
    get_judgment_query_service,
    get_judgment_service,
    require_batch_access,
)
from src.api.errors import ApiError
from src.application.judgment_query_service import (
    BatchJudgmentView,
    JudgmentAlertPreview,
    JudgmentItemView,
    JudgmentQueryService,
    JudgmentRecordView,
    JudgmentRunView,
)
from src.application.judgment_service import JudgmentService

router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_batch_access)])

JudgmentServiceDep = Annotated[JudgmentService, Depends(get_judgment_service)]
JudgmentQueryDep = Annotated[JudgmentQueryService, Depends(get_judgment_query_service)]

# -- refusal codes (§7): three refusals, three stable codes, never one 400 -----------

BATCH_NOT_FOUND = "BATCH_NOT_FOUND"
#: 指定运行不存在。**不得**回落成「当前结果」或「最新一条」——那正是本轮要消灭的混淆。
RUN_NOT_FOUND = "RUN_NOT_FOUND"

SPEC_MISSING = "SPEC_MISSING"
SPEC_VERSION_NOT_FOUND = "SPEC_VERSION_NOT_FOUND"
SPEC_VERSION_AMBIGUOUS = "SPEC_VERSION_AMBIGUOUS"
INPUT_PRECISION_EXCEEDED = "INPUT_PRECISION_EXCEEDED"
#: 裁定 Q2：读数缺 `field_name`（NULL 或空串）⇒ 与缺标准同通道，**不是**通用 400。
READING_FIELD_NAME_MISSING = "READING_FIELD_NAME_MISSING"

#: 落库失败（含"库里既有状态与本次计算对不上"）⇒ **500，不是 409**。
#:
#: 它**必须**与 `_BLOCKED_HTTP` 里那几条 409 分开：409 说的是「输入有问题，你改完再来」，
#: 500 说的是「我这边没写成，重试或找管理员」。混进 409 会把**我的持久化故障**说成
#: **调用方的输入问题**。
#:
#: 更要紧的是不能让它落到 `_UNKNOWN_BLOCKED`（409 + `JUDGMENT_BLOCKED`）——
#: 那等于把一次明确的持久化失败**洗成一个语义不明的通用判定阻断**，运维侧完全看不出
#: 该去查数据库还是去查输入。未登记的码用通用兜底是给"将来新增码"留的，
#: **不是**给已知的失败模式当遮羞布。
PERSIST_FAILED = "PERSIST_FAILED"

#: 第二轮缺陷 4-B：**记录归属无从判定** ⇒ **409**（数据形状类阻断，与上面那几条同通道）。
#:
#: 触发：读数缺 `group_key` / `record_no` ⇒ 判定侧回落成「一页一条记录」，而同一
#: `item_code` 在这一页有两条及以上读数 ⇒ 无从判断它们属于同一条记录的哪一次测量。
#: 此时取第一条会让其余读数**从未进入判定**，把「漏判」显示成「合格」。
#:
#: 为什么是 409 而不是 500：这是**输入数据缺维度**（抽取侧没把记录归属填出来），
#: 不是服务端的持久化故障。修法是补 `group_key` / `record_no`，重试解决不了 ——
#: 与 `PERSIST_FAILED`（重试可能成功）分属两个通道。
RECORD_OWNERSHIP_UNRESOLVED = "RECORD_OWNERSHIP_UNRESOLVED"

#: 第二轮返修：`judgment_run` **审计行**没写下去 ⇒ **500**。
#:
#: **不许复用 `PERSIST_FAILED`**，两者虽然同为「服务端写失败、500」，但处置相反：
#:
#: * `PERSIST_FAILED` = 「**结论**没落库，本次判定未生效」⇒ 处置是**重跑**，重跑会
#:   重新计算并重新落库，问题自愈；
#: * 本码 = 「**审计**没落库 ⇒ 这次运行**毫无留痕**」⇒ 处置是**先修审计表**；重跑
#:   **补不回**已经丢掉的那次现场 ——「当时喂进去的是什么、为什么没出结论」从库里
#:   永远查不出来了。
#:
#: 合成一个码的后果：运维看到 500 只会无脑重跑，而重跑在本例中恰恰无效，还会让
#: 「审计表坏了」这个真故障一直藏在「偶发 500」里。区分靠**码**，不靠状态码。
AUDIT_WRITE_FAILED = "AUDIT_WRITE_FAILED"

#: ``blocked_code -> (status, message, hint)``. The message is composed from the code, so
#: no branch here ever touches ``str(exc)``.
_BLOCKED_HTTP: dict[str, tuple[int, str, str]] = {
    SPEC_MISSING: (
        409,
        "标准缺失，无法判定该批次",
        "请为该型号补录检测项标准后重新判定",
    ),
    SPEC_VERSION_NOT_FOUND: (
        409,
        "该检测日期上没有生效中的标准版本",
        "请确认批次的检测日期，或补录对应日期生效的标准版本",
    ),
    SPEC_VERSION_AMBIGUOUS: (
        409,
        "该检测日期上有多个同时生效的标准版本",
        "请收敛到唯一生效版本后重新判定",
    ),
    INPUT_PRECISION_EXCEEDED: (
        422,
        "读数精度超出判定上限",
        "请规范化读数后重新判定；系统不会静默舍入后重算",
    ),
    READING_FIELD_NAME_MISSING: (
        409,
        "读数缺少字段名，无法映射到标准项",
        "请为该读数补录 field_name，或核对映射配置后重新判定",
    ),
    PERSIST_FAILED: (
        500,
        "判定结论未能落库，本次判定未生效",
        "请稍后重试；若持续失败请联系管理员检查数据库状态",
    ),
    RECORD_OWNERSHIP_UNRESOLVED: (
        409,
        "读数缺少记录归属，无法区分同一检测项的多次测量",
        "请为该读数补录 group_key / record_no，或核对抽取侧的记录归属配置后重新判定",
    ),
    AUDIT_WRITE_FAILED: (
        500,
        "本次判定的审计记录未能落库，运行现场无法重建",
        "请检查 judgment_run 表状态；重跑补不回已经丢掉的现场，需修复后重新判定",
    ),
}

#: An unregistered block code is a refused judgment, never a silent pass. It keeps its own
#: generic code so the client still sees one stable code instead of a raw internal string.
_UNKNOWN_BLOCKED = (409, "判定被阻断，未产出判定结论", "请检查标准与读数后重新判定")
_UNKNOWN_BLOCKED_CODE = "JUDGMENT_BLOCKED"


# -- request / response models ------------------------------------------------------


class JudgmentRunRequest(BaseModel):
    """``field_name -> item_code`` mapping (§5.2). Extra keys are ignored, never a 400.

    An empty mapping is legal and is **fail-closed**: every standard item then finds no
    reading, so the batch rolls up to ``not_judged`` — no mapping is ever guessed from the
    field order (N-7).
    """

    field_item_map: dict[str, str] = {}


class JudgmentItemResponse(BaseModel):
    spec_item_id: str
    spec_version: str
    policy_version: str
    standard_kind: str
    compare_target: str
    judgment_type: str
    is_ctq: bool
    # Rule-layer verdict: pass / fail / indeterminate / not_judged.
    status: str
    # Audit columns, decimal text (§10.4); never a float.
    measured: str | None
    measured_low: str | None
    measured_high: str | None
    measured_low_closed: bool
    measured_high_closed: bool
    allowed_low: str | None
    allowed_high: str | None
    allowed_low_closed: bool
    allowed_high_closed: bool
    nominal: str | None
    deviation: str | None
    usl: str | None
    lsl: str | None
    exception_type: str | None
    severity: str
    reason_code: str | None
    reason: str


class JudgmentRecordResponse(BaseModel):
    record_key: str
    quality_status: str
    workflow_status: str
    duplicate: bool
    ctq_veto: bool
    reason_code: str | None
    reason: str
    items: tuple[JudgmentItemResponse, ...]


class JudgmentBatchResponse(BaseModel):
    batch_id: str
    quality_status: str
    workflow_status: str
    ctq_veto: bool
    reason_code: str | None
    reason: str
    records: tuple[JudgmentRecordResponse, ...]


class JudgmentRunSummary(BaseModel):
    """一次判定运行的**事实**（含阻断），**不含**结论 —— 结论在它的记录行上。

    ``status == "blocked"`` 时 ``blocked_code`` / ``blocked_detail`` 必非 ``None``：
    这是「当时为什么没出结论」唯一留在库里的证据。``spec_version`` 可 ``None``
    （阻断可能发生在选版本之前）。``quality_status`` / ``workflow_status`` **不在**
    这里 —— 把结论塞进运行行会让「两列」多出一个出处。
    """

    run_id: str
    batch_id: str
    spec_version: str | None
    policy_version: str
    input_digest: str
    status: str
    blocked_code: str | None
    blocked_detail: str | None
    record_count: int
    is_current: bool
    started_at: str
    finished_at: str


class JudgmentRunListResponse(BaseModel):
    batch_id: str
    runs: tuple[JudgmentRunSummary, ...]


class JudgmentRunDetailResponse(BaseModel):
    """一次指定运行的判定结果：两列 + 记录 + 该运行自己的事实，三者分开。"""

    batch_id: str
    quality_status: str
    workflow_status: str
    ctq_veto: bool
    reason_code: str | None
    reason: str
    records: tuple[JudgmentRecordResponse, ...]
    run: JudgmentRunSummary


class JudgmentRunResponse(BaseModel):
    batch_id: str
    run_id: str
    spec_version: str
    policy_version: str
    quality_status: str
    workflow_status: str
    reused: bool
    records: tuple[JudgmentRecordResponse, ...]


# -- view -> response ---------------------------------------------------------------


def _item_response(view: JudgmentItemView) -> JudgmentItemResponse:
    return JudgmentItemResponse(
        spec_item_id=view.spec_item_id,
        spec_version=view.spec_version,
        policy_version=view.policy_version,
        standard_kind=view.standard_kind,
        compare_target=view.compare_target,
        judgment_type=view.judgment_type,
        is_ctq=view.is_ctq,
        status=view.status,
        measured=view.measured,
        measured_low=view.measured_low,
        measured_high=view.measured_high,
        measured_low_closed=view.measured_low_closed,
        measured_high_closed=view.measured_high_closed,
        allowed_low=view.allowed_low,
        allowed_high=view.allowed_high,
        allowed_low_closed=view.allowed_low_closed,
        allowed_high_closed=view.allowed_high_closed,
        nominal=view.nominal,
        deviation=view.deviation,
        usl=view.usl,
        lsl=view.lsl,
        exception_type=view.exception_type,
        severity=view.severity,
        reason_code=view.reason_code,
        reason=view.reason,
    )


def _record_response(view: JudgmentRecordView) -> JudgmentRecordResponse:
    return JudgmentRecordResponse(
        record_key=view.record_key,
        quality_status=view.quality_status,
        workflow_status=view.workflow_status,
        duplicate=view.duplicate,
        ctq_veto=view.ctq_veto,
        reason_code=view.reason_code,
        reason=view.reason,
        items=tuple(_item_response(item) for item in view.items),
    )


def _record_responses(view: BatchJudgmentView) -> tuple[JudgmentRecordResponse, ...]:
    return tuple(_record_response(record) for record in view.records)


def _batch_response(view: BatchJudgmentView) -> JudgmentBatchResponse:
    return JudgmentBatchResponse(
        batch_id=view.batch_id,
        quality_status=view.quality_status,
        workflow_status=view.workflow_status,
        ctq_veto=view.ctq_veto,
        reason_code=view.reason_code,
        reason=view.reason,
        records=_record_responses(view),
    )


def _run_summary(view: JudgmentRunView) -> JudgmentRunSummary:
    """naive UTC ``datetime`` → ISO 文本（``datetime`` 不进 BaseModel，与两列同纪律）。"""
    return JudgmentRunSummary(
        run_id=view.run_id,
        batch_id=view.batch_id,
        spec_version=view.spec_version,
        policy_version=view.policy_version,
        input_digest=view.input_digest,
        status=view.status,
        blocked_code=view.blocked_code,
        blocked_detail=view.blocked_detail,
        record_count=view.record_count,
        is_current=view.is_current,
        started_at=view.started_at.isoformat(),
        finished_at=view.finished_at.isoformat(),
    )


# -- shared guards ------------------------------------------------------------------


def _require_batch(query: JudgmentQueryDep, batch_id: str) -> BatchJudgmentView:
    """404 for a batch that does not exist; the service only ever answers ``None``."""
    view = query.get(batch_id)
    if view is None:
        raise ApiError(404, BATCH_NOT_FOUND, "找不到该批次", hint="请返回列表重新选择")
    return view


def _blocked_detail(detail: object) -> str | None:
    """Render the service's ``blocked_detail`` into the one free field of the envelope.

    §7 lets the precision refusal carry its four facts (``field`` / ``digits`` /
    ``required`` / ``limit``) through ``ErrorResponse.detail``; a mapping is rendered as
    canonical JSON so the client can read the fields back instead of parsing prose.
    """
    if detail is None:
        return None
    if isinstance(detail, Mapping):
        return json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
    return str(detail)


def _raise_blocked(blocked_code: str, detail: str | None) -> NoReturn:
    status, message, hint = _BLOCKED_HTTP.get(blocked_code, _UNKNOWN_BLOCKED)
    code = blocked_code if blocked_code in _BLOCKED_HTTP else _UNKNOWN_BLOCKED_CODE
    raise ApiError(status, code, message, hint=hint, detail=_blocked_detail(detail))


# -- endpoints ----------------------------------------------------------------------


@router.post("/batches/{batch_id}/judgments", response_model=JudgmentRunResponse)
def run_judgments(
    batch_id: str,
    request: JudgmentRunRequest,
    query: JudgmentQueryDep,
    service: JudgmentServiceDep,
    http_request: Request,
) -> JudgmentRunResponse:
    """Run one judgment for a batch. The three refusals are 409 / 409 / 409 / 422 (§7).

    The two columns reported here are the *persisted* roll-up read back after the run, not
    a second computation: the write path owns the verdict, this endpoint only reports it.

    The invocation itself is recorded in ``judgment_run`` by the write path — including
    the blocked ones, which is what makes 「当时为什么没出结论」复查得出来.
    """
    _require_batch(query, batch_id)
    outcome = service.run_batch(
        batch_id=batch_id,
        field_item_map=dict(request.field_item_map),
        audit_actor=current_principal(http_request).user_id,
    )
    if outcome.blocked_code is not None:
        _raise_blocked(outcome.blocked_code, outcome.blocked_detail)
    if outcome.spec_version is None:
        # Unreachable: a run that was not blocked always carries the version it judged
        # against. Answering a 500 keeps an empty version string out of the response.
        raise ApiError(500, "INTERNAL_ERROR", "判定结果不完整", hint="请稍后重试或联系管理员")
    view = _require_batch(query, batch_id)
    return JudgmentRunResponse(
        batch_id=batch_id,
        run_id=outcome.run_id,
        spec_version=outcome.spec_version,
        policy_version=outcome.policy_version,
        quality_status=view.quality_status,
        workflow_status=view.workflow_status,
        reused=outcome.reused,
        records=_record_responses(view),
    )


@router.get("/batches/{batch_id}/judgments", response_model=JudgmentBatchResponse)
def get_judgments(batch_id: str, query: JudgmentQueryDep) -> JudgmentBatchResponse:
    """**当前**运行的判定结果；尚未判定（或只剩历史运行）⇒ 200 + 两个 ``not_judged``。"""
    return _batch_response(_require_batch(query, batch_id))


@router.get("/batches/{batch_id}/judgments/alert-preview")
def preview_judgment_alert(
    batch_id: str, response: Response, query: JudgmentQueryDep
) -> JudgmentAlertPreview:
    """Show the current alert candidate. This read endpoint has no delivery side effects."""
    response.headers["Cache-Control"] = "no-store"
    return query.preview_alert(batch_id)


@router.get("/batches/{batch_id}/judgments/runs", response_model=JudgmentRunListResponse)
def list_judgment_runs(batch_id: str, query: JudgmentQueryDep) -> JudgmentRunListResponse:
    """该批次的**全部**运行（按完成时间升序），含被阻断的那些 —— 历史可复查。"""
    _require_batch(query, batch_id)
    return JudgmentRunListResponse(
        batch_id=batch_id, runs=tuple(_run_summary(run) for run in query.list_runs(batch_id))
    )


@router.get("/batches/{batch_id}/judgments/runs/{run_id}", response_model=JudgmentRunDetailResponse)
def get_judgment_run(
    batch_id: str, run_id: str, query: JudgmentQueryDep
) -> JudgmentRunDetailResponse:
    """**指定一次运行**的判定结果；找不到 ⇒ 404 ``RUN_NOT_FOUND``（不回落成当前结果）。"""
    _require_batch(query, batch_id)
    view = query.get_run(batch_id, run_id)
    if view is None:
        raise ApiError(404, RUN_NOT_FOUND, "找不到该次判定运行", hint="请从运行列表重新选择")
    runs = {run.run_id: run for run in query.list_runs(batch_id)}
    summary = _run_summary(runs[run_id])
    return JudgmentRunDetailResponse(
        batch_id=view.batch_id,
        quality_status=view.quality_status,
        workflow_status=view.workflow_status,
        ctq_veto=view.ctq_veto,
        reason_code=view.reason_code,
        reason=view.reason,
        records=_record_responses(view),
        run=summary,
    )


@router.get("/batches/{batch_id}/judgments/diff")
def get_judgment_run_diff(
    batch_id: str,
    left_run_id: str,
    right_run_id: str,
    response: Response,
    query: JudgmentQueryDep,
) -> dict[str, object]:
    """Compare saved historical runs only; this read never triggers judgment."""
    _require_batch(query, batch_id)
    difference = query.diff_runs(batch_id=batch_id, from_run_id=left_run_id, to_run_id=right_run_id)
    if difference is None:
        raise ApiError(404, RUN_NOT_FOUND, "找不到该次判定运行", hint="请从运行列表重新选择")
    response.headers["Cache-Control"] = "no-store"
    return asdict(difference)
