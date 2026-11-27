"""Settings read from the environment (settings.py): what a setup that predates a service leaves off."""

from assistant.settings import Settings


def test_work_browser_is_off_when_the_setup_does_not_name_it():
    base = {"ASSISTANT_TOKEN": "t" * 32}
    assert Settings.from_env(base).work_cdp_host is None                                  # a level-2 setup: no work browser
    assert Settings.from_env({**base, "WORK_BROWSER_CDP_HOST": "work-browser"}).work_cdp_host == "work-browser"
    assert Settings.from_env({**base, "WORK_BROWSER_CDP_HOST": ""}).work_cdp_host is None


def test_the_browser_doc_says_the_work_browser_is_off_when_the_setup_does_not_name_it():
    """Point 7: docs/browser.md describes the variable as it is now: absent or empty = off; compose.yml names the work browser."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "docs" / "browser.md").read_text(encoding="utf-8")
    assert "WORK_BROWSER_CDP_HOST` (default `work-browser`" not in text
    assert "WORK_BROWSER_CDP_HOST" in text
