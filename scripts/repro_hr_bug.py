"""Стенд ФИКСА «нажимаю HR/Support — галочка не ставится» (25.12).

Сценарий жалобы: в чате висят ДВА /start-сообщения (разные снимки галочек),
юзер жмёт ⬜️ HR на СТАРОМ сообщении. До фикса тумблер читал БД (уже HR ✅),
перерисовка приходила без изменений → «message is not modified» → юзер
видел «ничего не произошло». После фикса тумблер читает клавиатуру
РЕДАКТИРУЕМОГО сообщения: ⬜️ HR → ✅ HR всегда.

Плюс сценарий «message is not modified» как таковой: клавиатура после
тумблера обязана отличаться (кроме случая, когда она и не должна меняться).
"""

import asyncio
import sys
import time
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)

import app.gwvaki_bot as gb
from app.config import Config
from app.db import Database

URL = "https://pechenje101.github.io/gwvaki-jobs/"

edits = []
answers = []


async def fake_call(bot, method, request_timeout=None):
    name = type(method).__name__
    if name == "GetMe":
        return User(id=42, is_bot=True, first_name="Gwaki", username="Gwaki_test")
    if name in ("SetChatMenuButton", "SetMyCommands"):
        return True
    if name == "EditMessageReplyMarkup":
        edits.append(method.reply_markup)
        return True
    if name == "AnswerCallbackQuery":
        answers.append((method.text, method.show_alert))
        return True
    if name == "SendMessage":
        return Message(
            message_id=1,
            chat=Chat(id=method.chat_id, type="private"),
            date=0,
            text=method.text,
        )
    raise AssertionError(f"неожиданный метод: {name}")


class FakeSession:
    async def __call__(self, bot, method, timeout=None):
        return await fake_call(bot, method)


def make_bot(token: str, default=None):
    from aiogram import Bot
    from aiogram.enums import ParseMode
    from aiogram.client.default import DefaultBotProperties

    return Bot(
        token=token,
        session=FakeSession(),
        default=default or DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def main():
    cfg = Config(
        gwvaki_app_token="123:TEST",
        gwvaki_app_url=URL,
        bot_token="111:OTHER",
        propose_bot_token="222:OTHER",
    )
    db = Database(tempfile.mkdtemp() + "/t.db")
    services = type("S", (), {})()
    holder = {}

    async def fake_poll(self, *a, **kw):
        holder["dp"] = self
        await asyncio.sleep(3600)

    with (
        patch.object(gb, "Bot", make_bot),
        patch.object(gb.Dispatcher, "start_polling", fake_poll),
    ):
        orig_create = asyncio.create_task

        def create_task_stub(coro, **kw):
            holder["coro"] = coro
            return orig_create(asyncio.sleep(0), **kw)

        gb.asyncio.create_task = create_task_stub
        await gb.start_gwvaki_bot(cfg, db, services)
        try:
            await asyncio.wait_for(asyncio.shield(holder["coro"]), 0.1)
        except asyncio.TimeoutError:
            pass
        gb.asyncio.create_task = orig_create

    dp = holder["dp"]
    gbot = services.gwvaki_bot

    def bind(msg: Message, bot) -> Message:
        """aiogram в бою привязывает bot к message (context) — как здесь."""
        return msg.as_(bot=bot)

    chat = Chat(id=8111750343, type="private")
    user = User(id=8111750343, is_bot=False, first_name="Owner")

    # СТАРОЕ сообщение в чате: снимок «HR ✅, всё остальное ⬜»
    old_kb = gb.onboarding_keyboard(URL, {"HR"})
    old_msg = Message(
        message_id=10,
        chat=chat,
        date=int(time.time()),
        from_user=user,
        reply_markup=old_kb,
    )
    # БД при этом уже содержит ДРУГОЕ (как у владельца: все 15 категорий)
    db.save_cat_sub(chat.id, sorted(set(gb.CATS_LABELS)))

    async def press(label, msg):
        msg = bind(msg, gbot)  # в бою aiogram привязывает bot к message
        cb = CallbackQuery(
            id=f"cb{label}",
            type="callback",
            from_user=user,
            chat_instance="ci",
            message=msg,
            data=f"cat:{label}",
        )
        upd = Update(update_id=1, callback_query=cb)
        await dp.feed_update(gbot, upd)
        # Telegram после edit_reply_markup ОБНОВЛЯЕТ сообщение: новый снимок
        if edits:
            fresh = (
                edits[-1]
                if isinstance(edits[-1], InlineKeyboardMarkup)
                else _to_kb(edits[-1])
            )
            return msg.model_copy(update={"reply_markup": fresh})
        return msg

    def _to_kb(raw) -> InlineKeyboardMarkup:
        """aiogram превращает reply_markup в dict — назад в объект."""
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=b["text"], callback_data=b.get("callback_data")
                    )
                    for b in row
                ]
                for row in raw["inline_keyboard"]
            ]
        )

    def marks(kb):
        return {
            b.callback_data[4:]: ("✅" if b.text.startswith("✅") else "⬜")
            for row in kb.inline_keyboard
            for b in row
            if b.callback_data
            and b.callback_data.startswith("cat:")
            and b.callback_data[4:] in gb.CATS_LABELS
        }

    def _kb_of(raw) -> InlineKeyboardMarkup:
        """edits[-1] бывает уже dict (aiogram сериализует) — приведём."""
        if isinstance(raw, InlineKeyboardMarkup):
            return raw
        return _to_kb(raw)

    print("=== ЖАЛОБА: старое сообщение (HR✅) при БД «все 15» ===")
    print(
        "клавиатура до:",
        {k: v for k, v in marks(old_kb).items() if k in ("HR", "Support", "Dev")},
    )
    old_msg = await press("Support", old_msg)  # ⬜ → ✅
    print(
        "тап Support  →",
        {k: v for k, v in marks(_kb_of(edits[-1])).items() if k in ("HR", "Support")},
        "| ответ:",
        answers[-1][0],
    )
    old_msg = await press("HR", old_msg)  # ✅ → ⬜ (юзер хочет снять)
    print(
        "тап HR       →",
        {k: v for k, v in marks(_kb_of(edits[-1])).items() if k in ("HR", "Support")},
        "| ответ:",
        answers[-1][0],
    )
    print("БД после:", db.cat_sub(chat.id)["cats"])

    print("\n=== НОВОЕ сообщение: пустой выбор, серия тапов ===")
    new_kb = gb.onboarding_keyboard(URL, set())
    new_msg = Message(
        message_id=11,
        chat=chat,
        date=int(time.time()),
        from_user=user,
        reply_markup=new_kb,
    )
    for label in ("HR", "Support", "Dev", "HR"):
        new_msg = await press(label, new_msg)
        cur = marks(new_msg.reply_markup)
        print(
            f"тап {label:9s}| HR={cur.get('HR')} Support={cur.get('Support')} "
            f"Dev={cur.get('Dev')} | ответ: {answers[-1][0]}"
        )
    print("БД:", db.cat_sub(chat.id)["cats"])

    print("\n=== кнопки «Тонкая настройка» быть не должно ===")
    flat = [b.text for row in _kb_of(edits[-1]).inline_keyboard for b in row]
    print("тексты действий:", [t for t in flat if not t.startswith(("✅", "⬜"))])
    assert not any("Тонкая" in t for t in flat), "кнопка Тонкая настройка осталась!"

    # чистый выход
    for t in list(asyncio.all_tasks()):
        t.cancel()
    print("\nСТЕНД OK")


asyncio.run(main())
