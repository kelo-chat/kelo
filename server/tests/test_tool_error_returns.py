"""A tool that answers a failure as text marks it (ToolError / OursError, tool_error.py): the loop decides is_error by the flag only
(p-loop-call-key). This scans the server's source for a `return "Error..."` / `return Ours("error...")` that is not marked; a line that
is not a tool's answer goes in ALLOWED, keyed by file and the first 40 characters of the stripped line, with its reason."""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "assistant"
RAW = re.compile(r"""return\s+(Ours\()?f?["'](E|e)rror|return\s+(Ours\()?f?["'](N|n)ot run""")
ALLOWED: dict[tuple[str, str], str] = {
    ("reply_text.py", 'return "error"'): "a stored turn's state word, not a tool's answer",
}


def test_every_error_text_a_tool_returns_is_marked():
    loose = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if "vendor" in rel.split("/") or rel in ("tool_error.py", "agent/loop.py"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            text = line.strip()
            if RAW.search(text) and (rel, text[:40]) not in ALLOWED:
                loose.append(f"{rel}:{n}: {text[:90]}")
    assert not loose, "unmarked error texts (wrap in ToolError / OursError, or allow with a reason):\n" + "\n".join(loose)


def test_every_module_that_uses_the_markers_imports_them():
    import ast
    missing = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "OursError" not in text and "ToolError" not in text:
            continue
        tree = ast.parse(text)
        known = {a.asname or a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        known |= {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
        for name in ("OursError", "ToolError"):
            if name not in known and any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(tree)):
                missing.append(f"{path.relative_to(SRC).as_posix()}: {name}")
    assert not missing, missing
