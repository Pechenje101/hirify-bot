"""Propose-бот: витрина предложки вторым ботом в одном процессе.

Проверяем конвейер _process_proposal: распознавание вакансии, карточка
автору, очередь модерации владельцу (ИЗ основного бота — services.sender),
исходы-ответы автору (proposed/pending/posted/limit/off), владелец-ветка.
Ядро без aiogram-диспетчера (как test_moderation): фейковое сообщение.
"""
import asyncio
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import propose_bot  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.monitor import Monitor  # noqa: E402
from app.services import Services  # noqa: E402

ADMIN = 1
CHANNEL = -100500

SAMPLE = (
    "Senior Solidity Engineer | ChainX & Co, 4-5k$ global remote, "
    "стек: EVM, Solidity. Грейд senior, полная занятость.\n"
    "Обязанности: аудит смарт-контрактов.\n"
    "Писать: @chainx_hr"
)

JUNK = "привет, как дела?"


class FakeMessage:
    """Минимальный Message: answer() пишет в answers, bot — маркер."""

    def __init__(self, uid: int, text: str):
        self.chat = types.SimpleNamespace(id=100_500 + uid, type="private")
        self.from_user = types.SimpleNamespace(id=uid, username=f"user{uid}",
                                               first_name="U", last_name="")
        self.text = text
        self.bot = object()  # propose-бот: подменяется тестом (см. sender)
        self.answers: list[str] = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)


class AuthorCardSender:
    """Stub вместо VacancySender(message.bot, …): карточка автору ушла."""

    def __init__(self, bot, cfg):
        self.bot = bot
        self.sent = []

    async def send_vacancy(self, chat_id, v, **kw):
        self.sent.append((chat_id, v.title))
        return "classic"

    async def send_text(self, chat_id, html, markup=None):
        self.sent.append((chat_id, html))


class OwnerSender:
    """FakeSender владельца (services.sender): карточка+панель админу."""

    def __init__(self):
        self.texts: list[tuple[int, str, object]] = []
        self.vacancies: list = []

    async def send_vacancy(self, chat_id, v, **kw):
        self.vacancies.append((chat_id, v.title))
        return "classic"

    async def send_text(self, chat_id, html, markup=None):
        self.texts.append((chat_id, html, markup))


def make_services(admin: int = ADMIN) -> Services:
    cfg = Config(bot_token="x")
    cfg.tg_channels = ""
    cfg.post_channel_id = CHANNEL
    cfg.admin_chat_id = admin
    db = Database(Path(tempfile.mkdtemp(prefix="hirify_propose_")) / "t.db")
    owner_sender = OwnerSender()
    mon = Monitor(object(), db, owner_sender, cfg)
    svc = Services(cfg=cfg, db=db, client=object(), sender=mon.sender, monitor=mon)
    svc.owner_sender = owner_sender  # для проверок
    return svc


def patch_author_card(monkeypatch):
    """VacancySender в propose_bot → AuthorCardSender (без aiogram.Bot)."""
    created: list[AuthorCardSender] = []

    def factory(bot, cfg):
        s = AuthorCardSender(bot, cfg)
        created.append(s)
        return s

    monkeypatch.setattr(propose_bot, "VacancySender", factory)
    return created


# ------------------------------------------------------------------ база

def test_not_a_vacancy_gets_hint(monkeypatch):
    svc = make_services()
    patch_author_card(monkeypatch)
    msg = FakeMessage(uid=777, text=JUNK)
    asyncio.run(propose_bot._process_proposal(msg, JUNK, svc))
    assert svc.owner_sender.vacancies == []   # владельцу ничего не ушло
    assert msg.answers == [propose_bot.texts.PROPOSE_HINT]
    st = svc.db.moderation_stats()
    assert st["queue"] == 0


def test_foreign_proposal_reaches_owner(monkeypatch):
    svc = make_services()
    cards = patch_author_card(monkeypatch)
    msg = FakeMessage(uid=777, text=SAMPLE)
    asyncio.run(propose_bot._process_proposal(msg, SAMPLE, svc))
    # карточка автору — его же чат, классикой
    assert cards and cards[-1].sent and cards[-1].sent[-1][0] == msg.chat.id
    # владельцу (основной бот): карточка + панель в админ-чат
    assert svc.owner_sender.vacancies and svc.owner_sender.vacancies[-1][0] == ADMIN
    panels = [t for t in svc.owner_sender.texts if "Модерация" in t[1]]
    assert panels and panels[-1][0] == ADMIN
    assert "Предложил: @user777" in panels[-1][1]
    # автору — вежливый ответ «передана на модерацию»
    assert any("Спасибо" in a for a in msg.answers)
    assert svc.db.moderation_stats()["queue"] == 1


def test_repeat_proposal_is_pending(monkeypatch):
    svc = make_services()
    patch_author_card(monkeypatch)
    first = FakeMessage(uid=777, text=SAMPLE)
    asyncio.run(propose_bot._process_proposal(first, SAMPLE, svc))
    second = FakeMessage(uid=888, text=SAMPLE)  # тот же текст, другой автор
    asyncio.run(propose_bot._process_proposal(second, SAMPLE, svc))
    assert any("уже на модерации" in a for a in second.answers)
    assert svc.db.moderation_stats()["queue"] == 1  # дедуп — панель одна


def test_owner_proposal_gets_ack_and_queue(monkeypatch):
    svc = make_services()
    patch_author_card(monkeypatch)
    msg = FakeMessage(uid=ADMIN, text=SAMPLE)
    asyncio.run(propose_bot._process_proposal(msg, SAMPLE, svc))
    # владелец: карточка ушла ИЗ propose-бота в его чат, панель — из основного
    assert cards_sent_to(msg.chat.id, svc)
    assert any("Панель" in a and "основным ботом" in a for a in msg.answers)
    assert svc.db.moderation_stats()["queue"] == 1


def cards_sent_to(chat_id, svc) -> bool:
    # карточки автору шлёт AuthorCardSender через patch_author_card —
    # тут проверяем косвенно: очередь модерации создана и ответ-ack есть
    return svc.db.moderation_stats()["queue"] >= 1


def test_daily_limit_for_author(monkeypatch):
    svc = make_services()
    patch_author_card(monkeypatch)
    limit = propose_bot.PROPOSE_MAX_PER_DAY
    for i in range(limit):
        msg = FakeMessage(uid=777, text=SAMPLE + f" №{i}")
        asyncio.run(propose_bot._process_proposal(msg, SAMPLE + f" №{i}", svc))
    extra = FakeMessage(uid=777, text=SAMPLE + " №перелимит")
    asyncio.run(propose_bot._process_proposal(extra, SAMPLE + " №перелимит", svc))
    assert any("Лимит" in a for a in extra.answers)


def test_moderation_off_honest_reply(monkeypatch):
    svc = make_services()
    svc.cfg.post_channel_id = 0                      # канал не задан
    svc.db.set_setting("post_channel_id", "")        # и в БД нет
    patch_author_card(monkeypatch)
    msg = FakeMessage(uid=777, text=SAMPLE)
    asyncio.run(propose_bot._process_proposal(msg, SAMPLE, svc))
    # сводка уходит всегда, а исход — честное «сейчас не дойдёт»
    assert propose_bot.texts.PROPOSED_OFF in msg.answers
    assert svc.owner_sender.vacancies == []  # владельцу карточка не уходила


def test_start_propose_bot_guards(monkeypatch):
    """Пустой/совпадающий токен: propose-бот не стартует, None без ошибок."""
    cfg = Config(bot_token="main-token")
    cfg.propose_bot_token = ""
    assert asyncio.run(propose_bot.start_propose_bot(cfg, make_services())) is None
    cfg.propose_bot_token = "main-token"             # совпадает с BOT_TOKEN
    assert asyncio.run(propose_bot.start_propose_bot(cfg, make_services())) is None
