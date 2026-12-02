import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "backend" / "harness"
ALLOWED_API_IMPORTS = {"backend.api.model_tools"}


def imported_modules(node, package):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = resolve_name("." * node.level + (node.module or ""), package)
        if module in {"backend", "backend.api"}:
            return [f"{module}.{alias.name}" for alias in node.names]
        return [module]
    return []


@pytest.mark.parametrize("path", sorted(HARNESS.rglob("*.py")), ids=lambda p: p.relative_to(HARNESS).as_posix())
def test_harness_import_boundary(path):
    package = ".".join(path.parent.relative_to(ROOT).parts)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        for module in imported_modules(node, package):
            if module in ALLOWED_API_IMPORTS:
                continue
            assert not any(module == root or module.startswith(root + ".")
                           for root in ("fastapi", "starlette", "backend.api")), (
                f"{path.relative_to(ROOT)}:{node.lineno} imports {module}")
