"""Тесты rest-конвейера монитора (T4): каталог → контакты (кэш/reveal/резолв)
→ доставка; квоты официального API (пауза без ретраев, одна строка лога).
Без сети: клиент и источник подменяются фейками на уровне REST-клиента.
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import Config
from app.db import Database
from app.hirify import HirifyClient
from app.hirify_rest import (
    HirifyRestClient,
)
from app.monitor import Monitor
from app.parsing import Vacancy
from tests.test_hirify_rest import FakeResponse, FakeSession, card_raw, listing

API = "https://api.test.hirify"


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


class FakeSender:
    def __init__(self):
        self.vacancies: list[Vacancy] = []
        self.texts: list[str] = []

    async def send_vacancy(self, chat_id, v, **kw):
        self.vacancies.append(v)
        return "classic"

    async def send_text(self, chat_id, html, markup=None):
        self.texts.append(html)


class FakeChannelClient:
    """Фейк анонимного читателя t.me/s/<канал> для резолва."""

    def __init__(self, posts_by_channel: dict[str, list[dict]] | None = None):
        self.posts_by_channel = posts_by_channel or {}
        self.fetched: list[str] = []

    async def fetch_posts(self, name: str) -> list[dict]:
        self.fetched.append(name)
        return self.posts_by_channel.get(name, [])


def rest_detail_raw(vid: int, **over) -> dict:
    raw = card_raw(vid)
    raw.update({
        "text": "Ищем разработчика. Пишите: %contact_placeholder%<br />Опыт 3 года.",
        "clear_text": "Ищем разработчика. Пишите: %contact_placeholder% Опыт 3 года.",
        "application_channel": "@acme_hr_channel",
        "contacts_type": "telegram",
        "original_title": f"DEV {vid}",
    })
    raw.update(over)  # переопределения теста — последним словом
    return raw


def make_rest_monitor(routes=None, *, key: str = "test-key", posts_by_channel=None,
                      contacts_mode: str = "reveal", **cfg_over):
    """Монитор в rest-режиме с фейковым REST-клиентом (сеть не трогаем)."""
    cfg = Config(bot_token="x")
    cfg.hirify_source_mode = "rest"
    cfg.hirify_api_base = API
    cfg.hirify_agent_key = key
    cfg.contacts_mode = contacts_mode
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
    tmpdir = tempfile.mkdtemp(prefix="hirify_mon_rest_")
    db = Database(Path(tmpdir) / "t.db")
    db.add_subscriber(1, "@tester")
    sender = FakeSender()
    client = HirifyClient(cfg)  # cookie-клиент не открываем — не используется
    mon = Monitor(client, db, sender, cfg, rest_client=rest)
    mon._channels = FakeChannelClient(posts_by_channel)
    return mon, rest, sess, sender, db


def fresh_routes(vids: list[int], **card_over) -> list:
    """Маршруты: листинг свежих карточек + detail для каждой.

    Даты штампуем и в листинге, и в detail: строка монитора строится по
    карточке ДЕТАЛЬНОГО ответа (он надмножество листинга), а свежесть
    монитора читает created_at именно оттуда."""
    now = datetime.now(timezone.utc)
    stamp = iso(now - timedelta(minutes=5))
    cards = [card_raw(v, created_at=stamp, updated_at=stamp, **card_over)
             for v in vids]
    routes = [("GET", "/api/vacancies?", listing(cards))]
    for v in vids:
        routes.append(("GET", f"/api/vacancies/{v}-",
                       FakeResponse(200, rest_detail_raw(v, created_at=stamp,
                                                         updated_at=stamp, **card_over))))
    return routes


# ---------------------------------------------------------------- доставкa

def test_rest_delivers_card_with_revealed_contact():
    """Полный конвейер: листинг → detail → reveal → карточка с контактом
    (кнопка «Написать рекрутеру»), запись в БД с vacancy_id/source."""
    routes = fresh_routes([101]) + [
        ("POST", "/reveal", FakeResponse(200, {
            "ok": True, "data": {"apply": "https://t.me/acme_hr"}})),
    ]
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["prefetch"] == 1
    v = sender.vacancies[0]
    assert v.has_direct_contact
    assert v.primary_contact.value == "acme_hr"
    assert v.dedup_key  # отпечаток rest-эпохи посчитан
    job = db.get_job(101)
    assert job["source"] == "hirify_rest"
    assert job["vacancy_id"] == 101
    assert "acme_hr" in str(job["tg_contacts"])
    # reveal закэширован: повторный проход не делает ни reveal, ни detail
    stats2 = asyncio.run(mon.poll_once(source="test"))
    assert stats2["total"] == 0  # вакансия уже в БД (sent)
    posts = [c for c in sess.calls if c["method"] == "POST"]
    details = [c for c in sess.calls if "/api/vacancies/101-" in c["url"]]
    assert len(posts) == 1 and len(details) == 1  # ровно по одному за оба прохода
    db.close()


def test_rest_no_contacts_type_marks_skipped_without_reveal():
    """contacts_type пустой → skipped_no_contact, reveal НЕ вызывается вовсе
    (квота контактов не тратится на вакансии без контактов)."""
    routes = fresh_routes([102], contacts_type="") + [
        ("POST", "/reveal", FakeResponse(200, {"ok": True, "data": {"x": "@hr"}})),
    ]
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["skipped"] == 1
    assert stats["sent"] == 0
    assert db.job_status(102) == "skipped_no_contact"
    assert all(c["method"] == "GET" for c in sess.calls)  # ни одного POST/reveal
    assert sender.vacancies == []
    db.close()


def test_rest_reveal_empty_falls_back_to_button_with_cnt():
    """reveal пуст → карточка всё равно доставляется, кнопка «Показать
    контакты» (cnt:) — reveal реален, ключ есть."""
    routes = fresh_routes([103]) + [
        ("POST", "/reveal", FakeResponse(200, {"ok": True, "data": {}})),
    ]
    mon, _, _, sender, db = make_rest_monitor(routes)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["button"] == 1
    v = sender.vacancies[0]
    assert v.contacts_by_button and v.reveal_available
    from app.cards import inline_keyboard
    btn = [b for row in inline_keyboard(v).inline_keyboard for b in row][0]
    assert btn.callback_data == "cnt:103"
    db.close()


def test_rest_quota_pause_single_log_no_retry_loop(caplog):
    """quota_exhausted на reveal: ОДНА строка лога + пауза в settings; НЕТ
    ретраев в цикле (остальные вакансии прохода — карточками с кнопкой)."""
    routes = fresh_routes([104, 105])
    quota_resp = FakeResponse(429, {
        "ok": False, "error": {"code": "quota_exhausted", "retry_after": 3600}})
    routes.append(("POST", "/reveal", quota_resp))
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    with caplog.at_level(logging.WARNING, logger="hirify.monitor"):
        stats = asyncio.run(mon.poll_once(source="test"))
    # обе вакансии доставлены (без контактов, кнопкой)
    assert stats["sent"] == 2 and stats["button"] == 2
    # ровно ОДНА строка про квоту
    quota_lines = [r for r in caplog.records if "Квота hirify исчерпана" in r.getMessage()]
    assert len(quota_lines) == 1
    # reveal вызван один раз — второй не делаем (пауза), ретраев нет
    reveals = [c for c in sess.calls if c["method"] == "POST" and "/reveal" in c["url"]]
    assert len(reveals) == 1
    # пауза в БД (переживает замещение ранов) и в памяти
    assert db.get_setting("hirify_quota_until", "0") not in ("", "0")
    assert mon.quota_left_sec > 3000
    # следующий проход: reveal не делается вовсе (пауза), доставка живёт
    calls_before = len(sess.calls)
    mon._last_poll_ts = 0.0  # обходим кулдаун свежести
    routes2 = fresh_routes([106])
    sess.routes = routes2
    mon.rest_source.client._sess = sess
    stats2 = asyncio.run(mon.poll_once(source="test"))
    reveals2 = [c for c in sess.calls[calls_before:] if c["method"] == "POST"]
    assert stats2["sent"] == 1
    assert reveals2 == []  # пауза квоты — reveal не трогаем
    db.close()


def test_rest_reveal_auth_error_falls_to_resolve():
    """Ключ бит (401 на reveal): предупреждение ОДИН раз + резолв в исходный
    канале (анонимно, без ключа) — контакт всё равно доставлен."""
    post = {"id": 55, "text": "Senior Dev 107 в Acme Crypto. Пишите @acme_hr_direct опыт 3 года."}
    routes = fresh_routes([107]) + [
        ("POST", "/reveal", FakeResponse(401, {
            "ok": False, "error": {"code": "unauthenticated", "message": "ключ бит"}})),
    ]
    mon, rest, sess, sender, db = make_rest_monitor(routes, posts_by_channel={
        "acme_hr_channel": [post]})
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["prefetch"] == 1
    v = sender.vacancies[0]
    assert v.primary_contact.value == "acme_hr_direct"
    # резолв закэширован с source=resolve и score < 1
    resolved = db.get_resolved(107)
    assert resolved and resolved["source"] == "resolve" and resolved["score"] < 1.0
    db.close()


def test_rest_cached_resolved_skips_reveal():
    """Кэш resolved: контакт уже вскрыт — reveal не вызывается (квота)."""
    routes = fresh_routes([108]) + [
        ("POST", "/reveal", FakeResponse(200, {"ok": True, "data": {"x": "@never_called"}})),
    ]
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    db.save_resolved(108, "108-x", [
        {"kind": "username", "value": "cached_hr", "display": "@cached_hr",
         "url": "https://t.me/cached_hr"}], "reveal", 1.0)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["prefetch"] == 1
    v = sender.vacancies[0]
    assert v.primary_contact.value == "cached_hr"
    reveals = [c for c in sess.calls if c["method"] == "POST"]
    assert reveals == []  # из кэша, без сети
    db.close()


def test_rest_pass_logs_single_spend_line(caplog):
    """Строка расхода ОДНА на проход: requests=N/4500 reveal=M (+ /me)."""
    routes = [
        ("GET", "/api/agent/me", FakeResponse(200, {
            "ok": True, "data": {"plan": "plus", "remaining": 4990}, "meta": {}})),
    ] + fresh_routes([109]) + [
        ("POST", "/reveal", FakeResponse(200, {"ok": True, "data": {"a": "@hr_x"}})),
    ]
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    with caplog.at_level(logging.INFO, logger="hirify.monitor"):
        asyncio.run(mon.poll_once(source="test"))
    spend = [r for r in caplog.records if "requests=" in r.getMessage()]
    assert len(spend) == 1
    msg = spend[0].getMessage()
    assert "requests=" in msg and "reveal=1" in msg
    assert "4990" in msg  # остаток из /me
    db.close()


def test_rest_me_absent_when_no_key(caplog):
    """Деградированный режим: /me не вызывается вовсе (нет ключа), расход не
    логируется (нечего считать — только публичный слой)."""
    routes = fresh_routes([110])
    mon, rest, sess, sender, db = make_rest_monitor(routes, key="")
    with caplog.at_level(logging.INFO):
        asyncio.run(mon.poll_once(source="test"))
    assert not any("/api/agent/me" in c["url"] for c in sess.calls)
    assert not any("requests=" in r.getMessage() for r in caplog.records)
    db.close()


def test_rest_duplicate_content_not_delivered_twice():
    """Дубликат по отпечатку (company+title+work_format+cities) не публикуется
    дважды: источник видит копию по dedup_hash ещё ДО detail — экономим и
    запрос бюджета, и доставку (страховочный дедуп доставки остаётся в
    _deliver_vacancy для гонок между источниками)."""
    routes = fresh_routes([111])
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    asyncio.run(mon.poll_once(source="test"))
    assert len(sender.vacancies) == 1
    calls_after_first = len(sess.calls)
    # «новая» вакансия 112 с ТЕМ ЖЕ контентом (другой id) — через 6 минут
    now = datetime.now(timezone.utc)
    stamp = iso(now - timedelta(minutes=5))
    dup = card_raw(112, created_at=stamp, updated_at=stamp,
                   title="Senior Dev 111", company_title="Acme Crypto")
    routes2 = [
        ("GET", "/api/vacancies?", listing([dup])),
        ("GET", "/api/vacancies/112-", FakeResponse(200, rest_detail_raw(
            112, created_at=stamp, updated_at=stamp,
            title="Senior Dev 111", company_title="Acme Crypto"))),
    ]
    mon.rest_source.client._sess.routes = routes2
    stats2 = asyncio.run(mon.poll_once(source="test"))
    # копия не доставлена и даже detail не открывался
    assert len(sender.vacancies) == 1
    assert stats2["sent"] == 0 and stats2["total"] == 0
    new_calls = sess.calls[calls_after_first:]
    assert not any("/api/vacancies/112-" in c["url"] for c in new_calls)
    db.close()


def test_rest_off_mode_never_touches_reveal_or_resolver():
    """CONTACTS_MODE=off: ни reveal, ни резолв — карточка со ссылкой на hirify."""
    routes = fresh_routes([113])
    mon, rest, sess, sender, db = make_rest_monitor(routes, contacts_mode="off")
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["button"] == 1
    v = sender.vacancies[0]
    assert v.contacts_by_button and not v.reveal_available
    assert all(c["method"] == "GET" for c in sess.calls)
    assert mon._channels.fetched == []  # резолвер не ходил в каналы
    db.close()


def test_rest_button_callback_uses_reveal_cache(monkeypatch):
    """Кнопка «Показать контакты» (fetch_contacts_for_job): вакансия rest —
    reveal по vacancy_id, результат в кэше и в jobs.tg_contacts."""
    from app import handlers as H
    from app.services import Services

    routes = [
        ("GET", "/api/agent/me", FakeResponse(200, {"ok": True, "data": {"remaining": 100}})),
        ("POST", "/reveal", FakeResponse(200, {"ok": True, "data": {"a": "@button_hr"}})),
    ]
    mon, rest, sess, sender, db = make_rest_monitor(routes)
    db.add_job(201, "dev-x", "https://hirify.me/jobs/201-dev-x",
               source="hirify_rest", vacancy_id=201)
    services = Services(cfg=mon.cfg, db=db, client=mon.client,
                        sender=sender, monitor=mon, rest=rest)

    async def scenario():
        return await H.fetch_contacts_for_job(201, services)

    outcome, entries = asyncio.run(scenario())
    assert outcome == "ok"
    assert entries and entries[0]["value"] == "button_hr"
    resolved = db.get_resolved(201)
    assert resolved and resolved["source"] == "reveal"
    job = db.get_job(201)
    assert "button_hr" in str(job["tg_contacts"])
    # повторное нажатие — из кэша, без нового reveal
    calls_before = len(sess.calls)
    outcome2, entries2 = asyncio.run(scenario())
    assert outcome2 == "cached" and entries2
    assert len(sess.calls) == calls_before
    db.close()


def test_rest_button_callback_nokey_in_degraded():
    """Деградированный режим: кнопка-страховка отвечает nokey (на карточке
    в этом режиме URL-кнопка, сюда попасть можно только со старой карточки)."""
    from app import handlers as H
    from app.services import Services

    mon, rest, sess, sender, db = make_rest_monitor([], key="")
    db.add_job(202, "dev-y", "https://hirify.me/jobs/202-dev-y",
               source="hirify_rest", vacancy_id=202)
    services = Services(cfg=mon.cfg, db=db, client=mon.client,
                        sender=sender, monitor=mon, rest=rest)

    async def scenario():
        return await H.fetch_contacts_for_job(202, services)

    outcome, entries = asyncio.run(scenario())
    assert outcome == "nokey" and entries == []
    db.close()


def test_rest_description_placeholder_replaced():
    """Плейсхолдер контакта в описании заменён на «…» (не показываем сырой
    %contact_placeholder% подписчикам)."""
    routes = fresh_routes([114])
    mon, _, _, sender, db = make_rest_monitor(routes, key="")  # без ключа — резолв не настроен
    mon._channels.posts_by_channel = {}  # резолв ничего не найдёт
    asyncio.run(mon.poll_once(source="test"))
    v = sender.vacancies[0]
    assert "%contact_placeholder%" not in v.description
    assert "…" in v.description
    db.close()
