"""Превью анти-дублей карточек канала: «до» (старая логика) vs «после» (28.12).

Рендерит КЛАССИКУ (вид постов канала @gwvaki) на:
1) кейсе владельца — CRM MANAGER со скриншота (строка-факт дублировалась трижды);
2) живых payload'ах из БД (BDM, Media Buyer, Administrator CRM).

«До» — реконструкция старого рендера (тизер + expandable + панель с «написать
в Telegram»), «после» — новый render_classic_html.
"""
from __future__ import annotations

import html as html_mod
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.cards import render_classic_html  # noqa: E402
from app.parsing import TGContact, Vacancy, vacancy_from_payload  # noqa: E402

E = html_mod.escape

_FRAME_CSS = """
body{background:#e7e8ed;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;
margin:0;padding:14px;font-size:16px;line-height:1.4;color:#000}
h1{font-size:15px;color:#555;margin:0 0 12px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
h2{font-size:13px;color:#555;margin:0 0 6px;font-weight:600}
.card{background:#fff;border-radius:14px;padding:10px 12px;margin-bottom:14px;overflow:hidden}
blockquote{margin:6px 0;padding:6px 10px;border-left:3px solid #f80;background:#f5f5f7;
border-radius:4px 10px 10px 4px;white-space:pre-line}
blockquote.expandable{position:relative}
blockquote.expandable::after{content:'⌄';position:absolute;right:8px;bottom:2px;
color:#8e8e93;font-size:14px}
b{font-weight:700}
.kb{background:#3390ec;color:#fff;border-radius:10px;padding:9px 12px;text-align:center;
font-weight:600;margin-top:10px;font-size:.95em}
.pill{display:inline-block;background:#f0e6dd;border-radius:6px;padding:1px 6px;
font-size:11px;color:#7a5c3e;margin-left:8px;vertical-align:middle}
"""


def _old_classic(v: Vacancy) -> str:
    """Реконструкция СТАРОГО рендера (до 28.12): тизер над expandable,
    панель рекрутера с «написать в Telegram»."""
    lines: list[str] = []
    lines.append(f"<b>{E(v.title)}</b>")
    if v.salary:
        lines.append(f"💵 <b>{E(v.salary)}</b>")
    facts = []
    if v.work_format:
        facts.append(f"Формат — {E(v.work_format)}")
    if v.employment_type:
        facts.append(f"Занятость — {E(v.employment_type)}")
    if facts:
        lines.append("<blockquote>" + "\n".join(facts) + "</blockquote>")
    full = (v.description or "").strip()
    if full:
        teaser = full.split("\n\n", 1)[0].strip()
        if teaser != full and len(full) > len(teaser) + 80:
            lines.append(E(teaser))
            lines.append('<blockquote class="expandable">' + E(full) + "</blockquote>")
        else:
            lines.append(E(full))
    if v.contacts:
        c = v.contacts[0]
        lines.append(f"<blockquote>👤 Рекрутер — <b>{E(c.display)}</b> · "
                     "написать в Telegram</blockquote>")
    return "\n\n".join(lines)


def _wrap(title: str, body_html: str) -> str:
    return f'<h2>{title}</h2><div class="card">{body_html}' \
           '<div class="kb">✉️ Написать рекрутеру</div></div>'


def crm_case() -> Vacancy:
    return Vacancy(
        job_id=42, slug="crm", url="", title="CRM MANAGER",
        description=(
            "Remote, Full-time | Компенсация по итогам интервью\n\n"
            "Ищем CRM-менеджера в iGaming-проект: возьмёт на себя коммуникации "
            "с игроками от регистрации до удержания.\n\n"
            "Что делать:\n"
            "• Развивать CRM-стратегию, повышать удержание и LTV\n"
            "• Запускать кампании в email, SMS, push и in-app\n"
            "• Сегментировать базу и проводить A/B-тесты\n\n"
            "Рекрутер: @HR_Anastasia_pro"
        ),
        date_posted="2026-12-28",
        contacts=[TGContact("username", "HR_Anastasia_pro", "@HR_Anastasia_pro",
                            "https://t.me/HR_Anastasia_pro", "body")],
    )


def db_cases() -> list[tuple[str, Vacancy]]:
    db = sqlite3.connect("data/hirify_bot.db")
    db.row_factory = sqlite3.Row
    out = []
    for jid, name in ((-936699517200237875, "Business Development Manager"),
                      (-417104848618521909, "Media Buyer"),
                      (1675346, "Administrator CRM (REST)")):
        row = db.execute("SELECT payload FROM jobs WHERE job_id=?", (jid,)).fetchone()
        if not row or not (row["payload"] or "").strip().startswith("{"):
            continue
        v = vacancy_from_payload(row["payload"])
        if v:
            out.append((name, v))
    return out


def build_html() -> str:
    cases = [("CRM MANAGER (жалоба владельца 28.12)", crm_case())] + db_cases()
    parts = [f"<style>{_FRAME_CSS}</style>",
             "<h1>Карточки канала @gwvaki — до (слева) / после (справа)</h1>",
             '<div class="grid">']
    for name, v in cases:
        old = _old_classic(v).replace("\n", "<br/>")
        new = render_classic_html(v).replace("\n", "<br/>")
        tag = f'<span class="pill">факты: {E(v.work_format or "—")} · {E(v.employment_type or "—")} · ЗП: {E(v.salary or "—")}</span>'
        parts.append(_wrap(f"ДО{tag}", old))
        parts.append(_wrap(f"ПОСЛЕ{tag}", new))
    parts.append("</div>")
    return "".join(parts)


def main() -> int:
    out = Path("/tmp/render") if Path("/tmp/render").exists() else Path("debug")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "gwvaki_cards_before_after.html"
    path.write_text(build_html(), encoding="utf-8")
    print(path)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1100, "height": 1000},
                                    device_scale_factor=1.4)
            page.set_content(path.read_text(encoding="utf-8"))
            png = out / "gwvaki_cards_before_after.png"
            page.screenshot(path=str(png), full_page=True)
            browser.close()
        print(f"OK {png}")
    except Exception as e:  # noqa: BLE001 — скриншот не критичен
        print("screenshot skipped:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
