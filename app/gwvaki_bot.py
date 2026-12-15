"""Пользовательский бот @Gwvaki_bot — вход в мини-апп Gwaki Jobs.

Роль у бота ровно одна: выдать человеку кнопку, открывающую мини-апп
(GitHub Pages, статика — работает 24/7 сам по себе). Вся логика вакансий
(источники, парсинг, модерация, публикации в @gwvaki) живёт в основном
конвейере; этот бот конвейер НЕ трогает и БД не читает.

- /start и любое сообщение в личке → приветствие + inline-кнопка web_app
  «🎲 Открыть вакансии» (Telegram требует https — GitHub Pages подходит);
- web_app-кнопка «Вакансии» в меню (☰) КАНАЛА ДИАЛОГА с ботом —
  set_chat_menu_button без chat_id задаёт её дефолтом для всех чатов бота;
- старт-нотис владельцу (ADMIN_CHAT_ID) «мини-апп поднят» + та же кнопка:
  владельцу видно, что витрина жива после каждого рана (раны сменяются —
  заметка приходит при каждом старте, это не спам, а пульс).

Живёт в том же процессе, что и основной бот (третий поллинг рядом с
propose-ботом): одна секретовая база, ноль отдельной инфраструктуры.
Токен — секрет GWVAKI_APP_TOKEN (репо публичный). Пустой/битый/совпавший
с BOT_TOKEN/PROPOSE_BOT_TOKEN — бот не стартует, остальное работает.

ВАЖНО: Main Mini App на ЭКРАНЕ профиля бота (кнопка у аватара) ставится
только через @BotFather — /mybots → Gwvaki_bot → Bot Settings → Main Mini
App → URL. Всё остальное (меню ☰ и кнопки в чате) этот модуль делает сам.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

from .config import Config

log = logging.getLogger("hirify.gwvaki_bot")

MENU_TEXT = "Вакансии"

WELCOME = (
    "🎲 <b>Gwaki Jobs</b> — вакансии iGaming\n"
    "беттинг · казино · крипта · аффилейт\n\n"
    "Каталог свежих вакансий за 7 дней из канала <b>@gwvaki</b> —\n"
    "с поиском по ключевым словам и откликом в один тап.\n\n"
    "Жми кнопку и найди своё 👇"
)

HELP_TEXT = (
    "Я открываю <b>Gwaki Jobs</b> — каталог вакансий iGaming за 7 дней\n"
    "(поиск по ключевым словам, отклик рекрутеру в один тап).\n"
    "Источник — канал <b>@gwvaki</b>: всё, что там опубликовано, появляется "
    "в каталоге.\n\nКнопка ниже — всегда актуальная версия."
)

HINT_TEXT = (
    "Я здесь ради одного — открыть каталог вакансий 😉\n"
    "Кнопка ниже. А ещё вакансии можно читать в канале <b>@gwvaki</b>."
)


def app_keyboard(url: str) -> InlineKeyboardMarkup:
    """Кнопка-запуск мини-аппа: web_app в inline-клавиатуре (личка бота)."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🎲 Открыть вакансии",
            web_app=WebAppInfo(url=url),
        )
    ]])


def _describe(url: str) -> str:
    return "https://" + url.split("://", 1)[-1] if "://" in url else url


async def start_gwvaki_bot(cfg: Config) -> asyncio.Task | None:
    """Запустить поллинг @Gwvaki_bot, если задан GWVAKI_APP_TOKEN.

    Возвращает Task поллинга либо None (не задан/невалиден/конфликт
    токенов/нет URL) — основной бот при этом НЕ страдает: проблема только
    в логе, мини-апп при этом всё равно живёт на GitHub Pages.
    """
    token = (cfg.gwvaki_app_token or "").strip()
    url = (cfg.gwvaki_app_url or "").strip()
    if not token:
        log.info("GWVAKI_APP_TOKEN не задан: бот мини-аппа не запускается "
                 "(сайт при этом работает сам по себе)")
        return None
    if not url.startswith("https://"):
        log.warning("GWVAKI_APP_URL не задан/не https (%s): кнопки web_app "
                    "невозможны — бот мини-аппа не запущен", url or "пусто")
        return None
    if token == cfg.bot_token or token == (cfg.propose_bot_token or "").strip():
        log.error("GWVAKI_APP_TOKEN совпадает с другим токеном бота: два "
                  "поллинга одного токена = 409 Conflict — не запущен")
        return None
    try:
        gbot = Bot(token=token,
                   default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await gbot.get_me()
    except Exception as e:  # noqa: BLE001 — токен/сеть: основной бот не трогаем
        log.error("GWVAKI_APP_TOKEN невалиден (getMe не прошёл: %s) — "
                  "бот мини-аппа не запущен.", e)
        return None

    # web_app-кнопка в меню ☰ (дефолт для всех чатов бота) — переживает
    # перезапуски на стороне Telegram, но ставим на каждом старте: раны
    # самозамещаются, а так владелец видит кнопку сразу после деплоя.
    try:
        await gbot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text=MENU_TEXT, web_app=WebAppInfo(url=url)))
        await gbot.set_my_commands([
            BotCommand(command="start", description="Каталог вакансий"),
            BotCommand(command="help", description="Что это и как работает"),
        ])
    except Exception as e:  # noqa: BLE001 — меню не критично, кнопки в чате есть
        log.warning("Меню/команды Gwvaki_bot не встали: %s", e)

    router = Router(name="gwvaki_app")

    @router.message(CommandStart())
    async def _start(msg: Message):
        await msg.answer(WELCOME, reply_markup=app_keyboard(url))

    @router.message(Command("help"))
    async def _help(msg: Message):
        await msg.answer(HELP_TEXT, reply_markup=app_keyboard(url))

    @router.message(F.chat.type == "private")
    async def _any(msg: Message):
        await msg.answer(HINT_TEXT, reply_markup=app_keyboard(url))

    dp = Dispatcher()
    dp.include_router(router)

    if cfg.admin_chat_id:
        try:
            await gbot.send_message(
                cfg.admin_chat_id,
                "🚀 <b>Gwaki Jobs</b> — мини-апп поднят\n"
                f"URL: {_describe(url)}\nКнопка для проверки:",
                reply_markup=app_keyboard(url),
            )
        except Exception as e:  # noqa: BLE001 — владелец мог не нажать /start
            log.warning("Старт-нотис мини-аппа владельцу не ушёл "
                        "(бот не запущен у него в личке?): %s", e)

    log.info("Бот мини-аппа запущен: @%s → %s", me.username, url)
    return asyncio.create_task(
        dp.start_polling(gbot, drop_pending_updates=cfg.drop_pending_updates),
        name="gwvaki-polling",
    )
