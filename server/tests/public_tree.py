"""Files that tools/release/public_snapshot.sh leaves out of the public repository (kelo-chat/kelo), for the tests that read them.

In the private repository every such test runs, and a missing file fails it. Only in an exported public tree, recognised by the
prompts generator that every export removes (tools/prompts), is a test skipped, and only when the exact file it reads is absent."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PRIVATE_ONLY = ROOT / "tools" / "prompts"   # the prompts export and its generator stay private (public_snapshot.sh)


def left_out(path: Path) -> bool:
    """True only in the public tree, for a file the export removed."""
    return not path.exists() and not PRIVATE_ONLY.exists()


def private_file(path: Path) -> Path:
    """path, or the test is skipped when the public export left it out."""
    if left_out(path):
        pytest.skip(f"{path.relative_to(ROOT)} is left out of the public tree (tools/release/public_snapshot.sh)")
    return path
