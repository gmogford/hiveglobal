import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "hive_trader"
FORBIDDEN = {"risk", "policy", "execution", "loop", "app", "ledger"}


def _check_imports(directory: Path, label: str) -> None:
    for f in directory.rglob("*.py"):
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                assert not (parts & FORBIDDEN), (
                    f"{label}/{f.name} imports forbidden module: {node.module}"
                )


def test_jev_layering():
    """The jev reflex layer must not import from risk, policy, execution, loop, app, or ledger."""
    _check_imports(ROOT / "jev", label="jev")


def test_feeds_layering():
    """The feeds layer must not import from risk, policy, execution, loop, app, or ledger."""
    _check_imports(ROOT / "feeds", label="feeds")
