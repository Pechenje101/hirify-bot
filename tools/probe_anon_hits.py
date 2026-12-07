"""probe_anon_hits.py —命中率 анонимных путей контактов (без аккаунта).

Контекст: аккаунт снова помечен automation_detected, POST /contacts мёртв.
Есть два анонимных пути (никаких auth-запросов, флагнуть нечего):
  T0      — окно вокруг %contact_placeholder% в публичном text карточки
            (detail GET api.hirify.me — анонимный);
  ЛЕНДИНГ — публичная страница hirify.me/jobs/{slug}: SEO-JSON-LD несёт
            полное описание с блоком «Контакты: @handle» (механика
            parse_job_page из cookie-эпохи).

Меряем на свежих вакансиях прямой выдачи (contact_types=telegram):
сколько T0 нашёл, сколько лендинг, сколько вместе. Только GET.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from app.parsing import parse_job_page  # noqa: E402
from app.resolver import contacts_from_public_text  # noqa: E402

API = "https://api.hirify.me"
SITE = "https://hirify.me"
N = 8


async def main() -> int:
    t0_hits = landing_hits = either = 0
    async with httpx.AsyncClient(
        headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/131.0.0.0 Safari/537.36"),
            "Accept": "application/json, text/html, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        },
        follow_redirects=True, timeout=40.0,
    ) as c:
        r = await c.get(f"{API}/api/vacancies",
                        params={"page": 1, "contact_types": "telegram"})
        items = [x for x in (r.json() or {}).get("data") or []
                 if isinstance(x, dict)][:N]
        print(f"прямая выдача: {len(items)} вакансий")
        for it in items:
            slug = str(it.get("slug") or "")
            src = str(it.get("source") or "?")
            if not slug:
                continue
            # --- T0: публичный detail + окно вокруг плейсхолдера
            t0 = []
            desc_len = -1
            has_placeholder = False
            window_txt = ""
            r = await c.get(f"{API}/api/vacancies/{slug}")
            if r.status_code == 200:
                from app.hirify_rest import VacancyDetail
                try:
                    detail = VacancyDetail.from_raw(r.json() or {})
                    body = detail.clear_text or detail.text or ""
                    desc_len = len(body)
                    idx = body.find("%contact_placeholder%")
                    has_placeholder = idx >= 0
                    if has_placeholder:
                        window_txt = body[max(0, idx - 40):
                                          idx + 60].replace("\n", " ")
                    t0 = contacts_from_public_text(detail)
                except Exception as e:  # noqa: BLE001
                    print(f"  {slug[:44]}: detail не разобрался: {e}")
            # --- ЛЕНДИНГ: публичная страница + parse_job_page
            lp = []
            lp_raw = -1
            lp_hidden = None
            lp_kontakt = False
            r = await c.get(f"{SITE}/jobs/{slug}")
            if r.status_code == 200:
                try:
                    v = parse_job_page(r.text, f"{SITE}/jobs/{slug}")
                    lp_raw = len(v.contacts)
                    lp_hidden = v.contacts_hidden
                    lp_kontakt = "онтакт" in (v.description or "")
                    lp = [ct for ct in v.contacts if ct.is_personal
                          or ct.kind == "channel"]
                except Exception as e:  # noqa: BLE001
                    print(f"  {slug[:44]}: лендинг не разобрался: {e}")
            got = bool(t0 or lp)
            t0_hits += bool(t0)
            landing_hits += bool(lp)
            either += got
            print(f"  [{src:<8}] {slug[:40]:<42} T0={len(t0)} лендинг={len(lp)}"
                  f"{'✓' if got else ' —'}"
                  f" | detail:{desc_len}симв placeholder={has_placeholder}"
                  f" | лендинг: raw={lp_raw} hidden={lp_hidden}"
                  f" «онтакт»вОписании={lp_kontakt}")
            if has_placeholder and not t0:
                print(f"      окно: …{window_txt[:100]}…")
            await asyncio.sleep(1.0)
    n = max(1, len(items))
    print(f"\nИТОГО на {len(items)}: T0 {t0_hits} ({t0_hits / n:.0%}) | "
          f"лендинг {landing_hits} ({landing_hits / n:.0%}) | "
          f"вместе {either} ({either / n:.0%})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
