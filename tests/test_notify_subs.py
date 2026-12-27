"""Подписки уведомлений мини-аппа (24.12): cat_subs, CATS-мэтчинг, доставка.

Сеть не трогаем (как test_gwvaki_bot): боту-фолбэку всё равно (подмена
Bot), проверяем форму уведомлений, клавиатуру и крючок handlers.
"""

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import Database  # noqa: E402
from app.gwvaki_site import (  # noqa: E402
    CATS_LABELS,
    job_categories,
    job_categories_fallback,
    kw_match,
    notify_markup,
    notify_text,
    sub_matches,
)
from app.parsing import Vacancy, vacancy_to_payload  # noqa: E402


def _mk_db() -> Database:
    return Database(tempfile.mkdtemp() + "/t.db")


def test_cats_labels_complete():
    """Словарь — порт витрины: 15 категорий, те же имена, что на чипах."""
    assert len(CATS_LABELS) == 15
    for must in (
        "Buyer",
        "Affiliate",
        "CRM",
        "Dev",
        "Analytics",
        "Marketing",
        "Product",
        "Payments",
        "Sales",
        "Design",
        "HR",
        "Compliance",
        "Account",
        "Support",
        "Content",
    ):
        assert must in CATS_LABELS


def test_job_categories_title_only():
    """Категорию решает ТОЛЬКО заголовок (заявка владельца 20.12 №3):
    «Business Development Manager» — НЕ Dev (продажи), медиабайер — Buyer."""
    assert job_categories("Senior Media Buyer") == ["Buyer"]
    assert job_categories("Affiliate Manager") == ["Affiliate"]
    assert job_categories("BI Analyst") == ["Analytics"]
    assert job_categories("HR People Partner") == ["HR"]
    # bizdev-семейство — Sales (фикс 27.12, жалоба владельца: BDM не доходил
    # до подписчиков Sales): полная форма, BDM/BD, BizDev, «развитие бизнеса»
    assert job_categories("Business Development Manager") == ["Sales"]
    assert job_categories("Senior BDM в iGaming") == ["Sales"]
    assert job_categories("Head of Overseas BD (All Regions)") == ["Sales"]
    assert job_categories("BDM / BizDev Manager") == ["Sales"]
    assert job_categories("Менеджер по развитию бизнеса") == ["Sales"]
    assert job_categories("Business Development Manager (Payments)") == [
        "Payments",
        "Sales",
    ]
    # развитие НЕ-бизнеса остаётся мимо Sales
    assert job_categories("Product Development Manager") == ["Product"]
    assert job_categories("Game Developer") == ["Dev"]
    assert job_categories("Ищем медиабайеров в команду") == ["Buyer"]
    assert job_categories("Middle Python Developer") == ["Dev"]
    assert job_categories("") == []


def test_sub_matches_bizdev_reaches_sales_subscriber():
    """Сценарий жалобы 27.12: подписка Sales + вакансия BDM → доставка."""
    s_sales = {"cats": ["Sales"], "kw": []}
    assert sub_matches(s_sales, "Business Development Manager")
    assert sub_matches(s_sales, "Senior BDM (iGaming)")
    s_dev = {"cats": ["Dev"], "kw": []}
    assert not sub_matches(s_dev, "Business Development Manager")


def test_job_categories_audit_2712():
    """Аудит 27.12 (заявка владельца «проверь, нет ли ещё заголовков,
    которые относятся к категории, но туда не попадают»): 37 из 121 живых
    вакансий были без категории — расширяем паттерны по разбору каждой."""
    # SEO / influencer / промо → Marketing
    assert job_categories("SENIOR SEO") == ["Marketing"]
    assert job_categories("SEO-специалист (Яндекс / ПФ)") == ["Marketing"]
    assert job_categories("INFLUENCER MANAGER (STREAMERS)") == ["Marketing"]
    assert job_categories("Influence Manager") == ["Marketing"]
    assert job_categories("Promo Manager") == ["Marketing"]
    assert job_categories("Community & Social Media Lead") == ["Marketing"]
    # media buying / фармеры → Buyer
    assert job_categories("HEAD OF MEDIA BUYING") == ["Buyer"]
    assert job_categories("Media Buying Team | Facebook Ads") == ["Buyer"]
    assert job_categories("Открыта вакансия фармера (сборщик сетапов)") == ["Buyer"]
    assert job_categories("Farm Specialist") == []  # голое farm — не роль
    # VIP-семейство → CRM (retention/LTV игроков)
    assert job_categories("VIP MANAGER") == ["CRM"]
    assert job_categories("Senior Premium VIP Manager") == ["CRM"]
    assert job_categories("VIP Team Lead") == ["CRM"]
    assert job_categories("Senior VIP-менеджер (iGaming)") == ["CRM"]
    assert job_categories("Руководитель по развитию VIP-сообщества") == ["CRM"]
    # аутрич / SDR / мерчанты → Sales
    assert job_categories("Специалист по аутричу (холодные email-рассылки)") == [
        "Sales"
    ]
    assert job_categories("Менеджер по привлечению мерчантов (SDR)") == ["Sales"]
    # customer service / оператор чата → Support (НЕ Sales)
    assert job_categories("Head of Customer Service") == ["Support"]
    assert job_categories("Оператор чата OnlyFans") == ["Support"]
    # HRBP → HR (\bhr\b не матчит «hrbp» — граница слова после «hr»)
    assert job_categories("Senior HRBP") == ["HR"]
    # художники → Design
    assert job_categories("IGAMING | 2D ARTIST") == ["Design"]
    # products во множественном → Product
    assert job_categories("FINTECH / CRYPTO HEAD OF PRODUCTS") == ["Product"]
    # корп.безопасность → Compliance, но Security Engineer — Dev-роль
    assert job_categories("Corporate Security Specialist") == ["Compliance"]
    assert job_categories("Information Security Officer") == ["Compliance"]
    assert job_categories("Security Engineer") == ["Dev"]
    assert job_categories("DevSecOps Engineer") == ["Dev"]


def test_job_categories_fallback_by_description():
    """Фолбэк-аудит 27.12: неинформативный заголовок («Senior / TL
    (ADULT DATING)» — реально медиабайер) добирает категорию по НАЧАЛУ
    описания. Заголовок приоритетен; хэштеги из сена вырезаются;
    общие слова описания не перетягивают роль."""
    # роль проговорена в описании — категория найдена
    desc_buyer = (
        "📍 Формат: Удаленно 💎 Источники: FB/Google. Понимание специфики "
        "Adult-аудитории и подходов к закупке трафика."
    )
    assert job_categories_fallback("Senior / TL (ADULT DATING)", desc_buyer) == [
        "Buyer"
    ]
    # заголовок приоритетен: описания не переопределяют живой заголовок
    assert job_categories_fallback(
        "Python Developer", "ищем маркетолога в команду продаж"
    ) == ["Dev"]
    # хэштеги — маркетинг автора, не роль: #operations #compliance не делают
    # из операционного менеджера комплаенс
    assert (
        job_categories_fallback(
            "Operations Manager",
            "#vacancy #job #operations #compliance #manager Уровень зп: 200000",
        )
        == []
    )
    # общие слова («команда», «проект», «аналитика») — не роли
    assert job_categories_fallback("COO (Chief Operating Officer)", "Команда ") == []
    # пустое описание — остаётся «без категории»
    assert job_categories_fallback("Operations Manager", "") == []


def test_sub_matches_with_description_fallback():
    """Доставка использует фолбэк: подписка Buyer получает вакансию с
    неинформативным заголовком, чья роль проговорена в описании."""
    s_buyer = {"cats": ["Buyer"], "kw": []}
    desc = "Источник: FB, закупка трафика, связки Adult."
    assert sub_matches(s_buyer, "Senior / TL (ADULT DATING)", desc)
    assert not sub_matches(s_buyer, "Senior / TL (ADULT DATING)", "")
    # подписка «все» по-прежнему не зависит от описания
    s_all = {"cats": [], "kw": []}
    assert sub_matches(s_all, "Любая вакансия", "")


def test_kw_match_and_sub_matches():
    s_buyer = {"cats": ["Buyer"], "kw": []}
    s_all = {"cats": [], "kw": []}
    s_none = {"cats": None, "kw": []}
    s_kw = {"cats": [], "kw": ["senior"]}
    assert sub_matches(s_buyer, "Senior Media Buyer")
    assert not sub_matches(s_buyer, "Affiliate Manager")
    assert sub_matches(s_all, "Любая вакансия")  # «все»
    assert not sub_matches(s_none, "Любая вакансия")  # не настраивал
    assert sub_matches(s_kw, "Senior Media Buyer")
    assert not sub_matches(s_kw, "Middle Media Buyer")  # kw AND-матч
    assert kw_match("Senior Media Buyer", []) is True
    assert kw_match("Senior Media Buyer", ["senior", "buyer"]) is True
    assert kw_match("Senior Media Buyer", ["senior", "junior"]) is False


def test_cat_subs_db_roundtrip():
    db = _mk_db()
    assert db.cat_sub(1) is None
    db.save_cat_sub(1, ["Buyer", "CRM"])
    sub = db.cat_sub(1)
    assert sub["cats"] == ["Buyer", "CRM"] and sub["kw"] == [] and not sub["muted"]
    db.save_cat_sub(2, [], "senior remote", True)  # «все» + слова + тихий
    sub2 = db.cat_sub(2)
    assert sub2["cats"] == [] and sub2["kw"] == ["senior", "remote"] and sub2["muted"]
    db.save_cat_sub(1, None)  # сброс: «не настраивал»
    assert db.cat_sub(1)["cats"] is None
    db.remove_cat_sub(2)
    assert db.cat_sub(2) is None
    # список всех подписок — только с выбором
    db.save_cat_sub(3, ["Dev"])
    all_subs = db.cat_subs_all()
    assert {s["chat_id"] for s in all_subs} == {1, 3}
    assert {s["cats"] for s in all_subs if s["chat_id"] == 1} == {None}


def test_notify_text_and_markup():
    card = {
        "title": "Senior Media Buyer",
        "company": "BetCorp",
        "salary": "$3–5k",
        "post_url": "https://t.me/gwvaki/42",
    }
    text = notify_text(card)
    assert "Senior Media Buyer" in text and "<b>" in text
    assert "BetCorp" in text and "$3–5k" in text
    assert "#Buyer" in text  # категории хэштегами
    assert "https://t.me/gwvaki/42" in text  # ссылка на пост
    # пустая карточка — не падает
    assert "Вакансия" in notify_text({})
    markup = notify_markup("https://app", "https://t.me/gwvaki/42")
    rows = markup.inline_keyboard
    assert rows[0][0].url == "https://t.me/gwvaki/42"  # откликнуться
    assert rows[1][0].web_app.url == "https://app"  # каталог (web_app)
    # без URL — кнопки не ломаются
    assert notify_markup("", "").inline_keyboard == []


def _job_in_db(
    db: Database, title: str, company: str, jid: int = 77, description: str = ""
) -> int:
    """Вакансия с payload и публикацией — как после publish_job."""
    v = Vacancy(
        job_id=jid,
        slug="x",
        url="https://hirify.me/jobs/x",
        title=title,
        company=company,
        salary="$3–5k",
        description=description,
    )
    db.add_job(jid, "x", "https://hirify.me/jobs/x", title, company, "$3–5k")
    db.save_moderation(jid, vacancy_to_payload(v), mod_status="queue")
    db.mark_posted(jid, chan_msg_id=42, post_link="https://t.me/gwvaki")
    return jid


def test_notify_subscribers_delivery():
    db = _mk_db()
    jid = _job_in_db(
        db,
        "Senior Media Buyer",
        "BetCorp",
        description=(
            "Запуск кампаний в iGaming-вертикали, "
            "бюджеты от $50k, команда из 6 байеров."
        ),
    )
    db.save_cat_sub(10, ["Buyer"])  # матчит — уйдёт
    db.save_cat_sub(20, ["Affiliate"])  # не матчит — молчит
    db.save_cat_sub(30, None)  # не настраивал — молчит
    db.save_cat_sub(40, [])  # «все» — уйдёт

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=True)
    cfg = SimpleNamespace(gwvaki_app_url="https://app")

    from app.gwvaki_site import notify_subscribers

    sent = asyncio.run(notify_subscribers(bot, cfg, db, jid))
    assert sent == 2
    calls = [c.kwargs["chat_id"] for c in bot.send_message.call_args_list]
    assert calls == [10, 40]
    # уведомление — КАРТОЧКА КАК В КАНАЛЕ (25.12): render_classic_html,
    # не компакт-строка. Проверка «как в канале» — байт-в-байт тот же
    # рендер, что уходит постом (publish_job → display="classic"), плюс
    # строки «компания/зарплата/описание», каких у компакт-строки не было
    first = bot.send_message.call_args_list[0]
    assert first.kwargs["parse_mode"] == "HTML"
    assert "Senior Media Buyer" in first.kwargs["text"]
    assert "BetCorp" in first.kwargs["text"] and "$3–5k" in first.kwargs["text"]
    assert "Запуск кампаний" in first.kwargs["text"]  # описание целиком
    assert first.kwargs["disable_web_page_preview"] is True
    from app.cards import render_classic_html
    from app.parsing import vacancy_from_payload

    v = vacancy_from_payload(db.get_job(jid)["payload"])
    assert first.kwargs["text"] == render_classic_html(v)  # ровно пост канала
    # клавиатура: как у поста + «Больше вакансий» (мини-апп, бонус лички)
    rows = first.kwargs["reply_markup"].inline_keyboard
    flat = [b.text for row in rows for b in row]
    assert "🎲 Больше вакансий" in flat
    web_row = [b for row in rows for b in row if b.web_app]
    assert web_row and web_row[0].web_app.url == "https://app"
    # тихий подписчик шлется с disable_notification
    quiet_calls = [
        c
        for c in bot.send_message.call_args_list
        if c.kwargs.get("disable_notification")
    ]
    assert quiet_calls == []  # muted не выставляли


def test_notify_subscribers_muted_and_errors():
    """Тихий режим уходит disable_notification=True; ошибка одного чата
    не роняет рассылку остальным."""
    db = _mk_db()
    jid = _job_in_db(db, "Affiliate Manager", "CPA Net", jid=88)
    db.save_cat_sub(50, ["Affiliate"], "manager", muted=True)

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=True)
    cfg = SimpleNamespace(gwvaki_app_url="")
    from app.gwvaki_site import notify_subscribers

    sent = asyncio.run(notify_subscribers(bot, cfg, db, jid))
    assert sent == 1
    call = bot.send_message.call_args_list[0]
    assert call.kwargs["disable_notification"] is True  # тихий подписчик

    # падение доставки — счёт не растёт, исключения наружу не летят
    bot2 = MagicMock()
    bot2.send_message = AsyncMock(side_effect=RuntimeError("bot blocked by user"))
    db2 = _mk_db()
    jid2 = _job_in_db(db2, "Affiliate Manager", "CPA Net", jid=99)
    db2.save_cat_sub(51, ["Affiliate"])
    sent2 = asyncio.run(notify_subscribers(bot2, cfg, db2, jid2))
    assert sent2 == 0
