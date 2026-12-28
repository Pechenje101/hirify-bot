"""Смоук: анти-дубль карточек на кейсе владельца (CRM MANAGER) и живых payload'ах."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.cards import render_classic_html, render_rich_html  # noqa: E402
from app.bubble import render_bubble_caption, render_bubble_html  # noqa: E402
from app.parsing import TGContact, Vacancy, normalized_card_facts  # noqa: E402

# ---- кейс со скриншота канала (28.12): CRM MANAGER, строка-факты дублировалась трижды
v = Vacancy(
    job_id=1, slug="crm", url="",
    title="CRM MANAGER",
    company="", salary="", work_format="", employment_type="",
    description=(
        "Remote, Full-time | Компенсация по итогам интервью\n\n"
        "Ищем CRM-менеджера в iGaming-проект: возьмёт на себя коммуникации с игроками "
        "от регистрации до удержания.\n\n"
        "Что делать:\n"
        "• Развивать CRM-стратегию, повышать удержание и LTV\n"
        "• Запускать кампании в email, SMS, push и in-app\n"
        "• Сегментировать базу и проводить A/B-тесты\n\n"
        "Что потребуется:\n"
        "• Опыт CRM в iGaming от 2 лет\n"
        "• Английский от B1\n\n"
        "Рекрутер: @HR_Anastasia_pro"
    ),
    date_posted="2026-12-28",
    contacts=[TGContact("username", "HR_Anastasia_pro", "@HR_Anastasia_pro",
                        "https://t.me/HR_Anastasia_pro", "body")],
)

nv = normalized_card_facts(v)
print("=== CRM MANAGER: факты после нормализации")
print("salary:", repr(nv.salary), "| format:", repr(nv.work_format),
      "| employment:", repr(nv.employment_type))
print("описание после дедупа:")
print(nv.description)
print()
classic = render_classic_html(v)
print("=== КЛАССИК-КАРТОЧКА (канал)")
print(classic)
print()
assert "Remote, Full-time | Компенсация" not in classic, "строка-дубль осталась!"
assert classic.count("Компенсация по итогам интервью") == 1, "ЗП дублируется"
assert classic.count("@HR_Anastasia_pro") == 1, "контакт дублируется"
assert "Ищем CRM-менеджера" in classic
assert "<blockquote expandable>" in classic

rich = render_rich_html(v)
assert "Remote, Full-time | Компенсация" not in rich
assert rich.count("Компенсация по итогам интервью") == 1
print("=== RICH OK")
print("caption:", render_bubble_caption(v))
print("bubble ok:", len(render_bubble_html(v)) > 0)
assert v.description != nv.description, "исходник мутировал!"
print()

# ---- КЕЙС 2: описание целиком из фактов — карточка без блока описания
v2 = Vacancy(
    job_id=2, slug="x", url="", title="Sales Manager",
    description="Remote\nFull-time\nЗП: Обсуждаемо",
    contacts=[TGContact("username", "hr_x", "@hr_x", "https://t.me/hr_x", "body")],
)
c2 = render_classic_html(v2)
print("=== только-факты:", repr(c2))
assert "Remote" in c2 and "Full-time" in c2 and "Обсуждается" not in c2
assert "Обсужда" in c2 and c2.count("Remote") == 1 and c2.count("Full-time") == 1

# ---- КЕЙС 3: безопасность — содержательные строки не трогаем
v3 = Vacancy(
    job_id=3, slug="y", url="", title="Support Specialist",
    work_format="Remote", salary="1 000 – 1 000 USD",
    description=(
        "Обязанности:\n"
        "— Консультировать игроков в чате\n"
        "— Удалённая работа из любой точки мира, график 5/2\n"
        "Зарплата: 1 000 – 1 000 USD\n"
        "Оплата в USDT\n"
        "Работа с коллегами из разных команд\n"
        "@support_hr"
    ),
    contacts=[TGContact("username", "support_hr", "@support_hr",
                        "https://t.me/support_hr", "body")],
)
c3 = render_classic_html(v3)
print("=== безопасность:\n", c3)
assert "Консультировать игроков" in c3
assert "график 5/2" in c3
assert "Работа с коллегами" in c3
assert "Оплата в USDT" in c3
assert c3.count("1 000 – 1 000 USD") == 1, "числовая ЗП задублировалась"
assert c3.count("@support_hr") == 1
print()
print("ВСЕ СМОУК-ПРОВЕРКИ ПРОШЛИ")
