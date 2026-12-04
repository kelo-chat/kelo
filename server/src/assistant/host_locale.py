"""The language and time zone of the computer Kelo is installed on, for the browser's defaults (BROWSER_LANG, BROWSER_TZ in .env).
Written once, at a fresh install only: an install that was already there keeps its .env as it is (it is told which keys to set).
compose.yml's own defaults stay the fallback. The app's language and time zone still set each tab (tools/browser.py _prepare);
these are the browser's own defaults before and besides that."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from .hosting.operating_system import is_macos

HOST_TZ_ENV, HOST_LANG_ENV = "KELO_HOST_TZ", "KELO_HOST_LANG"   # handed in by an installer that runs Python inside a VM or WSL
BROWSER_KEYS = ("BROWSER_LANG", "BROWSER_TZ")
FALLBACK_LANG, FALLBACK_TZ = "en-US", "UTC"

_REJECT_ZONES = frozenset({"", "localtime", "posixrules", "Factory"})
_REJECT_LANGS = frozenset({"", "C", "POSIX"})
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_ENV_KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
_PLIST_ITEM_RE = re.compile(r'"([^"]+)"')


@cache
def _zone_names() -> dict[str, str]:
    """Every zone name the system has, keyed by its case-folded form: macOS file systems ignore case, so the
    spelling the file system returns is the canonical IANA name."""
    return {name.casefold(): name for name in available_timezones()}


def normalize_zone(name: str) -> str:
    """Return the canonical IANA zone name (e.g. 'Asia/Seoul') or ''."""
    s = (name or "").strip().lstrip(":")
    for prefix in ("posix/", "right/"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    canonical = _zone_names().get(s.casefold(), "")
    if not canonical or canonical in _REJECT_ZONES:
        return ""
    try:
        ZoneInfo(canonical)
    except (ZoneInfoNotFoundError, ValueError, OSError, KeyError):
        return ""
    return canonical


def normalize_language(raw: str) -> str:
    """Return a normalized BCP-47 language tag (e.g. 'de-DE', 'zh-Hant-TW') or ''."""
    s = (raw or "").strip()
    for sep in (".", "@"):
        if sep in s:
            s = s.split(sep, 1)[0]
    s = s.strip().replace("_", "-")
    if s.upper() in _REJECT_LANGS or not _LANG_RE.match(s):
        return ""
    parts = s.split("-")
    out = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            out.append(part.title())
        elif len(part) == 2 and part.isalpha():
            out.append(part.upper())
        else:
            out.append(part.lower())
    return "-".join(out)


def _read_defaults_key(key: str) -> str:
    try:
        res = subprocess.run(["defaults", "read", "-g", key], capture_output=True, text=True)
        return res.stdout if res.returncode == 0 else ""
    except Exception:
        return ""


def _localtime_link() -> str:
    return os.readlink("/etc/localtime")


def host_zone(
    environ: Mapping[str, str] | None = None,
    *,
    timezone_file: Path | None = None,
    localtime: Callable[[], str] | None = None,
) -> str:
    """Detect the host's IANA time zone name, or '' if unknown.
    environ=None reads this process (and, unless a reader is passed, /etc/timezone and the /etc/localtime link). A call that passes
    its own environ reads only what it passes in: the environ is the whole host for that call."""
    real = environ is None
    env = os.environ if real else environ
    if real:
        timezone_file = timezone_file or Path("/etc/timezone")
        localtime = localtime or _localtime_link
    for candidate in (env.get(HOST_TZ_ENV, ""), env.get("TZ", "")):
        zone = normalize_zone(candidate)
        if zone:
            return zone
    if timezone_file is not None:
        try:
            zone = normalize_zone(timezone_file.read_text(encoding="utf-8"))
            if zone:
                return zone
        except Exception:
            pass
    if localtime is not None:
        try:
            target = localtime() or ""
            if "zoneinfo/" in target:
                zone = normalize_zone(target.rsplit("zoneinfo/", 1)[-1])
                if zone:
                    return zone
        except Exception:
            pass
    return ""


def _mac_language(real: bool, languages: Callable[[], str] | None, locale: Callable[[], str] | None) -> str:
    """The first preferred language (AppleLanguages), then the account locale (AppleLocale)."""
    if real:
        languages = languages or (lambda: _read_defaults_key("AppleLanguages"))
        locale = locale or (lambda: _read_defaults_key("AppleLocale"))
    for reader, first_item in ((languages, True), (locale, False)):
        if reader is None:
            continue
        try:
            text = reader() or ""
        except Exception:
            continue
        if first_item:
            item = _PLIST_ITEM_RE.search(text)
            text = item.group(1) if item else ""
        lang = normalize_language(text)
        if lang:
            return lang
    return ""


def host_language(
    environ: Mapping[str, str] | None = None,
    *,
    mac_languages: Callable[[], str] | None = None,
    mac_locale: Callable[[], str] | None = None,
) -> str:
    """Detect the host's preferred language tag, or '' if unknown. The same rule as host_zone for environ and the readers."""
    real = environ is None
    env = os.environ if real else environ
    lang = normalize_language(env.get(HOST_LANG_ENV, ""))
    if lang:
        return lang
    if is_macos():
        lang = _mac_language(real, mac_languages, mac_locale)
        if lang:
            return lang
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        lang = normalize_language(env.get(var, ""))
        if lang:
            return lang
    return ""


def _existing_keys(env_file: Path) -> set[str]:
    if not env_file.is_file():
        return set()
    keys: set[str] = set()
    for line in env_file.read_text(encoding="utf-8").splitlines():
        m = _ENV_KEY_RE.match(line)
        if m:
            keys.add(m.group(1))
    return keys


@dataclass(frozen=True)
class LocaleOutcome:
    written: dict[str, str] = field(default_factory=dict)   # fresh install: the values written
    unset: tuple[str, ...] = ()                              # existing install: keys it lacks; told, not written


def apply_locale_defaults(
    env_file: Path,
    *,
    fresh: bool,
    environ: Mapping[str, str] | None = None,
    mac_languages: Callable[[], str] | None = None,
    timezone_file: Path | None = None,
    localtime: Callable[[], str] | None = None,
) -> LocaleOutcome:
    """Fresh install (fresh=True: .env did not exist before this setup run): write the missing BROWSER_LANG / BROWSER_TZ from this
    computer, or en-US / UTC when it gives none. Existing install (fresh=False): write nothing; report the missing keys so the
    caller can tell the owner how to set them. A key that is already in .env is never touched either way.
    Callers decide `fresh` before they write anything to env_file."""
    missing = [k for k in BROWSER_KEYS if k not in _existing_keys(env_file)]
    if not missing:
        return LocaleOutcome()
    if not fresh:
        return LocaleOutcome(unset=tuple(missing))
    found: dict[str, str] = {}
    if "BROWSER_LANG" in missing:
        found["BROWSER_LANG"] = host_language(environ, mac_languages=mac_languages) or FALLBACK_LANG
    if "BROWSER_TZ" in missing:
        found["BROWSER_TZ"] = host_zone(environ, timezone_file=timezone_file, localtime=localtime) or FALLBACK_TZ
    from .cli import write_env
    write_env(env_file, found)
    return LocaleOutcome(written=found)
