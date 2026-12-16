"""Закреплённый пост-дайджест в прежнем канале публикаций (@Gambleworkvac).

Решение владельца 15.12.2026: вакансии публикуются в новый канал (@gwvaki),
а прежний остаётся точкой входа — в нём живёт ОДИН закреплённый пост
«все публикации за последние N дней» (по умолчанию 5, PIN_DIGEST_DAYS):

- каждая строка — вакансия со ссылкой на её пост в новом канале
  (t.me/gwvaki/<msg_id>), группировка по дням МСК, закрытые помечены 🔒;
- новые публикации дописываются сразу (крючки публикации/закрытия/
  удаления в handlers), устаревшие снимаются проходами монитора
  (maybe_scheduled, не чаще PIN_DIGEST_REFRESH_MIN);
- внизу — кнопка «Вакансии»: web_app-кнопки в каналах недоступны
  (private chats only), а url-кнопка на https-адрес сайта открывала бы
  БРАУЗЕР — поэтому диплинк t.me/<бот мини-аппа>?startapp=… (gwvaki_app_bot):
  открывает главное мини-апп бота нативно в Telegram, без промежуточных
  экранов (меню-кнопку ☰ боту ставит start_gwvaki_bot);
- пост — обычное текстовое сообщение канала: владелец-админ может
  править его руками; следующий автоспринт перепишет своим содержимым.

Механика обновлений: msg_id поста и хеш последнего записанного текста
лежат в настройках БД (переживают эстафету ранов). Хеш не совпал —
edit_message_text; пост удалён руками/бит — создаём заново и
переприкрепляем (pin замещает прежний: двух закрепов не бывает).
Пусто PIN_DIGEST_CHANNEL — всё выключено и молчит (каждый проход —
одна проверка env). Канал недоступен (права сняли) — WARNING, не
исключение: конвейер публикаций важнее витрины.
"""
from __future__ import annotations

import hashlib
import html as html_mod
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from .db import Database
from .moderation import NEW_POST_CHANNEL_NAME
from .parsing import clean_title

log = logging.getLogger("hirify.pin_digest")

E = html_mod.escape

_MSK = timezone(timedelta(hours=3))

# Заголовок поста: «каталог за окно N дней» — окно в конфиге, здесь только
# оформление (эмодзи-гамма канала: 📋 сводки, 🎲 каталог/мини-апп).
HEAD_TMPL = ("📋 <b>GW · свежие вакансии</b>\n"
             "<i>все публикации за последние {days} дн · обновлено {stamp} МСК</i>")

# Хвост: честно предупреждаем про самоочистку и куда идут новые вакансии
# (кнопка ниже ведёт в мини-апп с поиском и откликом).
FOOTER = (
    "\n\n—\n"
    "<i>Список живёт сам: новые вакансии дописываются после публикации,\n"
    f"старше окна — исчезают. Новые вакансии публикуются в {NEW_POST_CHANNEL_NAME}.</i>"
)

# Строка, когда в окне пусто (пост всё равно существует и закреплён —
# подписчик должен видеть живую точку входа, а не пустоту).

TITLE_MAX = 60
META_MAX = 40

# Настройки БД.
KEY_MSG_ID = "pindigest_msg_id"
KEY_HASH = "pindigest_hash"
KEY_REFRESH_TS = "pindigest_refreshed_at"

# Кнопка под постом: короткая — закреп читают с телефона, ширина кнопки
# на вес золота (просьба владельца 16.12: просто «Вакансии»).
PIN_BUTTON_TEXT = "Вакансии"


def _link_base() -> str:
    """Посты дайджеста живут в новом канале: t.me/<имя>/<msg_id>."""
    return f"https://t.me/{NEW_POST_CHANNEL_NAME.lstrip('@')}"


def _short(s: str, limit: int) -> str:
    s = " ".join((s or "").split())
    return s[: limit - 1].rstrip() + "…" if len(s) > limit else s


def _msk_day(iso: str) -> str:
    """posted_at из БД (ISO, UTC, 'T'- или ' '-формат) → 'дд.мм' по МСК.

    Пустая строка, если даты нет — вакансия попадёт в безымянную группу.
    """
    s = (iso or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_MSK).strftime("%d.%m")


def _day_label(day: str, today: datetime, yesterday: datetime) -> str:
    """'15.12' → «Сегодня · 15.12» / «Вчера · 14.12» / просто «15.12»."""
    if day == today.strftime("%d.%m"):
        return f"Сегодня · {day}"
    if day == yesterday.strftime("%d.%m"):
        return f"Вчера · {day}"
    return day


def _item_line(i: int, r: dict) -> str:
    """«N. [🔒] ссылка-на-пост — компания · зарплата».

    Закрытые (mod_status='closed') — с 🔒 перед заголовком: пост в канале
    уже с замочком, скрывать его из сводки было бы обманом. Удалённые в
    recent_channel_posts не попадают вовсе. Ссылка — из jobs.post_link
    («где лежит пост»): у публикаций до переезда канала ведёт в
    @Gambleworkvac, после — в @gwvaki. Поста уже нет (chan_msg_id=0,
    удалили) — заголовок без ссылки.
    """
    jid = int(r.get("job_id") or 0)
    title = _short(clean_title(str(r.get("title") or "")) or f"Вакансия #{jid}",
                   TITLE_MAX)
    meta = " · ".join(x for x in (
        _short(str(r.get("company") or "").strip(), META_MAX),
        _short(str(r.get("salary") or "").strip(), META_MAX),
    ) if x)
    msg_id = int(r.get("chan_msg_id") or 0)
    base = str(r.get("post_link") or "").strip() or _link_base()
    lock = "🔒 " if str(r.get("mod_status") or "") == "closed" else ""
    if msg_id:
        line = f'{i}. {lock}<a href="{E(base)}/{msg_id}">{E(title)}</a>'
    else:
        line = f"{i}. {lock}{E(title)}"
    if meta:
        line += f" — <i>{E(meta)}</i>"
    return line


def _digest_body(rows: list[dict], now: datetime,
                 max_items: int = 40) -> str:
    """Тело поста: дни → вакансии → хвост «…и ещё» + подвал. БЕЗ шапки со
    штампом времени: хеш считается по телу, иначе каждая правка монитора
    дёргала бы edit только ради «обновлено 03:28». Длина режется ПРИ
    сборке от лимита сообщения (4096) с запасом на шапку; потолок
    max_items — отдельный.
    """
    total = len(rows)
    if not total:
        return "Пока пусто — вакансии появятся после первых публикаций." + FOOTER

    budget = 4096 - 200 - len(FOOTER) - 80  # 200 — шапка, 80 — хвост «…и ещё»
    parts: list[str] = []
    used = 0
    shown = 0
    cur_day: Optional[str] = None
    for r in rows:
        if shown >= max_items:
            break
        day = _msk_day(str(r.get("posted_at") or ""))
        head_day = ""
        if day != cur_day:
            if day:
                label = _day_label(day, now, now - timedelta(days=1))
                head_day = f"📌 <b>{E(label)}</b>"
            cur_day = day
        item = _item_line(shown + 1, r)
        add = (2 if head_day else 1) + len(head_day) + len(item)
        if used + add > budget:
            break
        if head_day:
            if parts:
                parts.append("")  # пустая строка-отступ между днями
            parts.append(head_day)
        parts.append(item)
        used += add
        shown += 1

    if total > shown:
        parts += ["", f"…и ещё {total - shown} — в каталоге (кнопка ниже)"]
    return "\n".join(parts) + FOOTER


def render_pin_digest(rows: list[dict], days: int, now: Optional[datetime] = None,
                      max_items: int = 40) -> str:
    """Полный текст закреплённого поста: шапка со штампом + тело.

    Штамп «обновлено» — время ПОСЛЕДНЕЙ правки состава (не тикает сам:
    правки только при изменении списка, см. _digest_body). rows —
    recent_channel_posts (свежие сверху, posted+closed), группы по дню МСК.
    """
    now = now or datetime.now(_MSK)
    head = HEAD_TMPL.format(days=days, stamp=now.strftime("%d.%m, %H:%M"))
    return head + "\n\n" + _digest_body(rows, now, max_items)


def app_deeplink(cfg) -> Optional[str]:
    """Куда ведёт кнопка закрепа: диплинк t.me/<бот мини-аппа>?startapp=…

    Главное мини-апп бота (меню-кнопка ☰, ставит start_gwvaki_bot)
    открывается по такой ссылке нативно в Telegram — как из бота, без
    экрана «открыть ссылку?» и без браузера (https-адрес сайта давал
    именно браузер — жалоба владельца 16.12). startapp-значение приедет
    в мини-апп как start_param (JS его не читает, но ссылка помечена
    «открыт из закрепа»). Бот не задан — фолбэк на gwvaki_app_url (браузер:
    хуже, чем мини-апп, лучше, чем ничего); нет и его — кнопки не будет.
    """
    name = (getattr(cfg, "gwvaki_app_bot", "") or "").strip().lstrip("@")
    if name:
        return f"https://t.me/{name}?startapp=pin"
    url = (getattr(cfg, "gwvaki_app_url", "") or "").strip()
    return url if url.startswith("https://") else None


def pin_digest_keyboard(link: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    """Кнопка «Вакансии» под постом. web_app-кнопки в каналах недоступны
    (private chats only) — url-кнопка с диплинком на мини-апп бота."""
    url = (link or "").strip()
    if not url.startswith("https://"):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=PIN_BUTTON_TEXT, url=url),
    ]])


def _content_hash(text: str, link: str) -> str:
    """Хеш «текст+кнопка»: пост правится и при смене ссылки или ПОДПИСИ
    кнопки (подпись — константа кода: сменили в коде → пост обновится)."""
    return hashlib.sha256(f"{text}|{link}|{PIN_BUTTON_TEXT}".encode()).hexdigest()


async def refresh_pin_digest(bot, cfg, db: Database) -> bool:
    """Синхронизировать закреплённый пост с окном последних N дней.

    True — пост актуален (создан/отредактирован или совпал хеш). False —
    выключено (PIN_DIGEST_CHANNEL пуст) или канал недоступен; оба случая
    НЕ трогают остальной конвейер (витрина, не критический путь).
    """
    chan = (getattr(cfg, "pin_digest_channel", "") or "").strip()
    if not chan:
        return False
    days = max(1, int(getattr(cfg, "pin_digest_days", 5) or 5))
    max_items = max(1, int(getattr(cfg, "pin_digest_max_items", 40) or 40))
    link = app_deeplink(cfg)

    rows = db.recent_channel_posts(days=days)
    now = datetime.now(_MSK)
    # хеш — по ТЕЛУ без штампа времени и по кнопке: правка поста только при
    # изменении состава (новая вакансия/закрытие/удаление/снятие устаревшего)
    # или смене кнопки, а не каждую проверку монитора ради «обновлено 03:28»
    body = _digest_body(rows, now, max_items=max_items)
    markup = pin_digest_keyboard(link)
    digest = _content_hash(body, link or "")
    if db.get_setting(KEY_HASH, "") == digest:
        return True  # состав не менялся — edit не нужен
    text = HEAD_TMPL.format(days=days, stamp=now.strftime("%d.%m, %H:%M")) \
        + "\n\n" + body

    msg_id = 0
    raw = (db.get_setting(KEY_MSG_ID, "") or "").strip()
    if raw.lstrip("-").isdigit():
        msg_id = int(raw)
    if msg_id:
        try:
            await bot.edit_message_text(
                text, chat_id=chan, message_id=msg_id,
                parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=markup,
            )
            db.set_setting(KEY_HASH, digest)
            log.info("Закреплённый дайджест обновлён (пост %s): %d вакансий",
                     msg_id, len(rows))
            return True
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                # состав в посте уже тот же (например, хеш писала прошлая
                # версия кода) — просто догоняем хеш, БЕЗ пересоздания:
                # иначе получили бы дубль поста
                db.set_setting(KEY_HASH, digest)
                return True
            log.warning("Дайджест-пост %s не редактируется (%s) — создаю заново",
                        msg_id, e)
        except Exception as e:  # noqa: BLE001 — пост мог быть удалён руками
            log.warning("Дайджест-пост %s не редактируется (%s) — создаю заново",
                        msg_id, e)

    # создание нового поста (первый запуск / прежний удалён владельцем)
    try:
        m: Message = await bot.send_message(
            chan, text, parse_mode="HTML",
            disable_web_page_preview=True, disable_notification=True,
            reply_markup=markup,
        )
        db.set_setting(KEY_MSG_ID, str(m.message_id))
        db.set_setting(KEY_HASH, digest)
        try:
            await bot.pin_chat_message(chan, m.message_id,
                                       disable_notification=True)
        except Exception as e:  # noqa: BLE001 — закреп не критичен
            log.warning("Не удалось закрепить дайджест-пост: %s", e)
        log.info("Закреплённый дайджест создан в %s (пост %s): %d вакансий",
                 chan, m.message_id, len(rows))
        return True
    except Exception as e:  # noqa: BLE001 — прав нет: молча ждём
        log.warning("Дайджест-пост в %s не создан (права?): %s", chan, e)
        return False
