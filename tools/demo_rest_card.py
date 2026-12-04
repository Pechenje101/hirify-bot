#!/usr/bin/env python3
"""Разовая демо-отправка РЕАЛЬНОЙ вакансии из официального REST-каталога hirify.

Запуск — только вручную: GitHub Actions → workflow «demo-card» → кнопка
«Run workflow» (см. .github/workflows/demo-card.yml). Зачем: увидеть живую
карточку рестовой эпохи, не дожидаясь свежей вакансии в фиде.

Что делает:
  1) читает первую страницу каждого раздела каталога (публичный слой,
     ключ агента не нужен);
  2) выбирает вакансию, уже известную БД со статусом skipped_* — прод её
     никогда не доставит, значит демо НЕ даёт дубликат (приоритет —
     карточки с зарплатой и контактами);
  3) собирает карточку ПРОДОВЫМ кодом (vacancy_from_rest_detail) и теми
     же контактами, что и прод без ключа: резолв в исходный ТГ-пост,
     не вышло — карточка с кнопкой на hirify.me/jobs/{slug};
  4) шлёт в личку владельцу (ADMIN_CHAT_ID) с пометкой «демо».

БД не пишет: чистое чтение. Работающего бота не трогает (у workflow своя
concurrency-группа, см. demo-card.yml).
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.channels import ChannelClient
from app.config import load_config
from app.db import Database
from app.hirify_rest import HirifyRestClient
from app.parsing import vacancy_from_rest_detail
from app.resolver import resolve_contacts
from app.sender import VacancySender
from app.sources.hirify_rest import HirifyRestSource

# сколько карточек открыть в поиске «с прямым контактом» (каждая —
# detail + резолв; публичный слой, дёшево, но без крайностей)
MAX_TRY = 10


def _sorted_pool(pool: list) -> list:
    """Приоритет: ТГ-источник (контент из ТГ — контакт чаще «протекает» в
    публичный текст или резолвится в исходном канале) → зарплата → контакты."""
    def score(row):
        _feed, card, _st = row
        return (
            0 if card.source == "telegram" else 1,
            0 if card.salary else 1,
            0 if card.contacts_type else 1,
        )
    return sorted(pool, key=score)


async def main() -> int:
    cfg = load_config()
    if not cfg.bot_token:
        print("❌ BOT_TOKEN не задан")
        return 2
    if not cfg.admin_chat_id:
        print("❌ ADMIN_CHAT_ID не задан")
        return 2
    if cfg.hirify_source_mode != "rest":
        print("❌ Демо только для рестовой эпохи (HIRIFY_SOURCE_MODE=rest)")
        return 2

    db = Database(cfg.db_path)
    client = HirifyRestClient(cfg)
    channels = ChannelClient(cfg)
    bot = Bot(token=cfg.bot_token,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    sender = VacancySender(bot, cfg)

    # 1) каталог: первая страница каждого раздела hirify (публичный слой)
    known: list = []    # уже в БД со статусом skipped_* — дубликата не будет
    unknown: list = []  # совсем новые (запас, если известных не найдётся)
    for feed in cfg.feeds:
        if getattr(feed, "source", "hirify") == "tg":
            continue
        try:
            filters = HirifyRestSource._feed_filters(feed)
            cards, _total = await asyncio.to_thread(client.list_page, 1, **filters)
        except Exception as e:  # noqa: BLE001 — раздел упал, другие живут
            print(f"⚠️ Раздел {feed.key} не прочитан: {e}")
            continue
        print(f"Раздел {feed.key}: {len(cards)} карточек "
              f"(фильтры: {filters or '—'})")
        for card in cards:
            if not card.vacancy_id or not card.slug or card.is_scam:
                continue
            st = db.job_status(card.vacancy_id)
            if st and st.startswith("skipped"):
                known.append((feed, card, st))
            elif not st:
                unknown.append((feed, card, ""))
    print(f"Кандидаты: известных (skipped_*) — {len(known)}, новых — {len(unknown)}")

    pool = _sorted_pool(known)
    if not pool:
        # запас: известных нет (почти невозможно) — берём новые, но честно
        # предупреждаем: прод позже может прислать их сам
        print("⚠️ Известных skipped-вакансий в каталоге нет — беру новые "
              "(прод может прислать их повторно)")
        pool = unknown[:MAX_TRY]
    if not pool:
        print("❌ В каталоге не нашлось ни одной подходящей вакансии")
        return 3

    # 2) открыть карточки и собрать демо — как прод: detail → карточка →
    #    контакты (кэш здесь нет; без ключа — резолв: сначала «протёкший»
    #    контакт в публичном тексте, затем исходный ТГ-канал) → первый с
    #    прямым контактом, иначе первая собранная (с кнопкой)
    await channels.open()
    try:
        built: list = []  # (v, contacts, feed, card, st)
        for feed, card, st in pool[:MAX_TRY]:
            try:
                detail = await asyncio.to_thread(client.detail, card.slug)
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ detail {card.slug}: {e}")
                continue
            v = vacancy_from_rest_detail(detail, feed)
            contacts: list = []
            if detail.has_contacts and cfg.effective_contacts_mode != "off":
                try:
                    contacts, score = await resolve_contacts(detail, cfg, channels)
                    if contacts:
                        print(f"Резолв {card.slug}: контакт найден "
                              f"(score {score:.2f})")
                except Exception as e:  # noqa: BLE001
                    print(f"⚠️ Резолв {card.slug}: {e}")
            if contacts:
                v.contacts = contacts
            else:
                v.contacts_by_button = True
                v.reveal_available = bool(cfg.hirify_agent_key) \
                    and cfg.effective_contacts_mode != "off"
            built.append((v, contacts, feed, card, st))
            if contacts:
                break  # прямой контакт найден — хватит

        if not built:
            print("❌ Ни одну карточку не удалось открыть")
            return 3
        v, contacts, feed, card, st = next(
            (b for b in built if b[1]), built[0])

        # 3) отправка владельцу с честной пометкой
        label = getattr(feed, "label", feed.key) or feed.key
        note = ("контакт найден без ключа — «протёк» в публичный текст карточки "
                "или исходный ТГ-пост" if contacts else
                "контакты за кнопкой — публичная карточка hirify.me "
                "(без ключа агента)")
        caption = (
            "🧪 <b>Тест рестовой эпохи</b>: реальная вакансия из официального "
            f"REST API hirify — раздел «{label}». {note}. "
            "Демо-отправка, состояние бота не меняется."
        )
        await sender.send_text(cfg.admin_chat_id, caption)
        sub = db.subscriber(cfg.admin_chat_id)
        display = (sub or {}).get("display") or "classic"
        sent_with = await sender.send_vacancy(cfg.admin_chat_id, v, display=display)
        ctail = ("да: " + ", ".join(c.display for c in contacts)) if contacts else "кнопка"
        print(f"✅ Отправлена карточка «{v.title}» (вид: {sent_with})")
        print(f"   slug={card.slug} | статус в БД: {st or 'нет'} | контакты: {ctail}")
        print(f"   Публичная карточка: {card.public_url}")
        return 0
    finally:
        await channels.close()
        client.close()
        await bot.session.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
