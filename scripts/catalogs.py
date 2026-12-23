"""Validate and compile all translations for a source checkout or release."""

import gettext
import io
from pathlib import Path
from string import Formatter

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po

LOCALES = Path(__file__).resolve().parents[1] / "beeper_bot" / "locales"


def fields(text):
    result = set()
    for _, name, spec, conversion in Formatter().parse(text):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise ValueError(f"Expected a plain named placeholder in {text!r}")
        result.add(name)
    return result


def compile_catalog(path, template):
    lang = path.parent.parent.name
    with path.open("rb") as stream:
        catalog = read_po(stream, locale=lang, abort_invalid=True)
    if catalog.fuzzy:
        raise ValueError(f"{path}: fuzzy catalog header")
    for message in template:
        if not message.id:
            continue
        key = message.id[0] if message.pluralizable else message.id
        translated = catalog.get(key)
        if not translated or translated.fuzzy or translated.id != message.id:
            raise ValueError(f"{path}: missing or outdated {key!r}")
        forms = translated.string if message.pluralizable else [translated.string]
        for form in forms:
            if not form.strip() or fields(form) != fields(key):
                raise ValueError(f"{path}: empty translation or mismatched placeholders for {key!r}")
    data = io.BytesIO()
    write_mo(data, catalog)
    data.seek(0)
    gettext.GNUTranslations(data)
    path.with_suffix(".mo").write_bytes(data.getvalue())


if __name__ == "__main__":
    with (LOCALES / "beeper_bot.pot").open("rb") as stream:
        template = read_po(stream, abort_invalid=True)
    for path in sorted(LOCALES.glob("*/LC_MESSAGES/beeper_bot.po")):
        compile_catalog(path, template)
        print(f"{path.parent.parent.name}: {len(template)} messages")
