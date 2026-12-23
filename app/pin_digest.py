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
- КОНТРАКТ ВЛАДЕНИЯ (правка 16.12, после жалобы «автообновление затирает
  мои ручные правки»): владелец владеет ВСЕМ текстом поста, кроме списка
  вакансий; бот при обновлении читает ЖИВОЙ текст поста (тихий форвард в
  админ-чат с мгновенным удалением: Bot API не умеет читать сообщение по
  id, а forward_message возвращает полный текст) и вклеивает в него только
  свежий список — шапка/подвал/удалённый хвост «…и ещё» владельца
  сохраняются. Список — строки «📌 день», «N. вакансия», «…и ещё»,
  «Пока пусто»: их бот перезаписывает, остальное не трогает.

Механика обновлений: msg_id поста и хеш последнего записанного состава
лежат в настройках БД (переживают эстафету ранов). Хеш не совпал —
edit_message_text (вклейка списка в живой текст, фолбэк на полный шаблон:
нет админ-чата/форвард не прошёл/маркеры списка не найдены/не влезло);
пост удалён руками/бит — создаём заново и переприкрепляем (pin замещает
прежний: двух закрепов не бывает). Хеш совпал — пост ВООБЩЕ не трогаем:
ручные правки владельца живут, пока состав не меняется.
Пусто PIN_DIGEST_CHANNEL — всё выключено и молчит (каждый проход —
одна проверка env). Канал недоступен (права сняли) — WARNING, не
исключение: конвейер публикаций важнее витрины.

СЕРИАЛИЗАЦИЯ (правка 23.12, инцидент «закреп отстал на 4 вакансии»):
обновления закрепа запускаются СТРЕЛКАМИ после каждой публикации
(asyncio.create_task в handlers/_mod_*) — при вале публикаций задачи
идут ПАРАЛЛЕЛЬНО. Гонка на живом ране 23.12: параллельные задачи
дважды упали на edit (форвард-чтение живого текста у каждого своё,
копии удаляются конкурентно) → «пост бит» → каждая создала СВОЙ новый
пост-дайджест (в канале появились фантомные посты, msg_id в БД уехал
с реального 274 на несуществующий 311), а хеш записался от состава,
которого в закрепе НЕТ — бот замолчал навсегда: правит несуществующий
пост. Лечение: (1) модульный asyncio.Lock — refresh_pin_digest строго
последователен в пределах рана (хук ждёт, потом видит уже свежий хеш
и уходит молча); (2) пересоздание поста ВСЕГДА с pin_chat_message и
подтверждением (см. _create_pin_post): создали — закрепили — msg_id в
БД; (3) edit-«fail» перед пересозданием не верит msg_id слепо: если
пост реально существует, но edit падает по другой причине (флад),
лучше НЕ плодить фантомы — пересоздаём только когда пост не читается
вообще (Post not found/форвард не прошёл), иначе честно ждём следующего
прохода; (4) пересоздание только одно на вызов.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as html_mod
import logging
import re
import weakref
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from .db import Database
from .moderation import NEW_POST_CHANNEL_NAME
from .parsing import clean_title

log = logging.getLogger("hirify.pin_digest")

E = html_mod.escape

# Сериализация обновлений закрепа (правка 23.12): хуки после публикаций
# гонят refresh_pin_digest параллельно (asyncio.create_task), а при вале
# публикаций параллельные edit/forward порождали фантомные посты (см.
# докстринг модуля). Лок живёт НА ТЕКУЩИЙ event loop (в проде он один
# на процесс — обновления строго подряд; второй пришедший хук под локом
# перечитает уже свежий хеш и уйдёт молча). WeakKeyDictionary: loop умер
# (asyncio.run в тестах) — лок уходит с ним, новый loop — новый лок,
# без «attached to a different loop».
_LOCKS = weakref.WeakKeyDictionary()


def _lock_for_current_loop() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[loop] = lock
    return lock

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
EMPTY_TEXT = "Пока пусто — вакансии появятся после первых публикаций."

# Маркер строки списка вакансий в ЖИВОМ тексте поста: «📌 день», «N. …»,
# «…и ещё», «Пока пусто» — от первой до последней такой строки список
# перезаписывается ботом; что до/после — территория владельца. Не
# начинайте свои строки в шапке/подвале с «N. » или «📌» — бот примет
# их за список.
LIST_MARK = re.compile(r"^(?:📌|\d+\.\s|…и ещё|Пока пусто)")

# «обновлено 16.12, 00:38» в шапке (владелец мог переписать разделители —
# ловим и «16.12 в 00:38»): штамп — информация бота, строка — владельца.
_STAMP_RE = re.compile(
    r"(обновлено\s+)(\d{1,2}\.\d{2}[^\d]{0,4}\d{1,2}:\d{2})", re.IGNORECASE)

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


def _digest_list(rows: list[dict], now: datetime,
                 max_items: int = 40) -> str:
    """Только СПИСОК вакансий: дни → строки → хвост «…и ещё». БЕЗ шапки
    и подвала: это единственная часть поста, которой владеет бот (см.
    контракт владения в докстринге модуля) — она же вклеивается в живой
    текст владельца через _merge_pin_text. Длина режется ПРИ сборке от
    лимита сообщения (4096) с запасом на шапку/подвал/хвост; потолок
    max_items — отдельный.
    """
    total = len(rows)
    if not total:
        return EMPTY_TEXT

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
    return "\n".join(parts)


def _digest_body(rows: list[dict], now: datetime,
                 max_items: int = 40) -> str:
    """Тело поста: список + подвал (база хеша и полного шаблона)."""
    return _digest_list(rows, now, max_items) + FOOTER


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


def _merge_pin_text(live: str, fresh_list: str) -> Optional[str]:
    """Вклеить свежий список в ЖИВОЙ текст поста, сохранив вёрстку
    владельца (шапку, подвал, удалённые строки) — контракта владения.

    Список в живом тексте = строки от первой до последней с маркером
    LIST_MARK («📌 день» / «N. вакансия» / «…и ещё» / «Пока пусто»);
    что до и после — переносится в новый пост как есть. Хвост «…и ещё»
    уважает решение владельца: в живом посте его нет (удалили руками) —
    не возвращаем. Маркеры не найдены — None: вёрстку переработали
    настолько, что вклейка ненадёжна (вызывающий пишет полный шаблон).
    """
    lines = live.split("\n")
    marks = [i for i, ln in enumerate(lines) if LIST_MARK.match(ln)]
    if not marks:
        return None
    fresh = fresh_list.split("\n")
    if (any(ln.startswith("…и ещё") for ln in fresh)
            and not any(ln.startswith("…и ещё") for ln in lines)):
        while fresh and fresh[-1] == "":      # пустые перед хвостом
            fresh.pop()
        if fresh and fresh[-1].startswith("…и ещё"):
            fresh.pop()
        if fresh and fresh[-1] == "":
            fresh.pop()
    return "\n".join(lines[:marks[0]] + fresh + lines[marks[-1] + 1:])


def _restamp(text: str, now: datetime) -> str:
    """Освежить «обновлено …» в сохранённой шапке владельца. Строку он
    мог переписать или удалить — нет совпадения, нет и обновления."""
    return _STAMP_RE.sub(
        lambda m: m.group(1) + now.strftime("%d.%m, %H:%M"), text, count=1)


async def _read_post_text(bot, cfg, chan: str, msg_id: int) -> Optional[str]:
    """Прочитать ЖИВОЙ текст поста-дайджеста (с ручными правками владельца).

    Bot API не умеет читать сообщение по id, но forward_message возвращает
    ПОЛНЫЙ Message: тихий (disable_notification) форвард поста в админ-чат,
    html_text — тот же HTML, что мы пишем сами, копия удаляется сразу.
    Не задан админ-чат / форвард не прошёл — None: вызывающий честно
    перепишет пост полным шаблоном (лучше потерять вёрстку, чем список).
    """
    admin = int(getattr(cfg, "admin_chat_id", 0) or 0)
    if not admin:
        log.warning("ADMIN_CHAT_ID не задан: живой текст дайджеста не "
                    "прочитать — обновление перепишет вёрстку владельца")
        return None
    fwd = None
    try:
        fwd = await bot.forward_message(
            chat_id=admin, from_chat_id=chan, message_id=msg_id,
            disable_notification=True)
        text = fwd.html_text if fwd.text else None
        if text is None:
            log.warning("Пост %s без текста (медиа?) — читаем как пустой", msg_id)
        return text
    except Exception as e:  # noqa: BLE001 — чтение витрины не критично
        log.warning("Живой текст дайджест-поста %s не прочитан (%s) — "
                    "обновление перепишет вёрстку владельца", msg_id, e)
        return None
    finally:
        if fwd is not None:
            try:
                await bot.delete_message(admin, fwd.message_id)
            except Exception:  # noqa: BLE001 — копия могла сама исчезнуть
                pass


async def _edit_pin_post(bot, chan: str, msg_id: int, text: str,
                         markup) -> str:
    """edit_message_text поста дайджеста → 'ok' / 'not_modified' /
    'too_long' / 'not_found' / 'fail'.

    'not_found' — поста в канале НЕТ (удалён/фантомный msg_id из гонки):
    можно пересоздавать. 'fail' — пост, вероятно, жив (флад/сеть/права),
    пересоздавать НЕЛЬЗЯ: плодили бы фантомы при каждом чихе.
    """
    try:
        await bot.edit_message_text(
            text, chat_id=chan, message_id=msg_id,
            parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=markup,
        )
        return "ok"
    except TelegramBadRequest as e:
        s = str(e).lower()
        if "message is not modified" in s:
            return "not_modified"
        if "too long" in s:
            return "too_long"
        if "not found" in s or "message to edit not found" in s:
            return "not_found"
        log.warning("Дайджест-пост %s не редактируется (%s) — попробую "
                    "ещё раз в следующий проход", msg_id, e)
        return "fail"
    except Exception as e:  # noqa: BLE001 — сеть/флад: пост мог быть жив
        log.warning("Дайджест-пост %s не редактируется (%s) — попробую "
                    "ещё раз в следующий проход", msg_id, e)
        return "fail"


async def _create_pin_post(bot, cfg, chan: str, text: str,
                           markup) -> Optional[int]:
    """Отправить НОВЫЙ пост-дайджест и ПРИКРЕПИТЬ его. None — не вышло.

    Правка 23.12: создание всегда завершается pin_chat_message — старый
    код относил закреп некритично (WARNING и всё), из-за чего при падении
    пина в канале оставался СТАРЫЙ закреп, а БД уже хранила msg_id нового
    «сироты»: бот молча правил незакреплённый пост, читатель — не видел.
    Пин не удался — пост удаляем и возвращаем None: лучше один холостой
    цикл, чем рассинхрон «что в БД» vs «что видит читатель». msg_id
    пишем в БД ТОЛЬКО от успешно закреплённого поста.
    """
    try:
        m: Message = await bot.send_message(
            chan, text, parse_mode="HTML",
            disable_web_page_preview=True, disable_notification=True,
            reply_markup=markup,
        )
    except Exception as e:  # noqa: BLE001 — прав нет: молча ждём
        log.warning("Дайджест-пост в %s не создан (права?): %s", chan, e)
        return None
    try:
        await bot.pin_chat_message(chan, m.message_id,
                                   disable_notification=True)
        return m.message_id
    except Exception as e:  # noqa: BLE001 — без закрепа пост — сирота
        log.warning("Новый дайджест-пост %s не закреплён (%s) — удаляю "
                    "и повторю в следующий проход", m.message_id, e)
        try:
            await bot.delete_message(chan, m.message_id)
        except Exception:  # noqa: BLE001 — уже ушёл
            pass
        return None


async def refresh_pin_digest(bot, cfg, db: Database) -> bool:
    """Синхронизировать закреплённый пост с окном последних N дней.

    СТРОГО ПОСЛЕДОВАТЕЛЬНО (лок на процесс, правка 23.12): хуки после
    публикаций запускают refresh параллельно — гонка порождала фантомные
    посты. Под локом хеш ПЕРЕЧИТЫВАЕТСЯ: задача, пришедшая второй, видит
    уже свежий хеш от первой и уходит без единого обращения к Telegram.

    Каскад: (1) прочитать живой текст и вклеить в него только свежий
    список — ручные правки владельца переживают; (2) полный шаблон —
    нет админ-чата/форварда/маркеров списка или вёрстка не влезла;
    (3) пост не найден (удалён руками/фантомный msg_id) — создать заново
    и переприкрепить. edit 'fail' (флад/сеть) — НЕ пересоздание: ждём.

    True — пост актуален. False — выключено (PIN_DIGEST_CHANNEL пуст)
    или канал недоступен; оба случая НЕ трогают остальной конвейер.
    """
    chan = (getattr(cfg, "pin_digest_channel", "") or "").strip()
    if not chan:
        return False
    days = max(1, int(getattr(cfg, "pin_digest_days", 5) or 5))
    max_items = max(1, int(getattr(cfg, "pin_digest_max_items", 40) or 40))
    link = app_deeplink(cfg)

    async with _lock_for_current_loop():
        rows = db.recent_channel_posts(days=days)
        now = datetime.now(_MSK)
        # хеш — по ТЕЛУ без штампа времени и по кнопке: правка поста только при
        # изменении состава (новая вакансия/закрытие/удаление/снятие устаревшего)
        # или смене кнопки, а не каждую проверку монитора ради «обновлено 03:28»
        fresh_list = _digest_list(rows, now, max_items=max_items)
        body = fresh_list + FOOTER
        markup = pin_digest_keyboard(link)
        digest = _content_hash(body, link or "")
        if db.get_setting(KEY_HASH, "") == digest:
            return True  # состав не менялся — пост вообще не трогаем:
            # ручные правки владельца живут, пока список не меняется
        text = HEAD_TMPL.format(days=days, stamp=now.strftime("%d.%m, %H:%M")) \
            + "\n\n" + body

        msg_id = 0
        raw = (db.get_setting(KEY_MSG_ID, "") or "").strip()
        if raw.lstrip("-").isdigit():
            msg_id = int(raw)
        if msg_id:
            need_tpl = True  # полный шаблон, если вклейка не удалась?
            live = await _read_post_text(bot, cfg, chan, msg_id)
            if live is not None:
                merged = _merge_pin_text(live, fresh_list)
                if merged is not None:
                    res = await _edit_pin_post(bot, chan, msg_id,
                                               _restamp(merged, now), markup)
                    if res in ("ok", "not_modified"):
                        # not_modified: состав в посте уже тот же (например, хеш
                        # писала прошлая версия кода) — просто догоняем хеш,
                        # БЕЗ пересоздания: иначе получили бы дубль поста
                        db.set_setting(KEY_HASH, digest)
                        log.info("Дайджест-пост %s обновлён с сохранением вёрстки "
                                 "владельца: %d вакансий", msg_id, len(rows))
                        return True
                    if res == "too_long":
                        log.warning("Вёрстка владельца в посте %s не влезла в "
                                    "лимит 4096 — пишу стандартный шаблон", msg_id)
                    elif res == "not_found":
                        # поста нет (удалён руками или фантомный msg_id из
                        # прошлой гонки) — пересоздание ниже; шаблон не звать
                        need_tpl = False
                    else:  # 'fail' — пост, вероятно, ЖИВ, edit упал (флад/сеть):
                        # НЕ пересоздаём (иначе фантомы) — следующий проход догонит
                        return False
                else:
                    log.warning("В посте %s не найден список вакансий (владелец "
                                "переработал вёрстку?) — пишу стандартный шаблон",
                                msg_id)
            else:
                # живой текст не прочитан (нет админ-чата/форвард упал) —
                # пост МОЖЕТ быть жив: полный шаблон через edit, не пересоздание
                pass
            if need_tpl:
                res = await _edit_pin_post(bot, chan, msg_id, text, markup)
                if res in ("ok", "not_modified"):
                    db.set_setting(KEY_HASH, digest)
                    log.info("Закреплённый дайджест обновлён (пост %s): "
                             "%d вакансий", msg_id, len(rows))
                    return True
                if res == "not_found":
                    need_tpl = False  # к пересозданию ниже
                else:
                    return False  # 'fail'/'too_long' на полном шаблоне — ждём

        # создание нового поста: прошлый удалён руками / фантомный msg_id /
        # первый запуск. Пин обязателен (см. _create_pin_post): без закрепа
        # пост-сирота не записывается в БД.
        new_id = await _create_pin_post(bot, cfg, chan, text, markup)
        if new_id is None:
            return False  # не создался/не закрепился — повторит следующий проход
        db.set_setting(KEY_MSG_ID, str(new_id))
        db.set_setting(KEY_HASH, digest)
        log.info("Закреплённый дайджест создан в %s (пост %s): %d вакансий",
                 chan, new_id, len(rows))
        return True
