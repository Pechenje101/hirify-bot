"""probe_feed_combos.py — комбинации фильтров каталога для free_only.

CONTACTS_POLICY=free_only добавляет к фильтрам каждого раздела параметр
contact_types=telegram. Проверяем живые комбинации (только GET, публично,
никаких POST /contacts и трат попыток):
  remote  → contact_types=telegram&work_format=remote
  global  → contact_types=telegram&worldwide_remote=true
  crypto  → contact_types=telegram&search=crypto
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

API = "https://api.hirify.me"

COMBOS = [
    ("remote", {"contact_types": "telegram", "work_format": "remote"}),
    ("global", {"contact_types": "telegram", "worldwide_remote": "true"}),
    ("crypto", {"contact_types": "telegram", "search": "crypto"}),
]


async def main() -> int:
    async with httpx.AsyncClient(
        headers={"Accept": "application/json"}, timeout=40.0,
        follow_redirects=True,
    ) as c:
        for name, params in COMBOS:
            r = await c.get(f"{API}/api/vacancies",
                            params={"page": 1, **params})
            if r.status_code != 200:
                print(f"  {name:<8} {params} -> HTTP {r.status_code}: "
                      f"{(r.text or '')[:120]!r}")
                continue
            items = [x for x in (r.json() or {}).get("data") or []
                     if isinstance(x, dict)]
            srcs = Counter(str(i.get("source") or "?").lower() for i in items)
            print(f"  {name:<8} -> HTTP 200, {len(items)} шт, "
                  f"source={dict(srcs)}")
    print("\nГОТОВО.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
