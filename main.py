"""Точка входа: aiogram-бот + фоновый мониторинг hirify.me.

Запуск:  python main.py
Требования: Python 3.10+, зависимости из requirements.txt
"""
from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from app import handlers
from app.config import load_config
from app.db import Database
from app.gwvaki_bot import start_gwvaki_bot
from app.gwvaki_site import push_jobs_json
from app.hirify import HirifyClient
from app.hirify_rest import HirifyRestClient
from app.monitor import Monitor
from app.moderation import migrate_post_channel
from app.pin_digest import refresh_pin_digest
from app.propose_bot import start_propose_bot
from app.sender import VacancySender
from app.services import Services

log = logging.getLogger("hirify.main")

BOT_COMMANDS = [
    BotCommand(command="start", description="Запуск и подписка на вакансии"),
    BotCommand(command="fresh", description="Проверить вакансии сейчас"),
    BotCommand(command="digest", description="Дайджест последних вакансий"),
    BotCommand(command="pending", description="Очередь модерации канала"),
    BotCommand(command="week", description="Недельная аналитика канала"),
    BotCommand(command="settings", description="Разделы, вид карточек, тихий режим"),
    BotCommand(command="test", description="Демо-карточка вакансии"),
    BotCommand(command="stats", description="Статистика"),
    BotCommand(command="status", description="Статус и настройки"),
    BotCommand(command="pause", description="Пауза автомониторинга"),
    BotCommand(command="resume", description="Возобновить автомониторинг"),
    BotCommand(command="setcookie", description="Обновить cookie hirify.me"),
    BotCommand(command="unsubscribe", description="Отписаться"),
    BotCommand(command="help", description="Помощь"),
]


def visible_commands(cfg) -> list[BotCommand]:
    """Меню команд. /setcookie доступен всегда: в бесплатную эпоху cookie —
    единственный способ получать контакты (обновляется на ходу, см.
    HIRIFY_SESSION_COOKIE / алерт о протухшей сессии)."""
    return list(BOT_COMMANDS)


def setup_logging(cfg) -> None:
    fmt = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO), format=fmt)
    # чуть тише шумные логгеры
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def log_startup_mode(cfg, has_cookie: bool = False) -> None:
    """Стартовая строка режима — ровно ОДНА ошибка в деградированном режиме
    (бот жив: публичный слой без ключа, контакты — cookie + резолв)."""
    if cfg.hirify_source_mode != "rest":
        log.info("Бот запущен (АВАРИЙНЫЙ cookie-путь). Cookie: %s",
                 "есть" if has_cookie else "нет (см. /help)")
        if not has_cookie:
            log.warning("HIRIFY_COOKIE пуст: без авторизации на hirify.me контакты не видны!")
        return
    mode = cfg.effective_contacts_mode
    if cfg.hirify_agent_key:
        log.info("Бот запущен. Источник: официальный REST/Agent API; режим контактов: %s", mode)
        return
    log.error(
        "HIRIFY_AGENT_KEY не задан — работаем на бесплатном пути контактов: "
        "вакансии и тексты из публичного REST API, контакты — через cookie "
        "(HIRIFY_SESSION_COOKIE%s, обновление — /setcookie) и резолв в исходный "
        "пост; без cookie кнопка карточки ведёт на hirify.me/jobs/{slug}",
        "" if has_cookie else " НЕ ЗАДАН")


async def run() -> None:
    cfg = load_config()
    setup_logging(cfg)

    if not cfg.bot_token:
        print("❌ BOT_TOKEN не задан. Скопируйте .env.example в .env и впишите токен от @BotFather.")
        sys.exit(1)

    bot = Bot(
        token=cfg.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    db = Database(cfg.db_path)
    client = HirifyClient(cfg)
    sender = VacancySender(bot, cfg)
    # rest-эпоха: официальный клиент ОДИН на процесс — общий для монитора и
    # кнопки «Показать контакты» (общий суточный счётчик и кэш /me)
    rest = HirifyRestClient(cfg) if cfg.hirify_source_mode == "rest" else None
    monitor = Monitor(client, db, sender, cfg, rest_client=rest)

    # cookie из /setcookie живёт в БД и переживает перезапуск — ТОЛЬКО в
    # аварийном cookie-режиме (в rest он не читается и не нужен)
    if cfg.hirify_source_mode != "rest":
        saved_cookie = db.get_setting("hirify_cookie", "")
        if saved_cookie:
            client.set_cookie(saved_cookie)

    services = Services(cfg=cfg, db=db, client=client, sender=sender,
                        monitor=monitor, rest=rest)
    dp["services"] = services  # инжектится в хендлеры по имени аргумента `services`
    dp.include_router(handlers.router)

    await client.open()
    try:
        await bot.set_my_commands(visible_commands(cfg))
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось установить меню команд: %s", e)

    # Разовый переезд канала публикаций на @gwvaki (решение владельца
    # 15.12.2026): до старта монитора — чтобы первая же вакансия ушла
    # уже в новый канал. Условия и повторы — migrate_post_channel.
    await migrate_post_channel(cfg, db, bot, sender)

    # Витрина Gwaki Jobs (мини-апп): стартовый экспорт jobs.json прожимает
    # окно 7 дней (публикации между ранами и снявшиеся с окна вакансии),
    # дальше файл обновляют события публикаций (см. handlers/_mod_*).
    await push_jobs_json(cfg, db)

    # Закреплённый пост-дайджест в прежнем канале (@Gambleworkvac): стартовый
    # спринт тоже прожимает окно (устаревшие между ранами снимаются), дальше
    # пост обновляют события публикаций и проходы монитора (reports).
    await refresh_pin_digest(bot, cfg, db)

    # Бот-вход в мини-апп (@Gwvaki_bot): третий поллинг рядом с propose —
    # кнопку web_app владельцу и юзерам выдаёт он, конвейер не трогает.
    # С 24.12 он же — персональные уведомления (cat_subs): /start-онбординг
    # категориями + приём настроек из мини-аппа; БД общая с конвейером.
    gwvaki_task = await start_gwvaki_bot(cfg, db, services)

    # фоновый мониторинг + приём команд
    monitor_task = asyncio.create_task(monitor.run_forever())
    # старт-строка режима (rest/cookie, ключ, деградация — одной строкой)
    log_startup_mode(cfg, client.has_cookie)

    polling_task = asyncio.create_task(
        # drop_pending_updates=False в режиме Actions: команды, присланные
        # в зазор между ранами, обрабатываются новым раном, а не теряются
        dp.start_polling(bot, drop_pending_updates=cfg.drop_pending_updates),
    )
    # propose-бот (PROPOSE_BOT_TOKEN, витрина предложки): второй поллинг в
    # этом же процессе. None — токен не задан/бит: предложку принимает
    # основной бот, работа не прерывается.
    propose_task = await start_propose_bot(cfg, services)

    async def _run_timer() -> None:
        """RUN_MAX_MINUTES (режим GitHub Actions): плавная остановка до лимита job'а."""
        await asyncio.sleep(cfg.run_max_minutes * 60)
        log.info(
            "RUN_MAX_MINUTES=%.0f мин истёк — плавная остановка (перезапустит воркфлоу)",
            cfg.run_max_minutes,
        )
        polling_task.cancel()

    timer_task = asyncio.create_task(_run_timer()) if cfg.run_max_minutes > 0 else None
    try:
        await polling_task
    except asyncio.CancelledError:
        if not polling_task.cancelled():
            raise  # отменили нас самих (Ctrl+C) — пропускаем наверх
        log.info("Поллинг остановлен по таймеру — штатная эстафета ранов")
    finally:
        if timer_task is not None:
            timer_task.cancel()
        monitor.stop()
        monitor_task.cancel()
        if propose_task is not None:
            propose_task.cancel()  # поллинг propose-бота умирает вместе с раном
        if gwvaki_task is not None:
            gwvaki_task.cancel()  # поллинг бота мини-аппа — туда же
        try:
            await monitor_task  # даём фоновому циклу корректно завершиться
        except asyncio.CancelledError:
            pass
        await client.close()
        await monitor.aclose()  # сессии ТГ-каналов и rest-клиента
        if rest is not None:
            rest.close()
        db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):
        print("\n👋 Бот остановлен.")
