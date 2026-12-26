"""Пользовательский бот @Gwvaki_bot — вход в мини-апп Gwaki Jobs + подписки.

Роль бота — вход и ПЕРСОНАЛЬНЫЕ УВЕДОМЛЕНИЯ (24.12):

- /start — ОНБОРДИНГ: сразу настройка персонализированной рассылки —
  инлайн-чипы категорий (мультиселект, как в мини-аппе), «Все вакансии»,
  «Настроить в мини-аппе» (web_app) и «Без уведомлений». Решение владельца
  24.12: раньше /start молча включал «все вакансии» — теперь выбор за
  пользователем, молча НЕ подписываем никого;
- выбор чипов сохраняется в cat_subs (БД конвейера) — оттуда же читает
  notify_subscribers при публикации вакансии в канал;
- /stop — убрать подписку; /status — что настроено сейчас;
- мини-апп присылает выбор экрана «Мои уведомления» через sendData →
  web_app_data (тот же JSON-контракт), бот только пишет в cat_subs;
- любое сообщение в личке — подсказка с кнопкой web_app «Открыть вакансии»
  (Telegram требует https — GitHub Pages подходит);
- web_app-кнопка «Вакансии» в меню (☰) чата с ботом — set_chat_menu_button
  без chat_id задаёт её дефолтом для всех чатов бота;
- БОТ МОЛЧИТ в каналах и группах: никаких системных сообщений (просьба
  владельца 16.12 — пульс только в логах).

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
import json
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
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
from .db import Database
from .gwvaki_site import CATS_LABELS

log = logging.getLogger("hirify.gwvaki_bot")

MENU_TEXT = "Вакансии"

WELCOME = (
    "🎲 <b>Gwaki Jobs</b> — вакансии iGaming\n"
    "беттинг · казино · крипта · аффилейт\n\n"
    "<b>Настроим персональную рассылку?</b>\n"
    "Выберите, по каким направлениям присылать вакансии —\n"
    "уведомление приходит сразу после публикации в канале <b>@gwvaki</b>.\n\n"
    "Можно выбрать несколько. Не хочу ничего — просто откройте каталог:\n"
    "он живёт в кнопке ниже и обновляется сам."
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

STATUS_TMPL = (
    "🔕 <b>Ваши уведомления</b>\n"
    "Категории: {cats}\n"
    "Ключевые слова: {kw}\n"
    "Режим: {mode}\n\n"
    "Настроить: /start · Отключить: /stop"
)

STOPPED = (
    "🔕 Уведомления выключены.\n"
    "Каталог по кнопке ниже никуда не денется — включить снова: /start."
)

# выбор «все категории» — пустой список (как в cat_subs: [] = все)
ALL_CATS: list[str] = []


def app_keyboard(url: str) -> InlineKeyboardMarkup:
    """Кнопка-запуск мини-аппа: web_app в inline-клавиатуре (личка бота)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎲 Открыть вакансии",
                    web_app=WebAppInfo(url=url),
                )
            ]
        ]
    )


def _kb_selected(message: Message | None) -> set[str] | None:
    """Выбор, ВИЗУАЛЬНО показанный на клавиатуре сообщения.

    Тумблер обязан исходить из неё, а не из БД: в чате висит несколько
    /start-сообщений, каждое со своим снимком галочек. Читая БД, бот
    переключал не то, что видит пользователь: на старом сообщении жмёшь
    ⬜️ HR, а в БД HR уже выбран — перерисовка присылала ту же ⬜️, Telegram
    отвечал «message is not modified», и ВИЗУАЛЬНО ничего не происходило
    (жалоба владельца 25.12: «нажимаю HR/Support — галочка не ставится»).
    Клавиатуры нет (сообщение удалено/не наше) — None, тумблер не решает.
    """
    rows = _kb_rows(message)
    if rows is None:
        return None
    out: set[str] = set()
    for row in rows:
        for btn in row:
            data = (
                btn.callback_data
                if hasattr(btn, "callback_data")
                else btn.get("callback_data")
            )
            text = btn.text if hasattr(btn, "text") else btn.get("text", "")
            label = (data or "")[4:]
            if (
                (data or "").startswith("cat:")
                and label in CATS_LABELS
                and str(text).startswith("✅")
            ):
                out.add(label)
    return out


def _kb_rows(message: Message | None) -> list | None:
    """inline_keyboard-ряды сообщения; None — клавиатуры нет.

    reply_markup бывает уже словарём (aiogram иногда отдаёт сериализованную
    форму) — равно читаемо и для объекта, и для dict."""
    rm = getattr(message, "reply_markup", None) if message else None
    if rm is None:
        return None
    if isinstance(rm, dict):
        return rm.get("inline_keyboard") or None
    return getattr(rm, "inline_keyboard", None)


def _cat_rows(selected: set[str]) -> list[list[InlineKeyboardButton]]:
    """Чипы категорий: 2 в ряд, мультиселект (✅/⬜️), порядок словаря CATS."""
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(CATS_LABELS), 2):
        row = []
        for label in CATS_LABELS[i : i + 2]:
            mark = "✅" if label in selected else "⬜️"
            row.append(
                InlineKeyboardButton(
                    text=f"{mark} {label}",
                    callback_data=f"cat:{label}",
                )
            )
        rows.append(row)
    return rows


def onboarding_keyboard(url: str, selected: set[str]) -> InlineKeyboardMarkup:
    """Клавиатура онбординга /start: чипы категорий + действия.

    Кнопка «⚙️ Тонкая настройка» (web_app → экран уведомлений мини-аппа)
    убрана 25.12: в мини-аппе v1.9 экрана уведомлений больше нет — ссылка
    вела в никуда. web_app-кнопка каталога осталась в /help, /stop и
    подсказке (app_keyboard)."""
    rows = _cat_rows(selected)
    rows.append(
        [
            InlineKeyboardButton(
                text="🌊 Все вакансии",
                callback_data="cat:__all__",
            ),
            InlineKeyboardButton(
                text="🔕 Без уведомлений",
                callback_data="cat:__none__",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="✔ Готово",
                callback_data="cat:__done__",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _cats_line(cats) -> str:
    """Человекочитаемо о подписке: None/[]/список."""
    if cats is None:
        return "не настроены"
    if cats == []:
        return "все категории"
    return ", ".join(cats)


def _kw_line(kw: list[str]) -> str:
    return " ".join(kw) if kw else "—"


async def _save_and_confirm(
    db: Database,
    chat_id: int,
    cats,
    kw: list[str] = "",
    muted: bool = False,
) -> str:
    db.save_cat_sub(chat_id, cats, kw=" ".join(kw), muted=muted)
    return (
        "✅ Уведомления настроены: "
        + _cats_line(cats)
        + (f" · слова: {' '.join(kw)}" if kw else "")
        + (" · тихий режим" if muted else "")
    )


def _parse_webapp_data(raw: str) -> tuple[list | None, list[str], bool]:
    """JSON из мини-аппа → (cats, kw, muted). Контракт: {cats: [...] | [] ,
    kw: "строка", muted: bool}. Пустые/мусорные — (None, [], False)."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None, [], False
    if not isinstance(data, dict):
        return None, [], False
    cats = data.get("cats")
    if not isinstance(cats, list):
        cats = None
    kw = [w for w in (data.get("kw") or "").split() if w][:8]
    muted = bool(data.get("muted"))
    return cats, kw, muted


def _parse_vote_data(raw: str) -> tuple[int | None, str]:
    """JSON-голос из мини-аппа → (job_id, voice). Контракт (26.12):
    {vote: {id: int, voice: 'up'|'down'|''}} — '' это снятие голоса.
    Битые — (None, '')."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None, ""
    vote = data.get("vote") if isinstance(data, dict) else None
    if not isinstance(vote, dict):
        return None, ""
    try:
        job_id = int(vote.get("id"))
    except (TypeError, ValueError):
        return None, ""
    voice = str(vote.get("voice") or "")
    if voice not in ("up", "down", ""):
        return None, ""
    return job_id, voice


async def start_gwvaki_bot(
    cfg: Config, db: Database | None = None, services=None
) -> asyncio.Task | None:
    """Запустить поллинг @Gwvaki_bot, если задан GWVAKI_APP_TOKEN.

    db — БД конвейера (cat_subs); None (тесты/локальный запуск без БД) —
    подписки не сохраняются, онбординг отвечает, но выбор не живёт.
    services — контейнер: заполнит services.gwvaki_bot (уведомления при
    публикациях шлёт ЭТОТ бот), None — уведомлений не будет.
    Возвращает Task поллинга либо None (не задан/невалиден/конфликт
    токенов/нет URL) — основной бот при этом НЕ страдает: проблема только
    в логе, мини-апп при этом всё равно живёт на GitHub Pages.
    """
    token = (cfg.gwvaki_app_token or "").strip()
    url = (cfg.gwvaki_app_url or "").strip()
    if not token:
        log.info(
            "GWVAKI_APP_TOKEN не задан: бот мини-аппа не запускается "
            "(сайт при этом работает сам по себе)"
        )
        return None
    if not url.startswith("https://"):
        log.warning(
            "GWVAKI_APP_URL не задан/не https (%s): кнопки web_app "
            "невозможны — бот мини-аппа не запущен",
            url or "пусто",
        )
        return None
    if token == cfg.bot_token or token == (cfg.propose_bot_token or "").strip():
        log.error(
            "GWVAKI_APP_TOKEN совпадает с другим токеном бота: два "
            "поллинга одного токена = 409 Conflict — не запущен"
        )
        return None
    try:
        gbot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        me = await gbot.get_me()
    except Exception as e:  # noqa: BLE001 — токен/сеть: основной бот не трогаем
        log.error(
            "GWVAKI_APP_TOKEN невалиден (getMe не прошёл: %s) — "
            "бот мини-аппа не запущен.",
            e,
        )
        return None

    # web_app-кнопка в меню ☰ (дефолт для всех чатов бота) — переживает
    # перезапуски на стороне Telegram, но ставим на каждом старте: раны
    # самозамещаются, а так владелец видит кнопку сразу после деплоя.
    try:
        await gbot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text=MENU_TEXT, web_app=WebAppInfo(url=url))
        )
        await gbot.set_my_commands(
            [
                BotCommand(command="start", description="Настроить уведомления"),
                BotCommand(command="stop", description="Выключить уведомления"),
                BotCommand(command="status", description="Мои уведомления"),
                BotCommand(command="help", description="Что это и как работает"),
            ]
        )
    except Exception as e:  # noqa: BLE001 — меню не критично, кнопки в чате есть
        log.warning("Меню/команды Gwvaki_bot не встали: %s", e)

    router = Router(name="gwvaki_app")

    def _selected(chat_id: int) -> set[str]:
        """Текущий выбор чата для клавиатуры (пусто — ничего не выбрано)."""
        sub = db.cat_sub(chat_id) if db else None
        return set(sub["cats"] or []) if sub and sub["cats"] else set()

    def _confirm(chat_id: int) -> str | None:
        """Короткий ответ по текущей подписке (None — не настраивал)."""
        sub = db.cat_sub(chat_id) if db else None
        if not sub or sub["cats"] is None:
            return None
        if sub["cats"] == []:
            return "✅ Уведомления включены: все категории"
        return "✅ Уведомления включены: " + ", ".join(sub["cats"])

    @router.message(CommandStart())
    async def _start(msg: Message):
        await msg.answer(
            WELCOME, reply_markup=onboarding_keyboard(url, _selected(msg.chat.id))
        )

    @router.message(Command("help"))
    async def _help(msg: Message):
        await msg.answer(HELP_TEXT, reply_markup=app_keyboard(url))

    @router.message(Command("stop"))
    async def _stop(msg: Message):
        if db:
            db.remove_cat_sub(msg.chat.id)
        await msg.answer(STOPPED, reply_markup=app_keyboard(url))

    @router.message(Command("status"))
    async def _status(msg: Message):
        sub = db.cat_sub(msg.chat.id) if db else None
        cats = sub["cats"] if sub else None
        kw = sub["kw"] if sub else []
        muted = sub["muted"] if sub else False
        await msg.answer(
            STATUS_TMPL.format(
                cats=_cats_line(cats),
                kw=_kw_line(kw),
                mode="🔕 тихий (без звука)" if muted else "🔔 со звуком",
            ),
            reply_markup=onboarding_keyboard(url, set(cats or [])),
        )

    @router.callback_query(F.data == "cat:__done__")
    async def _done(cb):
        note = _confirm(cb.message.chat.id) if cb.message else None
        await cb.answer(
            note or "Выберите категории выше — потом «Готово»", show_alert=True
        )

    @router.callback_query(F.data == "cat:__all__")
    async def _all(cb):
        if db and cb.message:
            db.save_cat_sub(cb.message.chat.id, [])
        await cb.answer("✅ Все вакансии — уведомление на каждую публикацию")
        try:
            await cb.message.edit_reply_markup(
                reply_markup=onboarding_keyboard(url, _kb_selected(cb.message) or set())
            )
        except TelegramBadRequest:  # «message is not modified»: уже «все»
            pass
        except Exception:  # noqa: BLE001 — старое сообщение могли удалить
            pass

    @router.callback_query(F.data == "cat:__none__")
    async def _none(cb):
        if db and cb.message:
            db.save_cat_sub(cb.message.chat.id, None)
        await cb.answer("🔕 Уведомлений не будет — каталог живёт в кнопке")
        try:
            await cb.message.edit_reply_markup(
                reply_markup=onboarding_keyboard(url, set())
            )
        except TelegramBadRequest:  # «message is not modified»: уже пусто
            pass
        except Exception:  # noqa: BLE001
            pass

    @router.callback_query(F.data.startswith("cat:"))
    async def _toggle(cb):
        if not cb.message or not db:
            await cb.answer()
            return
        chat_id = cb.message.chat.id
        label = (cb.data or "")[4:]
        if label not in CATS_LABELS:
            await cb.answer()
            return
        # СОСТОЯНИЕ — С КЛАВИАТУРЫ ЭТОГО СООБЩЕНИЯ (не из БД): тумблер
        # переключает то, что юзер ВИДИТ на кнопке; БД записываем результат
        # тумблера. Иначе при нескольких /start-сообщениях тумблер молча
        # переворачивал чужой снимок — и «message is not modified»
        cur = _kb_selected(cb.message)
        if cur is None:
            await cb.answer("Кнопка устарела — откройте /start заново")
            return
        cur ^= {label}  # тумблер
        db.save_cat_sub(chat_id, sorted(cur))
        await cb.answer(f"{label}: {'включено' if label in cur else 'выключено'}")
        try:
            await cb.message.edit_reply_markup(
                reply_markup=onboarding_keyboard(url, cur)
            )
        except TelegramBadRequest:  # перерисовка совпала — уже так
            pass
        except Exception:  # noqa: BLE001 — старое сообщение могли удалить
            pass

    @router.message(F.web_app_data)
    async def _from_app(msg: Message):
        """Мини-апп прислал sendData. Контракты:

        - {vote: {id, voice}} — ГОЛОС по вакансии (26.12): пишем в
          job_votes (один человек — один голос, смена/снятие перезапи
          сат), пересобираем votes.json витрины. Молчим: голос — не чат,
          подтверждение рисует сам мини-апп (тост в карточке);
        - {cats, kw, muted} — настройки уведомлений (экран «Мои
          уведомления», до выреза вкладки 25.12).
        """
        if not db:
            log.warning("Мини-апп прислал данные, но БД недоступна — не сохранено")
            await msg.answer(
                "⚠️ Не получилось сохранить — попробуйте позже.",
                reply_markup=app_keyboard(url),
            )
            return
        # голос по вакансии: считаем первым — sendData голоса НЕ должен
        # рисоваться как «настройки сохранены»
        vjob, vvoice = _parse_vote_data(msg.web_app_data.data)
        if vjob is not None:
            try:
                db.save_vote(vjob, msg.chat.id, vvoice)
            except ValueError:
                pass  # мусорный voice уже отфильтрован — на всякий
            try:  # витрина некритична: не поднялось — молча в лог
                from .gwvaki_site import push_votes_json

                await push_votes_json(cfg, db)
            except Exception as e:  # noqa: BLE001
                log.warning("votes.json после голоса не обновлён: %s", e)
            return
        cats, kw, muted = _parse_webapp_data(msg.web_app_data.data)
        if cats is None:
            await msg.answer(
                "⚠️ Настройки не поняты — попробуйте ещё раз в мини-аппе.",
                reply_markup=app_keyboard(url),
            )
            return
        await _save_and_confirm(db, msg.chat.id, cats, kw, muted)
        await msg.answer(
            "✅ Настройки сохранены: "
            + _cats_line(cats)
            + (f" · слова: {' '.join(kw)}" if kw else "")
            + (" · тихий режим" if muted else ""),
            reply_markup=onboarding_keyboard(url, set(cats or [])),
        )

    @router.message(F.chat.type == "private")
    async def _any(msg: Message):
        await msg.answer(HINT_TEXT, reply_markup=app_keyboard(url))

    dp = Dispatcher()
    dp.include_router(router)

    if services is not None:
        services.gwvaki_bot = gbot  # уведомления публикаций шлёт этот бот
    log.info("Бот мини-аппа запущен: @%s → %s", me.username, url)
    return asyncio.create_task(
        dp.start_polling(gbot, drop_pending_updates=cfg.drop_pending_updates),
        name="gwvaki-polling",
    )
