"""Отчёты конвейера канала: вечерний дайджест и недельная аналитика.

maybe_scheduled вызывается из цикла монитора каждый проход: дешёвая проверка
маркеров в БД, отправка — одним сообщением, маркер двигается только после
успеха (раны Actions самозамещаются — маркеры обязаны жить в БД).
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
from app.reports import (  # noqa: E402
    channel_post_link, maybe_scheduled, render_channel_digest,
    render_week_report, resolve_digest,
)

ADMIN = 1
CHANNEL = -1001234


class FakeSender:
    def __init__(self):
        self.texts: list = []

        class _Bot:
            async def get_chat(self, chat_id):
                if chat_id == CHANNEL:
                    return SimpleNamespace(username="my_vac_chan")
                return SimpleNamespace(username=None)

        self.bot = _Bot()

    async def send_text(self, chat_id, html, markup=None):
        if getattr(self, "fail", False):
            raise RuntimeError("fl00d")
        self.texts.append((chat_id, html, markup))

    async def send_vacancy(self, chat_id, v, **kw):
        return "classic"


def make_cfg(chan_hour=21, week_hour=20) -> Config:
    cfg = Config(bot_token="x")
    cfg.tg_channels = ""
    cfg.admin_chat_id = ADMIN
    cfg.chan_digest_hour = chan_hour
    cfg.week_report_hour = week_hour
    return cfg


def msk(hour=21, weekday=6):
    """Фиксированное «сразу» по МСК (8.11.2026 — воскресенье)."""
    return datetime(2026, 11, 8, hour, 5, tzinfo=timezone(timedelta(hours=3)))


def seed_posted(db, n=2):
    """n опубликованных постов за СУТКИ 8.11.2026 (фикс. день дайджеста из msk()).
    posted_at бэктэчится в тот же календарный день МСК — дайджест собирает
    состав по полным суткам, «сейчас»-таймстампы мимо окна (правка 02.12)."""
    for i in range(1, n + 1):
        db.add_job(1000 + i, f"s{i}", f"https://t.me/x/{i}",
                   title=f"Senior Engineer {i}" if i % 2 else "QA Lead",
                   company=f"ChainX {i}", salary="$4–6k")
        db.save_moderation(1000 + i, "{}")
        db.mark_posted(1000 + i, 50 + i)
    for i in range(1, n + 1):
        db.conn.execute(
            "UPDATE jobs SET posted_at=? WHERE job_id=?",
            (f"2026-11-08T10:00:{i % 60:02d}+00:00", 1000 + i))
    db.conn.commit()
    return db


# ---------------------------------------------------------------- рендеры

def test_render_channel_digest_links_and_escaping():
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 2)
    rows = db.posted_since("2000-01-01", 10)
    html = render_channel_digest(rows, "https://t.me/my_vac_chan", msk())
    assert "Вакансии дня" in html
    assert 'href="https://t.me/my_vac_chan/51"' in html  # пост 1 → msg 51
    assert "ChainX 1" in html and "$4–6k" in html
    assert html.count("<a href=") == 2
    # пустой день — честная заглушка
    empty = render_channel_digest([], "https://t.me/x", msk())
    assert "не было" in empty
    db.close()


def test_render_channel_digest_no_total_tail():
    """Хвост «Всего за день: N» убран по просьбе владельца 27.11: сводного
    счётчика нет. Правка 02.12: сверх 20 позиций — честный хвост «…и ещё N»,
    а не молчаливая обрезка самых свежих постов дня."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 25)
    rows = db.posted_since("2000-01-01", 100)   # все 25 постов дня
    html = render_channel_digest(rows, "https://t.me/x", msk())   # total не задан
    assert "Всего за день" not in html          # сводного счётчика нет
    assert html.count("<a href=") == 20         # листинг — 20, не 25
    assert "…и ещё 5 — все посты в канале" in html   # хвост честный, не молчаливый
    db.close()


def test_channel_post_link_internal_format():
    # приватный канал: t.me/c/<внутренний id>/<msg>
    assert channel_post_link("https://t.me/c/1234", 7) == "https://t.me/c/1234/7"


def test_render_week_report_counts():
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 3)
    db.mark_channel_post_gone(1002, "closed")  # один пост закрыт — считаем вышедшим
    db.add_job(2000, "s", "https://t.me/x/2000", title="В очереди")
    db.save_moderation(2000, "{}")  # висит в очереди
    html = render_week_report(db, msk())
    assert "Постов в канале: <b>3</b>" in html    # posted+closed за окно
    assert "откликов" not in html                 # воронки «Откликнуться» больше нет
    assert "в очереди 1" in html
    db.close()


# ---------------------------------------------------------------- расписание

def test_maybe_scheduled_sends_digest_once():
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("post_channel_id", str(CHANNEL))
    sender = FakeSender()
    cfg = make_cfg()

    import app.reports as R
    orig = R._msk_now
    R._msk_now = lambda: msk()
    try:
        asyncio.run(maybe_scheduled(cfg, db, sender))   # воскресенье 21:00
        assert len(sender.texts) == 2                   # проект дайджеста + недельный отчёт
        dg = sender.texts[0]
        assert dg[0] == ADMIN and "Вакансии дня" in dg[1]
        assert dg[1].count("t.me/my_vac_chan/") == 2    # ссылки на посты
        assert "Проект вечернего дайджеста" in dg[1]
        labels = {b.text for row in dg[2].inline_keyboard for b in row}
        assert labels == {"✅ Опубликовать в канал", "❌ Не надо"}
        wk = sender.texts[1]
        assert wk[0] == ADMIN and "Неделя канала" in wk[1]
        # ГЛАВНОЕ (решение владельца 15.11): в канал не уходит ничего без апрува
        assert all(t[0] != CHANNEL for t in sender.texts)
        # проект сохранён в БД — кнопка переживает рестарты ранов
        assert "Вакансии дня" in db.get_setting("chandigest_draft", "")
        assert db.get_setting("chandigest_draft_date", "") == "2026-11-08"
        # маркеры дня/недели проставлены — повторный вызов НЕ дублирует
        asyncio.run(maybe_scheduled(cfg, db, sender))
        assert len(sender.texts) == 2
    finally:
        R._msk_now = orig
    db.close()


def test_maybe_scheduled_guards_hour_and_switches():
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("post_channel_id", str(CHANNEL))
    sender = FakeSender()
    import app.reports as R
    orig = R._msk_now

    # 20:59 — ни проекта дайджеста (порог 21), ни отчёта (порог 20, но не воскресенье? —
    # оно и есть воскресенье; проверяем именно порог часа дайджеста)
    R._msk_now = lambda: msk(hour=20)
    try:
        asyncio.run(maybe_scheduled(make_cfg(), db, sender))
        assert len([t for t in sender.texts if "Вакансии дня" in t[1]]) == 0
        assert len([t for t in sender.texts if t[0] == ADMIN]) == 1  # отчёт ушёл
        # выключенный дайджест/отчёт (0) — вообще ничего
        sender2 = FakeSender()
        asyncio.run(maybe_scheduled(make_cfg(chan_hour=0, week_hour=0), db, sender2))
        assert sender2.texts == []
    finally:
        R._msk_now = orig
    db.close()


def test_maybe_scheduled_failure_keeps_marker():
    """Сбой отправки не двигает маркер — следующий проход попробует снова."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("post_channel_id", str(CHANNEL))
    sender = FakeSender()
    sender.fail = True
    cfg = make_cfg(week_hour=0)  # только дайджест
    import app.reports as R
    orig = R._msk_now
    R._msk_now = lambda: msk()
    try:
        asyncio.run(maybe_scheduled(cfg, db, sender))
        assert db.get_setting("chandigest_date") == ""   # маркер НЕ поставлен
        sender.fail = False
        asyncio.run(maybe_scheduled(cfg, db, sender))
        assert db.get_setting("chandigest_date") != ""    # теперь поставлен
        assert len(sender.texts) == 1
        assert sender.texts[0][0] == ADMIN                 # проект — владельцу, не в канал
    finally:
        R._msk_now = orig
    db.close()


# ------------------------------------------------ проект дайджеста (15.11)

def test_maybe_scheduled_no_posts_no_proposal():
    """Постов не было — проекта нет и маркер дня не ставится: появится пост,
    сводку предложат тем же вечером. Пустой «сводки дня» в канал не существует."""
    db = Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db")
    db.set_setting("post_channel_id", str(CHANNEL))
    sender = FakeSender()
    cfg = make_cfg(week_hour=0)
    import app.reports as R
    orig = R._msk_now
    R._msk_now = lambda: msk()
    try:
        asyncio.run(maybe_scheduled(cfg, db, sender))
        assert sender.texts == []
        assert db.get_setting("chandigest_date", "") == ""
        seed_posted(db, 1)                                # пост появился позже того же вечера…
        asyncio.run(maybe_scheduled(cfg, db, sender))
        assert len(sender.texts) == 1 and sender.texts[0][0] == ADMIN
    finally:
        R._msk_now = orig
    db.close()


def _services(db, sender=None):
    return SimpleNamespace(cfg=make_cfg(week_hour=0), db=db,
                           sender=sender or FakeSender())


def test_digest_window_is_calendar_day():
    """Состав дайджеста — ПОЛНЫЙ календарный день МСК [00:00, след. 00:00)
    (правка 27.11 + 02.12): посты прошлых дней не тащатся, посты на границах
    суток — по правилам границ (полночь включительно, следующие сутки — нет)."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 4)
    db.set_setting("post_channel_id", str(CHANNEL))
    # «окно от кнопки» — древнее: при старой логике сводка вобрала бы всё
    db.set_setting("chandigest_since", "2026-11-01T00:00:00+00:00")
    # пост 1 — позавчерашний (мимо); пост 2 — ровно полночь текущих суток
    # по МСК (граница «с», должен попасть); пост 3 — «днём» (в деле);
    # пост 4 — ровно полночь СЛЕДУЮЩИХ суток МСК (граница «без», мимо)
    db.conn.execute(
        "UPDATE jobs SET posted_at='2026-11-06T10:00:00+00:00' WHERE job_id=1001")
    db.conn.execute(
        "UPDATE jobs SET posted_at='2026-11-07T21:00:00+00:00' WHERE job_id=1002")
    db.conn.execute(
        "UPDATE jobs SET posted_at='2026-11-08T12:00:00+00:00' WHERE job_id=1003")
    db.conn.execute(
        "UPDATE jobs SET posted_at='2026-11-08T21:00:00+00:00' WHERE job_id=1004")
    db.conn.commit()
    sender = FakeSender()
    import app.reports as R
    orig = R._msk_now
    R._msk_now = lambda: msk()          # воскресенье 8.11.2026, 21:05 МСК
    try:
        asyncio.run(maybe_scheduled(make_cfg(week_hour=0), db, sender))
        assert len(sender.texts) == 1   # проект дайджеста — владельцу
        draft = db.get_setting("chandigest_draft", "")
        assert "ChainX 1" not in draft  # пост до начала суток МСК — мимо
        assert "ChainX 2" in draft      # 00:00 МСК текущего дня — граница, в деле
        assert "ChainX 3" in draft      # пост днём — в деле
        assert "ChainX 4" not in draft  # 00:00 МСК следующих суток — мимо
    finally:
        R._msk_now = orig
    db.close()


def test_digest_full_day_no_silent_loss_and_honest_tail():
    """Причина правки 02.12: 01.12 дайджест «потерял» посты дня. Теперь:
    (а) выборка — БЕЗ лимита, все посты дня в листинге до 20 — при 12 постах
    дайджест содержит все 12, а не «старейшие 10» (как было с SQL LIMIT);
    (б) сверх 20 — честный хвост «…и ещё N», а не молчаливая обрезка."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 12)
    db.set_setting("post_channel_id", str(CHANNEL))
    sender = FakeSender()
    import app.reports as R
    orig = R._msk_now
    R._msk_now = lambda: msk()
    try:
        asyncio.run(maybe_scheduled(make_cfg(week_hour=0), db, sender))
        assert len(sender.texts) == 1
        dg = sender.texts[0]
        assert dg[1].count("t.me/my_vac_chan/") == 12   # ВСЕ 12 постов дня
        assert "…и ещё" not in dg[1]                    # до 20 — без хвоста
        # хвост: досеем до 25 и потребуем пересборку того же дня
        # (seed с n=25 доводит счётчик до 25: первые 12 уже были — INSERT OR IGNORE)
        seed_posted(db, 25)   # итого 25 постов тем же днём
        db.set_setting("chandigest_date", "")          # разрешить новый проект
        db.set_setting("chandigest_draft", "")
        db.set_setting("chandigest_draft_date", "")
        sender2 = FakeSender()
        asyncio.run(maybe_scheduled(make_cfg(week_hour=0), db, sender2))
        dg2 = sender2.texts[0]
        assert dg2[1].count("t.me/my_vac_chan/") == 20  # листинг — 20
        assert "…и ещё 5 — все посты в канале" in dg2[1]  # хвост честный
    finally:
        R._msk_now = orig
    db.close()


def test_digest_press_rebuild_includes_late_posts():
    """Правка 02.12: «Опубликовать» собирает состав ЗАНОВО из БД — посты,
    опубликованные в канал ПОСЛЕ ухода проекта тем же вечером, тоже входят
    (превью в 20:00 их ещё не видело). День тот же: посты следующих суток — нет."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 2)
    db.set_setting("post_channel_id", str(CHANNEL))
    sender = FakeSender()
    import app.reports as R
    orig = R._msk_now
    R._msk_now = lambda: msk()
    try:
        asyncio.run(maybe_scheduled(make_cfg(week_hour=0), db, sender))
        assert sender.texts[0][1].count("t.me/my_vac_chan/") == 2  # превью: 2
        # вечером опубликовали ещё 2 — одну из них уже СЛЕДУЮЩИМИ сутками
        seed_posted(db, 4)                                         # +2 (итого 4)
        db.conn.execute(
            "UPDATE jobs SET posted_at='2026-11-08T21:00:00+00:00' WHERE job_id=1004")
        db.conn.commit()
        assert asyncio.run(
            resolve_digest("ok", "2026-11-08", _services(db, sender))) == "ok"
        posted = [t for t in sender.texts if t[0] == CHANNEL]
        assert len(posted) == 1
        # свежий состав: 3 (1003 вошла, 1004 — уже следующими сутками, мимо)
        assert posted[0][1].count("t.me/my_vac_chan/") == 3
        assert "ChainX 3" in posted[0][1]
        assert "ChainX 4" not in posted[0][1]                 # пост следующих суток — мимо
        assert "Вакансии дня" in posted[0][1]
        # проект снят — повторное нажатие ни к чему не приводит
        assert asyncio.run(
            resolve_digest("ok", "2026-11-08", _services(db, sender))) == "nodraft"
    finally:
        R._msk_now = orig
    db.close()


def test_resolve_digest_approve_posts_to_channel():
    """«Опубликовать» — в канал уходит состав, собранный ЗАНОВО по нажатию
    (правка 02.12): превью могло не видеть постов, опубликованных позже 20:00
    тем же вечером. Пустой день — как в превью (сохранённый проект)."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"), 2)
    db.set_setting("post_channel_id", str(CHANNEL))
    db.set_setting("chandigest_draft", "сводка")
    db.set_setting("chandigest_draft_date", "2026-11-08")
    sender = FakeSender()
    assert asyncio.run(resolve_digest("ok", "2026-11-08", _services(db, sender))) == "ok"
    # в канал ушла ПЕРЕСОБРАННАЯ карточка (буквальное превью «сводка» устарело)
    assert len(sender.texts) == 1 and sender.texts[0][0] == CHANNEL
    assert "Вакансии дня" in sender.texts[0][1]
    assert sender.texts[0][1].count("t.me/my_vac_chan/") == 2
    assert db.get_setting("chandigest_draft", "") == ""   # проект снят
    db.close()


def test_resolve_digest_reject_and_stale():
    """Отказ: в канал не уходит, проект снят; чужая дата — панель устарела."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("post_channel_id", str(CHANNEL))
    db.set_setting("chandigest_draft", "сводка")
    db.set_setting("chandigest_draft_date", "2026-11-08")
    sender = FakeSender()
    # чужая дата — ничего не меняется
    assert asyncio.run(resolve_digest("ok", "2026-11-07", _services(db, sender))) == "stale"
    assert sender.texts == [] and db.get_setting("chandigest_draft", "") == "сводка"
    # отказ: в канал не уходит, проект снят
    assert asyncio.run(resolve_digest("no", "2026-11-08", _services(db, sender))) == "rejected"
    assert sender.texts == []
    assert db.get_setting("chandigest_draft", "") == ""
    # проекта больше нет — повторное нажатие ни к чему не приводит
    assert asyncio.run(resolve_digest("ok", "2026-11-08", _services(db, sender))) == "nodraft"
    db.close()


def test_resolve_digest_fail_keeps_panel():
    """Сбой поста — панель остаётся, нажатие можно повторить."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("post_channel_id", str(CHANNEL))
    db.set_setting("chandigest_draft", "сводка")
    db.set_setting("chandigest_draft_date", "2026-11-08")
    sender = FakeSender()
    sender.fail = True
    assert asyncio.run(resolve_digest("ok", "2026-11-08", _services(db, sender))) == "fail"
    assert db.get_setting("chandigest_draft", "") == "сводка"   # панель жива
    db.close()


def test_resolve_digest_no_channel():
    """Канал не задан — публикация невозможна, проект не сгорает."""
    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("chandigest_draft", "сводка")
    db.set_setting("chandigest_draft_date", "2026-11-08")
    sender = FakeSender()
    assert asyncio.run(resolve_digest("ok", "2026-11-08", _services(db, sender))) == "nochan"
    assert sender.texts == [] and db.get_setting("chandigest_draft", "") == "сводка"
    db.close()


def test_digest_button_guard_and_publish():
    """Кнопка dgr: гарда владельца, публикация по апруву, снятие кнопок."""
    from app.handlers import on_digest_button

    db = seed_posted(Database(Path(tempfile.mkdtemp(prefix="hirify_rep_")) / "t.db"))
    db.set_setting("post_channel_id", str(CHANNEL))
    db.set_setting("chandigest_draft", "сводка")
    db.set_setting("chandigest_draft_date", "2026-11-08")
    sender = FakeSender()
    sv = _services(db, sender)
    answered: list = []

    class _Msg:
        stripped = False

        async def edit_reply_markup(self, reply_markup=None):
            self.stripped = True

    def make_cb(uid, data):
        async def answer(*args, **kw):
            answered.append((args, kw))
        return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid),
                               message=_Msg(), answer=answer)

    # чужой пользователь — гарда, в канал ничего не уходит
    asyncio.run(on_digest_button(make_cb(999, "dgr:ok:2026-11-08"), sv))
    assert answered[-1][1].get("show_alert") and sender.texts == []
    # владелец: публикация — спокойный тост, кнопки панели сняты;
    # в канал уходит пересобранный состав (правка 02.12), не буквальное превью
    cb = make_cb(ADMIN, "dgr:ok:2026-11-08")
    asyncio.run(on_digest_button(cb, sv))
    assert len(sender.texts) == 1 and sender.texts[0][0] == CHANNEL
    assert "Вакансии дня" in sender.texts[0][1]
    assert sender.texts[0][1].count("t.me/my_vac_chan/") == 2
    assert not answered[-1][1].get("show_alert")
    assert cb.message.stripped is True
    # мусорный callback — тихо
    asyncio.run(on_digest_button(make_cb(ADMIN, "dgr:xx:1"), sv))
    db.close()
