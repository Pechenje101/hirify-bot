"""probe_button_cards.py — почему карточки ушли с кнопкой: source/contacts_type слогов.

GET /api/vacancies/{slug} — публичный слой, без cookie и без трат попыток.
Печатаем source, contacts_type, apply_url — ровно то, что видит политика T3.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

API = "https://api.hirify.me"
SLUGS = [
    "1556080-senior-ai-engineer-golang",
    "1551445-head-of-psp-igaming",
    "1551167-kopiraiter-igaming",
    "1557611-data-analyst-user-acquisition",
]


async def main() -> int:
    async with httpx.AsyncClient(
        headers={"Accept": "application/json"},
        timeout=40.0,
        follow_redirects=True,
    ) as c:
        r = await c.get(f"{API}/api/vacancies", params={"page": 1})
        # слоги могли переименоваться — найдём точные через поиск по каталогу
        known = {}
        if r.status_code == 200:
            for it in (r.json() or {}).get("data") or []:
                if isinstance(it, dict):
                    s = str(it.get("slug") or "")
                    if s:
                        known[s.split("-", 1)[0]] = s
        for probe in SLUGS:
            num = probe.split("-", 1)[0]
            slug = known.get(num, probe)
            r = await c.get(f"{API}/api/vacancies/{slug}")
            print(f"\n== {slug} (искомый: {probe})")
            if r.status_code != 200:
                print(f"  GET -> HTTP {r.status_code}: {(r.text or '')[:120]!r}")
                continue
            d = r.json() or {}
            safe = {
                "source": d.get("source"),
                "contacts_type": d.get("contacts_type") or d.get("contacts_types"),
                "apply_url": (d.get("apply_url") or "")[:70],
                "created_at": d.get("created_at"),
                "title": (d.get("title") or "")[:40],
            }
            print("  " + json.dumps(safe, ensure_ascii=False)[:400])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
