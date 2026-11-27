"""tools/release/public_snapshot.sh and the .gitignore it carries into the public repository (kelo-chat/kelo).

The public tags of Android 0.10.1 to 0.10.8 lack apps/android/kelo/app/google-services.json: the .gitignore exception still named the path
from before the apps/ move, so the public `git add -A` left the file out, and tools/build/android-reproducible.sh and
tools/verify/android-verify.sh, which only see tracked files of the public tag, built APKs without push (docs/verify-builds.md).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]
SNAPSHOT = REPO / "tools" / "release" / "public_snapshot.sh"
FIREBASE = "apps/android/kelo/app/google-services.json"
EXCEPTION = "!/apps/android/kelo/app/google-services.json"
OLD_EXCEPTION = "!/android/kelo/app/google-services.json"   # the line before this fix: the path from before the apps/ move

needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="tools/release/public_snapshot.sh is a zsh script (macOS)")


def _git_env() -> dict[str, str]:
    """git without the user's global or system config, so a personal excludes file cannot change the answer."""
    env = dict(os.environ)
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return env


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, env=_git_env(), capture_output=True, text=True, timeout=120)


def _ignored(gitignore: str, probe: Path, paths: list[str]) -> set[str]:
    probe.mkdir()
    assert _git(probe, "init", "-q").returncode == 0
    (probe / ".gitignore").write_text(gitignore)
    ignored = set()
    for path in paths:
        result = _git(probe, "check-ignore", "-q", "--no-index", path)
        assert result.returncode in (0, 1), result.stderr
        if result.returncode == 0:
            ignored.add(path)
    return ignored


def _fixture_repo(root: Path, gitignore: str) -> Path:
    """A tiny repository with the real snapshot script, the given .gitignore and the Firebase file force-added (as in kelo-src)."""
    repo = root / "src"
    (repo / "tools" / "release").mkdir(parents=True)
    shutil.copy2(SNAPSHOT, repo / "tools" / "release" / "public_snapshot.sh")
    (repo / ".gitignore").write_text(gitignore)
    (repo / "docs").mkdir()
    (repo / "docs" / "repo-layout.md").write_text("layout\n")   # the script edits this file
    firebase = repo / FIREBASE
    firebase.parent.mkdir(parents=True)
    firebase.write_text('{"project_info": {"project_id": "example"}}\n')
    for args in (("init", "-q"), ("add", "-A"), ("add", "-f", FIREBASE), ("commit", "-q", "-m", "fixture")):
        result = _git(repo, *args)
        assert result.returncode == 0, result.stderr
    return repo


def _snapshot(repo: Path, out: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["zsh", str(repo / "tools" / "release" / "public_snapshot.sh"), str(out), "HEAD"],
                          cwd=repo, env=_git_env(), capture_output=True, text=True, timeout=120)


def test_gitignore_keeps_the_android_firebase_file_and_ignores_every_other(tmp_path: Path) -> None:
    others = ["google-services.json", "apps/ios/google-services.json", "apps/android/kelo/google-services.json",
              "android/kelo/app/google-services.json", "apps/ios/Kelo/GoogleService-Info.plist"]
    ignored = _ignored((REPO / ".gitignore").read_text(), tmp_path / "probe", [FIREBASE, *others])
    assert FIREBASE not in ignored, f".gitignore ignores {FIREBASE}: the public commit would leave it out"
    assert ignored == set(others)


@needs_zsh
def test_snapshot_with_the_real_gitignore_is_committed_with_the_firebase_file(tmp_path: Path) -> None:
    repo = _fixture_repo(tmp_path, (REPO / ".gitignore").read_text())
    out = tmp_path / "out"
    result = _snapshot(repo, out)
    assert result.returncode == 0, result.stderr
    # the public commit: the tree's own .gitignore, then git add -A
    for args in (("init", "-q"), ("add", "-A")):
        assert _git(out, *args).returncode == 0
    assert FIREBASE in _git(out, "ls-files").stdout.splitlines()


@needs_zsh
def test_snapshot_stops_when_the_gitignore_would_drop_the_firebase_file(tmp_path: Path) -> None:
    lines = [OLD_EXCEPTION if line == EXCEPTION else line for line in (REPO / ".gitignore").read_text().splitlines()]
    assert OLD_EXCEPTION in lines
    repo = _fixture_repo(tmp_path, "\n".join(lines) + "\n")
    result = _snapshot(repo, tmp_path / "out")
    assert result.returncode != 0
    assert "would NOT track" in result.stderr
    assert FIREBASE in result.stderr
