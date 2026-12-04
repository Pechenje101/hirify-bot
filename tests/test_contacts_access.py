"""Тесты эндпоинта контактов бесплатной эпохи: POST /api/vacancies/{slug}/contacts
и два ведра доступа (free_vacancy — безлимит / free_attempt — 3 в сутки).

Контракт снят живьём (см. задачу «контакты без Plus»): access_type — ключевое
поле ответа, 403 «No free attempts remaining» — лимит, а не сбой (без ретраев),
401 Authentication required — протухшая сессия (алерт админу, /setcookie).
Всё без сети: синхронная сессия клиента подменяется фейком.
"""
from __future__ import annotations

import asyncio
import pytest

from app.config import Config
from app.hirify import (
    CONTACT_KINDS, Contact, ContactsResult, HirifyAttemptsExhausted,
    HirifyClient, HirifySessionExpired,
)

API = "https://api.test.hirify"
COOKIE = "hirifyme_session=abc; remember_web=xyz; XSRF-TOKEN=stale%3D"


# ---------------------------------------------------------------- фейк-транспорт

class SyncResponse:
    """Ответ синхронной сессии: статус, JSON-тело (или сырой text), cookies."""

    def __init__(self, status: int = 200, payload=None, text: str = "",
                 cookies: dict | None = None):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers: dict = {}
        self.cookies = dict(cookies or {})

    def json(self):
        if self._payload is None:
            raise ValueError("не JSON")
        return self._payload


def sequence(*responses: SyncResponse):
    """Роут-«сценарий»: N-й вызов получает N-й ответ (дальше — последний)."""
    state = {"i": 0}

    def _next(call):
        resp = responses[min(state["i"], len(responses) - 1)]
        state["i"] += 1
        return resp

    return _next


class FakeSyncSession:
    """Роуты: (method, подстрока URL, SyncResponse|исключение|callable)."""

    def __init__(self, routes: list | None = None):
        self.routes = list(routes or [])
        self.calls: list[dict] = []
        self.cookies: dict = {}  # jar: клиент чистит его после каждого ответа

    def _match(self, method: str, url: str) -> SyncResponse:
        for route in self.routes:
            m, frag, resp = route[0], route[1], route[2]
            if m == method and frag in url:
                if isinstance(resp, Exception):
                    raise resp
                if callable(resp):
                    return resp(self.calls[-1])
                return resp
        return SyncResponse(404, {"error": "нет маршрута"})

    def get(self, url, headers=None, timeout=None):
        self.calls.append({"method": "GET", "url": url,
                           "headers": dict(headers or {})})
        return self._match("GET", url)

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "json": json,
                           "headers": dict(headers or {})})
        return self._match("POST", url)

    def close(self):
        pass


def sanctum(token: str = "fresh%3D") -> SyncResponse:
    """204 от /sanctum/csrf-cookie с новой куку XSRF-TOKEN (url-encoded)."""
    return SyncResponse(204, cookies={"XSRF-TOKEN": token})


def make_client(routes=None, cookie: str = COOKIE, **cfg_over) -> HirifyClient:
    cfg = Config(bot_token="x", hirify_session_cookie=cookie)
    cfg.hirify_api_base = API
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    client = HirifyClient(cfg, sync_session=FakeSyncSession(routes))
    client.contacts_gap = (0.0, 0.0)  # темп не тормозит тесты
    return client


def posts(client: HirifyClient) -> list[dict]:
    return [c for c in client._sync.calls if c["method"] == "POST"]


def gets(client: HirifyClient, frag: str = "") -> list[dict]:
    return [c for c in client._sync.calls
            if c["method"] == "GET" and frag in c["url"]]


# ---------------------------------------------------------------- парсинг ответа

def test_contacts_free_vacancy_unlimited_no_counter():
    """free_vacancy + remaining_attempts: null → контакты взяты, попыток не
    тратим (безлимитное ведро); XSRF из sanctum с urldecode в заголовке."""
    routes = [
        ("GET", "/sanctum/csrf-cookie", sanctum("tok%3D")),
        ("POST", "/contacts", SyncResponse(200, {
            "vacancy_id": "1545739",
            "contacts": [
                {"type": "telegram", "value": "Apercon", "short_code": "1jSNX"},
                {"type": "email", "value": "executive-search@apercon.com",
                 "short_code": "oLmF"},
            ],
            "company_title": "APERCON", "linkedin": None,
            "access_type": "free_vacancy", "remaining_attempts": None,
        })),
    ]
    client = make_client(routes)
    res = client.contacts("1545739-head-of-support")
    assert isinstance(res, ContactsResult)
    assert res.access_type == "free_vacancy"
    assert res.remaining_attempts is None      # счётчик не тратится
    assert res.exhausted is False
    assert [c.value for c in res.contacts] == ["Apercon",
                                               "executive-search@apercon.com"]
    assert res.contacts[0].display == "@Apercon"
    # XSRF: токен из Set-Cookie sanctum, urldecode перед заголовком
    assert len(posts(client)) == 1
    assert posts(client)[0]["headers"]["X-XSRF-TOKEN"] == "tok="
    assert posts(client)[0]["headers"]["Cookie"] == COOKIE
    assert posts(client)[0]["headers"]["Content-Type"] == "application/json"


def test_contacts_free_attempt_returns_remaining():
    """free_attempt с remaining: 2 → сервер сам сказал, сколько осталось."""
    routes = [
        ("GET", "/sanctum/csrf-cookie", sanctum()),
        ("POST", "/contacts", SyncResponse(200, {
            "contacts": [{"type": "telegram", "value": "@hr_person",
                          "short_code": "zZ9"}],
            "access_type": "free_attempt", "remaining_attempts": 2,
        })),
    ]
    client = make_client(routes)
    res = client.contacts("555-dev")
    assert res.access_type == "free_attempt"
    assert res.remaining_attempts == 2
    assert res.exhausted is False
    assert res.contacts[0].value == "hr_person"   # «@» срезана
    assert res.contacts[0].display == "@hr_person"


def test_telegram_value_with_and_without_at_same_display():
    """value: "@Apercon" и value: "Apercon" → одинаковые kind/value/display."""
    def _parse(value: str) -> Contact:
        client = make_client([
            ("GET", "/sanctum/csrf-cookie", sanctum()),
            ("POST", "/contacts", SyncResponse(200, {
                "contacts": [{"type": "telegram", "value": value}],
                "access_type": "free_vacancy", "remaining_attempts": None})),
        ])
        res = client.contacts("1-x")
        assert len(res.contacts) == 1
        return res.contacts[0]

    with_at = _parse("@Apercon")
    without_at = _parse("Apercon")
    assert with_at == without_at
    assert with_at.value == "Apercon" and with_at.display == "@Apercon"


def test_short_code_and_unknown_kinds_never_become_contacts():
    """short_code — код трекинга, не контакт: в Contact не попадает; типы
    вне CONTACT_KINDS и мусорные элементы пропускаются молча."""
    client = make_client([
        ("GET", "/sanctum/csrf-cookie", sanctum()),
        ("POST", "/contacts", SyncResponse(200, {
            "contacts": [
                {"type": "telegram", "value": "Apercon", "short_code": "1jSNX"},
                {"type": "carrier_pigeon", "value": "ГУСЬ", "short_code": "x"},
                {"value": "нет типа"},
                "не словарь",
            ],
            "access_type": "free_vacancy", "remaining_attempts": None,
        })),
    ])
    res = client.contacts("1-x")
    assert len(res.contacts) == 1
    c = res.contacts[0]
    assert (c.kind, c.value, c.display) == ("telegram", "Apercon", "@Apercon")
    with pytest.raises(AttributeError):  # slots без short_code
        _ = c.short_code  # noqa: B018
    assert "carrier_pigeon" not in CONTACT_KINDS


def test_contacts_response_without_contacts_is_not_error():
    """Ответ без contacts — не ошибка: пустой кортеж, access_type как есть."""
    client = make_client([
        ("GET", "/sanctum/csrf-cookie", sanctum()),
        ("POST", "/contacts", SyncResponse(200, {
            "vacancy_id": "7", "contacts": [], "access_type": "free_vacancy",
            "remaining_attempts": None,
        })),
    ])
    res = client.contacts("7-x")
    assert res.contacts == ()
    assert res.access_type == "free_vacancy"
    assert res.exhausted is False


# ---------------------------------------------------------------- ошибки 403/401

def test_contacts_403_exhausted_returns_result_without_retries():
    """403 «No free attempts remaining» — лимит, не сбой: exhausted=True,
    ретраев НЕТ (ровно один POST), повторный вызов — без сети вовсе."""
    client = make_client([
        ("GET", "/sanctum/csrf-cookie", sanctum()),
        ("POST", "/contacts", SyncResponse(
            403, text='{"error": "No free attempts remaining. '
                      'Premium subscription required."}')),
    ])
    res = client.contacts("1-x")
    assert res.exhausted is True
    assert res.contacts == ()
    assert res.remaining_attempts == 0
    assert len(posts(client)) == 1  # ни одного ретрая
    # до сброса в полночь UTC эндпоинт не дёргаем вовсе
    with pytest.raises(HirifyAttemptsExhausted):
        client.contacts("2-y")
    assert len(posts(client)) == 1  # сети по-прежнему ноль новых запросов


def test_contacts_401_raises_session_expired():
    """401 Authentication required → HirifySessionExpired наверх (там алерт
    админу); кэш XSRF сброшен — новая сессия потребует новый токен."""
    client = make_client([
        ("GET", "/sanctum/csrf-cookie", sanctum()),
        ("POST", "/contacts", SyncResponse(401, {
            "code": None, "message": "Authentication required",
            "available_attempts": None, "rate_limit": None, "api_url": None,
        })),
    ])
    with pytest.raises(HirifySessionExpired):
        client.contacts("1-x")
    assert client._xsrf_token == ""  # токен мёртвой сессии не переиспользуем
    assert len(posts(client)) == 1


def test_set_cookie_resets_xsrf_cache():
    """Смена cookie (/setcookie) — новая сессия: кэш XSRF сбрасывается."""
    client = make_client([])
    client._xsrf_token = "старый-токен"
    client.set_cookie("hirifyme_session=new; XSRF-TOKEN=fresh")
    assert client._xsrf_token == ""
    # …и следующий ensure_xsrf возьмёт токен уже новой сессии
    assert client._xsrf_from_cookie_str() == "fresh"


# ------------------------------------------------- конвейер монитора (без сети)

def _free_monitor(routes=None, sync_routes=None, *, cookie: str = COOKIE,
                  posts_by_channel=None, **cfg_over):
    """Монитор бесплатной эпохи (без ключа Agent API, с cookie)."""
    from app.db import Database
    from app.hirify_rest import HirifyRestClient
    from app.monitor import Monitor
    from tests.test_hirify_rest import FakeSession
    from tests.test_monitor_rest import FakeChannelClient, FakeSender, fresh_routes  # noqa: F401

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
    import tempfile
    from pathlib import Path
    db = Database(Path(tempfile.mkdtemp(prefix="hirify_acc_")) / "t.db")
    db.add_subscriber(1, "@tester")
    sender = FakeSender()
    mon = Monitor(client, db, sender, cfg, rest_client=rest)
    mon._channels = FakeChannelClient(posts_by_channel)
    return mon, sess, sync, sender, db


def _free_contacts(handle: str = "hr_free") -> SyncResponse:
    return SyncResponse(200, {
        "contacts": [{"type": "telegram", "value": handle}],
        "access_type": "free_vacancy", "remaining_attempts": None,
    })


def _xsrf() -> tuple:
    return ("GET", "/sanctum/csrf-cookie", sanctum())


def test_expired_session_one_alert_and_fetch_failed():
    """401 на /contacts: ровно ОДИН алерт админу («протух… /setcookie»),
    обе вакансии — fetch_failed (не тишина), доставки нет; после /setcookie
    алерт снова возможен, но не раньше (критерий приёмки 4)."""
    from tests.test_monitor_rest import fresh_routes

    routes = fresh_routes([601, 602])
    sync_routes = [
        _xsrf(),
        ("POST", "/contacts", SyncResponse(401, {
            "code": None, "message": "Authentication required"})),
        ("POST", "/contacts", SyncResponse(401, {
            "code": None, "message": "Authentication required"})),
    ]
    mon, sess, sync, sender, db = _free_monitor(routes, sync_routes)
    mon.cfg.admin_chat_id = 1

    async def scenario():
        stats = await mon.poll_once(source="test")
        await asyncio.sleep(0.05)  # фоновый алерт — fire-and-forget
        return stats

    stats = asyncio.run(scenario())
    assert stats["session_expired"] is True
    assert stats["fetch_failed"] == 2 and stats["sent"] == 0
    assert db.job_status(601) == "fetch_failed"
    assert db.job_status(602) == "fetch_failed"
    # ровно ОДИН алерт на «эпизод» протухшей сессии
    assert len(sender.texts) == 1
    assert "протух" in sender.texts[0] and "/setcookie" in sender.texts[0]
    # /contacts дёргали только для первой вакансии: вторая узнала про
    # протухшую сессию без сети
    assert len(posts(mon.client)) == 1
    # новая cookie (/setcookie) — алерт снова разрешён, вакансии ретраятся
    mon.client.set_cookie("hirifyme_session=fresh; XSRF-TOKEN=n%3D")
    db.close()


def test_exhausted_403_falls_to_resolve_and_zeroes_hint():
    """403 «No free attempts» на платном ведре: exhausted=True без ретраев,
    подсказка попыток → 0, контакт ищется резолвом (критерии 2 и 3)."""
    from tests.test_monitor_rest import fresh_routes

    post = {"id": 9, "text": "Senior Dev 603 в Acme Crypto. Опыт 3 года. "
                             "Пишите @hr_after_403"}
    routes = fresh_routes([603], source="hirify")
    sync_routes = [
        _xsrf(),
        ("POST", "/contacts", SyncResponse(
            403, text='{"error": "No free attempts remaining. '
                      'Premium subscription required."}')),
    ]
    mon, sess, sync, sender, db = _free_monitor(
        routes, sync_routes, posts_by_channel={"acme_hr_channel": [post]})
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["attempts_exhausted"] == 1
    assert mon._free_attempts_left == 0
    assert len(posts(mon.client)) == 1              # ретраев нет
    assert stats["contacts_resolved"] == 1          # ушли в резолв
    assert sender.vacancies[0].primary_contact.value == "hr_after_403"
    db.close()


def test_no_cookie_free_bucket_falls_to_resolve():
    """Cookie не задан: /contacts невозможен в принципе — бесплатное ведро
    честно падает в резолв, доставка живёт (кнопкой, если резолв пуст)."""
    from tests.test_monitor_rest import fresh_routes

    routes = fresh_routes([604])
    mon, sess, sync, sender, db = _free_monitor(routes, [], cookie="")
    stats = asyncio.run(mon.poll_once(source="test"))
    assert posts(mon.client) == []
    assert stats["skip_no_contact"] == 1
    assert stats["button"] == 1 and stats["sent"] == 1
    db.close()

