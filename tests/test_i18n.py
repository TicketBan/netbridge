import json
import os
import re

import pytest

import i18n
import strings

ALL = strings.all_strings()


def test_strings_are_found():
    assert {"Access denied or the file is in use", "Retry failed files", "Request refused"} <= ALL


@pytest.mark.parametrize("lang", [c for c in i18n.LANGS if c != "en"])
def test_translation_is_complete(lang):
    with open(os.path.join(i18n.LOCALES, lang + ".json"), encoding="utf-8") as f:
        d = json.load(f)
    assert sorted(ALL - set(d)) == [], "missing"
    assert sorted(set(d) - ALL) == [], "no longer used"
    for en, text in d.items():
        assert text.strip()
        for pat in (r"\{\d\}", r"</?\w+>"):
            assert sorted(re.findall(pat, en)) == sorted(re.findall(pat, text)), en
    assert len(d["B,KB,MB,GB,TB"].split(",")) == 5


@pytest.mark.parametrize("env,want", [("uk_UA.UTF-8", "uk"), ("de-AT", "de"), ("zh_CN", "zh"), ("sv_SE", None)])
def test_language_detection(monkeypatch, env, want):
    monkeypatch.setenv("NETBRIDGE_LANG", env)
    if want:
        assert i18n.system_language() == want
    else:  # unsupported: falls through to the system, then to English
        assert i18n.system_language() in i18n.LANGS


@pytest.mark.skipif(os.name == "nt", reason="POSIX locale variables")
def test_unsupported_locale_is_english(monkeypatch):
    for k in ("NETBRIDGE_LANG", "LC_ALL", "LC_MESSAGES", "LANGUAGE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANG", "sv_SE.UTF-8")
    assert i18n.system_language() == "en"
