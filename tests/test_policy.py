"""Тесты политики контактов бесплатной эпохи (T3/T4) на уровне монитора:

  · source=telegram → POST /contacts (безлимитное ведро);
  · CONTACTS_POLICY=free_only — «просим только то, у чего контакт бесплатен»:
    каталог ходит с серверным фильтром contact_types=telegram, клиент держит
    только бесплатное ведро; scout/global/hirify/ru/ru_global выкидываются
    ещё до detail (кнопочных карточек от платных источников нет вовсе);
  · source=scout при free_then_resolve → контакт ТОЛЬКО резолвом, /contacts
    не дёргается вовсе;
  · свой источник (hirify/ru/ru_global) при free_then_resolve → бережёные
    free_attempt (3/сутки);
  · contacts_type=["url"] → попытка не тратится (карьерная ссылка и так в
    apply_url).

Без сети: REST-клиент и синхронная сессия /contacts — фейки.
"""
from __future__ import annotations

import asyncio
import hashlib
import tempfile
import time
from pathlib import Path

from app.config import Config
from app.db import Database
from app.hirify import HirifyClient
from app.hirify_rest import HirifyRestClient
from app.monitor import Monitor
from tests.test_hirify_rest import FakeResponse, FakeSession
from tests.test_monitor_rest import (
    FakeChannelClient, FakeSender, fresh_routes, rest_detail_raw,
)

API = "https://api.test.hirify"
COOKIE = "hirifyme_session=abc; XSRF-TOKEN=tok%3D"


def make_free_monitor(routes=None, sync_routes=None, *, cookie: str = COOKIE,
                      posts_by_channel=None, seed_settings=None, **cfg_over):
    """Монитор БЕЗ ключа Agent API (бесплатный аккаунт, эпоха /contacts):
    cookie-клиент обслуживает фейковая синхронная сессия."""
    cfg = Config(bot_token="x")
    cfg.hirify_source_mode = "rest"
    cfg.hirify_api_base = API
    cfg.hirify_agent_key = ""
    cfg.hirify_session_cookie = cookie
    cfg.hirify_feeds = "remote"
    cfg.tg_channels = ""
    cfg.remote_strict = False
    cfg.crypto_strict = False
    cfg.industry_strict = False
    cfg.hirify_list_pages = 2
    cfg.hirify_list_period_min = 0
    cfg.fetch_delay_sec = 0.0
    cfg.fresh_window_min = 30.0
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    sess = FakeSession(routes or [])
    rest = HirifyRestClient(cfg, session=sess, min_gap=0.0)
    sync = FakeSyncSession(sync_routes or [])
    client = HirifyClient(cfg, sync_session=sync)
    client.contacts_gap = (0.0, 0.0)
    tmpdir = tempfile.mkdtemp(prefix="hirify_policy_")
    db = Database(Path(tmpdir) / "t.db")
    db.add_subscriber(1, "@tester")
    for k, v in (seed_settings or {}).items():
        db.set_setting(k, v)
    sender = FakeSender()
    mon = Monitor(client, db, sender, cfg, rest_client=rest)
    mon._channels = FakeChannelClient(posts_by_channel)
    return mon, rest, sess, sync, sender, db


# фейк синхронной сессии /contacts — тот же контракт, что в test_contacts_access
from tests.test_contacts_access import FakeSyncSession, SyncResponse, sanctum  # noqa: E402


def xsrf_route() -> tuple:
    """Маршрут sanctum: GET /sanctum/csrf-cookie → 204 + XSRF-кука."""
    return ("GET", "/sanctum/csrf-cookie", sanctum())


def free_vacancy_response(handle: str = "hr_free") -> SyncResponse:
    return SyncResponse(200, {
        "contacts": [{"type": "telegram", "value": handle, "short_code": "x"}],
        "access_type": "free_vacancy", "remaining_attempts": None,
    })


def contacts_posts(sync) -> list[dict]:
    return [c for c in sync.calls if c["method"] == "POST"]


def resolve_post(handle: str = "hr_from_channel", vid: int = 1) -> dict:
    return {"id": 9, "text": f"Senior Dev {vid} в Acme Crypto. Опыт 3 года. "
                             f"Пишите @{handle}"}


# ------------------------------------------------------------- бесплатное ведро

def test_telegram_source_goes_to_contacts_and_delivers():
    """source=telegram → /contacts (безлимит), контакт в карточке, кнопка
    «Написать рекрутеру»; в БД вакансия с контактом (критерий приёмки 1)."""
    routes = fresh_routes([501])
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["contacts_free"] == 1
    assert stats["contacts_attempt"] == 0          # попытки не тратились
    assert stats["sent"] == 1 and stats["button"] == 0
    v = sender.vacancies[0]
    assert v.has_direct_contact
    assert v.primary_contact.value == "hr_free"
    assert v.primary_contact.source == "free_vacancy"   # origin = как добыт
    assert len(contacts_posts(sync)) == 1          # ровно один POST /contacts
    job = db.get_job(501)
    assert job["source"] == "hirify_rest"
    assert "hr_free" in str(job["tg_contacts"])
    db.close()


def test_contacts_cached_second_pass_no_second_call():
    """Кэш: повторная обработка той же вакансии берёт контакты из БД —
    /contacts по второму кругу не дёргается (для free_attempt это деньги)."""
    routes = fresh_routes([502])
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    # имитируем прошлый незавершённый цикл: contacts в кэше, доставки не было
    db.save_resolved(502, "502-senior-502-dev",
                     [{"kind": "username", "value": "hr_cached",
                       "display": "@hr_cached", "url": "https://t.me/hr_cached"}],
                     "free_vacancy", 1.0)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["prefetch"] == 1
    assert contacts_posts(sync) == []              # из кэша, без сети
    assert sender.vacancies[0].primary_contact.value == "hr_cached"
    db.close()


# ------------------------------------------------------------- scout / free_only

def test_scout_free_only_goes_nowhere():
    """source=scout + CONTACTS_POLICY=free_only: источник выкидывает карточку
    ещё ДО detail — ни открытия, ни /contacts, ни доставки, ни записи в БД
    (критерий приёмки 2)."""
    routes = fresh_routes([503], source="scout")
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, sync_routes, contacts_policy="free_only")
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["total"] == 0                     # до конвейера не дошло
    assert not any("/api/vacancies/503-" in c["url"] for c in sess.calls)
    assert contacts_posts(sync) == []              # и /contacts ни разу
    assert sender.vacancies == []
    assert db.get_job(503) is None                 # в БД тоже не попала
    db.close()


def test_catalog_traversal_priority_telegram_first():
    """Порядок обхода каталога (T4): telegram → свои (hirify/ru/ru_global)
    → scout/global — детали открываются именно в этом порядке (лимит
    MAX_PER_POLL достаётся бесплатному ведру первым)."""
    from datetime import datetime, timedelta, timezone

    from tests.test_hirify_rest import card_raw, listing

    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    mixed = [
        card_raw(701, source="scout", created_at=stamp, updated_at=stamp),
        card_raw(702, source="global", created_at=stamp, updated_at=stamp),
        card_raw(703, source="hirify", created_at=stamp, updated_at=stamp),
        card_raw(704, source="telegram", created_at=stamp, updated_at=stamp),
    ]
    routes = [("GET", "/api/vacancies?", listing(mixed))]
    for vid in (701, 702, 703, 704):
        routes.append(("GET", f"/api/vacancies/{vid}-",
                       FakeResponse(200, rest_detail_raw(vid, created_at=stamp,
                                                         updated_at=stamp))))
    mon, rest, sess, sync, sender, db = make_free_monitor(routes)
    details = asyncio.run(mon.rest_source.fetch_new(
        since=now - timedelta(minutes=30)))
    assert [d.card.vacancy_id for d in details] == [704, 703, 701, 702]
    db.close()


def test_catalog_free_only_drops_scout_before_detail():
    """free_only: scout/global не открываются вовсе (detail не запрашивается)
    — «платное море» не тратит даже бюджет запросов."""
    from datetime import datetime, timedelta, timezone

    from tests.test_hirify_rest import card_raw, listing

    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    cards = [
        card_raw(711, source="scout", created_at=stamp, updated_at=stamp),
        card_raw(712, source="telegram", created_at=stamp, updated_at=stamp),
    ]
    routes = [
        ("GET", "/api/vacancies?", listing(cards)),
        ("GET", "/api/vacancies/712-",
         FakeResponse(200, rest_detail_raw(712, created_at=stamp, updated_at=stamp))),
    ]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, contacts_policy="free_only")
    details = asyncio.run(mon.rest_source.fetch_new(
        since=now - timedelta(minutes=30)))
    assert [d.card.vacancy_id for d in details] == [712]
    assert not any("/api/vacancies/711-" in c["url"] for c in sess.calls)
    db.close()


def test_scout_free_then_resolve_takes_contact_via_resolve_only():
    """source=scout + free_then_resolve: вакансия проходит конвейер, но
    контакт — ТОЛЬКО резолвом в исходный пост; /contacts не вызывается
    вовсе (223k карьерных ссылок — не на что тратить попытки)."""
    routes = fresh_routes([504], source="scout")
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, sync_routes,
        posts_by_channel={"acme_hr_channel": [resolve_post(vid=504)]})
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["contacts_resolved"] == 1
    assert stats["contacts_attempt"] == 0
    assert contacts_posts(sync) == []              # /contacts не дёргали
    assert sender.vacancies[0].primary_contact.value == "hr_from_channel"
    db.close()


# ------------------------------------------------------- флаг автоматизации

def test_contacts_respects_automation_pause():
    """Пауза флага ЭТОГО аккаунта действует: /contacts не дёргаем вовсе
    (каждый POST по помеченному аккаунту лишь подтверждает флаг) —
    контакт сразу резолвом."""
    routes = fresh_routes([508])
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, sync_routes,
        posts_by_channel={"acme_hr_channel": [resolve_post(vid=508)]})
    mon._automation_until = time.time() + 3600  # пауза активна
    stats = asyncio.run(mon.poll_once(source="test"))
    assert contacts_posts(sync) == []               # POST не делали
    assert stats["contacts_resolved"] == 1          # достали резолвом
    assert stats["contacts_free"] == 0
    db.close()


def test_cookie_rotation_resets_automation_memory():
    """Смена cookie (ротация auth-воркфлоу) — чистая история: пауза и
    эскалация флага ПРОШЛОГО аккаунта не глушат /contacts нового —
    аккаунт №3 после флага аккаунта №2 не должен молчать сутки."""
    old_fp = hashlib.sha1(b"old-dead-cookie").hexdigest()[:16]
    routes = fresh_routes([509])
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, sync_routes,
        seed_settings={
            "automation_flags": "8",
            "automation_until": str(int(time.time() + 86400)),
            "automation_last_flag": str(int(time.time() - 60)),
            "automation_cookie_fp": old_fp,
        })
    assert mon._automation_flag_count == 0          # память сброшена на старте
    assert mon.automation_left_sec == 0.0
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["contacts_free"] == 1              # /contacts работает сразу
    assert len(contacts_posts(sync)) == 1
    assert sender.vacancies[0].has_direct_contact
    db.close()


def test_same_cookie_keeps_automation_memory():
    """Пауза относится к ТОЙ ЖЕ куке — сброса нет: память эскалации
    переживает рестарт рана (замещение ранов не обнуляет лестницу)."""
    cur_fp = hashlib.sha1(COOKIE.encode()).hexdigest()[:16]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        seed_settings={
            "automation_flags": "3",
            "automation_until": str(int(time.time() + 480 * 60)),
            "automation_last_flag": str(int(time.time() - 60)),
            "automation_cookie_fp": cur_fp,
        })
    assert mon._automation_flag_count == 3          # память на месте
    assert mon.automation_left_sec > 0
    db.close()


# ------------------------------------------------------- свои источники / политика

def test_own_source_free_only_goes_nowhere():
    """source=hirify (свой, платное ведро) + free_only: «просим только то,
    у чего контакт бесплатен» — карточка выкидывается источником ещё ДО
    detail (как scout): ни открытия, ни /contacts, ни доставки, ни БД.
    Кнопочных карточек от платных источников больше нет в принципе."""
    routes = fresh_routes([505], source="hirify")
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, sync_routes, contacts_policy="free_only")
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["total"] == 0
    assert not any("/api/vacancies/505-" in c["url"] for c in sess.calls)
    assert contacts_posts(sync) == []
    assert sender.vacancies == []
    assert stats["button"] == 0
    assert db.get_job(505) is None
    db.close()


def test_free_only_catalog_requests_direct_contact_filter():
    """free_only: каталог ПРОСИТ только вакансии с прямым контактом —
    листинг уходит с параметром contact_types=telegram (живая проверка
    07.12: фильтрует по source=telegram, все 15 слотов страницы)."""
    from datetime import datetime, timedelta, timezone

    from tests.test_hirify_rest import card_raw, listing

    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    cards = [card_raw(515, source="telegram", created_at=stamp, updated_at=stamp)]
    routes = [
        ("GET", "/api/vacancies?", listing(cards)),
        ("GET", "/api/vacancies/515-",
         FakeResponse(200, rest_detail_raw(515, created_at=stamp, updated_at=stamp))),
    ]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, contacts_policy="free_only")
    asyncio.run(mon.rest_source.fetch_new(since=now - timedelta(minutes=30)))
    listing_calls = [c for c in sess.calls if c["url"].endswith("/api/vacancies")]
    assert listing_calls, "листинг не запрашивался"
    assert all(c["params"].get("contact_types") == "telegram"
               for c in listing_calls)
    # а без free_only параметр не добавляется (wide-режим не меняет запрос)
    mon2, rest2, sess2, sync2, sender2, db2 = make_free_monitor(routes)
    asyncio.run(mon2.rest_source.fetch_new(since=now - timedelta(minutes=30)))
    listing2 = [c for c in sess2.calls if c["url"].endswith("/api/vacancies")]
    assert all("contact_types" not in c["params"] for c in listing2)
    db.close()
    db2.close()


def test_free_only_keeps_only_free_bucket_cards():
    """free_only: клиентский фильтр-страховка — из листинга (даже если
    серверный фильтр что-то пропустил) остаются только карточки
    бесплатного ведра (hirify_free_sources); scout/global/hirify/ru/
    ru_global не открываются вовсе."""
    from datetime import datetime, timedelta, timezone

    from tests.test_hirify_rest import card_raw, listing

    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    mixed = [
        card_raw(721, source="telegram", created_at=stamp, updated_at=stamp),
        card_raw(722, source="scout", created_at=stamp, updated_at=stamp),
        card_raw(723, source="hirify", created_at=stamp, updated_at=stamp),
        card_raw(724, source="ru", created_at=stamp, updated_at=stamp),
        card_raw(725, source="ru_global", created_at=stamp, updated_at=stamp),
        card_raw(726, source="global", created_at=stamp, updated_at=stamp),
    ]
    routes = [("GET", "/api/vacancies?", listing(mixed))]
    for vid in (721, 722, 723):
        routes.append(("GET", f"/api/vacancies/{vid}-",
                       FakeResponse(200, rest_detail_raw(vid, created_at=stamp,
                                                         updated_at=stamp))))
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, contacts_policy="free_only")
    details = asyncio.run(mon.rest_source.fetch_new(
        since=now - timedelta(minutes=30)))
    assert [d.card.vacancy_id for d in details] == [721]
    assert not any(f"/api/vacancies/{v}-" in c["url"] for c in sess.calls
                   for v in (722, 723))
    db.close()


def test_url_only_contacts_type_never_spends_attempt():
    """contacts_type=[url] (карьерная ссылка и так в apply_url): попытка не
    тратится даже на «своём» источнике — сразу резолв."""
    routes = fresh_routes([506], source="hirify", contacts_type="url")
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert contacts_posts(sync) == []              # попытку не потратили
    assert stats["contacts_attempt"] == 0
    assert stats["skip_no_contact"] == 1           # резолв не нашёл — кнопка
    assert stats["button"] == 1
    db.close()


def test_own_source_spends_attempt_when_left():
    """source=hirify + free_then_resolve + попытки есть: ОДНА попытка
    тратится, серверный remaining_attempts становится нашей подсказкой."""
    routes = fresh_routes([507], source="hirify")
    sync_routes = [
        xsrf_route(),
        ("POST", "/contacts", SyncResponse(200, {
            "contacts": [{"type": "telegram", "value": "hr_paid"}],
            "access_type": "free_attempt", "remaining_attempts": 2,
        })),
    ]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    assert mon._free_attempts_left == 3            # стартовая подсказка
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["contacts_attempt"] == 1
    assert mon._free_attempts_left == 2            # истина — из ответа
    assert sender.vacancies[0].primary_contact.value == "hr_paid"
    assert sender.vacancies[0].primary_contact.source == "free_attempt"
    db.close()


def test_zero_attempts_left_skips_contacts_call():
    """remaining_attempts исчерпан → следующий вызов /contacts НЕ делается
    вовсе (до сброса в полночь UTC): вакансия уходит в резолв (критерий 3)."""
    routes = fresh_routes([508], source="hirify")
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    mon._free_attempts_left = 0
    stats = asyncio.run(mon.poll_once(source="test"))
    assert contacts_posts(sync) == []              # вызова не было
    assert stats["skip_no_contact"] == 1 and stats["button"] == 1
    assert stats["contacts_attempt"] == 0
    db.close()


def test_midnight_utc_resets_attempts_hint():
    """Полночь UTC — счётчик-подсказка снова 3 (истина всё равно в ответе)."""
    mon, rest, sess, sync, sender, db = make_free_monitor([])
    mon._free_attempts_left = 0
    mon._attempts_day = "2000-01-01"               # «вчера»
    mon._reset_attempts_day_if_due()
    assert mon._free_attempts_left == 3
    db.close()


# ------------------------------------------------------------- наблюдаемость (T5)

def test_pass_log_line_one_per_pass(caplog):
    """(T5) Ровно ОДНА строка «hirify pass: …» на проход — со всеми полями
    политики: вёдра, попытки, сессия (критерии 2 и 3 читаются из неё)."""
    import logging
    from datetime import datetime, timedelta, timezone

    from tests.test_hirify_rest import card_raw, listing

    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    cards = [
        card_raw(510, source="telegram", created_at=stamp, updated_at=stamp),
        card_raw(511, source="scout", created_at=stamp, updated_at=stamp),
    ]
    routes = [("GET", "/api/vacancies?", listing(cards))]
    for vid, src in ((510, "telegram"), (511, "scout")):
        routes.append(("GET", f"/api/vacancies/{vid}-",
                       FakeResponse(200, rest_detail_raw(
                           vid, source=src, created_at=stamp, updated_at=stamp))))
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    with caplog.at_level(logging.INFO, logger="hirify.monitor"):
        stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["total"] == 2
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("hirify pass:")]
    assert len(lines) == 1
    line = lines[0]
    assert "fetched=2" in line
    assert "telegram=1" in line and "scout=1" in line
    assert "contacts_free=1" in line
    assert "contacts_attempt=0" in line      # попытки — только на бесплатном ведре
    assert "skip_no_contact=1" in line       # scout: резолв пуст
    assert "attempts_left=3" in line         # счётчик не тронут
    assert "session=ok" in line
    db.close()


def test_pass_log_line_session_expired(caplog):
    """Протухшая сессия видна в строке прохода: session=expired (и алерт
    админу уже улетел — ровно один)."""
    import logging

    from tests.test_contacts_access import SyncResponse

    routes = fresh_routes([512])
    sync_routes = [
        xsrf_route(),
        ("POST", "/contacts", SyncResponse(401, {
            "code": None, "message": "Authentication required"})),
    ]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)

    async def scenario():
        stats = await mon.poll_once(source="test")
        await asyncio.sleep(0.05)  # fire-and-forget алерт
        return stats

    with caplog.at_level(logging.INFO, logger="hirify.monitor"):
        asyncio.run(scenario())
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("hirify pass:")]
    assert len(lines) == 1 and "session=expired" in lines[0]
    db.close()


# ------------------------------------------------------------- БД бесплатной эпохи (T6)

def test_access_type_written_for_taken_vacancy():
    """(T6, критерий 5) access_type ответа /contacts пишется в jobs для
    каждой взятой вакансии; контакты — в таблице contacts с origin."""
    routes = fresh_routes([801])
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    asyncio.run(mon.poll_once(source="test"))
    job = db.get_job(801)
    assert job["access_type"] == "free_vacancy"
    # таблица контактов: kind/value/display/origin
    rows = db.job_contacts(801)
    assert rows and rows[0]["origin"] == "free_vacancy"
    assert rows[0]["value"] == "hr_free" and rows[0]["display"] == "@hr_free"
    # кэш resolved хранит то же происхождение
    assert db.get_resolved(801)["source"] == "free_vacancy"
    db.close()


def test_resolve_origin_stored_without_access_type():
    """Резолв: контакты в таблице с origin=resolve; access_type не спрашивали
    у сервера — остаётся NULL (честно: не знаем)."""
    routes = fresh_routes([802], source="scout")
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, [], posts_by_channel={
            "acme_hr_channel": [resolve_post(handle="hr_res", vid=802)]})
    asyncio.run(mon.poll_once(source="test"))
    job = db.get_job(802)
    assert job["access_type"] is None
    assert db.job_contacts(802)[0]["origin"] == "resolve"
    assert db.get_resolved(802)["source"] == "resolve"
    db.close()


def test_attempt_spend_counted_in_db_and_survives_restart():
    """(T6) Потраченная попытка — в contact_attempts (день UTC); новый
    монитор на той же БД не гадает: подсказка = 3 − потрачено."""
    from app.monitor import FREE_ATTEMPTS_PER_DAY

    routes = fresh_routes([803], source="hirify")
    sync_routes = [
        xsrf_route(),
        ("POST", "/contacts", SyncResponse(200, {
            "contacts": [{"type": "telegram", "value": "hr_x"}],
            "access_type": "free_attempt", "remaining_attempts": 2,
        })),
    ]
    mon, rest, sess, sync, sender, db = make_free_monitor(routes, sync_routes)
    asyncio.run(mon.poll_once(source="test"))
    from app.monitor import _utc_today
    assert db.contact_attempts_used(_utc_today()) == 1
    # «рестарт» рана на той же БД: подсказка восстановлена из счётчика
    mon2 = Monitor(mon.client, db, sender, mon.cfg, rest_client=rest)
    mon2._channels = FakeChannelClient({})
    assert mon2._free_attempts_left == FREE_ATTEMPTS_PER_DAY - 1
    # другой день — другой счётчик ( полночь UTC = новые сутки)
    assert db.contact_attempts_used("2000-01-01") == 0
    db.close()


def test_db_contacts_and_attempts_roundtrip():
    """Прямой контракт БД: save_contacts перезаписывает контакты вакансии,
    bump_contact_attempt инкрементирует счётчик дня."""
    import tempfile
    from pathlib import Path

    from app.db import Database

    db = Database(Path(tempfile.mkdtemp(prefix="hirify_t6_")) / "t.db")
    db.add_job(900, "dev", "https://hirify.me/jobs/900-dev")
    db.save_contacts(900, [
        {"kind": "telegram", "value": "a", "display": "@a"},
        {"kind": "email", "value": "x@y.z", "display": "x@y.z"},
    ], "free_attempt")
    rows = db.job_contacts(900)
    assert len(rows) == 2 and {r["origin"] for r in rows} == {"free_attempt"}
    # перезапись — не накопление
    db.save_contacts(900, [{"kind": "telegram", "value": "b",
                            "display": "@b"}], "resolve")
    assert len(db.job_contacts(900)) == 1
    assert db.job_contacts(900)[0]["origin"] == "resolve"
    # счётчик попыток: день-ключ
    assert db.contact_attempts_used("2026-12-05") == 0
    assert db.bump_contact_attempt("2026-12-05") == 1
    assert db.bump_contact_attempt("2026-12-05") == 2
    assert db.contact_attempts_used("2026-12-05") == 2
    assert db.contact_attempts_used("2026-12-06") == 0
    # access_type пишется и чистится
    db.set_job_access_type(900, "free_attempt")
    assert db.get_job(900)["access_type"] == "free_attempt"
    db.set_job_access_type(900, None)
    assert db.get_job(900)["access_type"] is None
    db.close()


def test_cached_contacts_json_carries_origin():
    """cached_as_json/contacts_from_cached: origin переживает круг через БД
    (kind/value/display/origin — формат T6)."""
    from app.parsing import TGContact
    from app.resolver import cached_as_json, contacts_from_cached

    tg = [TGContact("username", "hr", "@hr", "https://t.me/hr", "free_attempt")]
    js = cached_as_json(tg)
    assert js[0]["origin"] == "free_attempt"
    back = contacts_from_cached(js)
    assert back[0].source == "free_attempt"
    assert (back[0].value, back[0].display) == ("hr", "@hr")
    # легаси-записи без origin — как раньше (источник «cached»)
    legacy = contacts_from_cached([{"kind": "username", "value": "old",
                                    "display": "@old", "url": ""}])
    assert legacy[0].source == "cached"
