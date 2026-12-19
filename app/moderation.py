"""Модерация публикаций: карточки вакансий → решение владельца → пост в канал.

Конвейер (канал владельца — «конвейер контента», новая роль бота с 13.11):
1) каждая доставленная админу вакансия ОДНОВРЕМЕННО ставится в очередь
   модерации: в БД пишется полный payload карточки (модерация переживает
   самозамещение ранов Actions), а админу приходит компактная панель с
   кнопками «✅ Опубликовать» / «❌ Отклонить»;
2) «Опубликовать» — карточка отправляется в канал нативным постом тем же
   конвейером (sender.send_vacancy), ВСЕГДА КЛАССИКОЙ (текст): такой пост
   потом правит «🔒 Закрыть» через editMessageText, который rich/виджеты
   редактировать не умеет. Карточка ЧИСТАЯ — как в рассылке:
   без футера-источника и хештегов, единственная кнопка — «Написать
   рекрутеру» (воронки «Откликнуться» в личку бота больше нет — решение
   владельца 13.11). Запоминаются id поста и время (posted_at, chan_msg_id);
3) после публикации панель решения сменяется панелью управления:
   «🔒 Закрыть» (правит пост: замочек, кнопки сняты) и
   «🗑 Удалить пост»;
4) очередь и решения живут в БД (jobs.mod_status): /pending показывает
   нерешённые панели заново после любого рестарта;
5) РУЧНЫЕ вакансии (владелец прислал описание сам — текстом, /card или
   файлом .txt/.md) с 15.11 идут тем же конвейером: offer_manual_
   moderation ставит карточку в очередь — «✅ Опубликовать» постит её
   в канал, как вакансии из фида.
6) ПРЕДЛОЖКА (12.12): вакансию боту может прислать в личку ЛЮБОЙ
   человек (текст, /card, .txt/.md). Раньше чужие предложения тихо
   выбрасывались (outcome «foreign») — вакансии не доходили до
   модерации вовсе. Теперь карточка чужой вакансии уходит владельцу
   (строкой ниже — кто предложил), встаёт в ту же очередь, а автор
   получает вежливый ответ. Антиспам: не больше PROPOSE_MAX_PER_DAY
   предложений в сутки от одного автора (счётчик в БД — переживает
   перезапуски ранов).

Канал публикации задаётся /setchannel <@имя | -100…> (админ; хранится в БД)
или POST_CHANNEL_ID в окружении. Если бот уже добавлен в канал админом,
канал привяжется и САМ — по первому посту в нём (auto_bind_channel:
апдейты channel_post приходят боту-админу). Модерация включается, когда
заданы И канал, И ADMIN_CHAT_ID: панель приходит в личный чат владельца.
"""
from __future__ import annotations

import html as html_mod
import json
import logging
import time

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .cards import render_classic_html
from .parsing import (
    clean_title, repair_counter_title, repair_stamp_title,
    vacancy_from_payload, vacancy_to_payload,
)

# Services НЕ импортируем на уровне модуля: services.py тянет monitor.py,
# а monitor.py импортирует нас (цикл). Аннотация строкой под from __future__.

E = html_mod.escape
log = logging.getLogger("hirify.moderation")


def moderation_target(cfg, db) -> int | None:
    """Куда публиковать: настройка из БД (команда /setchannel) перекрывает
    POST_CHANNEL_ID из окружения. None — канал не задан, модерация выключена."""
    raw = (db.get_setting("post_channel_id", "") or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return cfg.post_channel_id or None


def moderation_active(cfg, db) -> bool:
    """Панели шлём только когда есть и канал, и чат владельца."""
    return bool(moderation_target(cfg, db) and cfg.admin_chat_id)


async def auto_bind_channel(chat_id: int, title: str, cfg, db, sender) -> bool:
    """Авто-привязка канала публикаций — бот уже добавлен админом.

    Апдейты channel_post приходят боту в КАЖДЫЙ канал, где он админ: первый
    пост в ещё не привязанном канале запоминает его (настройка в БД) и
    уведомляет владельца. Явно заданный канал (/setchannel или
    POST_CHANNEL_ID) подменять нельзя — защита от случайного канала.
    Возвращает True, если привязка произошла.
    """
    if moderation_target(cfg, db):
        return False
    db.set_setting("post_channel_id", str(chat_id))
    log.info("Канал публикаций привязан автоматически: %s (%s)", title, chat_id)
    if cfg.admin_chat_id:
        shown = title.strip() or str(chat_id)
        try:
            await sender.send_text(
                cfg.admin_chat_id,
                f"📡 Канал публикаций привязан автоматически: <b>{E(shown)}</b>\n\n"
                "Каждая новая карточка теперь приходит с кнопками"
                " «✅ Опубликовать» / «❌ Отклонить», а «✅ Опубликовать» —"
                " постит её в этот канал нативным постом.\n"
                "Очередь решений: /pending · не тот канал? /setchannel &lt;@имя&gt;"
                " · выключить: /setchannel off",
            )
        except Exception as e:  # noqa: BLE001 — уведомление не критично
            log.warning("Уведомление о привязке канала %s не ушло: %s", chat_id, e)
    return True


# ------------------------------------------- переезд канала публикаций

# Решение владельца 15.12.2026: лента вакансий переезжает с @Gambleworkvac
# на новый @gwvaki («GW | Вакансии»), старый канал остаётся точкой входа.
# Привязка хранится в БД (post_channel_id) и перекрывает POST_CHANNEL_ID:
# правка файла БД в репо эстафету ранов не переживает (замещённый ран
# допушивает свою копию поверх), а /setchannel доступен только владельцу
# в чате. Поэтому переключаемся на СТАРТЕ: один раз (маркер в settings),
# get_chat'ом бота — он уже добавлен админом @gwvaki с правом публикации.
OLD_POST_CHANNEL_ID = -1004316610491  # @Gambleworkvac — прежний канал
NEW_POST_CHANNEL_NAME = "@gwvaki"  # «GW | Вакансии» — новый канал
POST_CHANNEL_MIGRATION_KEY = "post_channel_gwvaki_migrated"


async def post_link_base(bot, chat_id: int) -> str:
    """База ссылок на посты канала: у публичного — t.me/<имя>, у
    приватного — t.me/c/<внутренний id> (открывается у подписчиков).
    Пишется в jobs.post_link при публикации — дайджесты и витрина тогда
    ведут в ПРАВИЛЬНЫЙ канал даже после переезда привязки."""
    try:
        chat = await bot.get_chat(chat_id)
        if getattr(chat, "username", None):
            return f"https://t.me/{chat.username}"
    except Exception as e:  # noqa: BLE001 — ссылки уйдут через t.me/c/…
        log.warning("get_chat(%s) не прошёл: ссылки постов через t.me/c/…: %s",
                    chat_id, e)
    s = str(chat_id)
    inner = s[4:] if s.startswith("-100") else s.lstrip("-")
    return f"https://t.me/c/{inner}"


async def migrate_post_channel(cfg, db, bot, sender) -> None:
    """Разовый перенос привязки канала публикаций на @gwvaki.

    Условия: миграция ещё не выполнялась (нет маркера), канал не задан
    через окружение и в БД привязан прежний канал (владелец уже мог
    перебиндить сам — тогда не вмешиваемся). Сбой Telegram или отсутствие
    права постить НЕ фатальны: конвейер продолжает работать со старым
    каналом, повтор — на следующем старте (маркер ставится только при
    успехе).
    """
    if cfg.post_channel_id:
        return  # канал задан окружением — явная настройка, не трогаем
    if db.get_setting(POST_CHANNEL_MIGRATION_KEY):
        return  # уже выполнялась (или владелец после неё перебиндил сам)
    if (db.get_setting("post_channel_id") or "").strip() != str(OLD_POST_CHANNEL_ID):
        return  # привязки к прежнему каналу нет — делать нечего
    try:
        chat = await bot.get_chat(NEW_POST_CHANNEL_NAME)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
    except Exception as e:  # noqa: BLE001 — Telegram моргнул: повтор на следующем старте
        log.warning("Миграция канала публикаций: @gwvaki недоступен (%s) — "
                    "остаюсь на прежнем канале", e)
        return
    can_post = member.status == "creator" or bool(
        getattr(member, "can_post_messages", False))
    if not can_post:
        log.warning("Миграция: бот не может постить в @gwvaki (статус %s) — "
                    "остаюсь на прежнем канале", member.status)
        if cfg.admin_chat_id:
            try:
                await sender.send_text(
                    cfg.admin_chat_id,
                    "⚠️ Не переключился на @gwvaki: у бота нет права публиковать "
                    "посты в этом канале. Добавьте его админом с правом "
                    "«Публикация сообщений» — переключение повторится при "
                    "следующем старте бота.",
                )
            except Exception as e:  # noqa: BLE001 — уведомление не критично
                log.warning("Алерт о невозможности миграции не ушёл: %s", e)
        return
    db.set_setting("post_channel_id", str(chat.id))
    db.set_setting(POST_CHANNEL_MIGRATION_KEY, "1")
    log.info("Канал публикаций переключён: @Gambleworkvac → @gwvaki (%s)", chat.id)
    if cfg.admin_chat_id:
        try:
            await sender.send_text(
                cfg.admin_chat_id,
                f"📡 Канал публикаций переключён: <b>@Gambleworkvac → @gwvaki</b>"
                f" (id <code>{chat.id}</code>).\nНовые вакансии публикуются в"
                " @gwvaki — старый канал больше постов не получает. Вернуть:"
                " /setchannel @Gambleworkvac · очередь: /pending",
            )
        except Exception as e:  # noqa: BLE001 — уведомление не критично
            log.warning("Уведомление о переезде канала не ушло: %s", e)


# ---------------------------------------------------------------- панель

def panel_text(title: str, company: str = "", salary: str = "",
               proposer: str = "") -> str:
    meta = " · ".join(x for x in (company.strip(), salary.strip()) if x)
    head = f"🎛 <b>Модерация</b>\n<b>{E(title or 'вакансия')}</b>"
    if meta:
        head += f"\n<i>{E(meta)}</i>"
    if proposer.strip():
        head += f"\n🙋 Предложил: {E(proposer.strip())}"
    return head


def panel_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"mod:ok:{job_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mod:no:{job_id}"),
    ]])


def manage_keyboard(job_id: int) -> InlineKeyboardMarkup:
    """Панель УПРАВЛЕНИЯ опубликованным постом (вместо панели решения):
    закрыть вакансию (дописать «🔒 закрыта», снять кнопки) или удалить
    пост из канала совсем."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔒 Закрыть", callback_data=f"mod:close:{job_id}"),
        InlineKeyboardButton(text="🗑 Удалить пост", callback_data=f"mod:del:{job_id}"),
    ]])


# ---------------------------------------------------------------- ядро

async def queue_for_moderation(
    job_id: int, v, cfg, db, sender, admin_recipient: bool,
    proposer: str = "",
) -> bool:
    """Поставить вакансию в очередь модерации и послать панель админу.

    Вызывается из _deliver_vacancy ПОСЛЕ успешной доставки карточки: панель
    идёт под карточкой в том же чате. Повторную доставку (ретрай) не
    дублируем — вакансия уже в очереди или уже решена (mod_status != '').
    admin_recipient=False — карточка до владельца не дошла (его фильтры
    разделов): модерации не будет, вакансия живёт обычной рассылкой.
    proposer — кто предложил вакансию (предложка): строка в панели.

    Возвращает True, если панель ДОСТАВЛЕНА админу; False — панель не ушла
    (шлём /pending, когда доставка восстановится). Предложке это важно:
    без панели автору нельзя обещать «передана владельцу».
    """
    if not admin_recipient or not cfg.admin_chat_id:
        return False
    job = db.get_job(job_id)
    if not job or (job.get("mod_status") or ""):
        return False
    db.save_moderation(job_id, vacancy_to_payload(v))
    try:
        await sender.send_text(
            cfg.admin_chat_id,
            panel_text(clean_title(v.title), v.company, v.salary,
                       proposer=proposer),
            markup=panel_keyboard(job_id),
        )
    except Exception as e:  # noqa: BLE001 — панель не критична: /pending достанет
        log.warning("Панель модерации job %s не ушла: %s", job_id, e)
        return False
    return True


PROPOSE_MAX_PER_DAY = 3
_PROPOSE_LOG_KEY = "propose_log"


def _propose_allowed(db, user_id: int) -> bool:
    """Антиспам предложки: не больше PROPOSE_MAX_PER_DAY за 24 ч на автора.

    Счётчик в settings-JSON (переживает перезапуски ранов): ключ — id автора,
    значение — timestamps последних предложений; старше 24 ч вычищаются при
    каждом обращении. Ошибка JSON (битая запись) трактуется как пусто.
    """
    raw = (db.get_setting(_PROPOSE_LOG_KEY, "") or "").strip()
    try:
        log_map = json.loads(raw) if raw else {}
    except ValueError:
        log_map = {}
    if not isinstance(log_map, dict):
        log_map = {}
    now = time.time()
    window = now - 24 * 3600
    stamps = [t for t in log_map.get(str(user_id), [])
              if isinstance(t, (int, float)) and t > window]
    if len(stamps) >= PROPOSE_MAX_PER_DAY:
        return False
    stamps.append(now)
    # заодно чистим чужие протухшие записи, чтобы ключ не рос вечно
    log_map = {
        uid: [t for t in ts if isinstance(t, (int, float)) and t > window]
        for uid, ts in log_map.items() if isinstance(ts, list)
    }
    log_map[str(user_id)] = stamps
    db.set_setting(_PROPOSE_LOG_KEY, json.dumps(log_map))
    return True


async def offer_manual_moderation(
    user_id: int, v, services, proposer: str = "",
) -> str:
    """Ручная вакансия (текст/файл) → очередь модерации.

    Вызывается из авто-карточек после рендера: автор прислал описание
    вакансии — бот собрал карточку, и она встаёт в очередь модерации.
    Владелец: панель под его же карточкой (как раньше). НЕ-владелец
    (предложка): полная карточка + панель уходят ВЛАДЕЛЬЦУ в личку
    (строка «Предложил: …» в панели), автору хендлер отвечает вежливым
    текстом. job_id текстовых вакансий детерминированный (crc32 текста,
    700M+): тот же текст снова → та же вакансия, панель не дублируется.

    Исходы:
    'off'     — канал публикаций не задан (модерация выключена);
    'limit'   — не-владелец исчерпал суточный лимит предложений;
    'pending' — уже в очереди (панель не дублируем, /pending покажет);
    'posted'  — уже опубликована/закрыта/удалена;
    'queued'  — панель поставлена (в т.ч. повторно после «Отклонить»);
    'proposed'— предложение не-владельца поставлено в очередь владельцу;
    'owner_fail' — панель владельцу доставить не удалось (нет в личке,
                   блокирует бота) — очередь сохранилась, /pending достанет.
    """
    cfg, db = services.cfg, services.db
    if not moderation_active(cfg, db):
        return "off"
    is_owner = not cfg.admin_chat_id or user_id == cfg.admin_chat_id
    job = db.get_job(v.job_id)
    status = (job.get("mod_status") or "") if job else ""
    if status == "queue":
        return "pending"
    if status in ("posted", "closed", "deleted"):
        return "posted"
    if not is_owner and not _propose_allowed(db, user_id):
        # лимит после дедупа: повторы того же текста квоту не тратят
        return "limit"
    if job is None:
        # карточка уже доставлена рендером авто-карточки — это 'sent',
        # а не 'new': конвейер доставки её не ждёт
        db.add_job(
            v.job_id, v.slug, v.url or "",
            title=v.title or "", company=v.company or "", salary=v.salary or "",
            tg_contacts=[
                {"kind": c.kind, "value": c.value, "display": c.display}
                for c in v.contacts
            ],
        )
        db.mark_job(v.job_id, "sent")
    if status == "no":
        # «Отклонить» не навсегда: тот же текст снова предложит панель
        db.set_mod(v.job_id, "")
    # Витрина предложки (PROPOSE_BOT_TOKEN): карточка и панель модерации
    # уходят владельцу ОТ БОТА ПРЕДЛОЖКИ — вся модерация живёт в его чате,
    # кнопки обрабатывает его поллинг (см. propose_bot.py). Публикация в
    # канал и рассылка подписчикам остаются за ОСНОВНЫМ ботом (publish_job
    # использует services.sender). Без витрины — основной бот, как раньше.
    mod_sender = services.moderation_sender or services.sender
    if not is_owner:
        # ПРЕДЛОЖКА: карточку видит владелец (автор уже получил свою),
        # панель — с автором предложения; дедуп выше общий. Если панель
        # доставить не удалось (владелец не в личке бота / конфиг битый),
        # честно сообщаем автору: вакансия ушла «в никуда», а не «на
        # модерацию» — иначе автор ждёт, а владелец не получает ничего.
        try:
            await mod_sender.send_vacancy(
                cfg.admin_chat_id, v, display="classic",
            )
        except Exception as e:  # noqa: BLE001 — карточка не критична, панель важнее
            log.warning("Карточка предложки job %s не ушла: %s", v.job_id, e)
        panel_sent = await queue_for_moderation(
            v.job_id, v, cfg, db, mod_sender, True, proposer=proposer,
        )
        return "proposed" if panel_sent else "owner_fail"
    await queue_for_moderation(v.job_id, v, cfg, db, mod_sender, True)
    return "queued"


async def publish_job(job_id: int, services) -> str:
    """Опубликовать вакансию из очереди в канал. Исходы:

    'ok' — пост в канале ушёл, снят с очереди (mod_status='posted',
    записаны posted_at и id поста — кнопки «Закрыть/Удалить», дайджест дня);
    'already' — уже опубликована/решена (повторное нажатие);
    'nochan' — канал не задан (/setchannel);
    'noid' — вакансии нет в базе;
    'nopayload' — payload не сохранился (карточку не восстановить);
    'fail' — Telegram не принял пост (бот не админ канала? сеть?).
    """
    db, cfg = services.db, services.cfg
    target = moderation_target(cfg, db)
    if not target:
        return "nochan"
    job = db.get_job(job_id)
    if job is None:
        return "noid"
    if (job.get("mod_status") or "") != "queue":
        return "already"
    v = vacancy_from_payload(job.get("payload") or "")
    if v is None:
        return "nopayload"
    # Старые payload'ы несут служебные заголовки: счётчики каналов-источников
    # (до 02.12: «2696 #Вакансия #теги», «#media_buyer» — название должности
    # первой строкой описания) и отраслевые штампы (19.12: «IGAMING» в
    # заголовке, должность — в компании). Чиним и сохраняем обратно:
    # заголовок в БД читает и вечерний дайджест, и «Закрыть вакансию».
    if repair_counter_title(v) or repair_stamp_title(v):
        # update_job_parsed с дефолтами стёр бы company/salary/tg_contacts
        # строки — передаём всё явно, из отремонтированной вакансии
        try:
            contacts = json.loads(job.get("tg_contacts") or "[]")
        except ValueError:
            contacts = []
        db.update_job_parsed(
            job_id, title=v.title, company=v.company, salary=v.salary,
            tg_contacts=contacts)
        db.save_moderation(job_id, vacancy_to_payload(v),
                           mod_status=(job.get("mod_status") or "queue"))
        log.info("job %s: служебный заголовок источника заменён на «%s»",
                 job_id, clean_title(v.title))
    # Пост в канал — всегда КЛАССИКА (текст): «🔒 Закрыть» правит его потом
    # editMessageText, а тот умеет только текстовые посты — rich-сообщение
    # или виджет отредактировать нельзя (виджеты в каналы и вовсе не уходят).
    # Читателям канала классика гарантированно видна в любом клиенте.
    # Вид из /settings владельца остаётся его личным выбором рассылки.
    try:
        _mode, msg_id = await services.sender.send_vacancy(
            target, v, display="classic", want_message=True,
        )
    except Exception as e:  # noqa: BLE001 — бот не админ / флад / сеть
        log.warning("Публикация job %s в канал %s не прошла: %s", job_id, target, e)
        return "fail"
    db.mark_posted(job_id, msg_id,
                   post_link=await post_link_base(services.sender.bot, target))
    return "ok"


CLOSE_SUFFIX = "\n\n🔒 <b>Вакансия закрыта</b> — отклики больше не принимаются."


async def close_job(job_id: int, services) -> str:
    """Закрыть вакансию: редактирует пост в канале (дописывает замочек,
    снимает кнопки — рекрутеру больше писать не нужно). Исходы как у
    publish_job плюс:

    'already' — уже закрыта/решена;
    'nomsg' — id поста не записан (пост вышел без записи id) — править нечего;
    'fail' — Telegram не принял правку (пост удалили вручную?).
    """
    db, cfg = services.db, services.cfg
    target = moderation_target(cfg, db)
    if not target:
        return "nochan"
    job = db.get_job(job_id)
    if job is None:
        return "noid"
    if (job.get("mod_status") or "") != "posted":
        return "already"
    if not int(job.get("chan_msg_id") or 0):
        return "nomsg"
    v = vacancy_from_payload(job.get("payload") or "")
    if v is None:
        return "nopayload"
    try:
        await services.sender.bot.edit_message_text(
            chat_id=target,
            message_id=int(job["chan_msg_id"]),
            text=render_classic_html(v) + CLOSE_SUFFIX,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=None,  # кнопки сняты — вакансия закрыта
        )
    except Exception as e:  # noqa: BLE001 — пост могли удалить руками
        log.warning("Закрытие вакансии job %s не прошло: %s", job_id, e)
        return "fail"
    db.mark_channel_post_gone(job_id, "closed")
    return "ok"


async def delete_post(job_id: int, services) -> str:
    """Удалить пост из канала (передумали/пост устарел). Исходы те же плюс
    'already' — уже удалён/решён."""
    db, cfg = services.db, services.cfg
    target = moderation_target(cfg, db)
    if not target:
        return "nochan"
    job = db.get_job(job_id)
    if job is None:
        return "noid"
    if (job.get("mod_status") or "") != "posted":
        return "already"
    if not int(job.get("chan_msg_id") or 0):
        return "nomsg"
    try:
        await services.sender.bot.delete_message(target, int(job["chan_msg_id"]))
    except Exception as e:  # noqa: BLE001 — пост могли удалить руками
        log.warning("Удаление поста job %s не прошло: %s", job_id, e)
        return "fail"
    db.mark_channel_post_gone(job_id, "deleted")
    return "ok"
