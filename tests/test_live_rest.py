"""Живые smoke-тесты официального API hirify — запуск ЯВНО:

    HIRIFY_LIVE_TESTS=1 pytest -m live tests/test_live_rest.py

По умолчанию SKIP (без сети и в CI). Проверяют только публичный слой
(доступен без ключа) и, если задан HIRIFY_AGENT_KEY, — /api/agent/me.
Ничего не логируют из ключа; reveal НЕ вызывают (квота контактов дорогая).
"""
from __future__ import annotations

import os

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not os.getenv("HIRIFY_LIVE_TESTS"),
        reason="живые smoke-тесты: запустите с HIRIFY_LIVE_TESTS=1 (нужна сеть до api.hirify.me)",
    ),
]

from app.config import Config  # noqa: E402
from app.hirify_rest import HirifyRestClient  # noqa: E402


def _client() -> HirifyRestClient:
    cfg = Config(bot_token="x")
    cfg.hirify_source_mode = "rest"
    cfg.hirify_agent_key = os.getenv("HIRIFY_AGENT_KEY", "").strip()
    cfg.hirify_list_pages = 1
    return HirifyRestClient(cfg, min_gap=0.0)


def test_public_listing_returns_page_of_15():
    """GET /api/vacancies?page=1 → 200, страница каталога из 15 записей."""
    client = _client()
    try:
        cards, last_page = client.list_page(page=1)
        assert len(cards) == 15, "каталог всегда отдаёт 15 записей на страницу"
        assert last_page >= 1
        assert all(c.vacancy_id > 0 and c.slug for c in cards)
    finally:
        client.close()


def test_public_openapi_is_reachable():
    """GET /api/agent/openapi.json → 200 (публичный, без ключа)."""
    import httpx

    resp = httpx.get("https://api.hirify.me/api/agent/openapi.json", timeout=30)
    assert resp.status_code == 200
    spec = resp.json()
    assert spec.get("openapi", "").startswith("3.")
    assert "/api/agent/vacancies" in (spec.get("paths") or {})


def test_public_detail_by_slug():
    """GET /api/vacancies/{slug} → карточка с text/clear_text/contacts_type
    (контакт вырезан как %contact_placeholder%)."""
    client = _client()
    try:
        cards, _ = client.list_page(page=1)
        assert cards
        d = client.detail(cards[0].slug)
        assert d.card.vacancy_id == cards[0].vacancy_id
        assert isinstance(d.text, str) and d.text
    finally:
        client.close()


def test_agent_me_when_key_present():
    """GET /api/agent/me (только с ключом): конверт ok:true, цифры лимитов
    читаются защитно; без ключа тест пропускается."""
    key = os.getenv("HIRIFY_AGENT_KEY", "").strip()
    if not key:
        pytest.skip("HIRIFY_AGENT_KEY не задан — /me не проверяем")
    client = _client()
    try:
        acc = client.account(force=True)
        assert isinstance(acc, dict)
        # цифры квот читаем ТОЛЬКО отсюда; имена полей не зафиксированы спекой
        assert client.remaining() is None or isinstance(client.remaining(), int)
    finally:
        client.close()
