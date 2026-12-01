"""HTML-превью карточек вакансий «как глазами»: bubble-виджет + rich + классика.

Рендерит НАСТОЯЩИМИ функциями app.bubble / app.cards на «грязных» данных
каналов-источников (эмодзи и хэштеги в заголовках — из живой БД), внутри
контейнера с CSS-переменными светлой темы Telegram. Rich/классика —
приблизительная имитация рендера клиента (Telegram рисует их сам, у нас
только HTML-фрагмент); bubble — реальный CSS виджета.

Запуск:
    python tools/make_preview.py <метка> [каталог]
    → <каталог>/<метка>.html и <каталог>/<метка>.png (скриншот playwright)

Зачем: сравнивать вид до/после правок без пуша в боевого бота.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.bubble import render_bubble_html  # noqa: E402
from app.cards import render_classic_html, render_rich_html  # noqa: E402
from app.parsing import TGContact, Vacancy  # noqa: E402

_FRAME_CSS = """
:root{--tg-theme-text-color:#000;--tg-theme-hint-color:#8e8e93;--tg-theme-link-color:#007aff;
--tg-theme-secondary-bg-color:#f2f2f7;--tg-theme-accent-text-color:#007aff;
--tg-theme-section-separator-color:#d1d1d6;--tg-theme-background-color:#fff}
*{box-sizing:border-box}
body{background:#e7e8ed;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;
margin:0;padding:14px;font-size:16px;line-height:1.35}
h1{font-size:15px;color:#555;margin:0 0 10px}
.row{display:grid;grid-template-columns:repeat(3,380px);gap:14px;align-items:start;margin-bottom:14px}
.lbl{font-size:12px;color:#555;margin:0 0 4px 2px}
.card{background:var(--tg-theme-background-color);border-radius:14px;padding:10px 12px;overflow:hidden}
/* --- приблизительный рендер rich-сообщения клиентом --- */
.card h3{margin:.12em 0 .3em;font-size:1.24em}
.card p{margin:.3em 0}
table[compact]{width:100%;border-collapse:collapse;font-size:.92em}
table[compact] td{padding:4px 0;border-bottom:1px solid var(--tg-theme-section-separator-color);vertical-align:top}
table[compact] td:first-child{color:var(--tg-theme-hint-color);width:36%;padding-right:8px}
table[compact] tr:last-child td{border-bottom:none}
hr{border:0;border-top:1px solid var(--tg-theme-section-separator-color);margin:7px 0}
blockquote{margin:6px 0;padding:6px 10px;border-left:3px solid var(--tg-theme-link-color);
background:var(--tg-theme-secondary-bg-color);border-radius:4px 10px 10px 4px}
details summary{color:var(--tg-theme-link-color);margin:4px 0}
footer{color:var(--tg-theme-hint-color);font-size:.78em;margin-top:8px}
.bs{display:flex;gap:8px;margin:11px 0 2px}
button.cta{flex:1 1 0;background:var(--tg-theme-link-color);color:#fff;border:0;border-radius:10px;
padding:9px 12px;font-size:.95em;font-weight:600;font-family:inherit}
"""


def _vacancy(title: str, company: str, salary: str, skills: list[str],
             employment: str = "Full-time", grade: str = "") -> Vacancy:
    return Vacancy(
        job_id=abs(hash(title)) % 10_000_000, slug="preview", url="https://t.me/preview/1",
        title=title, company=company, salary=salary, work_format="Remote",
        employment_type=employment, grade=grade, location="Удалённо · UTC±3",
        skills=skills,
        description=("Ищем человека в команду продукта: работать с аналитикой, "
                     "проводить интервью, собирать требования и катить фичи.\n\n"
                     "Что делать: roadmap, Discovery, A/B-тесты, работа с данными."),
        date_posted="2026-11-27", source_type="telegram", feed_key="remote",
        feed_label="🏠 Удалёнка",
        contacts=[TGContact("username", "hr_preview", "@hr_preview",
                            "https://t.me/hr_preview", "contacts")],
    )


def _rich_to_html(fragment: str) -> str:
    """tg-button → обычная кнопка для превью (клиент рисует свою)."""
    fragment = re.sub(r'<tg-button-row align="left">(.*?)</tg-button-row>',
                      r'<div class="bs">\1</div>', fragment)
    return re.sub(r'<tg-button [^>]*url="([^"]*)"[^>]*>(.*?)</tg-button>',
                  r'<button class="cta" data-url="\1">\2</button>', fragment)


def build_html() -> str:
    # заголовки — как в живой БД: эмодзи источника и хэштег-хвосты
    cases = [
        _vacancy("📃Senior Product Manager", "NDA", "$3 500 – 5 000",
                 ["product", "analytics", "sql", "jira", "figma"], grade="Senior"),
        _vacancy("#Вакансия #MediaBuyer #TeamLead #Marketing #Web3 #Crypto #Funnel", "", "",
                 ["media buying", "google ads", "facebook", "web3"], grade="Lead"),
        _vacancy("🔝 IT-стажёр в Procter & Gamble", "аналитика и инженерия данных", "",
                 [], employment="Internship"),
    ]
    out = [f"<style>{_FRAME_CSS}</style>",
           "<h1>Карточки вакансий — превью (bubble · rich · классика)</h1>"]
    for v in cases:
        out.append('<div class="row">')
        # классика — обычный HTML-текст: \n → <br>, иначе браузер склеит строки
        for lbl, body in (("bubble (канал)", render_bubble_html(v)),
                          ("rich (личка)", _rich_to_html(render_rich_html(v))),
                          ("классика (личка)", render_classic_html(v).replace("\n", "<br/>"))):
            out.append(f'<div><p class="lbl">{lbl}</p><div class="card">{body}</div></div>')
        out.append("</div>")
    return "".join(out)


def main() -> int:
    label = sys.argv[1] if len(sys.argv) > 1 else "preview"
    out_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("debug")
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / f"{label}.html"
    html_path.write_text(build_html(), encoding="utf-8")
    png_path = out_dir / f"{label}.png"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1220, "height": 900}, device_scale_factor=1.5)
            page.set_content(html_path.read_text(encoding="utf-8"))
            page.screenshot(path=str(png_path), full_page=True)
            browser.close()
        print(f"OK {html_path} + {png_path}")
    except Exception as e:  # noqa: BLE001 — без playwright отдаём хотя бы HTML
        print(f"OK {html_path} (скриншот не сделан: {type(e).__name__}: {e})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
