"""Источник hirify на ОФИЦИАЛЬНОМ REST API (T3 миграции).

HirifyRestSource.fetch_new(since) — конвейер одного прохода по разделу:
  1) каталог (recent, ≤ HIRIFY_LIST_PAGES страниц, публично, без ключа);
  2) фильтр свежести по updated_at (создано/обновлено после since;
     не разобранная дата — «свежая», fail-open как в мониторе);
  3) detail() ТОЛЬКО для нового: по job_id (уже в jobs) и по отпечатку
     содержимого (company+title+work_format+cities — уже ДОСТАВЛЯЛИ такой
     контент из другого источника) копии не открываем вовсе — экономим
     запросы суточного бюджета;
  4) reveal НЕ вызывается НИКОГДА: контакты — отдельная фаза монитора
     (T4), у неё свои квоты и кэш.

Листинг дёргается не чаще HIRIFY_LIST_PERIOD_MIN минут (анти-метроном:
/fresh и nudge не должны превращаться в непрерывный опрос каталога).
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qsl

from ..config import Config, Feed, feed_rest_params
from ..db import Database
from ..hirify_rest import (
    HirifyApiError, HirifyRestClient, VacancyCard, VacancyDetail, _join_names,
)
from ..parsing import rest_dedup_hash

log = logging.getLogger("hirify.source")


def _parse_iso(raw: str) -> Optional[datetime]:
    """«2026-12-04T10:00:00.000000Z» → aware-datetime; мусор → None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class HirifyRestSource:
    """Асинхронный источник вакансий hirify поверх синхронного клиента."""

    name = "hirify"

    def __init__(self, cfg: Config, client: HirifyRestClient,
                 db: Optional[Database] = None):
        self.cfg = cfg
        self.client = client
        self.db = db
        # анти-метроном каталога; None — каталог ещё не читали (сравнивать с
        # 0.0 нельзя: на свежезагруженной машине time.monotonic() < периода,
        # и первый запрос ошибочно считался бы «недавним» — ловилось на CI)
        self._last_listing_ts: Optional[float] = None

    # ---------------------------------------------------------------- API

    async def fetch_new(self, since: Optional[datetime], feed: Optional[Feed] = None) -> list[VacancyDetail]:
        """Свежие ПОЛНЫЕ вакансии раздела feed (None — без фильтров раздела).

        since — граница свежести (updated_at/created_at карточки строго
        позже). Возвращает VacancyDetail (карточка + полный текст); пустой
        список — новостей нет. Ошибки сети/квот поднимаются наверх — проход
        монитора сам решает, как на них реагировать (пауза, лог).
        """
        if self._listing_too_often():
            log.debug("Каталог hirify запрашивался %.0f с назад — пропускаю листинг",
                      time.monotonic() - (self._last_listing_ts or 0.0))
            return []
        filters = self._feed_filters(feed)
        # (T4+) «просим только то, у чего контакт достаётся бесплатно»:
        # серверный фильтр каталога. Живая проверка 07.12: contact_types=
        # telegram действительно фильтрует листинг по прямым контактам
        # (все 15 слотов страницы — source=telegram); параметры source= и
        # only_direct_contact сервер молча игнорирует. Без фильтра страница
        # каталога — «платное море» scout (~93%), и бесплатное ведро тонет
        # в нём: свежие telegram-вакансии уходили за пределы 2 страниц.
        if self.cfg.contacts_policy == "free_only":
            filters.setdefault("contact_types", "telegram")
        cards = await asyncio.to_thread(self.client.recent, None, **filters)
        self._last_listing_ts = time.monotonic()
        cards = self._apply_source_policy(cards)
        log.debug("Каталог hirify: %d карточек (фильтры: %s)", len(cards), filters or "—")

        since_ts = since.timestamp() if since else 0.0
        details: list[VacancyDetail] = []
        for card in cards:
            if not card.vacancy_id or not card.slug:
                continue
            if since_ts and self._is_stale(card, since_ts):
                continue
            if self._already_known(card):
                continue
            try:
                detail = await asyncio.to_thread(self.client.detail, card.slug)
            except HirifyApiError as e:
                if e.code == "not_found":
                    log.debug("vacancy %s удалена между листингом и detail — пропускаю", card.slug)
                    continue
                # сбой одной вакансии не должен ронять весь проход: лог и дальше
                log.warning("detail %s не получен (%s) — вакансия вернётся следующим проходом",
                            card.slug, e.code)
                continue
            details.append(detail)
            await asyncio.sleep(0)  # отдать управление циклу между detail
        if details:
            log.info("Источник hirify%s: новых вакансий с полным текстом — %d",
                     f"/{feed.key}" if feed else "", len(details))
        return details

    # ---------------------------------------------------------------- детали

    def _apply_source_policy(self, cards: list[VacancyCard]) -> list[VacancyCard]:
        """(T4) Приоритет источников каталога — фильтр на клиенте ПОСЛЕ
        recent() (серверного фильтра по source нет, поле есть в каждой
        карточке листинга):

        1. source=telegram — целевое ведро: контакты бесплатны (free_vacancy);
        2. source=hirify/ru/ru_global — свои/партнёрские, контакт стоит
           free_attempt (бережёные 3/сутки);
        3. scout/global — «платное море» карьерных url (контакт и так в
           apply_url).

        CONTACTS_POLICY=free_only — «просим вакансии только те, у которых
        контакт достаётся бесплатно»: после серверного фильтра
        contact_types=telegram (см. fetch_new) здесь страховка — держим
        ТОЛЬКО бесплатное ведро (hirify_free_sources); платные источники
        (scout/global/hirify/ru/ru_global) не открываются вовсе, даже
        detail: их контакт без траты попыток не достать, а попытки не
        тратим. Пусто после фильтра — норма, а не ошибка: следующий проход
        увидит новые карточки своего ведра.
        """
        if self.cfg.contacts_policy == "free_only":
            free = {s.lower() for s in self.cfg.hirify_free_sources}
            cards = [c for c in cards if (c.source or "").lower() in free]

        def rank(card: VacancyCard) -> int:
            s = (card.source or "").lower()
            if s in self.cfg.hirify_free_sources:
                return 0
            if s in ("hirify", "ru", "ru_global"):
                return 1
            return 2

        return sorted(cards, key=rank)

    def _listing_too_often(self) -> bool:
        """Анти-метроном: каталог не чаще раза в HIRIFY_LIST_PERIOD_MIN минут."""
        if self._last_listing_ts is None:
            return False  # каталог ещё не читали в этом процессе
        period = max(0, self.cfg.hirify_list_period_min) * 60
        if period <= 0:
            return False
        return time.monotonic() - self._last_listing_ts < period

    @staticmethod
    def _feed_filters(feed: Optional[Feed]) -> dict:
        """rest_params пресета → словарь query-параметров каталога.

        Устаревшие ключи сюда попасть не могут: пресеты уже мигрированы
        (global → worldwide_remote), а клиент вдобавок чистит фильтры.
        """
        if feed is None:
            return {}
        raw = feed_rest_params(feed)
        return {k: v for k, v in parse_qsl(raw, keep_blank_values=False) if v}

    @staticmethod
    def _is_stale(card: VacancyCard, since_ts: float) -> bool:
        """Опубликована/обновлена раньше границы свежести? Нет даты — не
        считаем старьём (fail-open: отсутствие поля не глушит рассылку)."""
        dt = _parse_iso(card.updated_at) or _parse_iso(card.created_at)
        if dt is None:
            return False
        return dt.timestamp() <= since_ts

    def _already_known(self, card: VacancyCard) -> bool:
        """Копия, которую открывать не нужно: job_id уже в БД (кроме
        ретраебельных статусов — их монитор повторит) ИЛИ контент уже
        доставляли (dedup по company+title+work_format+cities)."""
        if self.db is not None:
            known = self.db.known_job_ids([card.vacancy_id])
            if card.vacancy_id in known:
                return True
            h = self.rest_hash(card)
            if h and self.db.duplicate_of(h, card.vacancy_id):
                log.debug("vacancy %s — дубль уже доставленного контента, detail не открываю",
                          card.slug)
                return True
        return False

    @staticmethod
    def rest_hash(card: VacancyCard) -> str:
        """Отпечаток rest-эпохи: карточки каталога достаточно, текст не нужен."""
        return rest_dedup_hash(
            company=card.company,
            title=card.title,
            work_format=card.work_format,
            cities=_join_names(card.raw.get("cities")),
        )
