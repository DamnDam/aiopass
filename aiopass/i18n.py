"""UI translations: locale negotiation and gettext catalogs.

Catalogs live in aiopass/locales/<code>/LC_MESSAGES/messages.mo (compiled
with pybabel, see README). English is the source language — its msgids are
the strings in the code — and needs no catalog. AIOPASS_UI_LANG picks the
UI language: a locale code, or "auto" (the default) to follow each
browser's Accept-Language header.
"""

from __future__ import annotations

import re
from gettext import NullTranslations, translation
from pathlib import Path

LOCALES_DIR = Path(__file__).parent / "locales"
DEFAULT = "en"

_LOCALE_RE = re.compile(r"^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$")


def N_(message: str) -> str:
    """Extraction-only marker for strings passed to Pages.error as
    keyword arguments — babel extracts the call, translation happens at
    render time. Identity, like every gettext tooling's N_."""
    return message


def available_locales(directory: Path = LOCALES_DIR) -> list[str]:
    """Locale codes with a compiled catalog; "en" is always offered."""
    found = sorted(
        p.parent.parent.name for p in directory.glob("*/LC_MESSAGES/messages.mo")
    )
    return ["en"] + [code for code in found if code != "en"]


def parse_accept_language(header: str) -> list[str]:
    """Accept-Language tags, best first: "fr-CA,fr;q=0.9,en;q=0.8" →
    ["fr-ca", "fr", "en"]; q=0 entries are dropped."""
    out: list[str] = []
    for part in header.split(","):
        tag, _, q = part.partition(";")
        tag = tag.strip().lower()
        if not tag:
            continue
        try:
            quality = float(q.removeprefix("q=").strip() or "1")
        except ValueError:
            quality = 1.0
        if quality > 0:
            out.append(tag)
    return out


def negotiate(accept_language: str, available: list[str]) -> str:
    """The first requested base language that is available, else English."""
    offered = set(available)
    for tag in parse_accept_language(accept_language):
        base = tag.partition("-")[0]
        if tag in offered:
            return tag
        if base in offered:
            return base
    return DEFAULT


class I18n:
    """Locale picking and gettext bindings, cached per locale."""

    def __init__(self, directory: Path = LOCALES_DIR):
        self._dir = directory
        self.available = available_locales(directory)
        self._cache: dict[str, NullTranslations] = {}

    def pick(self, accept_language: str, configured: str = "auto") -> str:
        """The locale for a request: the configured one, else the browser's."""
        if configured and configured != "auto":
            if not _LOCALE_RE.fullmatch(configured):
                raise ValueError(f"AIOPASS_UI_LANG: not a locale: {configured!r}")
            return configured if configured in self.available else DEFAULT
        return negotiate(accept_language, self.available)

    def _catalog(self, locale: str) -> NullTranslations:
        if locale not in self._cache:
            self._cache[locale] = translation(
                "messages", self._dir, [locale], fallback=True
            )
        return self._cache[locale]

    def gettext(self, locale: str):
        return self._catalog(locale).gettext

    def ngettext(self, locale: str):
        return self._catalog(locale).ngettext
