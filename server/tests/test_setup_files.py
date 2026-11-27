"""The server machine's setup files (setup_files.py): what a compose.yml defines, its fingerprints, and the upgrade rules."""

from pathlib import Path

from assistant.setup_files import layout

FIXTURES = Path(__file__).parent / "fixtures" / "compose"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_layout_of_every_shipped_compose():
    old = layout(fixture("kelo-server-0.10.2.yml"))
    assert {"server", "browser", "egress", "workroom", "vpn", "keyring"} <= set(old.services)
    assert "voice" not in old.services and "work-browser" not in old.services
    for profiled in ("updater", "claude-cli", "agy-cli", "cloudflared", "kelo-tunnel", "caddy", "android"):
        assert old.services[profiled] is True, profiled                                  # only runs with a profile
    assert old.services["server"] is False                                                # always on
    new = layout(fixture("kelo-server-0.10.8.yml"))
    assert new.services["voice"] is False and new.services["work-browser"] is False
    assert {"voice-io", "voice-models", "work-browser-data"} <= new.volumes
    assert layout("services: {}\n").services == {} and layout("services: {}\n").volumes == frozenset()


import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile

import pytest

from assistant import setup_files as sf
from assistant.setup_files import SetupFiles, SetupRefused, fingerprint, known_fingerprints, plan

REPO = Path(__file__).resolve().parents[2]
OLD_2 = fixture("kelo-server-0.10.2.yml")
OLD_3 = fixture("kelo-server-0.10.8.yml")
FP = {"0.10.2": "a12b2b135aed17057121e6fda3317966802a27cd290f3d5927af5490b7710279",
      "msi-0.10.2": "9f6bdda18efd10501eb79658c5025591aa919076c30e1ac9c9c267df40c9408c",
      "0.10.8": "c65898a6a8329d9ecf1e968bfa7bd9064f02444bb547f480367d29f5d897b63a"}


def known_list():
    return frozenset(json.loads((REPO / "releases" / "compose-hashes.json").read_text()))


def test_fingerprints_of_every_shipped_compose():
    assert fingerprint(OLD_2) == FP["0.10.2"]
    assert fingerprint(fixture("msi-0.10.2.yml")) == FP["msi-0.10.2"]
    assert fingerprint(OLD_3) == FP["0.10.8"]
    assert fingerprint(OLD_2) == fingerprint(OLD_2.replace("\n", "\r\n"))             # line endings do not count
    assert fingerprint(OLD_2) == fingerprint(OLD_2 + "# a comment the owner added\n")  # comments do not count
    assert fingerprint(OLD_2) != fingerprint(OLD_2 + "x-kelotest: 1\n")


def test_the_known_list_holds_every_shipped_compose_and_this_one():
    labels = json.loads((REPO / "releases" / "compose-hashes.json").read_text())
    assert set(labels) == set(FP.values()) | {"ccb8d7be744f6120f7958f0480f32be6efad31fe2654ebc765e788e7a956c30f",
                                               "dd4683e4dd04e40f35a3a4e12964771a23509edf59a896f4d27b2d35a8474d2f"}
    assert all(isinstance(v, str) and v for v in labels.values())
    assert fingerprint((REPO / "compose.yml").read_text(encoding="utf-8")) in labels   # this checkout's file is on the list
    assert known_fingerprints(REPO / "releases" / "compose-hashes.json") == labels
    assert known_fingerprints(REPO / "no-such-file.json") == {}


def test_plan_level_2_to_3():
    p = plan(OLD_2, OLD_3, known_list())
    assert (p.from_level, p.to_level) == (2, 3)
    assert p.added_services == ("work-browser", "voice")        # in the order the new file lists them
    assert {"voice-io", "voice-models", "work-browser-data"} <= set(p.added_volumes)
    assert p.new_text == OLD_3


def test_plan_refuses_an_unknown_file():
    with pytest.raises(SetupRefused, match="changed by hand"):
        plan(OLD_2 + "x-kelotest: 1\n", OLD_3, known_list())


def test_plan_refuses_a_volume_the_new_file_drops():
    dropped = OLD_3.replace("  voice-models: {}", "")
    dropped = dropped.replace("x-kelo-compose-level: 3", "x-kelo-compose-level: 4")
    assert "voice-models: {}" not in dropped
    with pytest.raises(SetupRefused, match="voice-models"):
        plan(OLD_3, dropped, known_list())


def test_plan_is_none_for_the_same_or_a_lower_level():
    assert plan(OLD_3, OLD_3, known_list()) is None
    assert plan(OLD_3, OLD_2, known_list()) is None


def test_write_is_atomic_and_keeps_the_mode(tmp_path):
    (tmp_path / "compose.yml").write_text(OLD_2)
    os.chmod(tmp_path / "compose.yml", 0o640)
    files = SetupFiles(tmp_path)
    record = files.backup("20261125-120000")
    files.write(OLD_3)
    assert (tmp_path / "compose.yml").read_text() == OLD_3
    assert stat.S_IMODE(os.stat(tmp_path / "compose.yml").st_mode) == 0o640
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".compose.yml.")] == []
    assert files.restore(record) is True
    assert (tmp_path / "compose.yml").read_bytes() == OLD_2.encode()
    assert files.restore(record) is False                                  # already back: nothing to do


def test_image_file_reads_one_file_from_an_image(tmp_path):
    calls = []
    body = OLD_3.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("compose.yml")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"cid123\n", stderr=b"")
        if cmd[:2] == ["docker", "cp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=buf.getvalue(), stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    assert sf.image_file(run, "ghcr.io/kelo-chat/updater@sha256:" + "a" * 64, "/opt/kelo/compose.yml") == body
    assert calls[0][:2] == ["docker", "create"] and calls[1] == ["docker", "cp", "cid123:/opt/kelo/compose.yml", "-"]
    assert calls[-1] == ["docker", "rm", "-f", "cid123"]
    empty = io.BytesIO()
    with tarfile.open(fileobj=empty, mode="w"):
        pass
    buf = empty
    with pytest.raises(SetupRefused, match="could not read the new setup file"):      # no member: refused
        sf.image_file(run, "img", "/opt/kelo/compose.yml")


def test_image_file_has_no_size_cap_it_reads_the_whole_member(tmp_path):
    """Point 5: no invented size cap; the one regular member is read whole (the image holds one compose.yml)."""
    body = b"x" * 2_000_000
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("compose.yml")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))

    def run(cmd, **kw):
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"cid9\n", stderr=b"")
        if cmd[:2] == ["docker", "cp"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=buf.getvalue(), stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    assert sf.image_file(run, "img", "/opt/kelo/compose.yml") == body
    assert not hasattr(sf, "IMAGE_FILE_MAX")


def test_every_version_that_has_evidence_has_its_file_and_fingerprint_in_the_known_list():
    """Point 8: each released version is listed with the file its fingerprint was computed from (released.json); a version without a
    file is listed as unverified and has no fingerprint in the known list."""
    import json as _json
    evidence = _json.loads((FIXTURES / "released.json").read_text(encoding="utf-8"))
    known = sf.known_fingerprints(Path(__file__).resolve().parents[2] / "releases" / "compose-hashes.json")
    assert {"0.10.1", "0.10.2", "0.10.2 windows-msi", "0.10.4 mac-bundle", "0.10.6", "0.10.7", "0.10.8", "0.10.3", "0.10.5"} <= set(evidence)
    seen = set()
    for version, e in evidence.items():
        if "unverified" in e:
            assert "file" not in e and "fingerprint" not in e, version
            continue
        text = (FIXTURES / e["file"]).read_text(encoding="utf-8")
        assert sf.fingerprint(text) == e["fingerprint"], version
        assert e["fingerprint"] in known, version
        seen.add(e["fingerprint"])
    assert seen == set(known)


def test_restore_of_a_missing_backup_raises_a_setup_refusal_not_a_file_error(tmp_path):
    """Point G: the caller answers the owner with one line (SetupRefused), never a traceback."""
    import pytest
    from assistant.setup_files import SetupFiles, SetupRefused
    files = SetupFiles(tmp_path)
    (tmp_path / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    with pytest.raises(SetupRefused, match="backup"):
        files.restore({"file": "compose-gone.yml", "fingerprint": "0" * 64})
