"""Reliable, comprehensive i18n locale-parity test (all 12 locales).

The per-language test_<lang>_locale.py files use a brace extractor that desyncs
on apostrophes inside `//` comments, so they have blind spots and only cover 6
locales. This test uses scripts/i18n_parity.py's comment/string-aware parser
(validated against Node's Object.keys(LOCALES[code])) to assert true parity and
no duplicate keys across EVERY locale — the CI backstop for the pre-commit guard.
"""
import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "i18n_parity", ROOT / "scripts" / "i18n_parity.py")
i18n_parity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(i18n_parity)

_SRC = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")


def test_all_locales_cover_english_keys():
    _, gaps, _ = i18n_parity.analyze(_SRC)
    assert gaps == {}, (
        "Locale(s) missing English keys — run `python3 scripts/i18n_parity.py --fix`: "
        f"{ {code: keys[:5] for code, keys in gaps.items()} }"
    )


def test_no_duplicate_locale_keys():
    _, _, dups = i18n_parity.analyze(_SRC)
    assert dups == {}, (
        "Duplicate key(s) found — run `python3 scripts/i18n_parity.py --fix`: "
        f"{ {code: len(keys) for code, keys in dups.items()} }"
    )
