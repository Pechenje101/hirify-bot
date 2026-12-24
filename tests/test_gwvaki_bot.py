"""Бот @Gwvaki_bot (вход в мини-апп): онбординг-клавиатуры, /stop, /status,
приём web_app_data. Сеть не трогаем (как test_propose_bot): проверяем форму
кнопок/текстов и отказы запуска — пустой токен, не-https URL, конфликт
с BOT_TOKEN.
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.gwvaki_bot import (  # noqa: E402
    HELP_TEXT, HINT_TEXT, STATUS_TMPL, STOPPED, WELCOME, ALL_CATS,
    _cats_line, _kw_line, _parse_webapp_data, app_keyboard, onboarding_keyboard,
    start_gwvaki_bot,
)
from app.gwvaki_site import CATS_LABELS  # noqa: E402

URL = "https://pechenje101.github.io/gwvaki-jobs/"


def test_app_keyboard_web_app_button():
    kb = app_keyboard(URL)
    (row,) = kb.inline_keyboard
    (btn,) = row
    assert btn.web_app is not None and btn.web_app.url == URL
    assert btn.text  # человекочитаемая надпись


def test_texts_point_to_channel_and_app():
    for t in (WELCOME, HELP_TEXT, HINT_TEXT):
        assert "gwvaki" in t.lower() or "Gwaki" in t


def test_start_guards():
    # нет токена — не стартуем (сайт живёт сам, бот не нужен)
    assert start_gwvaki_bot_sync(Config(gwvaki_app_token="",
                                        gwvaki_app_url=URL)) is None
    # нет https-URL — web_app-кнопки невозможны
    assert start_gwvaki_bot_sync(Config(gwvaki_app_token="t1",
                                        gwvaki_app_url="http://x")) is None
    # совпадение с BOT_TOKEN — 409 Conflict двух поллингов
    assert start_gwvaki_bot_sync(Config(bot_token="t1", gwvaki_app_token="t1",
                                        gwvaki_app_url=URL)) is None


def start_gwvaki_bot_sync(cfg: Config):
    return asyncio.run(start_gwvaki_bot(cfg))


# ---------------- онбординг (24.12): /start = настройка, не авто-«всё» -------

def test_welcome_invites_setup_not_autosub():
    """Главная правка 24.12: /start ПРЕДЛАГАЕТ настройку, а не молча
    включает «все вакансии»."""
    assert "рассылк" in WELCOME.lower() or "уведомлен" in WELCOME.lower()
    # нет обещаний «буду присылать всё подряд» до выбора
    assert "все вакансии сразу" not in WELCOME.lower()


def test_onboarding_keyboard_categories_and_actions():
    kb = onboarding_keyboard(URL, {"Buyer"})
    rows = kb.inline_keyboard
    flat = [b for row in rows for b in row]
    texts = [b.text for b in flat]
    # чипы: все категории словаря, выбранные с ✅
    for label in CATS_LABELS:
        assert any(label in t for t in texts), label
    assert any("✅ Buyer" in t for t in texts)
    assert any("⬜️ CRM" in t for t in texts)
    # действия: все / без уведомлений / тонкая настройка (web_app) / готово
    cbs = [b.callback_data for b in flat]
    assert "cat:__all__" in cbs and "cat:__none__" in cbs and "cat:__done__" in cbs
    web_btns = [b for b in flat if b.web_app is not None]
    assert web_btns and web_btns[0].web_app.url == URL
    # пустой выбор — клавиатура валидна (ничего не выбрано)
    kb0 = onboarding_keyboard(URL, set())
    assert all("✅" not in b.text for row in kb0.inline_keyboard for b in row
               if not b.text.startswith(("🌊", "🔕")))


def test_parse_webapp_data_contract():
    """JSON из мини-аппа → (cats, kw, muted); мусор — не падает."""
    cats, kw, muted = _parse_webapp_data(
        json.dumps({"cats": ["Buyer", "CRM"], "kw": "senior remote", "muted": True}))
    assert cats == ["Buyer", "CRM"] and kw == ["senior", "remote"] and muted
    # «все вакансии» — пустой список
    cats, kw, muted = _parse_webapp_data(json.dumps({"cats": [], "kw": "", "muted": False}))
    assert cats == [] and not kw and not muted
    # мусор
    for bad in ("", "not json", "[]", '{"cats": "строка"}', "null"):
        cats, kw, muted = _parse_webapp_data(bad)
        assert cats is None and kw == [] and not muted


def test_cats_line_human_readable():
    assert _cats_line(None) == "не настроены"
    assert _cats_line([]) == "все категории"
    assert _cats_line(["Buyer", "CRM"]) == "Buyer, CRM"


def test_stop_and_status_texts():
    db = Database(tempfile.mkdtemp() + "/t.db")
    # /stop убирает подписку, текст обещает лёгкий возврат
    db.save_cat_sub(1, ["Buyer"])
    db.remove_cat_sub(1)
    assert db.cat_sub(1) is None
    assert "/start" in STOPPED and "каталог" in STOPPED.lower()
    assert "категории" in STATUS_TMPL.lower()
    assert _kw_line(["senior", "remote"]) == "senior remote"
    assert _kw_line([]) == "—"


def test_all_cats_sentinel():
    """«Все категории» — пустой список (как в cat_subs), не None."""
    assert ALL_CATS == []
