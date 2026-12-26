"""Витрина Gwaki Jobs: экспорт jobs.json из публикаций канала.

Ядро без сети (как test_moderation): окно 7 дней, статусы post/closed/
deleted, выбор контакта для отклика, форма post_url. Пуш в GitHub —
на выключенном конфиге и на мок-клиенте httpx.
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.gwvaki_site import (  # noqa: E402
    DAYS_WINDOW, _best_contact, build_jobs, jobs_payload, push_jobs_json,
    sources_payload,
)
from app.parsing import vacancy_to_payload  # noqa: E402
from app.textparse import parse_vacancy_text  # noqa: E402

SAMPLE = (
    "Senior Media Buyer | BetCorp, 3-5k$ remote, iGaming\n"
    "Обязанности: закуп трафика, биды.\nПисать: @betcorp_hr"
)


def _mk_db() -> tuple[Database, str]:
    tmp = tempfile.mkdtemp()
    db = Database(str(Path(tmp) / "t.db"))
    v = parse_vacancy_text(SAMPLE)
    v.job_id = 101
    db.add_job(101, "slug", "https://hirify.me/jobs/slug", title=v.title,
               company="BetCorp", salary=v.salary)
    db.save_moderation(101, vacancy_to_payload(v))
    return db, tmp


def _posted(db, job_id, msg_id, status="posted", days_ago=0):
    # posted_at ставит mark_posted — вызываем ВСЕГДА, статус правим после
    db.mark_posted(job_id, msg_id)
    if status != "posted":
        db.conn.execute("UPDATE jobs SET mod_status=? WHERE job_id=?",
                        (status, job_id))
        db.conn.commit()
    if days_ago:
        db.conn.execute(
            "UPDATE jobs SET posted_at=datetime('now', ?) WHERE job_id=?",
            (f"-{days_ago} day", job_id))
        db.conn.commit()


def test_window_and_statuses():
    db, _ = _mk_db()
    for jid in (102, 103, 104, 105):
        v2 = parse_vacancy_text(SAMPLE)
        v2.job_id = jid
        db.add_job(jid, f"s{jid}", "u")
        db.save_moderation(jid, vacancy_to_payload(v2))
    _posted(db, 101, 11)
    _posted(db, 102, 12, status="closed")
    _posted(db, 103, 13, status="deleted")          # в витрину не входит
    _posted(db, 104, 14, days_ago=DAYS_WINDOW + 2)  # за окном — не входит
    _posted(db, 105, 15, days_ago=DAYS_WINDOW - 1)  # на границе окна — входит
    cards = build_jobs(db)
    assert [c["id"] for c in cards] == [101, 102, 105]  # свежие сверху
    st = {c["id"]: c["status"] for c in cards}
    assert st[101] == "posted" and st[102] == "closed"
    assert all(c["status"] != "deleted" for c in cards)


def test_card_fields_and_contact():
    db, _ = _mk_db()
    _posted(db, 101, 33)
    (card,) = build_jobs(db)
    assert card["title"].startswith("Senior Media Buyer")
    assert card["company"] == "BetCorp"
    assert card["post_url"] == "https://t.me/gwvaki/33"
    # контакт из текста вакансии: @betcorp_hr — личный username
    assert card["contact"]["display"] == "@betcorp_hr"
    assert card["contact_url"].endswith("t.me/betcorp_hr")
    payload = jobs_payload(db)
    assert payload["count"] == 1
    assert payload["channel"] == "@gwvaki"
    assert payload["jobs"][0]["id"] == 101


def test_best_contact_priority():
    from app.parsing import TGContact
    from app.textparse import parse_vacancy_text
    v = parse_vacancy_text(SAMPLE)
    v.contacts = [
        TGContact(kind="channel", value="hr_channel", display="канал",
                  url="https://t.me/hr_channel"),
        TGContact(kind="username", value="@hr_person", display="@hr_person",
                  url="https://t.me/hr_person"),
    ]
    c = _best_contact(v)
    assert c["url"] == "https://t.me/hr_person"  # username важнее канала
    v.contacts = []
    assert _best_contact(v) is None


def test_push_disabled_without_token():
    db, _ = _mk_db()
    cfg = Config(gwvaki_jobs_token="", gwvaki_jobs_repo="x/y")
    assert asyncio.run(push_jobs_json(cfg, db)) is False


def test_sources_payload_from_cfg():
    """sources — из env рана (cfg), а не из кода: добавили канал в
    TG_CHANNELS → он в jobs.json и на витрине без правки HTML."""
    cfg = Config(
        tg_channels="cpa_people,betting_job,recrutico_hiring",
        group_sources="@cyprusithr",
        hirify_feeds="remote,global,crypto",
    )
    src = sources_payload(cfg)
    assert src["tg_channels"] == ["cpa_people", "betting_job",
                                  "recrutico_hiring"]
    assert src["chats"] == ["cyprusithr"]
    assert "Удалёнка" in " ".join(src["feeds"])  # подписи, не ключи


def test_sources_payload_empty_cfg():
    """cfg нет (локально/в тестах) → каналы/чаты пусты, а фиды откатываются
    на дефолтные пресеты (parse_feeds так устроен: пусто = remote/global/crypto)."""
    src = sources_payload(None)
    assert src["tg_channels"] == [] and src["chats"] == []
    assert "Удалёнка" in " ".join(src["feeds"])


def test_payload_carries_sources():
    db, _ = _mk_db()
    cfg = Config(tg_channels="recrutico_hiring",
                 hirify_feeds="none")
    payload = jobs_payload(db, cfg=cfg)
    assert payload["sources"]["tg_channels"] == ["recrutico_hiring"]
    assert payload["sources"]["feeds"] == []  # hirify выключен — честно пусто
    # без cfg — прежний контракт метаданных, sources просто пустые
    payload2 = jobs_payload(db)
    assert payload2["sources"]["tg_channels"] == []


def test_card_post_url_uses_post_link():
    """Публикации до переезда канала (15.12) лежат в @Gambleworkvac:
    post_url карточки обязан вести туда (jobs.post_link), а не в текущий
    @gwvaki — иначе ссылка бьёт в несуществующее сообщение."""
    db, _ = _mk_db()
    _posted(db, 101, 240)
    db.mark_posted(101, 240, post_link="https://t.me/Gambleworkvac")
    (card,) = build_jobs(db)
    assert card["post_url"] == "https://t.me/Gambleworkvac/240"
    # свежая публикация — база нового канала
    db.mark_posted(101, 7, post_link="https://t.me/gwvaki")
    assert build_jobs(db)[0]["post_url"] == "https://t.me/gwvaki/7"
    # база не записана — честный фолбэк на текущий канал
    db.mark_posted(101, 9)
    assert build_jobs(db)[0]["post_url"] == "https://t.me/gwvaki/9"


def test_push_via_contents_api(monkeypatch):
    """PUT с sha из GET; 409 (sha устарел) → перечитать и повторить."""
    db, _ = _mk_db()
    _posted(db, 101, 1)
    calls = {"get": 0, "put": 0}

    class _Resp:
        def __init__(self, code, body=None):
            self.status_code, self._body, self.text = code, body or {}, ""

        def json(self):
            return self._body

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            calls["get"] += 1
            return _Resp(200, {"sha": "abc"})

        async def put(self, url, headers=None, json=None):
            calls["put"] += 1
            # первый PUT — «sha устарел» (параллельная публикация успела
            # переписать файл); код должен перечитать sha и повторить
            return _Resp(409) if calls["put"] == 1 else _Resp(200, {})

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    cfg = Config(gwvaki_jobs_token="pat", gwvaki_jobs_repo="o/r")
    assert asyncio.run(push_jobs_json(cfg, db)) is True
    assert calls["put"] == 2 and calls["get"] >= 2  # ретрай после 409 был


def test_export_repairs_stamp_and_cleans_title():
    """Витрина показывает должность, а не отраслевой штамп («IGAMING»),
    и чистые заголовки — без эмодзи-маркеров и подводок «Ищем…» (19.12).

    Штамп приходит СТАРЫМ payload'ом (сплит до правки textparse уносил
    должность в company) — экспорт обязан вернуть её в заголовок и спрятать
    дубль из колонки company."""
    tmp = tempfile.mkdtemp()
    db = Database(str(Path(tmp) / "t.db"))
    v = parse_vacancy_text(
        "IGAMING | MIDDLE+ / SENIOR DATA ENGINEER\n"
        "Remote; компенсация по итогам интервью.\nПисать: @hr_stamp")
    v.job_id = 202
    # старый payload: штамп в title, должность — в company
    v.title, v.company = "IGAMING", "MIDDLE+ / SENIOR DATA ENGINEER"
    db.add_job(202, "slug", "https://hirify.me/jobs/slug",
               title=v.title, company=v.company, salary=v.salary)
    db.save_moderation(202, vacancy_to_payload(v))
    _posted(db, 202, 55)

    noisy = parse_vacancy_text(
        "🚀 Ищем в команду Media Buyer FB (iGaming)\n"
        "Обязанности: закуп трафика. Писать: @hr_noisy")
    noisy.job_id = 203
    db.add_job(203, "slug2", "https://hirify.me/jobs/slug2",
               title=noisy.title, company=noisy.company, salary=noisy.salary)
    db.save_moderation(203, vacancy_to_payload(noisy))
    _posted(db, 203, 56)

    cards = build_jobs(db)
    by_id = {c["id"]: c for c in cards}
    stamp = by_id[202]
    assert stamp["title"] == "MIDDLE+ / SENIOR DATA ENGINEER"
    assert stamp["company"] == ""      # дубль должности из колонки скрыт
    assert by_id[203]["title"] == "Media Buyer FB (iGaming)"
    db.close()


def test_export_repairs_composite_stamp():
    """Составной штамп «индустрия / индустрия» (26.12, живой кейс канала:
    «FINTECH / CRYPTO | SENIOR ANALYTICS ENGINEER») — как одиночный IGAMING:
    должность возвращается в заголовок, составной штамп не занимает title.

    Проверяем оба пути: свежий парсинг (свап в _split_title_company) и
    легаси-payload из БД (ремонт repair_stamp_title при экспорте)."""
    tmp = tempfile.mkdtemp()
    db = Database(str(Path(tmp) / "t.db"))
    # легаси-запись: сплит до правки оставил штамп в title, должность в company
    v = parse_vacancy_text(
        "FINTECH / CRYPTO | SENIOR ANALYTICS ENGINEER\n"
        "Переезд в ОАЭ; компенсация по итогам интервью.\nПисать: @hr_fc")
    v.job_id = 205
    v.title, v.company = "FINTECH / CRYPTO", "SENIOR ANALYTICS ENGINEER"
    db.add_job(205, "slug5", "https://hirify.me/jobs/slug5",
               title=v.title, company=v.company, salary=v.salary)
    db.save_moderation(205, vacancy_to_payload(v))
    _posted(db, 205, 60)

    # свежий парсинг того же поста — свап срабатывает уже в textparse
    fresh = parse_vacancy_text(
        "FINTECH / CRYPTO | SENIOR ANALYTICS ENGINEER\n"
        "Переезд в ОАЭ; компенсация по итогам интервью.\nПисать: @hr_fc2")
    assert fresh.title == "SENIOR ANALYTICS ENGINEER", fresh.title
    assert fresh.company == ""

    cards = build_jobs(db)
    by_id = {c["id"]: c for c in cards}
    assert by_id[205]["title"] == "SENIOR ANALYTICS ENGINEER"
    assert by_id[205]["company"] == ""
    db.close()
