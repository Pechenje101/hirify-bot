"""probe_direct_filter.py — серверный фильтр каталога «только прямой контакт».

Вопросы (перед внедрением «просить только вакансии с бесплатным контактом»):
  1. Какие source × contacts_type живут в каталоге (3 страницы, публично)?
  2. Поддерживает ли GET /api/vacancies серверные фильтры
     contact_types / only_direct_contact / source? (как лендинги сайта)

Только GET, без логинов и POST /contacts: логины с IP ранниров — главный
подозреваемый во флаге automation_detected у второго аккаунта.
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from pathlib import Path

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

    print("\nГОТОВО.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
