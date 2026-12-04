"""Тесты политики контактов бесплатной эпохи (T3/T4) на уровне монитора:

  · source=telegram → POST /contacts (безлимитное ведро);
  · source=scout при CONTACTS_POLICY=free_only → мимо вообще (даже detail
    не открывается: фильтр на клиенте, сразу после recent());
  · source=scout при free_then_resolve → контакт ТОЛЬКО резолвом, /contacts
    не дёргается вовсе;
  · свой источник (hirify/ru/ru_global) при free_only → skip_paid_source;
  · contacts_type=["url"] → попытка не тратится (карьерная ссылка и так в
    apply_url).

Без сети: REST-клиент и синхронная сессия /contacts — фейки.
"""
from __future__ import annotations

import asyncio
import tempfile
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
                      posts_by_channel=None, **cfg_over):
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


# ------------------------------------------------------- свои источники / политика

def test_own_source_free_only_marks_skip_paid_source():
    """source=hirify (свой, платное ведро) + free_only: skip_paid_source,
    попытки не тратятся, карточка уходит с кнопкой (резолв не ищем)."""
    routes = fresh_routes([505], source="hirify")
    sync_routes = [xsrf_route(), ("POST", "/contacts", free_vacancy_response())]
    mon, rest, sess, sync, sender, db = make_free_monitor(
        routes, sync_routes, contacts_policy="free_only")
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["skip_paid_source"] == 1
    assert contacts_posts(sync) == []
    assert stats["sent"] == 1 and stats["button"] == 1
    assert not sender.vacancies[0].has_direct_contact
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
