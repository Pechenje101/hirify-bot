"""Закреплённый пост-дайджест прежнего канала (@Gambleworkvac).

Ядро без сети (как test_gwvaki_site): рендер окна N дней (группировка по
дням МСК, ссылки на посты нового канала, 🔒 у закрытых, потолок и лимит
4096), клавиатура-кнопка на мини-апп, вклейка списка в живой текст
(контракт владения: шапка/подвал владельца переживают обновление) и
флоу refresh на фейк-боте с чтением поста форвардом (создать+закреп →
хеш без правки → edit при изменении → пересоздание, когда прежний пост
удалён руками; выключено пустым env).
"""
import asyncio
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.parsing import vacancy_to_payload  # noqa: E402
from app.pin_digest import (  # noqa: E402
    EMPTY_TEXT, KEY_HASH, KEY_MSG_ID, _digest_body, _merge_pin_text,
    _restamp, app_deeplink, pin_digest_keyboard, refresh_pin_digest,
    render_pin_digest,
)
from app.textparse import parse_vacancy_text  # noqa: E402

APP_URL = "https://pechenje101.github.io/gwvaki-jobs/"
DEEPLINK = "https://t.me/Gwvaki_bot?startapp=pin"
ADMIN = 999


class FakeBot:
    """Минимум Bot API для refresh: send/edit/pin (+ флаг «пост удалён»)
    и чтение живого текста поста через форвард в админ-чат (как настоящий
    _read_post_text): live[ msg_id] — что стоит в канале СЕЙЧАС, туда же
    пишутся правки владельца (owner_edit) и наши edit/send."""

    def __init__(self):
        self.sent = []          # (chat_id, text)
        self.edits = []         # (chat_id, message_id, text)
        self.pins = []          # (chat_id, message_id)
        self.next_id = 500
        self.fail_edit = False
        self.live = {}          # message_id → живой текст поста
        self.forwards = []      # (chat_id, from_chat_id, message_id)
        self.deleted = []       # удалённые форвард-копии

    def owner_edit(self, msg_id, text):
        """Владелец правил пост руками в Telegram — это и есть жалоба
        16.12: правки не должны затираться автообновлением."""
        self.live[msg_id] = text

    async def send_message(self, chat_id, text, **kw):
        self.next_id += 1
        self.sent.append((chat_id, text))
        self.live[self.next_id] = text
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, text, chat_id, message_id, **kw):
        if self.fail_edit:
            # Telegram на edit несуществующего поста отвечает именно
            # TelegramBadRequest «message to edit not found» (правка 23.12:
            # RuntimeError в фейке считался «сетевым сбой» — не пересоздание)
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(
                method="editMessageText",
                message="Bad Request: message to edit not found")
        self.edits.append((chat_id, message_id, text))
        self.live[message_id] = text

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pins.append((chat_id, message_id))

    async def forward_message(self, chat_id, from_chat_id, message_id, **kw):
        self.forwards.append((chat_id, from_chat_id, message_id))
        text = self.live.get(message_id)
        return SimpleNamespace(message_id=9000 + message_id,
                               text=text, html_text=text)

    async def delete_message(self, chat_id, message_id, **kw):
        self.deleted.append((chat_id, message_id))


def _mk_db():
    tmp = tempfile.mkdtemp()
    return Database(str(Path(tmp) / "t.db")), tmp


def _job(db, jid, title, company="BetCorp", salary="$3–5k"):
    v = parse_vacancy_text(f"{title} | {company}, {salary} remote, iGaming\n"
                           "Обязанности: закуп трафика.\nПисать: @hr_user")
    v.job_id = jid
    db.add_job(jid, f"slug{jid}", f"https://hirify.me/jobs/slug{jid}",
               title=v.title, company=company, salary=v.salary)
    db.save_moderation(jid, vacancy_to_payload(v))


def _posted(db, jid, msg_id, status="posted", days_ago=0):
    db.mark_posted(jid, msg_id)
    if status != "posted":
        db.conn.execute("UPDATE jobs SET mod_status=? WHERE job_id=?",
                        (status, jid))
        db.conn.commit()
    if days_ago:
        db.conn.execute(
            "UPDATE jobs SET posted_at=datetime('now', ?) WHERE job_id=?",
            (f"-{days_ago} day", jid))
        db.conn.commit()


def CFG():
    return Config(pin_digest_channel="-100123", pin_digest_days=5,
                  gwvaki_app_url=APP_URL, admin_chat_id=ADMIN)


def test_render_groups_days_and_links():
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _job(db, 2, "Affiliate Manager")
    _posted(db, 1, 11, days_ago=1)   # вчера
    _posted(db, 2, 22)               # сегодня
    rows = db.recent_channel_posts(days=5)
    html = render_pin_digest(rows, days=5)
    assert html.count("📌") == 2                      # две группы дней
    assert "Сегодня" in html and "Вчера" in html
    assert 'href="https://t.me/gwvaki/22"' in html    # ссылки на посты
    assert 'href="https://t.me/gwvaki/11"' in html
    assert "1." in html and "2." in html              # нумерация сквозная
    assert "BetCorp" in html and "$3–5k" in html      # мета «компания · зп»
    assert "за последние 5 дн" in html
    assert len(html) < 4096


def test_render_closed_locked_empty():
    db, _ = _mk_db()
    _job(db, 1, "Data Analyst")
    _posted(db, 1, 33, status="closed")
    html = render_pin_digest(db.recent_channel_posts(days=5), days=5)
    assert "🔒" in html                                # закрытая — с замком
    assert render_pin_digest([], days=5).count("Пока пусто") == 1


def test_render_cap_and_length():
    """Потолок 40 + лимит длины: длинные заголовки не рвут пост."""
    db, _ = _mk_db()
    for i in range(60):
        _job(db, i, f"Very Long Vacancy Title Number {i} " + "x" * 150)
        _posted(db, i, 1000 + i)
    html = render_pin_digest(db.recent_channel_posts(days=5), days=5,
                             max_items=40)
    assert len(html) < 4096, "пост обязан влезать в лимит Telegram"
    assert "…и ещё" in html                           # честный хвост
    assert html.count("href=") >= 10                  # строки вакансий есть


def test_keyboard_button():
    """Кнопка — КОРОТКАЯ «Вакансии» (закреп читают с телефона) и ведёт
    ДИПЛИНКОМ на мини-апп бота, а не на сайт в браузере (жалоба 16.12)."""
    kb = pin_digest_keyboard(DEEPLINK)
    assert kb and kb.inline_keyboard[0][0].url == DEEPLINK
    assert kb.inline_keyboard[0][0].text == "Вакансии"
    assert pin_digest_keyboard("") is None
    assert pin_digest_keyboard("http://nossl") is None   # не-https не пройдёт
    # диплинк строится из username бота мини-аппа (gwvaki_app_bot)
    assert app_deeplink(CFG()) == DEEPLINK
    # бота не задали — честный фолбэк на https-адрес сайта
    assert app_deeplink(Config(gwvaki_app_bot="",
                               gwvaki_app_url=APP_URL)) == APP_URL
    # нет ни бота, ни сайта — кнопки не будет
    assert app_deeplink(Config(gwvaki_app_bot="", gwvaki_app_url="")) is None


def test_hash_ignores_stamp():
    """Хеш — по телу без штампа «обновлено»: проходы монитора (другая
    минута) НЕ дёргают edit поста — правка только при смене состава."""
    from datetime import datetime, timedelta, timezone
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    rows = db.recent_channel_posts(days=5)
    t1 = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
    t2 = t1 + timedelta(hours=2)   # та же дата: «Сегодня/Вчера» не едут
    assert _digest_body(rows, t1) == _digest_body(rows, t2)  # тело стабильно
    # а штамп в шапке — тикает (но в хеш не входит)
    assert render_pin_digest(rows, 5, now=t1) != render_pin_digest(rows, 5, now=t2)


def test_merge_pin_text_units():
    """Вклейка списка в живой текст: шапка/подвал владельца нетронуты,
    хвост «…и ещё» не навязывается, без маркеров — None (полный шаблон)."""
    live = ("Своя шапка\n\n📌 <b>Сегодня · 16.12</b>\n"
            "1. Старая вакансия\n\n—\n<i>свой подвал</i>")
    merged = _merge_pin_text(live, "📌 <b>Сегодня · 16.12</b>\n1. Новая\n2. Ещё")
    assert merged == ("Своя шапка\n\n📌 <b>Сегодня · 16.12</b>\n"
                      "1. Новая\n2. Ещё\n\n—\n<i>свой подвал</i>")
    # хвост удалён владельцем — не возвращаем
    m = _merge_pin_text("Шапка\n1. A", "1. A\n\n…и ещё 5 — в каталоге (кнопка ниже)")
    assert m == "Шапка\n1. A" and "…" not in m
    # хвост владельцем оставлен — обновляем (свежий из списка)
    m = _merge_pin_text("Шапка\n1. A\n\n…и ещё 2 — x",
                        "1. A\n\n…и ещё 5 — в каталоге (кнопка ниже)")
    assert "…и ещё 5" in m and "…и ещё 2" not in m
    # пустое окно: список заменяется заглушкой, обвязка — как у владельца
    m = _merge_pin_text("Шапка\n1. A\n\n—\nфутер", EMPTY_TEXT)
    assert m == f"Шапка\n{EMPTY_TEXT}\n\n—\nфутер"
    # маркеров нет — вклейка невозможна
    assert _merge_pin_text("владелец всё переработал", "1. A") is None


def test_restamp():
    """Штамп «обновлено …» в шапке владельца осведляется; строку он мог
    переписать (другие разделители) или удалить — тогда не трогаем."""
    from datetime import datetime, timezone
    now = datetime(2026, 12, 16, 4, 30, tzinfo=timezone.utc)
    assert _restamp("<i>обновлено 01.01, 05:00 МСК</i>", now) \
        == "<i>обновлено 16.12, 04:30 МСК</i>"
    assert _restamp("Обновлено 01.01 в 05:00", now) == "Обновлено 16.12, 04:30"
    assert _restamp("штамп удалли владельцем", now) == "штамп удалли владельцем"


def test_refresh_keeps_owner_formatting():
    """Жалоба 16.12: владелец правил закреп руками (своя шапка «Дайджест»,
    убрал подвал и хвост), публикация новой вакансии затирала правки
    шаблоном. Теперь обновляется ТОЛЬКО список: шапка/подвал живы,
    удалённый хвост не возвращается, штамп в шапке осведляется."""
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    bot, cfg = FakeBot(), CFG()
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True  # создан

    # владелец переработал пост руками: своя шапка, подвал убрал целиком
    bot.owner_edit(501, "🎯 <b>Дайджест вакансий</b>\n"
                        "<i>обновлено 01.01, 05:00 МСК</i>\n\n"
                        "📌 <b>Сегодня · 16.12</b>\n"
                        '1. <a href="https://t.me/gwvaki/11">Senior Media'
                        ' Buyer</a> — <i>BetCorp · $3–5k</i>')
    _job(db, 2, "Affiliate Manager")
    _posted(db, 2, 22)
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True

    # живой текст читался форвардом в админ-чат, копия удалена сразу
    assert bot.forwards == [(ADMIN, "-100123", 501)]
    assert bot.deleted == [(ADMIN, 9501)]
    assert len(bot.sent) == 1                  # пост не дублируется
    assert len(bot.edits) == 1                 # ровно одна правка
    text = bot.edits[0][2]
    assert "🎯 <b>Дайджест вакансий</b>" in text   # шапка владельца жива
    assert "GW · свежие вакансии" not in text     # шаблон не навязан
    assert "Список живёт сам" not in text         # подвал не вернулся
    assert "t.me/gwvaki/22" in text               # список обновился
    assert "t.me/gwvaki/11" in text
    # штамп осведляется реальной датой (время-бомба: зашитая «16.12» красила
    # CI на следующий день после правки) — сверяемся с сегодня ПО МСК
    # (штамп пишется в _MSK; локальная дата расходится с ней после 21:00 UTC)
    msk_today = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m")
    assert f"обновлено {msk_today}," in text and "01.01" not in text  # штамп свежий
    # состав не менялся — пост вообще не трогаем (правки живут дальше)
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    assert len(bot.edits) == 1 and len(bot.forwards) == 1


def test_refresh_flow_create_edit_recreate():
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    bot, cfg = FakeBot(), CFG()

    # 1) первый спринт: создать + закрепить, msg_id и хеш в настройках
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    assert len(bot.sent) == 1 and bot.pins == [("-100123", 501)]
    assert db.get_setting(KEY_MSG_ID, "") == "501"
    assert db.get_setting(KEY_HASH, "")

    # 2) без изменений: хеш совпал — ни edit, ни нового поста
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    assert len(bot.sent) == 1 and not bot.edits

    # 3) новая публикация: пост РЕДАКТИРУЕТСЯ, не дублируется
    _job(db, 2, "Affiliate Manager")
    _posted(db, 2, 22)
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    assert len(bot.sent) == 1
    assert len(bot.edits) == 1 and bot.edits[0][1] == 501
    assert "t.me/gwvaki/22" in bot.edits[0][2]

    # 4) пост удалили руками: edit падает → создаём заново и закрепляем
    bot.fail_edit = True
    _job(db, 3, "CRM Manager")
    _posted(db, 3, 33)
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    assert len(bot.sent) == 2 and bot.pins == [("-100123", 501),
                                               ("-100123", 502)]
    assert db.get_setting(KEY_MSG_ID, "") == "502"
    assert "t.me/gwvaki/33" in bot.sent[1][1]


def test_refresh_disabled_without_channel():
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    bot = FakeBot()
    cfg = Config(pin_digest_channel="", gwvaki_app_url=APP_URL)
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is False
    assert not bot.sent and not bot.edits


def test_refresh_not_modified_no_duplicate():
    """«message is not modified» (состав уже тот же, хеш от старой версии
    кода) — успех без пересоздания: дубль поста в канале недопустим."""
    from aiogram.exceptions import TelegramBadRequest

    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    bot, cfg = FakeBot(), CFG()
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True

    # хеш «прошлой версии» — не совпадает с новым, но пост уже актуален
    db.set_setting(KEY_HASH, "stale-hash-of-old-format")

    class _NM(FakeBot):
        async def edit_message_text(self, text, chat_id, message_id, **kw):
            raise TelegramBadRequest(
                method="editMessageText", message="Bad Request: message is not modified")

    bot2 = _NM()
    bot2.sent, bot2.pins = bot.sent, bot.pins
    bot2.live = dict(bot.live)   # живой пост на месте (вклейка тоже упадёт в not_modified)
    assert asyncio.run(refresh_pin_digest(bot2, cfg, db)) is True
    assert len(bot2.sent) == 1                     # дубля нет — не создавали
    assert db.get_setting(KEY_HASH, "") != "stale-hash-of-old-format"


def test_post_link_backfill():
    """Переезд канала 15.12: посты ДО него — ссылки в @Gambleworkvac,
    после — в @gwvaki (колонку размечаем при открытии старой базы)."""
    import sqlite3
    tmp = tempfile.mkdtemp()
    path = str(Path(tmp) / "old.db")
    raw = sqlite3.connect(path)
    # «старая» база: схема эпохи до post_link — остальное добавит миграция
    raw.executescript("""
        CREATE TABLE jobs (
            job_id INTEGER PRIMARY KEY, slug TEXT, url TEXT, title TEXT,
            company TEXT, salary TEXT, tg_contacts TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL,
            sent_at TEXT, status TEXT NOT NULL DEFAULT 'new',
            vacancy_id INTEGER, source TEXT NOT NULL DEFAULT '',
            access_type TEXT,
            mod_status TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '',
            dedup_hash TEXT NOT NULL DEFAULT '', chan_msg_id INTEGER NOT NULL DEFAULT 0,
            posted_at TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
    """)
    rows = [
        (1, "Old Job", "C1", "posted", "2026-12-14 15:50", 240),
        (2, "New Job", "C2", "posted", "2026-12-16 10:00", 6),
        (3, "No Post", "C3", "closed", "2026-12-15 13:15", 0),
    ]
    raw.executemany(
        "INSERT INTO jobs (job_id, title, company, mod_status, posted_at,"
        " chan_msg_id, first_seen) VALUES (?,?,?,?,?,?, '2026-12-14 00:00')",
        rows)
    raw.commit()
    raw.close()

    db = Database(path)  # открытие прогоняет миграции + бэкфилл post_link
    def post_link(jid):
        return db.conn.execute("SELECT post_link FROM jobs WHERE job_id=?",
                               (jid,)).fetchone()[0]
    assert post_link(1) == "https://t.me/Gambleworkvac"
    assert post_link(2) == "https://t.me/gwvaki"
    assert post_link(3) == ""  # поста нет — базы ссылки не нужно


def test_render_uses_post_link_and_skips_linkless():
    db, _ = _mk_db()
    _job(db, 1, "Old Channel Job")
    _job(db, 2, "New Channel Job")
    _job(db, 3, "Deleted Post Job")
    _posted(db, 1, 240, days_ago=2)
    _posted(db, 2, 7)
    _posted(db, 3, 0)
    db.conn.execute("UPDATE jobs SET post_link='https://t.me/Gambleworkvac'"
                    " WHERE job_id=1")
    db.conn.commit()
    html = render_pin_digest(db.recent_channel_posts(days=5), days=5)
    assert 'href="https://t.me/Gambleworkvac/240"' in html   # пост в старом
    assert 'href="https://t.me/gwvaki/7"' in html            # пост в новом
    assert "Deleted Post Job" in html
    assert "https://t.me/gwvaki/0" not in html                # без поста — без ссылки


# ------------------------- правка 23.12: гонка и фантомы --------------------

def test_concurrent_refresh_single_edit():
    """Инцидент 23.12: вал публикаций 15:48–15:52 запустил refresh-хуки
    ПАРАЛЛЕЛЬНО (asyncio.create_task после каждой публикации) — гонка на
    edit/форвардах порождала фантомные посты и уезжала msg_id. Теперь
    refresh сериализован локом: 8 конкурентных вызовов при вале вакансий
    → ровно ОДИН edit, ни одного лишнего поста, хеш в БД один."""
    db, _ = _mk_db()
    bot, cfg = FakeBot(), CFG()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)

    async def scenario():
        # хук №1 создаёт пост; далее «вал»: 7 публикаций подряд, их хуки
        # идут параллельно — как в handlers._mod_done после каждой кнопки
        await refresh_pin_digest(bot, cfg, db)
        for i in range(2, 9):
            _job(db, i, f"Affiliate Manager {i}")
            _posted(db, i, 100 + i)
        await asyncio.gather(*[
            refresh_pin_digest(bot, cfg, db) for _ in range(7)
        ])

    asyncio.run(scenario())
    assert len(bot.sent) == 1, "дублей поста быть не должно"
    assert len(bot.edits) == 1, "грязных конкурентных правок — одна не может быть"
    assert db.get_setting(KEY_MSG_ID, "") == "501"


def test_phantom_msg_id_recreated_and_repinned():
    """Фантомный msg_id из старой гонки (инцидент: БД хранила 311, поста
    в канале НЕТ, «Post not found»): refresh обязан создать новый пост,
    ЗАКРЕПИТЬ его и записать ЕГО msg_id — цикл замыкается, закреп жив."""
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    bot, cfg = FakeBot(), CFG()

    # симулируем хвост инцидента: msg_id несуществующего поста + «чужой» хеш
    db.set_setting(KEY_MSG_ID, "311")
    db.set_setting(KEY_HASH, "phantom-hash")
    # поста 311 в канале нет → форвард и edit отвечают как настоящий
    # Telegram: TelegramBadRequest «not found» (RuntimeError = «сеть»,
    # при нём пересоздание запрещено)
    class _Phantom(FakeBot):
        async def forward_message(self, chat_id, from_chat_id, message_id, **kw):
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(
                method="forwardMessage",
                message="Bad Request: message to forward not found")

        async def edit_message_text(self, text, chat_id, message_id, **kw):
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(
                method="editMessageText",
                message="Bad Request: message to edit not found")

    bot = _Phantom()
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    assert len(bot.sent) == 1                        # новый пост создан
    assert bot.pins == [("-100123", 501)]            # и закреплён
    assert db.get_setting(KEY_MSG_ID, "") == "501"  # msg_id реального поста
    assert db.get_setting(KEY_HASH, "") != "phantom-hash"


def test_edit_fail_no_phantom_recreate():
    """edit упал по СЕТИ/фладу, но пост жив: пересоздавать НЕЛЬЗЯ — плодили
    бы фантомные посты при каждом чихе (как в инциденте 23.12). Ждём
    следующего прохода: ни нового поста, ни перезаписи msg_id/хеша."""
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    bot, cfg = FakeBot(), CFG()
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is True
    old_msg = db.get_setting(KEY_MSG_ID, "")

    _job(db, 2, "Affiliate Manager")
    _posted(db, 2, 22)

    class _Flood(FakeBot):
        async def edit_message_text(self, text, chat_id, message_id, **kw):
            raise RuntimeError("Too Many Requests: retry after 3")

    bot2 = _Flood()
    bot2.sent, bot2.pins, bot2.live = (list(bot.sent), list(bot.pins),
                                       dict(bot.live))
    assert asyncio.run(refresh_pin_digest(bot2, cfg, db)) is False
    assert len(bot2.sent) == 1          # фантомных постов НЕ плодим
    assert db.get_setting(KEY_MSG_ID, "") == old_msg  # msg_id не уехал


def test_unpinned_new_post_not_committed():
    """Создали пост, но pin_chat_message упал: пост-«сирота» удаляется,
    msg_id НЕ записывается в БД — не должно быть рассинхрона «в БД одно,
    в канале другое» (инцидент 23.12: закреп остался старым, БД уже
    хранила новый msg_id)."""
    db, _ = _mk_db()
    _job(db, 1, "Senior Media Buyer")
    _posted(db, 1, 11)
    cfg = CFG()

    class _NoPin(FakeBot):
        async def pin_chat_message(self, chat_id, message_id, **kw):
            raise RuntimeError("Not enough rights to manage pinned messages")

    bot = _NoPin()
    assert asyncio.run(refresh_pin_digest(bot, cfg, db)) is False
    assert db.get_setting(KEY_MSG_ID, "") == ""    # сирота не записан
    assert db.get_setting(KEY_HASH, "") == ""
    assert len(bot.deleted) == 1                    # пост-сирота убран из канала
