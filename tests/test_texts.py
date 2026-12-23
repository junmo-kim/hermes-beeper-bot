import gettext
from pathlib import Path

from beeper_bot.i18n import catalog, resolve_language


def test_unknown_language_warns_only_at_startup(caplog):
    config = {"language": "../../unknown"}
    assert resolve_language(config) == "en"
    assert "language_invalid" in caplog.text
    caplog.clear()
    assert resolve_language(config, warn=False) == "en"
    assert not caplog.records


def test_added_catalog_needs_no_registration(tmp_path, monkeypatch):
    from beeper_bot import i18n

    directory = tmp_path / "zz_TEST" / "LC_MESSAGES"
    directory.mkdir(parents=True)
    source = Path(i18n.__file__).with_name("locales") / "ko" / "LC_MESSAGES" / "beeper_bot.mo"
    (directory / source.name).write_bytes(source.read_bytes())
    monkeypatch.setattr(i18n, "_LOCALES", tmp_path)
    lang = resolve_language({"language": " ZZ-test "})
    assert lang == "zz_test"
    assert catalog(lang).gettext("Last 24 hours") == "최근 24시간"
    assert catalog(lang).gettext("Untranslated") == "Untranslated"
    assert catalog().gettext("Last 24 hours") == "Last 24 hours"
    assert gettext.gettext("Last 24 hours") == "Last 24 hours"
