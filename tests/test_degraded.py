"""Деградированный режим (HIRIFY_AGENT_KEY пуст) — приёмка T-миграции:

- бот РАБОТАЕТ без падений: вакансии и тексты из публичного REST API;
- контактов нет → карточка публикуется БЕЗ контактов, кнопка ведёт на
  публичную страницу hirify.me/jobs/{slug};
- ровно ОДНА ошибка в логе на старте (main.log_startup_mode);
- reveal/agent-эндпоинты не трогаются вовсе.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from app.config import Config
from app.cards import inline_keyboard
from tests.test_monitor_rest import fresh_routes, make_rest_monitor


def test_config_degraded_falls_back_to_resolve():
    """Пустой ключ: reveal автоматически деградирует до resolve (без падений)."""
    cfg = Config(bot_token="x")
    cfg.hirify_agent_key = ""
    cfg.contacts_mode = "reveal"
    assert cfg.effective_contacts_mode == "resolve"
    assert cfg.degraded
    # с ключом — честный reveal
    cfg.hirify_agent_key = "k"
    assert cfg.effective_contacts_mode == "reveal"
    assert not cfg.degraded


def test_startup_degraded_logs_exactly_one_error(caplog):
    """Ровно ОДНА ошибка на старте в деградированном режиме (не спам в каждом
    ране эстафеты — предупреждение о ключе живёт в этой строке)."""
    from main import log_startup_mode

    cfg = Config(bot_token="x")
    cfg.hirify_agent_key = ""
    with caplog.at_level(logging.ERROR, logger="hirify.main"):
        log_startup_mode(cfg)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "HIRIFY_AGENT_KEY" in errors[0].getMessage()
    # с ключом — ни одной ошибки
    caplog.clear()
    cfg.hirify_agent_key = "k"
    with caplog.at_level(logging.ERROR, logger="hirify.main"):
        log_startup_mode(cfg)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_degraded_delivers_card_with_public_link_button():
    """Ключа нет: карточка публикуется без контактов, кнопка — ССЫЛКА на
    публичную страницу hirify.me/jobs/{slug}; reveal не вызывается."""
    routes = fresh_routes([301])
    mon, rest, sess, sender, db = make_rest_monitor(routes, key="")  # деградация
    assert mon.cfg.degraded
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["button"] == 1
    v = sender.vacancies[0]
    assert not v.has_direct_contact
    assert v.contacts_by_button and not v.reveal_available
    btn = [b for row in inline_keyboard(v).inline_keyboard for b in row][0]
    assert btn.url == "https://hirify.me/jobs/301-senior-301-dev"
    assert btn.callback_data is None
    # agent-эндпоинты не тронуты вовсе: только публичные GET
    assert all(c["method"] == "GET" for c in sess.calls)
    assert not any("/api/agent/" in c["url"] for c in sess.calls)
    db.close()


def test_degraded_resolves_contact_from_original_channel():
    """Резолв в деградированном режиме работает: контакт нашёлся в исходном
    посте канала по отпечатку — карточка уходит с «Написать рекрутеру»."""
    post = {"id": 9, "text": "Senior Dev 302 в Acme Crypto. Опыт 3 года. Пишите @acme_hr_person"}
    routes = fresh_routes([302])
    mon, rest, sess, sender, db = make_rest_monitor(
        routes, key="", posts_by_channel={"acme_hr_channel": [post]})
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1 and stats["prefetch"] == 1
    v = sender.vacancies[0]
    assert v.primary_contact.value == "acme_hr_person"
    resolved = db.get_resolved(302)
    assert resolved and resolved["source"] == "resolve"
    db.close()


def test_degraded_button_callback_answers_nokey():
    """Кнопка-страховка (старая карточка с cnt:): nokey — честный ответ,
    без похода в agent-API."""
    from app import handlers as H
    from app.services import Services

    mon, rest, sess, sender, db = make_rest_monitor([], key="")
    db.add_job(303, "dev-z", "https://hirify.me/jobs/303-dev-z",
               source="hirify_rest", vacancy_id=303)
    services = Services(cfg=mon.cfg, db=db, client=mon.client,
                        sender=sender, monitor=mon, rest=rest)

    async def scenario():
        return await H.fetch_contacts_for_job(303, services)

    outcome, entries = asyncio.run(scenario())
    assert outcome == "nokey" and entries == []
    assert sess.calls == []  # ни одного запроса
    db.close()


def test_degraded_no_key_no_crash_on_quota_pause_settings():
    """Пауза квоты из прошлой жизни (до потери ключа) не мешает деградированной
    доставке: карточки идут, reveal не трогаем (его и нечем)."""
    import time as time_mod

    routes = fresh_routes([304])
    mon, rest, sess, sender, db = make_rest_monitor(routes, key="")
    db.set_setting("hirify_quota_until", str(int(time_mod.time() + 3600)))
    mon._quota_until = time_mod.time() + 3600
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1
    db.close()


def test_setcookie_hidden_in_rest_mode():
    """/setcookie в rest-режиме отвечает «cookie не нужен» и НЕ принимает строку."""
    from app.config import Config as C

    cfg = C(bot_token="x")
    cfg.hirify_source_mode = "rest"
    # main.visible_commands: /setcookie скрыт из меню
    from main import visible_commands, BOT_COMMANDS
    cmds = visible_commands(cfg)
    assert all(c.command != "setcookie" for c in cmds)
    assert len(cmds) == len(BOT_COMMANDS) - 1
    # в cookie-режиме — на месте (аварийный путь)
    cfg.hirify_source_mode = "cookie"
    assert any(c.command == "setcookie" for c in visible_commands(cfg))


@pytest.mark.parametrize("mode", ["reveal", "resolve", "off"])
def test_contacts_mode_off_still_delivers_cards(mode):
    """Любой режим контактов не глушит доставку карточек (off — просто без
    попыток достать контакт)."""
    routes = fresh_routes([305])
    mon, rest, sess, sender, db = make_rest_monitor(routes, key="k", contacts_mode=mode)
    stats = asyncio.run(mon.poll_once(source="test"))
    assert stats["sent"] == 1
    if mode == "off":
        assert stats["prefetch"] == 0
    db.close()
