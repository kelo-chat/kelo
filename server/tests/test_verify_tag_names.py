"""Static tests for the macOS tag name: the public repository tags its macOS releases `macos-<package version>` (macos-1.0.16 and
the others), so tools/verify/mac-verify.sh must look for that tag, and no script or doc may still name `mac-<version>`.

Nothing here runs a check, needs a Mac, a disk image or the network. The shell script gets `bash -n`.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from public_tree import private_file  # noqa: F401  (this file reads only public files)


REPO = Path(__file__).resolve().parents[2]
MAC_VERIFY = REPO / "tools" / "verify" / "mac-verify.sh"
VERIFY_BUILDS = REPO / "docs" / "verify-builds.md"
VERSIONING = REPO / "docs" / "versioning.md"
APP_CONTAINER = REPO / "apps" / "desktop" / "src" / "main" / "kotlin" / "chat" / "kelo" / "desktop" / "core" / "AppContainer.kt"
# a tag name mac-<version>, mac-$VERSION or mac-1.0.16; not mac-verify.sh, mac-server-bundle, macos-<version>
OLD = re.compile(r"(?<![\w-])mac-(<|\$|\d)")
SCAN_DIRS = ["tools/verify", "tools/build", "tools/release", "docs"]
SCAN_FILES = ["README.md"]


def _read(path: Path) -> str:
    assert path.is_file(), f"missing {path}"
    return path.read_text(errors="ignore")


def _text_files():
    paths = [REPO / name for name in SCAN_FILES]
    for name in SCAN_DIRS:
        paths += [p for p in (REPO / name).rglob("*") if p.is_file()]
    for path in paths:
        data = path.read_bytes()
        if b"\0" in data:  # binary
            continue
        yield path


def test_the_mac_check_builds_the_macos_tag():
    text = _read(MAC_VERIFY)
    assert 'TAG="macos-$VERSION"' in text
    assert not OLD.search(text)
    result = subprocess.run(["bash", "-n", str(MAC_VERIFY)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_no_script_or_doc_names_a_mac_tag():
    hits = []
    for path in _text_files():
        for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            if OLD.search(line):
                hits.append(f"{path.relative_to(REPO)}:{number}: {line.strip()}")
    assert not hits, "\n".join(hits)


def test_the_mac_tag_is_the_one_the_app_and_the_release_use():
    assert "macos-<package version>" in _read(VERSIONING)
    assert '"macos"' in _read(APP_CONTAINER)
    assert _read(VERIFY_BUILDS).count("macos-<version>") >= 3
