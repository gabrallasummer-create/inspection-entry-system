"""G1 运行出处绑定（只读单元）：给「一次判定运行的输入快照」找一个可核实的持久出处。

本模块是**纯读单元**：无凭据入参、无写侧副作用、无时钟。它要补的裂缝只有一条 ——
上游确认上下文（M-2）收到的 ``input_snapshot`` 是调用方递进来的字符串，M-2 能证明它
自洽，证明不了它就是库里那次运行的快照。G1 只做一件事：把 ``judgment_run`` 那一行的
列值取回来，并按五条关系逐一钉死出处 —— R1 身份一致、R2 快照与摘要同源、R3 行内摘要
自洽、R4 与主体声明一致、R5 记录成员关系。

三条边界写在这里，免得被误读：

1. **只保证「这一条 SELECT 观察到的那一个时点」**。返回值不保证在返回之后仍然为真，
   也不保证是全局最新：库里没有任何约束阻止对 ``judgment_run`` 历史列的改写。
2. **读出事实 ≠ 写回授权**。``is_current=False`` 的历史运行**允许**读出事实（恢复与
   重放必须能读绑定的那一次），但通过本单元不代表该运行重新获得写回资格；判定归写回
   出口的 P0 门禁，不归本模块。
3. **不解析内容**。R3 的摘要复算只证明快照文本与摘要自洽，不证明快照里的结构或风险
   干净 —— 那是 M-2 的职责。R5 的成员判据只是三列并比（``judgment_record.run_id``
   没有外键可依），**三键成员成立不等于内容一致成立**：记录行的 ``spec_version`` /
   ``policy_version`` / ``input_digest`` 与运行行同名列是否相等，本模块**不查、不比、
   不返回**。那套相等是写侧约定加一个唯一约束的产物，不是数据库替成员关系背书。

Session 所有权：借用调用方的 Session。本模块不 commit、不 rollback、不 close、不
refresh、不 expire、不重试。脏 Session（``new`` / ``dirty`` / ``deleted`` 任一非空）
是**前置违反**：直接拒绝且零 SQL，调用方状态原样保留。而「干净但身份缓存里留着未过期
的旧对象」是本仓四处 ``expire_on_commit=False`` 下的常态、**不是**错误，因此不为此加
检查、不拒绝，而是用显式列 SELECT 绕开实体加载，让返回值来自库，同时一字不动地保留
借用对象 —— 不调用 ``expire_all()``、不调用 ``refresh()``、不传 ``populate_existing``。
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.infrastructure.db.judgment_tables import (
    RUN_STATUS_OK,
    JudgmentRecord,
    JudgmentRun,
)

__all__ = [
    "RunSourceRejectionReason",
    "RunSourceFacts",
    "RunSourceRejection",
    "RunSourceUsageError",
    "RunSourceReadError",
    "load_run_for_confirmation",
]

#: 主体声明的摘要形状：与 M-2 的 ``ConfirmationSubject.input_digest`` 同规格（64 位小写）。
_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")

#: 底层失败的对外固定文本：**只有这一句**。异常消息、SQL、绑定参数、快照一律不回显。
_READ_ERROR_TEXT = "RUN_SOURCE_READ_FAILED"

#: 拒绝详情里单个值的安全阈值：身份与摘要本就远短于此，截断只防极端构造把诊断面变成
#: 数据泄漏面。截断规则本身是阈值判定，不是新的业务判据。
_DETAIL_VALUE_LIMIT = 160


class RunSourceRejectionReason(enum.StrEnum):
    """库侧观察到的首个不成立关系；声明序即 §判定顺序 的返回序。"""

    RUN_ROW_NOT_FOUND = "RUN_ROW_NOT_FOUND"
    RUN_BATCH_MISMATCH = "RUN_BATCH_MISMATCH"
    RUN_STATUS_NOT_OK = "RUN_STATUS_NOT_OK"
    SNAPSHOT_EMPTY = "SNAPSHOT_EMPTY"
    RUN_SNAPSHOT_DIGEST_MISMATCH = "RUN_SNAPSHOT_DIGEST_MISMATCH"
    SUBJECT_RUN_DIGEST_MISMATCH = "SUBJECT_RUN_DIGEST_MISMATCH"
    RECORD_NOT_IN_RUN = "RECORD_NOT_IN_RUN"


@dataclass(frozen=True, slots=True)
class RunSourceFacts:
    """通过时的读数：``judgment_run`` 一行的列值，原样搬运，不做二次判定。

    ``record_count`` 与 ``is_current`` **只带出、不判定**：空运行的处置归写回侧 P0，
    当前指针的处置归恢复与重放语义。``record_in_run`` 恒为 ``True`` —— 成员判据只走
    拒绝路径，本单元不提供「带 ``False`` 通过」的第二形态。
    """

    judgment_run_id: str
    batch_id: str
    spec_version: str | None
    policy_version: str
    input_digest: str
    input_snapshot: str
    context_snapshot: str
    status: str
    blocked_code: str | None
    record_count: int
    is_current: bool
    record_in_run: bool


@dataclass(frozen=True, slots=True)
class RunSourceRejection:
    """拒绝时的结论：原因码 + 请求身份回显 + 有序短字段。

    ``detail`` 用有序 ``(键, 值)`` 元组而非 dict，是为了让断言确定、``frozen dataclass``
    的 ``__eq__`` 可直接比较。白名单只有行 id、两侧摘要、两侧 ``batch_id``、
    ``status`` / ``blocked_code``、``record_key``；**不含**快照原文、堆栈、SQL 文本
    或绑定参数。
    """

    reason: RunSourceRejectionReason
    judgment_run_id: str
    detail: tuple[tuple[str, str], ...]


class RunSourceUsageError(Exception):
    """前置（身份格式 / 预期摘要格式 / 脏 Session）被违反；抛出时零 SQL。"""


class RunSourceReadError(Exception):
    """底层 ``SQLAlchemyError``：读不出处即失败，**fail-closed**。

    不返回 facts、不返回会被误读成「没有问题」的 ``None``、不替调用方 ``rollback()``、
    不重发语句。消息固定为 ``RUN_SOURCE_READ_FAILED``；用 ``from None`` 抑制默认打印链，
    免得把 SQL 与绑定参数经 ``__cause__`` 带进对外可读面（底层异常仍可能作为解释器的
    ``__context__`` 存在，本模块不声称它被擦除，也不主动打印它）。
    """


def _clip(value: str) -> str:
    return value if len(value) <= _DETAIL_VALUE_LIMIT else value[:_DETAIL_VALUE_LIMIT] + "..."


def _require_identity(label: str, value: str) -> None:
    """P1：三段身份均为非空 ``str``。消息只写「哪一段 + 违例类别」，不回显值本身。"""
    if not isinstance(value, str) or not value:
        raise RunSourceUsageError(f"invalid {label}: expected a non-empty str")


def _require_expected_digest(value: str) -> None:
    """P2：主体声明的摘要必须是 64 位小写十六进制。

    本模块**不**校验它是否真的对应某次运行 —— 那是 R4 在库侧比出来的事实；也**不**允许
    从快照或记录行反推该值（反推即把 R4 折成 R3，R3/R4 就会在实现里塌成一条）。
    """
    if not isinstance(value, str) or _HEX64.match(value) is None:
        raise RunSourceUsageError(
            "invalid expected_input_digest: expected 64 lowercase hexadecimal characters"
        )


def _rejection(
    reason: RunSourceRejectionReason,
    judgment_run_id: str,
    detail: tuple[tuple[str, str], ...],
) -> RunSourceRejection:
    return RunSourceRejection(reason=reason, judgment_run_id=judgment_run_id, detail=detail)


def load_run_for_confirmation(
    session: Session,
    *,
    batch_id: str,
    judgment_run_id: str,
    record_key: str,
    expected_input_digest: str,
) -> RunSourceFacts | RunSourceRejection:
    """按请求身份读出那次判定运行的出处事实；任一关系不成立即返回首个拒绝。

    至多执行**一条**只读语句：选择列表是列而非实体（不进身份缓存、不触发实体加载的零
    SQL 分支），``WHERE`` 只有主键等值（结构上无法按 current / 最新 / 第一条选运行），
    成员判据以参数化 ``EXISTS`` 挂在同一条语句的选择列表里（R5 与 R1-R4 同一观察时点）。

    ``expected_input_digest`` 的唯一合法来源是主体声明（M-2 的
    ``ConfirmationSubject.input_digest``）；本函数不 import M-2、不接 ``ConfirmationSubject``，
    因此这个值只能由参数进来。
    """
    _require_identity("batch_id", batch_id)
    _require_identity("judgment_run_id", judgment_run_id)
    _require_identity("record_key", record_key)
    _require_expected_digest(expected_input_digest)
    if session.new or session.dirty or session.deleted:
        raise RunSourceUsageError("borrowed session is not clean")

    member_exists = (
        select(JudgmentRecord.record_key)
        .where(
            JudgmentRecord.batch_id == batch_id,
            JudgmentRecord.run_id == judgment_run_id,
            JudgmentRecord.record_key == record_key,
        )
        .exists()
    )
    statement = select(
        JudgmentRun.id,
        JudgmentRun.batch_id,
        JudgmentRun.spec_version,
        JudgmentRun.policy_version,
        JudgmentRun.input_digest,
        JudgmentRun.input_snapshot,
        JudgmentRun.context_snapshot,
        JudgmentRun.status,
        JudgmentRun.blocked_code,
        JudgmentRun.record_count,
        JudgmentRun.is_current,
        member_exists.label("record_in_run"),
    ).where(JudgmentRun.id == judgment_run_id)
    try:
        with session.no_autoflush:
            row = session.execute(statement).one_or_none()
    except SQLAlchemyError:
        raise RunSourceReadError(_READ_ERROR_TEXT) from None

    if row is None:
        return _rejection(
            RunSourceRejectionReason.RUN_ROW_NOT_FOUND,
            judgment_run_id,
            (("judgment_run_id", _clip(judgment_run_id)),),
        )

    # S2：跨批次拿 id —— 行存在但不属于请求的批次。
    if row.batch_id != batch_id:
        return _rejection(
            RunSourceRejectionReason.RUN_BATCH_MISMATCH,
            judgment_run_id,
            (
                ("judgment_run_id", _clip(judgment_run_id)),
                ("request_batch_id", _clip(batch_id)),
                ("row_batch_id", _clip(row.batch_id)),
            ),
        )

    # S3：状态判定先于一切内容判定。blocked 也可能带着自洽、非空、摘要正确的快照，
    # 所以摘要绿与 record_count 都不能替代这一条；未知状态字面串同样拒绝。
    status = str(row.status)
    if status != RUN_STATUS_OK:
        blocked_code = row.blocked_code
        return _rejection(
            RunSourceRejectionReason.RUN_STATUS_NOT_OK,
            judgment_run_id,
            (
                ("judgment_run_id", _clip(judgment_run_id)),
                ("status", _clip(status)),
                ("blocked_code", _clip("" if blocked_code is None else str(blocked_code))),
            ),
        )

    snapshot = str(row.input_snapshot)
    row_digest = str(row.input_digest)
    # S4：空快照一律 SNAPSHOT_EMPTY，**不因摘要是否为空而换码**。迁移补列产生的历史空
    # 串走这一条；「空快照却挂着非空摘要」这种行内矛盾由 detail 里一条短元信息如实记下，
    # 但不得用哈希不匹配去掩盖空快照事实。
    if snapshot == "":
        return _rejection(
            RunSourceRejectionReason.SNAPSHOT_EMPTY,
            judgment_run_id,
            (
                ("judgment_run_id", _clip(judgment_run_id)),
                ("row_digest_nonempty", "true" if row_digest != "" else "false"),
            ),
        )

    # S5：行内自洽 —— R3 与写侧同一权威定义（sha256(快照 UTF-8 文本)）。
    if sha256(snapshot.encode("utf-8")).hexdigest() != row_digest:
        return _rejection(
            RunSourceRejectionReason.RUN_SNAPSHOT_DIGEST_MISMATCH,
            judgment_run_id,
            (("judgment_run_id", _clip(judgment_run_id)), ("row_digest", _clip(row_digest))),
        )

    # S6：主体声明与行一致 —— R4 与 R3 分开的意义在此。只比 R3 会把「整行被替换成另一次
    # 自洽运行」当成通过；只比 R4 会把「主体声明与行同错」当成通过。
    if row_digest != expected_input_digest:
        return _rejection(
            RunSourceRejectionReason.SUBJECT_RUN_DIGEST_MISMATCH,
            judgment_run_id,
            (
                ("judgment_run_id", _clip(judgment_run_id)),
                ("row_digest", _clip(row_digest)),
                ("expected_digest", _clip(expected_input_digest)),
            ),
        )

    # S7：记录成员关系 —— 三键并比，无外键可依。
    if not row.record_in_run:
        return _rejection(
            RunSourceRejectionReason.RECORD_NOT_IN_RUN,
            judgment_run_id,
            (
                ("judgment_run_id", _clip(judgment_run_id)),
                ("record_key", _clip(record_key)),
                ("request_batch_id", _clip(batch_id)),
            ),
        )

    return RunSourceFacts(
        judgment_run_id=str(row.id),
        batch_id=str(row.batch_id),
        spec_version=None if row.spec_version is None else str(row.spec_version),
        policy_version=str(row.policy_version),
        input_digest=row_digest,
        input_snapshot=snapshot,
        context_snapshot=str(row.context_snapshot),
        status=status,
        blocked_code=None if row.blocked_code is None else str(row.blocked_code),
        record_count=int(row.record_count),
        is_current=bool(row.is_current),
        record_in_run=True,
    )
