"""419 на POST /contacts: обновление XSRF-токена (ensure_xsrf) и ровно ОДИН
повтор запроса; второй 419 — исключение наверх (сессия сломана). Без сети."""
from __future__ import annotations

import pytest

from app.hirify import HirifyAuthError
from tests.test_contacts_access import (
    SyncResponse, make_client, posts, sanctum, sequence,
)


def test_419_refreshes_xsrf_and_retries_once():
    """Первый POST → 419: чистим кэш токена, ensure_xsrf заново (второй GET
    sanctum), ОДИН повтор с новым токеном → 200, контакты взяты."""
    client = make_client([
        ("GET", "/sanctum/csrf-cookie", sequence(
            sanctum("first%3D"), sanctum("second%3D"))),
        ("POST", "/contacts", sequence(
            SyncResponse(419, text="CSRF token mismatch"),
            SyncResponse(200, {
                "contacts": [{"type": "telegram", "value": "hr"}],
                "access_type": "free_vacancy", "remaining_attempts": None,
            }),
        )),
    ])
    res = client.contacts("1-x")
    assert len(res.contacts) == 1 and res.contacts[0].value == "hr"
    # ровно два POST (оригинал + один повтор) и два GET sanctum
    all_posts = posts(client)
    assert len(all_posts) == 2
    sanctums = [c for c in client._sync.calls
                if c["method"] == "GET" and "sanctum" in c["url"]]
    assert len(sanctums) == 2
    # повтор ушёл уже с обновлённым токеном (urldecode от «second%3D»)
    assert all_posts[1]["headers"]["X-XSRF-TOKEN"] == "second="
    # токен закэширован: следующий contacts() не дёргает sanctum лишний раз
    client._sync.routes.append(("POST", "/contacts", SyncResponse(200, {
        "contacts": [{"type": "telegram", "value": "hr2"}],
        "access_type": "free_vacancy", "remaining_attempts": None})))
    client.contacts("2-y")
    assert len([c for c in client._sync.calls
                if c["method"] == "GET" and "sanctum" in c["url"]]) == 2


def test_second_419_goes_up():
    """Второй 419 подряд — сессия сломана: исключение наверх, без третьего
    POST и без вечных ретраев."""
    client = make_client([
        ("GET", "/sanctum/csrf-cookie", sequence(sanctum("a%3D"), sanctum("b%3D"))),
        ("POST", "/contacts", sequence(
            SyncResponse(419, text="CSRF token mismatch"),
            SyncResponse(419, text="CSRF token mismatch"),
        )),
    ])
    with pytest.raises(HirifyAuthError):
        client.contacts("1-x")
    assert len(posts(client)) == 2  # оригинал + один повтор, НЕ три


def test_ensure_xsrf_falls_back_to_cookie_string():
    """Sanctum недоступен (404/сбой) — токен берём из строки cookie
    (легаси-путь cookie-эпохи), urldecode тоже применяется."""
    client = make_client([("GET", "/sanctum/csrf-cookie",
                           SyncResponse(500, text="oops"))])
    token = client.ensure_xsrf()
    assert token == "stale="  # XSRF-TOKEN=stale%3D из строки cookie
