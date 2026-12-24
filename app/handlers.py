"""Команды бота (aiogram Router) + страховка от необработанных ошибок."""
from __future__ import annotations

import asyncio
import html as html_mod
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import texts
from .cards import demo_vacancy
from .config import Feed
from .db import DEFAULT_DISPLAY, DISPLAY_MODES
from .digest import (
    DIGEST_CANDIDATES, DIGEST_DEFAULT, DIGEST_MAX,
    render_digest, selection_keyboard, selection_text, sessions, suggest,
)
from .gwvaki_site import notify_subscribers, push_jobs_json
from .pin_digest import refresh_pin_digest
from .hirify import HirifyAutomationError, HirifyRestrictedError
from .hirify_rest import HirifyApiError, HirifyAuthError, HirifyQuotaError
from .moderation import (
    auto_bind_channel, close_job, delete_post, manage_keyboard,
    moderation_target, offer_manual_moderation, panel_keyboard,
    panel_text, publish_job, PROPOSE_MAX_PER_DAY,
)
from .monitor import POLL_JITTER
from .parsing import _api_contacts
from .reports import render_week_report, resolve_digest
from .services import Services
from .textparse import looks_like_vacancy, parse_vacancy_text

log = logging.getLogger("hirify.handlers")

router = Router()

# Не даём /fresh долбить фид: если проход был совсем недавно — просто отвечаем
FRESH_COOLDOWN_SEC = 20

# Метки видов карточек в /settings (порядок = порядок кнопок)
DISPLAY_LABELS: dict[str, str] = {
    "bubble": "🫧 Пузырь — новый Telegram",
    "rich": "✨ Rich-сообщение",
    "classic": "📄 Классика",
    "auto": "🤖 Авто",
}
DISPLAY_ORDER = ("bubble", "rich", "classic", "auto")

# Авто-карточка из своего текста: без команды /card — просто прислать текст
# (или файл .txt/.md). Текст сообщения ≤ 4000, файл — до 512 КБ / 8000 символов:
# больше файла — точно не описание вакансии, а вырезать «середину» нельзя.
AUTOCARD_TEXT_MAX = 8000
AUTOCARD_DOC_MAX_BYTES = 512 * 1024
_DOC_EXTS = (".txt", ".md", ".markdown", ".text")


# ---------------------------------------------------------------- вспомог.

def _settings_keyboard(
    feeds: list[Feed],
    chosen: set[str] | None,
    silent: bool,
    display: str = DEFAULT_DISPLAY,
) -> InlineKeyboardMarkup:
    """Клавиатура /settings: тумблеры разделов + вид карточек + тихий режим + сброс.

    chosen=None — «по умолчанию» (все разделы из HIRIFY_FEEDS) — в UI все
    разделы показываются включёнными. display — выбранный вид карточек
    (radio: ● выбранный, ○ остальные).
    """
    rows: list[list[InlineKeyboardButton]] = []
    for f in feeds:
        on = chosen is None or f.key in chosen
        mark = "✅" if on else "⬜️"
        rows.append(
            [InlineKeyboardButton(text=f"{mark} {f.label}", callback_data=f"set:feed:{f.key}")]
        )
    # вид карточек: 2×2 radio-сетка
    for i in range(0, len(DISPLAY_ORDER), 2):
        row = []
        for mode in DISPLAY_ORDER[i:i + 2]:
            mark = "●" if mode == display else "○"
            row.append(InlineKeyboardButton(
                text=f"{mark} {DISPLAY_LABELS[mode]}",
                callback_data=f"set:display:{mode}",
            ))
        rows.append(row)
    rows.append(
        [InlineKeyboardButton(
            text="🔕 Тихий режим: вкл" if silent else "🔔 Звуковые уведомления: вкл",
            callback_data="set:silent",
        )]
    )
    rows.append([InlineKeyboardButton(text="↩️ Как по умолчанию", callback_data="set:reset")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _fmt_cookie(client) -> str:
    if not client.has_cookie:
        return "❌ не задан"
    c = client.cookie
    return f"✅ задан ({len(c)} символов, начинается с «{html_mod.escape(c[:14])}…»)"


async def _ensure_private(message: Message) -> bool:
    """Личные команды работают только в личке; в группах вежливо подсказываем."""
    if message.chat.type == "private":
        return True
    try:
        await message.answer(texts.PRIVATE_ONLY)
    except Exception as e:  # noqa: BLE001
        log.debug("best-effort действие не удалось: %s", e)
    return False


def _is_admin(cfg, message: Message) -> bool:
    """Гард критичных команд: если задан ADMIN_CHAT_ID — чат должен совпадать.
    Не задан (личный бот) — пропускаем всех (прежнее поведение)."""
    if not cfg.admin_chat_id:
        return True
    return message.chat.id == cfg.admin_chat_id


async def _ensure_admin(message: Message, services: Services) -> bool:
    """Личный чат И (если задан ADMIN_CHAT_ID) — только владелец бота.
    Так /setcookie, /pause, /resume не сможет вызвать случайный пользователь,
    нашедший бота: без гарда он мог бы подменить cookie или остановить
    мониторинг для всех подписчиков."""
    if not await _ensure_private(message):
        return False
    if not _is_admin(services.cfg, message):
        try:
            await message.answer("🔒 Команда доступна только администратору бота.")
        except Exception as e:  # noqa: BLE001
            log.debug("best-effort действие не удалось: %s", e)
        return False
    return True


# ---------------------------------------------------------------- команды

@router.message(CommandStart())
async def cmd_start(message: Message, services: Services):
    if not await _ensure_private(message):
        return
    services.db.add_subscriber(message.chat.id, message.from_user.username if message.from_user else None)
    await message.answer(
        texts.WELCOME.format(
            rhythm=texts.poll_rhythm(services.cfg.poll_minutes),
            contacts_note=(texts.CONTACTS_NOTE_REST
                           if services.cfg.hirify_source_mode == "rest"
                           else texts.CONTACTS_NOTE_COOKIE),
            channels_note=texts.channels_note(services.cfg),
        ),
        parse_mode="HTML", disable_web_page_preview=True,
    )
    # сразу покажем демо-карточку (в выбранном подписчиком виде), чтобы был понятен формат
    sub = services.db.subscriber(message.chat.id)
    await services.sender.send_vacancy(
        message.chat.id, demo_vacancy(),
        display=sub["display"] if sub else DEFAULT_DISPLAY,
    )
    # и тут же проверим фид — новые вакансии уйдут без ожидания интервала
    services.monitor.nudge()


@router.message(Command("help"))
async def cmd_help(message: Message, services: Services):
    # шаг 2 зависит от режима источника: rest — официальный API (ключ у
    # владельца), cookie — легаси-инструкция аварийного пути
    step = (texts.SOURCE_STEP_REST if services.cfg.hirify_source_mode == "rest"
            else texts.SOURCE_STEP_COOKIE)
    await message.answer(
        texts.HELP.format(rhythm=texts.poll_rhythm(services.cfg.poll_minutes),
                          source_step=step,
                          channels=texts.channels_list(services.cfg)),
        parse_mode="HTML", disable_web_page_preview=True,
    )


@router.message(Command("test"))
async def cmd_test(message: Message, services: Services):
    """Демо-карточка в том виде, который выбран в /settings."""
    sub = services.db.subscriber(message.chat.id)
    await services.sender.send_vacancy(
        message.chat.id, demo_vacancy(),
        display=sub["display"] if sub else DEFAULT_DISPLAY,
    )


async def notify_on_publish(services: Services, job_id: int) -> int:
    """Персональные уведомления мини-аппа о свежей публикации (крючок
    _mod_publish): подписчикам cat_subs, чьи категории/ключевые слова
    матчат заголовок, — карточка-уведомление от @Gwvaki_bot.

    Бот мини-аппа не запущен (services.gwvaki_bot нет) — молча 0: кнопки
    онбординга живы, сохранение выбора работает, доставки нет. Ошибка
    всякой доставки — лог внутри notify_subscribers, не исключение.
    """
    gbot = getattr(services, "gwvaki_bot", None)
    if gbot is None:
        return 0
    try:
        return await notify_subscribers(gbot, services.cfg, services.db, job_id)
    except Exception as e:  # noqa: BLE001 — уведомления не роняют публикацию
        log.warning("Уведомления мини-аппа по job %s не разосланы: %s",
                    job_id, e)
        return 0


async def _card_summary(message: Message, v) -> None:
    """Короткая сводка распознанного — сразу видно качество разбора."""
    await message.answer(
        texts.CARD_SUMMARY.format(
            title=html_mod.escape(v.title or "—"),
            company=html_mod.escape(v.company) if v.company else "—",
            salary=html_mod.escape(v.salary) if v.salary else "не распознана",
            contact=(html_mod.escape(v.primary_contact.display)
                     if v.primary_contact else "не найден"),
        ),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def _send_all_formats(chat_id: int, v, services: Services) -> None:
    """Карточка во всех наших видах подряд (Пузырь → Rich → Классика).

    Это разовый рендер «на посмотреть»: вид из /settings тут не важен. Перед
    каждой карточкой — метка с номером, а если выбранный вид в этом чате не
    поддерживается — честная приписка, чем заменили (send_vacancy фолбэчит
    сам и возвращает фактический вид).
    """
    modes = ("bubble", "rich", "classic")
    for i, mode in enumerate(modes, start=1):
        label = texts.DISPLAY_LABELS_RU.get(mode, mode)
        await services.sender.send_text(chat_id, f"<b>{i}/{len(modes)}</b> · {label}")
        try:
            sent_with = await services.sender.send_vacancy(chat_id, v, display=mode, silent=True)
        except Exception as e:  # noqa: BLE001 — вид не доставился вовсе: остальное покажем
            log.warning("Авто-карточка: вид %s не доставлен: %s", mode, e)
            continue
        if sent_with != mode:
            got = texts.DISPLAY_LABELS_RU.get(sent_with, sent_with)
            await services.sender.send_text(
                chat_id, texts.AUTOCARD_FELLBACK.format(asked=label, got=got))


def _proposer_label(message: Message) -> str:
    """Кто предложил вакансию — для строки «Предложил: …» в панели владельца."""
    u = message.from_user
    if not u:
        return ""
    if u.username:
        return f"@{u.username}"
    name = " ".join(x for x in (u.first_name, u.last_name) if x).strip()
    return name or str(u.id)


async def _offer_manual_publish(message: Message, v, services: Services) -> None:
    """Очередь модерации для ручной вакансии + ответы автору.

    Владелец: панель «✅ Опубликовать / ❌ Отклонить» под его же карточкой
    (offer_manual_moderation). НЕ-владелец (предложка): карточка уходит
    владельцу на модерацию, автору — вежливый ответ (принято / уже на
    модерации / лимит исчерпан). Канал не задан — подсказка (только владельцу).
    """
    uid = message.from_user.id if message.from_user else 0
    is_owner = bool(services.cfg.admin_chat_id) and uid == services.cfg.admin_chat_id
    outcome = await offer_manual_moderation(
        uid, v, services,
        proposer="" if is_owner else _proposer_label(message),
    )
    if outcome == "off":
        if services.cfg.admin_chat_id and uid == services.cfg.admin_chat_id:
            await message.answer(
                texts.MODERATION_OFF_HINT, parse_mode="HTML",
                disable_web_page_preview=True,
            )
        else:
            # предложка при выключенной модерации: раньше предложение падало
            # молча — автор не понимал, дошло ли; теперь честный ответ
            await message.answer(texts.PROPOSED_OFF)
        return
    if is_owner:
        return
    # предложка: не-владельцу отвечаем исходом предложения
    reply = {
        "proposed": texts.PROPOSED_OK,
        "pending": texts.PROPOSED_PENDING,
        "posted": texts.PROPOSED_POSTED,
        "limit": texts.PROPOSED_LIMIT.format(max=PROPOSE_MAX_PER_DAY),
        "owner_fail": texts.PROPOSED_OWNER_FAIL,
    }.get(outcome)
    if reply:
        await message.answer(reply, parse_mode="HTML")


@router.message(Command("card"))
async def cmd_card(message: Message, command: CommandObject, services: Services):
    """Карточка из СВОЕГО текста вакансии: /card <текст> — во всех наших видах.

    Парсер распознаёт заголовок/компанию/зарплату/формат/грейд/скиллы/контакты
    (app/textparse.py), дальше карточка идёт тремя видами подряд (Пузырь,
    Rich, классика) — удобно выбрать, какой нравится (в /settings — для
    рассылки). Владельцу с заданным каналом карточка ещё и встаёт в очередь
    модерации — панель «Опубликовать/Отклонить» под ней (см.
    _offer_manual_publish). То же самое бот делает сам, если просто
    прислать текст вакансии сообщением или файлом .txt/.md (см.
    fallback/on_document ниже).
    """
    if not await _ensure_private(message):
        return
    raw = (command.args or "").strip()
    if not raw:
        await message.answer(texts.CARD_HINT, parse_mode="HTML",
                             disable_web_page_preview=True)
        return
    # лимит одного сообщения Telegram 4096 — команда занимает «/card », берём
    # запас; длиннее пользовательским текстом всё равно не прислать
    raw = raw[:4000]
    v = parse_vacancy_text(raw)
    await _card_summary(message, v)
    await _send_all_formats(message.chat.id, v, services)
    await _offer_manual_publish(message, v, services)


@router.message(Command("fresh"))
async def cmd_fresh(message: Message, command: CommandObject, services: Services):
    if not await _ensure_private(message):
        return
    services.db.add_subscriber(message.chat.id, message.from_user.username if message.from_user else None)
    limit = 10
    if command.args:
        try:
            limit = max(1, min(30, int(command.args.split()[0])))
        except (ValueError, IndexError):
            pass
    if services.monitor.busy:
        await message.answer("⏳ Уже проверяю — одну секунду…")
        return
    if time.time() - services.monitor.last_poll_ts < FRESH_COOLDOWN_SEC:
        await message.answer(texts.FRESH_COOLDOWN)
        return
    await message.answer(texts.FRESH_STARTED)
    stats = await services.monitor.poll_once(source="manual", limit=limit)
    if stats.get("automation_pause"):
        # сайт держит флаг автоматизации: честно объясняем, а не «не нашлось»
        left = int(services.monitor.automation_left_sec / 60)
        await message.answer(texts.FRESH_AUTOMATION.format(left=left))
        return
    extra = ""
    if stats.get("no_audience"):
        extra = (
            f"\nℹ️ Ещё {stats['no_audience']} обработал, но подписчиков этих разделов "
            "не нашлось — проверьте ⚙️ /settings."
        )
    if stats.get("stale"):
        extra += (
            f"\n🕰 Ещё {stats['stale']} вакансий опубликованы слишком давно — не присылал."
        )
    if stats["total"] == 0:
        await message.answer(texts.FRESH_EMPTY)
    else:
        await message.answer(
            texts.FRESH_TMPL.format(
                sent=stats["sent"], total=stats["total"],
                skipped=stats["skipped"], filtered=stats.get("filtered", 0),
            ) + extra,
            parse_mode="HTML",
        )


@router.message(Command("stats"))
async def cmd_stats(message: Message, services: Services):
    s = services.db.stats()
    await message.answer(
        texts.STATS_TMPL.format(**{k: s.get(k, 0) for k in
                                   ("total", "sent", "sent_today", "skipped", "filtered",
                                    "stale", "failed", "fetch_failed", "send_failed",
                                    "duplicates")}),
        parse_mode="HTML",
    )


def _fmt_source_status(services: Services) -> str:
    """Строка источника для /status: rest-эпоха — режим API + ключ + квота;
    cookie-путь — прежняя строка про cookie."""
    cfg = services.cfg
    if cfg.hirify_source_mode != "rest":
        return "• Источник: сайт (аварийный cookie-путь)\n" + _fmt_cookie(services.client)
    mode = cfg.effective_contacts_mode
    if not cfg.hirify_agent_key:
        key = "• Agent API: ключа нет — деградированный режим (контакты резолвом)"
    else:
        key = f"• Agent API: ключ задан, контакты — {mode}"
    mon = services.monitor
    left = mon.quota_left_sec
    if left > 0:
        key += f"; квота на паузе ещё {left / 60:.0f} мин"
    return f"• Источник: официальный REST/Agent API (контакты: {mode})\n{key}"


@router.message(Command("status"))
async def cmd_status(message: Message, services: Services):
    # cookie и состояние мониторинга — не для общего чата: показываем только в личке
    if not await _ensure_private(message):
        return
    paused = "⏸ выключен (/resume — включить)" if services.monitor.paused else "▶️ работает"
    automation_left = services.monitor.automation_left_sec
    automation = (
        f"🛡 ещё {automation_left / 60:.0f} мин (сайт закрыл просмотры)"
        if automation_left > 0 else "нет"
    )
    fmt = (
        "Bubble/Rich/Классика — у каждого свой выбор в /settings"
        if services.cfg.use_widget and services.cfg.use_rich
        else ("Rich + классика" if services.cfg.use_rich else "классический HTML")
    )
    feeds = " · ".join(f.label for f in services.cfg.feeds)
    # честный интервал: базовые N мин × джиттер — показываем диапазон, а не «ровно N»
    base = services.cfg.poll_minutes
    interval = f"~{base * POLL_JITTER[0]:.1f}–{base * POLL_JITTER[1]:.1f}"
    await message.answer(
        texts.STATUS_TMPL.format(
            paused=paused,
            interval=interval,
            fast_sec=int(services.cfg.fast_poll_sec),
            feeds=html_mod.escape(feeds),
            cookie=_fmt_source_status(services),
            rich=fmt,
            automation=automation,
            subs=len(services.db.subscriber_ids()),
            params=html_mod.escape(services.cfg.feed_params),
        ),
        parse_mode="HTML",
    )


@router.message(Command("settings"))
async def cmd_settings(message: Message, services: Services):
    """Персональные настройки рассылки: разделы, вид карточек, тихий режим (только личка)."""
    if not await _ensure_private(message):
        return
    services.db.add_subscriber(
        message.chat.id, message.from_user.username if message.from_user else None
    )
    sub = services.db.subscriber(message.chat.id)
    chosen, silent = sub["feeds"], sub["silent"]
    display = sub["display"]
    eff = [
        f.label for f in services.cfg.feeds
        if chosen is None or f.key in chosen
    ] or ["— ничего не выбрано (вакансии приходить не будут)"]
    await message.answer(
        texts.SETTINGS_TMPL.format(
            feeds=html_mod.escape(" · ".join(eff)),
            mode="🔕 тихий (без звука)" if silent else "🔔 обычные",
            display=texts.DISPLAY_LABELS_RU.get(display, display),
        ),
        reply_markup=_settings_keyboard(services.cfg.feeds, chosen, silent, display),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("set:"))
async def on_settings_callback(cb: CallbackQuery, services: Services):
    """Тумблеры /settings: применяем сразу, обновляем клавиатуру на месте."""
    if cb.message is None or cb.message.chat.type != "private" or cb.from_user is None:
        await cb.answer("\U0001F512 Настройки работают только в личном чате", show_alert=True)
        return
    chat_id = cb.message.chat.id
    sub = services.db.subscriber(chat_id)
    chosen: set[str] | None = sub["feeds"] if sub else None
    silent: bool = sub["silent"] if sub else False
    display: str = sub["display"] if sub else DEFAULT_DISPLAY
    all_keys = {f.key for f in services.cfg.feeds}

    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "feed" and len(parts) == 3 and parts[2] in all_keys:
        cur = set(chosen) if chosen is not None else set(all_keys)
        cur ^= {parts[2]}  # тумблер: был включён — выключаем, и наоборот
        chosen = cur
    elif action == "display" and len(parts) == 3 and parts[2] in DISPLAY_MODES:
        display = parts[2]
    elif action == "silent":
        silent = not silent
    elif action == "reset":
        chosen = None
    else:
        await cb.answer()
        return

    services.db.update_subscriber_settings(
        chat_id, feeds=sorted(chosen) if chosen is not None else None,
        silent=silent, display=display,
    )
    try:
        await cb.message.edit_reply_markup(
            reply_markup=_settings_keyboard(services.cfg.feeds, chosen, silent, display)
        )
    except Exception as e:  # noqa: BLE001 — старое сообщение могли удалить
        log.debug("best-effort действие не удалось — старое сообщение могли удалить: %s", e)
    if action == "display":
        # сразу показываем карточку в новом виде: видно, чем именно теперь
        # приходят вакансии (пузырь/rich/классика), без ожидания новой вакансии
        label = texts.DISPLAY_LABELS_RU.get(display, display)
        sent = False
        try:
            await services.sender.send_vacancy(
                chat_id, demo_vacancy(), display=display, silent=True,
            )
            sent = True
        except Exception as e:  # noqa: BLE001 — демо не критично, настройка уже сохранена
            log.debug("best-effort действие не удалось — демо не критично, настройка уже сохранена: %s", e)
        note = " — отправил демо-карточку" if sent else ""
        await cb.answer(f"Вид карточек: {label}{note}")
    else:
        await cb.answer("✅ Сохранено")


# ------------------------------------------------ кнопка «Показать контакты»
# Кнопочный режим (CONTACTS_MODE=button): карточка уходит из анонимных данных,
# а контакт человек получает одним нажатием — ровно один auth-запрос от
# живого интереса. Это тот паттерн, который сайт ожидает от человека;
# пачек авто-просмотров (главный триггер automation_detected) больше нет.

_CNT_LAST: dict[tuple[int, int], float] = {}
_CNT_COOLDOWN_SEC = 20  # анти-даблклик; кнопка остаётся на карточке


async def _rest_fetch_contacts(job: dict, rest, mon, db) -> tuple[str, list[dict]]:
    """Кнопка «Показать контакты» в rest-режиме: кэш → reveal по числовому
    vacancy_id (кэш в jobs И в resolved — повторный reveal никогда).

    Исходы как у cookie-ветки + "nokey" (ключа нет — в деградированном
    режиме кнопки-callback на карточке нет, это страховка) и "off".
    """
    mode = mon.cfg.effective_contacts_mode
    if mode == "off":
        return "off", []
    left = mon.quota_left_sec
    if left > 0:
        return f"pause:{left / 60:.0f}", []
    if not mon.cfg.hirify_agent_key:
        return "nokey", []
    job_id = int(job.get("job_id") or 0)
    vacancy_id = int(job.get("vacancy_id") or 0)
    if vacancy_id < 1:
        return "noid", []
    cached = db.get_resolved(vacancy_id)
    if cached and cached.get("contacts"):
        entries = _entries_from_cached(cached["contacts"])
        if entries:
            db.set_job_contacts(job_id, entries)
            return "ok", entries
    try:
        await asyncio.sleep(random.uniform(0.6, 2.5))  # живой темп, не метроном
        found = await asyncio.to_thread(rest.reveal, vacancy_id)
    except HirifyQuotaError as e:
        until = mon.rest_quota_pause(e)
        return f"pause:{max(0.0, (until - time.time()) / 60):.0f}", []
    except HirifyAuthError:
        return "nokey", []
    except HirifyApiError as e:
        log.warning("Кнопка «контакты» (vacancy %s): %s", vacancy_id, e.code)
        return "fail", []
    if not found:
        return "empty", []
    entries = [{"kind": c.kind, "value": c.value, "display": c.display} for c in found]
    db.save_resolved(vacancy_id, str(job.get("slug") or ""),
                     [{"kind": c.kind, "value": c.value, "display": c.display,
                       "url": c.url} for c in found], "reveal", 1.0)
    db.set_job_contacts(job_id, entries)
    return "ok", entries


def _entries_from_cached(raw_list: list) -> list[dict]:
    """Кэш resolved.contacts (JSON из БД) → записи кнопки (kind/value/display)."""
    out = []
    for c in raw_list or []:
        if isinstance(c, dict) and c.get("value"):
            out.append({"kind": str(c.get("kind") or ""),
                        "value": str(c.get("value") or ""),
                        "display": str(c.get("display") or c.get("value") or "")})
    return out


async def fetch_contacts_for_job(job_id: int, services: Services) -> tuple[str, list[dict]]:
    """Ядро кнопки: возвращает (исход, контакты-словари).

    Исходы: "cached" / "ok" — контакты есть (кэш БД или свежий запрос);
    "empty" — сайт контактов не отдал; "noid" — вакансии нет в базе;
    "pause:N" — флаг/квота держит паузу ещё N мин; "quota" — лимит исчерпан;
    "noauth" — cookie не задан; "nokey" — ключа Agent API нет (rest);
    "off" — режим контактов выключен; "restricted" — контакты недоступны;
    "flag:N" — запрос словил флаг, пауза N мин поставлена; "fail" — сбой.
    """
    db, mon, client = services.db, services.monitor, services.client
    job = db.get_job(job_id)
    if job is None:
        return "noid", []
    try:
        cached = json.loads(job.get("tg_contacts") or "[]")
    except (TypeError, ValueError):
        cached = []
    if cached:
        return "cached", cached

    # rest-эпоха: вакансия официального API — reveal по числовому id
    rest = getattr(services, "rest", None)
    if rest is not None and int(job.get("vacancy_id") or 0) > 0 \
            and (job.get("source") or "") == "hirify_rest":
        return await _rest_fetch_contacts(job, rest, mon, db)

    # cookie-путь (аварийный): как раньше
    left = mon.automation_left_sec
    if left > 0:
        return f"pause:{left / 60:.0f}", []
    if mon.auth_quota_block():
        return "quota", []
    if not client.has_cookie:
        return "noauth", []

    # полный слаг хранится в URL вакансии (fetch_contacts ждёт <id>-<slug>)
    full_slug = (job.get("url") or "").rstrip("/").rsplit("/", 1)[-1] or job.get("slug") or ""
    if not full_slug:
        return "noid", []
    try:
        await asyncio.sleep(random.uniform(0.6, 2.5))  # живой темп, не метроном
        contacts_data = await client.fetch_contacts(full_slug)
    except HirifyAutomationError as e:
        minutes = mon.register_automation_hit(e, [])
        return f"flag:{minutes}", []
    except HirifyRestrictedError:
        return "restricted", []
    except Exception as e:  # noqa: BLE001 — сеть/таймаут/5xx
        log.warning("Кнопка «контакты» (%s): %s", full_slug, e)
        return "fail", []
    mon.auth_view_spent()

    contacts = _api_contacts(contacts_data or {})
    if not contacts:
        return "empty", []
    entries = [{"kind": c.kind, "value": c.value, "display": c.display} for c in contacts]
    # только контакты: update_job_parsed с пустыми дефолтами стирал бы
    # title/company/salary — дайджесты и панели показывали бы «вакансия №…»
    db.set_job_contacts(job_id, entries)
    mon.automation_recovered()
    return "ok", entries


async def _reply_contacts(services: Services, chat_id: int, job: dict, entries: list[dict]) -> None:
    """Сообщение с контактами (после кнопки): коротко + кнопка «Написать»."""
    title = html_mod.escape(str(job.get("title") or "вакансия"))
    rows = [f"• <b>{html_mod.escape(str(e.get('display') or e.get('value') or ''))}</b>"
            for e in entries[:3] if e.get("display") or e.get("value")]
    text = f"👤 Контакты — {title}:\n" + "\n".join(rows)
    buttons = []
    for e in entries[:2]:
        value, kind = str(e.get("value") or ""), str(e.get("kind") or "")
        if kind == "username" and value:
            buttons.append(InlineKeyboardButton(text=f"✉️ @{value}", url=f"https://t.me/{value}"))
    markup = InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None
    await services.sender.send_text(chat_id, text, markup=markup)


@router.callback_query(F.data.startswith("cnt:"))
async def on_contacts_button(cb: CallbackQuery, services: Services):
    """Кнопка «Показать контакты»: один auth-запрос от человека."""
    try:
        job_id = int(str(cb.data or "").split(":", 1)[1])
    except ValueError:
        await cb.answer("Неизвестная вакансия", show_alert=True)
        return
    uid = cb.from_user.id if cb.from_user else 0
    now = time.monotonic()
    if now - _CNT_LAST.get((uid, job_id), 0.0) < _CNT_COOLDOWN_SEC:
        await cb.answer("Уже обрабатываю — подождите пару секунд")
        return
    _CNT_LAST[(uid, job_id)] = now

    outcome, entries = await fetch_contacts_for_job(job_id, services)
    if entries and outcome in ("cached", "ok"):
        await cb.answer()
        job = services.db.get_job(job_id) or {"title": ""}
        chat_id = cb.message.chat.id if cb.message else uid
        await _reply_contacts(services, chat_id, job, entries)
        return
    if outcome == "noid":
        await cb.answer("Вакансия уже не найдена в базе", show_alert=True)
    elif outcome.startswith("pause:"):
        await cb.answer(f"Лимит hirify исчерпан — пауза ≈{outcome.split(':', 1)[1]} мин, попробуйте позже", show_alert=True)
    elif outcome == "quota":
        await cb.answer("Лимит просмотров на час исчерпан — попробуйте позже", show_alert=True)
    elif outcome == "noauth":
        await cb.answer("Cookie не задан — контакты недоступны (см. /help)", show_alert=True)
    elif outcome == "nokey":
        await cb.answer("Контакты доступны только с ключом API — откройте вакансию кнопкой на карточке", show_alert=True)
    elif outcome == "off":
        await cb.answer("Доставка контактов выключена — откройте вакансию на hirify", show_alert=True)
    elif outcome == "restricted":
        await cb.answer("Контакты этой вакансии недоступны (премиум/скрыто)", show_alert=True)
    elif outcome.startswith("flag:"):
        await cb.answer(f"hirify ограничил просмотры на {outcome.split(':', 1)[1]} мин — попробуйте позже", show_alert=True)
    elif outcome in ("empty", "fail"):
        await cb.answer("Не получилось достать контакты — попробуйте позже", show_alert=True)
    else:
        await cb.answer()


# ---------------------------------------------------------------- /digest
# Дайджест последних вакансий одной карточкой: бот предлагает состав
# (предвыбраны последние 5), кнопками его можно править — и «Составить».
# Контакты — только уже материализованные в БД: новых auth-запросов нет.


@router.message(Command("digest"))
async def cmd_digest(message: Message, command: CommandObject, services: Services):
    """Дайджест последних вакансий: сначала — выбор состава кнопками."""
    if not await _ensure_private(message):
        return
    services.db.add_subscriber(
        message.chat.id, message.from_user.username if message.from_user else None
    )
    want = DIGEST_DEFAULT
    if command.args:
        try:
            want = max(1, min(DIGEST_MAX, int(command.args.split()[0])))
        except (ValueError, IndexError):
            pass
    rows = services.db.recent_jobs(DIGEST_CANDIDATES)
    if not rows:
        await message.answer(texts.DIGEST_EMPTY, parse_mode="HTML")
        return
    sel = suggest([int(r["job_id"]) for r in rows], min(want, len(rows)))
    sessions.start(message.chat.id, rows, sel)
    await message.answer(
        selection_text(rows, sel),
        reply_markup=selection_keyboard(rows, sel),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def _digest_reselect(
    cb: CallbackQuery, services: Services, st,
) -> None:
    """Перерисовать сообщение выбора после смены отметок."""
    if cb.message is None:
        return
    try:
        await cb.message.edit_text(
            selection_text(st.rows, st.sel),
            reply_markup=selection_keyboard(st.rows, st.sel),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:  # noqa: BLE001 — сообщение могли удалить: тост всё скажет
        log.debug("best-effort действие не удалось — сообщение могли удалить: тост всё скажет: %s", e)


@router.callback_query(F.data.startswith("dgt:"))
async def on_digest_toggle(cb: CallbackQuery, services: Services):
    """Кнопка-тумблер вакансии в составе дайджеста."""
    if cb.message is None or cb.message.chat.type != "private":
        await cb.answer("🔒 Дайджест работает только в личном чате", show_alert=True)
        return
    try:
        job_id = int(str(cb.data or "").split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    ok, note = sessions.toggle(cb.message.chat.id, job_id)
    if not ok:
        await cb.answer(note, show_alert=note.startswith("Сессия") or "не из этого" in note)
        return
    st = sessions.get(cb.message.chat.id)
    if st is not None:
        await _digest_reselect(cb, services, st)
    await cb.answer(note)


@router.callback_query(F.data == "dgtgo")
async def on_digest_compose(cb: CallbackQuery, services: Services):
    """«Составить дайджест»: печатаем карточку из выбранных вакансий."""
    if cb.message is None or cb.message.chat.type != "private":
        await cb.answer("🔒 Дайджест работает только в личном чате", show_alert=True)
        return
    chat_id = cb.message.chat.id
    st = sessions.get(chat_id)
    if st is None:
        await cb.answer("Сессия устарела — вызовите /digest заново", show_alert=True)
        return
    if not st.sel:
        await cb.answer("Отметьте хотя бы одну вакансию кнопками выше", show_alert=True)
        return
    rows = [r for r in st.rows if int(r["job_id"]) in st.sel]
    html, markup = render_digest(rows)
    sessions.drop(chat_id)
    try:
        await services.sender.send_text(chat_id, html, markup=markup)
    except Exception:  # noqa: BLE001 — флад-контроль/сеть: сессию придётся собрать заново
        log.warning("Дайджест: не доставился в чат %s", chat_id)
        await cb.answer("Не получилось отправить — попробуйте ещё раз", show_alert=True)
        return
    if cb.message is not None:
        try:
            await cb.message.edit_text("✅ Дайджест отправлен — см. сообщение ниже", parse_mode="HTML")
        except Exception as e:  # noqa: BLE001
            log.debug("best-effort действие не удалось: %s", e)
    await cb.answer()


@router.callback_query(F.data == "dgtrs")
async def on_digest_reset(cb: CallbackQuery, services: Services):
    """«Последние 5»: вернуть предложение бота после экспериментов."""
    if cb.message is None or cb.message.chat.type != "private":
        await cb.answer("🔒 Дайджест работает только в личном чате", show_alert=True)
        return
    st = sessions.reset(cb.message.chat.id)
    if st is None:
        await cb.answer("Сессия устарела — вызовите /digest заново", show_alert=True)
        return
    await _digest_reselect(cb, services, st)
    await cb.answer("↩️ Вернул предложение бота")


@router.callback_query(F.data == "dgtcl")
async def on_digest_cancel(cb: CallbackQuery, services: Services):
    """«Отмена»: закрываем сессию выбора и убираем клавиатуру."""
    if cb.message is not None:
        sessions.drop(cb.message.chat.id)
        try:
            await cb.message.edit_text("Дайджест отменён — /digest начать заново", parse_mode="HTML")
        except Exception as e:  # noqa: BLE001
            log.debug("best-effort действие не удалось: %s", e)
    await cb.answer()


# ------------------------------------------------- модерация канала
# Канал владельца: каждая карточка уходит в личку вместе с панелью
# «✅ Опубликовать / ❌ Отклонить»; очередь живёт в БД (payload+mod_status),
# так что раны Actions самозамещаются между доставкой и нажатием.


@router.callback_query(F.data.startswith("dgr:"))
async def on_digest_button(cb: CallbackQuery, services: Services):
    """Кнопки проекта вечернего дайджеста: в канал — только по апруву владельца.

    С 15.11 бот не постит в канал НИЧЕГО автоматически: сводка приходит
    проектом в личку (maybe_scheduled), эта кнопка — единственный путь её
    в канал. Решение живёт в БД (chandigest_*), рестарты ранов не страшны.
    """
    parts = (cb.data or "").split(":")  # dgr:<ok|no>:<дата проекта>
    if len(parts) != 3 or parts[1] not in ("ok", "no"):
        await cb.answer()
        return
    if (services.cfg.admin_chat_id and cb.from_user
            and cb.from_user.id != services.cfg.admin_chat_id):
        await cb.answer("Сводка — только для владельца бота", show_alert=True)
        return
    outcome = await resolve_digest(parts[1], parts[2], services)
    if outcome == "ok":
        await _strip_panel_keyboard(cb)
        await cb.answer("Сводка опубликована в канал")
    elif outcome == "rejected":
        await _strip_panel_keyboard(cb)
        await cb.answer("Отклонено — сводка в канал не уйдёт")
    elif outcome == "nodraft":
        await cb.answer("Сводка уже не актуальна", show_alert=True)
    elif outcome == "stale":
        await cb.answer("Панель устарела — уже предложена более свежая сводка", show_alert=True)
    elif outcome == "nochan":
        await cb.answer("Канал публикаций не задан (/setchannel)", show_alert=True)
    else:  # fail — панель остаётся, нажатие можно повторить
        await cb.answer("Не получилось отправить в канал — попробуйте ещё раз", show_alert=True)


async def _strip_panel_keyboard(cb: CallbackQuery) -> None:
    """Убрать кнопки решённой панели (превью сводки остаётся в чате)."""
    if cb.message:
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception as e:  # noqa: BLE001 — уже без кнопок / сообщение удалено
            log.debug("best-effort действие не удалось — уже без кнопок / сообщение удалено: %s", e)


async def moderation_callback_entry(cb: CallbackQuery, services: Services) -> None:
    """Общая точка входа кнопок панели модерации для ОБОИХ поллингов.

    Основной бот регистрирует её на своём роутере (on_moderation_button),
    витрина предложки (propose_bot.py) — на своём: панели модерации теперь
    приходят владельцу от бота предложки, и нажатия прилетают в ЕГО апдейты.
    Публикация/закрытие/удаление внутри веток бьёт в канал из ОСНОВНОГО
    бота (publish_job и компания используют services.sender).
    """
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    action, jid = parts[1], parts[2]
    try:
        job_id = int(jid)
    except ValueError:
        await cb.answer()
        return
    # решение принимает только владелец бота (панель приходит ему одному,
    # но и чужую кнопку гардим)
    if (services.cfg.admin_chat_id and cb.from_user
            and cb.from_user.id != services.cfg.admin_chat_id):
        await cb.answer("Модерация — только для владельца бота", show_alert=True)
        return
    if action == "ok":
        await _mod_publish(cb, job_id, services)
    elif action == "close":
        await _mod_close(cb, job_id, services)
    elif action == "del":
        await _mod_delete(cb, job_id, services)
    elif action == "no":
        await _mod_reject(cb, job_id, services)
    else:
        await cb.answer()


@router.callback_query(F.data.startswith("mod:"))
async def on_moderation_button(cb: CallbackQuery, services: Services):
    """Кнопки панели модерации: парсинг payload + гарда владельца → ветка."""
    await moderation_callback_entry(cb, services)


async def _mod_publish(cb: CallbackQuery, job_id: int, services: Services) -> None:
    """«✅ Опубликовать»: карточка в канал, панель → управление постом."""
    out = await publish_job(job_id, services)
    if out in ("ok", "already"):
        job = services.db.get_job(job_id) or {}
        title = html_mod.escape(str(job.get("title") or "вакансия"))
        if out == "ok":
            note = f"✅ Опубликовано в канал\n<b>{title}</b>"
            if int(job.get("chan_msg_id") or 0):
                note += f"\nПост №{job['chan_msg_id']}"
            # витрина мини-аппа: jobs.json уходит на GitHub Pages; фон, чтобы
            # не задерживать ответ кнопки (исход — в лог, см. gwvaki_site)
            asyncio.create_task(push_jobs_json(services.cfg, services.db))
            # подписки мини-аппа (24.12): уведомление о свежей публикации —
            # подписчикам, чьи категории/ключевые слова матчат заголовок;
            # шлём БОТОМ МИНИ-АППА (кнопка web_app оттуда же), бот конвейера
            # остаётся транспортным
            asyncio.create_task(
                notify_on_publish(services, job_id))
            # и закреплённый дайджест прежнего канала — новая вакансия
            # дописывается в закреп сразу (окно N дней, ссылки на посты)
            asyncio.create_task(
                refresh_pin_digest(services.sender.bot, services.cfg, services.db))
        else:
            note = f"☑️ Уже опубликована\n<b>{title}</b>"
        # панель управления постом (закрыть/удалить) — только для живого поста
        markup = manage_keyboard(job_id) if int(job.get("chan_msg_id") or 0) else None
        await _mod_done(cb, note, services, markup)
        await cb.answer("✅ Опубликовано" if out == "ok" else "Уже опубликована")
    elif out == "nochan":
        await cb.answer("Канал не задан: /setchannel <@имя или -100…>", show_alert=True)
    elif out == "noid":
        await cb.answer("Вакансия уже не найдена в базе", show_alert=True)
    elif out == "nopayload":
        await cb.answer("Данные карточки не сохранились — пропустите вакансию", show_alert=True)
    else:
        await cb.answer("Не получилось отправить (бот — админ канала?) — попробуйте позже", show_alert=True)


async def _mod_close(cb: CallbackQuery, job_id: int, services: Services) -> None:
    """«🔒 Закрыть»: вакансия снята с набора — в посте замочек, кнопки сняты."""
    out = await close_job(job_id, services)
    if out == "ok":
        job = services.db.get_job(job_id) or {}
        await _mod_done(cb, "🔒 Вакансия закрыта\n<b>" +
                        html_mod.escape(str(job.get("title") or "вакансия")) + "</b>", services)
        await cb.answer("🔒 Закрыта — замочек в посте, кнопки сняты")
        # витрина: в карточке появится плашка «закрыта»
        asyncio.create_task(push_jobs_json(services.cfg, services.db))
        # и закреп прежнего канала: строка вакансии получит 🔒
        asyncio.create_task(
            refresh_pin_digest(services.sender.bot, services.cfg, services.db))
    elif out == "already":
        await cb.answer("Уже закрыта/решена")
    else:
        await cb.answer("Не получилось закрыть (пост ещё жив?) — попробуйте позже", show_alert=True)


async def _mod_delete(cb: CallbackQuery, job_id: int, services: Services) -> None:
    """«🗑 Удалить»: пост из канала убран, карточки подписчиков остаются."""
    out = await delete_post(job_id, services)
    if out == "ok":
        job = services.db.get_job(job_id) or {}
        await _mod_done(cb, "🗑 Пост удалён из канала\n<b>" +
                        html_mod.escape(str(job.get("title") or "вакансия")) + "</b>", services)
        await cb.answer("🗑 Пост удалён")
        # витрина: удалённые посты из каталога исчезают
        asyncio.create_task(push_jobs_json(services.cfg, services.db))
        # и из закреплённого дайджеста прежнего канала — тоже
        asyncio.create_task(
            refresh_pin_digest(services.sender.bot, services.cfg, services.db))
    elif out == "already":
        await cb.answer("Поста уже нет")
    else:
        await cb.answer("Не получилось удалить — попробуйте позже", show_alert=True)


async def _mod_reject(cb: CallbackQuery, job_id: int, services: Services) -> None:
    """«❌ Отклонить»: в канал не уходит, решение фиксируется в БД."""
    services.db.set_mod(job_id, "no")
    job = services.db.get_job(job_id) or {}
    title = html_mod.escape(str(job.get("title") or "вакансия"))
    await _mod_done(cb, f"❌ Отклонено\n<b>{title}</b>", services)
    await cb.answer("❌ Отклонено")


async def _mod_done(cb: CallbackQuery, text: str, services: Services, markup=None) -> None:
    """Закрыть панель: убрать кнопки (или сменить на панель управления),
    оставить вердикт (сообщение могли удалить — не беда)."""
    if cb.message is None:
        return
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception as e:  # noqa: BLE001
        log.debug("best-effort действие не удалось: %s", e)


async def pending_report(chat_id: int, services: Services, sender) -> None:
    """Тело /pending: шапка-статистика + панели очереди через ПЕРЕДАННОГО
    отправителя. Основной бот вызывает с services.sender, витрина предложки
    (propose_bot.py) — со своим (панели уходят от неё, кнопки жмутся там же)."""
    rows = services.db.pending_moderation(8)
    st = services.db.moderation_stats()
    header = (
        f"🎛 <b>Модерация канала</b>\n"
        f"В очереди: <b>{st['queue']}</b> · опубликовано {st['posted']}"
        f" · закрыто {st['closed']} · отклонено {st['rejected']}\n\n"
    )
    if not rows:
        extra = "" if moderation_target(services.cfg, services.db) else (
            "\n⚠️ Канал не задан: сначала /setchannel <@имя> — бот должен быть "
            "админом канала с правом постить."
        )
        await sender.send_text(
            chat_id, header + "Очередь пуста — все решения приняты." + extra)
        return
    # Большой хвост старых вакансий: /pending показывает FIFO-верх (старые
    # первыми) — свежие панели в таком хвосте не видны. Предлагаем списание.
    stale_hint = ""
    if st["queue"] > PENDING_TRIM_HINT_MIN:
        stale_hint = (
            f"\n💡 Хвост старше 7 дней можно списать: /pendingtrim"
            f" (в очереди {st['queue']}, свежие панели тонут в старых)."
        )
    await sender.send_text(chat_id, header + stale_hint)
    for r in rows:
        await sender.send_text(
            chat_id,
            panel_text(str(r.get("title") or ""), str(r.get("company") or ""),
                       str(r.get("salary") or "")),
            markup=panel_keyboard(int(r["job_id"])),
        )


@router.message(Command("pending"))
async def cmd_pending(message: Message, services: Services):
    """Очередь модерации заново: панели со свежими кнопками."""
    if not await _ensure_private(message):
        return
    if not await _is_admin_guard(message, services):
        return
    await pending_report(message.chat.id, services, services.sender)


# Хвост очереди, при котором /pending подсказывает про /pendingtrim
PENDING_TRIM_HINT_MIN = 30
# Дефолт глубины списания /pendingtrim (дней)
PENDING_TRIM_DEFAULT_DAYS = 7


@router.message(Command("pendingtrim"))
async def cmd_pendingtrim(message: Message, command: CommandObject,
                          services: Services):
    """Списать хвост очереди модерации (вакансии старше N дней).

    Очередь копит ВСЁ, что бот доставил (конвейер модерации), и при большом
    потоке растёт быстрее владельца: 700+ позиций превращают /pending в
    витрину двухнедельной давности. Команда помечает старые queue-записи
    как «отклонено» (mod_status='no') — статистика честная, БД чистится
    ежедневным prune. Безопасно: только владелец, два шага (превью →
    кнопка), решение обратимо повторной отправкой того же текста
    (предложка) — фид-вакансии не возвращаются, но они и устарели.
    """
    if not await _ensure_private(message):
        return
    if not await _is_admin_guard(message, services):
        return
    days = PENDING_TRIM_DEFAULT_DAYS
    if command.args:
        try:
            days = max(1, min(60, int(command.args.split()[0])))
        except (ValueError, IndexError):
            await message.answer(
                "Использование: <code>/pendingtrim [дней]</code> — списать"
                " из очереди всё старше N дней (по умолчанию 7).",
                parse_mode="HTML")
            return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
        timespec="seconds")
    n = services.db.pending_older_count(cutoff)
    st = services.db.moderation_stats()
    if not n:
        await message.answer(
            f"☑️ Хвоста старше {days} дн. нет — в очереди {st['queue']},"
            " и все они свежие. Списывать нечего.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"🗑 Списать {n}", callback_data=f"trim:ok:{days}"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="trim:no:0"),
    ]])
    await message.answer(
        f"🧹 <b>Списание хвоста очереди</b>\n"
        f"Старше <b>{days}</b> дн.: <b>{n}</b> вакансий из {st['queue']}.\n"
        "Они будут помечены как «отклонено» — панели к ним больше не\n"
        "вернутся (тот же текст в предложке покажет панель заново).\n\n"
        "Списать?", parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("trim:"))
async def on_trim_button(cb: CallbackQuery, services: Services):
    """Подтверждение списания хвоста очереди (гарда владельца)."""
    if (services.cfg.admin_chat_id and cb.from_user
            and cb.from_user.id != services.cfg.admin_chat_id):
        await cb.answer("Только для владельца бота", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or parts[1] != "ok":
        await cb.answer("Отменено")
        try:
            if cb.message:
                await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:  # noqa: BLE001 — best-effort
            pass
        return
    try:
        days = max(1, min(60, int(parts[2])))
    except ValueError:
        await cb.answer()
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
        timespec="seconds")
    n = services.db.trim_pending(cutoff)
    st = services.db.moderation_stats()
    try:
        if cb.message:
            await cb.message.edit_text(
                f"🧹 Списано <b>{n}</b> вакансий старше {days} дн.\n"
                f"В очереди осталось: <b>{st['queue']}</b> — /pending",
                parse_mode="HTML", reply_markup=None)
    except Exception as e:  # noqa: BLE001 — best-effort
        log.debug("trim-панель не обновилась: %s", e)
    await cb.answer(f"Списано: {n}")


async def _is_admin_guard(message: Message, services: Services) -> bool:
    """Личка И владелец (как /pause: без ADMIN_CHAT_ID — личный бот, пускаем)."""
    if not _is_admin(services.cfg, message):
        try:
            await message.answer("🔒 Команда доступна только администратору бота.")
        except Exception as e:  # noqa: BLE001
            log.debug("best-effort действие не удалось: %s", e)
        return False
    return True


@router.channel_post()
async def on_channel_post(post: Message, services: Services):
    """Авто-привязка канала публикаций: бот уже админ — как только в канале
    появился первый пост, канал запоминается (если ещё не задан явно).

    Апдейты channel_post бот получает в каждый канал, где он админ;
    aiogram включает этот тип в getUpdates автоматически (по факту
    регистрации хендлера). Собственные посты (карточки из «✅ Опубликовать»)
    триггером не считаем.
    """
    bot_id = post.bot.id if post.bot else 0
    if post.from_user and bot_id and post.from_user.id == bot_id:
        return
    await auto_bind_channel(
        post.chat.id, post.chat.title or "", services.cfg, services.db,
        services.sender,
    )


@router.message(Command("setchannel"))
async def cmd_setchannel(message: Message, command: CommandObject, services: Services):
    """Задать/показать канал публикаций (только владелец).

    /setchannel <@имя | -100…> — включить: карточки пойдут с панелями
    модерации, «✅ Опубликовать» постит в канал. Бот должен быть админом
    канала с правом отправки сообщений.
    /setchannel off — выключить модерацию (очередь сохранится).
    """
    if not await _ensure_admin(message, services):
        return
    raw = (command.args or "").strip()
    if not raw:
        await _setchannel_show(message, services)
        return
    if raw.lower() in ("off", "none", "0"):
        services.db.set_setting("post_channel_id", "")
        await message.answer("⏸ Канал публикаций отключён — модерация выключена.\n"
                             "Очередь сохранена: /pending покажет после включения.")
        return
    chat_id = await _resolve_channel_id(raw, message)
    if chat_id is None:
        return  # ошибка разбора аргумента уже отправлена пользователю
    services.db.set_setting("post_channel_id", str(chat_id))
    await message.answer(
        f"✅ Канал публикаций: <code>{chat_id}</code>\n\n"
        "Теперь каждая новая карточка придёт с кнопками «✅ Опубликовать» /"
        " «❌ Отклонить». Пост в канале — нативный, без «Переслано от…».\n"
        "Очередь решений: /pending · выключить: /setchannel off",
        parse_mode="HTML",
    )


async def _setchannel_show(message: Message, services: Services) -> None:
    """Без аргумента: текущий канал или инструкция по включению."""
    cur = moderation_target(services.cfg, services.db)
    if cur:
        await message.answer(
            f"📡 Канал публикаций: <code>{cur}</code>\n"
            "Модерация включена — новые карточки идут с панелями.\n"
            "Сменить: /setchannel &lt;@имя&gt; · выключить: /setchannel off",
            parse_mode="HTML",
        )
    else:
        await message.answer(
            "📡 Канал публикаций не задан.\n\n"
            "1) Добавьте бота админом в канал с правом отправки сообщений\n"
            "2) /setchannel &lt;@имя канала или -100…&gt; — или просто напишите\n"
            "    что-нибудь в канале: бот привяжет его сам и пришлёт\n"
            "    уведомление\n\n"
            "После этого каждая карточка будет приходить с кнопками"
            " «✅ Опубликовать» / «❌ Отклонить», а решённые — поститься"
            " в канал нативно, без «Переслано от…».",
            parse_mode="HTML",
        )


async def _resolve_channel_id(raw: str, message: Message) -> int | None:
    """Аргумент /setchannel → числовой id канала (None — уже ответили ошибкой)."""
    if raw.lstrip("-").isdigit():
        return int(raw)
    if raw.startswith("@") and len(raw) > 1:
        try:
            chat = await message.bot.get_chat(raw)
            return chat.id
        except Exception as e:  # noqa: BLE001 — имя не резолвится
            await message.answer(
                f"❌ Не нашёл канал {html_mod.escape(raw)}: {e}\n\n"
                "Проверьте имя (и что бот уже добавлен админом) или пришлите"
                " числовой id вида -1001234567890.", parse_mode="HTML")
            return None
    await message.answer(
        "❌ Не понял аргумент. Примеры:\n"
        "<code>/setchannel @my_vacancy_channel</code>\n"
        "<code>/setchannel -1001234567890</code>\n"
        "<code>/setchannel off</code>", parse_mode="HTML")
    return None


@router.message(Command("week"))
async def cmd_week(message: Message, services: Services):
    """Недельная аналитика конвейера канала — по требованию (воскресенье
    20:00 МСК шлётся само: WEEK_REPORT_HOUR)."""
    if not await _ensure_private(message):
        return
    if not await _is_admin_guard(message, services):
        return
    from .reports import _msk_now
    await message.answer(
        render_week_report(services.db, _msk_now()),
        parse_mode="HTML", disable_web_page_preview=True,
    )


@router.message(Command("pause"))
async def cmd_pause(message: Message, services: Services):
    if not await _ensure_admin(message, services):
        return
    services.monitor.pause()
    await message.answer(texts.PAUSED)


@router.message(Command("resume"))
async def cmd_resume(message: Message, services: Services):
    if not await _ensure_admin(message, services):
        return
    services.monitor.resume()
    await message.answer(texts.RESUMED)


@router.message(Command("unsubscribe"))
async def cmd_unsub(message: Message, services: Services):
    services.db.remove_subscriber(message.chat.id)
    await message.answer(texts.UNSUBSCRIBED)


@router.message(Command("setcookie"))
async def cmd_setcookie(message: Message, command: CommandObject, services: Services):
    """Обновление cookie прямо в чате. Строка не сохраняется в логах.
    Только администратор (см. _ensure_admin): чужой cookie подменит сессию
    и рассылка пойдёт из-под чужого аккаунта.

    Работает и в режиме rest: на бесплатном пути cookie — единственный
    способ получать контакты (POST /api/vacancies/{slug}/contacts), это
    не наследие, а рабочий механизм; /setcookie обновляет его на ходу и
    заодно сбрасывает кэш XSRF-токена и алерт о протухшей сессии."""
    if not await _ensure_admin(message, services):
        return
    raw = (command.args or "").strip()
    if not raw or "=" not in raw or len(raw) < 20:
        await message.answer(
            "❌ Похоже, это не cookie. Пришлите так:\n"
            "<code>/setcookie имя1=значение1; имя2=значение2</code>\n"
            "Как скопировать — /help, шаг 2.",
            parse_mode="HTML",
        )
        return
    # Telegram съедает переносы; принимаем и многострочные варианты
    raw = raw.replace("\n", " ")
    services.client.set_cookie(raw)
    services.db.set_setting("hirify_cookie", raw)
    try:
        await message.delete()
    except Exception as e:  # noqa: BLE001
        log.debug("best-effort действие не удалось: %s", e)
    # В режиме GitHub Actions БД коммитится в (публичный) репозиторий: cookie из неё
    # вычищается перед коммитом, поэтому живёт он только в секретах репозитория
    if services.cfg.run_max_minutes > 0:
        await message.answer(texts.COOKIE_SET + "\n\n" + texts.COOKIE_SET_EPHEMERAL)
    else:
        await message.answer(texts.COOKIE_SET)


def _decode_doc(b: bytes) -> str:
    """Текст файла: utf-8 (с BOM), иначе cp1251, иначе замены символов."""
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


@router.message(F.document)
async def on_document(message: Message, services: Services):
    """Загруженное описание вакансии: файл .txt/.md → карточка во всех видах.

    «Загрузить описание» — буквально: не надо ничего копировать в сообщение.
    Только личка (в группах молчим), только текстовые файлы (картинки/PDF
    бот не читает), до 512 КБ. Дальше — тот же конвейер, что у вставленного
    текста: детект «похоже на вакансию» → сводка → три вида карточки.
    """
    if message.chat.type != "private":
        return
    doc = message.document
    name = (doc.file_name or "").lower() if doc else ""
    mime = (doc.mime_type or "") if doc else ""
    is_text_doc = bool(doc) and (
        name.endswith(_DOC_EXTS) or mime.startswith("text/") or not name
    )
    if not is_text_doc or (doc.file_size or 0) > AUTOCARD_DOC_MAX_BYTES:
        await message.answer(texts.DOC_HINT, parse_mode="HTML",
                             disable_web_page_preview=True)
        return
    data = await message.bot.download(doc)
    if data is None:
        await message.answer(texts.DOC_HINT, parse_mode="HTML",
                             disable_web_page_preview=True)
        return
    raw_bytes = data.getvalue() if hasattr(data, "getvalue") else bytes(data)
    raw = _decode_doc(raw_bytes)[:AUTOCARD_TEXT_MAX]
    if not looks_like_vacancy(raw):
        # файл прочитан, но вакансии в нём не видно — объясняем, что распознаём
        await message.answer(texts.CARD_HINT, parse_mode="HTML",
                             disable_web_page_preview=True)
        return
    v = parse_vacancy_text(raw)
    await _card_summary(message, v)
    await _send_all_formats(message.chat.id, v, services)
    await _offer_manual_publish(message, v, services)


@router.message(F.chat.type.in_({"group", "supergroup"}), F.text | F.caption)
async def group_source_post(message: Message, services: Services):
    """Чаты-источники (GROUP_SOURCES): бот-участник читает сообщения чата
    и передаёт их монитору (жёсткие фильтры: только русский + только
    удалёнка). t.me/s чаты не отдаёт — по-другому чат не прочитать.

    Бот НИКОГДА не отвечает в чате — только читает. Сообщения чатов,
    которых нет в GROUP_SOURCES, игнорируем так же молча (не спамим в
    чужих чатах).
    """
    username = (getattr(message.chat, "username", "") or "").strip().lower()
    if not username or username not in {
        f.channel.lower() for f in services.cfg.feeds if f.source == "tg_group"
    }:
        return
    text = message.text or message.caption or ""
    if not (message.message_id or 0) or not text.strip():
        return
    try:
        status = await services.monitor.process_group_message(
            username, message.message_id, text)
        if status == "sent":
            log.info("Чат-источник @%s: сообщение %d — вакансия доставлена",
                     username, message.message_id)
        elif status in ("dup", "off", "not_vacancy", "lang", "not_remote",
                        "skipped"):
            log.debug("Чат-источник @%s: сообщение %d — %s",
                      username, message.message_id, status)
    except Exception:  # noqa: BLE001 — чтение чата не должно ронять поллинг
        log.exception("Чат-источник @%s: сообщение %d не обработано",
                      username, message.message_id)


@router.message()
async def fallback(message: Message, services: Services):
    """Все прочие сообщения: в личке — авто-карточка, если текст похож на
    вакансию (вставил описание без команды — бот соберёт карточку сам),
    иначе подсказка. В группах МОЛЧИМ: бот, добавленный в группу, не должен
    отвечать на каждое сообщение чата (спам)."""
    if message.chat.type != "private":
        return
    if message.text and looks_like_vacancy(message.text):
        v = parse_vacancy_text(message.text[:4000])
        await _card_summary(message, v)
        await _send_all_formats(message.chat.id, v, services)
        await _offer_manual_publish(message, v, services)
        return
    await message.answer(texts.FALLBACK_HINT, parse_mode="HTML")


# ---------------------------------------------------------------- ошибки

@router.errors()
async def on_error(event: ErrorEvent):
    """Необработанная ошибка в хендлере: лог + честный ответ пользователю."""
    log.exception("Необработанная ошибка апдейта: %s", event.exception)
    message = event.update.message
    if message is not None:
        try:
            await message.answer(texts.ERROR_TEXT)
        except Exception as e:  # noqa: BLE001
            log.debug("best-effort действие не удалось: %s", e)
    return True
