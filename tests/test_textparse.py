"""Тесты парсера свободного текста вакансии (app/textparse.py, команда /card).

Проверяем три слоя:
1) parse_salary — деньги во всех встречающихся написаниях, и НЕ цепляем
   числа, которые зарплатой не являются (годы опыта, версии);
2) parse_vacancy_text — заголовок/компания/формат/грейд/локация/скиллы/контакты;
3) сборка карточки — распознанная вакансия обязана отрисовываться во всех
   трёх видах (классика, rich, пузырь) без исключений и переполнений.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.bubble import assert_widget_fits, render_bubble_html  # noqa: E402
from app.cards import render_classic_html, render_rich_html  # noqa: E402
from app.textparse import parse_salary, parse_vacancy_text  # noqa: E402

SAMPLE = (
    "Senior Solidity Engineer | ChainX Labs\n"
    "📍 Location: Dubai / Global Remote\n"
    "Полная занятость, полностью удалённо.\n"
    "ЗП: 4500-6500 USD/мес + опционы.\n"
    "Стек: Solidity, Foundry, EVM, DeFi-протоколы.\n"
    "Писать рекрутеру: @chainx_hr\n"
    "Опыт разработки смарт-контрактов от 3 лет."
)


# ---------------------------------------------------------------- зарплата

def test_salary_ranges_and_currencies():
    assert parse_salary("ЗП 3-5k$") == "3 000 – 5 000 $"
    assert parse_salary("$3000–5000") == "3 000 – 5 000 $"
    assert parse_salary("от $3000 до 5000 в месяц") == "3 000 – 5 000 $/мес"
    assert parse_salary("зарплата 2500 USDT") == "2 500 USDT"
    assert parse_salary("150 000-200 000 руб.") == "150 000 – 200 000 ₽"
    assert parse_salary("100 000 ₽/мес") == "100 000 ₽/мес"


def test_salary_prefixes_and_k_suffix():
    assert parse_salary("от 150к") == "от 150 000 ₽"      # кириллическое к → ₽
    assert parse_salary("до 200к руб") == "до 200 000 ₽"
    assert parse_salary("от 3.5k$") == "от 3 500 $"
    assert parse_salary("100k+") == "от 100 000 $"
    assert parse_salary("$25/час") == "25 $/час"
    assert parse_salary("от 5k в неделю") == "от 5 000 $/нед"


def test_salary_ignores_non_money_numbers():
    # «от 3 лет опыта» — число без валюты/k, пропускаем и находим настоящую зарплату
    assert parse_salary("от 3 лет опыта, потом 3-5k$") == "3 000 – 5 000 $"
    # вообще без денег — пустая строка, а не мусор
    assert parse_salary("опыт от 5 лет") == ""
    assert parse_salary("скилл 2026 года, версия 3.2") == ""


# ---------------------------------------------------------------- сборка

def test_parse_full_sample():
    v = parse_vacancy_text(SAMPLE)
    assert v.title == "Senior Solidity Engineer"
    assert v.company == "ChainX Labs"
    assert v.salary == "4 500 – 6 500 USD/мес"
    assert v.work_format == "Global Remote"
    assert v.grade == "Senior"
    assert v.employment_type == "Full-time"
    assert v.location == "Dubai / Global Remote"
    assert "solidity" in [s.lower() for s in v.skills]
    assert v.primary_contact and v.primary_contact.display == "@chainx_hr"
    # заголовок и строка локации ушли из описания, тело — на месте
    assert "Senior Solidity Engineer" not in v.description
    assert "Location:" not in v.description
    assert "DeFi-протоколы" in v.description


def test_parse_labels_and_inline_company():
    v = parse_vacancy_text(
        "Должность: Middle React Developer\n"
        "Компания: Yandex\n"
        "Удалённо, part-time.\n"
        "React, TypeScript. Контакты: https://t.me/hr_yndx"
    )
    assert v.title == "Middle React Developer"
    assert v.company == "Yandex"
    assert v.grade == "Middle"
    assert v.employment_type == "Part-time"
    assert v.primary_contact and v.primary_contact.value == "hr_yndx"
    v2 = parse_vacancy_text("Ищем разработчика в компанию Vega Protocol, remote, $2000")
    assert v2.company == "Vega Protocol"


def test_parse_mentions_and_user_ids():
    v = parse_vacancy_text(
        "QA Engineer, remote\nПишите @qa_hr_bot или tg://user?id=123456789"
    )
    kinds = {(c.kind, c.value) for c in v.contacts}
    assert ("username", "qa_hr_bot") in kinds
    assert ("user_id", "123456789") in kinds


def test_parse_grade_cyrillic_and_employment():
    v = parse_vacancy_text("Джун Python разработчик, стажировка, офис в Москве")
    assert v.grade == "Junior"
    assert v.employment_type == "Internship"
    assert v.work_format == "Onsite"


def test_parse_fallbacks_on_garbage():
    v = parse_vacancy_text("   \n\nпросто какой-то текст без вакансии вообще   ")
    assert v.title  # что-то не пустое всегда
    assert v.description
    v2 = parse_vacancy_text("")
    assert v2.title == "Вакансия"
    assert v2.description == ""


def test_job_id_stable_and_far_from_hirify():
    v1 = parse_vacancy_text(SAMPLE)
    v2 = parse_vacancy_text(SAMPLE)
    assert v1.job_id == v2.job_id          # детерминированно
    assert v1.job_id >= 700_000_000        # не пересекается с id фида (~1,4 млн)


def test_underscores_in_usernames_survive():
    v = parse_vacancy_text(
        "DevOps Engineer | Acme\nremote, $3k\nПисать: @acme_hr_bot (t.me/acme_hr_bot)"
    )
    assert v.primary_contact and v.primary_contact.value == "acme_hr_bot"


def test_markdown_bold_stripped():
    v = parse_vacancy_text("**Senior Rust Developer** в команду, remote, от 4k$")
    assert v.title == "Senior Rust Developer"


# ---------------------------------------------------------------- счётчики каналов (02.12)
# Посты сетки crypto-каналов начинаются со служебной строки: номер вакансии
# и хэштеги («2696 #Вакансия #headOfSupport …»), название должности — на
# СЛЕДУЮЩЕЙ строке. Заголовок из служебной строки после чистки хэштегов
# превращался в голое число — карточка уходила в канал с «2696» в шапке.

COUNTER_POST = (
    "2696 #Вакансия #headOfSupport #CustomerSupport #Fintech #Fulltime #Remote #Удаленно \n"
    "Требуется Head of Support\n"
    "▪️Обязанности:\n"
    "▫️Руководить отделом поддержки в проектах компании, управлять командой агентов;\n"
    "▫️Выстраивать и контролировать работу клиентской поддержки: тикеты, лайв-чат.\n"
    "▪️Требования:\n"
    "▫️Опыт управления поддержкой от 1 года, лучше в финансовых платформах.\n"
    "Контакты: @OnlyG3"
)


def test_counter_line_is_not_a_title():
    v = parse_vacancy_text(COUNTER_POST)
    assert v.title == "Требуется Head of Support"   # должность, а не «2696»
    assert "2696" not in v.title
    # счётчик не шумит и в описании: теги уезжают чипами навыков, номер не нужен
    assert "2696" not in v.description
    assert "#Вакансия" not in v.description
    # навыки из хэштегов поста — как раньше
    assert any(s.lower() == "headofsupport" for s in v.skills)
    assert v.primary_contact and v.primary_contact.value == "OnlyG3"


def test_pure_hashtag_first_line_is_not_a_title():
    v = parse_vacancy_text(
        "#Резюме #KOL #Marketing #Crypto\n"
        "Middle Marketing Manager\n"
        "Опыт 3 года. Писать: @hr_x"
    )
    assert v.title == "Middle Marketing Manager"


def test_bare_number_first_line_is_not_a_title():
    v = parse_vacancy_text("3141\nSales Manager\nУдалённо. Контакты: @hr_y")
    assert v.title == "Sales Manager"


def test_real_number_titles_not_confused_with_counters():
    # настоящее название должности с цифрами — не служебный счётчик
    v = parse_vacancy_text(
        "2D Artist / Spine Artist (Online Casino)\nОпыт от 1 года. Писать: @hr_z")
    assert v.title == "2D Artist / Spine Artist (Online Casino)"
    v2 = parse_vacancy_text("2027 FP&A Intern (Crypto)\nСтажировка. Писать: @hr_q")
    assert v2.title == "2027 FP&A Intern (Crypto)"


# ---------------------------------------------------------------- рендеры

def test_parsed_vacancy_renders_all_modes():
    v = parse_vacancy_text(SAMPLE)

    html = render_classic_html(v)
    assert "Senior Solidity Engineer" in html
    assert "4 500 – 6 500 USD/мес" in html
    assert "chainx_hr" in html

    rich = render_rich_html(v)
    assert "Senior Solidity Engineer" in rich
    assert "USD/мес" in rich

    bubble = render_bubble_html(v)
    assert "Senior Solidity Engineer" in bubble
    assert_widget_fits(bubble)  # ≤32768 байт / ≤4096 после zlib-9


def test_parsed_vacancy_without_salary_and_contacts_renders():
    v = parse_vacancy_text("Помощник ассистента, гибрид, обязанности разные")
    assert v.salary == ""
    assert not v.contacts
    html = render_classic_html(v)
    assert "Помощник ассистента" in html
    rich = render_rich_html(v)
    assert "Помощник" in rich


def test_card_texts_format_clean():
    # все плейсхолдеры сводки заполняются, фигурных скобок не остаётся
    from app import texts
    s = texts.CARD_SUMMARY.format(title="T", company="C", salary="S",
                                  contact="K", display="D")
    assert "{" not in s and "}" not in s
    assert "<code>" in texts.CARD_HINT


# ---------------------------------------------------------------- авто-детект
# looks_like_vacancy решает, собирать ли авто-карточку из сообщения без
# команды: вставил описание → бот сам показал его во всех видах.

from app.textparse import looks_like_vacancy  # noqa: E402

PLAIN_VACANCY = (
    "Продуктовый дизайнер | Neobank\n"
    "Удалённо, полная занятость.\n"
    "Зарплата: 250 000 руб.\n"
    "Обязанности: дизайн мобильных интерфейсов, работа с дизайн-системой.\n"
    "Опыт от 2 лет. Стек: Figma, дизайн-системы."
)


def test_autodetect_real_vacancies():
    # «эталонный» образец из тестов парсера
    assert looks_like_vacancy(SAMPLE)
    # без TG-контакта: зарплата(2) + должность(1) + маркеры(зарплата/обязанности)(1)
    assert looks_like_vacancy(PLAIN_VACANCY)


def test_autodetect_ignores_smalltalk():
    assert not looks_like_vacancy("")                       # пусто
    assert not looks_like_vacancy("Привет! Как дела?")      # короткий разговор
    assert not looks_like_vacancy("Спасибо, всё работает!")  # короткая радость


def test_autodetect_ignores_long_non_vacancy():
    # длинная жалоба без маяков вакансии — бот обязан промолчать
    complaint = ("Я очень недоволен работой поддержки: обращался трижды, каждый раз "
                "обещали перезвонить и не перезвонили, пришлось писать повторно, "
                "вопрос так и не решился до конца, время ушло, сил нет.")
    assert not looks_like_vacancy(complaint)


def test_autodetect_ignores_cookie_and_seeker():
    # вставленная строка cookie (админ мог прислать без команды)
    cookie = ("hirifyme_session=eyJp9cHJvZHNhbGXTaG9FpZHU=" + "a" * 200 +
              "; remember_web_59ba36addc2b2f9401580f014c7f58ea4e30989d=" + "b" * 100)
    assert not looks_like_vacancy(cookie)
    # соискатель описывает СЕБЯ — это не вакансия, карточку собирать нельзя
    seeker = ("Привет! Ищу работу middle Python разработчиком, удалённо, "
              "опыт 4 года, стек Django/FastAPI, готов обсудить вакансии.")
    assert not looks_like_vacancy(seeker)


# ------------------------------------------------ детектор v2 (30.12)
# Живой аудит постов 20 каналов-источников (61 размеченный пост): старый
# детектор ронял настоящие вакансии и пропускал промо. Кейсы ниже —
# сокращённые НАСТОЯЩИЕ посты из того аудита (scripts/compare_detectors_live.py).

def test_detector_v2_real_vacancies_without_money():
    # без зарплаты и без @-контакта: роль в титульной зоне + структура = 3 маяка
    cpo = ("Chief Product Officer\nInternational iGaming, Кипр\n\n"
           "Обязанности:\n— Формировать и реализовывать продуктовую стратегию.")
    assert looks_like_vacancy(cpo)
    # бот-формат «CMO (Tier-3) | ID: 2653»: роль — аббревиатура, шапка-таблица
    bot_fmt = ("CMO (Tier-3) | ID: 2653\n\nCompany: NDA\nIndustry: iGaming\n"
               "Work mode: Remote\n\nDescription:\nИщем сильного CMO в продукт.")
    assert looks_like_vacancy(bot_fmt)
    # хэштеговый формат cryptoheadhunter: «Резюме в лс» — инструкция отклика,
    # НЕ соискатель (старый детектор ронял именно на этом)
    hashtags = ("#Вакансия #Operator #Remote #Удаленно\n\n"
                "Требуется Оператор по работе с долгами\n\n"
                "Обязанности:\nЗвонить клиентам. Резюме в лс: @hr")
    assert looks_like_vacancy(hashtags)
    # текстовая зарплата «по итогам собеседования» — весомый маяк (+2)
    compliance = ("Head of Compliance\n\nУдаленно, зарплата по итогам собеседования\n\n"
                  "Международная компания ищет главу комплаенса.")
    assert looks_like_vacancy(compliance)


def test_detector_v2_rejects_promo_and_fake_money():
    # НГ-поздравление: «переслали более 10 тысяч раз» — не зарплата вакансии;
    # в титульной зоне нет роли → гейт
    greeting = ("Дорогие читатели, мы поздравляем вас с наступающим Новым годом!\n\n"
                "Весь год команда агентства LENKEP помогала вам находить работу. "
                "Мы опубликовали в этом канале более 700 вакансий. Посты собрали "
                "1,9 млн просмотров, и их переслали более 10 тысяч раз.")
    assert not looks_like_vacancy(greeting)
    # реклама обменника: «покупка от 1 000 ₽» — лимиты обмена, не зарплата
    swap_ad = ("Найти работу в Web3 — полдела. Получить заработанное в рублях — "
               "уже отдельная история.\n\nВ нашей сфере уже никого не удивишь "
               "зарплатой в USDT.\nПокупка от 1 000 ₽, продажа от 3 000 ₽.\n"
               "Контакты: @swap")
    assert not looks_like_vacancy(swap_ad)
    # прайс РАЗМЕЩЕНИЯ: «#Вакансия 2500₽ (осталось: 7 постов)» — хэштег с ценой
    # не считается (живая жалоба владельца на мусор в конвейере)
    price_list = ("Внимание! Планируете закрыть значимые вакансии или начать "
                  "новую карьеру в 2027?\n\nВ новогодние праздники действуют "
                  "скидки на размещение постов!\n#Вакансия 2500₽ (осталось: 7 постов);\n"
                  "#Резюме 1500₽ (осталось: 10 постов).\nКонтакты: @Phenex_BH")
    assert not looks_like_vacancy(price_list)


def test_detector_v2_rejects_seekers_in_all_guises():
    # «Ищу новые возможности на позицию…» — живой соискатель из HRCPAgram,
    # старый детектор такое пропускал как вакансию
    seeker = ("AFFILIATE MANAGER | iGaming | GEO: Uzbekistan\n\n"
              "Всем привет! 👋 Ищу новые возможности на позицию Affiliate Manager "
              "в Gambling / Betting.\nБолее 3 лет опыта.")
    assert not looks_like_vacancy(seeker)
    # хэштег #резюме — заголовок резюме-постов cryptoheadhunter/gambling_vacancy
    resume_tag = ("#резюме\n\nCEO / COO / Deputy CEO\n\nОпыт:\n• 9+ лет.\n"
                  "• Вертикали — iGaming/ Sweepstakes/ Affiliate.")
    assert not looks_like_vacancy(resume_tag)


# ------------------------------------------------ отраслевые штампы (19.12)
# Посты-«бегущие строки» источников: «IGAMING | MIDDLE+ / SENIOR DATA
# ENGINEER» — индустрия до разделителя, должность после. Голый штамп
# отдельной строкой — тоже не название. Слово индустрии ВНУТРИ должности
# («BETTING TRADER») штампом не считается.

STAMP_POST = (
    "IGAMING | MIDDLE+ / SENIOR DATA ENGINEER\n"
    "Remote, Full-time; рассматривают кандидатов за пределами РФ.\n"
    "Продукт: аналитическая компания, платформа данных DataHub.\n"
    "Must Have: от 3 лет опыта, SQL, Kafka. Писать: @hr_stamp"
)


def test_industry_stamp_header_swaps_title_and_company():
    v = parse_vacancy_text(STAMP_POST)
    assert v.title == "MIDDLE+ / SENIOR DATA ENGINEER"   # должность, не «IGAMING»
    assert v.company == ""                # штамп — не компания
    assert "IGAMING" not in v.description  # строка-шапка ушла целиком
    assert v.grade == "Senior"


def test_bare_stamp_first_line_is_not_a_title():
    v = parse_vacancy_text(
        "BETTING\n"
        "Sports Trader\n"
        "Удалённо, контроль линии в лайве. Писать: @hr_b"
    )
    assert v.title == "Sports Trader"
    assert "BETTING" not in v.title
    assert "BETTING" not in v.description


def test_industry_word_inside_title_is_not_a_stamp():
    # слово индустрии внутри настоящей должности — не штамп, не трогаем
    v = parse_vacancy_text("BETTING TRADER\nКонтроль линии в лайве. Писать: @hr_t")
    assert v.title == "BETTING TRADER"
    v2 = parse_vacancy_text(
        "Affiliate Manager (Betting & Casino)\nОпыт от года. Писать: @hr_a")
    assert v2.title == "Affiliate Manager (Betting & Casino)"


def test_long_first_line_cut_at_word_boundary():
    # длинная первая строка: старый [:60] резал посреди слова («…Hunter) в
    # меж» — огрызок «международную»); теперь по границе слова и без
    # висячего предлога
    line = ("Ищем Business Development Manager (B2B Sales / Hunter) в "
            "международную FinTech-компанию с офисом в Лимасоле")
    v = parse_vacancy_text(line + "\nОбязанности: продажи B2B.\nПисать: @hr_long")
    assert v.title == "Ищем Business Development Manager (B2B Sales / Hunter)"


# ------------------------------------------- метки фактов (28.12)
# Жалоба владельца: «не всегда из тела вакансии достаётся всё нужное —
# Формат, ЗП, занятость и т.д.» Метки «ЗП: …», «Формат: …», «Занятость: …»,
# «Рекрутер: @hr» теперь уходят в ПОЛЯ карточки, а строки — из описания.

def test_salary_format_employment_labels_become_fields():
    v = parse_vacancy_text(
        "Media Buyer\n"
        "ЗП: Обсуждаемо\n"
        "Формат: Remote\n"
        "Занятость: Full-time\n"
        "Обязанности:\n"
        "— Лить трафик на гемблинг-офферы\n"
        "Рекрутер: @hr_label\n"
    )
    assert v.salary == "Обсуждаемо"
    assert v.work_format == "Remote"
    assert v.employment_type == "Full-time"
    # строки-метки ушли из описания в поля
    assert "ЗП:" not in v.description and "Формат:" not in v.description
    assert "Занятость:" not in v.description
    assert "Рекрутер:" not in v.description
    # содержательное — на месте
    assert "Лить трафик" in v.description
    # контакт из «Рекрутер: …» собран как обычно
    assert any(c.value == "hr_label" for c in v.contacts)


def test_textual_salary_phrase_from_body():
    # «Компенсация по итогам интервью» — ЗП без числа, как в карточке
    # CRM MANAGER из жалобы владельца 28.12
    v = parse_vacancy_text(
        "CRM MANAGER\n"
        "Remote, Full-time | Компенсация по итогам интервью\n"
        "Ищем CRM-менеджера в iGaming-проект, комьюнити и удержание игроков.\n"
        "Писать: @hr_crm\n"
    )
    assert v.salary == "Компенсация по итогам интервью"
    assert v.work_format == "Remote" and v.employment_type == "Full-time"
    assert "Ищем CRM-менеджера" in v.description
    # payload хранит сырой текст (дедуп-хэш/категории), а рендер вычищает
    # строку-дубль — в КАРТОЧКЕ факта не видно дважды
    from app.cards import render_classic_html
    assert "Remote, Full-time | Компенсация" not in render_classic_html(v)
    assert "Компенсация по итогам интервью" in render_classic_html(v)


def test_numeric_salary_label_parsed_canonically():
    v = parse_vacancy_text(
        "QA Engineer\nЗП: 3-5k$\nТесты, автотесты. Писать: @hr_qa\n"
    )
    assert v.salary == "3 000 – 5 000 $"   # канонический вид, не сырая метка
    assert "ЗП" not in v.description


def test_contact_label_without_mention_keeps_line():
    # «Писать: в личку» без упоминания — строку не теряем
    v = parse_vacancy_text(
        "Support Agent\nЗанятость: part-time\nПисать: в личку канала\nОтклик: @hr_s\n"
    )
    assert v.employment_type == "Part-time"
    assert "в личку канала" in v.description
    assert "Занятость" not in v.description
    assert any(c.value == "hr_s" for c in v.contacts)


def test_employment_label_wins_over_body_scan():
    v = parse_vacancy_text(
        "Trader\nЗанятость: Contract\nФормат работы: гибрид\nДежурства 5/2. Писать: @hr_w\n"
    )
    assert v.employment_type == "Contract"
    assert v.work_format == "Hybrid"
    assert "Дежурства 5/2" in v.description
