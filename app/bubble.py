"""Bubble-карточка вакансии: HTML-виджет для sendWidget (Bot API 10.4, Telegram 13.2+).

Здесь, в отличие от Rich Messages, наконец доступен настоящий CSS: тени,
скругления, панели — та самая «карточка как в самой новой версии Telegram».
Правила из официального гайда (core.telegram.org/bots/widgets), которые мы соблюдаем:

- палитра — только CSS-переменные клиента (--tg-theme-*), светлая/тёмная тема
  подхватывается автоматически; никакой жёстко заданной «контрастной» расцветки;
- шрифты — только системные (system-ui), размеры в em от текста чата;
- ≤16 «тяжёлых» элементов с blur-тенью — у нас их 3 (панель фактов,
  панель рекрутера, чип зарплаты), так что запас большой;
- высота виджета авто (50–600 px) и НЕ скроллится — поэтому описание даём
  тизером (2–4 строки), полный текст живёт в rich/классике, разворачиваясь
  прямо в их карточках (<details>/<blockquote expandable>);
- действия — нативные <button>: openTelegramLink('https://t.me/…') открывает
  чат с рекрутером без подтверждений, copyText копирует @юзернейм с тостом;
  для контакта вида tg://user?id= кнопок внутри нет (виджет умеет только
  https://t.me) — вместо них под виджет уходит обычная инлайн-клавиатура
  (её собирает sender.py через inline_keyboard());
- лимиты размера: 32768 байт сырого HTML и 4096 байт после zlib-9 —
  render_bubble_html проверяет оба и при переполнении ужимает описание;
- caption обязателен: это текст в уведомлениях, в поиске и то, что видят
  клиенты без поддержки виджетов.
"""
from __future__ import annotations

import html as html_mod
import zlib

from .cards import _clean_label, _contact_name, _extra_contacts, _facts_rows, _footer_line, _teaser
from .parsing import Vacancy, clean_title, normalized_card_facts

# Ограничения Bot API (с запасом)
MAX_RAW_BYTES = 32_768
MAX_COMPRESSED_BYTES = 4_096
CAPTION_MAX_CHARS = 1024

# Тизер описания в пузыре: высота виджета не скроллится, длинные тексты не влезают
BUBBLE_DESCRIPTION_LIMIT = 280

# Мини-CSS карточки. Палитра — из темы чата, глубина — настоящими тенями.
# Ритм (правка 27.11): чуть больше воздуха между секциями, скругления 11–13px
# (ближе к iOS), тени мягче и «легче», описание — line-height 1.45. Навыки —
# плоские чипы без теней (в лимит 16 «тяжёлых» элементов не считают).
_BUBBLE_CSS = (
    "<style>"
    ".jc{font-family:system-ui,sans-serif;line-height:1.38}"
    ".jc .hd{color:var(--tg-theme-hint-color);font-size:.85em;font-weight:600}"
    ".jc h3{margin:.15em 0 .35em;font-size:1.24em;letter-spacing:-.01em}"
    ".jc .sal{display:inline-block;background:var(--tg-theme-secondary-bg-color);"
    "color:var(--tg-theme-accent-text-color);font-weight:700;font-size:.95em;"
    "border-radius:11px;padding:3px 11px;margin:1px 0 9px;"
    "box-shadow:0 1px 2px rgba(0,0,0,.06),0 6px 16px rgba(0,0,0,.07)}"
    ".jc .fx{background:var(--tg-theme-secondary-bg-color);border-radius:13px;"
    "padding:3px 12px;margin:6px 0 4px;"
    "box-shadow:0 1px 2px rgba(0,0,0,.06),0 6px 16px rgba(0,0,0,.06)}"
    ".jc .r{display:flex;justify-content:space-between;gap:12px;padding:5px 0;"
    "border-bottom:1px solid var(--tg-theme-section-separator-color);font-size:.92em}"
    ".jc .r:last-child{border-bottom:none}"
    ".jc .r span{color:var(--tg-theme-hint-color)}"
    ".jc .r b{text-align:right}"
    ".jc .ch{display:flex;flex-wrap:wrap;gap:5px;margin:6px 0 2px}"
    ".jc .ch span{display:inline-block;background:var(--tg-theme-secondary-bg-color);"
    "color:var(--tg-theme-accent-text-color);font-size:.84em;font-weight:600;"
    "line-height:1.5;border-radius:999px;padding:1px 9px}"
    ".jc .ds{margin:9px 0 2px;font-size:.95em;line-height:1.45;white-space:pre-line;"
    "overflow-wrap:anywhere;color:var(--tg-theme-text-color)}"
    ".jc .pn{background:var(--tg-theme-secondary-bg-color);"
    "border-left:3px solid var(--tg-theme-link-color);border-radius:6px 13px 13px 6px;"
    "padding:8px 12px;margin:11px 0 2px;"
    "box-shadow:0 1px 2px rgba(0,0,0,.06),0 6px 16px rgba(0,0,0,.06)}"
    ".jc .pn .t{font-size:.87em;color:var(--tg-theme-hint-color)}"
    ".jc .pn .v{font-weight:700;user-select:text;-webkit-user-select:text}"
    ".jc .ex{margin-top:6px;font-size:.84em;color:var(--tg-theme-hint-color);"
    "user-select:text;-webkit-user-select:text;overflow-wrap:anywhere}"
    ".jc .bs{display:flex;gap:8px;margin:13px 0 2px}"
    ".jc .bs .cta{flex:1 1 0}"
    ".jc .ft{margin-top:10px;font-size:.78em;color:var(--tg-theme-hint-color)}"
    "</style>"
)


def _esc(text: str, quote: bool = False) -> str:
    """Экранирование для HTML-виджета (как в cards.py)."""
    return html_mod.escape(text or "", quote=quote)


def _js_arg(text: str) -> str:
    """Подстраховка для JS-строк внутри onclick: @username и t.me-URL не
    содержат кавычек по правилам Telegram, но на всякий случай выкидываем
    символы, способные разорвать строку в обработчике."""
    return (text or "").replace("\\", "").replace("'", "").replace('"', "")


def _head_line(v: Vacancy) -> str:
    head: list[str] = []
    if v.company:
        head.append(_esc(v.company))
    label = _clean_label(v.feed_label)
    if label:
        head.append(_esc(label))
    return " · ".join(head)


def _buttons_html(v: Vacancy) -> str:
    """Кнопки-действия внутри виджета. openTelegramLink понимает лишь
    https://t.me/…: подходит и юзернейм, и пост в канале (t.me/channel/123);
    а tg://user?id= — нет, такие контакты открывает инлайн-клавиатура
    под виджетом (sender.py)."""
    primary = v.primary_contact
    if not primary or primary.kind not in ("username", "channel"):
        return ""
    url = _js_arg(primary.url)
    # одна кнопка-действие: «Копировать контакт» убрана (решение владельца 13.11)
    btns = [
        f'<button class="cta" onclick="TelegramWidget.openTelegramLink(\'{url}\')">'
        f"✉️ Написать рекрутеру</button>",
    ]
    return '<div class="bs">' + "".join(btns) + "</div>"


def _recruiter_panel(v: Vacancy) -> str:
    primary = v.primary_contact
    if not primary:
        return ""
    if primary.kind == "channel":
        title, value = "Канал рекрутера", f"{_contact_name(primary)} (пост — по кнопке)"
    elif primary.kind == "user_id":
        title, value = "Прямой контакт рекрутера", "откроется кнопкой под карточкой"
    else:
        title, value = "Рекрутер", _contact_name(primary)
    extra = _extra_contacts(v)
    ex = ""
    if extra:
        # Ссылки t.me внутри виджета не открываются (только через кнопки),
        # поэтому доп. контакты — просто выделяемый текст.
        names = ", ".join(_esc(c.display) for c in extra)
        ex = f'<div class="ex">Ещё в Telegram: {names}</div>'
    return (
        '<div class="pn">'
        f'<div class="t">👤 {_esc(title)}</div>'
        f'<div class="v">{_esc(value)}</div>'
        "</div>" + ex
    )


def _widget_size(html: str) -> tuple[int, int]:
    """(сырые байты, сжатые zlib-9 байты) — как их считает сервер Telegram."""
    raw = html.encode("utf-8")
    return len(raw), len(zlib.compress(raw, 9))


def render_bubble_html(v: Vacancy, limit: int = BUBBLE_DESCRIPTION_LIMIT) -> str:
    """HTML для sendWidget(html=…): пузырь с настоящими тенями и панелями.

    Слои: подзаголовок (компания · раздел) → заголовок (очищенный clean_title) →
    чип зарплаты → панель фактов (занятость и грейд — отдельными строками) →
    чипы навыков → описание-тизер → панель рекрутера → кнопки-действия →
    футер «опубликовано …» (без даты — без футера). Гарантированно влезает
    в лимиты Bot API (32 КБ / 4096 байт zlib-9): при переполнении ужимаем
    описание.

    Сначала normalized_card_facts: факты добираются из описания (формат/
    занятость/текстовая ЗП), строки-дубли фактов вычищаются — тизер
    начинается с содержательного текста, а не с повтора фактов (28.12).
    """
    v = normalized_card_facts(v)
    parts: list[str] = [_BUBBLE_CSS, '<div class="jc">']

    head = _head_line(v)
    if head:
        parts.append(f'<div class="hd">{head}</div>')
    parts.append(f"<h3>{_esc(clean_title(v.title) or 'Вакансия')}</h3>")

    if v.salary:
        parts.append(f'<div class="sal">{_esc(v.salary)}</div>')

    # факты без строки «Навыки» — навыки уходят чипами отдельным блоком ниже
    rows = _facts_rows(v, include_skills=False)
    if rows:
        tr = "".join(
            f'<div class="r"><span>{lbl}</span><b>{val}</b></div>' for lbl, val in rows
        )
        parts.append(f'<div class="fx">{tr}</div>')

    # навыки — чипами (правка 27.11): каждый навык отдельной «таблеткой»,
    # сканируется мгновенно; до 5, остальные живут в полном описании
    skills = [s for s in (v.skills or []) if (s or "").strip()][:5]
    if skills:
        chips = "".join(f"<span>{_esc(s)}</span>" for s in skills)
        parts.append(f'<div class="ch">{chips}</div>')

    desc = (v.description or "").strip()
    if desc and limit > 0:
        teaser = _teaser(desc, maxlen=limit)
        if teaser:
            # упоминаний источника нет; если текст длиннее тизера — просто многоточие
            note = "" if len(desc) <= len(teaser) + 20 else " …"
            parts.append(f'<div class="ds">{_esc(teaser)}{note}</div>')

    parts.append(_recruiter_panel(v))
    parts.append(_buttons_html(v))
    footer = _footer_line(v)
    if footer:
        parts.append(f'<div class="ft">{_esc(footer)}</div>')
    parts.append("</div>")

    html = "".join(parts)
    raw, comp = _widget_size(html)
    if comp <= MAX_COMPRESSED_BYTES and raw <= MAX_RAW_BYTES:
        return html

    # Описание — единственная переменная часть: жмём его, пока не влезет
    for step_limit in (limit, 180, 120, 60, 0):
        if step_limit == limit:
            continue
        trimmed = render_bubble_html(v, limit=step_limit)
        raw, comp = _widget_size(trimmed)
        if comp <= MAX_COMPRESSED_BYTES and raw <= MAX_RAW_BYTES:
            return trimmed
    # Совсем без описания всё равно не влезает (гигантский заголовок/факты):
    # хвостовой рекурсии НЕ делаем (путь к бесконечной глубине) — отдаём
    # ошибку, sender откатит карточку на rich/классику.
    raise ValueError(
        "виджет не влезает в лимиты Bot API даже без описания: "
        f"raw={raw}/{MAX_RAW_BYTES}, zlib-9={comp}/{MAX_COMPRESSED_BYTES}"
    )


def render_bubble_caption(v: Vacancy) -> str:
    """Caption виджета (0–1024 символов, обычный текст): заголовок, компания,
    зарплата. Видно в списке чатов, в уведомлениях и в клиентах без
    поддержки виджетов — поэтому всегда что-то осмысленное (и без упоминаний
    источника вакансий — карточка самодостаточна). normalized_card_facts
    добирает ЗП-фразу из описания — и в caption она попадает (28.12)."""
    v = normalized_card_facts(v)
    bits = [b.strip() for b in (clean_title(v.title), v.company, v.salary) if b and b.strip()]
    if not bits:
        bits = ["Вакансия"]
    out = " · ".join(bits)
    if len(out) > 200:
        out = out[:197].rstrip() + "…"
    return out


def assert_widget_fits(html: str) -> tuple[int, int]:
    """Проверка лимитов Bot API 10.4; возвращает (сырые, сжатые) байты.

    Используется в тестах и sender.py перед отправкой — сервер отклонит
    html ошибкой INPUT_MEDIA_WIDGET_TOO_LARGE, лучше поймать это заранее.
    """
    raw, comp = _widget_size(html)
    if comp > MAX_COMPRESSED_BYTES or raw > MAX_RAW_BYTES:
        raise ValueError(
            f"widget HTML не влезает в лимиты Bot API: raw={raw}/{MAX_RAW_BYTES}, "
            f"zlib-9={comp}/{MAX_COMPRESSED_BYTES}"
        )
    return raw, comp
