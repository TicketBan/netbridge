"""Interface languages.

English text is the key: tr("Access denied") returns the translation for the current
language, or the English text itself when there is none. Translations live in
locales/<code>.json; adding a language means adding a file there and a line to LANGS.
"""
import json
import locale
import os
import sys

LANGS = {"en": "English", "uk": "Українська", "ru": "Русский", "de": "Deutsch", "es": "Español",
         "fr": "Français", "pl": "Polski", "zh": "简体中文"}
DEFAULT = "en"
LOCALES = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "locales")

_state = {"lang": DEFAULT, "strings": {}}


def system_language():
    """Language code of the operating system's interface; English when it is not supported."""
    names = [os.environ.get("NETBRIDGE_LANG", "")]
    if os.name == "nt":
        try:
            import ctypes
            names.append(locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), ""))
        except Exception:
            pass
    else:
        posix = next((os.environ[k] for k in ("LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(k)), "")
        if posix.split(".")[0] not in ("C", "POSIX"):  # LANGUAGE is ignored in the C locale
            names += os.environ.get("LANGUAGE", "").split(":")
        names.append(posix)
    for name in names:
        code = name.replace("-", "_").split("_")[0].split(".")[0].lower()
        if code in LANGS:
            return code
    return DEFAULT


def load_strings(lang):
    if lang == DEFAULT:
        return {}
    try:
        with open(os.path.join(LOCALES, lang + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def set_language(pref="auto"):
    """pref is a language code, or "auto" to follow the system."""
    lang = pref if pref in LANGS else system_language()
    _state.update(lang=lang, strings=load_strings(lang))
    return lang


def current():
    return _state["lang"]


def strings():
    return _state["strings"]


def tr(text, *args):
    """Translate text and fill in its {0}, {1}... placeholders."""
    out = _state["strings"].get(text, text)
    for i, a in enumerate(args):
        out = out.replace("{%d}" % i, str(a))
    return out
