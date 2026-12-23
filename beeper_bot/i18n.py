"""Per-profile gettext catalogs. Never install translations into Hermes builtins."""

import gettext
import logging
import struct
from functools import lru_cache
from pathlib import Path

DEFAULT_LANGUAGE = "en"
_LOCALES = Path(__file__).with_name("locales")
_ENGLISH = gettext.NullTranslations()
log = logging.getLogger(__name__)


def _normalize(value):
    return str(value or DEFAULT_LANGUAGE).strip().lower().replace("-", "_")


@lru_cache(maxsize=32)
def _load(language):
    if language == DEFAULT_LANGUAGE:
        return _ENGLISH
    for path in _LOCALES.glob("*/LC_MESSAGES/beeper_bot.mo"):
        if _normalize(path.parent.parent.name) == language:
            with path.open("rb") as fp:
                return gettext.GNUTranslations(fp)
    return None


def resolve_language(extra, *, warn=True):
    language = _normalize((extra or {}).get("language"))
    try:
        if _load(language) is not None:
            return language
    except (OSError, ValueError, LookupError, struct.error, EOFError):
        pass
    if warn:
        log.warning("beeper_bot: code=language_invalid value=%s", language)
    return DEFAULT_LANGUAGE


def catalog(lang=DEFAULT_LANGUAGE):
    return _load(_normalize(lang)) or _ENGLISH
