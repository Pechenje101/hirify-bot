"""Чаты-источники, АНОНИМНЫЙ путь: чтение супергрупп embed-виджетами
t.me/<чат>/<id>?embed=1 без бота в чате (порт v2.6 T3 из проекта Б).

Проверки: парсер embed-страниц (пост / «не найдено» / служебное без
текста / reply-цитата / якорь-контакт / ISO-даты), архипелаг-поиск
верха GroupWebReader.find_top (якорная сетка → мост с эскалацией →
бисекция → верификация: дыры в десятки тысяч id, острова, тихие и
пустые чаты), окно скана scan_above, веб-проход монитора
(_collect_group_web_posts: первый проход — курсор + догон хвоста;
окна растут и сбрасываются; суточный ре-анкор; изоляция транзиентов
t.me), конвейер сообщений из веб-прохода (фильтры русский/удалёнка,
доставка, дедуп с бот-путём по общему job_id), конфиг-валидация
GROUP_WEB_*.
"""
import asyncio
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.channels import ChannelTransientError, channel_job_id  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.monitor import Monitor  # noqa: E402
from app.tg_groups import GroupWebReader, _parse_dt, parse_embed_html  # noqa: E402

RU_VACANCY = (
    "Ищем Middle Python-разработчика в iGaming.\n"
    "Работа полностью удалённая.\n"
    "Зарплата: 3000$.\n"
    "Опыт от 2 лет, FastAPI, PostgreSQL.\n"
    "Пишите @hr_contact"
)
EN_VACANCY = (
    "We are hiring Middle Python Developer, fully remote.\n"
    "Salary: $3000. Experience 2+ years.\n"
    "Contact @hr_contact"
)
RU_OFFICE = RU_VACANCY.replace(
    "Работа полностью удалённая.", "Офис в Лимассоле, 5 дней в неделю.")
RU_VACANCY_2 = (
    "Ищем Senior QA Engineer в финтех.\n"
    "Полная удалёнка из любой точки мира.\n"
    "Зарплата 2800$.\n"
    "Опыт от 3 лет, Selenium, pytest.\n"
    "Пишите @qa_contact"
)

NOT_FOUND_HTML = (
    '<html><body><div class="tgme_page_title">CY iT HR</div>'
    '<div class="tgme_page_extra">44 579 members</div>'
    '<a class="tgme_action_button_new">View Post</a>'
    "</body></html>"
)


def _fresh_dt() -> str:
    """Дата поста «2 дня назад» — попадание в поиске верха считается
    свежим, хвост тишины над ним короткий (детерминизм тестов)."""
    return (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()


def embed_html(name: str, mid: int, text: str,
               dt: str | None = None,
               contact_href: str = "", reply: str = "") -> str:
    """Компактный шаблон реальной страницы виджета t.me/<name>/<id>."""
    if dt is None:
        dt = _fresh_dt()
    parts = [
        '<html><body><div class="tgme_widget_message_wrap">',
        f'<div class="tgme_widget_message text_not_supported_wrap '
        f'js-widget_message" data-post="{name}/{mid}">',
        '<div class="tgme_widget_message_author accent_color">'
        f'<a href="https://t.me/{name}">CY iT HR</a></div>',
    ]
    if reply:
        parts.append(
            '<div class="tgme_widget_message_reply">'
            '<div class="tgme_widget_message_text js-message_reply_text">'
            f"{reply}</div></div>")
    body = text.replace("\n", "<br/>").replace("!", "&#33;")
    parts.append(
        '<div class="tgme_widget_message_bubble">'
        '<div class="tgme_widget_message_text js-message_text">'
        f'{body}'
        + (f'<a href="{contact_href}">контакт для связи</a>'
           if contact_href else "")
        + "</div>"
        '<div class="tgme_widget_message_date">'
        f'<time datetime="{dt}"></time></div></div>')
    parts.append("</div></div></body></html>")
    return "".join(parts)


class FakeClient:
    """Транспорт с картой видимых сообщений: {id: text} (без — «не найдено»)."""

    def __init__(self, visible: dict[int, str] | set[int]) -> None:
        self.posts = (visible if isinstance(visible, dict)
                      else {mid: "пост чата" for mid in visible})
        self.calls: list[int] = []

    async def fetch_embed(self, name: str, mid: int) -> str:
        self.calls.append(mid)
        if mid in self.posts:
            return embed_html(name, mid, self.posts[mid])
        return NOT_FOUND_HTML


class FakeReader:
    """Заглушка читателя для веб-прохода монитора: карта постов + top."""

    def __init__(self, visible: dict[int, str] | set[int], top: int,
                 now: str | None = None) -> None:
        self.posts = (visible if isinstance(visible, dict)
                      else {mid: "пост чата" for mid in visible})
        self.top = top
        self.find_calls = 0
        self.now = now or _fresh_dt()
        self._fake = FakeClient(visible)

    async def find_top(self, jitter: int | None = None) -> int:
        self.find_calls += 1
        return self.top

    async def fetch_message(self, mid: int) -> dict | None:
        if mid not in self.posts:
            return None
        return {"id": mid, "text": self.posts[mid], "created_at": self.now}

    async def scan_above(self, cursor: int,
                         window: int | None = None) -> tuple[list[dict], int]:
        posts, top = [], cursor
        for mid in range(cursor + 1, cursor + 1 + int(window or 25)):
            m = await self.fetch_message(mid)
            if m:
                posts.append(m)
                top = mid
        return posts, top


class ExplodingReader(FakeReader):
    """Транзиент t.me на любом запросе — «тихий час»."""

    async def fetch_message(self, mid: int) -> dict | None:
        raise ChannelTransientError("HTTP 429 от t.me/cyprusithr/%d" % mid)

    async def scan_above(self, cursor, window=None):
        raise ChannelTransientError("HTTP 429 от t.me/s/cyprusithr")

    async def find_top(self, jitter=None) -> int:
        raise ChannelTransientError("HTTP 429 от t.me/s/cyprusithr")


# ------------------------------------------------------------ парсер


def test_parse_embed_found():
    p = parse_embed_html(
        embed_html("cyprusithr", 98724,
                   "#vacancy #remote\nИщем QA, удалённо.\nЗп 3000$",
                   dt="2026-12-10T09:15:00+00:00"),
        "cyprusithr")
    assert p == {"id": 98724,
                 "text": "#vacancy #remote\nИщем QA, удалённо.\nЗп 3000$",
                 "created_at": "2026-12-10T09:15:00+00:00"}


def test_parse_embed_html_entity_decoded():
    p = parse_embed_html(embed_html("c", 5, "Вакансия! Удалённо!"), "c")
    assert p["text"] == "Вакансия! Удалённо!"


def test_parse_dt_variants():
    assert _parse_dt("2026-12-10T09:15:00+00:00") is not None
    assert _parse_dt("2026-12-10 09:15:00") is not None
    assert _parse_dt("2026-12-10T09:15:00Z") is not None
    assert _parse_dt("2026-12-10T09:15:00.123+03:00") is not None
    assert _parse_dt("не дата") is None
    assert _parse_dt("2026-13-99 99:99:99") is None


def test_parse_embed_not_found():
    assert parse_embed_html(NOT_FOUND_HTML, "cyprusithr") is None
    assert parse_embed_html("", "cyprusithr") is None


def test_parse_embed_service_message_no_text():
    """Служебное сообщение (вступил в чат) — валидный id, пустой текст:
    курсор через него проходит, детектор вакансий отсеет."""
    html = (
        '<div data-post="cyprusithr/55"></div>'
        '<time datetime="2026-12-10T09:15:00+00:00"></time>'
    )
    p = parse_embed_html(html, "cyprusithr")
    assert p == {"id": 55, "text": "", "created_at": "2026-12-10T09:15:00+00:00"}


def test_parse_embed_reply_quote_not_captured():
    """Reply-цитата (js-message_reply_text) НЕ попадает в текст поста."""
    p = parse_embed_html(
        embed_html("cyprusithr", 77, RU_VACANCY, reply="старый пост с вакансией"),
        "cyprusithr")
    assert "старый пост" not in p["text"]
    assert "Middle Python" in p["text"]


def test_parse_embed_contact_anchor_appended():
    """Контакт в href якоря «контакт для связи» дописывается в текст
    строкой «✉️ Контакт: @…» (юserнейма в тексте нет)."""
    p = parse_embed_html(
        embed_html("cyprusithr", 88, RU_VACANCY.replace("Пишите @hr_contact", "Контакты:"),
                   contact_href="https://t.me/hr_contact"),
        "cyprusithr")
    assert "✉️ Контакт: @hr_contact" in p["text"]


# ------------------------------------------------------------ поиск верха


def _reader(visible) -> tuple[GroupWebReader, FakeClient]:
    client = FakeClient(visible)
    return GroupWebReader(client, "cyprusithr", pause=0.0), client


def test_find_top_dense_with_holes():
    """Живой чат как cyprusithr: старый остров на 1к и плотный
    кластер на 120000..121400 (дырки каждые 13 id), между ними —
    дыра в 118 000 id. Мост шагом 1000 пересекает дыру (якорь —
    1000, кластер шире шага моста — гарантированное попадание),
    бисекция+верификация доводят верх точно до 121400."""
    visible = {1000: "старое"}
    for mid in range(120000, 121401):
        if mid % 13:
            visible[mid] = "пост"
    reader, client = _reader(visible)
    top = asyncio.run(reader.find_top(jitter=0))
    assert top == 121400
    assert len(client.calls) < 400  # бюджет поиска не исчерпан


def test_find_top_empty_chat():
    reader, _ = _reader({})
    assert asyncio.run(reader.find_top(jitter=0)) == 0


def test_find_top_small_quiet_chat():
    """Малый чат: якорь 256, кластер прямо над ним дорезается
    бисекцией [256, 1256] до точного верха 299."""
    reader, _ = _reader(set(range(250, 300)))
    assert asyncio.run(reader.find_top(jitter=0)) == 299


def test_find_top_island_behind_hole():
    """Остров за дырой в тысячи id ловится мостом (шаг 1000):
    якорь 1000, следующий кластер 5000..5010."""
    visible = set(range(1000, 1006)) | set(range(5000, 5011))
    reader, _ = _reader(visible)
    assert asyncio.run(reader.find_top(jitter=0)) == 5010


def test_find_top_anchor_above_everything():
    """Якорь выше реального верха не путает поиск: сетка отдаёт самый
    высокий видимый якорь, мост сверху пуст — верх = якорь."""
    reader, _ = _reader({1000: "одиночный пост"})
    assert asyncio.run(reader.find_top(jitter=0)) == 1000


def test_find_top_jitter_moves_grid_phase():
    """Кластер между узлами сетки без джиттера, с джиттером — попадание
    (суточные ре-анкоры с разными фазами вылавливают узкие кластеры)."""
    visible = {1000: "якорь"}
    visible.update({mid: "пост" for mid in range(12345, 12401)})
    reader, _ = _reader(visible)
    assert asyncio.run(reader.find_top(jitter=0)) == 1000  # фаза не легла
    reader2, _ = _reader(visible)
    assert asyncio.run(reader2.find_top(jitter=350)) == 12400  # сдвиг сетки


def test_scan_above_window_with_holes():
    reader = GroupWebReader(FakeClient({101: "a", 103: "b", 105: "c"}),
                            "cyprusithr", pause=0.0)
    posts, top = asyncio.run(reader.scan_above(100, 10))
    assert [p["id"] for p in posts] == [101, 103, 105]
    assert top == 105


def test_scan_above_empty_window():
    reader = GroupWebReader(FakeClient({}), "cyprusithr", pause=0.0)
    posts, top = asyncio.run(reader.scan_above(100, 10))
    assert posts == [] and top == 100


# ------------------------------------------------------- веб-проход монитора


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


def make_monitor(backfill: int = 150):
    cfg = Config(bot_token="x")
    cfg.hirify_feeds = ""
    cfg.tg_channels = ""
    cfg.group_sources = "cyprusithr"
    cfg.remote_strict = False
    cfg.crypto_strict = False
    cfg.industry_strict = False
    cfg.group_web_backfill = backfill
    cfg.hirify_source_mode = "cookie"
    cfg.contacts_mode = "auto"
    sender = FakeSender()
    tmpdir = tempfile.mkdtemp(prefix="hirify_groupweb_test_")
    db = Database(Path(tmpdir) / "t.db")
    db.add_subscriber(1, "@tester")
    mon = Monitor(None, db, sender, cfg)
    return mon, sender, db


def _feed(mon):
    return mon._group_feed("cyprusithr")


def _inject(mon, reader):
    mon._group_web_reader = lambda name: reader  # noqa: E731 — заглушка в тесте


def test_web_first_pass_anchor_and_backfill():
    mon, _, db = make_monitor(backfill=10)
    reader = FakeReader({120991: RU_VACANCY, 121000: RU_VACANCY_2}, top=121000)
    _inject(mon, reader)
    posts = asyncio.run(mon._collect_group_web_posts(_feed(mon)))
    assert [p["id"] for p in posts] == [120991, 121000]  # догон хвоста
    assert db.get_setting("grp_cursor:cyprusithr") == "121000"
    assert mon._group_windows["cyprusithr"] == mon.cfg.group_web_window
    db.close()


def test_web_first_pass_top_not_found():
    mon, _, db = make_monitor()
    _inject(mon, FakeReader({}, top=0))
    posts = asyncio.run(mon._collect_group_web_posts(_feed(mon)))
    assert posts == []
    assert not db.get_setting("grp_cursor:cyprusithr")
    db.close()


def test_web_second_pass_scan_moves_cursor():
    mon, _, db = make_monitor()
    db.set_setting("grp_cursor:cyprusithr", "100")
    _inject(mon, FakeReader({101: RU_VACANCY, 103: RU_VACANCY_2}, top=103))
    posts = asyncio.run(mon._collect_group_web_posts(_feed(mon)))
    assert [p["id"] for p in posts] == [101, 103]
    assert db.get_setting("grp_cursor:cyprusithr") == "103"
    db.close()


def test_web_empty_pass_grows_window():
    mon, _, db = make_monitor()
    db.set_setting("grp_cursor:cyprusithr", "100")
    _inject(mon, FakeReader({}, top=100))
    w0 = mon.cfg.group_web_window
    assert asyncio.run(mon._collect_group_web_posts(_feed(mon))) == []
    assert mon._group_windows["cyprusithr"] == w0 * 2
    assert asyncio.run(mon._collect_group_web_posts(_feed(mon))) == []
    assert mon._group_windows["cyprusithr"] == w0 * 4
    assert db.get_setting("grp_cursor:cyprusithr") == "100"  # курсор цел
    db.close()


def test_web_find_resets_window_and_moves_cursor():
    mon, _, db = make_monitor()
    db.set_setting("grp_cursor:cyprusithr", "100")
    mon._group_windows["cyprusithr"] = mon.cfg.group_web_window * 8
    _inject(mon, FakeReader({101: RU_VACANCY}, top=101))
    posts = asyncio.run(mon._collect_group_web_posts(_feed(mon)))
    assert [p["id"] for p in posts] == [101]
    assert mon._group_windows["cyprusithr"] == mon.cfg.group_web_window
    assert db.get_setting("grp_cursor:cyprusithr") == "101"
    db.close()


def test_web_reanchor_jump_once_per_day():
    """Окно у потолка и пусто — ре-анкор ищет верх, курсор прыгает
    к новому верху; второй вызов в те же сутки НЕ дёргает поиск."""
    mon, _, db = make_monitor()
    db.set_setting("grp_cursor:cyprusithr", "100")
    mon._group_windows["cyprusithr"] = mon.cfg.group_web_max_window
    reader = FakeReader({}, top=900000)
    _inject(mon, reader)
    assert asyncio.run(mon._collect_group_web_posts(_feed(mon))) == []
    assert reader.find_calls == 1
    assert db.get_setting("grp_cursor:cyprusithr") == "900000"
    assert db.get_setting("grp_reanchor_at:cyprusithr")
    # те же сутки — ре-анкора нет, поиск не тратится
    assert asyncio.run(mon._collect_group_web_posts(_feed(mon))) == []
    assert reader.find_calls == 1
    db.close()


def test_web_transient_error_isolated():
    """Транзиент t.me (429/5xx) — тихий час: чат пропускается, курсор
    и окно не трогаем (троттлинг ≠ «поста нет»)."""
    mon, _, db = make_monitor()
    db.set_setting("grp_cursor:cyprusithr", "100")
    mon._group_windows["cyprusithr"] = 100
    _inject(mon, ExplodingReader({}, top=100))
    assert asyncio.run(mon._collect_group_web_posts(_feed(mon))) == []
    assert db.get_setting("grp_cursor:cyprusithr") == "100"
    assert mon._group_windows["cyprusithr"] == 100
    db.close()


# ------------------------------------------------------- конвейер из веб-прохода


def _run_web_post(mon, mid: int, text: str):
    feed = _feed(mon)
    item = {"id": mid, "text": text, "created_at": _fresh_dt()}
    stats = mon._new_stats()
    subscribers = mon.db.subscriber_settings()
    asyncio.run(mon._process_group_web_post(
        channel_job_id("cyprusithr", mid), f"grp_cyprusithr-{mid}",
        f"https://t.me/cyprusithr/{mid}", feed, item, stats, subscribers))
    return stats


def test_web_post_sent():
    mon, sender, db = make_monitor()
    stats = _run_web_post(mon, 500, RU_VACANCY)
    assert len(sender.sent) == 1
    assert sender.vacancies[0].feed_key == "grp_cyprusithr"
    assert sender.vacancies[0].has_direct_contact
    job_id = channel_job_id("cyprusithr", 500)
    assert db.job_status(job_id) == "sent"
    assert stats["sent"] == 1
    db.close()


def test_web_post_filters():
    mon, sender, db = make_monitor()
    _run_web_post(mon, 1, "Всем привет, как дела?")
    assert db.job_status(channel_job_id("cyprusithr", 1)) == "skipped_not_vacancy"
    _run_web_post(mon, 2, EN_VACANCY)
    assert db.job_status(channel_job_id("cyprusithr", 2)) == "skipped_lang"
    _run_web_post(mon, 3, RU_OFFICE)
    assert db.job_status(channel_job_id("cyprusithr", 3)) == "skipped_not_remote"
    assert sender.sent == []  # ничего не доставлено
    db.close()


def test_web_post_no_contact_skipped_by_pipeline():
    mon, sender, db = make_monitor()
    _run_web_post(mon, 4, RU_VACANCY.replace("Пишите @hr_contact", ""))
    assert db.job_status(channel_job_id("cyprusithr", 4)) == "skipped_no_contact"
    assert sender.sent == []
    db.close()


def test_web_and_bot_path_dedup():
    """Веб-проход обработал сообщение — бот-путь (Bot API) по тому же
    id сообщения отвечает «dup»: job_id один на оба пути."""
    mon, sender, db = make_monitor()
    _run_web_post(mon, 100, RU_VACANCY)
    assert len(sender.sent) == 1
    status = asyncio.run(mon.process_group_message("cyprusithr", 100, RU_VACANCY))
    assert status == "dup"
    assert len(sender.sent) == 1  # повтора доставки нет
    db.close()


def test_bot_path_message_not_rescanned_by_web():
    """Обратный порядок: бот-путь обработал сообщение — веб-проход его
    не тащит повторно (known_job_ids в _dedup_fresh)."""
    mon, sender, db = make_monitor()
    feed = _feed(mon)
    db.set_setting("grp_cursor:cyprusithr", "99")
    reader = FakeReader({100: RU_VACANCY}, top=100)
    _inject(mon, reader)
    # бот-путь уже обработал 100
    assert asyncio.run(
        mon.process_group_message("cyprusithr", 100, RU_VACANCY)) == "sent"
    asyncio.run(mon._collect_group_web_posts(feed))
    # веб-проход курсор двигает, но сообщение уже известно — не вернётся
    job_id = channel_job_id("cyprusithr", 100)
    assert job_id in mon.db.known_job_ids([job_id])
    assert db.get_setting("grp_cursor:cyprusithr") == "100"
    db.close()


# ------------------------------------------------------- конфиг


def test_config_group_web_ranges(monkeypatch):
    monkeypatch.setenv("GROUP_WEB_WINDOW", "3")
    with pytest.raises(ValueError):
        Config(bot_token="x")
    monkeypatch.setenv("GROUP_WEB_WINDOW", "25")
    monkeypatch.setenv("GROUP_WEB_MAX_WINDOW", "10")
    with pytest.raises(ValueError):
        Config(bot_token="x")
    monkeypatch.delenv("GROUP_WEB_MAX_WINDOW")
    monkeypatch.setenv("GROUP_WEB_BACKFILL", "-1")
    with pytest.raises(ValueError):
        Config(bot_token="x")


def test_config_group_web_defaults():
    cfg = Config(bot_token="x")
    assert cfg.group_web_window == 25
    assert cfg.group_web_max_window == 800
    assert cfg.group_web_backfill == 150
    assert cfg.group_web_pause == 0.6
