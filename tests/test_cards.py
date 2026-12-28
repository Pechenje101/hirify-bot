"""Тесты рендера карточек в стилистике Apple (Rich HTML + классика + клавиатура)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.cards import (  # noqa: E402
    _clean_label,
    _fmt_freshness,
    _format_badge,
    _fmt_date,
    _teaser,
    demo_vacancy,
    inline_keyboard,
    render_classic_html,
    render_rich_html,
)

DEMO = demo_vacancy()

# Кнопок, которые пользователь попросил убрать, быть не должно нигде
REMOVED_BUTTONS = ("Пост в канале", "Вакансия на Hirify", "Вакансия на hirify", "Копировать контакт")


def test_rich_html_structure():
    html = render_rich_html(DEMO)
    # «яблочная» чистая иерархия: заголовок без эмодзи, шапка, жирная зарплата
    assert html.startswith("<h3>")
    assert "<h3>Senior Solidity Engineer (Demo)</h3>" in html
    assert "<b>ChainDemo Labs</b>" in html
    assert "Глобальная удалёнка" in html          # раздел — текстом, без эмодзи
    assert "🌍" not in html and "💼" not in html   # декоративных эмодзи нет (👤 — функциональный)
    assert "<p>💵 <b>4 500 – 6 500 USD/мес</b></p>" in html   # зарплата — с якорем 💵
    # таблица фактов с текстовыми подписями; занятость и грейд — отдельные строки
    assert "<table compact>" in html
    assert "Формат" in html and "Global Remote" in html
    assert "Локация" in html and "Навыки" in html
    assert "<td>Занятость</td><td>Full-time</td>" in html
    assert "<td>Грейд</td><td>Senior</td>" in html
    # дата публикации — не в таблице, а в футере
    assert "Опубликовано" not in html
    assert "<hr/>" in html  # разделитель фактов и описания
    assert "<footer>опубликовано 11.11.2026</footer>" in html
    assert html.rstrip().endswith("</footer>")
    # описание сворачивается
    assert "<details><summary>" in html
    # контакт-панель (blockquote = подложка с акцентом в клиентах) и кнопки-действия
    # (28.12: панель показывает ТОЛЬКО контакт — действие не дублируем, оно в кнопке)
    assert "<blockquote>👤 Рекрутер: <b>@demo_recruiter</b></blockquote>" in html
    assert "Кнопка ниже откроет" not in html and "Написать — кнопка" not in html
    assert '<tg-button type="url" style="success" url="https://t.me/demo_recruiter">Написать рекрутеру</tg-button>' in html
    # ровно одна кнопка-действие (решение 13.11: копирование убрано)
    # удалённые кнопки действительно удалены
    for btn in REMOVED_BUTTONS:
        assert btn not in html, f"кнопка «{btn}» должна быть убрана"
    assert "tg-button" in html  # но сами кнопки-действия есть


def test_rich_extra_contacts_collapsible():
    """Если у вакансии несколько TG-контактов — лишние уходят в сворачиваемый блок."""
    html = render_rich_html(DEMO)  # в демо два контакта: @demo_recruiter + @chaindemo_hr
    assert "Ещё Telegram-контакты: 1" in html
    assert 'href="https://t.me/chaindemo_hr"' in html
    assert "@chaindemo_hr" in html
    # основной контакт — НЕ в сворачиваемом блоке, а в панели рекрутера
    assert "@demo_recruiter</b>" in html


def test_rich_single_contact_has_no_extra_block():
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=8, slug="one", url="https://hirify.me/jobs/8-one", title="One contact",
        contacts=[TGContact("username", "only_hr", "@only_hr", "https://t.me/only_hr", "contacts")],
    )
    html = render_rich_html(v)
    assert "Ещё Telegram-контакты" not in html


def test_rich_html_badges_and_dates():
    assert _format_badge(DEMO) == "Global Remote"  # без эмодзи — чистый текст
    assert _fmt_date("2026-11-11T10:00:00+00:00") == "11.11.2026"
    assert _fmt_date("") == ""


def test_freshness_is_publication_date():
    """Футер — точная дата публикации (DD.MM.YYYY), а не относительная
    «сегодня/вчера/N дней назад»: фид медленный, относительная формулировка
    ничего не сообщала."""
    assert _fmt_freshness("2026-11-11") == "опубликовано 11.11.2026"
    assert _fmt_freshness("2026-11-11T23:59:00+00:00") == "опубликовано 11.11.2026"
    assert _fmt_freshness("2026-11-10") == "опубликовано 10.11.2026"
    assert _fmt_freshness("2026-11-01") == "опубликовано 01.11.2026"
    assert _fmt_freshness("2026-10-01") == "опубликовано 01.10.2026"
    assert _fmt_freshness("2026-01-02") == "опубликовано 02.01.2026"
    assert _fmt_freshness("") == ""
    assert _fmt_freshness("мусор") == ""
    assert _fmt_freshness("2026-13-99") == ""


def test_footer_line_without_date():
    """Футер — только дата публикации; без даты — пустой, без упоминаний источника."""
    from app.cards import _footer_line
    from app.parsing import Vacancy

    v = Vacancy(job_id=1, slug="s", url="u", title="x")
    assert _footer_line(v) == ""
    v2 = demo_vacancy()
    assert _footer_line(v2).startswith("опубликовано ")


def test_rich_footer_and_hr_in_full_card():
    html = render_rich_html(DEMO)
    # ритм: таблица → hr → описание; кнопки → футер (только свежесть, без источника)
    assert "</table>\n<hr/>" in html
    footer = html.rstrip().rsplit("\n", 1)[-1]
    assert footer.startswith("<footer>опубликовано ") and footer.endswith("</footer>")


def test_minimal_card_without_date_has_no_footer_and_no_hr():
    """Без фактов hr не нужен; без даты публикации — нет и футера (не пустого).
    Упоминаний источника вакансий в карточке не остаётся вовсе."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=5, slug="m", url="https://hirify.me/jobs/5-m", title="Minimal",
        contacts=[TGContact("username", "m_hr", "@m_hr", "https://t.me/m_hr", "contacts")],
    )
    html = render_rich_html(v)
    assert "<hr/>" not in html
    assert "<footer>" not in html


def test_clean_label_strips_leading_emoji():
    assert _clean_label("🏠 Удалёнка") == "Удалёнка"
    assert _clean_label("🌍 Глобальная удалёнка") == "Глобальная удалёнка"
    assert _clean_label("🪙🌍 Crypto Remote") == "Crypto Remote"
    assert _clean_label("Все вакансии") == "Все вакансии"
    assert _clean_label("") == ""


def test_teaser():
    long = "Первое предложение. Второе предложение! " * 20
    t = _teaser(long, maxlen=120)
    assert len(t) <= 125 and t.endswith("…")
    short = "Короткий текст."
    assert _teaser(short) == short
    assert _teaser("") == ""


def test_rich_html_escapes_dangerous_text():
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=1, slug="x", url="https://hirify.me/jobs/1-x",
        title='Senior <script>alert(1)</script> Dev',
        description="Опыт с <b>HTML</b> и &符号 обязателен",
        contacts=[TGContact("username", "hr_x", "@hr_x", "https://t.me/hr_x", "contacts")],
    )
    html = render_rich_html(v)
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "&amp;符号" in html or "&#x" in html  # амперсанд экранирован


def test_rich_html_truncates_description():
    """Явный limit — жёсткий потолок: обрезка без заглушек, просто многоточие."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=2, slug="y", url="https://hirify.me/jobs/2-y",
        description=("очень длинный абзац\n\n" * 500),
        contacts=[TGContact("username", "hr_y", "@hr_y", "https://t.me/hr_y", "contacts")],
    )
    html = render_rich_html(v, limit=800)
    assert len(html) < 1800
    assert "…" in html
    assert "hirify" not in html.lower()


def test_rich_and_classic_fit_telegram_limit():
    """Автобюджет: rich — целиком в 32768 символов html, классика — в 4096
    видимых символов (после разбора entities)."""
    from app.cards import _visible_len

    html = render_rich_html(DEMO)
    assert len(html) <= 32768, f"rich-карточка слишком длинная: {len(html)}"
    classic = render_classic_html(DEMO)
    assert _visible_len(classic) <= 4096, f"классическая карточка длиннее лимита: {_visible_len(classic)}"

    # и то же для гипотетически огромного описания — автобюджет ужимает
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=12, slug="huge", url="https://hirify.me/jobs/12-huge",
        title="Huge",
        description="абзац описания\n\n" * 4000,  # ~80 000 символов
        contacts=[TGContact("username", "huge_hr", "@huge_hr", "https://t.me/huge_hr", "contacts")],
    )
    assert len(render_rich_html(v)) <= 32768
    assert _visible_len(render_classic_html(v)) <= 4096


def test_classic_html():
    html = render_classic_html(DEMO)
    assert html.startswith("<b>")
    assert "<b>Senior Solidity Engineer (Demo)</b>" in html
    # шапка и зарплата (💵 — якорь для глаза, заголовок и зарплата больше не сливаются)
    assert "💵 <b>4 500 – 6 500 USD/мес</b>" in html
    assert "Глобальная удалёнка" in html
    # факты — панелью-цитатой (blockquote с подложкой в современных клиентах),
    # дата публикации — не в фактах, а в футере
    assert "<blockquote>Формат — Global Remote\nЛокация — из любой точки мира" in html
    assert "Навыки — solidity" in html
    assert "Опубликовано" not in html
    # контакт — панелью КТО перед нами (28.12: «написать в Telegram» больше не
    # дублируем — то же действие делает единственная кнопка под карточкой);
    # доп. контакты — ссылками внутри той же панели
    assert "<blockquote>👤 Рекрутер — <b>@demo_recruiter</b>" in html
    assert "Ещё: <a href=\"https://t.me/chaindemo_hr\">@chaindemo_hr</a>" in html
    assert "написать в Telegram" not in html
    # дата в футере — точная дата публикации
    assert "11.11.2026" in html and "опубликовано" in html
    # сдержанный футер (только дата публикации) и никаких rich-тегов
    assert html.endswith("</i>") and "<i>опубликовано" in html
    for tag in ("<tg-button", "<details", "<table", "<h3", "<tg-button-row"):
        assert tag not in html, f"rich-тег {tag} попал в классическую карточку"
    assert "<blockquote expandable>" in html  # длинное описание сворачивается
    # удалённых кнопок/ссылок нет
    for btn in REMOVED_BUTTONS:
        assert btn not in html
    assert 'href="https://hirify.me/jobs' not in html  # ссылка на вакансию убрана


def test_classic_long_description_uses_expandable_quote():
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=3, slug="z", url="https://hirify.me/jobs/3-z",
        description="строка описания\n\n" * 120,
        contacts=[TGContact("username", "hr_z", "@hr_z", "https://t.me/hr_z", "contacts")],
    )
    html = render_classic_html(v, limit=2400)
    assert "<blockquote expandable>" in html


def test_full_description_lives_inside_cards():
    """Полное описание — прямо в карточке (разворачивается), а не заглушка
    «полный текст — на сайте»: хвост описания присутствует и в rich, и в
    классике; упоминаний источника вакансий нет нигде."""
    from app.parsing import TGContact, Vacancy

    tail = "ФИНАЛЬНЫЙ АБЗАЦ: условия, релокация, бонусы и контакты в конце текста."
    v = Vacancy(
        job_id=13, slug="full", url="https://hirify.me/jobs/13-full",
        title="Full Description Role",
        company="Full Corp",
        description="\n\n".join(f"Раздел {i}. Обязанности, стек и процессы команды." for i in range(40))
                    + "\n\n" + tail,
        contacts=[TGContact("username", "full_hr", "@full_hr", "https://t.me/full_hr", "contacts")],
    )
    rich = render_rich_html(v)
    classic = render_classic_html(v)
    assert tail in rich            # rich вмещает всё целиком
    assert tail in classic         # ~1 800 символов — тоже влезает в 4096
    assert "Показать полное описание" in rich
    assert "<blockquote expandable>" in classic
    assert "hirify" not in rich.lower()
    assert "hirify" not in classic.lower()
    # никаких заглушек про «полное описание на сайте»
    for stub in ("полное описание — на", "полный текст — на", "описание на сайте"):
        assert stub not in rich.lower()
        assert stub not in classic.lower()


def test_inline_keyboard():
    kb = inline_keyboard(DEMO)
    rows = kb.inline_keyboard
    assert rows, "клавиатура пуста"
    flat = [b for row in rows for b in row]
    texts = [b.text for b in flat]
    # ровно ОДНО действие — написать (копирование убрано 13.11)
    assert any("Написать рекрутеру" in t for t in texts)
    for btn in REMOVED_BUTTONS:
        assert all(btn not in t for t in texts), f"кнопка «{btn}» должна быть убрана"
    assert len(flat) == 1
    write_btn = flat[0]
    assert write_btn.url == "https://t.me/demo_recruiter"


def test_keyboard_for_userid_contact_has_no_copy():
    """tg://user?id=... нечего копировать как @username — кнопка копирования не нужна."""
    from app.parsing import TGContact

    v = demo_vacancy()
    v.contacts = [TGContact("user_id", "123456789", "tg://user?id=123456789",
                            "tg://user?id=123456789", "contacts")]
    kb = inline_keyboard(v)
    flat = [b for row in kb.inline_keyboard for b in row]
    assert [b.text for b in flat] == ["✉️ Написать рекрутеру"]
    # панель контакта для user_id — без @username, но с пометкой о прямом контакте
    html = render_rich_html(v)
    assert "👤 <b>Прямой контакт рекрутера</b>" in html
    classic = render_classic_html(v)
    assert "👤 <b>Прямой контакт рекрутера</b>" in classic


def test_no_contact_card_still_renders():
    from app.parsing import Vacancy

    v = Vacancy(job_id=4, slug="n", url="https://hirify.me/jobs/4-n", title="No contacts")
    html = render_rich_html(v)
    assert "Написать рекрутеру" not in html
    kb = inline_keyboard(v)
    assert kb.inline_keyboard == []  # без контактов кнопок нет — и это не падает


def test_format_badge_mapping():
    from app.parsing import Vacancy

    def vfmt(wf: str) -> str:
        return _format_badge(Vacancy(job_id=1, slug="s", url="u", work_format=wf))

    assert vfmt("Remote (Russia)") == "Remote"
    assert vfmt("Global Remote") == "Global Remote"
    assert vfmt("Hybrid") == "Hybrid"
    assert vfmt("Onsite") == "Onsite"
    assert vfmt("Удалённо") == "Remote"
    assert vfmt("") == ""


def test_rich_html_minimal_card_no_optional_fields():
    """Карточка-минимум (только заголовок и контакт) рендерится без пустых блоков."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=7, slug="m", url="https://hirify.me/jobs/7-m",
        title="Minimal vacancy",
        contacts=[TGContact("username", "min_hr", "@min_hr", "https://t.me/min_hr", "contacts")],
    )
    html = render_rich_html(v)
    assert "<table compact>" not in html          # фактов нет — таблицы нет
    assert "<p><b>" not in html or "Занятость" not in html
    assert "Формат" not in html
    assert "<h3>Minimal vacancy</h3>" in html
    assert "Рекрутер: <b>@min_hr</b>" in html


def test_facts_rows_shared_between_renderers():
    """Rich-таблица и классика строят факты из одного хелпера."""
    from app.cards import _facts_rows

    rows = _facts_rows(DEMO)
    labels = [lbl for lbl, _ in rows]
    assert labels[0] == "Формат"
    assert "Опубликовано" not in labels  # дата — в футере, не в фактах
    assert labels.count("Грейд") == 1 and ("Грейд", "Senior") in rows  # отдельная строка
    assert all(val for _, val in rows), "пустых строк фактов быть не должно"
    rich = render_rich_html(DEMO)
    classic = render_classic_html(DEMO)
    for lbl, val in rows:
        assert lbl in rich and lbl in classic
    # пузырь берёт те же факты, но без строки навыков — там чипы
    rows_bubble = _facts_rows(DEMO, include_skills=False)
    assert "Навыки" not in [lbl for lbl, _ in rows_bubble]


# ------------------------------------------------------- clean_title (27.11)

def test_clean_title_strips_source_noise():
    from app.parsing import clean_title

    # эмодзи-маркеры каналов-источников по краям
    assert clean_title("📃Senior Product Manager") == "Senior Product Manager"
    assert clean_title("🔝 IT-стажёр в Procter & Gamble") == "IT-стажёр в Procter & Gamble"
    assert clean_title("🔥🔥 Middle+ Backend (Go) 🚀") == "Middle+ Backend (Go)"
    # хэштег-хвосты и ведущие теги источника
    assert clean_title("Senior Dev #Web3 #Crypto") == "Senior Dev"
    assert clean_title("#Вакансия | Senior Dev #remote") == "Senior Dev"
    # заголовок целиком из тегов → первый содержательный тег
    assert clean_title("#Вакансия #MediaBuyer #TeamLead") == "MediaBuyer"
    assert clean_title("#HIRING #remote") == "HIRING"   # всё generic — первый как есть
    # что НЕ трогаем: кавычки, скобки, «+», «/», внутренние эмодзи, регистр
    assert clean_title("(Senior) C++ Dev / Team Lead") == "(Senior) C++ Dev / Team Lead"
    assert clean_title("Middle 🌍 Dev (Remote)") == "Middle 🌍 Dev (Remote)"
    assert clean_title("SEO / SERM-специалист") == "SEO / SERM-специалист"
    # markdown-обёртки и точка в конце
    assert clean_title("*Senior Dev*") == "Senior Dev"
    assert clean_title("Senior Dev.") == "Senior Dev"
    # пусто/один мусор — не хуже исходного
    assert clean_title("") == ""
    assert clean_title("   ") == ""
    assert clean_title("🔥🔥") == "🔥🔥"


def test_clean_title_channel_counter():
    """Служебный счётчик канала-источника («2696 #Вакансия #теги …») — не
    название: первый содержательный тег с раскусыванием camelCase (02.12).
    Так помечены посты сетки crypto-каналов; раньше clean_title оставлял
    от такой строки голое число, и карточка уходила с «2696» в шапке."""
    from app.parsing import clean_title

    assert clean_title(
        "2696 #Вакансия #headOfSupport #CustomerSupport #Fintech #Fulltime #Remote #Удаленно"
    ) == "Head of Support"
    assert clean_title(
        "2688 #Вакансия #HeadOfBusinessDevelopment #BizDev #Fintech"
    ) == "Head of Business Development"
    assert clean_title("2687 #Вакансия #CFO #Treasury") == "CFO"
    assert clean_title("2694 #Вакансия #BizDev #BDM") == "Biz Dev"
    # аббревиатуры и обычные слова camelCase не рвём там, где не нужно
    assert clean_title("2696 #Вакансия #BDM #Fintech") == "BDM"
    # голое число (без тегов) — вообще не название: пустая строка
    assert clean_title("2696") == ""
    assert clean_title("2696/97") == ""
    # настоящие названия с цифрами не трогаем
    assert clean_title("2027 FP&A Intern (Crypto)") == "2027 FP&A Intern (Crypto)"
    assert clean_title("2D Artist (iGaming)") == "2D Artist (iGaming)"


# ------------------------------------------- анти-дубли фактов (28.12)
# Жалоба владельца на карточку CRM MANAGER в канале: строка
# «Remote, Full-time | Компенсация по итогам интервью» повторялась в карточке
# ТРИЖДЫ (панель фактов + тизер + свёрнутое описание), а ЗП вообще не была
# извлечена из тела вакансии. Новые правила: факты добираются из описания,
# строки-дубли вычищаются, описание — один разворачиваемый блок.

def _crm_vacancy():
    """Миниатюра вакансии с живого скриншота канала (28.12)."""
    from app.parsing import TGContact, Vacancy

    return Vacancy(
        job_id=42, slug="crm", url="",
        title="CRM MANAGER", salary="", work_format="", employment_type="",
        description=(
            "Remote, Full-time | Компенсация по итогам интервью\n\n"
            "Ищем CRM-менеджера в iGaming-проект: возьмёт на себя коммуникации "
            "с игроками от регистрации до удержания.\n\n"
            "Что делать:\n"
            "• Развивать CRM-стратегию и повышать LTV\n"
            "• Запускать кампании в email, SMS, push и in-app\n\n"
            "Рекрутер: @HR_Anastasia_pro"
        ),
        date_posted="2026-12-28",
        contacts=[TGContact("username", "HR_Anastasia_pro", "@HR_Anastasia_pro",
                            "https://t.me/HR_Anastasia_pro", "body")],
    )


def test_crm_case_no_triple_duplication():
    """Кейс со скриншота: ЗП добрана из описания, строка-факт вычищена,
    каждый факт в карточке ровно один раз."""
    v = _crm_vacancy()
    classic = render_classic_html(v)
    # ЗП извлеклась текстом и живёт в 💵-строке — один раз
    assert "💵 <b>Компенсация по итогам интервью</b>" in classic
    assert classic.count("Компенсация по итогам интервью") == 1
    # формат/занятость добраны и показаны панелью фактов — по одному разу
    assert "Формат — Remote" in classic and "Занятость — Full-time" in classic
    assert classic.count("Remote") == 1 and classic.count("Full-time") == 1
    # строка-дубль исчезла из описания
    assert "Remote, Full-time" not in classic
    # содержательный текст на месте
    assert "Ищем CRM-менеджера" in classic and "LTV" in classic
    # контакт один раз (панель), дата и разворачиваемое описание на месте
    assert classic.count("@HR_Anastasia_pro") == 1
    assert "<blockquote expandable>" in classic
    assert "опубликовано 28.12.2026" in classic


def test_rich_card_same_anti_dupe_discipline():
    """Rich-карточка: та же дисциплина — без тизера-дубля над <details>."""
    v = _crm_vacancy()
    rich = render_rich_html(v)
    assert "Remote, Full-time" not in rich
    assert rich.count("Компенсация по итогам интервью") == 1
    assert "<details><summary>Показать полное описание</summary>" in rich
    # тизера-дубля над сворачиваемым блоком больше нет
    head = rich.split("<details>", 1)[0]
    assert "Ищем CRM-менеджера" not in head


def test_no_teaser_duplication():
    """Длинное описание с абзацами: первый абзац встречается в карточке
    ОДИН раз (внутри сворачиваемого блока), а не тизером + блоком."""
    from app.parsing import TGContact, Vacancy

    first_para = "Первый абзац с общей информацией о роли в команде."
    v = Vacancy(
        job_id=45, slug="t", url="",
        title="Title Only", description="\n\n".join(
            [first_para] + [f"Раздел {i}." + " подробности " * 8 for i in range(20)]
        ),
        contacts=[TGContact("username", "hr_t", "@hr_t", "https://t.me/hr_t", "contacts")],
    )
    classic = render_classic_html(v)
    rich = render_rich_html(v)
    assert classic.count("Первый абзац") == 1
    assert rich.count("Первый абзац") == 1
    assert "<blockquote expandable>" in classic and "<details>" in rich


def test_labeled_fact_lines_deduped_and_backfilled():
    """Метки живых вакансий: «ЗП: Обсуждаемо», «Занятость: Full-time»,
    «Work mode: Remote» — в поля карточки, из описания вычищены."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=46, slug="l", url="", title="Head of Payment",
        description=(
            "ЗП: Обсуждаемо\n"
            "Занятость: Full-time\n"
            "Work mode: Remote\n\n"
            "Обязанности:\n"
            "— Развитие платёжных направлений\n"
            "— Управление командой\n\n"
            "Зарплата: 4 500 – 6 500 USD/мес"
        ),
        contacts=[TGContact("username", "hr_l", "@hr_l", "https://t.me/hr_l", "contacts")],
    )
    classic = render_classic_html(v)
    # факт добран из описания и показан в шапке
    assert "💵 <b>Обсуждаемо</b>" in classic
    assert "Занятость — Full-time" in classic and "Формат — Remote" in classic
    # служебные строки-метки вычищены из описания
    assert "ЗП:" not in classic and "Work mode" not in classic and "Занятость:" not in classic
    assert classic.count("Remote") == 1 and classic.count("Full-time") == 1
    # содержательное на месте
    assert "Развитие платёжных направлений" in classic


def test_numeric_salary_line_deduped():
    """Числовая ЗП в описании повторяет 💵-строку — строка вычищается,
    число остаётся в карточке один раз."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=47, slug="n", url="", title="Dev",
        salary="4 500 – 6 500 USD/мес",
        description=(
            "Классный продукт и команда.\n\n"
            "Зарплата: 4 500 – 6 500 USD/мес\n\n"
            "Обязанности: разработка и ревью."
        ),
        contacts=[TGContact("username", "hr_n", "@hr_n", "https://t.me/hr_n", "contacts")],
    )
    classic = render_classic_html(v)
    assert classic.count("4 500 – 6 500") == 1
    assert "Зарплата:" not in classic
    assert "Обязанности: разработка" in classic


def test_facts_only_description_leaves_no_description_block():
    """Описание целиком из фактов — блока описания нет вовсе; факты в шапке."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=48, slug="f", url="", title="Sales Manager",
        description="Remote\nFull-time\nЗП: Обсуждаемо",
        contacts=[TGContact("username", "hr_f", "@hr_f", "https://t.me/hr_f", "contacts")],
    )
    classic = render_classic_html(v)
    assert "Формат — Remote" in classic and "Занятость — Full-time" in classic
    assert "Обсуждаемо" in classic
    assert "expandable" not in classic  # блока описания нет — пустого не рисуем


def test_facts_line_with_extra_words_is_kept():
    """Содержательные строки не трогаем: у них есть слова помимо фактов."""
    from app.parsing import TGContact, Vacancy

    v = Vacancy(
        job_id=49, slug="s", url="", title="Support Specialist",
        work_format="Remote", salary="1 000 – 1 000 USD",
        description=(
            "Обязанности:\n"
            "— Консультировать игроков в чате\n"
            "— Удалённая работа из любой точки мира, график 5/2\n"
            "Оплата в USDT\n"
            "Опыт работы с коллегами из разных команд\n"
            "@support_hr"
        ),
        contacts=[TGContact("username", "support_hr", "@support_hr",
                            "https://t.me/support_hr", "body")],
    )
    classic = render_classic_html(v)
    for keep in ("Консультировать игроков", "график 5/2", "Оплата в USDT",
                 "Опыт работы с коллегами"):
        assert keep in classic, f"содержательная строка потеряна: {keep}"
    assert classic.count("1 000 – 1 000 USD") == 1
    assert classic.count("@support_hr") == 1


def test_normalized_card_facts_does_not_mutate_source():
    """Рендер не мутирует исходную вакансию: дедуп-хэш и матчинг категорий
    читают сырые поля — рендер лепит копию."""
    from app.parsing import dedup_hash, normalized_card_facts

    v = _crm_vacancy()
    before = (v.title, v.salary, v.work_format, v.employment_type, v.description)
    h_before = dedup_hash(v)
    render_classic_html(v)
    render_rich_html(v)
    assert (v.title, v.salary, v.work_format, v.employment_type, v.description) == before
    assert dedup_hash(v) == h_before
    nv = normalized_card_facts(v)
    assert nv.salary == "Компенсация по итогам интервью"
    assert nv.work_format == "Remote" and nv.employment_type == "Full-time"
    assert "Remote, Full-time" not in nv.description


def test_text_salary_extraction():
    """Текстовая ЗП: фраза целиком и значение метки."""
    from app.parsing import text_salary

    assert text_salary("Компенсация по итогам интервью") == \
        "Компенсация по итогам интервью"
    assert text_salary("зарплата по итогам собеседования") == \
        "Зарплата по итогам собеседования"
    assert text_salary("ЗП: Обсуждаемо") == "Обсуждаемо"
    assert text_salary("Salary: negotiable") == "Negotiable"
    assert text_salary("обсуждается на собеседовании") == \
        "Обсуждается на собеседовании"
    assert text_salary("Зарплата: 4 500 – 6 500 USD/мес") == ""   # числа — не сюда
    assert text_salary("") == ""


def test_render_uses_clean_title_everywhere():
    """Мусор источника не попадает ни в один рендер — при этом сырой title
    на месте (им считает dedup_hash, БД хранит как есть)."""
    from app.bubble import render_bubble_caption, render_bubble_html
    from app.parsing import TGContact, Vacancy, dedup_hash

    v = Vacancy(
        job_id=5, slug="d", url="https://t.me/x/5",
        title="📃Senior Product Manager #Web3",
        company="NDA", salary="$3 500 – 5 000", skills=["product", "sql", "analytics"],
        employment_type="Full-time", grade="Senior",
        contacts=[TGContact("username", "hr_x", "@hr_x", "https://t.me/hr_x", "contacts")],
    )
    rich = render_rich_html(v)
    assert "📃" not in rich and "#Web3" not in rich
    assert "<h3>Senior Product Manager</h3>" in rich
    assert "💵 <b>$3 500 – 5 000</b>" in render_classic_html(v)
    assert "<h3>Senior Product Manager</h3>" in render_bubble_html(v)
    assert render_bubble_caption(v).startswith("Senior Product Manager")
    # сырой заголовок не тронут — дедуп стабилен
    assert v.title == "📃Senior Product Manager #Web3"
    assert dedup_hash(v)


def test_keyboard_main_button_is_primary_style():
    """Bot API 9.4: единственная кнопка «Написать» — акцентная (primary)."""
    kb = inline_keyboard(DEMO)
    flat = [b for row in kb.inline_keyboard for b in row]
    assert len(flat) == 1
    assert "Написать" in (flat[0].text or "")
    assert flat[0].style == "primary"


def test_keyboard_contacts_by_button_fallback():
    """Кнопочный режим (контакта нет, reveal возможен): единственная кнопка —
    «Показать контакты» с callback cnt:<job_id> (контакт даст 1 запрос по нажатию)."""
    from app.parsing import Vacancy

    v = Vacancy(job_id=777, slug="x", url="https://hirify.me/jobs/777-x")
    v.contacts_by_button = True
    v.reveal_available = True
    kb = inline_keyboard(v)
    flat = [b for row in kb.inline_keyboard for b in row]
    assert len(flat) == 1
    btn = flat[0]
    assert "Показать контакты" in (btn.text or "")
    assert btn.callback_data == "cnt:777"


def test_keyboard_degraded_mode_links_to_public_page():
    """Деградированный режим (ключа нет): reveal невозможен — честная
    кнопка-ССЫЛКА на публичную страницу hirify.me/jobs/{slug}."""
    from app.parsing import Vacancy

    v = Vacancy(job_id=778, slug="778-dev-x", url="https://hirify.me/jobs/778-dev-x")
    v.contacts_by_button = True
    v.reveal_available = False  # ключа нет / режим off
    kb = inline_keyboard(v)
    flat = [b for row in kb.inline_keyboard for b in row]
    assert len(flat) == 1
    btn = flat[0]
    assert "Открыть на hirify" in (btn.text or "")
    assert btn.url == "https://hirify.me/jobs/778-dev-x"
    assert btn.callback_data is None


def test_keyboard_no_button_for_autocard_without_contacts():
    """Обычная вакансия без контактов (НЕ кнопочный режим — например,
    автокарточка из своего текста): кнопки не появляется вовсе."""
    from app.parsing import Vacancy

    v = Vacancy(job_id=1, slug="x", url="https://hirify.me/jobs/1-x")
    kb = inline_keyboard(v)
    assert not kb.inline_keyboard


def test_no_source_label_in_manual_and_channel_cards():
    """Решение 13.11: карточка из своего текста не подписывается «из вашего
    текста», карточка из ТГ-канала не называет канал-источник — в шапке
    остаётся только компания (разделы hirify свои подписи сохраняют)."""
    from app.textparse import parse_vacancy_text

    text = ("Ищем Senior Rust Developer в компанию Vega Protocol, remote,\n"
            "$3000-5000. Стек: Rust, Solana. Писать: @hr_vega")
    # 1) свой текст (дефолт parse_vacancy_text)
    v = parse_vacancy_text(text)
    assert v.feed_key == "manual" and v.feed_label == ""
    for html in (render_rich_html(v), render_classic_html(v)):
        assert "из вашего текста" not in html
        assert "Vega Protocol" in html

    # 2) пост из канала: feed_key маршрутизируется, метка пуста
    v2 = parse_vacancy_text(text, feed_key="tg_cpa_people", feed_label="")
    assert v2.feed_key == "tg_cpa_people" and v2.feed_label == ""
    for html in (render_rich_html(v2), render_classic_html(v2)):
        assert "Cpa People" not in html and "cpa_people" not in html

    # 3) раздел hirify подпись сохраняет (категория, не источник)
    v3 = parse_vacancy_text(text, feed_key="remote", feed_label="🏠 Удалёнка")
    assert "Удалёнка" in render_rich_html(v3)


# ------------------------------------------- чистка подводок и хвост (19.12)
def test_clean_title_strips_lead_words_and_trailing_punct():
    from app.parsing import clean_title

    assert clean_title("Ищу Promo Manager") == "Promo Manager"
    assert clean_title("Вакансия Senior CRM Manager (iGaming)") == \
        "Senior CRM Manager (iGaming)"
    assert clean_title("🚀 Ищем Senior PSP Reconciliation Officer") == \
        "Senior PSP Reconciliation Officer"
    assert clean_title("Ищем в команду Media Buyer FB (iGaming)") == \
        "Media Buyer FB (iGaming)"
    assert clean_title("Perfomance Marketing Manager;") == \
        "Perfomance Marketing Manager"
    assert clean_title("Business Development Manager (Forex & CFD):") == \
        "Business Development Manager (Forex & CFD)"
    assert clean_title("#vacancy #вакансия Режиссёр / Креативный лид") == \
        "Режиссёр / Креативный лид"


def test_clean_title_keeps_hiring_manager():
    # «Hiring Manager» — настоящая должность: слово hiring подводкой не чистим
    from app.parsing import clean_title

    assert clean_title("Hiring Manager") == "Hiring Manager"
    assert clean_title("Head of Hiring") == "Head of Hiring"


def test_clean_title_strips_dangling_preposition():
    # висячий предлог в конце — след обрезки длинной строки; «of» внутри
    # фразы («Head of Analytics») — нормальная часть названия, не хвост
    from app.parsing import clean_title

    assert clean_title("Business Development Manager (B2B Sales / Hunter) в") == \
        "Business Development Manager (B2B Sales / Hunter)"
    assert clean_title("Senior Dev #Web3 в") == "Senior Dev"
    assert clean_title("Head of Analytics") == "Head of Analytics"
