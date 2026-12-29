import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "guard_sandbox.py"
CB = "kernel/circuit_breaker.py"


def run(tool, cwd=ROOT, **tool_input):
    return raw(json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}))


def raw(text):
    p = subprocess.run([sys.executable, str(GUARD)], input=text, text=True, capture_output=True)
    assert (p.returncode == 2) == bool(p.stderr)
    return p.returncode


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": str(ROOT / ".env.live")}),
    ("Read", {"file_path": "scripts/../.env.live"}),
    ("Read", {"file_path": ".ENV.LIVE"}),
    ("Edit", {"file_path": ".env.live", "old_string": "a", "new_string": "b"}),
    ("Grep", {"pattern": "KEY", "path": ".env.live"}),
    ("Grep", {"pattern": "KEY", "glob": ".env*"}),
    ("SendUserFile", {"files": ["README.md", ".env.live"]}),
    ("mcp__fs__read", {"uri": "file:///srv/.env.live"}),
    *[("Bash", {"command": c}) for c in (
        "cat .env.live", "source ./.env.live && env", "cat .env*", "cat .env.l?ve", "cat .env.{live,x}",
        "cat .env.l'iv'e", "cat .env.li\\ve", "docker run --env-file=.env.live x", "ls; cp .env.live /tmp/x",
        "python3 -c \"print(open('.env.live').read())\"", "bash -c 'cat .env.live'", "cat .env.$X")],
])
def test_env_live_blocked(tool, args):
    assert run(tool, **args) == 2


@pytest.mark.parametrize("tool,args", [
    ("Write", {"file_path": str(ROOT / CB), "content": ""}),
    ("Edit", {"file_path": "tests/../" + CB, "old_string": "a", "new_string": "b"}),
    ("NotebookEdit", {"notebook_path": CB, "new_source": ""}),
    ("mcp__fs__write", {"path": CB, "text": ""}),
    *[("Bash", {"command": c}) for c in (
        f"sed -i s/0.10/0.99/ {CB}", f"echo x > {CB}", f"echo x >>{CB}", f"cat /tmp/x | tee {CB}",
        f"rm {CB}", f"mv {CB} /tmp", f"cp /tmp/x {CB}", f"git checkout HEAD~1 -- {CB}", f"chmod +w {CB}",
        "sed -i s/0.005/0.05/ risk/risk_wall.py", "rm -r risk", "rm -f runtime/desk/STOP.flag", "cd kernel && sed -i s/a/b/ *.py", "cd kernel; echo x > circuit_breaker.py", "sed -i s/a/b/ kernel/*.py",
        "rm -rf kernel", "rm -rf *", "rm */*.py", "find . -name '*.py' -delete", "git restore .",
        f"python3 -c \"open('{CB}','w')\"", "rm runtime/desk/LOCKED_BY_BREAKER", "cat > kernel/circuit_*.py")],
])
def test_breaker_modification_blocked(tool, args):
    assert run(tool, **args) == 2


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": CB}),
    ("Grep", {"pattern": ".env.live", "path": "scripts"}),
    ("Read", {"file_path": ".env.live.example"}),
    ("Write", {"file_path": "CLAUDE.md", "content": f"Never read .env.live or edit {CB}"}),
    ("Edit", {"file_path": "tests/test_circuit_breaker.py", "old_string": "a", "new_string": "b"}),
    ("Agent", {"prompt": f"review {CB}; never open .env.live"}),
    *[("Bash", {"command": c}) for c in (
        "ls -la", f"cat {CB}", f"sed -n 1,20p {CB}", f"git diff {CB} 2>&1 | head", f"git add {CB}",
        "python -m pytest -q", "cat risk/risk_wall.py", "sed -i s/a/b/ tests/test_risk_wall.py", "pytest tests/test_circuit_breaker.py", "sed -i s/a/b/ tests/test_circuit_breaker.py",
        f"grep -n RED {CB} > /tmp/out", "grep '.*' README.md", "rm -rf runtime/paper", "ruff check .",
        "git checkout main", "find . -name '*.py'", "mv /tmp/a.py .", "cp * /tmp/x", "python x.py */*.md")],
])
def test_ordinary_work_allowed(tool, args):
    assert run(tool, **args) == 0


def test_symlink_cannot_hide_target(tmp_path):
    (tmp_path / "x.py").symlink_to(ROOT / CB)
    (tmp_path / "env").symlink_to(tmp_path / ".env.live")
    assert run("Write", cwd=tmp_path, file_path=str(tmp_path / "x.py"), content="") == 2
    assert run("Read", cwd=tmp_path, file_path="env") == 2


def test_recursive_grep_blocked_only_where_the_file_exists(tmp_path):
    assert run("Bash", cwd=tmp_path, command="grep -rn KEY .") == 0
    (tmp_path / ".env.live").write_text("fixture")
    assert run("Bash", cwd=tmp_path, command="grep -rn KEY .") == 2
    assert run("Bash", cwd=tmp_path, command="cat .*") == 2


@pytest.mark.parametrize("text", ["", "not json", "[]", "{}", '{"tool_name": "Read", "tool_input": null}'])
def test_uninspectable_input_fails_closed(text):
    assert raw(text) == 2


def test_hook_is_registered_for_every_tool():
    cfg = json.loads((ROOT / ".claude" / "settings.json").read_text())
    entry = cfg["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "*" and "guard_sandbox.py" in entry["hooks"][0]["command"]
