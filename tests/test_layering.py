import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "hive_trader"
FORBIDDEN = {"risk", "policy", "execution", "loop", "app", "ledger"}
_MAINNET_DOMAIN = "api.hyperliquid.xyz"  # testnet domain is api.hyperliquid-testnet.xyz (different)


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


def test_execution_has_no_mainnet_urls():
    """execution/ must never reference the mainnet api.hyperliquid.xyz domain.

    Market data may use mainnet (feeds/); execution is testnet-only.
    api.hyperliquid-testnet.xyz is a different domain and does not trigger this check.
    """
    execution_dir = ROOT / "execution"
    for f in execution_dir.rglob("*.py"):
        for lineno, line in enumerate(f.read_text().splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert _MAINNET_DOMAIN not in stripped, (
                f"{f.name}:{lineno}: mainnet URL '{_MAINNET_DOMAIN}' found in execution layer: {stripped}"
            )
