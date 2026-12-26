"""Голосование вакансий в мини-аппе (26.12): БД job_votes, контракт
{vote:{id,voice}} через web_app_data, экспорт votes.json и его пуш в
gwvaki-jobs (шаблон jobs.json: Contents API, ретрай на 409).
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.gwvaki_bot import _parse_vote_data  # noqa: E402
from app.gwvaki_site import push_votes_json, votes_payload  # noqa: E402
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
    db.add_job(
        101,
        "slug",
        "https://hirify.me/jobs/slug",
        title=v.title,
        company="BetCorp",
        salary=v.salary,
    )
    db.save_moderation(101, vacancy_to_payload(v))
    db.mark_posted(101, 1)  # published_at + статус posted
    return db, tmp


# --------------------------------------------------------------------- БД


def test_vote_roundtrip_and_switch():
    """Один человек — один голос: смена перезаписывает, снятие пустит."""
    db, _ = _mk_db()
    assert db.get_vote(101, 10) == ""  # ещё не голосовал
    db.save_vote(101, 10, "up")
    assert db.get_vote(101, 10) == "up"
    db.save_vote(101, 10, "down")  # смена — та же строка
    assert db.get_vote(101, 10) == "down"
    db.save_vote(101, 10, "")  # снятие
    assert db.get_vote(101, 10) == ""
    try:
        db.save_vote(101, 10, "like")  # мусорный voice — ValueError
        assert False, "ValueError ожидался"
    except ValueError:
        pass


def test_vote_counts_only_window_and_sums():
    """Счётчики: суммы по вакансиям, снятые голоса не считаются, вакансии
    вне списка (окно витрины) не попадают."""
    db, _ = _mk_db()
    db.save_vote(101, 1, "up")
    db.save_vote(101, 2, "up")
    db.save_vote(101, 3, "down")
    db.save_vote(101, 4, "")  # снял — не считается
    db.save_vote(999, 5, "up")  # вне окна — не в списке
    counts = db.vote_counts([101])
    assert counts == {101: {"up": 2, "down": 1}}
    assert db.vote_counts([]) == {}  # пустое окно — пусто
    assert db.vote_counts() == {101: {"up": 2, "down": 1}, 999: {"up": 1, "down": 0}}


# ---------------------------------------------------------------- контракт


def test_parse_vote_data():
    """{vote:{id,voice}} из sendData → (job_id, voice); мусор — (None, '')."""
    assert _parse_vote_data(json.dumps({"vote": {"id": 101, "voice": "up"}})) == (
        101,
        "up",
    )
    assert _parse_vote_data(json.dumps({"vote": {"id": 101, "voice": ""}})) == (101, "")
    # настройки уведомлений — НЕ голос (это другой контракт)
    assert _parse_vote_data(json.dumps({"cats": [], "kw": "", "muted": False})) == (
        None,
        "",
    )
    assert _parse_vote_data("не json") == (None, "")
    assert _parse_vote_data(json.dumps({"vote": {"id": "abc", "voice": "up"}})) == (
        None,
        "",
    )
    assert _parse_vote_data(json.dumps({"vote": {"id": 101, "voice": "like"}})) == (
        None,
        "",
    )


# ---------------------------------------------------------------- экспорт


def test_votes_payload_shape():
    """votes.json: {'votes': [{id, up, down}]}, только вакансии окна."""
    db, _ = _mk_db()
    db.save_vote(101, 1, "up")
    db.save_vote(101, 2, "down")
    p = votes_payload(db)
    assert p["votes"] == [{"id": 101, "up": 1, "down": 1}]
    assert "generated_at" in p
    # голос за вакансию вне окна витрины в файл не попадает
    db2, _ = _mk_db()
    db2.save_vote(999, 1, "up")
    assert votes_payload(db2)["votes"] == []


def test_push_votes_disabled_without_token():
    """Без PAT/repo — пуша нет (False), исключений тоже."""
    db, _ = _mk_db()
    cfg = Config(gwvaki_jobs_token="", gwvaki_jobs_repo="")
    assert asyncio.run(push_votes_json(cfg, db)) is False


def test_push_votes_via_contents_api(monkeypatch):
    """PUT votes.json с sha из GET; 409 → перечитать sha и повторить."""
    db, _ = _mk_db()
    db.save_vote(101, 1, "up")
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
            return _Resp(409) if calls["put"] == 1 else _Resp(200, {})

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    cfg = Config(gwvaki_jobs_token="pat", gwvaki_jobs_repo="o/r")
    assert asyncio.run(push_votes_json(cfg, db)) is True
    assert calls["put"] == 2 and calls["get"] >= 2  # ретрай после 409 был


def test_push_votes_via_contents_api_body(monkeypatch):
    """Тело PUT: путь votes.json, base64 JSON с голосами окна."""
    db, _ = _mk_db()
    db.save_vote(101, 1, "up")
    db.save_vote(101, 2, "up")
    seen = {}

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
            seen["get_url"] = url
            return _Resp(200, {"sha": "abc"})

        async def put(self, url, headers=None, json=None):
            seen["put_url"] = url
            seen["body"] = json
            return _Resp(201, {})

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    cfg = Config(gwvaki_jobs_token="pat", gwvaki_jobs_repo="o/r")
    assert asyncio.run(push_votes_json(cfg, db)) is True
    assert seen["put_url"].endswith("/contents/votes.json")
    assert seen["get_url"].endswith("/contents/votes.json")
    assert seen["body"]["sha"] == "abc"
    import base64

    decoded = json.loads(base64.b64decode(seen["body"]["content"]))
    assert decoded["votes"] == [{"id": 101, "up": 2, "down": 0}]
