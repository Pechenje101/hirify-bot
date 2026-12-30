"""Парсер свободного текста вакансии → Vacancy (команда /card).

Задача: юзер присылает текст вакансии — как угодно отформатированный (скопипащенный
с сайта, из канала, из письма) — а мы превращаем его в объект Vacancy, из которого
существующие рендеры карточек (пузырь / rich / классика) сразу собирают красивый вид.

Что распознаём (жадно, но консервативно — «лучше не найти, чем найти лишнее»):
- заголовок: первая строка (или «Должность: …» / «Position: …»), при разделителях
  « | », « — », « – », « @ » правая часть идёт в компанию;
- зарплата: диапазоны и «от/до», валюты ($ USD USDT USDC ₽ RUB EUR UAH), суффиксы
  k/к/тыс («3-5k$», «от 150к», «100 000 ₽/мес», «$25/час»), период (/мес, /час…);
  плюс ТЕКСТОВЫЕ формулировки — «Компенсация по итогам интервью», «ЗП: Обсуждаемо»,
  «зарплата по итогам собеседования» (правка 28.12: раньше такая ЗП оставалась
  жить только внутри описания и терялась при вычистке дублей);
- формат работы: удалёнка/гибрид/офис (переиспользуем detect_work_format),
  в т.ч. из меток «Формат: …» / «Work mode: …»;
- занятость: full-time / part-time / контракт / стажировка, в т.ч. из «Занятость: …»;
- грейд: Junior / Middle / Senior / Lead / Principal (латиница и кириллица);
- локация: строки «Локация: …» / «Location: …» / «📍 …»;
- скиллы: словарь ~90 популярных технологий (крипто/web3 + общий IT) + хэштеги;
- Telegram-контакты: @упоминания, t.me/ссылки, tg://user?id=, tg://resolve
  (регекспы и блок-листы переиспользуются из app/parsing.py).

Карточка не попадает в БД мониторинга (jobs) — это разовый рендер, дедуп
не нужен. job_id детерминированно выводится из хэша текста и живёт в диапазоне
700 000 000+, куда id реальных вакансий hirify (сейчас ~1,4 млн) не достают.
"""
from __future__ import annotations

import re
import zlib
from datetime import date

from .parsing import (
    EMPLOYMENT_TOKENS,
    MENTION_BLOCKLIST,
    MENTION_RE,
    TELEGRAM_LINK_RE,
    TG_RESOLVE_RE,
    TG_SERVICE_PATHS,
    TG_USER_RE,
    TGContact,
    Vacancy,
    clip_title,
    detect_work_format,
    is_counter_line as _is_counter_line,
    is_industry_stamp,
    list_items_after as _list_items_after,
    looks_like_position,
    text_salary,
)

# ---------------------------------------------------------------- числa

# Число с разделителями тысяч (3 500 / 3,500 / 3.500) или десятичной дробью (3.5)
_NUM = r"(?:\d{1,3}(?:[.,\u00a0\s]\d{3})+|\d+(?:[.,]\d+)?)"
_CUR = r"(?:usdt|usdc|usd|dollar\w*|uah|грн\w*|руб\w*|rsd|\$|₽|€|£)"

# «3-5k$», «$3000–5000», «от 150к», «до 200к руб», «100 000 ₽/мес», «$25/час»
SALARY_RE = re.compile(
    rf"""(?ix)
    (?:
        (?P<pre_cur>{_CUR})\s*
        (?P<lo1>{_NUM})
        (?:\s*(?:[–—-]|\sдо\s|\sto\s)\s*(?P<hi1>{_NUM}))?
        (?:\s*(?P<k1>к|k|тыс\w*))?
      |
        (?P<from>(?:от|до|up\s+to)\s+)?
        (?P<lo2>{_NUM})
        (?:\s*(?:[–—-]|\sдо\s|\sto\s)\s*(?P<hi2>{_NUM}))?
        (?:\s*(?P<k2>к|k|тыс\w*))?
        (?:\s*(?P<plus>\+))?
        \s*
        (?P<post_cur>{_CUR})?
    )
    (?:\s*(?P<unit>в\s+час|/час\w*|за\s+час|в\s+месяц|/мес\w*|/month\w*|per\s+month|monthly
        |в\s+нед\w*|/нед\w*|per\s+week|weekly|в\s+год|/год\w*|per\s+year
        |/hour\w*|per\s+hour|hourly))?
    """,
)

# Валюты к каноничному виду (как в карточках мониторинга: «4 500 – 6 500 USD/мес»)
_CURRENCY_MAP = {
    "$": "$", "dollar": "$", "dollars": "$",
    "usd": "USD", "usdt": "USDT", "usdc": "USDC",
    "₽": "₽", "rub": "₽", "руб": "₽",
    "€": "EUR", "eur": "EUR",
    "uah": "UAH", "грн": "UAH",
    "rsd": "RSD", "£": "GBP",
}
_UNIT_MAP = {
    "/мес": "/мес", "в месяц": "/мес", "/month": "/мес", "per month": "/мес", "monthly": "/мес",
    "/час": "/час", "в час": "/час", "за час": "/час", "/hour": "/час", "per hour": "/час", "hourly": "/час",
    "/нед": "/нед", "в неделю": "/нед", "в нед": "/нед", "/week": "/нед", "per week": "/нед", "weekly": "/нед",
    "/год": "/год", "в год": "/год", "/year": "/год", "per year": "/год",
}


def _to_number(raw: str) -> float:
    """«3 500»/«3,500»/«3.500» → 3500 (группы по 3 — тысячи); «3.5» → 3.5."""
    s = raw.replace("\u00a0", "").replace(" ", "").strip()
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", s):
        return float(s.replace(",", "").replace(".", ""))
    if "," in s and "." in s:
        s = s.replace(",", "")  # «1,000.00»
    return float(s.replace(",", ".") or 0)


def _fmt(n: float) -> str:
    return f"{int(round(n)):,}".replace(",", " ")


def _currency_of(cur: str) -> str:
    """Каноничное обозначение: «rub»→₽, «рублей»→₽, «usdt»→USDT (не «USD!»).

    Проверяем по самому длинному совпадающему префиксу, иначе «usdt»
    застревал бы на ключе «usd».
    """
    c = (cur or "").lower().strip()
    if not c:
        return ""
    for key in sorted(_CURRENCY_MAP, key=len, reverse=True):
        if c.startswith(key):
            return _CURRENCY_MAP[key]
    return c.upper()


def parse_salary(text: str) -> str:
    """Первая РАСПОЗНАННАЯ зарплата в тексте, в стиле карточек («3 000 – 5 000 $/мес»).

    Пустая строка = не нашли. Консервативно: без валюты и суффикса k/к не считаем
    числом зарплаты — иначе поймали бы любой год («от 3 лет опыта») или версию.
    Поэтому проходим по ВСЕМ совпадениям, пока не найдём квалифицирующее.
    """
    for m in SALARY_RE.finditer(text):
        g = m.groupdict()
        cur_raw = g.get("pre_cur") or g.get("post_cur") or ""
        k = (g.get("k1") or g.get("k2") or "")
        lo_raw, hi_raw = g.get("lo1") or g.get("lo2"), g.get("hi1") or g.get("hi2")
        if (not lo_raw and not hi_raw) or (not cur_raw and not k):
            continue  # не похоже на зарплату — пробуем следующее совпадение

        def val(raw: str | None) -> float | None:
            if raw is None:
                return None
            n = _to_number(raw)
            if k:
                n *= 1000
            return n

        lo, hi = val(lo_raw), val(hi_raw)
        # «к» без валюты в русском тексте почти всегда рубли, латинское k — доллары
        if not cur_raw and k:
            cur_raw = "₽" if k.lower().startswith("к") or k.lower().startswith("тыс") else "$"

        def unit() -> str:
            u = (g.get("unit") or "").lower().strip()
            for key, canon in _UNIT_MAP.items():
                if u.startswith(key):
                    return canon
            return ""

        cur_s = _currency_of(cur_raw)
        from_kw = (g.get("from") or "").strip().lower()
        if lo and hi:
            return f"{_fmt(lo)} – {_fmt(hi)} {cur_s}{unit()}".replace(" /", "/").strip()
        if from_kw in ("до", "up to"):
            return f"до {_fmt(hi or lo)} {cur_s}{unit()}".replace(" /", "/").strip()
        prefix = "от" if (from_kw or g.get("plus")) else ""
        n = lo if lo is not None else hi
        if n is None:
            continue
        return f"{prefix}{' ' if prefix else ''}{_fmt(n)} {cur_s}{unit()}".replace(" /", "/").strip()
    return ""


# ---------------------------------------------------------------- заголовок

# Явные метки строк «Поля: значение» — вытаскиваем значение, строку убираем из описания.
# 28.12: не всегда из тела вакансии достаётся всё нужное (формат, ЗП, занятость) —
# теперь и ЭТИ поля разбираются из меток: «ЗП: Обсуждаемо», «Формат: Remote»,
# «Занятость: Full-time», «Рекрутер: @hr» (жалоба владельца на карточку CRM MANAGER,
# где ЗП «Компенсация по итогам интервью» осталась жить только внутри описания).
_LABEL_RE = {
    "title": re.compile(r"(?i)^\s*(?:должность|позиция|вакансия|title|position|role)\s*[::]\s*(.+)$"),
    "company": re.compile(r"(?i)^\s*(?:компания|работодатель|company|employer|от\s+компании)\s*[::]\s*(.+)$"),
    "location": re.compile(r"(?i)^\s*(?:📍|🌍|🗺)?\s*(?:локация|город|место|location|city|place)\s*[::]\s*(.+)$"),
    "salary": re.compile(
        r"(?i)^\s*(?:зп|зарплат\w*|зарплатная\s+вилка|вилка|компенсац\w+|оплата(?:\s+труда)?|salary|pay)"
        r"\s*[::]\s*(.+)$"),
    "format": re.compile(
        r"(?i)^\s*(?:формат(?:\s+(?:работы|труда))?|work\s+mode|work\s+format)\s*[::]\s*(.+)$"),
    "employment": re.compile(
        r"(?i)^\s*(?:занятость|тип\s+занятости|employment(?:\s+type)?)\s*[::]\s*(.+)$"),
    # контакт: строку убираем, только если в значении есть упоминание/ссылка —
    # иначе «Писать: в личку» теряет текст, не дав ничего взамен
    "contact": re.compile(
        r"(?i)^\s*(?:рекрутер|кадровик|hr|контакт\w*|contact|кому\s+писать|куда\s+писать|"
        r"отклик\w*|связ[ьъ]|писать|резюме|cv)\s*[::]\s*(.+)$"),
}
# «в компанию X» / «от компании X» прямо в тексте
_COMPANY_INLINE_RE = re.compile(r"(?i)(?:в|от)\s+компани[июя]\s+([A-Za-zА-Яа-яЁё0-9&.\- ]{2,40})")
_HEADER_SPLIT_RE = re.compile(r"\s*(?:\||@|—|–|·)\s*")

_TITLE_STOP_RE = re.compile(  # правая часть сплита не похожа на компанию — не берём её
    r"(?i)\d|remote|удал|офис|гибрид|hybrid| onsite|зарплат|salary|удалённ"
)

# Маркдаун-заголовок первой строки: «**Название** остальной текст» / «# Название» —
# жирная часть семантически и есть должность, остальное строкой описания
_MD_TITLE_RE = re.compile(r"^(?:\*{2}(?P<b>[^*]+?)\*{2}|#{1,4}\s+(?P<h>.+?))\s*(?P<rest>.*)$")

# Служебные строки каналов-источников («2696 #Вакансия #теги», «#Резюме …»,
# «#media_buyer») распознаёт parsing.is_counter_line — общая логика с
# ремонтом старых payload'ов (repair_counter_title) и clean_title.


def _is_header_like(line: str) -> bool:
    """Похоже ли на заголовок: короткая строка без знаков конца предложения."""
    s = line.strip()
    return 0 < len(s) <= 90 and not re.search(r"[.!?](\s|$)", s[:-1] or s)


def _split_title_company(header: str) -> tuple[str, str]:
    """«Senior Solidity | ChainX Labs» → («Senior Solidity», «ChainX Labs»).

    Бегущие строки источников: «IGAMING | MIDDLE+ / SENIOR DATA ENGINEER» —
    слева отраслевой штамп, справа должность: части меняем местами, штамп
    не компания и не должность (правка 19.12, жалоба владельца витрины).
    """
    parts = [p.strip() for p in _HEADER_SPLIT_RE.split(header) if p.strip()]
    if len(parts) >= 2 and not _TITLE_STOP_RE.search(parts[1]) and len(parts[1]) <= 40:
        if is_industry_stamp(parts[0]) and looks_like_position(parts[1]):
            return parts[1], ""
        return parts[0], parts[1]
    return header, ""


# ---------------------------------------------------------------- грейд/занятость

# Грейд — как раньше; занятость — общими EMPLOYMENT_TOKENS из parsing
_GRADE_TOKENS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)\b(?:principal|head\s+of)\b"), "Principal"),
    (re.compile(r"(?i)\blead\b|\b(?:тех)?лид\w*\b"), "Lead"),
    (re.compile(r"(?i)\b(?:senior|sen\b|сень\w*|синь\w*)\b"), "Senior"),
    (re.compile(r"(?i)\b(?:middle|mid\b|мид\w*)\b"), "Middle"),
    (re.compile(r"(?i)\b(?:junior|jun\b|джун\w*|intern|стаж[её]р\w*|trainee)\b"), "Junior"),
]

# ---------------------------------------------------------------- скиллы

# Словарь распознаваемых технологий: матчим по границе слова, без регистра.
_SKILLS: list[str] = [
    # крипто / web3
    "solidity", "vyper", "rust", "golang", "foundry", "hardhat", "forge",
    "ethers.js", "web3.js", "viem", "evm", "svm", "anchor", "solana", "polygon",
    "arbitrum", "optimism", "base", "defi", "dao", "nft", "dex", "cex",
    "chainlink", "uniswap", "aave", "metamask", "tron", "ton", "near protocol",
    "cosmos", "substrate", "polkadot", "move", "sui", "zk", "zk-rollup",
    "layer 2", "l2", "restaking", "staking", "liquid restaking", "memecoin",
    "trading", "market making", "quant", "smart contracts", "audit", "tokenomics",
    # языки и фреймворки
    "python", "javascript", "typescript", "react", "vue", "next.js", "node.js",
    "nestjs", "express", "fastapi", "django", "flask", "php", "laravel",
    "java", "kotlin", "swift", "flutter", "react native", "c#", "c++", "go",
    # данные и инфра
    "postgres", "postgresql", "mysql", "mongodb", "redis", "kafka", "rabbitmq",
    "grpc", "graphql", "docker", "kubernetes", "terraform", "aws", "gcp",
    "azure", "ci/cd", "linux", "bash", "nginx",
    # прочее
    "devops", "sre", "qa", "automation", "selenium", "playwright", "cypress",
    "ml", "pytorch", "tensorflow", "figma", "css", "html", "unity", "unreal",
    "godot", "gamedev", "analytics", "bi", "tableau", "power bi", "sql",
]
_SKILL_RE = {s: re.compile(rf"(?i)(?<![\w#+]){re.escape(s)}(?![\w#+])") for s in _SKILLS}
_HASHTAG_RE = re.compile(r"(?<!\w)#([a-zA-Zа-яА-ЯёЁ][\w-]{1,30})")


def _extract_skills(text: str, title: str) -> list[str]:
    """Найденные в тексте технологии (в порядке появления) + хэштеги. ≤10 штук."""
    found: list[tuple[int, str]] = []
    for skill, rx in _SKILL_RE.items():
        m = rx.search(title)
        if not m:
            m = rx.search(text)
        if m:
            found.append((m.start(), skill))
    for m in _HASHTAG_RE.finditer(text):
        tag = m.group(1)
        if len(tag) >= 3 and tag.lower() not in {"вакансия", "работа", "job", "hiring"}:
            found.append((m.start(), tag))
    found.sort(key=lambda p: p[0])
    out: list[str] = []
    seen: set[str] = set()
    for _, s in found:
        k = s.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= 10:
            break
    return out


# ---------------------------------------------------------------- контакты


def _collect_contacts(text: str) -> list[TGContact]:
    """TG-контакты из текста: t.me/ссылки, tg://…, @упоминания.

    Блок-листы те же, что у парсера страниц (служебные пути, кодовые имена,
    промо-каналы hirify). Порядок приоритета: ссылки → упоминания.
    """
    contacts: list[TGContact] = []
    seen: set[str] = set()

    def _add(c: TGContact) -> None:
        key = f"{c.kind}:{c.value.lower()}"
        if key in seen:
            return
        seen.add(key)
        contacts.append(c)

    for m in TG_RESOLVE_RE.finditer(text):
        u = m.group(1).strip().lstrip("@")
        if u.lower() in MENTION_BLOCKLIST:
            continue
        _add(TGContact("username", u, f"@{u}", f"https://t.me/{u}", "body"))

    for m in TG_USER_RE.finditer(text):
        uid = m.group(1)
        _add(TGContact("user_id", uid, f"tg://user?id={uid}", f"tg://user?id={uid}", "body"))

    for m in TELEGRAM_LINK_RE.finditer(text):
        username = m.group(1).strip().lstrip("@")
        rest = (m.group(2) or "").strip()
        low = username.lower()
        if low in TG_SERVICE_PATHS or low in MENTION_BLOCKLIST or username.startswith("+"):
            continue
        if rest:  # t.me/channel/123 — пост в канале
            _add(TGContact("channel", username + rest, f"{username}{rest}",
                           f"https://t.me/{username}{rest}", "body"))
        else:
            _add(TGContact("username", username, f"@{username}", f"https://t.me/{username}", "body"))

    for m in MENTION_RE.finditer(text):
        u = m.group(1).strip().lstrip("@")
        low = u.lower()
        if low in MENTION_BLOCKLIST or low in TG_SERVICE_PATHS or len(u) < 4:
            continue
        _add(TGContact("username", u, f"@{u}", f"https://t.me/{u}", "mention"))

    return contacts


# ---------------------------------------------------------------- сборка


def _clean_lines(text: str) -> list[str]:
    """Построчная чистка: маркдаун-жирность (**…**, __…__) и хвостовые пробелы."""
    out: list[str] = []
    for ln in text.splitlines():
        ln = re.sub(r"\*{1,2}(.+?)\*{1,2}", r"\1", ln)  # *жирный* / **жирный**
        # _курсив_ — только обрамлённый пробелами, иначе съедали бы подчёркивания
        # в @юзернеймах и t.me-ссылках (@chainx_hr → @chainxhr)
        ln = re.sub(r"(?<=\s)_{1,2}(\S(?:[^_]*?\S)?)_{1,2}(?=\s|$)", r"\1", ln)
        ln = ln.rstrip()
        if ln or (out and out[-1] != ""):
            out.append(ln)
    while out and out[-1] == "":
        out.pop()
    return out


def parse_vacancy_text(
    text: str,
    *,
    date_posted: str = "",
    feed_key: str = "manual",
    feed_label: str = "",
) -> Vacancy:
    """Собирает Vacancy из произвольного текста вакансии.

    date_posted/feed_key/feed_label — для источников мониторинга (ТГ-каналы):
    дата публикации поста и метка раздела, чтобы рассылка подписчиков
    вела себя как у вакансий hirify. По умолчанию label пуст: карточка
    из своего текста не подписывается «из вашего текста» — в шапке
    остаётся только компания (решение владельца 13.11).

    Гарантии: никогда не бросает исключение по содержимому; минимум, который
    возвращаем всегда — описание (исходный текст) и title из первой строки.
    """
    lines = _clean_lines(text)
    body = "\n".join(lines)
    title, company, location = "", "", ""
    labeled_salary = labeled_format = labeled_employment = ""
    desc_lines = list(lines)

    # 1) явные метки («Должность: …», «Компания: …», «Локация: …», «ЗП: …»,
    #    «Формат: …», «Занятость: …», «Рекрутер: @hr») — строка уходит из описания
    #    в ПОЛЕ карточки: важная инфа живёт под заголовком, а не в теле (28.12)
    for key, rx in _LABEL_RE.items():
        for i, ln in enumerate(desc_lines):
            m = rx.match(ln)
            if not m:
                continue
            val = (m.group(1) or "").strip()
            if key == "contact" and not re.search(r"@[\w]|t\.me|tg://|https?://", val):
                continue  # без упоминания/ссылки строку не теряем («Писать: в личку»)
            val = clip_title(val, 60)
            if key == "title" and not title:
                title = val
            elif key == "company" and not company:
                company = val
            elif key == "location" and not location:
                location = val
            elif key == "salary" and not labeled_salary:
                labeled_salary = val
            elif key == "format" and not labeled_format:
                labeled_format = val
            elif key == "employment" and not labeled_employment:
                labeled_employment = val
            desc_lines[i] = ""  # consumed
            break

    # 2) маркдаун-заголовок в ИСХОДНОЙ первой строке («**Название** …» / «# Название»):
    #    чистка маркдауна уже сняла звёздочки, поэтому смотрим сырое начало текста
    if not title:
        first_raw = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        m = _MD_TITLE_RE.match(first_raw)
        if m:
            title = clip_title(m.group("b") or m.group("h") or "", 90)
            rest = (m.group("rest") or "").strip()
            # «**Название** в команду» → в описании остаётся «в команду»
            for i, ln in enumerate(desc_lines):
                if ln.strip():
                    desc_lines[i] = rest
                    break

    # 2б) заголовок из первой СОДЕРЖАТЕЛЬНОЙ строки (если ещё нет), сплит на компанию.
    # Служебные счётчики канала («2696 #Вакансия #теги») пропускаем: номер — не
    # название, должность живёт на следующей строке; из описания строку-счётчик
    # тоже убираем — она шумит в тизере, а теги и так уезжают чипами навыков.
    if not title and desc_lines:
        for i, ln in enumerate(desc_lines):
            if not ln.strip():
                continue
            if _is_counter_line(ln):
                desc_lines[i] = ""
                continue
            # голый отраслевой штамп отдельной строкой («IGAMING») — не
            # название: должность живёт на следующей строке (правка 19.12)
            if is_industry_stamp(ln):
                desc_lines[i] = ""
                continue
            if _is_header_like(ln):
                t, c = _split_title_company(ln)
                title, company = t or title, c or company
                desc_lines[i] = ""
                # подводка к списку должностей («Требуются:») сама по себе пуста —
                # дополняем заголовок первыми пунктами списка из описания
                if title.endswith(":"):
                    extra = _list_items_after(desc_lines, i + 1)
                    if extra:
                        title = title.rstrip(": ") + ": " + extra
            break  # первая содержательная строка — кандидат на заголовок

    # 3) «в компанию X» / «от компании X» внутри текста
    if not company:
        m = _COMPANY_INLINE_RE.search(body)
        if m:
            company = m.group(1).strip().rstrip(",.")[:40]

    if not title:
        # фолбэк: первые слова первой содержательной строки — счётчики, штампы
        # и прочую служебную шелуху пропускаем, чтобы карточка не называлась
        # «2696» или «IGAMING»
        first = next(
            (ln for ln in lines
             if ln.strip() and not _is_counter_line(ln)
             and not is_industry_stamp(ln)), "")
        # обрезка по границе слова: «…Hunter) в меж» (огрызок «международную»)
        # в шапке карточки выглядит обрывом посреди слова
        title = clip_title(first, 60) or "Вакансия"

    # 4) зарплата / формат / грейд / занятость / скиллы / контакты.
    #    ЗП — каскад: числовой парсер по МЕТКЕ («ЗП: 3-5k$» → канонично) →
    #    значение метки как есть («ЗП: Обсуждаемо») → числовой парсер по всему
    #    тексту → текстовая фраза («Компенсация по итогам интервью»)
    salary = (parse_salary(labeled_salary) or labeled_salary
              or parse_salary(body) or text_salary(body))
    work_format = detect_work_format(labeled_format) or detect_work_format(body)
    grade = ""
    for rx, canon in _GRADE_TOKENS:
        if rx.search(title) or rx.search(body[:200]):
            grade = canon
            break
    employment = ""
    for rx, canon in EMPLOYMENT_TOKENS:
        if labeled_employment and rx.search(labeled_employment):
            employment = canon
            break
    if not employment:
        for rx, canon in EMPLOYMENT_TOKENS:
            if rx.search(body):
                employment = canon
                break
    skills = _extract_skills(body, title)
    contacts = _collect_contacts(body)

    description = "\n".join(desc_lines).strip()
    if not description:  # текст целиком ушёл в поля — карточке нужно хоть что-то
        description = body.strip()

    digest = zlib.crc32(body.encode("utf-8")) & 0xFFFFFFF  # < 268 млн
    return Vacancy(
        job_id=700_000_000 + digest,  # далеко от реальных id hirify (~1,4 млн)
        slug="card-from-text",
        url="",  # источника-страницы нет; рендеры его не требуют
        title=clip_title(title, 90),
        company=company.strip()[:40],
        salary=salary,
        work_format=work_format,
        employment_type=employment,
        grade=grade,
        location=location,
        skills=skills,
        description=description,
        date_posted=(date_posted or date.today().isoformat()),  # футер «опубликовано DD.MM.YYYY»
        contacts=contacts,
        feed_key=feed_key,
        feed_label=feed_label,
    )


# ---------------------------------------------------------------- авто-детект

# Текст вакансии отличается от обычной болтовни: должность, деньги, контакт,
# требования. Голая длина — не признак (жалоба бывает длинной), поэтому
# считаем «маяки» и требуем минимум три. Весомые (зарплата, TG-контакт,
# «требуется/ищем», хэштег #Вакансия, секция «Обязанности») дают по 2.
#
# Переработка 30.12 по живому аудиту постов 20 каналов-источников (61
# размеченный пост): у старого детектора на реальных данных оказалась СИСТЕМНАЯ
# слепота и дырка на промо. Причины и лекарства:
#
# 1) ЛОЖНЫЕ ПРОПУСКИ — вакансии без зарплаты и без @-контакта в тексте
#    (Web Developer в Alfaleads, CPO на Кипре, Head of Compliance, банк-посты
#    fintech_vacancy, бот-формат igaming_work «Head of Sales | ID: …»,
#    хэштеговые #Вакансия-посты cryptoheadhunter/workingincrypto) набирали
#    1-2 маяка из 3 и гибли. Лекарства: новые весомые маяки (hiring-глаголы,
#    хэштег вакансии, секция структуры) + расширенный словарь ролей
#    (head/officer/buyer/smm/оператор/трейдер/супервайзер…).
# 2) ЛОЖНЫЕ СРАБАТЫВАНИЯ — НГ-поздравление («переслали более 10 тысяч раз»
#    = зарплата+2), реклама обменника («покупка от 1 000 ₽» = зарплата,
#    «Контакты: @x» = контакт), прайс размещения («#Вакансия 2500₽» =
#    зарплата). Лекарство: ТИТУЛЬНЫЙ ГЕЙТ — вакансия всегда называет
#    роль/позицию в первых строках («Chief Product Officer», «Требуется…»,
#    «#Вакансия #…», «Должность:»); поздравление/реклама/прайс — нет. Гейт
#    отсекает их до подсчёта денег, плюс анти-промо-минусы (промокод/скидка/
#    «наш второй канал»…) штафуют зашедшие.
# 3) СОИСКАТЕЛИ — «Ищу новые возможности на позицию Affiliate Manager»
#    проскальзывала (персона «ищу» не покрывалась), а честные «Резюме: @hr»
#    внутри НАСТОЯЩИХ вакансий наоборот убивались («резюме в лс» = считалось
#    соискателем). Лекарство: паттерн «ищу…» расширен, «резюме в/ниже» и
#    «своё резюме» из соискателей СНЯТЫ (это инструкции отклика), добавлен
#    хэштег #Резюме/#CV.
_ROLE_WORDS = re.compile(
    r"(?i)\b(?:"
    r"engineers?|developers?|managers?|designers?|analysts?|architects?|consultants?|"
    r"specialists?|administrators?|coordinators?|recruiters?|mentors?|"
    r"qa|devops|sre|interns?|juniors?|middles?|seniors?|leads?|principals?|"
    r"heads?|officers?|buyers?|smm|traders?|operators?|counsels?|"
    r"accountants?|agents?|farmers?|"
    r"маркетолог|байер|фармер|"
    r"инженер|разработчик|менеджер|дизайнер|аналитик|архитектор|специалист|"
    r"администратор|координатор|консультант|наставник|рекрутер|директор|"
    r"руководитель|супервайзер|бухгалтер|оператор|трейдер|агент|"
    r"должность|positions?"
    r")\b"
)
# Английские роли — с множественным (живой пост «GPM | FARM SPECIALISTS» —
# найм целой команды фармеров); iGaming-роли байер/фармер/медиабаинг — из
# живых постов (FB Farmer, MEDIA BUYER, TikTok Farmer).
# «ваканс(ия|ции)» из ролей УБРАНА (30.12): слово живёт в промо и новостях
# («Планируете закрыть значимые вакансии?», «ЕЩЕ БОЛЬШЕ ВАКАНСИЙ ДЛЯ ВАС») —
# и как раз пропускало мусор. Сильный сигнал вакансии — hiring-глагол или
# хэштег #Вакансия (см. ниже), а не упоминание слова «вакансия».

# КТО НАНИМАЕТ: глаголы найма — сильный маяк (+2). В новостях о сокращениях
# («сократила штат трейдеров») их нет; в промо каналов («мы каждый день ищем
# специалистов») есть — но таких добивает титульный гейт.
_HIRING_WORDS = re.compile(
    r"(?i)\b(?:требуется|требуются|ищем|ищет|ищут|нанимаем|"
    r"в\s+поиске\s+(?:специалиста|кандидата|сотрудника|менеджера|инженера)|"
    r"(?:we\s+are|we're)\s+looking\s+for|looking\s+for|"
    r"вакансия\s*:|открыт[аоы]\s+(?:позиция|вакансия))\b"
)
# Хэштег вакансии (cryptoheadhunter/workingincrypto ставят в заголовке):
# «#Вакансия #Collection #Operator…». Хэштег с ЦЕНОЙ («#Вакансия 2500₽»,
# «осталось: 7 постов») — это прайс РАЗМЕЩЕНИЯ, не вакансия — не считается.
_VAC_TAG_RE = re.compile(r"(?i)#(?:ваканси[ея]|vacancy|job|hiring)\b")
# Секция структуры — скелет поста-вакансии (+2): «Обязанности/Требования/
# Задачи/Условия работы» вживую не встречаются ни в поздравлениях, ни в прайсах.
# Двоеточие НЕ требуется: живые посты пишут «Задачи» отдельной строкой
# (SBI Bank: «Задачи\nРуководить…») и «Чем предстоит заниматься» (Инбанк).
_STRUCTURE_WORDS = re.compile(
    r"(?i)(обязанности|обязан(?:\s|$|:)|responsib|требования|requirements|"
    r"задачи|duties|условия\s+работы|"
    r"чем\s+(?:предстоит|будете)\s+занимат|что\s+вы\s+будете\s+делать|what\s+you'?ll\s+do)"
)
_FORMAT_WORDS = re.compile(
    r"(?i)(удал[её]нн|гибрид|офис|remote|hybrid|onsite|on-site|work\s+from\s+anywhere)"
)
_LABEL_WORDS = re.compile(
    r"(?i)(должность|position|компани[ия]|company|зарплата|salary|вилка|зп\b|"
    r"доход|опыт\s|experience|стек|stack|навыки|условия|"
    r"оформление|график|занятость|"
    r"work\s*mode|employment|description|описание|industry|grade|грейд)"
)
# «обязанности/требования» из слабых меток переехали в структуру (+2).
# Анти-промо минусы: прайсы, промокоды, вебинары, самореклама каналов.
# Каждый DISTINCT маркер −2 (floor 0): прайс с промокодом и скидкой −4.
_AD_WORDS = re.compile(
    r"(?i)(промокод|промо-?код|скидк\w*|купон|вебинар|мастеркласс|мастер-класс|"
    r"трансляци|запишись|зарегистрируйся|подпишись|подписывайтесь|"
    r"наш\w*\s+канал\w*|покупк\w*\s+от|прода[её]тся\s+размещени|"
    r"ищем\s+партн[её]ров)"
)
# 30.12, чистка ложных штрафов по живым постам: «партнёрства» — легитимное
# содержание Affiliate-обязанностей (iGamingoffice «Affiliate партнерства» —
# настоящая вакансия), «второй канал» — футер-промо внутри настоящей
# вакансии; оба вычитали −4 и губили пост с 6 маяками. Достаточно узкого
# «ищем партнёров» (партнёрство-оффер partnerkin: «GROWTH PARTNER — ищем
# партнёров с действующими проектами» — не найм).
# Соискатель описывает СЕБЯ, а не вакансию: «ищу работу», «в поиске работы» —
# не карточка, а просьба. Срабатывание на такое — главный ложный сигнал.
# 30.12: «резюме в/ниже» и «моё/своё резюме» СНЯТЫ — в живых вакансиях это
# инструкция отклика («Резюме: @hr», «резюме в лс», «присылайте своё резюме»),
# они губили настоящие посты. Добавлены: «ищу новые возможности/предложения»
# (живой соискатель из HRCPAgram) и хэштег #Резюме/#CV (заголовок резюме-постов
# cryptoheadhunter — живой пример #6255).
_SEEKER_WORDS = re.compile(
    r"(?i)(?:\b(?:ищу\s+(?:новые\s+)?(?:возможности|предложения|работу|вакансию|проект|позицию)|"
    r"в\s+поиске\s+работы|рассматриваю\s+(?:вакансии|предложения)|"
    r"my\s+(?:cv|resume)|open\s+to\s+work)\b"
    r"|#(?:резюме|cv|resume)\b|\bо\s+себе\s*:)"
)
# Титульная зона: первые 3 непустых строки. Вакансия называет роль в начале;
# реклама/поздравление — нет. 3, а не 4 строки: у кросс-промо «наш второй
# канал ищем специалистов» — именно 4-я строка, ей гейт обязан закрыться.
TITLE_ZONE_LINES = 3

# Бот-заголовок: посты-выгрузки каналов-«конвейеров» (igaming_work: «CMO
# (Tier-3) | ID: 2653 ⏎ Company: NDA ⏎ Work mode: Remote»; iGamingoffice:
# «📃Facebook Media Buying (Team) ⏎ Компания: GPM ⏎ Режим работы: …»).
# Роль бывает аббревиатурой (CMO/CPO) — не ловим аббревиатуры (профили
# соискателей тоже пишут «CPO / Product Owner»), но табличная шапка
# ID/Company/Work mode/Компания/Режим работы однозначна: так люди не пишут
# о СЕБЕ — так боты публикуют ВАКАНСИИ.
_BOT_HEADER_RE = re.compile(
    r"(?i)(\bID\s*[:#]\s*\d|\bcompany\s*[:—]|\bwork\s*mode\s*[:—]|"
    r"\bindustry\s*[:—]|\bgrade\s*[:—]|компани[ия]\s*[:—]|"
    r"режим\s+работы\s*[:—]|зарплата\s*[:—])"
)

AUTOCARD_MIN_CHARS = 80  # короче 80 символов вакансию не описывают


def _title_zone(body: str) -> str:
    """Первые TITLE_ZONE_LINES непустых строк текста (заголовок вакансии)."""
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    return "\n".join(lines[:TITLE_ZONE_LINES])


def _vacancy_tag(body: str) -> bool:
    """Хэштег вакансии есть И он не прайс размещения («#Вакансия 2500₽»)."""
    for m in _VAC_TAG_RE.finditer(body):
        if re.match(r"\s*\d", body[m.end():m.end() + 10]):
            continue  # за хэштегом сразу число — это цена поста, не вакансия
        return True
    return False


def looks_like_vacancy(text: str) -> bool:
    """Похоже ли сообщение на описание вакансии — для авто-карточки без команды.

    Консервативно: лучше промолчать на спорном тексте (юзер позовёт /card),
    чем собирать «карточку» из поздравления или рекламы. Двухступенчато:

    1. ГЕЙТ ТИТУЛЬНОЙ ЗОНЫ: в первых строках должна быть роль («Chief Product
       Officer»), глагол найма («Требуется/ищем/looking for»), хэштег
       «#Вакансия» или метка «Должность:». Нет — это не вакансия, какими бы
       деньгами и контактами текст ни блестел («покупка от 1 000 ₽»).
    2. МАЯКИ (порог 3): зарплата (+2, включая текстовую «по итогам
       интервью»), TG-контакт (+2), глагол найма (+2), хэштег вакансии (+2),
       секция «Обязанности/Требования» (+2); роль, формат и метки — по +1.
       Промо-маркеры (промокод/скидка/«наш второй канал») — каждый −2.
    """
    if not text:
        return False
    body = text.strip()
    if len(body) < AUTOCARD_MIN_CHARS:
        return False
    if _SEEKER_WORDS.search(body):
        return False
    zone = _title_zone(body)
    if not (_ROLE_WORDS.search(zone) or _HIRING_WORDS.search(zone)
            or _vacancy_tag(zone) or _BOT_HEADER_RE.search(zone)):
        return False
    score = 0
    if parse_salary(body) or text_salary(body):
        score += 2
    if MENTION_RE.search(body) or TELEGRAM_LINK_RE.search(body):
        score += 2
    if _HIRING_WORDS.search(body):
        score += 2
    if _vacancy_tag(body):
        score += 2
    if _STRUCTURE_WORDS.search(body):
        score += 2
    if _ROLE_WORDS.search(body):
        score += 1
    if _FORMAT_WORDS.search(body):
        score += 1
    if _LABEL_WORDS.search(body):
        score += 1
    if _AD_WORDS.findall(body):
        score -= 2 * len(set(m.lower() for m in _AD_WORDS.findall(body)))
    return score >= 3
