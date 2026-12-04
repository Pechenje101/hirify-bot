"""Тесты официального REST/Agent-клиента (app/hirify_rest.py) — БЕЗ сети.

Фейк-сессия подменяет транспорт: проверяются конверт ok/data, карта ошибок
по error.code, локальные бюджеты (4500/сутки, reveal), защитный разбор
reveal-passthrough и анти-скрейпинг ограничения (≤3 страниц каталога).
"""
from __future__ import annotations

import logging
from urllib.parse import urlencode  # noqa: F401 — используется фейк-сессией

import pytest

from app.config import Config
from app.hirify_rest import (
    Contact, HirifyApiError, HirifyAuthError, HirifyQuotaError,
    HirifyRestClient, VacancyCard, VacancyDetail, extract_contacts,
)

API = "https://api.test.hirify"


# ---------------------------------------------------------------- фейк-транспорт

class FakeResponse:
    def __init__(self, status: int = 200, payload=None, headers: dict | None = None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("не JSON")
        return self._payload


class FakeSession:
    """Роуты: список (method, подстрока пути, ответ|исключение, [счётчик])."""

    def __init__(self, routes: list | None = None):
        self.routes = list(routes or [])
        self.calls: list[tuple] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": dict(params or {}),
                           "json": json, "headers": dict(headers or {})})
        # маршруты матчатся по «url?query» — так виден и номер страницы
        match_key = url + ("?" + urlencode(self.calls[-1]["params"]) if self.calls[-1]["params"] else "")
        for route in self.routes:
            m, frag, resp = route[0], route[1], route[2]
            if m == method and frag in match_key:
                if len(route) > 3:
                    route[3][0] += 1  # счётчик срабатываний
                if isinstance(resp, Exception):
                    raise resp
                if callable(resp):
                    return resp(self.calls[-1])
                return resp
        return FakeResponse(404, {"ok": False, "error": {"code": "not_found", "message": "нет маршрута"}})


def make_client(routes=None, **cfg_over) -> HirifyRestClient:
    cfg = Config(bot_token="x")
    cfg.hirify_source_mode = "rest"
    cfg.hirify_api_base = API
    cfg.hirify_agent_key = "test-agent-key-DO-NOT-LEAK"
    cfg.hirify_list_pages = 2
    cfg.hirify_daily_budget = 4500
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    sess = FakeSession(routes)
    return HirifyRestClient(cfg, session=sess, min_gap=0.0), sess


def listing(items: list[dict], last_page: int = 1) -> FakeResponse:
    """Laravel-пагинатор публичного каталога (без ok-конверта)."""
    return FakeResponse(200, {
        "current_page": 1, "per_page": 15, "total": len(items),
        "last_page": last_page, "from": 1, "to": len(items),
        "next_page_url": None, "data": items,
    })


def card_raw(vid: int, **over) -> dict:
    raw = {
        "id": vid, "slug": f"{vid}-senior-{vid}-dev", "title": f"Senior Dev {vid}",
        "company_title": "Acme Crypto", "tldr": "Коротко о вакансии",
        "work_format": ["remote"], "remote_type": "global",
        "grades": [{"name": "Senior"}], "salary": {"min": 3000, "max": 5000, "currency": "USD"},
        "source": "telegram", "contacts_type": "telegram",
        "is_scam": False, "can_apply_directly": True, "valid_through": "2027-01-01",
        "created_at": "2026-12-04T10:00:00.000000Z", "updated_at": "2026-12-04T10:00:00.000000Z",
    }
    raw.update(over)
    return raw


# ---------------------------------------------------------------- публичный слой

def test_list_page_returns_cards_and_last_page():
    """Каталог: Laravel-пагинатор без конверта → карточки + last_page;
    per_page в запрос НЕ отправляем (сервер его игнорирует)."""
    items = [card_raw(i) for i in range(1, 16)]
    client, sess = make_client([("GET", "/api/vacancies?", listing(items, last_page=7))])
    cards, last_page = client.list_page(page=1, work_format="remote")
    assert len(cards) == 15
    assert last_page == 7
    assert cards[0].vacancy_id == 1
    assert cards[0].company == "Acme Crypto"
    assert cards[0].salary == "3 000 – 5 000 USD"
    assert cards[0].contacts_type == "telegram"
    call = sess.calls[0]
    assert call["params"].get("page") == 1
    assert call["params"].get("work_format") == "remote"
    assert "per_page" not in call["params"]  # никогда не отправляем в публичный листинг
    assert "Authorization" not in call["headers"]  # публичный слой — без ключа


def test_recent_reads_configured_pages_and_stops_at_last_page():
    """recent: страницы 1..HIRIFY_LIST_PAGES, стоп по last_page/пустой странице."""
    page1 = [card_raw(i) for i in range(1, 16)]
    page2 = [card_raw(i) for i in range(16, 25)]  # 9 записей — хвост
    client, sess = make_client([
        ("GET", "page=1", listing(page1, last_page=2)),
        ("GET", "page=2", listing(page2, last_page=2)),
    ])
    cards = client.recent()
    assert len(cards) == 24
    assert client.day_count == 2  # по одному запросу на страницу


def test_recent_stops_when_page_full_but_last_page_reached():
    client, _ = make_client([("GET", "/api/vacancies", listing([card_raw(1)], last_page=1))])
    assert len(client.recent()) == 1
    assert client.day_count == 1  # глубже не ходим: page=1 ≥ last_page=1


def test_recent_more_than_3_pages_is_config_error():
    """Анти-скрейпинг: глубже 3 страниц каталога — громкая ошибка конфигурации."""
    client, sess = make_client([("GET", "/api/vacancies", listing([card_raw(1)]))])
    with pytest.raises(ValueError, match="анти-скрейпинг"):
        client.recent(pages=4)
    assert len(sess.calls) == 0  # даже не начали


def test_config_rejects_list_pages_over_3(monkeypatch):
    """HIRIFY_LIST_PAGES>3 ломает конфиг на старте (падать громко)."""
    monkeypatch.setenv("HIRIFY_LIST_PAGES", "5")
    with pytest.raises(ValueError, match="HIRIFY_LIST_PAGES"):
        Config(bot_token="x")


def test_detail_builds_vacancy_detail_defensively():
    raw = card_raw(101, text="Описание с %contact_placeholder% и <br />",
                   clear_text="Описание без разметки",
                   application_channel="@acme_hr",
                   contacts_type="telegram", original_title="DEV (original)")
    client, _ = make_client([("GET", "/api/vacancies/101-senior", FakeResponse(200, raw))])
    d = client.detail("101-senior")
    assert isinstance(d, VacancyDetail)
    assert d.card.vacancy_id == 101
    assert "%contact_placeholder%" in d.text
    assert d.application_channel == "@acme_hr"
    assert d.has_contacts
    # недокументированные поля не теряются
    assert d.raw["valid_through"] == "2027-01-01"


def test_facets_returns_dict():
    client, _ = make_client([("GET", "/api/vacancies/facets",
                              FakeResponse(200, {"groups": [], "count": 26}))])
    assert client.facets() == {"groups": [], "count": 26}


# ---------------------------------------------------------------- конверт и ошибки

def test_agent_envelope_unwrapped_to_data():
    client, _ = make_client([("GET", "/api/agent/me", FakeResponse(200, {
        "ok": True, "data": {"plan": "plus", "remaining": 4999}, "meta": {}}))],
        hirify_agent_key="k")
    acc = client.account()
    assert acc == {"plan": "plus", "remaining": 4999}
    assert client.remaining() == 4999


def test_401_maps_to_auth_error_and_never_leaks_key(caplog):
    """401 → HirifyAuthError; ключ не в тексте исключения и не в логах."""
    client, sess = make_client([("GET", "/api/agent/me", FakeResponse(401, {
        "ok": False, "error": {"code": "unauthenticated", "message": "ключ битый"}}))])
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HirifyAuthError) as ei:
            client.account()
    assert "test-agent-key-DO-NOT-LEAK" not in str(ei.value)
    assert "test-agent-key-DO-NOT-LEAK" not in str(ei.value.details)
    for rec in caplog.records:
        assert "test-agent-key-DO-NOT-LEAK" not in rec.getMessage()
    # но в ЗАПРОСЕ ключ был (Authorization: Bearer …)
    auth_hdrs = [c["headers"].get("Authorization") for c in sess.calls]
    assert all(h and h.startswith("Bearer ") for h in auth_hdrs)


def test_429_quota_error_with_retry_after_header_and_body():
    """429: retry_after из заголовка Retry-After, затем из error.retry_after."""
    client, _ = make_client([("GET", "/api/vacancies", FakeResponse(
        429, {"ok": False, "error": {"code": "reasonable_rate_limit_exceeded",
                                     "retry_after": 900}},
        headers={"Retry-After": "120"}))])
    with pytest.raises(HirifyQuotaError) as ei:
        client.list_page()
    assert ei.value.retry_after == 120.0

    client2, _ = make_client([("GET", "/api/vacancies", FakeResponse(
        429, {"ok": False, "error": {"code": "rate_limited", "retry_after": 777}}))])
    with pytest.raises(HirifyQuotaError) as ei2:
        client2.list_page()
    assert ei2.value.retry_after == 777.0
    assert ei2.value.code == "rate_limited"


def test_error_codes_map_to_exception_types():
    """Логика только по error.code: quota/auth/прочее — свои типы."""
    cases = [
        ("quota_exhausted", HirifyQuotaError),
        ("missing_ability", HirifyAuthError),
        ("access_restricted", HirifyAuthError),
        ("validation_failed", HirifyApiError),
        ("not_found", HirifyApiError),
        ("internal_error", HirifyApiError),
    ]
    for code, exc_type in cases:
        client, _ = make_client([("POST", "/reveal", FakeResponse(409, {
            "ok": False, "error": {"code": code, "message": "m"}}))],
            hirify_agent_key="k")
        with pytest.raises(exc_type) as ei:
            client.reveal(1)
        assert ei.value.code == code


def test_local_daily_budget_exhausted_fails_without_network():
    """4501-й запрос за сутки падает ЛОКАЛЬНО — транспорт даже не вызывается."""
    client, sess = make_client([("GET", "/api/vacancies", listing([card_raw(1)]))])
    client._day_key = client._utc_today()  # сутки «уже идут»
    client._day_count = 4500  # имитируем израсходованный бюджет
    with pytest.raises(HirifyQuotaError) as ei:
        client.list_page()
    assert ei.value.code == "local_daily_budget"
    assert ei.value.retry_after > 0
    assert len(sess.calls) == 0  # без сети


def test_local_budget_resets_next_utc_day():
    client, _ = make_client([("GET", "/api/vacancies", listing([card_raw(1)]))])
    client._day_count = 4500
    client._day_key = "2000-01-01"  # «вчера»
    cards, _last = client.list_page()  # новые сутки — счётчик с нуля
    assert len(cards) == 1
    assert client.day_count == 1


def test_agent_endpoint_without_key_raises_auth_without_network():
    """Agent-запрос без ключа → HirifyAuthError сразу, без похода в сеть."""
    client, sess = make_client([("GET", "/api/agent/me", FakeResponse(200, {}))],
                               hirify_agent_key="")
    with pytest.raises(HirifyAuthError):
        client.account()
    assert len(sess.calls) == 0


def test_get_retries_on_5xx_then_succeeds():
    """GET ретраится на 5xx с бэкоффом; POST — нет (спека: не повторять записи)."""
    calls = {"n": 0}

    def flaky(call):
        calls["n"] += 1
        if calls["n"] < 3:
            return FakeResponse(503, None)
        return listing([card_raw(1)])

    client, _ = make_client([("GET", "/api/vacancies", flaky)])
    cards, _ = client.list_page()
    assert len(cards) == 1 and calls["n"] == 3


def test_post_not_retried_blindly():
    n = {"count": 0}

    def always_500(call):
        n["count"] += 1
        return FakeResponse(500, None)

    client, _ = make_client([("POST", "/reveal", always_500)], hirify_agent_key="k")
    with pytest.raises(HirifyApiError):
        client.reveal(1)
    assert n["count"] == 1  # одна попытка: записи вслепую не повторяем


def test_deprecated_filter_keys_never_sent():
    """remote_type/regions/excluded_* — «not accepted» (422): не отправляем НИГДЕ."""
    client, sess = make_client([("GET", "/api/vacancies", listing([card_raw(1)]))])
    client.list_page(remote_type="global", regions=["EU"], excluded_regions=["US"],
                     work_format="remote", page=1)
    p = sess.calls[0]["params"]
    assert "remote_type" not in p and "regions" not in p and "excluded_regions" not in p
    assert p.get("work_format") == "remote"


# ---------------------------------------------------------------- reveal

def test_reveal_arbitrary_shape_extracts_contacts():
    """reveal-passthrough без схемы: рекурсивный разбор строк произвольной
    вложенности; служебные хэндлы/пути отброшены."""
    data = {
        "how_to_apply": "Пишите @hr_manager или https://t.me/acme_jobs/42",
        "extra": {"email": "jobs@acme.io", "careers": "https://acme.io/careers"},
        "junk": ["t.me/share?url=x", "https://t.me/joinchat/abc", "@hirify",
                 "https://hirify.me/jobs/101-x", "telegram: @durov"],
        "tg_user": "tg://user?id=123456789",
        "tg_link_dup": "https://t.me/dup_handle",
    }
    client, _ = make_client([("POST", "/reveal", FakeResponse(200, {"ok": True, "data": data}))],
                            hirify_agent_key="k")
    contacts = client.reveal(101)
    kinds = {(c.kind, c.value) for c in contacts}
    assert ("username", "hr_manager") in kinds
    assert ("channel", "acme_jobs/42") in kinds
    assert ("email", "jobs@acme.io") in kinds
    assert ("link", "https://acme.io/careers") in kinds
    assert ("user_id", "123456789") in kinds
    # t.me-ссылка — это телеграм-контакт, а не «прочая ссылка»
    assert ("username", "dup_handle") in kinds
    assert ("link", "https://t.me/dup_handle") not in kinds
    # служебное отброшено: share/joinchat-пути, блок-лист, домен hirify
    values = {c.value for c in contacts}
    assert not any("share" in v or "joinchat" in v for v in values)
    assert not any(v in ("hirify", "durov") for v in values)
    assert not any("hirify.me" in v for v in values)


def test_reveal_empty_data_returns_empty_list():
    client, _ = make_client([("POST", "/reveal",
                              FakeResponse(200, {"ok": True, "data": {}}))],
                            hirify_agent_key="k")
    assert client.reveal(101) == []
    client2, _ = make_client([("POST", "/reveal", FakeResponse(200, {"ok": True, "data": None}))],
                             hirify_agent_key="k")
    assert client2.reveal(102) == []


def test_reveal_local_budget():
    """HIRIFY_REVEAL_BUDGET>0: N+1-й reveal падает локально, без сети."""
    client, sess = make_client([("POST", "/reveal",
                                 FakeResponse(200, {"ok": True, "data": {"a": "@hr_person"}}))],
                               hirify_agent_key="k", hirify_reveal_budget=2)
    assert client.reveal(1)
    assert client.reveal(2)
    with pytest.raises(HirifyQuotaError) as ei:
        client.reveal(3)
    assert ei.value.code == "local_reveal_budget"
    assert len([c for c in sess.calls if c["method"] == "POST"]) == 2


def test_reveal_action_required_acks_and_retries_once():
    """action_required: notice в лог → ack → ОДИН повтор. Второй отказ — наверх."""
    counter = {"reveal": 0, "ack": 0}

    def reveal_resp(call):
        counter["reveal"] += 1
        if counter["reveal"] == 1:
            return FakeResponse(403, {"ok": False, "error": {
                "code": "action_required", "message": "подтвердите",
                "notice": {"id": "n-42", "title": "Проверка", "message": "Подтвердите доступ"},
                "ack_capability": "reveal"}})
        return FakeResponse(200, {"ok": True, "data": {"contact": "@hr_ok"}})

    def ack_resp(call):
        counter["ack"] += 1
        assert call["json"] == {"id": "n-42", "action": "reveal"}
        return FakeResponse(200, {"ok": True, "data": {"acknowledged": True}})

    client, _ = make_client([
        ("POST", "/reveal", reveal_resp),
        ("POST", "/notices/ack", ack_resp),
    ], hirify_agent_key="k")
    contacts = client.reveal(7)
    assert [c.value for c in contacts] == ["hr_ok"]
    assert counter["ack"] == 1
    assert counter["reveal"] == 2  # исходный + ровно один повтор


def test_reveal_action_required_without_ack_data_raises():
    """Нет notice.id/ack_capability — ретраить нельзя, исходная ошибка наверх."""
    client, _ = make_client([("POST", "/reveal", FakeResponse(403, {"ok": False, "error": {
        "code": "action_required", "message": "нет данных"}}))], hirify_agent_key="k")
    with pytest.raises(HirifyApiError) as ei:
        client.reveal(9)
    assert ei.value.code == "action_required"


def test_reveal_does_not_log_contact_values(caplog):
    """Спека: вскрытые контакты НЕ логируются — только количества."""
    data = {"contact": "@super_secret_hr"}
    client, _ = make_client([("POST", "/reveal", FakeResponse(200, {"ok": True, "data": data}))],
                            hirify_agent_key="k")
    with caplog.at_level(logging.INFO, logger="hirify.rest"):
        client.reveal(101)
    for rec in caplog.records:
        assert "super_secret_hr" not in rec.getMessage()


# ---------------------------------------------------------------- мелочи

def test_spend_line_format():
    client, _ = make_client([("GET", "/api/vacancies", listing([card_raw(1)]))])
    client.list_page()
    line = client.spend_line()
    assert line == "requests=1/4500 reveal=0"


def test_extract_contacts_dedup_and_order():
    out = extract_contacts({"a": "@dup", "b": "https://t.me/dup", "c": "@other"})
    assert [(c.kind, c.value) for c in out] == [("username", "dup"), ("username", "other")]


def test_vacancy_card_short_slug_and_url():
    c = VacancyCard.from_raw(card_raw(1261754))
    assert c.short_slug == "senior-1261754-dev"
    assert c.public_url == "https://hirify.me/jobs/1261754-senior-1261754-dev"


def test_contact_as_tg():
    tg = Contact("username", "hr_x", "@hr_x", "https://t.me/hr_x").as_tg()
    assert tg.kind == "username" and tg.url == "https://t.me/hr_x" and tg.source == "reveal"
