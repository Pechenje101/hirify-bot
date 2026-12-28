"""Рендер карточек вакансий — стилистика Apple + «панельная» глубина Telegram.

Дизайн-язык: чистая типографика без «зоопарка» эмодзи, ясная иерархия
(заголовок → компания и раздел → зарплата), факты — отдельной панелью,
контакт рекрутера — выделенной цитатой-панелью. Плюс интерактивность в рамках
того, что реально рендерит Telegram: сворачиваемое описание, сворачиваемый
список доп. контактов, кнопки-действия. Важно: CSS (и тени) в сообщениях
Telegram недоступны, поэтому «объём» даём панелями — современные клиенты
рисуют blockquote с фоном и акцентной полосой, а details — сворачиваемым.

Ритм rich-карточки: заголовок (очищенный clean_title — без эмодзи и
хэштег-хвостов каналов-источников) → компания · раздел → 💵 зарплата → таблица
фактов (занятость и грейд — отдельными строками) → разделитель <hr/> → описание
(целиком в сворачиваемом блоке, без тизера-дубля над ним) → панель рекрутера →
сворачиваемые доп. контакты → кнопки-действия → мелкий футер <footer>
(«опубликовано DD.MM.YYYY» — точная дата публикации;
без упоминания источника: карточка самодостаточна, весь текст вакансии внутри).

АНТИ-ДУБЛИ (правка 28.12, заявка владельца: «нужно чтобы инфа не повторялась
несколько раз в карточке»): перед рендером normalized_card_facts добирает
факты из тела вакансии (формат/занятость/текстовая ЗП — «Компенсация по итогам
интервью») и вычищает из описания строки, состоящие только из этих фактов
(«Remote, Full-time | Компенсация…», «Work mode: Remote», «ЗП: Обсуждаемо»):
важная инфа живёт под заголовком ОДИН раз, описание — только содержательное.
Тонкая линия <hr/> и приглушённый <footer> — поддерживаются Rich HTML
(Bot API 10.1–10.3) и дают «дыхание» композиции без CSS.

Полное описание, а не заглушка: rich-сообщения позволяют до 32768 символов
html (Bot API 10.1+), поэтому описание уходит целиком в <details>; классика
ограничена 4096 символами видимого текста — там тоже всё описание, в
сворачиваемой цитате <blockquote expandable>, автобюджет подгоняет длину.

Кнопки: ровно одна — «Написать рекрутеру»: style=success (rich) / style=primary
(классика, Bot API 9.4+) — акцентная. «Копировать контакт» убрана 13.11.

Тени/слои в полном объёме показывает HTML-превью (scripts/make_preview.py).

Два формата из одних данных:
1. Rich Message (Bot API 10.1+, поле html): h3-заголовок, компактная таблица
   фактов, сворачиваемое ПОЛНОЕ описание, панель контакта, tg-кнопки, футер.
2. Классический parse_mode=HTML + InlineKeyboardMarkup — работает у всех;
   факты и контакт тоже панелями-цитатами (blockquote поддерживается).
"""
from __future__ import annotations

import html as html_mod
import re
from datetime import date

from .parsing import TGContact, Vacancy, clean_title, normalized_card_facts

E = html_mod.escape

# Лимиты Telegram на текст карточек:
#  - sendMessage (классика): 1–4096 символов ПОСЛЕ разбора entities —
#    считаем «видимую» длину (теги выкидываем, entities разэкранируем);
#  - sendRichMessage (Bot API 10.1+): html до 32768 БАЙТ UTF-8 — сюда
#    описание помещается целиком, разворачивается <details> прямо в карточке
#    (кириллица — 2 байта на символ, поэтому проверяем байтами, а не len()).
CLASSIC_TEXT_LIMIT = 4096
RICH_HTML_LIMIT = 32768
# Запас на шапку/факты/кнопки в rich-сообщении: описание больше этого —
# встречается реже одного раза на сотню вакансий, тогда подгоняем авто-циклом.
RICH_DESCRIPTION_LIMIT = 30_000

_TAG_RE = re.compile(r"<[^>]+>")


def _visible_len(html_text: str) -> int:
    """Длина текста без тегов — так её считает Telegram для sendMessage."""
    return len(html_mod.unescape(_TAG_RE.sub("", html_text or "")))

# Ведущие эмодзи из меток разделов («🏠 Удалёнка») убираем — в карточке
# стилистика Apple требует сдержанности; в /status метки остаются как есть.
_LEAD_NOISE_RE = re.compile(r"^[\W_]+", re.UNICODE)


def _clean_label(label: str) -> str:
    return _LEAD_NOISE_RE.sub("", label or "").strip()


# ---------------------------------------------------------------- мелочи

def _fmt_date(iso: str) -> str:
    """'2026-11-10T…' → '10.11.2026' (или как было, если не похоже на дату)."""
    if not iso:
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso)
    if not m:
        return iso[:10]
    y, mo, d = m.groups()
    return f"{d}.{mo}.{y}"


def _fmt_freshness(date_posted: str) -> str:
    """Футер с ДАТОЙ ПУБЛИКАЦИИ: «опубликовано 10.11.2026».

    Раньше была относительная свежесть («сегодня/вчера/4 дня назад»), но фид
    обновляется медленно — «опубликовано сегодня» ничего не сообщало и читалось
    как шум; точная дата всегда честна. Дату берём из date_posted как есть
    (сайт отдаёт UTC). Без даты/битой даты — пустая строка (футер не рисуем).
    """
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", (date_posted or "").strip())
    if not m:
        return ""
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return ""
    return f"опубликовано {d.strftime('%d.%m.%Y')}"


def _format_badge(v: Vacancy) -> str:
    """Каноничный формат работы: Global Remote / Remote / Hybrid / Onsite."""
    wf = (v.work_format or "").lower()
    if "global" in wf:
        return "Global Remote"
    if "remote" in wf or "удал" in wf or "дистанц" in wf:
        return "Remote"
    if "hybrid" in wf or "гибрид" in wf:
        return "Hybrid"
    if "onsite" in wf or "on-site" in wf or "офис" in wf:
        return "Onsite"
    return E(v.work_format) if v.work_format else ""


def _skills_line(v: Vacancy, max_skills: int = 7) -> str:
    if not v.skills:
        return ""
    return " · ".join(E(s) for s in v.skills[:max_skills])


def _teaser(text: str, maxlen: int = 220) -> str:
    """Первые 1–2 предложения описания — «крючок» до сворачиваемого блока."""
    text = (text or "").strip()
    if not text:
        return ""
    first = text.split("\n\n", 1)[0].strip()
    if len(first) <= maxlen:
        return first
    cut = first[:maxlen]
    dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if dot > maxlen // 2:
        cut = cut[: dot + 1]
    return cut.rstrip(" ,;:-") + "…"


def _contact_name(c: TGContact) -> str:
    """Как показать контакт в тексте карточки."""
    if c.kind == "user_id":
        return "рекрутер"  # имя скрыто — доступ по кнопке
    return c.display


def _contact_action(primary: TGContact) -> str:
    """Подпись главной кнопки: личный контакт или пост в канале."""
    if primary.kind == "channel":
        return "Открыть контакт (пост в канале)"
    return "Написать рекрутеру"


def _description_paragraphs(text: str, limit: int) -> str:
    """Описание до limit символов. БЕЗ экранирования и БЕЗ заглушек про «полный
    текст на сайте»: обрезка (сходится крайне редко — почти все вакансии
    укладываются) заканчивается многоточием, разворачиваемый блок выше держит
    всё, что влезло в лимит сообщения.
    """
    text = (text or "").strip()
    if not text:
        return ""
    if limit <= 0:
        return ""
    if len(text) > limit:
        cut = text[:limit]
        # режем по последнему переносу, чтобы не рвать слово
        nl = cut.rfind("\n")
        if nl > limit // 2:
            cut = cut[:nl]
        text = cut.rstrip() + " …"
    return text


def _head_parts(v: Vacancy) -> list[str]:
    """Шапка карточки: компания · раздел (без эмодзи)."""
    head: list[str] = []
    if v.company:
        head.append(f"<b>{E(v.company)}</b>")
    label = _clean_label(v.feed_label)
    if label:
        head.append(E(label))
    return head


def _facts_rows(v: Vacancy, include_employment: bool = True,
                 include_skills: bool = True) -> list[tuple[str, str]]:
    """Строки фактов «подпись → значение» (общие для rich-таблицы, классики
    и пузыря).

    Грейд — отдельной строкой (правка 27.11): это второй по важности фильтр
    после зарплаты, в одной строке с занятостью он терялся. include_skills=False
    — пузырь рисует навыки чипами отдельным блоком, а не строкой фактов.
    Дату публикации в таблицу сознательно не кладём — она живёт в футере
    карточки («опубликовано DD.MM.YYYY»), не смешиваясь с фактами о работе.
    """
    rows: list[tuple[str, str]] = []
    badge = _format_badge(v)
    if badge:
        rows.append(("Формат", badge))
    if v.location:
        rows.append(("Локация", E(v.location)))
    if include_employment:
        if v.employment_type:
            rows.append(("Занятость", E(v.employment_type)))
        if v.grade:
            rows.append(("Грейд", E(v.grade)))
    if include_skills:
        skills = _skills_line(v)
        if skills:
            rows.append(("Навыки", skills))
    return rows


def _footer_line(v: Vacancy) -> str:
    """Мелкая строка-подвал с датой публикации; без даты — пустая
    (и тогда футер не рисуем вовсе). Никаких упоминаний источника — карточка
    самодостаточна: полное описание живёт прямо в ней."""
    return _fmt_freshness(v.date_posted)


def _extra_contacts(v: Vacancy, cap: int = 5) -> list[TGContact]:
    """Личные TG-контакты помимо основного (для сворачиваемого списка)."""
    primary = v.primary_contact
    out: list[TGContact] = []
    seen: set[str] = set()
    for c in v.contacts or []:
        if not c.is_personal:
            continue
        if primary and c.kind == primary.kind and c.value.lower() == primary.value.lower():
            continue
        key = f"{c.kind}:{c.value.lower()}"
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
        if len(out) >= cap:
            break
    return out


def _recruiter_panel_rich(primary: TGContact) -> str:
    """Панель контакта рекрутера (blockquote — подложка с акцентом в клиентах).

    Кто перед нами — контакт; КАК написать — кнопка ниже, повторять её
    текст в панели не нужно (правка 28.12: инфа не дублируется)."""
    if primary.kind == "channel":
        return (
            f"<blockquote>👤 Канал рекрутера: <b>{E(_contact_name(primary))}</b></blockquote>"
        )
    if primary.kind == "user_id":
        return "<blockquote>👤 <b>Прямой контакт рекрутера</b></blockquote>"
    return (
        f"<blockquote>👤 Рекрутер: <b>{E(_contact_name(primary))}</b></blockquote>"
    )


# ---------------------------------------------------------------- rich html

def render_rich_html(v: Vacancy, limit: int | None = None) -> str:
    """HTML для InputRichMessage.html (Bot API 10.1+).

    Слои карточки (сверху вниз): заголовок → компания · раздел → зарплата →
    таблица-панель фактов → <hr/> → описание (целиком в сворачиваемом <details>,
    без тизера-дубля) → панель рекрутера → сворачиваемые доп. контакты →
    кнопки-действия → <footer> со свежестью. Сначала normalized_card_facts:
    факты добираются из описания, а строки-дубли фактов из него вычищаются
    (инфа не повторяется в карточке несколько раз).

    limit=None (по умолчанию) — автобюджет: описание целиком (до ~30 000
    символов), при выходе за лимит Bot API 32768 символов html — ужимаем
    описание и пересобираем. Явный limit — жёсткий потолок описания
    (для тестов и превью).
    """
    v = normalized_card_facts(v)
    desc_limit = RICH_DESCRIPTION_LIMIT if limit is None else max(0, limit)
    html = _rich_impl(v, desc_limit)
    if limit is None:
        # автоподгонка: описание — единственная переменная часть карточки,
        # пропорциональное ужимание сходится за 1–2 пересборки. Лимит считаем
        # в БАЙТАХ UTF-8 — так его проверяет сервер Telegram.
        size = len(html.encode("utf-8"))
        while size > RICH_HTML_LIMIT and desc_limit > 500:
            desc_limit = max(500, int(desc_limit * RICH_HTML_LIMIT / size * 0.97))
            html = _rich_impl(v, desc_limit)
            size = len(html.encode("utf-8"))
    return html


def _rich_impl(v: Vacancy, desc_limit: int) -> str:
    parts: list[str] = []

    # --- заголовок и контекст (заголовок — очищенный: без эмодзи/хэштегов источника) ---
    parts.append(f"<h3>{E(clean_title(v.title) or 'Вакансия')}</h3>")
    head = _head_parts(v)
    if head:
        parts.append("<p>" + " · ".join(head) + "</p>")

    # --- зарплата: отдельная жирная строка с маркером 💵 (якорь для глаза;
    #     один эмодзи — не зоопарк) ---
    if v.salary:
        parts.append(f"<p>💵 <b>{E(v.salary)}</b></p>")

    # --- таблица фактов: приглушённые подписи слева, значения справа ---
    rows = _facts_rows(v)
    if rows:
        tr = "".join(f"<tr><td>{lbl}</td><td>{val}</td></tr>" for lbl, val in rows)
        parts.append(f"<table compact>{tr}</table>")
        parts.append("<hr/>")  # тонкий разделитель: факты закончились, дальше — о работе

    # --- описание: ЦЕЛИКОМ в сворачиваемом блоке, без тизера-дубля над ним
    #     (свёрнутый <details> уже показывает начало текста; короткое описание
    #     раскрывать нечего — идёт простым абзацем) ---
    full = _description_paragraphs(v.description, desc_limit)
    if full:
        body = E(full).replace(chr(10), "<br/>")
        if len(full) > 220 or "\n\n" in full:
            parts.append(f"<details><summary>Показать полное описание</summary>{body}</details>")
        else:
            parts.append(f"<p>{body}</p>")

    # --- панель контакта рекрутера ---
    primary = v.primary_contact
    if primary:
        parts.append(_recruiter_panel_rich(primary))

    # --- дополнительные контакты (если нашлись) — сворачиваемая панель ---
    extra = _extra_contacts(v)
    if extra:
        lines = "<br/>".join(
            f'<a href="{E(c.url, quote=True)}">{E(c.display)}</a>' for c in extra
        )
        parts.append(
            f"<details><summary>Ещё Telegram-контакты: {len(extra)}</summary>{lines}</details>"
        )

    # --- кнопки: ровно одно действие — написать (решение владельца 13.11:
    #     «Копировать контакт» убрана, остаётся только главная кнопка) ---
    btns: list[str] = []
    if primary:
        btns.append(
            f'<tg-button type="url" style="success" url="{E(primary.url, quote=True)}">{_contact_action(primary)}</tg-button>'
        )
    if btns:
        parts.append('<tg-button-row align="left">' + "".join(btns) + "</tg-button-row>")

    # --- подвал: относительная свежесть (без даты — без подвала) ---
    footer = _footer_line(v)
    if footer:
        parts.append(f"<footer>{E(footer)}</footer>")

    return "\n".join(parts)


# ---------------------------------------------------------------- классика

def render_classic_html(v: Vacancy, limit: int | None = None) -> str:
    """HTML для sendMessage(parse_mode='HTML') — фолбэк для всех клиентов.

    Тоже «панельно»: факты и контакт — в blockquote (современные клиенты
    рисуют цитату с фоном и акцентной полосой), описание — сворачиваемой
    цитатой <blockquote expandable>, ПОЛНОЕ, сколько влезло в сообщение.

    Сначала normalized_card_facts: факты добираются из описания (формат/
    занятость/текстовая ЗП), строки-дубли фактов вычищаются — инфа не
    повторяется в карточке несколько раз (правка 28.12).

    limit=None (по умолчанию) — автобюджет под лимит sendMessage: 4096
    символов видимого текста (теги не считаются, экранированные entities —
    считаются). Явный limit — жёсткий потолок описания (тесты/превью).
    """
    v = normalized_card_facts(v)
    desc_limit = CLASSIC_TEXT_LIMIT if limit is None else max(0, limit)
    text = _classic_impl(v, desc_limit)
    if limit is None:
        # описание — единственная переменная часть: пропорционально ужимаем,
        # пока карточка не впишется в 4096 видимых символов (1–2 пересборки)
        while _visible_len(text) > CLASSIC_TEXT_LIMIT and desc_limit > 200:
            visible = _visible_len(text)
            desc_limit = max(200, int(desc_limit * (CLASSIC_TEXT_LIMIT / visible) * 0.97))
            text = _classic_impl(v, desc_limit)
    return text


def _classic_impl(v: Vacancy, desc_limit: int) -> str:
    lines: list[str] = []

    # шапка (заголовок — очищенный: без эмодзи/хэштегов источника)
    lines.append(f"<b>{E(clean_title(v.title) or 'Вакансия')}</b>")
    head = _head_parts(v)
    if head:
        lines.append(" · ".join(head))
    if v.salary:
        lines.append(f"💵 <b>{E(v.salary)}</b>")

    # факты — панелью-цитатой
    rows = _facts_rows(v)
    if rows:
        lines.append(
            "<blockquote>" + "\n".join(f"{lbl} — {val}" for lbl, val in rows) + "</blockquote>"
        )

    # описание: ЦЕЛИКОМ в разворачиваемой цитате — без тизера-дубля над ней
    # (свёрнутая цитата уже показывает начало текста; короткое описание
    # раскрывать нечего — идёт простым текстом)
    full = _description_paragraphs(v.description, desc_limit)
    if full:
        esc = E(full)
        if len(full) > 220 or "\n\n" in full:
            lines.append("<blockquote expandable>" + esc + "</blockquote>")
        else:
            lines.append(esc)

    # контакт — тоже панелью: КТО перед нами; действие не дублируем —
    # кнопка ниже уже пишет рекрутеру (правка 28.12: без повтора инфы)
    primary = v.primary_contact
    if primary:
        if primary.kind == "channel":
            lines.append(
                f"👤 Канал рекрутера — <b>{E(primary.display)}</b> · "
                f'<a href="{E(primary.url, quote=True)}">открыть пост с контактами</a>'
            )
        elif primary.kind == "username":
            panel = f"👤 Рекрутер — <b>{E(primary.display)}</b>"
            more = _extra_contacts(v)
            if more:
                panel += "\nЕщё: " + " · ".join(
                    f'<a href="{E(c.url, quote=True)}">{E(c.display)}</a>' for c in more
                )
            lines.append("<blockquote>" + panel + "</blockquote>")
        else:
            lines.append(
                "<blockquote>👤 <b>Прямой контакт рекрутера</b> — кнопка ниже откроет чат</blockquote>"
            )

    footer = _footer_line(v)
    if footer:
        lines.append(f"<i>{E(footer)}</i>")
    return "\n\n".join(lines)


# ---------------------------------------------------------------- клавиатура

def inline_keyboard(v: Vacancy):
    """InlineKeyboardMarkup для классического сообщения: одна главная кнопка."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    buttons: list[list] = []
    primary = v.primary_contact
    if primary:
        # одна главная кнопка-действие: «Копировать контакт» убрана
        # (решение владельца 13.11)
        buttons.append([
            InlineKeyboardButton(
                text="✉️ Открыть контакт (пост в канале)" if primary.kind == "channel"
                else "✉️ Написать рекрутеру",
                url=primary.url,
                style="primary",  # Bot API 9.4+: акцентная синяя кнопка
            )
        ])
    elif getattr(v, "contacts_by_button", False):
        # КНОПОЧНЫЙ режим: контакт анонимно не виден — человек получит его
        # одним нажатием (1 auth-запрос от живого интереса, не пачкой).
        # rest-эпоха: reveal реален (ключ есть, режим контактов != off) —
        # кнопка-callback; в деградированном режиме (ключа нет) reveal
        # невозможен — честная кнопка-ССЫЛКА на публичную страницу вакансии.
        if getattr(v, "reveal_available", False):
            buttons.append([
                InlineKeyboardButton(text="👤 Показать контакты", callback_data=f"cnt:{v.job_id}")
            ])
        elif getattr(v, "url", ""):
            buttons.append([
                InlineKeyboardButton(text="🔎 Открыть на hirify", url=v.url)
            ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------------------------------------------------------------- демо

def demo_vacancy() -> Vacancy:
    """Синтетическая вакансия для /test и мгновенного превью при смене вида
    в /settings. Описание намеренно длинное — сразу видно, как разворачивается
    полный текст прямо в карточке; упоминаний источника вакансий нет вовсе."""
    v = Vacancy(
        job_id=999999,
        slug="demo-senior-solidity-engineer",
        url="https://hirify.me/jobs/999999-demo-senior-solidity-engineer",
        title="Senior Solidity Engineer (Demo)",
        company="ChainDemo Labs",
        salary="4 500 – 6 500 USD/мес",
        work_format="Global Remote",
        employment_type="Full-time",
        grade="Senior",
        location="из любой точки мира",
        skills=["solidity", "evm", "hardhat", "web3.js", "react", "postgres"],
        description=(
            "Это демо-карточка: так выглядит вакансия из раздела «Глобальная\n"
            "удалёнка» с прямым Telegram-контактом рекрутера — чистая типографика,\n"
            "панель фактов и сворачиваемое полное описание.\n\n"
            "Что внутри карточки:\n"
            "1. Заголовок, компания · раздел и зарплата — сразу видны сверху\n"
            "2. Панель фактов: формат работы, локация, занятость, навыки\n"
            "3. Это описание — свёрнуто, разворачивается одним касанием:\n"
            "   весь текст вакансии прямо в карточке, целиком\n"
            "4. Панель рекрутера с кнопкой «Написать» — чат откроется сразу\n\n"
            "Навыки и обязанности: EVM-сети, смарт-контракты, DeFi-протоколы,\n"
            "аудит и оптимизация газа. Полностью remote — работаем из любой точки\n"
            "мира, зарплата в USDT, собеседование в один раунд.\n\n"
            "Это демо-карточка — данные не настоящие."
        ),
        date_posted="2026-11-11",
        source_type="telegram",
        feed_key="global",
        feed_label="🌍 Глобальная удалёнка",
        contacts=[
            TGContact("username", "demo_recruiter", "@demo_recruiter",
                      "https://t.me/demo_recruiter", "contacts"),
            TGContact("username", "chaindemo_hr", "@chaindemo_hr",
                      "https://t.me/chaindemo_hr", "body"),
        ],
    )
    return v
