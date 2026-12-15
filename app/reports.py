"""Регулярные отчёты конвейера канала: дайджест дня и неделя владельцу.

1) ВЕЧЕРНИЙ ДАЙДЖЕСТ (20:00 МСК, CHAN_DIGEST_HOUR, правка 02.12 — было
   21:00): ТОЛЬКО ПРОЕКТ в личку владельца с кнопками «✅ Опубликовать в
   канал» / «❌ Не надо»: бот не постит в канал НИЧЕГО без апрува владельца
   (его правило), сводка не исключение. Карточка проекта = будущий пост (тот же
   HTML хранится в БД — кнопка переживает рестарты ранов), публикация —
   только по нажатию (resolve_digest).
   Состав — ПОЛНЫЙ календарный день по МСК [00:00, следующие 00:00): в
   «Вакансии дня — 2 декабря» попадают ВСЕ посты, вышедшие 2 декабря — без
   молчаливой обрезки (раньше SQL LIMIT выкидывал самые свежие; при 12
   постах за день дайджест терял 2 последних). Сверх листинга — честный
   хвост «…и ещё N». Кнопка «Опубликовать» собирает состав ЗАНОВО по
   нажатию: посты, вышедшие в канал позже 20:00 тем же вечером, тоже
   войдут в пост (превью в личке могло их ещё не видеть).
   Пустых сводок («за день не было вакансий») нет вовсе.
   ПРИЧИНА ПРАВКИ (01.12): дайджест пришёл «1 вакансия», хотя в канал за
   день вышло 8 — замещение ранов потеряло БД (7 постов выпали из базы);
   лечение — в workflow (сайдкар-коммиты каждые 10 мин + свежая БД при
   старте рана), здесь — полнота и честность самого дайджеста.
2) НЕДЕЛЬНАЯ АНАЛИТИКА ВЛАДЕЛЬЦУ (воскресенье 20:00 МСК, WEEK_REPORT_HOUR=0
   — выключить): посты за неделю и состояние конвейера (очередь/закрытые/
   отклонённые). Компасс содержания. Приходит ТОЛЬКО владельцу в личку.
   (Метрика откликов убрана вместе с кнопкой «Откликнуться» — решение
   владельца 13.11.)

Оба триггера проверяются в цикле монитора (не чаще прохода), маркеры
«когда отправляли последний раз» живут в БД — раны Actions самозамещаются,
значит повторной отправки после рестарта не будет. Опоздание в тот же день
догоняется (час >= порога, маркер не сегодняшнего дня): даунтайм не
оставляет день без сводки.
"""
from __future__ import annotations

import html as html_mod
import logging
import time
from datetime import datetime, timedelta, timezone

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .moderation import moderation_target, post_link_base as _link_base
from .parsing import clean_title

E = html_mod.escape
log = logging.getLogger("hirify.reports")

# Сколько вакансий влезает в вечерний дайджест одним постом (читается сверху).
# Сверх этого — честный хвост «…и ещё N» (правка 02.12: раньше SQL LIMIT
# молча выкидывал СВЕЖИЕ посты дня — при 12 постах дайджест терял 2 последних).
DIGEST_ITEMS_MAX = 20

_MSK = timezone(timedelta(hours=3))

_MONTHS_RU = ("января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря")


def _msk_now() -> datetime:
    """Текущее время по МСК (UTC+3, без переходов) — tz-осведнлённое."""
    return datetime.now(timezone.utc) + timedelta(hours=3)


def _date_ru(d: datetime) -> str:
    return f"{d.day} {_MONTHS_RU[d.month - 1]}"


# ---------------------------------------------------------------- рендеры

def channel_post_link(link_base: str, msg_id: int) -> str:
    return f"{link_base.rstrip('/')}/{int(msg_id)}"


def _day_bounds_utc_iso(day_iso: str) -> tuple[str, str]:
    """Границы ПОЛНЫХ календарных суток по МСК в UTC ISO: [00:00, след. 00:00).

    Правка 02.12: окно дайджеста — весь день до конца (не до момента сводки):
    посты, вышедшие в канал позже 20:00 тем же вечером, догоняются
    пересборкой состава по нажатию «Опубликовать» (resolve_digest).
    Верхняя граница полуоткрыта: посты следующих суток в этот день не попадают.
    """
    start = datetime.strptime(day_iso, "%Y-%m-%d").replace(tzinfo=_MSK)
    return (
        start.astimezone(timezone.utc).isoformat(timespec="seconds"),
        (start + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds"),
    )


def build_day_digest(db, day_iso: str) -> tuple[list[dict], int]:
    """Активные посты календарного дня МСК: (первые DIGEST_ITEMS_MAX, всего).

    Выборка — БЕЗ лимита (db.posted_between): обрезка только на показ,
    с честным хвостом «…и ещё N» — ни один пост дня не теряется молча.
    """
    since, until = _day_bounds_utc_iso(day_iso)
    rows = db.posted_between(since, until)
    return rows[:DIGEST_ITEMS_MAX], len(rows)


def render_channel_digest(rows: list[dict], link_base: str, day_msk: datetime,
                         total: int | None = None) -> str:
    """Карточка вечернего дайджеста канала: заголовок-ссылка на каждый пост.
    rows — активные посты дня (уже с обрезкой до DIGEST_ITEMS_MAX); total —
    сколько их всего за день (None → len(rows)). Если total больше листинга —
    честный хвост «…и ещё N», без молчаливой потери. Порядок старые→новые
    (как читается канал за день). Ссылки на посты работают и в публичном
    канале (t.me/<имя>/<id>), и в приватном (t.me/c/<внутренний id>/<id> —
    открывается у подписчиков).
    """
    if total is None:
        total = len(rows)
    head = f"📋 <b>Вакансии дня</b> — {_date_ru(day_msk)}\n"
    if not rows:
        return head + "\nСегодня новых вакансий не было — загляните завтра."
    items = rows[:DIGEST_ITEMS_MAX]
    lines = []
    for i, r in enumerate(items, start=1):
        title = E(clean_title(str(r.get("title") or "")) or "вакансия")
        meta = " · ".join(x for x in (
            str(r.get("company") or "").strip(),
            str(r.get("salary") or "").strip(),
        ) if x)
        line = f"{i}. <a href=\"{channel_post_link(link_base, int(r['chan_msg_id']))}\">{title}</a>"
        if meta:
            line += f" — <i>{E(meta)}</i>"
        lines.append(line)
    if total > len(items):
        lines.append(f"…и ещё {total - len(items)} — все посты в канале")
    return head + "\n" + "\n".join(lines)


def render_week_report(db, now_msk: datetime) -> str:
    """Недельная сводка конвейера канала — в личку владельцу."""
    since = (now_msk - timedelta(days=7)).astimezone(timezone.utc).isoformat(timespec="seconds")
    posts = db.posted_count_since(since)
    st = db.moderation_stats()
    end = _date_ru(now_msk)
    start = _date_ru(now_msk - timedelta(days=6))
    out = [f"📊 <b>Неделя канала</b> — {start}…{end}\n"]
    out.append(f"Постов в канале: <b>{posts}</b>")
    out.append(
        f"\nВсего по конвейеру: опубликовано {st['posted']} · закрыто {st['closed']}"
        f" · отклонено {st['rejected']} · в очереди {st['queue']}"
    )
    return "\n".join(out)


# ---------------------------------------------------------------- расписание


def digest_keyboard(day: str) -> InlineKeyboardMarkup:
    """Панель проекта дайджеста: публикация в канал — только по этой кнопке
    (решение владельца 15.11: бот не постит в канал без апрува)."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Опубликовать в канал", callback_data=f"dgr:ok:{day}"),
        InlineKeyboardButton(text="❌ Не надо", callback_data=f"dgr:no:{day}"),
    ]])


def _drop_digest_draft(db) -> None:
    """Решение по дайджесту принято — проект из БД убираем.

    Окно сводки — календарный день МСК, поэтому посты решённого проекта
    завтра и так не повторятся: ничего «закрывать» не нужно (раньше здесь
    двигался chandigest_since — из-за него необработанный проект тащил
    в следующую сводку посты прошлых дней).
    """
    db.set_setting("chandigest_draft", "")
    db.set_setting("chandigest_draft_date", "")


async def resolve_digest(action: str, day: str, services) -> str:
    """Кнопки проекта дайджеста («Опубликовать» / «Не надо») — ядро без aiogram.

    Исходы:
    'ok'       — пост в канале вышел (окно закрыто, проект снят);
    'rejected' — отклонено: в канал не уходит, окно закрыто (завтра эти
                 посты в сводку не вернутся);
    'nodraft'  — проекта нет (уже решён/утрачен) — панель ни к чему;
    'stale'    — панель от другой даты: уже предложена более свежая сводка;
    'nochan'   — канал не задан (/setchannel);
    'fail'     — Telegram не принял пост (бот не админ? сеть?) — панель
                 остаётся, можно нажать снова.

    Правка 02.12: «Опубликовать» собирает состав ЗАНОВО из БД — в пост
    попадают и вакансии, опубликованные в канал ПОСЛЕ ухода проекта тем же
    вечером (в 20:00 превью их ещё не видело). День тот же (draft_day):
    посты следующих суток в этот дайджест не попадают. День пуст — уходит
    сохранённый проект, как в превью.
    """
    db, cfg = services.db, services.cfg
    draft = db.get_setting("chandigest_draft", "")
    draft_day = db.get_setting("chandigest_draft_date", "")
    if not draft or not draft_day:
        return "nodraft"
    if day != draft_day:
        return "stale"
    if action == "no":
        _drop_digest_draft(db)
        return "rejected"
    target = moderation_target(cfg, db)
    if not target:
        return "nochan"
    shown, total = build_day_digest(db, draft_day)
    html = draft
    if total:
        try:
            html = render_channel_digest(
                shown, await _link_base(services.sender.bot, target),
                datetime.strptime(draft_day, "%Y-%m-%d").replace(tzinfo=_MSK),
                total=total,
            )
        except Exception:  # noqa: BLE001 — пересборка не удалась — уйдёт сохранённый проект
            html = draft
    try:
        await services.sender.send_text(target, html)
    except Exception as e:  # noqa: BLE001 — пост не ушёл: панель остаётся для повтора
        log.warning("Публикация дайджеста в канал %s не прошла: %s", target, e)
        return "fail"
    _drop_digest_draft(db)
    return "ok"


async def maybe_scheduled(cfg, db, sender) -> None:
    """Точка входа из цикла монитора: дайджест дня + недельный отчёт.

    Вызывается каждый проход — дешёвая проверка «час >= порога и маркер
    не сегодняшний» в БД. Отправка — одним сообщением; сбой НЕ роняет цикл
    и не двигает маркер (следующий проход попробует снова).
    """
    msk = _msk_now()
    target = moderation_target(cfg, db)

    # --- закреплённый дайджест прежнего канала (@Gambleworkvac): устаревшие
    # вакансии должны исчезать и БЕЗ новых публикаций — прогоняем окно
    # не чаще PIN_DIGEST_REFRESH_MIN (хеш внутри отсекает пустые правки;
    # маркер ставим ДО прогона, чтобы сбой не долбил каждым проходом)
    if cfg.pin_digest_channel and cfg.pin_digest_refresh_min > 0:
        last = float(db.get_setting("pindigest_refreshed_at", "0") or 0)
        if time.time() - last >= cfg.pin_digest_refresh_min * 60:
            db.set_setting("pindigest_refreshed_at", f"{time.time():.0f}")
            from .pin_digest import refresh_pin_digest  # локально — без цикла
            try:
                await refresh_pin_digest(sender.bot, cfg, db)
            except Exception as e:  # noqa: BLE001 — витрина, не цикл
                log.warning("Спринт закреплённого дайджеста не прошёл: %s", e)

    # --- вечерний дайджест (20:00 МСК): ПРОЕКТ владельцу, в канал — по кнопке.
    # Состав — ПОЛНЫЕ сутки: всё, что опубликовано в канал сегодня (даже
    # позже 20:00 — догонится пересборкой по нажатию «Опубликовать»).
    if target and cfg.chan_digest_hour > 0 and msk.hour >= cfg.chan_digest_hour:
        today = msk.date().isoformat()
        if db.get_setting("chandigest_date", "") != today:
            shown, total = build_day_digest(db, today)
            if not total:
                # постить нечего: пустого «сводки дня» в канал не будет вовсе.
                # Маркер дня НЕ ставим — появится пост, предложим тем же вечером
                log.debug("Дайджест: активных постов за %s нет — проект не формирую", today)
            elif not cfg.admin_chat_id:
                # некому апрувить: в канал молча не постим (правило владельца)
                log.debug("Дайджест: ADMIN_CHAT_ID не задан — без проекта")
            else:
                try:
                    html = render_channel_digest(
                        shown, await _link_base(sender.bot, target), msk, total=total)
                    # проект в БД переживает рестарты ранов: кнопка достанет
                    # его и после замещения, ровно как отправлено в превью
                    db.set_setting("chandigest_draft", html)
                    db.set_setting("chandigest_draft_date", today)
                    proposal = (
                        "🎛 <b>Проект вечернего дайджеста</b> — таким его увидит канал.\n"
                        "Публикация — только по вашей кнопке. По нажатию соберу\n"
                        "состав заново: вакансии, опубликованные позже сегодня,\n"
                        "тоже войдут в пост.\n\n" + html
                    )
                    await sender.send_text(
                        cfg.admin_chat_id, proposal, markup=digest_keyboard(today),
                    )
                    db.set_setting("chandigest_date", today)
                    log.info("Проект вечернего дайджеста ушёл владельцу: %d из %d позиций "
                             "(публикация — по кнопке)", len(shown), total)
                except Exception as e:  # noqa: BLE001 — маркер не двигаем: попробуем в следующий проход
                    log.warning("Проект дайджеста не ушёл: %s", e)

    # --- недельная аналитика владельцу (воскресенье)
    if (cfg.week_report_hour > 0 and cfg.admin_chat_id
            and msk.weekday() == 6 and msk.hour >= cfg.week_report_hour):
        iso = msk.isocalendar()
        week = f"{iso.year}-W{iso.week}"
        if db.get_setting("weekreport_week", "") != week:
            try:
                await sender.send_text(cfg.admin_chat_id, render_week_report(db, msk))
                db.set_setting("weekreport_week", week)
                log.info("Недельный отчёт конвейера ушёл владельцу")
            except Exception as e:  # noqa: BLE001 — попробуем в следующий проход того же дня
                log.warning("Недельный отчёт не ушёл: %s", e)
