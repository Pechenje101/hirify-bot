"""Предложка-бот: ОТДЕЛЬНЫЙ бот-приёмник вакансий (PROPOSE_BOT_TOKEN).

Зачем: владельцу удобнее держать «витринный» бот для приёма вакансий
отдельным @username (например «Предложка…»), а рабочий конвейер — в
основном боте. Раньше вакансии, присланные «не тому» боту, пропадали
молча: propose-бота не существовало, а основной бот получал только
то, что писали ЕМУ.

Как живёт: В ТОМ ЖЕ ПРОЦЕССЕ, что и основной бот (main.py запускает
второй поллинг). Одна БД, один конвейер модерации, один сайдкар-снапшот
БД — никакой гонки двух процессов. Умеет:

- принимает в ЛИЧКЕ текст вакансии или файл .txt/.md;
- автору показывает сводку + карточку (классикой) и отвечает исходом
  предложения (PROPOSED_* из texts.py);
- карточка предложения + панель модерации («✅ Опубликовать / ❌
  Отклонить») уходят владельцу ИМЕННО ОТ ЭТОГО БОТА — вся модерация
  живёт в чате с витриной: кнопки обрабатывает ЕГО поллинг
  (moderation_callback_entry), /pending показывает очередь отсюда же;
- публикация одобренного в канал и рассылка подписчикам остаются за
  ОСНОВНЫМ ботом (publish_job и конвейер доставки используют
  services.sender).

Команды рассылки (/fresh, /digest, /settings…) propose-бот НЕ берёт:
это роль основного бота. В чаты/группы propose-бот добавлять не нужно
и не надо: он про личку.

Пустой PROPOSE_BOT_TOKEN — предложку принимает сам основной бот
(прежнее поведение). Токен, совпадающий с BOT_TOKEN, отклоняется:
два поллинга одного токена = 409 Conflict.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from . import texts
from .handlers import (  # noqa: F401 — переиспользуем автокарточный конвейер
    _DOC_EXTS,
    AUTOCARD_DOC_MAX_BYTES,
    AUTOCARD_TEXT_MAX,
    _card_summary,
    _decode_doc,
    _is_admin,
    _proposer_label,
    moderation_callback_entry,
    pending_report,
)
from .moderation import PROPOSE_MAX_PER_DAY, offer_manual_moderation
from .sender import VacancySender
from .services import Services
from .textparse import looks_like_vacancy, parse_vacancy_text

log = logging.getLogger("hirify.propose_bot")

router = Router()

# Кнопки панели модерации и /pending: панели приходят владельцу от ЭТОГО
# бота, поэтому нажатия и команду обслуживает ЕГО поллинг (одна БД —
# решения видны основному боту мгновенно).
mod_router = Router()


@mod_router.callback_query(F.data.startswith("mod:"))
async def propose_moderation_cb(cb: CallbackQuery, services: Services):
    """«✅ Опубликовать / ❌ Отклонить / 🔒 Закрыть / 🗑 Удалить» в чате витрины.

    Ветка та же, что у основного бота (одна точка входа): публикация в
    канал идёт основным ботом, панель правится здесь — сообщение принадлежит
    этому боту."""
    await moderation_callback_entry(cb, services)


@mod_router.message(Command("pending"))
async def propose_pending(message: Message, services: Services):
    """Очередь модерации в чате витрины: панели со свежими кнопками."""
    if message.chat.type != "private":
        return
    if not _is_admin(services.cfg, message):
        await message.answer("🔒 Команда доступна только администратору бота.")
        return
    sender = services.moderation_sender or VacancySender(message.bot, services.cfg)
    await pending_report(message.chat.id, services, sender)

_PROPOSE_OUTCOMES = {
    "proposed": texts.PROPOSED_OK,
    "pending": texts.PROPOSED_PENDING,
    "posted": texts.PROPOSED_POSTED,
    "limit": texts.PROPOSED_LIMIT,
    "owner_fail": texts.PROPOSED_OWNER_FAIL,
}


@router.message(CommandStart())
async def propose_start(message: Message, services: Services):
    """/start: подсказка про приём вакансий. Подписку НЕ оформляем —
    рассылка живёт у основного бота; propose-бот только принимает."""
    await message.answer(
        texts.PROPOSE_START.format(
            channels_line=texts.channels_line(services.cfg)),
        parse_mode="HTML", disable_web_page_preview=True)


@router.message(Command("help"))
async def propose_help(message: Message, services: Services):
    await message.answer(
        texts.PROPOSE_START.format(
            channels_line=texts.channels_line(services.cfg)),
        parse_mode="HTML", disable_web_page_preview=True)


async def _process_proposal(message: Message, raw: str, services: Services) -> None:
    """Общий конвейер: распознать → карточка автору → очередь владельцу.

    Автору — сводка + карточка классикой (видит, что именно уйдёт) и
    исход предложения. Владельцу карточка+панель уходят ОТ БОТА
    ПРЕДЛОЖКИ (services.moderation_sender): панель и её кнопки живут
    в чате витрины. Без витрины — от основного бота (как раньше).
    """
    raw = (raw or "").strip()
    if not raw or not looks_like_vacancy(raw):
        await message.answer(texts.PROPOSE_HINT, parse_mode="HTML",
                             disable_web_page_preview=True)
        return
    uid = message.from_user.id if message.from_user else 0
    is_owner = bool(services.cfg.admin_chat_id) and uid == services.cfg.admin_chat_id
    v = parse_vacancy_text(raw[:4000])
    await _card_summary(message, v)
    try:
        # карточку автору шлёт САМ propose-бот (message.bot): чат автора
        await VacancySender(message.bot, services.cfg).send_vacancy(
            message.chat.id, v, display="classic")
    except Exception as e:  # noqa: BLE001 — карточка не критична, очередь важнее
        log.warning("Карточка автору предложки job %s не ушла: %s", v.job_id, e)
    outcome = await offer_manual_moderation(
        uid, v, services,
        proposer="" if is_owner else _proposer_label(message),
    )
    if outcome == "off":
        # модерация выключена: владельцу — та же подсказка, что и в
        # основном боте; чужому автору — честный «сейчас не дойдёт»
        await message.answer(
            texts.MODERATION_OFF_HINT if is_owner else texts.PROPOSED_OFF,
            parse_mode="HTML", disable_web_page_preview=True,
        )
        return
    if is_owner:
        # панель уйдёт в этот же чат от бота предложки — говорим куда
        await message.answer(
            texts.PROPOSE_OWNER_ACK if outcome == "queued"
            else texts.PROPOSE_OWNER_PENDING)
        return
    reply = _PROPOSE_OUTCOMES.get(outcome)
    if reply:
        await message.answer(reply.format(max=PROPOSE_MAX_PER_DAY)
                             if "{max}" in reply else reply, parse_mode="HTML")


@router.message(F.document)
async def propose_document(message: Message, services: Services):
    """Файл .txt/.md — то же, что вставленный текст (лимит 512 КБ)."""
    if message.chat.type != "private":
        return
    doc = message.document
    name = (doc.file_name or "").lower() if doc else ""
    mime = (doc.mime_type or "") if doc else ""
    is_text_doc = bool(doc) and (
        name.endswith(_DOC_EXTS) or mime.startswith("text/") or not name
    )
    if not is_text_doc or (doc.file_size or 0) > AUTOCARD_DOC_MAX_BYTES:
        await message.answer(texts.PROPOSE_HINT, parse_mode="HTML")
        return
    data = await message.bot.download(doc)
    if data is None:
        await message.answer(texts.PROPOSE_HINT, parse_mode="HTML")
        return
    raw_bytes = data.getvalue() if hasattr(data, "getvalue") else bytes(data)
    raw = _decode_doc(raw_bytes)[:AUTOCARD_TEXT_MAX]
    await _process_proposal(message, raw, services)


@router.message(F.text)
async def propose_text(message: Message, services: Services):
    """Текст в личке — кандидат в вакансию (в группах молчим).

    Слэш-команды не вакансии: молча пропускаем — свои команды (/start,
    /help, /pending) разбираются роутерами раньше, неизвестные не должны
    превращаться в подсказку «не похоже на вакансию»."""
    if message.chat.type != "private":
        return
    if (message.text or "").startswith("/"):
        return
    await _process_proposal(message, message.text or "", services)


async def start_propose_bot(cfg, services: Services) -> asyncio.Task | None:
    """Запустить бота-приёмник предложки, если задан PROPOSE_BOT_TOKEN.

    Возвращает asyncio.Task поллинга либо None (не задан / совпадает с
    BOT_TOKEN / невалиден) — основной бот при этом НЕ страдает: проблема
    только в логе. Пустой токен — штатный режим «предложка в основном боте».
    """
    token = (getattr(cfg, "propose_bot_token", "") or "").strip()
    if not token:
        return None
    if token == cfg.bot_token:
        log.error("PROPOSE_BOT_TOKEN совпадает с BOT_TOKEN: два поллинга "
                  "одного токена = 409 Conflict. Предложка-бот НЕ запущен — "
                  "предложку принимает сам основной бот.")
        return None
    try:
        pbot = Bot(token=token,
                   default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await pbot.get_me()
    except Exception as e:  # noqa: BLE001 — токен/сеть: основной бот не трогаем
        log.error("PROPOSE_BOT_TOKEN невалиден (getMe не прошёл: %s) — "
                  "предложка-бот не запущен.", e)
        return None
    dp = Dispatcher()
    dp["services"] = services
    # mod_router ПЕРВЫМ: его /pending не должен попадать в catch-all F.text
    # приёмника вакансий (aiogram опрашивает роутеры по порядку включения)
    dp.include_router(mod_router)
    dp.include_router(router)
    # витрина становится отправителем модерации: панели, карточки
    # предложений и /pending уходят владельцу от ЭТОГО бота — и кнопки
    # обслуживает его поллинг (mod_router). Основной бот продолжает
    # публиковать в канал и рассылать подписчикам (services.sender).
    services.moderation_sender = VacancySender(pbot, cfg)
    services.monitor.moderation_sender = services.moderation_sender
    log.info("Предложка-бот запущен: @%s — вакансии шлют ЕМУ; карточки и "
             "панели модерации уходят владельцу от него, кнопки и /pending "
             "обслуживает его поллинг; публикация в канал — из основного бота",
             me.username)
    return asyncio.create_task(
        dp.start_polling(pbot, drop_pending_updates=cfg.drop_pending_updates),
        name="propose-polling",
    )
