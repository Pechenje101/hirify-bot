"""Резолв контактов из ПУБЛИЧНОГО текста карточки (без ключа агента).

Маскировка hirify вырезает контакт в %contact_placeholder%, но исходный
ТГ-пост нередко повторяет хэндл строкой ниже — он остаётся в публичном
text/clear_text (реальный случай: vacancy 1546817 «UGC-креатор», текст
«…пиши : %contact_placeholder%\\n\\n@cgfreelance»). Тесты приёмки шага 0
резолва: контакт берём из окна вокруг плейсхолдера, защитный разбор тот
же, что у reveal, каналы не трогаем вовсе.
"""
from __future__ import annotations

import asyncio

from app.config import Config
from app.hirify_rest import VacancyDetail
from app.resolver import contacts_from_public_text, resolve_contacts

from tests.test_monitor_rest import FakeChannelClient


def _detail(text: str, **over) -> VacancyDetail:
    raw = {
        "id": 1546817, "slug": "1546817-ugc-kreator", "title": "UGC-креатор",
        "company_title": "Лёгкость", "text": text, "clear_text": None,
        "application_channel": "contacts", "source": "telegram",
        "contacts_type": ["telegram"],
    }
    raw.update(over)
    return VacancyDetail.from_raw(raw)


def test_public_text_handle_after_placeholder():
    """Хэндл строкой ниже плейсхолдера (реальный кейс 1546817) — найден."""
    d = _detail("Если интересно, пиши : %contact_placeholder%\n\n@cgfreelance 👩‍🎨")
    contacts = contacts_from_public_text(d)
    assert [(c.kind, c.value) for c in contacts] == [("username", "cgfreelance")]
    assert contacts[0].url == "https://t.me/cgfreelance"


def test_public_text_no_placeholder():
    """Плейсхолдера нет (контакт не вырезали) — шаг не срабатывает."""
    d = _detail("Просто текст вакансии без вырезанного контакта. @someone")
    assert contacts_from_public_text(d) == []


def test_public_text_link_is_not_direct_contact():
    """Сайт-ссылка в окне — не прямой контакт (kind=link отбрасываем)."""
    d = _detail("Пишите: %contact_placeholder% или https://example.com/jobs/1")
    assert contacts_from_public_text(d) == []


def test_public_text_tme_link_and_dedup():
    """t.me-ссылка в окне — контакт; дубль (ссылка + тот же @хэндл) — один."""
    d = _detail("Отклик: %contact_placeholder%\nhttps://t.me/hr_team @hr_team")
    contacts = contacts_from_public_text(d)
    assert [(c.kind, c.value) for c in contacts] == [("username", "hr_team")]


def test_public_text_window_is_narrow():
    """Хэндл ДАЛЕКО от плейсхолдера (за пределами окна) не берём —
    в тексте вакансии бывают чужие упоминания."""
    far = " ".join(["слово"] * 60)  # >140 символов после плейсхолдера
    d = _detail(f"Пишите: %contact_placeholder% {far} @somebody_else")
    assert contacts_from_public_text(d) == []


def test_contacts_type_list_normalized():
    """Detail отдаёт contacts_type списком (\"[\\\"telegram\\\"]\") — приводим
    к строке \"telegram\", а не к стровому представлению списка."""
    d = _detail("Пишите: %contact_placeholder% @hr")
    assert d.contacts_type == "telegram"


def test_resolve_returns_before_channel_search():
    """Шаг 0 сработал — каналы не читаем вовсе (резолв без сети)."""
    cfg = Config(bot_token="x")
    cfg.contacts_resolve_channels = "some_channel"
    client = FakeChannelClient()
    contacts, score = asyncio.run(resolve_contacts(
        _detail("Пишите: %contact_placeholder%\n\n@cgfreelance"), cfg, client))
    assert [(c.kind, c.value) for c in contacts] == [("username", "cgfreelance")]
    assert score == 1.0
    assert client.fetched == []  # ни одного запроса к t.me/s/
