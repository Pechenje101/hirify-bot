"""Диагностика 403/200 на POST /api/vacancies/{slug}/contacts.

Работает ТОЛЬКО кукой из секрета HIRIFY_COOKIE — ровно как бот, БЕЗ
логина: повторные логины с IP ранниров GitHub Actions — главный
подозреваемый во флаге automation_detected у аккаунтов.

Цель: жива ли сессия (200 + access_type) или помечена (403
automation_detected / No free attempts). Значения контактов не печатаем.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SITE = "https://hirify.me"
API = "https://api.hirify.me"
TEST_SLUG = "1342174-telegram-outreach-manager-igaming"


def _parse_cookie(raw: str) -> dict:
    """«k1=v1; k2=v2» → dict (как делает браузер)."""
    out: dict = {}
    for part in raw.replace("\n", " ").split(";"):
        if "=" in part:
            k, _, v = part.strip().partition("=")
            if k and v:
                out[k] = v
    return out


def section(t: str) -> None:
    print(f"\n===== {t} =====", flush=True)


async def probe_slug(c: httpx.AsyncClient, xsrf: str, slug: str, tag: str) -> None:
    r = await c.post(
        f"{API}/api/vacancies/{slug}/contacts",
        headers={"X-XSRF-TOKEN": xsrf} if xsrf else {},
    )
    print(f"  [{tag}] {slug[:60]}")
    print(f"    POST contacts -> HTTP {r.status_code}")
    if r.status_code == 200:
        try:
            data = r.json() or {}
            kinds = sorted({str(x.get('type')) for x in (data.get('contacts') or [])
                            if isinstance(x, dict)})
            print(f"    access_type={data.get('access_type')!r} "
                  f"remaining_attempts={data.get('remaining_attempts')!r} "
                  f"contacts={len(data.get('contacts') or [])} типов={kinds}")
        except ValueError:
            print("    200, но тело не JSON:", (r.text or "")[:200])
    else:
        print(f"    тело: {(r.text or '')[:400]!r}")


async def main() -> int:
    cookie_raw = os.environ.get("HIRIFY_COOKIE", "")
    if not cookie_raw:
        raise SystemExit(
            "нет HIRIFY_COOKIE — пробник работает ТОЛЬКО кукой из секрета "
            "(логины с IP ранниров — главный подозреваемый во флаге "
            "automation_detected, больше НЕ логинимся)")

    # кука из секрета — ровно как бот: никаких /auth/login с IP раннера
    section("1. POST /contacts КУКОЙ ИЗ СЕКРЕТА (как бот)")
    async with httpx.AsyncClient(
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Origin": SITE,
            "Referer": SITE + "/",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        },
        cookies=_parse_cookie(cookie_raw),
        follow_redirects=True, timeout=40.0,
    ) as c:
        xsrf = unquote(c.cookies.get("XSRF-TOKEN", ""))
        if not xsrf:
            r0 = await c.get(f"{API}/sanctum/csrf-cookie")
            xsrf = unquote(c.cookies.get("XSRF-TOKEN", ""))
            print(f"  XSRF довзят: HTTP {r0.status_code}")

        section("2. КАТАЛОГ прямой выдачи (contact_types=telegram)")
        r = await c.get(f"{API}/api/vacancies",
                        params={"page": 1, "contact_types": "telegram"})
        print(f"  GET -> HTTP {r.status_code}")
        slugs: list[tuple[str, str]] = []
        if r.status_code == 200:
            for it in (r.json() or {}).get("data") or []:
                if isinstance(it, dict) and it.get("slug"):
                    src = str(it.get("source") or "?")
                    slugs.append((str(it["slug"]), src))
            print(f"  вакансий на странице: {len(slugs)}")
            for s, src in slugs[:8]:
                print(f"    {src:<10} {s[:60]}")

        section("3. POST /contacts — тестовый слог ноября")
        await probe_slug(c, xsrf, TEST_SLUG, "ноябрь")

        if slugs:
            section("4. POST /contacts — свежий telegram-слог")
            tg = next((s for s, src in slugs if src == "telegram"), None)
            if tg and tg != TEST_SLUG:
                await probe_slug(c, xsrf, tg, "telegram")

    print("\nГОТОВО.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
