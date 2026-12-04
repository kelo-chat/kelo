"""Tests for host_locale: detecting the host's language and time zone for browser defaults at install."""

from __future__ import annotations

from pathlib import Path

from assistant import host_locale
from assistant.tools.browser_locale import tab_locale

REPO = Path(__file__).resolve().parents[2]


def test_host_zone_prefers_kelo_host_tz_then_tz_then_files(tmp_path):
    tz_file = tmp_path / "timezone"
    tz_file.write_text("Asia/Tokyo\n", encoding="utf-8")

    # KELO_HOST_TZ wins over TZ and files
    assert host_locale.host_zone(
        {"KELO_HOST_TZ": "Europe/Berlin", "TZ": "America/New_York"},
        timezone_file=tz_file,
        localtime=lambda: "/usr/share/zoneinfo/Asia/Seoul",
    ) == "Europe/Berlin"

    # TZ with leading colon is accepted
    assert host_locale.host_zone(
        {"TZ": ":America/New_York"},
        timezone_file=tz_file,
        localtime=lambda: "/usr/share/zoneinfo/Asia/Seoul",
    ) == "America/New_York"

    # POSIX-style TZ="UTC+9" falls through to /etc/timezone
    assert host_locale.host_zone(
        {"TZ": "UTC+9"},
        timezone_file=tz_file,
        localtime=lambda: "/usr/share/zoneinfo/Asia/Seoul",
    ) == "Asia/Tokyo"

    # Missing /etc/timezone falls through to /etc/localtime symlink (Linux posix/ prefix)
    missing = tmp_path / "missing"
    assert host_locale.host_zone(
        {},
        timezone_file=missing,
        localtime=lambda: "/usr/share/zoneinfo/posix/Europe/Paris",
    ) == "Europe/Paris"

    # macOS /var/db/timezone/zoneinfo/ symlink
    assert host_locale.host_zone(
        {},
        timezone_file=missing,
        localtime=lambda: "/var/db/timezone/zoneinfo/Asia/Seoul",
    ) == "Asia/Seoul"


def test_host_zone_rejects_invalid_and_handles_reader_errors(tmp_path):
    assert host_locale.normalize_zone("Foo/Bar") == ""
    assert host_locale.normalize_zone("localtime") == ""
    assert host_locale.normalize_zone("posixrules") == ""
    assert host_locale.normalize_zone("Factory") == ""
    assert host_locale.normalize_zone("") == ""

    def boom():
        raise OSError("unreadable")

    assert host_locale.host_zone(
        {"TZ": "Foo/Bar"},
        timezone_file=tmp_path / "missing",
        localtime=boom,
    ) == ""


def test_host_language_normalization_and_precedence(monkeypatch):
    monkeypatch.setattr(host_locale, "is_macos", lambda: False)
    assert host_locale.host_language({"LANG": "de_DE.UTF-8"}) == "de-DE"
    assert host_locale.host_language({"LC_ALL": "fr_FR.UTF-8", "LANG": "de_DE.UTF-8"}) == "fr-FR"
    assert host_locale.host_language({"LANG": "C.UTF-8"}) == ""
    assert host_locale.host_language({"LANG": "POSIX"}) == ""
    assert host_locale.host_language({"LANG": "en_US@rg=krzzzz"}) == "en-US"
    assert host_locale.normalize_language("zh-hant-tw") == "zh-Hant-TW"
    assert host_locale.host_language({"KELO_HOST_LANG": "pt-BR", "LC_ALL": "fr_FR.UTF-8"}) == "pt-BR"

    # macOS reads AppleLanguages before POSIX env
    monkeypatch.setattr(host_locale, "is_macos", lambda: True)
    mac_plist = '(\n    "ja-JP",\n    "en-US"\n)\n'
    assert host_locale.host_language(
        {"LANG": "de_DE.UTF-8"},
        mac_languages=lambda: mac_plist,
    ) == "ja-JP"


def test_locale_defaults_and_apply_to_env_file(tmp_path, monkeypatch):
    monkeypatch.setattr(host_locale, "is_macos", lambda: False)
    env_file = tmp_path / ".env"
    env_file.write_text("ASSISTANT_TOKEN=x\n", encoding="utf-8")

    missing = tmp_path / "missing"
    written = host_locale.apply_locale_defaults(
        env_file, fresh=True,
        environ={"LANG": "de_DE.UTF-8", "TZ": "Europe/Berlin"},
        timezone_file=missing,
        localtime=lambda: "",
    ).written
    assert written == {"BROWSER_LANG": "de-DE", "BROWSER_TZ": "Europe/Berlin"}
    text = env_file.read_text(encoding="utf-8")
    assert "ASSISTANT_TOKEN=x\n" in text
    assert "BROWSER_LANG=de-DE\n" in text
    assert "BROWSER_TZ=Europe/Berlin\n" in text

    # Second run with different host values leaves existing lines untouched
    written2 = host_locale.apply_locale_defaults(
        env_file, fresh=False,
        environ={"LANG": "fr_FR.UTF-8", "TZ": "Europe/Paris"},
        timezone_file=missing,
        localtime=lambda: "",
    )
    assert written2.written == {} and written2.unset == ()
    assert env_file.read_text(encoding="utf-8") == text

    # Existing empty BROWSER_LANG= line is preserved; only BROWSER_TZ is written
    env2 = tmp_path / ".env2"
    env2.write_text("BROWSER_LANG=\n", encoding="utf-8")
    written3 = host_locale.apply_locale_defaults(
        env2, fresh=False,
        environ={"LANG": "de_DE.UTF-8", "TZ": "Europe/Berlin"},
        timezone_file=missing,
        localtime=lambda: "",
    )
    assert written3.written == {} and written3.unset == ("BROWSER_TZ",)
    assert env2.read_text(encoding="utf-8") == "BROWSER_LANG=\n"

    # When host gives nothing usable, falls back to en-US and UTC (Kelo Bot decision)
    env3 = tmp_path / ".env3"
    env3.write_text("ASSISTANT_TOKEN=y\n", encoding="utf-8")
    written4 = host_locale.apply_locale_defaults(
        env3, fresh=True,
        environ={"LANG": "C.UTF-8"},
        timezone_file=missing,
        localtime=lambda: "",
    ).written
    assert written4 == {"BROWSER_LANG": "en-US", "BROWSER_TZ": "UTC"}
    assert "BROWSER_LANG=en-US\n" in env3.read_text(encoding="utf-8")
    assert "BROWSER_TZ=UTC\n" in env3.read_text(encoding="utf-8")


def test_fresh_install_gets_the_host_values_and_existing_keys_stay(tmp_path, monkeypatch):
    monkeypatch.setattr(host_locale, "is_macos", lambda: False)
    env_file = tmp_path / ".env"
    env_file.write_text("BROWSER_LANG=ko-KR\n", encoding="utf-8")
    out = host_locale.apply_locale_defaults(
        env_file, fresh=True, environ={"LANG": "de_DE.UTF-8", "TZ": "Europe/Berlin"},
        timezone_file=tmp_path / "missing", localtime=lambda: "",
    )
    assert out.written == {"BROWSER_TZ": "Europe/Berlin"} and out.unset == ()
    assert env_file.read_text(encoding="utf-8") == "BROWSER_LANG=ko-KR\nBROWSER_TZ=Europe/Berlin\n"


def test_existing_install_without_the_keys_is_not_changed_and_is_told(tmp_path, monkeypatch):
    monkeypatch.setattr(host_locale, "is_macos", lambda: False)
    env_file = tmp_path / ".env"
    before = "ASSISTANT_TOKEN=x\nOPENROUTER_API_KEY=y\n"
    env_file.write_text(before, encoding="utf-8")
    out = host_locale.apply_locale_defaults(
        env_file, fresh=False, environ={"LANG": "de_DE.UTF-8", "TZ": "Europe/Berlin"},
        timezone_file=tmp_path / "missing", localtime=lambda: "",
    )
    assert out.written == {}
    assert out.unset == ("BROWSER_LANG", "BROWSER_TZ")
    assert env_file.read_text(encoding="utf-8") == before


def test_existing_install_with_the_keys_is_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(host_locale, "is_macos", lambda: False)
    env_file = tmp_path / ".env"
    before = "BROWSER_LANG=ja-JP\nBROWSER_TZ=Asia/Tokyo\n"
    env_file.write_text(before, encoding="utf-8")
    out = host_locale.apply_locale_defaults(
        env_file, fresh=False, environ={"LANG": "de_DE.UTF-8", "TZ": "Europe/Berlin"},
        timezone_file=tmp_path / "missing", localtime=lambda: "",
    )
    assert out.written == {} and out.unset == ()
    assert env_file.read_text(encoding="utf-8") == before


def test_an_injected_environ_is_the_whole_source_on_a_mac(tmp_path, monkeypatch):
    # On a Mac the real defaults must not leak into a call that passes its own environment
    monkeypatch.setattr(host_locale, "is_macos", lambda: True)

    def no_real_read(key):
        raise AssertionError(f"read the real defaults key {key}")

    monkeypatch.setattr(host_locale, "_read_defaults_key", no_real_read)
    assert host_locale.host_language({"LANG": "de_DE.UTF-8"}) == "de-DE"
    assert host_locale.host_zone({"TZ": "Europe/Berlin"}) == "Europe/Berlin"
    assert host_locale.host_zone({}) == ""
    assert host_locale.host_language({}) == ""


def test_zone_names_are_written_in_their_canonical_form():
    # macOS file systems are case-insensitive: the name as typed must not reach .env
    assert host_locale.normalize_zone("asia/seoul") == "Asia/Seoul"
    assert host_locale.normalize_zone("EUROPE/BERLIN") == "Europe/Berlin"
    assert host_locale.normalize_zone("utc") == "UTC"
    assert host_locale.normalize_zone("localtime") == ""


def test_compose_fallback_and_per_tab_locale_unchanged():
    compose = (REPO / "compose.yml").read_text(encoding="utf-8")
    assert compose.count("${BROWSER_LANG:-ko-KR}") == 3
    assert compose.count("${BROWSER_TZ:-Asia/Seoul}") == 2
    assert tab_locale("ja", "de-DE") == "ja-JP"
    assert tab_locale("", "de-DE") == "de-DE"
