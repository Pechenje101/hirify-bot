"""Бот @Gwvaki_bot (вход в мини-апп): клавиатура web_app и гарды старта.

Сеть не трогаем (как test_propose_bot): проверяем форму кнопки/текстов и
отказы запуска — пустой токен, не-https URL, конфликт с BOT_TOKEN.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.gwvaki_bot import (  # noqa: E402
    HELP_TEXT, HINT_TEXT, WELCOME, app_keyboard, start_gwvaki_bot,
)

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
    import asyncio
    return asyncio.run(start_gwvaki_bot(cfg))
