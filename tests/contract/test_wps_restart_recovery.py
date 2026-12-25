"""M5-a 阶段 2：**跨进程（subprocess）**重启恢复（范围 §11.2 #15 / §11.6）。

为什么单独一个文件、且必须用独立进程
------------------------------------
§11.6 写死：**只用进程内 dict 或 `:memory:` 数据库，不能算"重启恢复"通过。**
所以本文件里每一条用例都是：

1. 父进程起**子进程 A**（`scripts.wps_stage2_probe attempt`），按 §5.9 的窗口
   在指定点 `os._exit` 掉；
2. 父进程**直接读磁盘**：临时 SQLite 文件里的认领行 + JSON 状态文件里的
   目标行数与写调用计数；
3. 父进程再起**子进程 B**（`recover`），打开**同一份文件**执行恢复；
4. 断言恢复**没有增加**外部写调用、**没有新增**目标行（这是复核方点名的硬要求：
   只证明"读到了认领行"等于什么都没证明）。

子进程显式传 `--db` / `--state`，**不继承**父进程的开发库 DSN（§11.6 G4）。
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.adapters.wps.mock_adapter import CRASH_EXIT_CODE
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import WpsSyncOperation, create_wps_sync_tables

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 10, 9, 5, 0, 0)
LEASE_SECONDS = 30


def _probe(*args: str) -> tuple[int, dict[str, object]]:
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.wps_stage2_probe", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, object] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("{"):
            payload = dict(json.loads(line))
    return proc.returncode, payload


def _attempt(
    tmp_path: Path,
    mode: str,
    *,
    fault: str = "",
    now: datetime = T0,
    token: str = "",
) -> tuple[int, dict]:
    return _probe(
        "attempt",
        "--db",
        str(tmp_path / "wps.sqlite"),
        "--state",
        str(tmp_path / "target.json"),
        "--mode",
        mode,
        "--fault",
        fault,
        "--now",
        now.isoformat(),
        "--lease",
        str(LEASE_SECONDS),
        "--token",
        token,
    )


def _recover(
    tmp_path: Path,
    *,
    now: datetime,
    claim_token: str = "",
) -> tuple[int, dict]:
    return _probe(
        "recover",
        "--db",
        str(tmp_path / "wps.sqlite"),
        "--state",
        str(tmp_path / "target.json"),
        "--now",
        now.isoformat(),
        "--lease",
        str(LEASE_SECONDS),
        "--claim-token",
        claim_token,
    )


def _db_status(tmp_path: Path) -> str | None:
    engine = create_engine(f"sqlite:///{tmp_path / 'wps.sqlite'}")
    create_wps_sync_tables(engine)
    with Session(engine) as session:
        row = session.scalar(select(WpsSyncOperation))
        return None if row is None else str(row.status)
    engine.dispose()


def _state(tmp_path: Path) -> dict[str, object]:
    return dict(json.loads((tmp_path / "target.json").read_text(encoding="utf-8")))


def _r1_probe(*args: str) -> tuple[int, dict[str, object]]:
    """起**独立子进程**跑 R1 探针 `scripts.wps_stage2_r1_probe.py`。

    与 `_probe()` 分开：那个是**崩溃窗口**探针，这个是**接管 / 重放**探针 ——
    P1-1 需要"接管"这一步也发生在独立进程里（见下条用例的说明）。
    """
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.wps_stage2_r1_probe", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, object] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("{"):
            payload = dict(json.loads(line))
    return proc.returncode, payload


def _takeover(tmp_path: Path, *, now: datetime, token: str) -> dict[str, object]:
    """**独立子进程**执行超时接管。父进程**不碰**数据库，只读它打出来的新 token。"""
    code, payload = _r1_probe(
        "takeover",
        "--db",
        str(tmp_path / "wps.sqlite"),
        "--now",
        now.isoformat(),
        "--lease",
        str(LEASE_SECONDS),
        "--token",
        token,
    )
    assert code == 0
    return payload


def _r1_replay(tmp_path: Path, *, now: datetime, claim_token: str) -> tuple[int, dict]:
    """**独立子进程**执行入口 B 重放，读**同一份** SQLite 文件与 JSON 状态文件。"""
    return _r1_probe(
        "replay",
        "--db",
        str(tmp_path / "wps.sqlite"),
        "--state",
        str(tmp_path / "target.json"),
        "--now",
        now.isoformat(),
        "--lease",
        str(LEASE_SECONDS),
        "--claim-token",
        claim_token,
    )


def test_r1_p1_1_takeover_token_replay_cross_process_never_writes(tmp_path: Path) -> None:
    """P1-1 守卫组 ②（**跨进程**）：B 携自己合法取得的接管 token 在**新进程**里重放。

    三步**全部**由独立子进程完成，父进程只读磁盘文件、不做任何写：

    1. 子进程 A：`attempt crash-after-claim`（认领 `tok-A`，提交后崩溃）；
    2. 子进程 B：R1 探针 `takeover`（租约过期后接管，得到 `tok-B`）；
    3. 子进程 C：R1 探针 `replay --claim-token tok-B`。

    为什么连接管也要放进子进程：若接管与重放同进程，进程内还留着
    `ClaimHandle` 对象（`kind` 是调用方自己声明的），"跨进程"这条就不成立。
    """
    code, _ = _attempt(tmp_path, "crash-after-claim", token="tok-A")
    assert code == CRASH_EXIT_CODE
    assert _db_status(tmp_path) == SyncStatus.CLAIMED.value

    expired = T0 + timedelta(seconds=LEASE_SECONDS + 1)
    taken = _takeover(tmp_path, now=expired, token="tok-B")
    assert taken["outcome"] == "applied"
    assert taken["handle_kind"] == "takeover"
    assert taken["claim_token"] == "tok-B"
    # 磁盘文件是真实的跨进程载体（§11.6：`:memory:` / 进程内 dict 不算通过）。
    assert (tmp_path / "wps.sqlite").stat().st_size > 0
    assert (tmp_path / "target.json").stat().st_size > 0

    before_calls = int(_state(tmp_path)["write_calls"])
    before_rows = len(list(_state(tmp_path)["rows"]))
    assert (before_calls, before_rows) == (0, 0)

    code, payload = _r1_replay(tmp_path, now=expired, claim_token="tok-B")
    assert code == 0
    assert payload["status"] != SyncStatus.CONFIRMED_WRITTEN.value
    assert payload["write_calls"] == before_calls
    assert payload["target_rows"] == before_rows
    assert _db_status(tmp_path) not in (
        SyncStatus.SENT.value,
        SyncStatus.CONFIRMED_WRITTEN.value,
    )


def test_r1_p1_1_cross_process_original_holder_control(tmp_path: Path) -> None:
    """跨进程正向对照：原持有者（A）出示自己的凭证 ⇒ **仍**必须能完成。

    与上面那条只差"出示的是谁手里的 token"，用来证明红的是"接管者冒充
    原持有者"，而不是跨进程夹具本身把流程弄坏了。
    """
    code, _ = _attempt(tmp_path, "crash-after-claim", token="tok-A")
    assert code == CRASH_EXIT_CODE
    code, payload = _r1_replay(tmp_path, now=T0, claim_token="tok-A")
    assert code == 0
    assert payload["claim_token_presented"] is True
    assert payload["status"] == SyncStatus.CONFIRMED_WRITTEN.value
    assert payload["write_calls"] == 1
    assert payload["target_rows"] == 1


def test_r1_takeover_probe_uses_disk_files_not_memory() -> None:
    """§11.6：R1 探针必须以**磁盘文件**为载体，`:memory:` 不算通过。"""
    source = (ROOT / "scripts" / "wps_stage2_r1_probe.py").read_text(encoding="utf-8")
    # 只查**代码**：docstring 里引用了规范原文，全文子串匹配会把引述当实现（假红）。
    code_only = source
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            docstring = ast.get_docstring(node, clean=False)
            if docstring:
                code_only = code_only.replace(docstring, "")
    assert ":memory:" not in code_only
    assert 'create_engine(f"sqlite:///{db_path}")' in code_only


def test_c3_26_cross_process_recovery_does_not_write_again(tmp_path: Path) -> None:
    """W4/W5：外部写成功但结果未保存 ⇒ 子进程崩溃 ⇒ 另一个子进程恢复 ⇒ **不重写**。"""
    code, _ = _attempt(tmp_path, "crash-after-write")
    assert code == CRASH_EXIT_CODE
    assert _db_status(tmp_path) == SyncStatus.SENT.value
    before_calls = int(_state(tmp_path)["write_calls"])
    before_rows = len(list(_state(tmp_path)["rows"]))
    assert (before_calls, before_rows) == (1, 1)

    code, payload = _recover(tmp_path, now=T0 + timedelta(seconds=LEASE_SECONDS + 1))
    assert code == 0
    assert payload["status"] == SyncStatus.CONFIRMED_WRITTEN.value
    assert payload["write_calls"] == before_calls
    assert payload["target_rows"] == before_rows


def test_recovery_uses_persistent_files_not_memory(tmp_path: Path) -> None:
    """§11.6：恢复必须基于**磁盘文件**，`:memory:` / 进程内 dict 不算通过。"""
    _attempt(tmp_path, "crash-after-write")
    db_file = tmp_path / "wps.sqlite"
    state_file = tmp_path / "target.json"
    assert db_file.exists() and db_file.stat().st_size > 0
    assert state_file.exists() and state_file.stat().st_size > 0
    probe_source = (ROOT / "scripts" / "wps_stage2_probe.py").read_text(encoding="utf-8")
    # 只查**代码**：文档字符串里引用了"`:memory:` 不算通过"这句规范原文，
    # 全文子串匹配会把引述当成实现（假红）。故先摘掉所有 docstring 再查。
    code_only = probe_source
    for node in ast.walk(ast.parse(probe_source)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            docstring = ast.get_docstring(node, clean=False)
            if docstring:
                code_only = code_only.replace(docstring, "")
    assert ":memory:" not in code_only
    assert 'create_engine(f"sqlite:///{db_path}")' in code_only


def test_w1_crash_before_claim_leaves_no_row(tmp_path: Path) -> None:
    code, _ = _attempt(tmp_path, "crash-before-claim")
    assert code == CRASH_EXIT_CODE
    assert _db_status(tmp_path) is None
    code, payload = _attempt(tmp_path, "normal")
    assert code == 0
    assert payload["status"] == SyncStatus.CONFIRMED_WRITTEN.value
    assert payload["write_calls"] == 1


def test_w2_crash_after_claim_takeover_cannot_send(tmp_path: Path) -> None:
    """W2 第 ② 路（跨进程）：接管者只落 `UNRESOLVED`，外部写调用**仍为 0**。"""
    code, _ = _attempt(tmp_path, "crash-after-claim")
    assert code == CRASH_EXIT_CODE
    assert _db_status(tmp_path) == SyncStatus.CLAIMED.value
    code, payload = _recover(tmp_path, now=T0 + timedelta(seconds=LEASE_SECONDS + 1))
    assert code == 0
    assert payload["status"] == SyncStatus.UNRESOLVED.value
    assert payload["write_calls"] == 0
    assert payload["target_rows"] == 0
    assert _db_status(tmp_path) == SyncStatus.UNRESOLVED.value


def test_w2_crash_after_claim_original_holder_may_finish(tmp_path: Path) -> None:
    """W2 第 ① 路（跨进程）：租约未过期 + **出示**持有凭证 ⇒ 可继续发送（写调用 1）。

    凭证跨进程显式传递（`--token` 认领 / `--claim-token` 恢复）：认领行里没有
    "当前持有者是原持有者还是接管者"这一列（冻结件不得加列），
    拿不出凭证的重入一律不发送（`C3-29`）。
    """
    code, _ = _attempt(tmp_path, "crash-after-claim", token="tok-A")
    assert code == CRASH_EXIT_CODE
    code, payload = _recover(tmp_path, now=T0, claim_token="tok-A")
    assert code == 0
    assert payload["claim_token_presented"] is True
    assert payload["status"] == SyncStatus.CONFIRMED_WRITTEN.value
    assert payload["write_calls"] == 1
    assert payload["target_rows"] == 1


def test_w2_crash_after_claim_without_token_never_sends(tmp_path: Path) -> None:
    """同一窗口、同一起点，**拿不出凭证**的重入 ⇒ 外部写调用**仍为 0**。"""
    code, _ = _attempt(tmp_path, "crash-after-claim", token="tok-A")
    assert code == CRASH_EXIT_CODE
    code, payload = _recover(tmp_path, now=T0)
    assert code == 0
    assert payload["status"] == SyncStatus.CONFLICTED_IN_FLIGHT.value
    assert payload["write_calls"] == 0
    assert payload["target_rows"] == 0
    assert _db_status(tmp_path) == SyncStatus.CLAIMED.value


def test_w3_sent_committed_without_call_is_not_backfilled(tmp_path: Path) -> None:
    """W3（跨进程）：磁盘 `SENT` 但外部调用 0 ⇒ 恢复**不得**补发。"""
    code, _ = _attempt(tmp_path, "crash-before-call")
    assert code == CRASH_EXIT_CODE
    assert _db_status(tmp_path) == SyncStatus.SENT.value
    assert int(_state(tmp_path)["write_calls"]) == 0
    code, payload = _recover(tmp_path, now=T0)
    assert code == 0
    assert payload["status"] == SyncStatus.UNRESOLVED.value
    assert payload["write_calls"] == 0
    assert payload["target_rows"] == 0


def test_recovery_does_not_reselect_current(tmp_path: Path) -> None:
    """`C8-9`：恢复路径**不查询** current（探针里 current 源为空元组）。"""
    _attempt(tmp_path, "crash-after-write")
    code, payload = _recover(tmp_path, now=T0 + timedelta(seconds=LEASE_SECONDS + 1))
    assert code == 0
    assert payload["run_pointer_calls"] == 0


def test_subprocess_receives_explicit_paths(tmp_path: Path) -> None:
    """`G4`：子进程显式拿到 `--db` / `--state`，不依赖父进程 env。"""
    code, payload = _attempt(tmp_path, "normal")
    assert code == 0
    assert payload["operation_key"]
    assert (tmp_path / "wps.sqlite").exists()
    assert (tmp_path / "target.json").exists()
