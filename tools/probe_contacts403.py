"""Диагностика 403 на POST /api/vacancies/{slug}/contacts.

Запускается на GitHub Actions (diag403.yml): логин по HIRIFY_EMAIL/
HIRIFY_PASSWORD, затем POST /contacts на тестовый слог ноября и на 2-3
свежих слога из каталога. Печатаем статусы, тела ошибок и access_type —
значения контактов НЕ печатаем (только количество и типы).

Цель: понять, какой из видов 403 мы получаем (No free attempts /
Premium / automation / вакансия закрыта) и работает ли свежая сессия
на свежих вакансиях.
"""
from __future__ import annotations

import asyncio
import json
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
    email = os.environ.get("HIRIFY_EMAIL", "")
    password = os.environ.get("HIRIFY_PASSWORD", "")
    cookie_raw = os.environ.get("HIRIFY_COOKIE", "")

    # 0. Кука из секрета — ровно как бот её использует (без логина)
    if cookie_raw:
        section("0. POST /contacts КУКОЙ ИЗ СЕКРЕТА (как бот)")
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
        ) as c0:
            xsrf0 = unquote(c0.cookies.get("XSRF-TOKEN", ""))
            if not xsrf0:
                r0 = await c0.get(f"{API}/sanctum/csrf-cookie")
                xsrf0 = unquote(c0.cookies.get("XSRF-TOKEN", ""))
                print(f"  XSRF довзят: HTTP {r0.status_code}")
            await probe_slug(c0, xsrf0, TEST_SLUG, "секрет-кука")

    if not email or not password:
        if not cookie_raw:
            raise SystemExit("нет ни HIRIFY_EMAIL/HIRIFY_PASSWORD, ни HIRIFY_COOKIE")
        print("\nГОТОВО (без логина — только кука из секрета).")
        return 0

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
        follow_redirects=True, timeout=40.0,
    ) as c:

        section("1. ЛОГИН")
        r = await c.get(f"{API}/sanctum/csrf-cookie")
        xsrf = unquote(c.cookies.get("XSRF-TOKEN", ""))
        r = await c.post(f"{API}/auth/login",
                         json={"email": email, "password": password},
                         headers={"X-XSRF-TOKEN": xsrf} if xsrf else {})
        print(f"  login -> HTTP {r.status_code}; cookie-ключи: {sorted(c.cookies.keys())}")
        if r.status_code != 200:
            print(f"  тело: {(r.text or '')[:300]!r}")
            return 1
        xsrf = unquote(c.cookies.get("XSRF-TOKEN", "")) or xsrf

        section("2. СОСТОЯНИЕ АККАНТА (/api/user)")
        r = await c.get(f"{API}/api/user")
        print(f"  GET /api/user -> HTTP {r.status_code}")
        if r.status_code == 200:
            try:
                u = r.json() or {}
                safe = {k: u.get(k) for k in
                        ("id", "name", "email_verified_at", "created_at",
                         "subscription", "plan", "is_premium", "roles") if k in u}
                print(f"  {json.dumps(safe, ensure_ascii=False)[:500]}")
            except ValueError:
                print("  тело не JSON:", (r.text or "")[:200])
        else:
            print(f"  тело: {(r.text or '')[:200]!r}")

        section("3. КАТАЛОГ (страница 1, публично)")
        r = await c.get(f"{API}/api/vacancies", params={"page": 1})
        print(f"  GET /api/vacancies -> HTTP {r.status_code}")
        items = (r.json() or {}).get("data") if r.status_code == 200 else None
        slugs: list[tuple[str, str]] = []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict) or not it.get("slug"):
                    continue
                src = str(it.get("source") or it.get("origin") or "?")
                slugs.append((str(it["slug"]), src))
            print(f"  вакансий на странице: {len(slugs)}")
            for s, src in slugs[:8]:
                print(f"    {src:<10} {s[:60]}")
        else:
            print(f"  тело: {(r.text or '')[:200]!r}")

        section("4. POST /contacts — тестовый слог ноября")
        await probe_slug(c, xsrf, TEST_SLUG, "ноябрь")

        if slugs:
            section("5. POST /contacts — свежие слоги (telegram и другой)")
            tg = next((s for s, src in slugs if src == "telegram"), None)
            other = next((s for s, src in slugs if src != "telegram"), None)
            if tg and tg != TEST_SLUG:
                await probe_slug(c, xsrf, tg, "telegram")
            if other and other != tg:
                await probe_slug(c, xsrf, other, "не-tg")

    print("\nГОТОВО.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
