"""M5-a 阶段 2 R1：**唯一合法建行入口**的静态守卫（工程师 O-4 建议）。

守卫什么
--------
全仓 `.py` 里，`WpsSyncOperation(...)` 这个**构造调用**只允许出现在
`src/adapters/wps/sync_log.py` 的 `WpsSyncOperationRepository.claim` 方法内。

为什么要这条
------------
限定解冻 `sync_log.py` 是为了给认领行加 `claim_kind`（"谁能发送"的判定下沉到
SQL WHERE）。若将来出现**第二条**建行路径绕过 `claim()` 直接构造
`WpsSyncOperation(...)` 且不写 `claim_kind`，就会造出**来源为 NULL、且永远发不出去**
的行 —— fail-closed 会把它们**永久钉死**，而且从业务侧看就是"操作神秘失踪"。
这条守卫把"唯一合法建行入口"钉住，让那种改动**当场红**。

为什么用**两层**独立取数
------------------------
* **AST 层**：只认"被调用名就是 `WpsSyncOperation`"的 `Call` 节点，并给出
  所在的**限定名**（类.方法）。抓不到 `Model = WpsSyncOperation` 之后再 `Model(...)`。
* **词法层**：用 `tokenize` 把**注释与字符串字面量**（含 docstring）整体剔掉后，
  再找 `WpsSyncOperation` 紧跟 `(` 的位置。这样既不会把 docstring / 注释里对规范
  原文的**引述**当成实现（假红），也不依赖调用形态。
  类定义 `class WpsSyncOperation(WpsSyncBase):` 里也有这个名字，按"前一词法单元
  是 `class` **或** `def`"排除 —— 两者都是**定义**，不是建行调用
  （`def 名字(` 语法上不可能是调用；不排掉它会产生**假红**）。

两层结果必须**互相一致**：任一层单独漏了，另一层会把它暴露出来。

诚实边界
--------
两层都拦不住 `M = WpsSyncOperation; M(...)` 这种**经变量别名**的构造。本守卫
**不宣称**覆盖了它；真要堵死那一类需要运行时包装，不在本轮范围。
"""

from __future__ import annotations

import ast
import tokenize
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.adapters.wps.claim import CasOutcome, ClaimHandle, ClaimKind, ClaimRequest
from src.adapters.wps.errors import ErrorCode, WpsSyncError
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import (
    CLAIM_KIND_COLUMN_MISSING,
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application.wps_sync_service import (
    CLAIM_KIND_UNVERIFIABLE,
    RunPointer,
    Stage2Code,
    WpsSyncService,
)

ROOT = Path(__file__).resolve().parents[2]

# 扫描范围：与 ruff 的 `extend-exclude = ["web", ".cache"]` 同一口径，
# 再排除隐藏目录（.venv / .git / .mypy_cache / .pytest_cache / .m4a1-* 等）、
# `__pycache__`、`var`、`node_modules`。
_SKIP_PARTS = frozenset({"web", "__pycache__", "var", "node_modules", ".cache"})

# 唯一被允许的建行位置。
_ALLOWED_FILE = "src/adapters/wps/sync_log.py"
_ALLOWED_QUALNAME = "WpsSyncOperationRepository.claim"

_MODEL_NAME = "WpsSyncOperation"


def _python_files() -> tuple[Path, ...]:
    candidates: list[Path] = []
    for path in sorted(ROOT.rglob("*.py")):
        relative = path.relative_to(ROOT).parts
        if any(part.startswith(".") for part in relative):
            continue
        if any(part in _SKIP_PARTS for part in relative):
            continue
        candidates.append(path)
    return tuple(candidates)


def _ast_hits() -> tuple[tuple[str, int, str], ...]:
    """`(相对路径, 行号, 限定名)` —— 所有**被调用名为** `WpsSyncOperation` 的调用。"""
    hits: list[tuple[str, int, str]] = []
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = node.func
            name = getattr(called, "id", None) or getattr(called, "attr", None)
            if name != _MODEL_NAME:
                continue
            # 由内向外找最近的 def / class，拼出限定名（不含模块级前缀）。
            qualname: list[str] = []
            ancestor: ast.AST = node
            while ancestor in parents:
                ancestor = parents[ancestor]
                if isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qualname.append(ancestor.name)
                elif isinstance(ancestor, ast.ClassDef):
                    qualname.append(f"{ancestor.name}.")
            hits.append(
                (
                    str(path.relative_to(ROOT)),
                    node.lineno,
                    "".join(reversed(qualname)) or "<module>",
                )
            )
    return tuple(sorted(hits))


def _lexical_hits() -> tuple[tuple[str, int], ...]:
    """`(相对路径, 行号)` —— 剔掉注释与字符串后，`WpsSyncOperation` 紧跟 `(` 的位置。"""
    hits: list[tuple[str, int]] = []
    for path in _python_files():
        with path.open("rb") as handle:
            tokens = list(tokenize.tokenize(handle.readline))
        kept = [
            (token.type, token.string, token.start[0])
            for token in tokens
            # STRING 含 docstring；COMMENT 含注释。两者都要剔，否则会把
            # "规范原文引述"当成实现（假红）。
            if token.type not in (tokenize.COMMENT, tokenize.STRING)
            and token.type in (tokenize.NAME, tokenize.OP)
        ]
        # 循环变量**不叫** `text`：它会遮蔽 `sqlalchemy.text`（F402），
        # 而本文件下面缺列那条用例还要用 `text(...)` 发原生 SQL。
        for index, (kind, token_text, row) in enumerate(kept[:-1]):
            if kind != tokenize.NAME or token_text != _MODEL_NAME:
                continue
            following = kept[index + 1]
            if following[0] != tokenize.OP or following[1] != "(":
                continue
            previous = kept[index - 1] if index > 0 else None
            if (
                previous is not None
                and previous[0] == tokenize.NAME
                and previous[1]
                in (
                    "class",
                    "def",
                )
            ):
                # `class WpsSyncOperation(WpsSyncBase):` —— 类定义，不是建行调用；
                # `def WpsSyncOperation(...)` —— **同名普通函数**也不是建行调用
                # （`def 名字(` 语法上不可能是调用）。D-1：两条都排掉，
                # 否则「恰好同名的函数」会被词法层多算一处 ⇒ 与 AST 层不一致 ⇒ **假红**。
                continue
            hits.append((str(path.relative_to(ROOT)), row))
    return tuple(sorted(hits))


def test_scan_scope_is_not_vacuous() -> None:
    """防**假绿**：扫到 0 个文件也会让下面两条"恰好 1 处"成立。

    故先证明扫描范围本身是有效的：文件数足够多，且被守卫的那个文件**确实在范围内**。
    """
    files = _python_files()
    assert len(files) > 200, f"扫描范围异常，只找到 {len(files)} 个 .py 文件"
    relative = {str(path.relative_to(ROOT)) for path in files}
    assert _ALLOWED_FILE in relative


def test_wps_sync_operation_is_constructed_only_in_claim() -> None:
    """AST 层：全仓**恰好一处** `WpsSyncOperation(...)`，且在 `claim()` 内。"""
    hits = _ast_hits()
    assert len(hits) == 1, f"建行入口不止一处，实测命中：{hits}"
    path, _lineno, qualname = hits[0]
    assert path == _ALLOWED_FILE
    assert qualname == _ALLOWED_QUALNAME


def test_lexical_layer_agrees_with_ast_layer() -> None:
    """词法层与 AST 层必须**互相一致**：漏在任一层的写法会被另一层暴露。

    D-2：两边都按**多重集**比（**不**去重）。
    改前 AST 侧用了 `{(path, lineno)}` 去重、词法侧没去重 ⇒ 两处构造落在**同一行**
    时会塌成 1 vs 2，报出**理由错误**的不一致。去重会让这条断言丢失
    "同一行两处"这个信息，故正确做法是**两侧都不去重**。
    """
    ast_locations = tuple(sorted((path, lineno) for path, lineno, _ in _ast_hits()))
    assert _lexical_hits() == ast_locations


def test_no_construction_site_outside_adapters() -> None:
    """`src/adapters/wps/` 之外（含全部测试与脚本）**不得**出现建行调用。

    这一条是对上面"恰好一处"的**独立复述**：测试夹具若想造行，必须走 `claim()`，
    不许直接 `WpsSyncOperation(...)` —— 否则用例会绕过 `claim_kind` 的写入，
    测出来的"已纳管"是假象。
    """
    for path, _lineno, _qualname in _ast_hits():
        assert path.startswith("src/adapters/wps/"), f"越界建行：{path}"


# ===========================================================================
# 行为守卫：来源（`claim_kind`）**必须**由存储层 SQL 判定
#
# 这一组依赖 `claim_kind` 列（限定解冻 `sync_log.py` 后新增）。
# 它们与上面四条静态守卫是**互补**的两半：
#   * 静态守卫 ⇒ 建行入口唯一 ⇒ 不会出现"根本没写来源"的行；
#   * 行为守卫 ⇒ 即便行上的来源被**改成** NULL / 脏值，或句柄被**伪造**，
#     发送许可与恢复入口仍必须被拦在 **SQL 层**。
#
# 实测口径（本组 5 条在"实现已修好"的源码上跑）：
# 若**红** ⇒ 实现有漏，**不得**改断言迁就代码。
# ===========================================================================

T0 = datetime(2026, 10, 9, 5, 0, 0)
LEASE_SECONDS = 30
FILE_ID = "file-aaa"
SHEET_ID = "sheet-1"
MAP_VERSION = "map-v1"
RUN_ID = "run-1"
ROW_VALUES: dict[str, str] = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}


def _claim_row(tmp_path: Path) -> tuple[Session, WpsSyncOperationRepository, str]:
    """临时库 + 一条已认领的行。`claim_kind` 由**唯一的**建行入口写成 `original`。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'wps.sqlite'}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    snapshot = build_payload_snapshot(ROW_VALUES)
    operation_key = build_operation_key(
        OperationKeyInputs(
            platform="kdocs",
            principal_id="tenant-1",
            file_ref=FILE_ID,
            sheet_id=SHEET_ID,
            judgment_run_id=RUN_ID,
            record_key="rec-1",
            op_kind="append",
            operation_discriminator="",
        )
    )
    repository = WpsSyncOperationRepository(session)
    claimed = repository.claim(
        ClaimRequest(
            platform="kdocs",
            principal_id="tenant-1",
            file_id=FILE_ID,
            file_token=None,
            sheet_id=SHEET_ID,
            judgment_run_id=RUN_ID,
            record_key="rec-1",
            op_kind="append",
            operation_discriminator="",
            payload_snapshot=snapshot,
            mapping_version=MAP_VERSION,
            payload_digest=build_payload_digest(snapshot.encode("utf-8"), MAP_VERSION),
        ),
        operation_key=operation_key,
        claim_token="tok-A",
        now=T0,
        lease_seconds=LEASE_SECONDS,
    )
    assert claimed.handle is not None
    assert str(_row(session, operation_key).claim_kind) == ClaimKind.ORIGINAL.value
    return session, repository, operation_key


def _row(session: Session, operation_key: str) -> WpsSyncOperation:
    row = session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
    )
    assert row is not None
    return row


def _send_handle(row: WpsSyncOperation) -> ClaimHandle:
    """**合法**的发送句柄：原持有者的 token + 未过期的租约 + `ORIGINAL`。"""
    return ClaimHandle(
        operation_key=str(row.operation_key),
        claim_token=str(row.claim_token),
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=row.claim_expires_at,
    )


def _reset(session: Session, operation_key: str, claim_kind: str | None) -> None:
    """把行复位到"待发送"形态，并把来源**显式**设成指定值。

    为什么要复位：`mark_sent` 一旦成功就会把状态改成 `SENT`，下一次调用会因为
    `status != CLAIMED` 而失败 —— 那测到的就不是"来源"了。故每条用例前都复位。
    """
    row = _row(session, operation_key)
    row.status = SyncStatus.CLAIMED.value
    row.claim_expires_at = T0 + timedelta(seconds=LEASE_SECONDS)
    row.claim_kind = claim_kind
    session.commit()


def test_claim_kind_null_is_fail_closed_for_send_permission(tmp_path: Path) -> None:
    """§7.3：来源为 **NULL** ⇒ 持有效 token + 未过期租约也**拿不到**发送许可。

    NULL 在 SQL 里恒不命中**正向等值**条件（`claim_kind == 'original'`）⇒
    更新 0 行。这是 fail-closed 的核心：来源不可核实 ⇒ 拒发，
    **不得**默认成 `original`（那正是本次要修的漏洞形态）。
    """
    session, repository, operation_key = _claim_row(tmp_path)
    _reset(session, operation_key, None)
    row = _row(session, operation_key)
    assert row.claim_kind is None  # 来源不可核实
    assert row.claim_expires_at > T0  # 租约**未过期**：拒发的理由只能是来源

    outcome = repository.mark_sent(_send_handle(row), now=T0)
    assert outcome is not CasOutcome.APPLIED
    assert outcome is CasOutcome.SEND_DENIED_TAKEOVER
    # 许可未授予 ⇒ 行仍是 `CLAIMED`，没有外部写机会。
    assert _row(session, operation_key).status == SyncStatus.CLAIMED.value


def test_claim_kind_out_of_set_value_is_fail_closed_for_send_permission(tmp_path: Path) -> None:
    """§7.3：来源是**集合外的脏值**（`'MANAGER'`）⇒ 同样拒发。

    与 NULL 那条分开写：NULL 靠"三值逻辑恒不命中"，脏值靠"正向等值不相等"，
    是**两条不同的**判定路径，不能互相替代。
    """
    session, repository, operation_key = _claim_row(tmp_path)
    _reset(session, operation_key, "MANAGER")
    row = _row(session, operation_key)
    assert row.claim_expires_at > T0

    outcome = repository.mark_sent(_send_handle(row), now=T0)
    assert outcome is not CasOutcome.APPLIED
    assert outcome is CasOutcome.SEND_DENIED_TAKEOVER
    assert _row(session, operation_key).status == SyncStatus.CLAIMED.value


def test_claim_kind_original_control_grants_send_permission(tmp_path: Path) -> None:
    """**正向自检**：除来源外条件完全相同，来源设成 `original` ⇒ **必须**放行。

    没有这条，"拒发"可能只是因为夹具把租约 / token / 状态也弄坏了 ——
    那测到的就不是来源。它证明上两条拒的是**来源本身**。
    """
    session, repository, operation_key = _claim_row(tmp_path)
    _reset(session, operation_key, ClaimKind.ORIGINAL.value)
    row = _row(session, operation_key)
    assert str(row.claim_kind) == ClaimKind.ORIGINAL.value
    assert row.claim_expires_at > T0

    outcome = repository.mark_sent(_send_handle(row), now=T0)
    assert outcome is CasOutcome.APPLIED
    assert _row(session, operation_key).status == SyncStatus.SENT.value


def test_reverse_forged_takeover_handle_is_denied_on_recovery_entry(tmp_path: Path) -> None:
    """§7.5：**反向伪造** —— 原持有者 A 用自己的**合法 token** 伪造 `TAKEOVER` 句柄
    走恢复入口 ⇒ 必须被拒。

    **关键点（为什么这条比 §7.3 更能证明"下沉到存储层"）**：
    伪造的句柄 `kind` 就是 `ClaimKind.TAKEOVER`，它能**顺利通过**进程内的
    `handle.kind is not ClaimKind.TAKEOVER ⇒ RECOVERY_DENIED_ORIGINAL` 检查，
    也能通过法定边检查（`CLAIMED → UNRESOLVED` 在恢复表里）、CAS 四条
    （token 是 A 自己的、状态是 `CLAIMED`、租约未过期）。
    **唯一**能拦住它的是 SQL 里那一条 `claim_kind == 'takeover'`
    —— 而库里这一行是 `original` ⇒ 更新 0 行。
    所以这条证明的是：恢复入口的来源判定**同样**下沉到了存储层，
    不只是 `mark_sent` 一处。
    """
    session, repository, operation_key = _claim_row(tmp_path)
    row = _row(session, operation_key)
    # 库里这一行的来源是 `original`（A 是原持有者），租约未过期。
    assert str(row.claim_kind) == ClaimKind.ORIGINAL.value
    assert row.claim_expires_at > T0

    forged = ClaimHandle(
        operation_key=operation_key,
        claim_token=str(row.claim_token),  # **A 自己的合法 token**
        kind=ClaimKind.TAKEOVER,  # 伪造：A 其实是原持有者
        claim_expires_at=row.claim_expires_at,
    )
    # 进程内那道检查会被它骗过去 —— 这正是必须在 SQL 层拦住的根据。
    assert forged.kind is ClaimKind.TAKEOVER

    outcome = repository.record_takeover_recovery(
        forged,
        expected_status=SyncStatus.CLAIMED,
        new_status=SyncStatus.UNRESOLVED,
        now=T0,
    )
    assert outcome is not CasOutcome.APPLIED
    # 行**未被**改写成 `UNRESOLVED`：来源不对 ⇒ 恢复入口不得落地结论。
    assert _row(session, operation_key).status == SyncStatus.CLAIMED.value


def test_claim_kind_column_missing_is_reported_not_raised(tmp_path: Path) -> None:
    """缺列（旧库 / 迁移未执行）⇒ **结构化阻断**，不逃逸 `OperationalError`。

    三条硬要求（缺列专节）：① 不逃逸 `OperationalError`；② 不自动 `ALTER TABLE`；
    ③ **不默认** `original`（那正是本次要修的漏洞形态）。
    缺列与"来源是 NULL"是**两件不同的事**：前者是**结构**问题，SQL 根本执行不了。

    构造方式：`create_wps_sync_tables()` 建好表后用 `ALTER TABLE ... DROP COLUMN`
    把列摘掉，模拟"库结构落后于代码"。
    """
    session, repository, operation_key = _claim_row(tmp_path)
    # 句柄必须在**摘列之前**造好：摘列 + `commit()` 之后 ORM 实例会被 expire，
    # 再访问它的属性会触发**全列 refresh**（`WHERE id = ?`），而 refresh 会连
    # 已摘掉的列一起选 ⇒ 那是**夹具**自己炸，不是被测行为。
    handle = _send_handle(_row(session, operation_key))
    session.execute(text("ALTER TABLE wps_sync_operation DROP COLUMN claim_kind"))
    session.commit()
    # 摘列后 identity map 里的实例一律失效，杜绝任何隐式 refresh 再碰到缺列。
    session.expunge_all()

    with pytest.raises(WpsSyncError) as caught:
        repository.mark_sent(handle, now=T0)
    # ① 不逃逸：抛的是**领域**错误，不是 SQLAlchemy 自己的故障形态。
    assert not isinstance(caught.value, SQLAlchemyError)
    # ③ 不默认 original ⇒ **不给**发送许可（异常本身就不是 APPLIED）。
    assert caught.value.code is ErrorCode.UNRESOLVED
    assert caught.value.detail == CLAIM_KIND_COLUMN_MISSING
    assert "claim_kind" in caught.value.detail.lower()
    # ② 不自动 ALTER：列**仍然**是缺的（PRAGMA 直接问库结构，不走 ORM）。
    columns = {item[1] for item in session.execute(text("PRAGMA table_info(wps_sync_operation)"))}
    assert "claim_kind" not in columns
    # 摘列之后不得再用 ORM 全列读取，只按列名取状态。
    status = session.execute(
        text("SELECT status FROM wps_sync_operation WHERE operation_key = :key"),
        {"key": operation_key},
    ).scalar()
    assert status == SyncStatus.CLAIMED.value


# ===========================================================================
# 行为守卫：`_resume_claim`（W2 重入发送）的**来源兜底**
#
# 为什么这一段必须**直接调** `_resume_claim`，而不能走公开入口 `replay()`：
# 我逐行读过 `replay()`（编排层），它在到达 `_resume_claim` 之前已经**先**用
# 同一列拦了两道：
#   * L591-606：`handle_kind = self._claim_kind_of(row)`；`None`（NULL / 集合外脏值）
#     ⇒ 当场 `CONFLICTED_IN_FLIGHT`，根本不会往下走；
#   * L666：`if handle_kind is ClaimKind.ORIGINAL and status is SyncStatus.CLAIMED`
#     ⇒ 只有来源是 `ORIGINAL` 才进入 `_resume_claim`。
# 也就是说：**从公开入口看，M-D（把 `_resume_claim` 里那道检查换成 `if False:`）
# 是一个等价变异体** —— 它改的那行在公开路径上永远不成立，怎么走都一样。
# 想让它被抓住，只能把"来源非 ORIGINAL"这一状态**直接**送进 `_resume_claim`。
# 这段是纵深防御的第四层，值得单独钉住，故用直调方式常驻。
#
# 三条各自独立（不挤在一条里 —— 两条断言互相掩护是本项目反复踩的坑）：
#   ① `takeover`  ② `NULL`  ③ 集合外脏值 `"TAKEOVER"`
# ===========================================================================


class _FixedClock:
    """不推进的注入时钟：`_resume_claim` 内 `self._clock()` 恒返回 `T0`。"""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _FixedRunPointer:
    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        return self._runs


def _resume_claim_env(
    tmp_path: Path, claim_kind: str | None
) -> tuple[WpsSyncService, WpsSyncOperation, MockSheetAdapter]:
    """一条 `CLAIMED`、租约未过期、来源被显式设成 `claim_kind` 的行 + 一个服务。

    除"来源"外，其余条件全部按**放行**的形态给：token 与行上当前 token 逐字节
    相同、租约未过期、状态 `CLAIMED` ⇒ 唯一的阻断因素只能是来源这一列。
    """
    session, _repository, operation_key = _claim_row(tmp_path)
    _reset(session, operation_key, claim_kind)
    adapter = MockSheetAdapter(
        MockTargetConfig(
            platform="kdocs",
            sheet_kind="ksheet_v1",
            file_id=FILE_ID,
            sheet_id=SHEET_ID,
            columns=tuple(sorted(ROW_VALUES)),
            mapping_version=MAP_VERSION,
        ),
        tmp_path / "resume-target.json",
    )
    service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=_FixedRunPointer(
            (
                RunPointer(
                    judgment_run_id=RUN_ID,
                    input_digest="digest-1",
                    status="active",
                    record_count=1,
                    is_current=True,
                ),
            )
        ),
        probe=adapter,
        clock=_FixedClock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-NEW",
        repository=WpsSyncOperationRepository(session),
        reconcile_key_column=None,
    )
    return service, _row(session, operation_key), adapter


def _assert_resume_blocked_by_source(report: object, adapter: MockSheetAdapter) -> None:
    """`_resume_claim` 因**来源**被拦下时应有的形态（三条用例共用）。

    判据取**错误码与 diagnostics**，而不是只取 `status`：
    M-D 把那道检查换成 `if False:` 之后，会继续走到 `mark_sent`，而 `mark_sent`
    的 SQL 里仍有 `claim_kind == 'original'` ⇒ 更新 0 行 ⇒ 报出的**也是**
    `CONFLICTED_IN_FLIGHT`。只看 `status` 分辨不出来 —— 必须看码。
    """
    from src.application.wps_sync_service import SyncReport  # 局部导入：避免动文件头

    assert isinstance(report, SyncReport)
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert report.error_code == (
        f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.TAKEOVER_RECONCILE_ONLY.value}"
    )
    # 诊断项里必须能看出"拒的是来源"，而不是"拒的是 token / 租约 / 状态"。
    assert Stage2Code.SEND_PERMISSION_DENIED.value in report.diagnostics
    assert Stage2Code.TAKEOVER_RECONCILE_ONLY.value in report.diagnostics
    assert CLAIM_KIND_UNVERIFIABLE in report.diagnostics
    # 许可未授予 ⇒ 外部写**一次都没发生**（真实调用计数，不是等价形态）。
    assert adapter.write_call_count() == 0
    assert adapter.row_count() == 0


def test_r1_m_d_resume_claim_blocks_takeover_source(tmp_path: Path) -> None:
    """M-D ①：行上来源是 `takeover` ⇒ `_resume_claim` 必须拦在**方法内**那一道。

    调用方出示的 token 与行上当前 token 逐字节相同、租约未过期、状态 `CLAIMED`
    ⇒ 唯一的阻断因素就是来源。
    """
    service, row, adapter = _resume_claim_env(tmp_path, ClaimKind.TAKEOVER.value)
    assert str(row.claim_kind) == ClaimKind.TAKEOVER.value
    assert row.claim_expires_at > T0

    _assert_resume_blocked_by_source(service._resume_claim(row, str(row.claim_token)), adapter)


def test_r1_m_d_resume_claim_blocks_null_source(tmp_path: Path) -> None:
    """M-D ②：来源是 **NULL**（缺值）⇒ fail-closed，绝不猜一个默认值放行。

    与 ① 分开写：① 靠"正向等值不相等"，② 靠"三值逻辑恒不命中"，是**两条不同的**
    判定路径，不能互相替代。
    """
    service, row, adapter = _resume_claim_env(tmp_path, None)
    assert row.claim_kind is None  # 来源不可核实
    assert row.claim_expires_at > T0

    _assert_resume_blocked_by_source(service._resume_claim(row, str(row.claim_token)), adapter)


def test_r1_m_d_resume_claim_blocks_out_of_set_source(tmp_path: Path) -> None:
    """M-D ③：来源是**集合外脏值**（`'TAKEOVER'` 大写误写）⇒ 同样拦截。

    再单列一条的理由：脏值既不是 NULL 也不是合法枚举值，`_claim_kind_of` 走的是
    "两条正向等值都不命中"这条路，与 ① ② 都不同。
    """
    service, row, adapter = _resume_claim_env(tmp_path, "TAKEOVER")
    assert str(row.claim_kind) == "TAKEOVER"
    assert row.claim_expires_at > T0

    _assert_resume_blocked_by_source(service._resume_claim(row, str(row.claim_token)), adapter)
