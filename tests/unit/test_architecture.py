"""Import boundary regression checks, including empty domain in M1."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_domain_has_no_framework_io_or_upward_imports():
    forbidden = {
        "fastapi",
        "sqlalchemy",
        "requests",
        "httpx",
        "socket",
        "os",
        "pathlib",
        "config",
        "src.api",
        "src.application",
        "src.infrastructure",
        "src.adapters",
    }
    for file in (ROOT / "src/domain").rglob("*.py"):
        tree = ast.parse(file.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
                assert node.level == 0, f"Use explicit imports in domain: {file}"
            for name in names:
                assert not any(name == item or name.startswith(item + ".") for item in forbidden)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"open", "eval", "exec", "__import__"}


def test_no_wps_network_endpoints_outside_adapter():
    for file in (ROOT / "src").rglob("*.py"):
        if ROOT / "src/adapters/wps" in file.parents:
            continue
        content = file.read_text()
        assert "openapi.wps.cn" not in content
        assert "developer.kdocs.cn" not in content
