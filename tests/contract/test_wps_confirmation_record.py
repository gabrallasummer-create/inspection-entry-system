"""M5-c 可信人工确认记录单元：`record / revoke / verify` 契约件。

分组对照《记录单元修正合同-v1》第 4 节的验收清单（组名 → 测试名前缀）：

* A 身份来源：fixture provider 成功 vs 默认 provider 拒绝、抛错／返回形状／作用域不覆盖
  ⇒ 零 INSERT；入口不接受调用方自报 actor ⇒ `test_a*`
* B 绑定防复用：12 段逐段 + 确认策略版本 + scope + 风险清单 + 候选四项，两域互不解锁，
  判定策略 ≠ 确认策略 ⇒ `test_b*`
* C 时间：边界、未来、坏类型、非 UTC 等价时刻、naive-UTC 存储约定 ⇒ `test_c*`
* D 篡改与自洽：原始列改写、DB CHECK、`NULL` ≠ 空串，以及「能整体改库者可重算摘要」这条
  **诚实边界**（用测试如实说明它检不出来，不承诺不可能检出的攻击）⇒ `test_d*`
* E 撤销：授权、自引、目标缺失、撤销一个撤销、跨主体、非原确认人、持久不可逆、未来撤销、
  重复确认的确定性选取与**不回退**、坏关联 ⇒ `test_e*`
* F Session 所有权与隔离：脏 Session 零 SQL、未提交不可见他 Session、flush 异常原样传播、
  仓储只有 append/只读、旧表不动、元数据隔离、迁移往返 ⇒ `test_f*`

形态注明：所有库都在 `tmp_path` 下的临时 SQLite 上，不碰 `var/inspection.db`、不碰真实
WPS / OAuth / 生产库。fixture provider **只存在于本测试件**，实现模块里没有第二个可用身份来源。
发送门禁（`wps_sync_service.py`）与本单元无耦合：本件**不**声称 `satisfied=True` 能放行写回。

以下三条行为由**实测**确定（不是推断），本件按实测形态断言：
① 未 `commit` 的事件对**另一个** Session 不可见（计数 0），`commit` 后可见；
② `before_cursor_execute` 抛出的自定义异常以**原类型**穿出 `record_confirmation()`，
   不被包成 `ConfirmationRecordError`，也不降级成业务结论；
③ SQLite 的 `DateTime` 列里写入带偏移的字符串会被读成 **aware** 值 ⇒ 本单元判为
   `CONFIRM_ROW_CORRUPT`（列型被改动即不自洽），而写入非法字符串则在读取期就 `ValueError`，
   因此本件不用后者构造用例（那不是本单元的判断路径）。

节点数不锁死：按合同行为清单写，实际节点数以收集结果为准，不以任何历史数字为目标。
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.adapters.wps.confirmation_record import (
    CONFIRMATION_TABLE_NAME,
    ConfirmationRecordStore,
    WpsConfirmationBase,
    WpsConfirmationRecord,
    create_wps_confirmation_tables,
)
from src.adapters.wps.idempotency import (
    build_duplicate_candidate_key,
    canonical,
    canonical_json,
    digest_hex,
    normalize_identity_bytes,
    opaque_id_bytes,
)
from src.adapters.wps.sync_log import WpsSyncBase, create_wps_sync_tables
from src.application.wps_confirmation_context import (
    SUBJECT_SEGMENTS,
    ConfirmationSubject,
    ContextUnavailable,
    build_confirmation_subject,
    confirmation_subject_digest,
)
from src.application.wps_confirmation_record import (
    CANDIDATE_WRAP_DOMAIN_TAG,
    RECORD_DOMAIN_TAG,
    RECORD_FIELD_ORDER,
    RISK_LIST_DOMAIN_TAG,
    SUBJECT_SEGMENT_NAMES,
    ActorProvider,
    AuthorizationDenial,
    AuthorizationGrant,
    AuthorizationQuery,
    BindingRejected,
    CandidateBinding,
    ConfirmationAction,
    ConfirmationActor,
    ConfirmationBinding,
    ConfirmationDomain,
    ConfirmationEventKind,
    ConfirmationRecordInvariantViolation,
    DenialCode,
    FailureCode,
    PresentedRole,
    RecordResult,
    SessionOwnershipViolation,
    UnverifiedActorProvider,
    VerificationResult,
    _BindingDigests,
    _record_digest,
    build_confirmation_binding,
    candidate_key_digest,
    record_confirmation,
    revoke_confirmation,
    risk_reasons_digest,
    verify_confirmation,
)
from src.infrastructure.db.base import Base

ROOT = Path(__file__).resolve().parents[2]
SRC_ADAPTER = ROOT / "src" / "adapters" / "wps" / "confirmation_record.py"
SRC_APP = ROOT / "src" / "application" / "wps_confirmation_record.py"
ENV_PY = ROOT / "src" / "infrastructure" / "db" / "migrations" / "env.py"

T0 = datetime(2026, 10, 17, 8, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
TZ8 = timezone(timedelta(hours=8))

HEX_A = "a" * 64
HEX_B = "b" * 64
HEX_C = "c" * 64
HEX_D = "d" * 64

SCOPE = frozenset({"write_back"})
POLICY = "confirm-policy-v1"
RISKS = ("low_confidence",)

#: 12 段基线取值：任一段换一个合法规格值即得「另一个主体」。
SUBJECT_KW: dict[str, str] = {
    "platform": "wps",
    "principal_id": "u-1",
    "batch_id": "b-1",
    "file_ref": "f-1",
    "sheet_id": "s-1",
    "judgment_run_id": "r-1",
    "input_digest": HEX_A,
    "record_key": "k-1",
    "op_kind": "append_row",
    "operation_discriminator": "d-1",
    "mapping_version": "m-1",
    "payload_digest": HEX_B,
}
#: 逐段替换值：`input_digest` / `payload_digest` 必须保持 64 位小写十六进制。
SEGMENT_ALTERNATES: dict[str, str] = {
    "platform": "qps",
    "principal_id": "u-2",
    "batch_id": "b-2",
    "file_ref": "f-2",
    "sheet_id": "s-2",
    "judgment_run_id": "r-2",
    "input_digest": HEX_C,
    "record_key": "k-2",
    "op_kind": "update_row",
    "operation_discriminator": "d-2",
    "mapping_version": "m-2",
    "payload_digest": HEX_D,
}
CANDIDATE_KW = {
    "batch_value": "批2",
    "package_value": "包3",
    "column_config": "A:B",
    "candidate_policy_version": "parse-v1",
}


# --------------------------------------------------------------------- 构造助手


def make_subject(**over: str) -> ConfirmationSubject:
    built = build_confirmation_subject(**{**SUBJECT_KW, **over})  # type: ignore[arg-type]
    assert not isinstance(built, ContextUnavailable), built.detail
    return built


def make_binding(**over: object) -> ConfirmationBinding:
    args: dict[str, object] = {
        "subject": make_subject(),
        "domain": ConfirmationDomain.MODEL_RISK,
        "scope": SCOPE,
        "confirmation_policy_version": POLICY,
        "risk_reasons": RISKS,
        "candidate": None,
    }
    args.update(over)
    built = build_confirmation_binding(**args)  # type: ignore[arg-type]
    assert isinstance(built, ConfirmationBinding), built.detail
    return built


def make_candidate(**over: str) -> CandidateBinding:
    return CandidateBinding(**{**CANDIDATE_KW, **over})


def candidate_binding(**over: object) -> ConfirmationBinding:
    args: dict[str, object] = {
        "domain": ConfirmationDomain.DUPLICATE_CANDIDATE,
        "risk_reasons": (),
        "candidate": make_candidate(),
    }
    args.update(over)
    return make_binding(**args)


class FixtureProvider:
    """离线 fixture：给得出 actor，并**声明**授权动作与作用域。

    参数用来定点制造各类不成立形态，避免一堆近似重复的 provider 类：

    * `deny`：直接返回该拒绝码
    * `raise_error`：抛异常（外部实现的故障注入）
    * `returns`：返回非法对象（形状不合规的 provider）
    * `wrong_action`：声明授权成另一个动作
    * `narrow_scope`：授权作用域不覆盖请求 scope
    * `other_actor`：授权给别人（不得借他人授权放行）
    * `untrusted_roles`：对这些 `PresentedRole` 一律拒绝
    * `offset` / `auth_timezone`：actor 认证时间的偏移与时区表达
    """

    def __init__(
        self,
        *,
        actor_id: str = "fixture-reviewer",
        actor_source: str = "offline-fixture",
        auth_timezone: timezone | None = None,
        offset: timedelta = timedelta(minutes=5),
        deny: DenialCode | None = None,
        raise_error: Exception | None = None,
        returns: object = ...,
        wrong_action: ConfirmationAction | None = None,
        narrow_scope: bool = False,
        other_actor: bool = False,
        untrusted_roles: frozenset[PresentedRole] = frozenset(),
    ) -> None:
        self.actor_id = actor_id
        self.actor_source = actor_source
        self.auth_timezone = auth_timezone
        self.offset = offset
        self.deny = deny
        self.raise_error = raise_error
        self.returns = returns
        self.wrong_action = wrong_action
        self.narrow_scope = narrow_scope
        self.other_actor = other_actor
        self.untrusted_roles = untrusted_roles
        self.queries: list[AuthorizationQuery] = []

    def authorize(self, query: AuthorizationQuery) -> object:
        self.queries.append(query)
        if self.raise_error is not None:
            raise self.raise_error
        if self.returns is not ...:
            return self.returns
        if self.deny is not None:
            return AuthorizationDenial(self.deny, f"fixture 拒绝：{self.deny.value}")
        if query.presented_role in self.untrusted_roles:
            return AuthorizationDenial(
                DenialCode.PROVIDER_DENIED,
                f"fixture 不认这类存量身份：{query.presented_role}",
            )
        presented = query.presented
        actor = (
            presented
            if presented is not None
            else ConfirmationActor(
                actor_id=self.actor_id,
                actor_source=self.actor_source,
                authenticated_at=query.now - self.offset,
            )
        )
        if self.auth_timezone is not None:
            actor = ConfirmationActor(
                actor_id=actor.actor_id,
                actor_source=actor.actor_source,
                authenticated_at=actor.authenticated_at.astimezone(self.auth_timezone),
            )
        if self.other_actor:
            actor = ConfirmationActor(
                actor_id="someone-else",
                actor_source=actor.actor_source,
                authenticated_at=actor.authenticated_at,
            )
        action = self.wrong_action or query.action
        scope = frozenset({"unrelated"}) if self.narrow_scope else query.scope
        return AuthorizationGrant(actor=actor, authorized_action=action, authorized_scope=scope)


class BadActorGrant(AuthorizationGrant):
    """**故意**造坏形状：跳过 `__post_init__`，让 `grant.actor` 不是 `ConfirmationActor`。"""

    def __post_init__(self) -> None:  # type: ignore[override]
        pass


def record_ok(
    session: Session,
    binding: ConfirmationBinding,
    record_id: str,
    *,
    provider: ActorProvider | None = None,
    now: datetime = T0,
    expires_at: datetime | None = None,
) -> RecordResult:
    result = record_confirmation(
        session=session,
        provider=provider or FixtureProvider(),
        binding=binding,
        record_id=record_id,
        expires_at=expires_at if expires_at is not None else now + HOUR,
        now=now,
    )
    assert result.written, result.detail
    return result


def revoke_ok(
    session: Session,
    binding: ConfirmationBinding,
    record_id: str,
    target_id: str,
    *,
    provider: ActorProvider | None = None,
    now: datetime = T0,
    expires_at: datetime | None = None,
) -> RecordResult:
    result = revoke_confirmation(
        session=session,
        provider=provider or FixtureProvider(),
        binding=binding,
        record_id=record_id,
        revokes_record_id=target_id,
        expires_at=expires_at if expires_at is not None else now + HOUR,
        now=now,
    )
    assert result.written, result.detail
    return result


def verify(
    session: Session,
    binding: ConfirmationBinding,
    *,
    provider: ActorProvider | None = None,
    now: datetime = T0,
) -> VerificationResult:
    return verify_confirmation(
        session=session,
        provider=provider or FixtureProvider(),
        binding=binding,
        now=now,
    )


def tamper(session: Session, sql: str, **params: object) -> None:
    """绕过仓储与 ORM 改写库：模拟「整库编辑者」，随后必须被自洽检查抓住。"""
    session.execute(text(sql), params)
    session.commit()


def row_of(session: Session, record_id: str) -> WpsConfirmationRecord:
    with session.no_autoflush:
        row = session.scalar(
            select(WpsConfirmationRecord).where(WpsConfirmationRecord.record_id == record_id)
        )
    assert row is not None, record_id
    return row


def count_rows(session: Session) -> int:
    with session.no_autoflush:
        value = session.scalar(select(func.count()).select_from(WpsConfirmationRecord))
    return int(value or 0)


class SqlCounter:
    """在连接上数「真的发了几条 SQL」，并可按语句片段归因。"""

    def __init__(self, engine) -> None:
        self.statements: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _collect(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
            self.statements.append(statement)

    @property
    def count(self) -> int:
        return len(self.statements)

    def reset(self) -> None:
        self.statements.clear()

    def mentioning(self, needle: str) -> list[str]:
        return [item for item in self.statements if needle in item]


# ------------------------------------------------------------------------- 夹具


@pytest.fixture
def engine(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'wps-confirm.sqlite'}")
    create_wps_confirmation_tables(eng)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as sess:
        yield sess


# ===========================================================================
# A 组：身份只能来自被显式注入的 provider
# ===========================================================================


def test_a1_fixture_provider_records_and_verifies(session: Session) -> None:
    binding = make_binding()
    result = record_ok(session, binding, "rec-1")
    session.commit()

    verified = verify(session, binding)
    assert isinstance(verified, VerificationResult)
    assert verified.satisfied
    assert verified.confirmation_ref == "rec-1"
    assert verified.code is None
    assert "不构成发送授权" in verified.detail
    assert result.record_digest == row_of(session, "rec-1").record_digest


def test_a2_default_provider_records_nothing(session: Session) -> None:
    result = record_confirmation(
        session=session,
        provider=UnverifiedActorProvider(),
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is DenialCode.PROVIDER_UNAVAILABLE
    assert result.record_id == "" and result.record_digest == ""
    assert count_rows(session) == 0


def test_a3_default_provider_never_verifies_a_stored_confirmation(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    result = verify(session, binding, provider=UnverifiedActorProvider())
    assert not result.satisfied
    assert result.code is DenialCode.PROVIDER_UNAVAILABLE
    assert result.confirmation_ref == ""


def test_a4_default_provider_rejects_revoke_too(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    result = revoke_confirmation(
        session=session,
        provider=UnverifiedActorProvider(),
        binding=binding,
        record_id="rev-1",
        revokes_record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is DenialCode.PROVIDER_UNAVAILABLE
    assert count_rows(session) == 1
    assert verify(session, binding).satisfied


def test_a5_raising_provider_is_converted_into_denial(session: Session) -> None:
    provider = FixtureProvider(raise_error=RuntimeError("provider 挂了"))
    result = record_confirmation(
        session=session,
        provider=provider,
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is DenialCode.PROVIDER_RAISED
    assert "RuntimeError" in result.detail
    assert count_rows(session) == 0


@pytest.mark.parametrize(
    "bad", ["actor-id-string", None, 1, object()], ids=["str", "none", "int", "object"]
)
def test_a6_invalid_return_type_is_denied_not_treated_as_authorized(
    session: Session, bad: object
) -> None:
    result = record_confirmation(
        session=session,
        provider=FixtureProvider(returns=bad),
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is DenialCode.PROVIDER_RETURN_TYPE_INVALID
    assert count_rows(session) == 0


def test_a7_grant_naming_a_non_actor_is_denied(session: Session) -> None:
    bad = BadActorGrant(
        actor="not-an-actor",
        authorized_action=ConfirmationAction.RECORD_CONFIRM,
        authorized_scope=SCOPE,
    )
    result = record_confirmation(
        session=session,
        provider=FixtureProvider(returns=bad),
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is DenialCode.GRANT_ACTOR_INVALID
    assert count_rows(session) == 0


def test_a8_action_mismatch_and_scope_not_covering_are_denied(session: Session) -> None:
    wrong = record_confirmation(
        session=session,
        provider=FixtureProvider(wrong_action=ConfirmationAction.VERIFY_CONFIRM),
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not wrong.written
    assert wrong.code is DenialCode.GRANT_ACTION_MISMATCH

    narrow = record_confirmation(
        session=session,
        provider=FixtureProvider(narrow_scope=True),
        binding=make_binding(),
        record_id="rec-2",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not narrow.written
    assert narrow.code is DenialCode.GRANT_SCOPE_NOT_COVERING
    assert count_rows(session) == 0


def test_a9_public_entries_take_no_caller_supplied_actor() -> None:
    expected = {
        "record_confirmation": (
            ["session", "provider", "binding", "record_id", "expires_at", "now"]
        ),
        "revoke_confirmation": (
            [
                "session",
                "provider",
                "binding",
                "record_id",
                "revokes_record_id",
                "expires_at",
                "now",
            ]
        ),
        "verify_confirmation": ["session", "provider", "binding", "now"],
    }
    functions = {
        "record_confirmation": record_confirmation,
        "revoke_confirmation": revoke_confirmation,
        "verify_confirmation": verify_confirmation,
    }
    for name, params in expected.items():
        signature = inspect.signature(functions[name])
        assert list(signature.parameters) == params, name
        kinds = {p.kind for p in signature.parameters.values()}
        assert kinds == {inspect.Parameter.KEYWORD_ONLY}, name
        assert not [item for item in params if "actor" in item], name


def test_a10_builtin_default_provider_reads_no_identity_shortcut() -> None:
    """静态守卫：内置默认 provider 的**代码**里没有身份旁路可走（文档串提及不算）。

    按 AST 取标识符而非源码子串：本类文首要如实解释「为什么不认证」，必然提到
    `getpass` / `os.environ` 这些词，用子串扫会把解释本身当成违规。
    """
    forbidden = {
        "environ",
        "getenv",
        "argv",
        "getpass",
        "getlogin",
        "input",
        "create_engine",
        "whoami",
    }
    tree = ast.parse(inspect.getsource(UnverifiedActorProvider))
    seen: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            seen.add(node.attr)
        elif isinstance(node, ast.Name):
            seen.add(node.id)
    assert seen & forbidden == set(), sorted(seen & forbidden)


def test_a11_authorization_query_shape_is_action_dependent() -> None:
    digest = confirmation_subject_digest(make_subject())
    plain = AuthorizationQuery(
        action=ConfirmationAction.RECORD_CONFIRM,
        domain=ConfirmationDomain.MODEL_RISK,
        subject_digest=digest,
        scope=SCOPE,
        presented=None,
        presented_role=None,
        now=T0,
    )
    assert plain.presented is None
    with pytest.raises(ConfirmationRecordInvariantViolation):
        # 记录动作不得携带「被复核的存量身份」：存量 actor 不是本次动作的权限证明。
        AuthorizationQuery(
            action=ConfirmationAction.RECORD_CONFIRM,
            domain=ConfirmationDomain.MODEL_RISK,
            subject_digest=digest,
            scope=SCOPE,
            presented=ConfirmationActor("x", "y", T0),
            presented_role=PresentedRole.CONFIRMED_BY,
            now=T0,
        )
    with pytest.raises(ConfirmationRecordInvariantViolation):
        AuthorizationQuery(
            action=ConfirmationAction.VERIFY_CONFIRM,
            domain=ConfirmationDomain.MODEL_RISK,
            subject_digest=digest,
            scope=SCOPE,
            presented=None,
            presented_role=None,
            now=T0,
        )


def test_a12_exactly_one_authorization_call_per_decision(session: Session) -> None:
    binding = make_binding()
    provider = FixtureProvider()
    record_ok(session, binding, "rec-1", provider=provider)
    session.commit()
    assert [q.action for q in provider.queries] == [ConfirmationAction.RECORD_CONFIRM]
    assert provider.queries[0].presented is None

    provider.queries.clear()
    assert verify(session, binding, provider=provider).satisfied
    assert [q.action for q in provider.queries] == [ConfirmationAction.VERIFY_CONFIRM]
    assert provider.queries[0].presented_role is PresentedRole.CONFIRMED_BY

    provider.queries.clear()
    revoke_ok(session, binding, "rev-1", "rec-1", provider=provider)
    session.commit()
    assert [q.action for q in provider.queries] == [ConfirmationAction.REVOKE_CONFIRM]
    assert provider.queries[0].presented is None

    provider.queries.clear()
    result = verify(session, binding, provider=provider)
    assert result.code is FailureCode.CONFIRM_REVOKED
    assert [q.presented_role for q in provider.queries] == [
        PresentedRole.CONFIRMED_BY,
        PresentedRole.REVOKED_BY,
    ]


def test_a13_grant_for_a_different_actor_cannot_unlock_a_confirmation(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    result = verify(session, binding, provider=FixtureProvider(other_actor=True))
    assert not result.satisfied
    assert result.code is FailureCode.ACTOR_TRUST_UNVERIFIED
    assert "不是同一个" in result.detail


# ===========================================================================
# B 组：绑定防复用
# ===========================================================================


@pytest.mark.parametrize("segment", list(SEGMENT_ALTERNATES))
def test_b1_every_subject_segment_change_prevents_reuse(session: Session, segment: str) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    other = make_subject(**{segment: SEGMENT_ALTERNATES[segment]})
    assert confirmation_subject_digest(other) != confirmation_subject_digest(make_subject())
    result = verify(session, make_binding(subject=other))
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_NOT_FOUND, segment


def test_b2_cross_principal_file_and_sheet_are_explicit_counterexamples(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    for over in (
        {"principal_id": "u-2"},
        {"file_ref": "f-2"},
        {"sheet_id": "s-2"},
        {"principal_id": "u-2", "file_ref": "f-2", "sheet_id": "s-2"},
    ):
        result = verify(session, make_binding(subject=make_subject(**over)))
        assert not result.satisfied, over
        assert result.code is FailureCode.CONFIRM_NOT_FOUND, over


@pytest.mark.parametrize(
    "field", ["confirmation_policy_version", "scope", "risk_reasons", "candidate"]
)
def test_b3_policy_scope_risk_candidate_changes_prevent_reuse(session: Session, field: str) -> None:
    if field == "candidate":
        binding = candidate_binding()
        record_ok(session, binding, "rec-1")
        session.commit()
        mutated = candidate_binding(candidate=make_candidate(batch_value="批9"))
    else:
        binding = make_binding()
        record_ok(session, binding, "rec-1")
        session.commit()
        if field == "confirmation_policy_version":
            mutated = make_binding(confirmation_policy_version="confirm-policy-v2")
        elif field == "scope":
            mutated = make_binding(scope=frozenset({"write_back", "notify"}))
        else:
            mutated = make_binding(risk_reasons=("low_confidence", "unparseable_numeric"))
    result = verify(session, mutated)
    assert not result.satisfied, field
    assert result.code is FailureCode.CONFIRM_NOT_FOUND, field


def test_b4_two_domains_never_unlock_each_other(session: Session) -> None:
    risk_binding = make_binding()
    cand_binding = candidate_binding()
    record_ok(session, risk_binding, "rec-risk")
    session.commit()

    result = verify(session, cand_binding)
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_NOT_FOUND

    record_ok(session, cand_binding, "rec-cand")
    session.commit()

    assert verify(session, risk_binding).confirmation_ref == "rec-risk"
    assert verify(session, cand_binding).confirmation_ref == "rec-cand"
    with session.no_autoflush:
        kinds = set(session.scalars(select(WpsConfirmationRecord.confirmation_kind)).all())
    assert kinds == {"model_risk", "duplicate_candidate"}


def test_b5_judgment_policy_is_not_the_confirmation_policy(session: Session) -> None:
    for path in (SRC_ADAPTER, SRC_APP):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        seen = {
            node.attr if isinstance(node, ast.Attribute) else node.id
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute))
        }
        seen |= {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        assert "ConfirmationPolicy" not in seen, path.name
        assert "ConfirmationScope" not in seen, path.name

    binding = make_binding(confirmation_policy_version="judge-risk-policy-v9")
    record_ok(session, binding, "rec-1")
    session.commit()
    assert verify(session, binding).satisfied
    mutated = make_binding(confirmation_policy_version="judge-risk-policy-v10")
    assert verify(session, mutated).code is FailureCode.CONFIRM_NOT_FOUND


def test_b6_rejected_binding_reports_declared_order_and_writes_nothing(session: Session) -> None:
    rejected = build_confirmation_binding(
        # 直接构造值对象，绕开 `build_confirmation_subject` 的前置校验：
        # 本件要证的是绑定装配层的**拒因清单与顺序**，不是让它在上游就建不出来。
        subject=ConfirmationSubject(**{**SUBJECT_KW, "principal_id": ""}),
        domain="model_risk",
        scope=frozenset(),
        confirmation_policy_version="",
        risk_reasons=("low_confidence", ""),
        candidate=None,
    )
    assert isinstance(rejected, BindingRejected)
    assert rejected.codes == (
        FailureCode.SUBJECT_SEGMENT_INCOMPLETE,
        FailureCode.DOMAIN_TYPE_INVALID,
        FailureCode.SCOPE_INVALID,
        FailureCode.CONFIRMATION_POLICY_VERSION_INVALID,
        FailureCode.RISK_REASONS_INVALID,
    )

    failed = record_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=rejected,
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not failed.written
    assert failed.code is rejected.codes[0]
    assert count_rows(session) == 0

    checked = verify(session, rejected)
    assert not checked.satisfied
    assert checked.code is rejected.codes[0]
    assert checked.confirmation_ref == ""


def test_b7_handbuilt_value_objects_raise_rather_than_silently_passing() -> None:
    def build(**over: object) -> ConfirmationBinding:
        args: dict[str, object] = {
            "subject": make_subject(),
            "domain": ConfirmationDomain.MODEL_RISK,
            "scope": SCOPE,
            "confirmation_policy_version": POLICY,
            "risk_reasons": RISKS,
            "candidate": None,
        }
        args.update(over)
        return ConfirmationBinding(**args)

    with pytest.raises(ConfirmationRecordInvariantViolation):
        build(domain="model_risk")
    with pytest.raises(ConfirmationRecordInvariantViolation):
        build(scope=frozenset())
    with pytest.raises(ConfirmationRecordInvariantViolation):
        build(risk_reasons=())
    with pytest.raises(ConfirmationRecordInvariantViolation):
        build(domain=ConfirmationDomain.DUPLICATE_CANDIDATE, risk_reasons=(), candidate=None)
    with pytest.raises(ConfirmationRecordInvariantViolation):
        build(domain=ConfirmationDomain.DUPLICATE_CANDIDATE, risk_reasons=RISKS)
    with pytest.raises(ConfirmationRecordInvariantViolation):
        make_candidate(column_config="")
    with pytest.raises(ConfirmationRecordInvariantViolation):
        ConfirmationActor("id", "source", datetime(2026, 1, 1))
    with pytest.raises(ConfirmationRecordInvariantViolation):
        ConfirmationActor("", "source", T0)


def test_b8_candidate_digest_is_the_real_candidate_key_wrapped(session: Session) -> None:
    subject = make_subject()
    candidate = make_candidate()
    inner = build_duplicate_candidate_key(
        file_ref=subject.file_ref,
        sheet_id=subject.sheet_id,
        batch_value=candidate.batch_value,
        package_value=candidate.package_value,
    )
    expected = digest_hex(
        canonical(
            CANDIDATE_WRAP_DOMAIN_TAG,
            [
                opaque_id_bytes(inner),
                normalize_identity_bytes(candidate.column_config),
                normalize_identity_bytes(candidate.candidate_policy_version),
            ],
        )
    )
    assert candidate_key_digest(subject, candidate) == expected
    assert expected != inner

    binding = candidate_binding(candidate=candidate)
    record_ok(session, binding, "rec-1")
    session.commit()
    assert row_of(session, "rec-1").candidate_key_digest == expected
    for over in (
        {"batch_value": "批9"},
        {"package_value": "包9"},
        {"column_config": "C:D"},
        {"candidate_policy_version": "parse-v2"},
    ):
        mutated = candidate_binding(candidate=make_candidate(**over))
        assert verify(session, mutated).code is FailureCode.CONFIRM_NOT_FOUND, over


def test_b9_risk_list_order_and_membership_are_bound(session: Session) -> None:
    assert risk_reasons_digest(("a", "b")) != risk_reasons_digest(("b", "a"))
    assert risk_reasons_digest(("a",)) != risk_reasons_digest(("a", "a"))
    with pytest.raises(ConfirmationRecordInvariantViolation):
        risk_reasons_digest(())

    binding = make_binding(risk_reasons=("low_confidence", "unparseable_numeric"))
    record_ok(session, binding, "rec-1")
    session.commit()
    swapped = make_binding(risk_reasons=("unparseable_numeric", "low_confidence"))
    assert verify(session, swapped).code is FailureCode.CONFIRM_NOT_FOUND
    assert verify(session, binding).satisfied


def test_b10_tags_and_ordered_field_lists_are_pinned_in_this_module() -> None:
    assert RECORD_DOMAIN_TAG == b"wps-confirm-record-v1"
    assert RISK_LIST_DOMAIN_TAG == b"wps-confirm-risk-reasons-v1"
    assert CANDIDATE_WRAP_DOMAIN_TAG == b"wps-confirm-candidate-binding-v1"
    assert RECORD_FIELD_ORDER == (
        "event_kind",
        "record_id",
        "confirmation_kind",
        "subject_digest",
        "scope_json",
        "confirmation_policy_version",
        "risk_list_null",
        "risk_reasons_digest",
        "candidate_null",
        "candidate_key_digest",
        "actor_id",
        "actor_source",
        "authenticated_at",
        "recorded_at",
        "expires_at",
        "revokes_null",
        "revokes_record_id",
    )
    assert SUBJECT_SEGMENT_NAMES == SUBJECT_SEGMENTS


# ===========================================================================
# C 组：时间链
# ===========================================================================


def test_c1_boundary_now_equals_expires_at_is_expired(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1", expires_at=T0 + HOUR)
    session.commit()

    assert verify(session, binding, now=T0 + HOUR - timedelta(microseconds=1)).satisfied
    at_expiry = verify(session, binding, now=T0 + HOUR)
    assert not at_expiry.satisfied
    assert at_expiry.code is FailureCode.CONFIRM_EXPIRED


def test_c2_authenticated_at_after_now_is_rejected_before_write(session: Session) -> None:
    result = record_confirmation(
        session=session,
        provider=FixtureProvider(offset=-timedelta(minutes=5)),
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is FailureCode.TIME_ORDER_VIOLATION
    assert count_rows(session) == 0


def test_c3_record_with_expiry_not_after_now_is_rejected(session: Session) -> None:
    result = record_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=make_binding(),
        record_id="rec-1",
        expires_at=T0,
        now=T0,
    )
    assert not result.written
    assert result.code is FailureCode.CONFIRM_EXPIRED
    assert count_rows(session) == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("now", datetime(2026, 10, 17, 8, 0, 0)),
        ("expires_at", datetime(2026, 10, 17, 9, 0, 0)),
        ("now", True),
        ("now", "2026-10-17T08:00:00+00:00"),
        ("expires_at", None),
    ],
    ids=["naive-now", "naive-expiry", "bool-now", "str-now", "none-expiry"],
)
def test_c4_naive_bool_str_none_times_are_rejected(session: Session, field: str, value) -> None:
    kwargs = {
        "session": session,
        "provider": FixtureProvider(),
        "binding": make_binding(),
        "record_id": "rec-1",
        "expires_at": T0 + HOUR,
        "now": T0,
    }
    kwargs[field] = value
    result = record_confirmation(**kwargs)
    assert not result.written
    assert result.code is FailureCode.TIME_VALUE_INVALID
    assert count_rows(session) == 0


def test_c5_non_utc_aware_equal_instant_is_accepted_and_stored_as_naive_utc(
    session: Session,
) -> None:
    binding = make_binding()
    record_ok(
        session,
        binding,
        "rec-1",
        provider=FixtureProvider(auth_timezone=TZ8),
        now=T0.astimezone(TZ8),
        expires_at=(T0 + HOUR).astimezone(TZ8),
    )
    session.commit()
    row = row_of(session, "rec-1")
    assert row.authenticated_at.tzinfo is None
    assert row.authenticated_at == (T0 - timedelta(minutes=5)).replace(tzinfo=None)
    assert row.recorded_at == T0.replace(tzinfo=None)
    assert row.expires_at == (T0 + HOUR).replace(tzinfo=None)
    assert verify(session, binding, now=T0.astimezone(TZ8)).satisfied


def test_c6_aware_value_read_back_is_treated_as_schema_drift(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    tamper(
        session,
        "UPDATE wps_confirmation_record SET recorded_at = :v WHERE record_id = 'rec-1'",
        v="2026-10-17 08:00:00+08:00",
    )
    row = row_of(session, "rec-1")
    assert row.recorded_at.tzinfo is not None  # 前提：读回来是 aware
    result = verify(session, binding)
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_ROW_CORRUPT
    assert "aware" in result.detail


def test_c7_future_confirmation_is_not_visible(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1", now=T0 + timedelta(hours=2))
    session.commit()
    result = verify(session, binding, now=T0)
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_NOT_YET_RECORDED


# ===========================================================================
# D 组：篡改、DB 约束与诚实边界
# ===========================================================================


def test_d1_raw_actor_update_breaks_the_self_consistency_digest(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    tamper(
        session,
        "UPDATE wps_confirmation_record SET actor_id = 'mallory' WHERE record_id = 'rec-1'",
    )

    result = verify(session, binding)
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_DIGEST_MISMATCH


def test_d2_tampering_subject_columns_is_fail_closed_in_both_directions(
    session: Session,
) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    forged_subject = make_subject(principal_id="u-9")
    forged_binding = make_binding(subject=forged_subject)
    assert confirmation_subject_digest(forged_subject) != confirmation_subject_digest(
        binding.subject
    )

    # 方向一：改 12 段中的一列而没改 `subject_digest` ⇒ 该行**仍按存储摘要命中**，
    # 于是落到深校验：复算摘要与 12 段不自洽 ⇒ `CONFIRM_ROW_CORRUPT`（命中条坏了不跳过）。
    tamper(
        session,
        "UPDATE wps_confirmation_record SET principal_id = 'u-9' WHERE record_id = 'rec-1'",
    )
    hit = verify(session, binding)
    assert not hit.satisfied
    assert hit.code is FailureCode.CONFIRM_ROW_CORRUPT
    assert "subject_digest" in hit.detail
    # 冒充方拿着自己的摘要在库里找不到那一行：存储的仍是**原主体**摘要。
    assert verify(session, forged_binding).code is FailureCode.CONFIRM_NOT_FOUND

    # 方向二：把 `subject_digest` 改成别人的 ⇒ 对原绑定不再命中；对冒充绑定虽命中，
    # 但 12 段没跟着改 ⇒ 深校验抓住。两个方向都拿不到 `confirmation_ref`。
    tamper(
        session,
        "UPDATE wps_confirmation_record SET principal_id = 'u-1', subject_digest = :dg "
        "WHERE record_id = 'rec-1'",
        dg=confirmation_subject_digest(forged_subject),
    )
    assert verify(session, binding).code is FailureCode.CONFIRM_NOT_FOUND
    forged = verify(session, forged_binding)
    assert not forged.satisfied
    assert forged.code is FailureCode.CONFIRM_ROW_CORRUPT


def test_d3_stored_scope_json_is_the_canonical_sorted_form(session: Session) -> None:
    binding = make_binding(scope=frozenset({"write_back", "notify", "audit"}))
    record_ok(session, binding, "rec-1")
    session.commit()
    stored = row_of(session, "rec-1").scope_json
    assert stored == '["audit","notify","write_back"]'
    assert stored == canonical_json(sorted(binding.scope))
    assert json.loads(stored) == ["audit", "notify", "write_back"]


def test_d4_non_canonical_scope_json_never_matches(session: Session) -> None:
    binding = make_binding(scope=frozenset({"write_back", "notify"}))
    record_ok(session, binding, "rec-1")
    session.commit()
    tamper(
        session,
        "UPDATE wps_confirmation_record SET scope_json = :v WHERE record_id = 'rec-1'",
        v='["write_back","notify"]',
    )
    # 等价集合但编码不规范 ⇒ 摘要口径不符，命中判定先失败（fail-closed）。
    assert verify(session, binding).code is FailureCode.CONFIRM_NOT_FOUND


def test_d5_tampered_risk_list_text_is_detected_as_corrupt(session: Session) -> None:
    binding = make_binding(risk_reasons=("low_confidence", "unparseable_numeric"))
    record_ok(session, binding, "rec-1")
    session.commit()
    tamper(
        session,
        "UPDATE wps_confirmation_record SET risk_reasons_json = '[]' WHERE record_id = 'rec-1'",
    )
    result = verify(session, binding)
    assert result.code is FailureCode.CONFIRM_ROW_CORRUPT
    assert "数组不得为空" in result.detail


def test_d6_database_checks_reject_bad_row_shapes(session: Session) -> None:
    base = {
        "record_id": "raw-1",
        "event_kind": "confirm",
        "confirmation_kind": "model_risk",
        "platform": "wps",
        "principal_id": "u-1",
        "batch_id": "b-1",
        "file_ref": "f-1",
        "sheet_id": "s-1",
        "judgment_run_id": "r-1",
        "input_digest": HEX_A,
        "record_key": "k-1",
        "op_kind": "append_row",
        "operation_discriminator": "d-1",
        "mapping_version": "m-1",
        "payload_digest": HEX_B,
        "subject_digest": HEX_C,
        "scope_json": '["write_back"]',
        "confirmation_policy_version": POLICY,
        "risk_reasons_json": '["low_confidence"]',
        "risk_reasons_digest": HEX_D,
        "actor_id": "reviewer",
        "actor_source": "fixture",
        "authenticated_at": T0.replace(tzinfo=None),
        "recorded_at": T0.replace(tzinfo=None),
        "expires_at": (T0 + HOUR).replace(tzinfo=None),
        "record_digest": HEX_A,
    }

    def expect_rejected(**over: object) -> None:
        values = {**base, **over}
        with pytest.raises(IntegrityError), session.begin_nested():
            session.execute(sa.insert(WpsConfirmationRecord).values(**values))

    expect_rejected(event_kind="other")
    expect_rejected(confirmation_kind="pending")
    expect_rejected(revokes_record_id="rec-x")
    expect_rejected(risk_reasons_json=None)
    expect_rejected(
        event_kind="revoke",
        revokes_record_id=None,
        confirmation_kind="duplicate_candidate",
        risk_reasons_json=None,
        risk_reasons_digest=None,
        candidate_key_digest=HEX_A,
        candidate_batch_value="批2",
        candidate_package_value="包3",
        candidate_column_config="A:B",
        candidate_policy_version="parse-v1",
    )
    expect_rejected(
        confirmation_kind="duplicate_candidate",
        risk_reasons_json=None,
        risk_reasons_digest=None,
        candidate_key_digest=HEX_A,
        candidate_batch_value="批2",
        candidate_package_value=None,
        candidate_column_config="A:B",
        candidate_policy_version="parse-v1",
    )
    assert count_rows(session) == 0


def test_d7_null_means_not_applicable_and_is_bound_in_the_digest(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    row = row_of(session, "rec-1")
    assert row.risk_reasons_json is not None and row.risk_reasons_digest is not None
    assert row.candidate_key_digest is None
    assert row.candidate_batch_value is None
    assert row.candidate_column_config is None
    assert row.candidate_policy_version is None
    assert row.revokes_record_id is None

    cand = candidate_binding()
    record_ok(session, cand, "rec-2")
    session.commit()
    row2 = row_of(session, "rec-2")
    assert row2.risk_reasons_json is None and row2.risk_reasons_digest is None
    assert row2.candidate_key_digest is not None
    # 「不适用」写成 NULL；把它换成空串会同时撞 CHECK 与摘要口径（见 d6 与 e7）。
    tamper(
        session,
        "UPDATE wps_confirmation_record SET candidate_policy_version = '' WHERE record_id='rec-2'",
    )
    assert verify(session, cand).code is FailureCode.CONFIRM_ROW_CORRUPT


def test_d8_honest_boundary_a_full_db_editor_can_recompute_the_digest(session: Session) -> None:
    """**诚实测试**：`record_digest` 是自洽校验，不是签名 —— 这条限制真实存在。

    能整体改写库的人可以连摘要一起重算，本单元**检不出来**。合同第 2 节第 5 条要求把这条
    边界写明、不做无法兑现的承诺，所以这里断言的是「限制存在」，不是「防线有效」。
    """
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    row = row_of(session, "rec-1")
    digests = _BindingDigests(
        domain=ConfirmationDomain.MODEL_RISK,
        subject_digest=row.subject_digest,
        scope_json=row.scope_json,
        confirmation_policy_version=row.confirmation_policy_version,
        risk_reasons_digest=row.risk_reasons_digest,
        candidate_key_digest=row.candidate_key_digest,
    )
    forged_actor = ConfirmationActor(
        "mallory", row.actor_source, row.authenticated_at.replace(tzinfo=UTC)
    )
    forged = _record_digest(
        event_kind=ConfirmationEventKind.CONFIRM,
        record_id=row.record_id,
        binding_digests=digests,
        actor=forged_actor,
        recorded_at=row.recorded_at.replace(tzinfo=UTC),
        expires_at=row.expires_at.replace(tzinfo=UTC),
        revokes_record_id=None,
    )
    tamper(
        session,
        "UPDATE wps_confirmation_record SET actor_id = 'mallory',"
        " actor_source = :source, record_digest = :digest WHERE record_id = 'rec-1'",
        source=forged_actor.actor_source,
        digest=forged,
    )

    result = verify(session, binding)
    assert result.satisfied, "改写者连摘要一起重算 ⇒ 本单元检不出来（文档化边界）"
    assert row_of(session, "rec-1").actor_id == "mallory"
    assert "不构成发送授权" in result.detail


# ===========================================================================
# E 组：撤销
# ===========================================================================


def test_e1_self_reference_is_rejected_before_any_sql(engine, session: Session) -> None:
    counter = SqlCounter(engine)
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    counter.reset()

    result = revoke_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=binding,
        record_id="same-id",
        revokes_record_id="same-id",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is FailureCode.REVOKE_SELF_REFERENCE
    assert counter.count == 0, counter.statements
    assert count_rows(session) == 1


def test_e2_missing_target_and_revoking_a_revocation(session: Session) -> None:
    binding = make_binding()
    missing = revoke_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=binding,
        record_id="rev-1",
        revokes_record_id="ghost",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert missing.code is FailureCode.REVOKE_TARGET_MISSING

    record_ok(session, binding, "rec-1")
    session.commit()
    revoke_ok(session, binding, "rev-1", "rec-1")
    session.commit()

    again = revoke_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=binding,
        record_id="rev-2",
        revokes_record_id="rev-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not again.written
    assert again.code is FailureCode.REVOKE_TARGET_NOT_CONFIRM
    assert count_rows(session) == 2


def test_e3_recorded_id_already_taken_is_rejected(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    again = record_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=binding,
        record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not again.written
    assert again.code is FailureCode.RECORD_ID_INVALID
    assert "append-only" in again.detail
    assert count_rows(session) == 1


def test_e4_cross_subject_revoke_target_is_rejected(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    other = make_binding(subject=make_subject(principal_id="u-2"))
    result = revoke_confirmation(
        session=session,
        provider=FixtureProvider(),
        binding=other,
        record_id="rev-1",
        revokes_record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert not result.written
    assert result.code is FailureCode.REVOKE_TARGET_UNUSABLE
    assert "跨 subject" in result.detail
    assert count_rows(session) == 1
    assert verify(session, binding).satisfied


def test_e5_revoke_does_not_need_the_original_confirmer_but_needs_authorization(
    session: Session,
) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1", provider=FixtureProvider(actor_id="confirmer-ann"))
    session.commit()

    unauthorized = revoke_confirmation(
        session=session,
        provider=UnverifiedActorProvider(),
        binding=binding,
        record_id="rev-1",
        revokes_record_id="rec-1",
        expires_at=T0 + HOUR,
        now=T0,
    )
    assert unauthorized.code is DenialCode.PROVIDER_UNAVAILABLE
    assert verify(session, binding).satisfied

    revoke_ok(session, binding, "rev-1", "rec-1", provider=FixtureProvider(actor_id="revoker-bob"))
    session.commit()
    assert row_of(session, "rev-1").actor_id == "revoker-bob"
    assert verify(session, binding).code is FailureCode.CONFIRM_REVOKED


def test_e6_revocation_without_authorizable_identity_fails_closed(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    revoke_ok(session, binding, "rev-1", "rec-1")
    session.commit()

    provider = FixtureProvider(untrusted_roles=frozenset({PresentedRole.REVOKED_BY}))
    result = verify(session, binding, provider=provider)
    assert not result.satisfied
    assert result.code is FailureCode.REVOCATION_TRUST_UNVERIFIED


def test_e7_corrupt_revocation_row_does_not_leave_the_confirm_valid(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    revoke_ok(session, binding, "rev-1", "rec-1")
    session.commit()
    tamper(
        session,
        "UPDATE wps_confirmation_record SET actor_id = 'mallory' WHERE record_id = 'rev-1'",
    )

    result = verify(session, binding)
    assert not result.satisfied
    assert result.code is FailureCode.REVOCATION_DIGEST_MISMATCH


def test_e8_mismatched_association_is_caught_even_when_the_row_is_self_consistent(
    session: Session,
) -> None:
    """坏关联：撤销行**自身**摘要自洽，但绑定与确认不同 ⇒ 该确认不得继续当有效。

    这条只能由「库里已存在这样一行」的外部写入者构造（公开入口会先拒），因此用仓储 `append`
    直接落一行，正是合同第 2 节「应用层与必要 DB 约束双验」里应用层那一半的取证。
    """
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    confirm = row_of(session, "rec-1")

    foreign_scope = canonical_json(sorted({"write_back", "notify"}))
    digests = _BindingDigests(
        domain=ConfirmationDomain.MODEL_RISK,
        subject_digest=confirm.subject_digest,
        scope_json=foreign_scope,
        confirmation_policy_version=confirm.confirmation_policy_version,
        risk_reasons_digest=confirm.risk_reasons_digest,
        candidate_key_digest=confirm.candidate_key_digest,
    )
    actor = ConfirmationActor(
        confirm.actor_id, confirm.actor_source, confirm.authenticated_at.replace(tzinfo=UTC)
    )
    digest = _record_digest(
        event_kind=ConfirmationEventKind.REVOKE,
        record_id="rev-foreign",
        binding_digests=digests,
        actor=actor,
        recorded_at=T0,
        expires_at=T0 + HOUR,
        revokes_record_id="rec-1",
    )
    row = WpsConfirmationRecord(
        record_id="rev-foreign",
        event_kind="revoke",
        confirmation_kind=confirm.confirmation_kind,
        platform=confirm.platform,
        principal_id=confirm.principal_id,
        batch_id=confirm.batch_id,
        file_ref=confirm.file_ref,
        sheet_id=confirm.sheet_id,
        judgment_run_id=confirm.judgment_run_id,
        input_digest=confirm.input_digest,
        record_key=confirm.record_key,
        op_kind=confirm.op_kind,
        operation_discriminator=confirm.operation_discriminator,
        mapping_version=confirm.mapping_version,
        payload_digest=confirm.payload_digest,
        subject_digest=confirm.subject_digest,
        scope_json=foreign_scope,
        confirmation_policy_version=confirm.confirmation_policy_version,
        risk_reasons_json=confirm.risk_reasons_json,
        risk_reasons_digest=confirm.risk_reasons_digest,
        actor_id=actor.actor_id,
        actor_source=actor.actor_source,
        authenticated_at=confirm.authenticated_at,
        recorded_at=T0.replace(tzinfo=None),
        expires_at=(T0 + HOUR).replace(tzinfo=None),
        revokes_record_id="rec-1",
        record_digest=digest,
    )
    ConfirmationRecordStore(session).append(row)
    session.commit()

    result = verify(session, binding)
    assert not result.satisfied
    assert result.code is FailureCode.REVOCATION_BINDING_MISMATCH


def test_e9_future_revocation_neither_pre_voids_nor_authorizes(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1", expires_at=T0 + timedelta(days=30))
    session.commit()
    later = T0 + timedelta(hours=1)
    revoke_ok(
        session,
        binding,
        "rev-future",
        "rec-1",
        now=later,
        expires_at=later + timedelta(days=30),
    )
    session.commit()

    early = verify(session, binding, now=T0 + timedelta(minutes=30))
    assert early.satisfied, early.detail
    assert verify(session, binding, now=later).code is FailureCode.CONFIRM_REVOKED


def test_e10_persistent_revocation_is_not_resurrected_by_its_own_expiry(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1", expires_at=T0 + timedelta(days=30))
    session.commit()
    revoke_ok(session, binding, "rev-1", "rec-1", expires_at=T0 + timedelta(minutes=10))
    session.commit()

    result = verify(session, binding, now=T0 + timedelta(days=20))
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_REVOKED
    assert "持久不可逆" in result.detail


def test_e11_confirmation_expiry_wins_over_the_revocation_lookup(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1", expires_at=T0 + HOUR)
    session.commit()
    revoke_ok(session, binding, "rev-1", "rec-1", expires_at=T0 + HOUR)
    session.commit()
    result = verify(session, binding, now=T0 + timedelta(hours=2))
    assert result.code is FailureCode.CONFIRM_EXPIRED


def test_e12_duplicate_confirms_pick_the_newest_without_fall_through(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-old", now=T0)
    record_ok(session, binding, "rec-new", now=T0 + timedelta(minutes=10))
    session.commit()
    at_new = T0 + timedelta(minutes=10)

    # 库里两条都有效：取确定性顺序的第一条（最新），而不是数据库自然顺序的第一条。
    assert verify(session, binding, now=at_new).confirmation_ref == "rec-new"

    revoke_ok(session, binding, "rev-new", "rec-new", now=T0 + timedelta(minutes=20))
    session.commit()
    at_revoke = T0 + timedelta(minutes=20)
    result = verify(session, binding, now=at_revoke)
    assert not result.satisfied
    assert result.code is FailureCode.CONFIRM_REVOKED
    assert "rec-new" in result.detail
    # **不回退**：库里还有一条完好、未过期、未撤销的 rec-old，也绝不拿它当授权。
    assert "rec-old" not in result.detail

    revoke_ok(session, binding, "rev-old", "rec-old", now=T0 + timedelta(minutes=25))
    session.commit()
    assert (
        verify(session, binding, now=T0 + timedelta(minutes=25)).code is FailureCode.CONFIRM_REVOKED
    )


def test_e13_selection_is_deterministic_not_database_order(session: Session) -> None:
    binding = make_binding()
    # 两条 recorded_at 相同 ⇒ `record_id` 升序成为决胜项：插入顺序是 zzz 在前，选择仍是 aaa。
    record_ok(session, binding, "zzz")
    record_ok(session, binding, "aaa")
    session.commit()
    assert verify(session, binding).confirmation_ref == "aaa"

    revoke_ok(session, binding, "rev-aaa", "aaa")
    session.commit()
    result = verify(session, binding)
    assert result.code is FailureCode.CONFIRM_REVOKED
    assert "aaa" in result.detail


def test_e14_revoking_twice_is_allowed_and_still_fails_closed(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()
    revoke_ok(session, binding, "rev-1", "rec-1")
    revoke_ok(session, binding, "rev-2", "rec-1")
    session.commit()
    assert count_rows(session) == 3
    assert verify(session, binding).code is FailureCode.CONFIRM_REVOKED


# ===========================================================================
# F 组：Session 所有权、隔离与迁移
# ===========================================================================


@pytest.mark.parametrize("state", ["new", "dirty", "deleted"])
def test_f1_session_with_pending_caller_objects_is_rejected_with_zero_sql(
    engine, session: Session, state: str
) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    if state == "new":
        session.add(WpsConfirmationRecord(record_id="pending"))
    elif state == "dirty":
        row_of(session, "rec-1").actor_source = "caller-changed"
    else:
        session.delete(row_of(session, "rec-1"))

    counter = SqlCounter(engine)
    with pytest.raises(SessionOwnershipViolation) as caught:
        record_confirmation(
            session=session,
            provider=FixtureProvider(),
            binding=binding,
            record_id="rec-2",
            expires_at=T0 + HOUR,
            now=T0,
        )
    assert "待处理对象" in str(caught.value)
    assert f"'{state}'" in str(caught.value) or f"{state}'" in str(caught.value)
    assert counter.count == 0, counter.statements
    session.rollback()
    assert not session.new and not session.dirty and not session.deleted


def test_f2_non_session_object_is_rejected() -> None:
    with pytest.raises(SessionOwnershipViolation):
        record_confirmation(
            session="not-a-session",
            provider=FixtureProvider(),
            binding=make_binding(),
            record_id="rec-1",
            expires_at=T0 + HOUR,
            now=T0,
        )
    with pytest.raises(SessionOwnershipViolation):
        verify_confirmation(
            session=None,
            provider=FixtureProvider(),
            binding=make_binding(),
            now=T0,
        )


def test_f3_uncommitted_event_is_not_authorization_in_another_session(
    engine, session: Session
) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")  # 只 add + flush，**不** commit
    with Session(engine) as other:
        assert count_rows(other) == 0
        assert verify(other, binding).code is FailureCode.CONFIRM_NOT_FOUND
    session.commit()
    with Session(engine) as third:
        assert verify(third, binding).confirmation_ref == "rec-1"


def test_f4_caller_rollback_discards_the_event(engine, session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.rollback()
    with Session(engine) as other:
        assert count_rows(other) == 0
        assert verify(other, binding).code is FailureCode.CONFIRM_NOT_FOUND


def test_f5_flush_failure_propagates_unwrapped(engine, session: Session) -> None:
    class Boom(Exception):
        pass

    @event.listens_for(engine, "before_cursor_execute")
    def _explode(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        if "INSERT INTO wps_confirmation_record" in statement:
            raise Boom("插入故障")

    try:
        with pytest.raises(Boom) as caught:
            record_confirmation(
                session=session,
                provider=FixtureProvider(),
                binding=make_binding(),
                record_id="rec-1",
                expires_at=T0 + HOUR,
                now=T0,
            )
        assert not isinstance(caught.value, ConfirmationRecordInvariantViolation)
    finally:
        event.remove(engine, "before_cursor_execute", _explode)
    session.rollback()
    assert count_rows(session) == 0


def test_f6_repository_offers_append_and_read_only_queries() -> None:
    public = {name for name in dir(ConfirmationRecordStore) if not name.startswith("_")}
    assert public == {"append", "by_record_id", "confirms", "revokes_for"}
    # 按 AST 取「被调用的 Session/查询方法名」：文首文档串里明确写了「这里绝不 `commit()`」，
    # 用源码子串扫会把那句承诺本身当成违规。
    tree = ast.parse(inspect.getsource(ConfirmationRecordStore))
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    forbidden = {
        "commit",
        "rollback",
        "close",
        "delete",
        "update",
        "merge",
        "expire",
        "expire_all",
    }
    assert called & forbidden == set(), sorted(called & forbidden)
    # execute(SELECT columns) 是合法只读查询；下方运行期负控钉住实际SQL与借入实体隔离。
    assert {"add", "flush"} <= called, called


def test_f7_new_modules_never_touch_the_session_lifecycle() -> None:
    forbidden = {"commit", "rollback", "close", "expire", "expire_all", "merge"}
    offenders: list[str] = []
    for path in (SRC_ADAPTER, SRC_APP):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in forbidden
            ):
                offenders.append(f"{path.name}:{node.lineno}:{node.func.attr}")
    assert offenders == [], offenders


def test_f8_verify_never_builds_the_sending_gate_payload() -> None:
    forbidden = {"SyncRequestConfirmationFields", "human_confirmed", "to_sync_request_fields"}
    for path in (SRC_ADAPTER, SRC_APP):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        seen = {
            node.attr if isinstance(node, ast.Attribute) else node.id
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute))
        }
        seen |= {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        assert not seen & forbidden, f"{path.name}：{sorted(seen & forbidden)}"

    assert set(VerificationResult.__dataclass_fields__) == {
        "satisfied",
        "confirmation_ref",
        "code",
        "detail",
    }
    assert not hasattr(VerificationResult, "_fields")


def test_f9_metadata_isolation_and_single_table_creation(engine) -> None:
    assert CONFIRMATION_TABLE_NAME in WpsConfirmationBase.metadata.tables
    assert CONFIRMATION_TABLE_NAME not in Base.metadata.tables
    assert CONFIRMATION_TABLE_NAME not in WpsSyncBase.metadata.tables
    assert WpsConfirmationBase is not Base
    assert WpsConfirmationBase is not WpsSyncBase
    assert not issubclass(WpsConfirmationBase, Base)
    assert WpsConfirmationRecord.__table__.metadata is WpsConfirmationBase.metadata
    with engine.begin() as connection:
        assert set(sa_inspect(connection).get_table_names()) == {CONFIRMATION_TABLE_NAME}


def test_f10_old_sync_table_and_its_rows_are_untouched(tmp_path: Path) -> None:
    eng = create_engine(f"sqlite:///{tmp_path / 'both.sqlite'}")
    try:
        create_wps_sync_tables(eng)
        create_wps_confirmation_tables(eng)
        with Session(eng) as seed:
            seed.execute(
                text(
                    "INSERT INTO wps_sync_operation (id, operation_key, claim_token,"
                    " claim_expires_at, platform, principal_id, sheet_id, judgment_run_id,"
                    " record_key, op_kind, operation_discriminator, payload_snapshot,"
                    " mapping_version, payload_digest, human_confirmed, status,"
                    " attempt_count, created_at, updated_at) VALUES"
                    " ('s1','k1','t1','2026-10-17 09:00:00','wps','u-1','s-1','r-1','rk-1',"
                    "'append_row','d-1','{}','m-1',:digest,0,'pending',0,"
                    "'2026-10-17 08:00:00','2026-10-17 08:00:00')"
                ),
                {"digest": HEX_B},
            )
            seed.commit()

        counter = SqlCounter(eng)
        with Session(eng) as sess:
            binding = make_binding()
            record_ok(sess, binding, "rec-1")
            sess.commit()
            revoke_ok(sess, binding, "rev-1", "rec-1")
            sess.commit()
            assert verify(sess, binding).code is FailureCode.CONFIRM_REVOKED

            writes_to_sync = [
                item
                for item in counter.statements
                if "wps_sync_operation" in item
                and any(head in item for head in ("UPDATE", "DELETE", "INSERT"))
            ]
            assert writes_to_sync == [], writes_to_sync
            rows = sess.execute(text("SELECT * FROM wps_sync_operation")).mappings().all()
            assert len(rows) == 1
            assert rows[0]["human_confirmed"] in (0, False)
            assert rows[0]["status"] == "pending"
            assert rows[0]["payload_digest"] == HEX_B
    finally:
        eng.dispose()


def test_f11_registration_exports_both_bases_without_changing_identity() -> None:
    from src.infrastructure.db.wps_sync_registration import WpsConfirmationBase as registered_conf
    from src.infrastructure.db.wps_sync_registration import WpsSyncBase as registered_sync

    assert registered_conf is WpsConfirmationBase
    assert registered_sync is WpsSyncBase
    assert registered_sync is not registered_conf

    env_text = ENV_PY.read_text(encoding="utf-8")
    assert env_text.count("target_metadata =") == 1
    assert "Base.metadata" in env_text
    assert "WpsSyncBase.metadata" in env_text
    assert "WpsConfirmationBase.metadata" in env_text


def test_f12_verify_does_not_mutate_the_passed_binding_or_any_row(session: Session) -> None:
    binding = make_binding()
    record_ok(session, binding, "rec-1")
    session.commit()

    snapshot = (
        binding.subject,
        binding.domain,
        binding.scope,
        binding.confirmation_policy_version,
        binding.risk_reasons,
        binding.candidate,
    )
    rows_before = [
        (row.record_id, row.record_digest, row.event_kind)
        for row in session.scalars(select(WpsConfirmationRecord))
    ]
    session.expire_all()

    assert verify(session, binding).satisfied
    after = (
        binding.subject,
        binding.domain,
        binding.scope,
        binding.confirmation_policy_version,
        binding.risk_reasons,
        binding.candidate,
    )
    assert after == snapshot
    assert not session.new and not session.dirty and not session.deleted
    rows_after = [
        (row.record_id, row.record_digest, row.event_kind)
        for row in session.scalars(select(WpsConfirmationRecord))
    ]
    assert rows_after == rows_before
    assert count_rows(session) == 1


def test_f13_migration_creates_and_drops_only_this_table(tmp_path: Path) -> None:
    db_path = tmp_path / "m5c-roundtrip.sqlite"
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"

    def alembic(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

    heads = alembic("heads")
    assert heads.returncode == 0, heads.stdout + heads.stderr
    assert heads.stdout.count("(head)") == 1, heads.stdout
    from src.api.deps import ALEMBIC_HEAD

    assert ALEMBIC_HEAD in heads.stdout
    history = alembic("history")
    assert history.returncode == 0, history.stdout + history.stderr
    assert "b5e1c9a4d7f2" in history.stdout

    upgraded = alembic("upgrade", "b5e1c9a4d7f2")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    tables = _table_names(db_path)
    assert CONFIRMATION_TABLE_NAME in tables
    assert "wps_sync_operation" in tables
    old_tables = tables - {CONFIRMATION_TABLE_NAME}

    downgraded = alembic("downgrade", "c4d0d8b4cfd2")
    assert downgraded.returncode == 0, downgraded.stdout + downgraded.stderr
    after_down = _table_names(db_path)
    assert CONFIRMATION_TABLE_NAME not in after_down
    assert after_down == old_tables, after_down ^ old_tables

    again = alembic("upgrade", "head")
    assert again.returncode == 0, again.stdout + again.stderr
    check = alembic("check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert "No new upgrade operations detected" in check.stdout


def _table_names(db_path: Path) -> set[str]:
    eng = create_engine(f"sqlite:///{db_path}")
    try:
        return set(sa_inspect(eng).get_table_names())
    finally:
        eng.dispose()


# Regression: fresh query snapshots must not reuse borrowed ORM cache entries.
def test_g1_cached_confirmation_does_not_hide_committed_corruption(engine):
    binding = make_binding()
    with Session(engine) as writer:
        record_ok(writer, binding, "cached-confirm")
        writer.commit()
    with Session(engine, expire_on_commit=False) as reader:
        held = row_of(reader, "cached-confirm")
        assert verify(reader, binding).satisfied
        with Session(engine) as writer:
            writer.execute(
                text(
                    "UPDATE wps_confirmation_record SET actor_id='mallory' "
                    "WHERE record_id='cached-confirm'"
                )
            )
            writer.commit()
        checked = verify(reader, binding)
        assert held.actor_id == "fixture-reviewer", "borrowed ORM object must not be refreshed"
        assert not checked.satisfied, checked
        assert checked.code is FailureCode.CONFIRM_DIGEST_MISMATCH


def test_g2_cached_revocation_does_not_hide_committed_corruption(engine):
    binding = make_binding()
    with Session(engine) as writer:
        record_ok(writer, binding, "cached-base")
        revoke_ok(writer, binding, "cached-revoke", "cached-base", now=T0 + timedelta(minutes=10))
        writer.commit()
    with Session(engine, expire_on_commit=False) as reader:
        held = row_of(reader, "cached-revoke")
        assert verify(reader, binding, now=T0 + timedelta(minutes=5)).satisfied
        with Session(engine) as writer:
            writer.execute(
                text(
                    "UPDATE wps_confirmation_record SET actor_id='mallory' "
                    "WHERE record_id='cached-revoke'"
                )
            )
            writer.commit()
        checked = verify(reader, binding, now=T0 + timedelta(minutes=5))
        assert held.actor_id == "fixture-reviewer", "do not refresh the borrowed ORM instance"
        assert not checked.satisfied, checked
        assert checked.code is FailureCode.REVOCATION_DIGEST_MISMATCH


def test_g3_mixed_stored_timezone_rows_fail_closed_without_sort_exception(session):
    binding = make_binding()
    record_ok(session, binding, "sort-old", now=T0)
    record_ok(session, binding, "sort-aware", now=T0 + timedelta(minutes=1))
    session.commit()
    session.execute(
        text(
            "UPDATE wps_confirmation_record SET recorded_at='2026-10-17 08:01:00+00:00' "
            "WHERE record_id='sort-aware'"
        )
    )
    session.commit()
    checked = verify(session, binding, now=T0 + timedelta(minutes=2))
    assert not checked.satisfied
    assert checked.code is FailureCode.CONFIRM_ROW_CORRUPT


def test_g4_repository_read_snapshots_leave_identity_map_and_sql_read_only(engine):
    binding = make_binding()
    with Session(engine) as writer:
        record_ok(writer, binding, "snapshot-read")
        writer.commit()
    with Session(engine, expire_on_commit=False) as reader:
        held = row_of(reader, "snapshot-read")
        identities_before = dict(reader.identity_map)
        counter = SqlCounter(engine)
        store = ConfirmationRecordStore(reader)
        direct = store.by_record_id("snapshot-read")
        confirms = store.confirms(held.subject_digest, held.confirmation_kind)
        revokes = store.revokes_for("snapshot-read")
        assert direct is not held
        assert confirms[0] is not held
        assert direct.record_id == confirms[0].record_id == "snapshot-read"
        assert revokes == ()
        assert sa_inspect(direct).transient
        assert sa_inspect(confirms[0]).transient
        assert dict(reader.identity_map) == identities_before
        assert not reader.new and not reader.dirty and not reader.deleted
        assert len(counter.statements) == 3
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in counter.statements)
