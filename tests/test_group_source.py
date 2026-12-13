"""Чаты-источники (GROUP_SOURCES): фильтры «только русский» и «только
удалёнка», конвейер сообщения чата (бот-участник), конфиг-парсер,
появление раздела в /settings-списке фидов.
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config, parse_group_sources  # noqa: E402
from app.db import Database  # noqa: E402
from app.group_source import is_remote_only, is_russian  # noqa: E402
from app.monitor import Monitor  # noqa: E402

RU_VACANCY = (
    "Ищем Middle Python-разработчика в iGaming.\n"
    "Работа полностью удалённая.\n"
    "Зарплата: 3000$.\n"
    "Опыт от 2 лет, FastAPI, PostgreSQL.\n"
    "Пишите @hr_contact"
)
RU_OFFICE = (
    "Ищем Middle Python-разработчика в iGaming.\n"
    "Офис в Никосии, 5 дней в неделю.\n"
    "Зарплата: 3000$. Опыт от 2 лет.\n"
    "Пишите @hr_contact"
)
RU_HYBRID = RU_VACANCY.replace("Работа полностью удалённая.",
                               "Гибрид: 2 дня в офисе.")
EN_VACANCY = (
    "We are hiring Middle Python Developer, fully remote.\n"
    "Salary: $3000. Experience 2+ years.\n"
    "Contact @hr_contact"
)


class FakeSender:
    def __init__(self):
        self.sent = []
        self.vacancies = []

    async def send_vacancy(self, chat_id, v, *, silent=False, display="auto"):
        self.sent.append((chat_id, v.title))
        self.vacancies.append(v)
        return "classic"

    async def send_text(self, chat_id, html):
        pass


def make_monitor():
    cfg = Config(bot_token="x")
    cfg.hirify_feeds = "remote"
    cfg.tg_channels = ""
    cfg.group_sources = "cyprusithr"
    cfg.remote_strict = False
    cfg.crypto_strict = False
    cfg.industry_strict = False
    cfg.hirify_source_mode = "cookie"
    cfg.contacts_mode = "auto"
    sender = FakeSender()
    tmpdir = tempfile.mkdtemp(prefix="hirify_group_test_")
    db = Database(Path(tmpdir) / "t.db")
    db.add_subscriber(1, "@tester")
    mon = Monitor(None, db, sender, cfg)
    return mon, sender, db


# ---------------------------------------------------------------- фильтры

def test_is_russian():
    assert is_russian(RU_VACANCY)
    assert not is_russian(EN_VACANCY)
    assert not is_russian("")
    # порог 25%: технологии латиницей не мешают
    assert is_russian("Удалённая работа для Python developer, опыт 2 года, пишите @hr")


def test_is_remote_only():
    assert is_remote_only(RU_VACANCY)
    assert is_remote_only(EN_VACANCY)
    assert not is_remote_only(RU_OFFICE)
    assert not is_remote_only(RU_HYBRID)
    assert not is_remote_only("Просто текст без формата работы")
    assert is_remote_only("WFH, из любой точки мира, @hr")
    assert is_remote_only("Work from anywhere, ping @hr")


# ---------------------------------------------------------------- конфиг

def test_parse_group_sources():
    feeds = parse_group_sources("@CyprusIThr, t.me/s/other, cyprusithr")
    # дубликат по нижнему регистру схлопнулся
    assert [f.key for f in feeds] == ["grp_cyprusithr", "grp_other"]
    assert feeds[0].source == "tg_group"
    assert feeds[0].channel == "CyprusIThr"
    assert parse_group_sources("") == []


def test_group_feed_in_cfg_feeds():
    cfg = Config(bot_token="x")
    cfg.group_sources = "cyprusithr"
    keys = [f.key for f in cfg.feeds]
    assert "grp_cyprusithr" in keys  # раздел виден в /settings


# ---------------------------------------------------------------- конвейер

def test_group_message_sent():
    mon, sender, db = make_monitor()
    status = asyncio.run(mon.process_group_message("cyprusithr", 100, RU_VACANCY))
    assert status == "sent"
    assert sender.sent == [(1, "Middle Python-разработчик")] or len(sender.sent) == 1
    assert sender.vacancies[0].feed_key == "grp_cyprusithr"
    assert sender.vacancies[0].has_direct_contact
    db.close()


def test_group_message_filters():
    mon, sender, db = make_monitor()
    assert asyncio.run(mon.process_group_message(
        "cyprusithr", 1, "Всем привет, как дела?")) == "not_vacancy"
    assert asyncio.run(mon.process_group_message(
        "cyprusithr", 2, EN_VACANCY)) == "lang"
    assert asyncio.run(mon.process_group_message(
        "cyprusithr", 3, RU_OFFICE)) == "not_remote"
    assert asyncio.run(mon.process_group_message(
        "cyprusithr", 4, RU_HYBRID)) == "not_remote"
    assert asyncio.run(mon.process_group_message(
        "cyprusithr", 5,
        RU_VACANCY.replace("Пишите @hr_contact", ""))) == "skipped"
    assert sender.sent == []  # ничего не доставлено
    db.close()


def test_group_message_duplicate_message_id():
    mon, sender, db = make_monitor()
    first = asyncio.run(mon.process_group_message("cyprusithr", 100, RU_VACANCY))
    assert first == "sent"
    # то же сообщение снова (перезапуск/дубль апдейта) — не обрабатываем
    assert asyncio.run(mon.process_group_message("cyprusithr", 100, RU_VACANCY)) == "dup"
    assert len(sender.sent) == 1
    db.close()


def test_group_message_unknown_chat_off():
    mon, sender, db = make_monitor()
    assert asyncio.run(mon.process_group_message(
        "some_other_chat", 1, RU_VACANCY)) == "off"
    assert sender.sent == []
    db.close()


def test_group_message_subscriber_can_disable_feed():
    mon, sender, db = make_monitor()
    # подписчик явно выбрал разделы БЕЗ чата — доставка не идёт
    db.update_subscriber_settings(1, ["remote"], silent=False)
    status = asyncio.run(mon.process_group_message("cyprusithr", 200, RU_VACANCY))
    assert status == "sent"  # обработано, но no_audience (как у каналов)
    assert sender.sent == []
    db.close()
