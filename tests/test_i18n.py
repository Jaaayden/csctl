from csctl.i18n import MESSAGES, normalize_lang, resolve_lang, t


def test_normalize_lang() -> None:
    assert normalize_lang(None) == "en"
    assert normalize_lang("") == "en"
    assert normalize_lang("en") == "en"
    assert normalize_lang("en-US") == "en"
    assert normalize_lang("zh") == "zh"
    assert normalize_lang("zh-CN") == "zh"
    assert normalize_lang("ZH_TW") == "zh"
    assert normalize_lang("fr") == "en"


def test_resolve_lang_precedence(monkeypatch) -> None:
    monkeypatch.delenv("CSCTL_LANG", raising=False)
    assert resolve_lang() == "en"
    assert resolve_lang(config_lang="zh") == "zh"
    monkeypatch.setenv("CSCTL_LANG", "en")
    assert resolve_lang(config_lang="zh") == "en"
    assert resolve_lang(cli_lang="zh", config_lang="en") == "zh"


def test_all_message_keys_present_in_both_languages() -> None:
    en_keys = set(MESSAGES["en"].keys())
    zh_keys = set(MESSAGES["zh"].keys())
    assert en_keys == zh_keys
    assert "completed" in t("en", "watch_done_title", prefix="P1", job="J1")
    assert "完成" in t("zh", "watch_done_title", prefix="P1", job="J1")
