"""Тесты источника hirify на REST API (app/sources/hirify_rest.py) — без сети.

Проверяется конвейер T3: каталог → свежесть (updated_at) → detail только
для нового (по job_id и отпечатку содержимого) → reveal НЕ вызывается
вовсе; анти-метроном листинга (HIRIFY_LIST_PERIOD_MIN).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import Config
from app.db import Database
from app.hirify_rest import HirifyRestClient, VacancyDetail
from app.sources.hirify_rest import HirifyRestSource
from tests.test_hirify_rest import FakeResponse, FakeSession, card_raw, listing, make_client  # noqa: F401

API = "https://api.test.hirify"


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def fresh_card(vid: int, minutes_old: int = 5, **over) -> dict:
    """Карточка каталога со СВЕЖИМИ датами (фиксированные даты устарели бы)."""
    now = datetime.now(timezone.utc)
    return card_raw(vid, created_at=iso(now - timedelta(minutes=minutes_old)),
                    updated_at=iso(now - timedelta(minutes=minutes_old)), **over)


def make_source(routes=None, db: Database | None = None, **cfg_over):
    cfg = Config(bot_token="x")
    cfg.hirify_source_mode = "rest"
    cfg.hirify_api_base = API
    cfg.hirify_agent_key = "test-key"
    cfg.hirify_list_pages = 2
    cfg.hirify_list_period_min = 0  # анти-метроном не мешает тестам
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    sess = FakeSession(routes)
    client = HirifyRestClient(cfg, session=sess, min_gap=0.0)
    if db is None:
        import tempfile
        db = Database(Path(tempfile.mkdtemp(prefix="hirify_src_")) / "t.db")
    return HirifyRestSource(cfg, client, db), sess, db


def detail_raw(vid: int, **over) -> dict:
    raw = card_raw(vid, **over)
    raw.update({
        "text": f"Полное описание вакансии {vid} с %contact_placeholder%",
        "clear_text": f"Полное описание вакансии {vid}",
        "application_channel": "@acme_hr",
        "contacts_type": "telegram",
        "original_title": f"DEV {vid}",
    })
    return raw


# ---------------------------------------------------------------- конвейер

def test_fetch_new_returns_details_without_reveal():
    """Каталог → detail; reveal не вызывается ВООБЩЕ (это фаза монитора T4)."""
    routes = [
        ("GET", "/api/vacancies?", listing([fresh_card(1), fresh_card(2)])),
        ("GET", "/api/vacancies/1-", FakeResponse(200, detail_raw(1))),
        ("GET", "/api/vacancies/2-", FakeResponse(200, detail_raw(2))),
    ]
    src, sess, db = make_source(routes)
    since = datetime.now(timezone.utc) - timedelta(minutes=30)
    details = asyncio.run(src.fetch_new(since))
    assert len(details) == 2
    assert all(isinstance(d, VacancyDetail) for d in details)
    assert details[0].card.vacancy_id == 1
    assert details[0].has_contacts
    # ни одного POST /reveal — контакты не трогаем
    assert all(c["method"] == "GET" for c in sess.calls)
    db.close()


def test_fetch_new_filters_stale_by_updated_at():
    """Свежесть по updated_at (created_at — фолбэк): старьё не открываем."""
    now = datetime.now(timezone.utc)
    stale = card_raw(1, updated_at=iso(now - timedelta(days=2)),
                     created_at=iso(now - timedelta(days=2)))
    fresh = fresh_card(2)
    no_dates = card_raw(3, updated_at="", created_at="")  # fail-open
    routes = [
        ("GET", "/api/vacancies?", listing([stale, fresh, no_dates])),
        ("GET", "/api/vacancies/2-", FakeResponse(200, detail_raw(2))),
        ("GET", "/api/vacancies/3-", FakeResponse(200, detail_raw(3))),
    ]
    src, sess, db = make_source(routes)
    details = asyncio.run(src.fetch_new(now - timedelta(minutes=30)))
    assert [d.card.vacancy_id for d in details] == [2, 3]
    # stale vacancy 1 — даже detail не запрашивали
    assert not any("/api/vacancies/1-" in c["url"] for c in sess.calls)
    db.close()


def test_fetch_new_skips_known_job_ids():
    """job_id уже в БД (финальный статус) → detail не открываем."""
    routes = [
        ("GET", "/api/vacancies?", listing([fresh_card(1), fresh_card(2)])),
        ("GET", "/api/vacancies/2-", FakeResponse(200, detail_raw(2))),
    ]
    src, sess, db = make_source(routes)
    db.add_job(1, "senior-1-dev", "https://hirify.me/jobs/1-x")
    db.mark_job(1, "sent")
    details = asyncio.run(src.fetch_new(None))
    assert [d.card.vacancy_id for d in details] == [2]
    assert not any("/api/vacancies/1-" in c["url"] for c in sess.calls)
    db.close()


def test_fetch_new_retryable_statuses_are_retried():
    """new/fetch_failed/send_failed — «не финальные»: detail открываем снова."""
    routes = [
        ("GET", "/api/vacancies?", listing([fresh_card(1)])),
        ("GET", "/api/vacancies/1-", FakeResponse(200, detail_raw(1))),
    ]
    src, _, db = make_source(routes)
    db.add_job(1, "senior-1-dev", "https://hirify.me/jobs/1-x")
    db.mark_job(1, "fetch_failed")
    details = asyncio.run(src.fetch_new(None))
    assert [d.card.vacancy_id for d in details] == [1]
    db.close()


def test_fetch_new_dedup_by_content_hash_skips_detail():
    """Дубликат по dedup_hash (company+title+work_format+cities) уже
    доставлялся — detail не запрашивается вовсе (копия не тратит бюджет)."""
    from app.parsing import rest_dedup_hash

    dup_card = fresh_card(5)  # тот же контент, что у доставленной вакансии 999
    routes = [
        ("GET", "/api/vacancies?", listing([dup_card])),
    ]
    src, sess, db = make_source(routes)
    # вакансия 999 (из ТГ-канала, скажем) доставлена с тем же содержимым
    h = rest_dedup_hash(company="Acme Crypto", title="Senior Dev 5",
                        work_format="remote", cities="")
    db.add_job(999, "tg-post", "https://t.me/x/1")
    db.set_dedup_hash(999, h)
    db.mark_job(999, "sent")
    details = asyncio.run(src.fetch_new(None))
    assert details == []
    assert all(c["url"].endswith("/api/vacancies") for c in sess.calls)  # только листинг
    db.close()


def test_fetch_new_detail_failure_does_not_break_pass():
    """Сбой одного detail (кроме 404) не роняет проход: остальные едут."""
    ok = fresh_card(1)
    broken = fresh_card(2)
    routes = [
        ("GET", "/api/vacancies?", listing([ok, broken])),
        ("GET", "/api/vacancies/1-", FakeResponse(200, detail_raw(1))),
        ("GET", "/api/vacancies/2-", FakeResponse(503, None)),
        ("GET", "/api/vacancies/2-", FakeResponse(503, None)),
        ("GET", "/api/vacancies/2-", FakeResponse(503, None)),  # GET ретраится 3 раза
    ]
    src, _, db = make_source(routes)
    details = asyncio.run(src.fetch_new(None))
    assert [d.card.vacancy_id for d in details] == [1]
    db.close()


def test_fetch_new_not_found_is_skipped_quietly():
    routes = [
        ("GET", "/api/vacancies?", listing([card_raw(1)])),
        ("GET", "/api/vacancies/1-", FakeResponse(404, {
            "ok": False, "error": {"code": "not_found"}})),
        ("GET", "/api/vacancies/1-", FakeResponse(404, {
            "ok": False, "error": {"code": "not_found"}})),
        ("GET", "/api/vacancies/1-", FakeResponse(404, {
            "ok": False, "error": {"code": "not_found"}})),
    ]
    src, _, db = make_source(routes)
    assert asyncio.run(src.fetch_new(None)) == []
    db.close()


# ---------------------------------------------------------------- анти-метроном

def test_listing_period_limits_catalog_requests():
    """HIRIFY_LIST_PERIOD_MIN: повторный вызов в пределах периода НЕ дёргает
    каталог (защита от /fresh-спама и нуджей)."""
    routes = [
        ("GET", "/api/vacancies?", listing([fresh_card(1)])),
        ("GET", "/api/vacancies/1-", FakeResponse(200, detail_raw(1))),
    ]
    cfg_over = {"hirify_list_period_min": 5}
    src, sess, db = make_source(routes, **cfg_over)
    first = asyncio.run(src.fetch_new(None))
    assert len(first) == 1
    n_calls = len(sess.calls)
    second = asyncio.run(src.fetch_new(None))  # через мгновение — листинг заглушён
    assert second == []
    assert len(sess.calls) == n_calls  # новых запросов нет
    db.close()


def test_feed_filters_from_rest_params():
    """Фильтры раздела берутся из rest_params пресета (global →
    worldwide_remote, remote → work_format), устаревших ключей нет."""
    from app.config import FEED_PRESETS
    assert HirifyRestSource._feed_filters(FEED_PRESETS["remote"]) == {"work_format": "remote"}
    assert HirifyRestSource._feed_filters(FEED_PRESETS["global"]) == {"worldwide_remote": "true"}
    assert HirifyRestSource._feed_filters(FEED_PRESETS["crypto"]) == {"search": "crypto"}
    assert HirifyRestSource._feed_filters(None) == {}
    # фильтр реально уходит в запрос каталога
    src, sess, db = make_source([("GET", "/api/vacancies?", listing([]))])
    asyncio.run(src.fetch_new(None, feed=FEED_PRESETS["global"]))
    assert sess.calls[0]["params"].get("worldwide_remote") == "true"
    db.close()


def test_rest_hash_stable_and_content_based():
    from app.parsing import rest_dedup_hash
    src = HirifyRestSource.__new__(HirifyRestSource)  # без __init__ — только статика
    from app.hirify_rest import VacancyCard
    c1 = VacancyCard.from_raw(card_raw(7))
    c2 = VacancyCard.from_raw(card_raw(8, title="Senior Dev 7", company_title="Acme Crypto"))
    assert src.rest_hash(c1) == src.rest_hash(c2)  # тот же контент — тот же хэш
    assert src.rest_hash(c1) == rest_dedup_hash("Acme Crypto", "Senior Dev 7", "remote", "")

def test_listing_period_survives_fresh_boot(monkeypatch):
    """Регрессия CI: на свежезагруженной машине time.monotonic() < периода
    (раннеры Actions живут минуты). Нулевая инициализация метки ошибочно
    считала ПЕРВЫЙ запрос «недавним» — листинг молча пропускался. Сентинел
    None: первый вызов всегда ходит в каталог."""
    routes = [
        ("GET", "/api/vacancies?", listing([fresh_card(1)])),
        ("GET", "/api/vacancies/1-", FakeResponse(200, detail_raw(1))),
    ]
    src, sess, db = make_source(routes, hirify_list_period_min=5)
    boot = {"t": 45.0}  # машина загрузилась 45 секунд назад

    def fake_monotonic():
        return boot["t"]

    monkeypatch.setattr("app.sources.hirify_rest.time.monotonic", fake_monotonic)
    first = asyncio.run(src.fetch_new(None))
    assert len(first) == 1  # первый запрос НЕ заглушён
    # вторым вызовом «проходит» 10 секунд — листинг заглушён периодом
    boot["t"] = 55.0
    assert asyncio.run(src.fetch_new(None)) == []
    assert len([c for c in sess.calls if "page=" in c["url"] or c["url"].endswith("/api/vacancies")]) >= 1
    db.close()
