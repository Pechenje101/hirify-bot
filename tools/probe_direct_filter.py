"""probe_direct_filter.py — серверный фильтр каталога «только прямой контакт».

Вопросы (перед внедрением «просить только вакансии с бесплатным контактом»):
  1. Какие source × contacts_type живут в каталоге (3 страницы, публично)?
  2. Поддерживает ли GET /api/vacancies серверные фильтры
     contact_types / only_direct_contact / source? (как лендинги сайта)
  3. POST /contacts на карточке НЕ-telegram источника с contacts_type
     [telegram …]: access_type=free_vacancy (бесплатно) или free_attempt?

POST в конце и один: при исчерпанных попытках платный ответ — 403 без
траты; бесплатный ответ ничего не стоит. Значения контактов не печатаем.
"""
from __future__ import annotations

import asyncio
import os
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SITE = "https://hirify.me"
API = "https://api.hirify.me"


def section(t: str) -> None:
    print(f"\n===== {t} =====", flush=True)


def _src(it: dict) -> str:
    return str(it.get("source") or "?").lower()


def _ctypes(it: dict) -> str:
    ct = it.get("contacts_type") or it.get("contacts_types") or []
    if isinstance(ct, list):
        return ",".join(str(x).lower() for x in ct) or "-"
    return str(ct).lower() or "-"


async def fetch_page(c: httpx.AsyncClient, params: dict) -> tuple[int, list, int]:
    r = await c.get(f"{API}/api/vacancies", params=params)
    items, last = [], 0
    if r.status_code == 200:
        d = r.json() or {}
        items = [x for x in (d.get("data") or []) if isinstance(x, dict)]
        last = int(d.get("last_page") or 1)
    return r.status_code, items, last


async def main() -> int:
    async with httpx.AsyncClient(
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Origin": SITE,
            "Referer": SITE + "/",
        },
        follow_redirects=True, timeout=40.0,
    ) as c:

        section("1. РАСПРЕДЕЛЕНИЕ source × contacts_type (страницы 1-3)")
        dist: Counter = Counter()
        for page in (1, 2, 3):
            st, items, _ = await fetch_page(c, {"page": page})
            if st != 200:
                print(f"  page {page}: HTTP {st}")
                continue
            for it in items:
                dist[( _src(it), _ctypes(it) )] += 1
        for (s, ct), n in sorted(dist.items(), key=lambda kv: -kv[1]):
            print(f"  source={s:<10} contacts_type={ct:<20} {n}")

        section("2. СЕРВЕРНЫЕ ФИЛЬТРЫ КАТАЛОГА")
        for label, extra in (
            ("contact_types=telegram", {"contact_types": "telegram"}),
            ("only_direct_contact=1", {"only_direct_contact": "1"}),
            ("source=telegram", {"source": "telegram"}),
            ("contact_types=telegram+search=crypto",
             {"contact_types": "telegram", "search": "crypto"}),
        ):
            st, items, _ = await fetch_page(c, {"page": 1, **extra})
            if st != 200:
                print(f"  {label:<38} -> HTTP {st} (фильтр не принят)")
                continue
            srcs = Counter(_src(i) for i in items)
            cts = Counter(_ctypes(i) for i in items)
            print(f"  {label:<38} -> HTTP 200, {len(items)} шт; "
                  f"source={dict(srcs)}; contacts_type={dict(cts)}")

        section("3. POST /contacts на НЕ-telegram источнике из прямой выдачи")
        # contact_types=telegram возвращает и не-telegram источники
        # (verified ~13%, изредка scout): бесплатны ли их контакты?
        cand = None
        for page in (1, 2):
            _, items, _ = await fetch_page(
                c, {"page": page, "contact_types": "telegram"})
            for it in items:
                if _src(it) not in ("telegram", "", "?"):
                    cand = it
                    break
            if cand:
                break
        if not cand:
            print("  кандидата нет — прямая выдача только telegram (фильтр "
                  "по source достаточен)")
        else:
            print(f"  кандидат: source={_src(cand)} contacts_type={_ctypes(cand)} "
                  f"slug={str(cand.get('slug'))[:50]}")
            # сессия: логин по кредам (кука бота недоступна из diag-рана)
            email = os.environ.get("HIRIFY_EMAIL", "")
            password = os.environ.get("HIRIFY_PASSWORD", "")
            if email and password:
                await c.get(f"{API}/sanctum/csrf-cookie")
                xsrf = unquote(c.cookies.get("XSRF-TOKEN", ""))
                r = await c.post(f"{API}/auth/login",
                                 json={"email": email, "password": password},
                                 headers={"X-XSRF-TOKEN": xsrf} if xsrf else {})
                print(f"  login -> HTTP {r.status_code}")
                xsrf = unquote(c.cookies.get("XSRF-TOKEN", "")) or xsrf
                slug = str(cand.get("slug") or "")
                r = await c.post(f"{API}/api/vacancies/{slug}/contacts",
                                 headers={"X-XSRF-TOKEN": xsrf} if xsrf else {})
                print(f"  POST contacts -> HTTP {r.status_code}")
                if r.status_code == 200:
                    d = r.json() or {}
                    print(f"  access_type={d.get('access_type')!r} "
                          f"remaining={d.get('remaining_attempts')!r} "
                          f"типы={sorted({str(x.get('type')) for x in (d.get('contacts') or []) if isinstance(x, dict)})}")
                else:
                    print(f"  тело: {(r.text or '')[:200]!r}")
            else:
                print("  нет HIRIFY_EMAIL/PASSWORD — пропуск")

    print("\nГОТОВО.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
