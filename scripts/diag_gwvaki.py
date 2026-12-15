#!/usr/bin/env python3
"""Dry-run миграции канала публикаций (диагностика в Actions, read-only).

Секреты не печатает. Показывает:
  1) какой бот скрывается за секретом BOT_TOKEN (getMe → username);
  2) getChat('@gwvaki') + право постить у бота (getChatMember);
  3) состояние привязки в копии БД из checkout (post_channel_id, маркер);
  4) dry-run migrate_post_channel: то же решение, что принимает живой бот
     на старте, но с заглушкой отправителя (никого не уведомляет) и на
     локальной копии БД (никаких side-effect'ов вне рана).
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.config import load_config
from app.db import Database
from app.moderation import (
    migrate_post_channel, moderation_target,
    OLD_POST_CHANNEL_ID, POST_CHANNEL_MIGRATION_KEY,
)


class EchoSender:
    """Не отправляет никому: собирает тексты, чтобы показать их в логе."""

    def __init__(self):
        self.texts = []

    async def send_text(self, chat_id, html, markup=None):
        self.texts.append((chat_id, html))


async def main() -> None:
    cfg = load_config()
    db = Database(cfg.db_path)
    bot = Bot(token=cfg.bot_token,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    sender = EchoSender()
    try:
        me = await bot.get_me()
        print(f"1) секрет BOT_TOKEN — это @{me.username} (id={me.id})")

        chat = await bot.get_chat("@gwvaki")
        member = await bot.get_chat_member(chat.id, me.id)
        can_post = member.status == "creator" or bool(
            getattr(member, "can_post_messages", False))
        print(f"2) @gwvaki: id={chat.id} '{chat.title}', у бота статус="
              f"{member.status}, can_post_messages={can_post}")

        bound = (db.get_setting("post_channel_id") or "").strip()
        marker = db.get_setting(POST_CHANNEL_MIGRATION_KEY)
        bound_as = ""
        if bound == str(OLD_POST_CHANNEL_ID):
            old = await bot.get_chat(OLD_POST_CHANNEL_ID)
            bound_as = f" (= @{(old.username or '').lower()} '{old.title}')"
        print(f"3) БД checkout: post_channel_id={bound}{bound_as}, "
              f"маркер миграции={marker or 'нет'}")

        await migrate_post_channel(cfg, db, bot, sender)
        print(f"4) dry-run: привязка после миграции="
              f"{(db.get_setting('post_channel_id') or '').strip()}, "
              f"цель moderation_target={moderation_target(cfg, db)}")
        for chat_id, html in sender.texts:
            print(f"   уведомление владельцу (chat={chat_id}): {html[:120]}…")
    finally:
        db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
