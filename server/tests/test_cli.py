import stat

import pytest

from assistant.cli import choose_browser, ensure_token, setup, write_env


def answers(*values):
    it = iter(values)
    return lambda prompt: next(it)


def test_default_is_chromium():
    assert choose_browser(answers(""), lambda _: None) == "chromium"
    assert choose_browser(answers("1"), lambda _: None) == "chromium"


def test_chrome_requires_explicit_confirmation():
    shown = []
    assert choose_browser(answers("2", "y"), shown.append) == "chrome"
    assert any("proprietary" in s for s in shown)
    assert choose_browser(answers("2", ""), lambda _: None) == "chromium"      # Enter = decline
    assert choose_browser(answers("2", "no"), lambda _: None) == "chromium"


def test_invalid_input_reprompts():
    shown = []
    assert choose_browser(answers("x", "9", "1"), shown.append) == "chromium"
    assert shown.count("Please enter 1 or 2.") == 2


def test_write_env_preserves_other_lines(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# my settings\nOPENROUTER_API_KEY=abc\nBROWSER=chrome\n")
    write_env(f, {"BROWSER": "chromium", "NEW": "1"})
    assert f.read_text() == "# my settings\nOPENROUTER_API_KEY=abc\nBROWSER=chromium\nNEW=1\n"


def test_setup_noninteractive_defaults_and_flag(tmp_path):
    f = tmp_path / ".env"
    assert setup(f, interactive=False, out=lambda _: None) == "chromium"
    assert "BROWSER=chromium" in f.read_text()
    assert setup(f, "chrome", out=lambda _: None) == "chrome"
    assert f.read_text().count("BROWSER=") == 1


def test_setup_creates_private_env_with_a_strong_token_once(tmp_path):
    f = tmp_path / ".env"
    setup(f, "chromium", out=lambda _: None)
    text = f.read_text()
    token = next(l.split("=", 1)[1] for l in text.splitlines() if l.startswith("ASSISTANT_TOKEN="))
    assert len(token) >= 32 and stat.S_IMODE(f.stat().st_mode) == 0o600
    setup(f, "chromium", out=lambda _: None)          # rerun must not rotate the token
    assert f.read_text().count("ASSISTANT_TOKEN=") == 1 and token in f.read_text()
    assert ensure_token(f) is False


def test_setup_creates_secret_key_once_and_never_rotates(tmp_path):
    from assistant.cli import ensure_secret_key
    f = tmp_path / ".env"
    setup(f, "chromium", out=lambda _: None)
    first = [l for l in f.read_text().splitlines() if l.startswith("ASSISTANT_SECRET_KEY=")]
    assert len(first) == 1 and len(first[0].split("=", 1)[1]) == 44
    assert ensure_secret_key(f) is False
    setup(f, "chromium", out=lambda _: None)
    assert [l for l in f.read_text().splitlines() if l.startswith("ASSISTANT_SECRET_KEY=")] == first



def _docker(cmd, **kw):
    import subprocess
    return subprocess.CompletedProcess(cmd, 0, stdout="4 8589934592" if cmd[:2] == ["docker", "info"] else "", stderr="")


def _answers(*a):
    it = iter(a)
    return lambda prompt: next(it)


def test_setup_first_run_prompts_for_browser_and_resources(tmp_path):
    from assistant.cli import read_env
    f = tmp_path / ".env"
    logs = []
    setup(f, ask=_answers("", ""), out=logs.append, run=_docker)  # browser default; size: recommended
    assert read_env(f, "BROWSER") == "chromium"
    assert len(read_env(f, "CLI_RUNNER_TOKEN")) >= 16
    assert not any("subscription" in l.lower() for l in logs)


def test_setup_creates_runner_token_once_and_never_rotates(tmp_path):
    from assistant.cli import read_env
    f = tmp_path / ".env"
    setup(f, "chromium", out=lambda _: None)
    token = read_env(f, "CLI_RUNNER_TOKEN")
    assert len(token) >= 16
    setup(f, "chromium", out=lambda _: None)
    assert read_env(f, "CLI_RUNNER_TOKEN") == token


def test_setup_existing_install_without_the_keys_is_not_changed_and_is_told(tmp_path, monkeypatch):
    from assistant.cli import read_env
    monkeypatch.setenv("KELO_HOST_LANG", "de-DE")
    monkeypatch.setenv("KELO_HOST_TZ", "Europe/Berlin")
    f = tmp_path / ".env"
    f.write_text("ASSISTANT_TOKEN=" + "a" * 32 + "\n")
    logs: list[str] = []
    setup(f, "chromium", interactive=False, out=logs.append)
    assert read_env(f, "BROWSER_LANG") == "" and read_env(f, "BROWSER_TZ") == ""
    told = [l for l in logs if "BROWSER_LANG" in l and "BROWSER_TZ" in l]
    assert len(told) == 1 and str(f) in told[0], logs
    assert not any("de-DE" in l or "Berlin" in l for l in logs), logs


def test_setup_existing_install_with_the_keys_is_untouched(tmp_path, monkeypatch):
    from assistant.cli import read_env
    monkeypatch.setenv("KELO_HOST_LANG", "de-DE")
    monkeypatch.setenv("KELO_HOST_TZ", "Europe/Berlin")
    f = tmp_path / ".env"
    f.write_text("ASSISTANT_TOKEN=" + "a" * 32 + "\nBROWSER_LANG=ja-JP\nBROWSER_TZ=Asia/Tokyo\n")
    logs: list[str] = []
    setup(f, "chromium", interactive=False, out=logs.append)
    assert read_env(f, "BROWSER_LANG") == "ja-JP" and read_env(f, "BROWSER_TZ") == "Asia/Tokyo"
    assert not any("BROWSER_LANG" in l or "BROWSER_TZ" in l for l in logs), logs


def test_setup_writes_host_locale_defaults_and_reports_them(tmp_path, monkeypatch):
    from assistant.cli import read_env
    monkeypatch.setenv("KELO_HOST_LANG", "de-DE")
    monkeypatch.setenv("KELO_HOST_TZ", "Europe/Berlin")
    f = tmp_path / ".env"
    logs: list[str] = []
    setup(f, "chromium", interactive=False, out=logs.append)
    assert read_env(f, "BROWSER_LANG") == "de-DE"
    assert read_env(f, "BROWSER_TZ") == "Europe/Berlin"
    assert any("BROWSER_LANG=de-DE" in l and "BROWSER_TZ=Europe/Berlin" in l for l in logs), logs
    # Rerun with different host values must not overwrite existing .env lines
    monkeypatch.setenv("KELO_HOST_LANG", "fr-FR")
    monkeypatch.setenv("KELO_HOST_TZ", "Europe/Paris")
    setup(f, "chromium", interactive=False, out=lambda _: None)
    assert read_env(f, "BROWSER_LANG") == "de-DE"
    assert read_env(f, "BROWSER_TZ") == "Europe/Berlin"
