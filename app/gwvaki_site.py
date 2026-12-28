"""Мини-апп Gwvaki Jobs (gwvaki-jobs, GitHub Pages): экспорт вакансий.

Мини-апп — статическая страница в ОТДЕЛЬНОМ публичном репо Pechenje101/
gwvaki-jobs (деплой — воркфлоу pages.yml, живёт 24/7 без участий ранов бота).
Данные — jobs.json в корне того репо: публикации канала @gwvaki за последние
7 дней, ровно то, что видят читатели канала (модерация уже прошла).

Обновление файла — GitHub Contents API из ЭТОГО процесса: публикация
(«✅ Опубликовать»), закрытие и удаление поста, а также старт рана (прожимает
окно 7 дней) переписывают jobs.json; коммит в main запускает pages.yml →
GitHub Pages пересобирается. Сеть — httpx (как HirifyRestClient), авторизация
— PAT из env GWVAKI_JOBS_TOKEN (в бою — секрет PAT_TOKEN: репо hirify-bot
публичный, токен в коде/env-plaintext НЕ живёт никогда).

Выключен и молчит: пустой GWVAKI_JOBS_TOKEN (локальная разработка без PAT)
или пустой канал публикаций (moderation_target) — ошибки не логируем как
ERROR: сайт — витрина, не критический путь бота.

УВЕДОМЛЕНИЯ ПО ПОДПИСКАМ (24.12): подписки живут в cat_subs (chat_id →
категории/ключевые слова; выбор — /start в @Gwvaki_bot или экран «Мои
уведомления» мини-аппа). При публикации вакансии в канал подписчикам,
чьи категории матчат заголовок, уходит уведомление-карточка ОТ БОТА
МИНИ-АППА (он уже в личке у подписчика). Матчинг — словарь CATS: порт
JS-словаря витрины (index.html), категорию решает ТОЛЬКО заголовок —
ровно как у чипов витрины (заявка владельца 20.12 №3).
"""

from __future__ import annotations

import base64
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from .cards import inline_keyboard as card_inline_keyboard
from .cards import render_classic_html
from .config import parse_feeds, parse_group_sources, parse_tg_channels
from .db import Database
from .moderation import NEW_POST_CHANNEL_NAME
from .parsing import (
    Vacancy,
    clean_title,
    is_industry_stamp,
    normalized_card_facts,
    repair_counter_title,
    repair_stamp_title,
    vacancy_from_payload,
)

log = logging.getLogger(__name__)

# Окно витрины, дней: свежесть вакансий в мини-аппе (решение владельца 15.12:
# «в базе все вакансии за последние 7 дней»). Закрытые тоже показываем —
# с плашкой «закрыта» (статус из БД, пост в канале уже с 🔒).
DAYS_WINDOW = 7

# Приблизительный потолок описания в JSON: карточка в мини-аппе всё равно
# разворачивается целиком, но файл не должен пухнуть до мегабайта, если
# парсер притащит простыню.
MAX_DESCRIPTION_CHARS = 6000


def _channel_path() -> str:
    """Публичное имя канала для ссылок на посты: t.me/<имя>/<msg_id>."""
    return NEW_POST_CHANNEL_NAME.lstrip("@")


def _iso_now() -> datetime:
    return datetime.now(timezone.utc)


def _best_contact(v: Vacancy) -> Optional[dict]:
    """Отклик в мини-аппе: ЛУЧШИЙ контакт вакансии.

    Порядок: личный username → личный user_id → контакт-канал (у ТГ-вакансий
    hirify «контактом» бывает сам пост рекрутера). Все дают рабочую ссылку
    t.me/…, по которой человек пишет напрямую.
    """
    ordered = sorted(
        v.contacts,
        key=lambda c: 0 if c.kind == "username" else 1 if c.kind == "user_id" else 2,
    )
    for c in ordered:
        if c.kind in ("username", "user_id") or c.kind == "channel":
            display = (c.display or c.value or "").strip()
            return {"display": display, "url": c.url}
    return None


def _job_card(row: dict, v: Vacancy, channel: str) -> dict:
    """Карточка для jobs.json: плоский словарь, удобный для JS мини-аппа.

    normalized_card_facts (28.12): факты, которых не хватило (формат/занятость/
    текстовая ЗП — «Компенсация по итогам интервью»), добираем из описания,
    а строки-дубли фактов из описания вычищаем — в витрине та же анти-дубль
    дисциплина, что и в канальных карточках."""
    v = normalized_card_facts(v)
    msg_id = int(row.get("chan_msg_id") or 0)
    # пост вакансии мог выйти в ДРУГОЙ канал (публикации до переезда
    # 15.12 жили в @Gambleworkvac) — базу ссылки берём из jobs.post_link,
    # «текущий канал» — только фолбэк: иначе ссылки старых постов били
    # в несуществующие сообщения нового канала
    base = (str(row.get("post_link") or "").strip()).rstrip("/")
    if not base:
        base = f"https://t.me/{channel}"
    post_url = f"{base}/{msg_id}" if msg_id else ""
    contact = _best_contact(v)
    description = (v.description or "").strip()
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS] + "…"
    # ЧИСТЫЙ заголовок для витрины (правка 19.12): как в телеграм-карточках —
    # clean_title срезает эмодзи-маркеры, хэштег-хвосты и подводки («Ищем…»,
    # «Вакансия…»). Штамп индустрии без должности не показываем: честное
    # «Вакансия» лучше, чем «IGAMING» в шапке (жалоба владельца 19.12).
    title = clean_title(v.title or row.get("title") or "")
    if is_industry_stamp(title):
        title = ""
    # company — с фолбэком на колонки jobs: у ТГ-вакансий её может не быть
    # в payload (парсер текста кладёт компанию только в БД). После ремонта
    # штампа должность уезжает в title — прячем дубль из колонки
    company = (v.company or row.get("company") or "").strip()
    if company and company.lower().split() == title.lower().split():
        company = ""
    return {
        "id": row["job_id"],
        "title": title or "Вакансия",
        "company": company,
        "salary": (v.salary or row.get("salary") or "").strip(),
        "work_format": (v.work_format or "").strip(),
        "employment_type": (v.employment_type or "").strip(),
        "grade": (v.grade or "").strip(),
        "location": (v.location or "").strip(),
        "skills": [s for s in (v.skills or []) if s][:12],
        "description": description,
        "contact": contact,
        # нет контакта — отклик через пост в канале (комментарии/реплай)
        "contact_url": (contact or {}).get("url") or post_url,
        "post_url": post_url,
        # 'posted' | 'closed': удалённые посты в экспорт не попадают вовсе
        "status": row.get("mod_status") or "posted",
        "posted_at": row.get("posted_at") or "",
        "source": row.get("source") or "",
    }


def build_jobs(db: Database, now: Optional[datetime] = None) -> list[dict]:
    """Все публикации канала за окно DAYS_WINDOW, свежие сверху.

    Удалённые посты (mod_status='deleted') пропускаем: в канале их нет —
    в витрине им делать нечего. payload может не распарситься (легаси) —
    такую вакансию пропускаем с предупреждением, а не роняем весь экспорт.
    Окно сверяем парсингом дат (SQL уже режет по datetime(), но posted_at
    из разных эпох пишется по-разному — верим числу, а не строке).
    """
    now = now or _iso_now()
    # posted_at в карточках сравниваем/сортируем как naive UTC — cutoff тоже
    cutoff = (
        (now - timedelta(days=DAYS_WINDOW))
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )
    channel = _channel_path()
    rows = db.recent_channel_posts(days=DAYS_WINDOW + 1)  # +1 день запаса
    cards: list[dict] = []
    for row in rows:
        posted = _parse_dt(row.get("posted_at") or "")
        if posted is None:
            log.warning(
                "jobs.json: job %s без валидной даты публикации — пропущен",
                row.get("job_id"),
            )
            continue
        if posted < cutoff:
            continue  # старше окна (граница SQL — день в запасе, дорезаем тут)
        v = vacancy_from_payload(row.get("payload") or "")
        if v is None:
            log.warning("jobs.json: job %s без payload — пропущен", row.get("job_id"))
            continue
        # старые payload'ы несут служебные заголовки: счётчики каналов
        # («2696 #Вакансия…») и отраслевые штампы («IGAMING» вместо
        # должности). Чиним и для витрины — как это делает модерация при
        # публикации: читатель видит должность, а не штамп источника
        repair_counter_title(v)
        repair_stamp_title(v)
        cards.append(_job_card(row, v, channel))
    cards.sort(key=lambda c: c["posted_at"], reverse=True)
    return cards


def _parse_dt(raw: str) -> Optional[datetime]:
    """posted_at из БД → datetime (naive UTC): 'T'- и ' '-формат, +00:00."""
    s = raw.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def sources_payload(cfg) -> dict:
    """Источники конвейера для мини-аппа: «откуда парсим вакансии».

    Ровно то, чем живёт ЭТОТ ран: имена каналов/чатов/фидов берём из его
    env (TG_CHANNELS/GROUP_SOURCES/HIRIFY_FEEDS через cfg), а не из README
    или кода — мини-апп показывает фактический список на момент экспорта
    (добавили канал в env → он сам появился на витрине, без правки HTML).
    cfg=None → пустые списки (локальная разработка/тесты без окружения);
    мини-апп при пустых списках показывает зашитый фолбэк.
    """
    raw_channels = (getattr(cfg, "tg_channels", "") or "").strip()
    raw_groups = (getattr(cfg, "group_sources", "") or "").strip()
    raw_feeds = (getattr(cfg, "hirify_feeds", "") or "").strip()
    return {
        "tg_channels": [f.channel for f in parse_tg_channels(raw_channels)],
        "chats": [f.channel for f in parse_group_sources(raw_groups)],
        # подписи фидов уже человеческие («🏠 Удалёнка»…) — их и показываем
        "feeds": [f.label for f in parse_feeds(raw_feeds)],
    }


def jobs_payload(
    db: Database, now: Optional[datetime] = None, cfg: Optional[object] = None
) -> dict:
    """Полный jobs.json: метаданные, источники конвейера + карточки."""
    jobs = build_jobs(db, now=now)
    return {
        "channel": NEW_POST_CHANNEL_NAME,
        "channel_url": f"https://t.me/{_channel_path()}",
        "generated_at": (now or _iso_now()).isoformat(),
        "window_days": DAYS_WINDOW,
        "count": len(jobs),
        "sources": sources_payload(cfg),
        "jobs": jobs,
    }


async def push_jobs_json(cfg, db: Database) -> bool:
    """Переписать jobs.json в gwvaki-jobs через Contents API.

    True — файл ушёл (страница обновится после деплоя pages.yml). False —
    сайт-конвейер выключен (нет PAT) или GitHub не принял: работа бота НЕ
    зависит от витрины, поэтому ошибка — WARNING в лог, не исключение.
    """
    token = (getattr(cfg, "gwvaki_jobs_token", "") or "").strip()
    repo = (getattr(cfg, "gwvaki_jobs_repo", "") or "").strip()
    if not token or not repo:
        return False
    payload = jobs_payload(db, cfg=cfg)
    content = base64.b64encode(
        json.dumps(payload, ensure_ascii=False, indent=1).encode()
    ).decode()
    api = f"https://api.github.com/repos/{repo}/contents/jobs.json"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-Noter-For": "hirify-bot",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # sha актуальной версии: PUT без sha создаёт файл, с sha —
            # обновляет; гонка (параллельные публикации) лечится ретраем
            sha = ""
            try:
                r = await client.get(api, headers=headers)
                if r.status_code == 200:
                    sha = r.json().get("sha") or ""
            except httpx.HTTPError:
                sha = ""  # файла нет или сеть моргнула — попробуем создать
            for attempt in (1, 2):
                body = {
                    "message": f"jobs: {payload['count']} вакансий (7 дней)",
                    "content": content,
                    **({"sha": sha} if sha else {}),
                }
                r = await client.put(api, headers=headers, json=body)
                if r.status_code in (200, 201):
                    log.info(
                        "jobs.json обновлён: %s вакансий → %s", payload["count"], repo
                    )
                    return True
                if r.status_code == 409 and attempt == 1:
                    # sha устарел за время запроса — перечитаем и повторим
                    r2 = await client.get(api, headers=headers)
                    if r2.status_code == 200:
                        sha = r2.json().get("sha") or ""
                        continue
                break
        log.warning("jobs.json не принят GitHub (%s): %s", r.status_code, r.text[:200])
    except Exception as e:  # noqa: BLE001 — витрина не критична для бота
        log.warning("jobs.json: сеть/сборка не прошли: %s", e)
    return False


# ---------------------------------------------------------------------------
# Подписки уведомлений мини-аппа (24.12): категории + матчинг + доставка
# ---------------------------------------------------------------------------

# Словарь категорий — ПОРТ JS-CATS витрины (gwvaki-jobs/index.html, ревизия
# «категории по заголовку», правка 20.12). Держать синхронно с витриной:
# чипы мини-аппа и уведомления решают категорию ОДНИМ правилом, иначе
# подписчик «Buyer» получал бы не то, что видит на чипе Buyer. Порядок =
# порядок витрины (топ чипов витрина считает по частоте, подписка — выбор
# из всего словаря).
CATS: list[tuple[str, re.Pattern[str]]] = [
    # Аудит 27.12 (заявка владельца «проверь, нет ли ещё заголовков, которые
    # относятся к категории, но туда не попадают»): 37 из 121 живых вакансий
    # были без категории. Разобрали каждую по заголовку и описанию, паттерны
    # расширены. Неинформативные заголовки («Senior / TL (ADULT DATING)»)
    # категорию добирают по описанию — см. job_categories_fallback.
    ("Affiliate", re.compile(r"affiliate|аффил|партнерск|cpa", re.I)),
    (
        "Buyer",
        re.compile(
            r"buyer|байер|медиаба|arbitrage|арбитраж|traffic|трафик"
            r"|media.?buy|buying|\bfarm(er|ing)\b|фармер|сборщик\s+сетапов",
            re.I,
        ),
    ),
    # CRM + VIP-семейство (аудит 27.12): VIP-менеджеры в iGaming работают
    # на retention/LTV игроков — в живой выгрузке было 7 таких без категории
    (
        "CRM",
        re.compile(
            r"crm|retention|ретенш|удержан|\bvip\b|вип[ -]?менедж",
            re.I,
        ),
    ),
    (
        "Dev",
        re.compile(
            r"\bdev(eloper)?\b|\bengineer\b|devops|программ|back.?end|front.?end"
            r"|full.?stack|инженер|разработчик",
            re.I,
        ),
    ),
    (
        "Analytics",
        re.compile(
            r"analytic|аналитик|analyst|\bbi\b|\bdata\b|\bsql\b|исследован", re.I
        ),
    ),
    # Marketing + SEO/influencer/social/promo (аудит 27.12: SEO-шники,
    # инфлюенс-менеджеры и промо-менеджеры сидели без категории)
    (
        "Marketing",
        re.compile(
            r"marketing|маркетинг|маркетер|performance|smm|\bseo\b|сео"
            r"|influenc|инфлюенс|инфлюент|social.?media|соц[а-яё]*\s+медиа"
            r"|блогер|стример|promo|промо",
            re.I,
        ),
    ),
    (
        "Product",
        re.compile(
            r"\bproducts?\b|продуктов|продакт|продукт[- ]?менеджер|продукт[- ]?овнер"
            r"|project.?manager|проектн",
            re.I,
        ),
    ),
    ("Payments", re.compile(r"payment|платеж|казнач|treasury|выплат", re.I)),
    # Sales + bizdev-семейство (фикс 27.12, жалоба владельца: «Business
    # Development Manager» — очевидная Sales-вакансия, но подписчику Sales
    # не пришла: заголовок без слова sales не имел категории вовсе).
    # Охват: business development / bizdev / BDM / BD / развитие бизнеса.
    # Роли развития (продукт/персонал) не задеты: нужен «бизнес» рядом.
    # Аудит 27.12 добавил: аутрич/холодные рассылки, SDR, привлечение
    # мерчантов. «Customer service» — НЕ Sales (это Support).
    (
        "Sales",
        re.compile(
            r"\bsales\b|продаж|business.?development|\bbd\b|\bbdm\b"
            r"|biz.?dev|развит[а-яё]*\s+бизнес|бизнес.?девелоп"
            r"|аутрич|outreach|\bsdr\b|мерчант|merchant|холодн",
            re.I,
        ),
    ),
    (
        "Design",
        re.compile(
            r"design|дизайн|\bui\b|\bux\b|graphic|графич|brand|бренд|creative"
            r"|креатив|\bartist\b|художник|\b2d\b|\b3d\b|иллюстрат",
            re.I,
        ),
    ),
    # HR + HRBP (аудит 27.12: «Senior HRBP» сидел без категории — \bhr\b
    # не матчит «hrbp»: слово продолжается после «hr»)
    (
        "HR",
        re.compile(
            r"\bhr(bd|bp|d|p)?\b|recruit|рекруит|рекрутер|персонал|кадр",
            re.I,
        ),
    ),
    (
        "Compliance",
        re.compile(
            r"compliance|aml|kyc|комплаенс|risk|риск|legal|юрис"
            r"|(corporate|information|infosec)\.?[\s_-]*security"
            r"|security\s+(specialist|officer|manager|lead)|head\s+of\s+security"
            r"|безопасн|взыскан",
            re.I,
        ),
    ),
    ("Account", re.compile(r"account|аккаунт", re.I)),
    (
        "Support",
        re.compile(
            r"support|саппорт|поддержк|helpdesk|customer.?service|обслуживан"
            r"|оператор\s+чата",
            re.I,
        ),
    ),
    (
        "Content",
        re.compile(
            r"copywrit|копирайт|content|контент|writer|автор|редактор|editor", re.I
        ),
    ),
]

CATS_LABELS: list[str] = [c for c, _ in CATS]


def _norm_title(s: str) -> str:
    """norm() витрины: lower + ё→е (один в один с JS `norm`)."""
    return (s or "").lower().replace("ё", "е")


def job_categories(title: str) -> list[str]:
    """Категории вакансии по ЗАГОЛОВКУ (как чипы витрины): все совпавшие,
    в порядке словаря. Пусто — «без категории» (долюбливается к подписчикам
    только при выборе «все»)."""
    h = _norm_title(title)
    if not h:
        return []
    return [label for label, rx in CATS if rx.search(h)]


# Фолбэк-окно описания (аудит 27.12): когда заголовок неинформативен
# («Senior / TL (ADULT DATING)»), категорию добираем по НАЧАЛУ описания —
# там авторы постов проговаривают роль («...ищем тимлида медиабайеров»).
# Только первые 400 символов: дальше у постов идёт «Must Have» и общие
# слова («команда», «проект»), которые замусорили бы матч.
FALLBACK_HAY_PREFIX = 400

# Роле-маркеры фолбэка — НАМЕРЕННО уже общих CATS: описание пишут люди,
# и каждое общее слово («команда», «операции», «проект», «аналитика»)
# встречается в половине постов. Фолбэк жертвует охватом ради точности:
# берём только устойчивые самоназвания ролей. «account»/«data» сюда не
# входят (слишком общие), а «закупка трафика» — вошли (роль медиабайера
# проговорена так, как её реально пишут).
FALLBACK_ROLE_MARKERS: list[tuple[str, re.Pattern[str]]] = [
    ("Buyer", re.compile(r"media.?buy|медиаба|закупк[а-яё]*\s+трафик|фарм", re.I)),
    ("Sales", re.compile(r"продаж|аутрич|outreach|sdr|мерчант", re.I)),
    ("Support", re.compile(r"customer.?service|поддержк[а-яё]*\s+клиент", re.I)),
    ("HR", re.compile(r"рекруит|рекрутер|hrbp", re.I)),
    ("Dev", re.compile(r"разработчик|backend|frontend|devops", re.I)),
    ("Marketing", re.compile(r"seo|маркетинг|smm|influenc|инфлюенс", re.I)),
    ("Payments", re.compile(r"payment|платежн", re.I)),
    ("CRM", re.compile(r"retention|ретенш", re.I)),
]


def job_categories_fallback(title: str, description: str) -> list[str]:
    """Категории по заголовку, при пустом результате — добор по началу
    описания (роле-маркеры FALLBACK_ROLE_MARKERS). Заголовок всегда
    приоритетен: живые слова роли в нём надёжнее описания (футер «мы —
    команда специалистов» не перетянет). Хэштеги (#compliance, #job) из
    сена вырезаются — авторы приписывают их для охвата, не по сути роли.
    Ничего не нашлось и тут — «без категории» (долюбливается только
    подписчикам «все»)."""
    cats = job_categories(title)
    if cats:
        return cats
    hay = _norm_title((description or "")[:FALLBACK_HAY_PREFIX])
    if not hay:
        return []
    hay = re.sub(r"#\w+", " ", hay)  # хэштеги — маркетинг автора, не роль
    return [label for label, rx in FALLBACK_ROLE_MARKERS if rx.search(hay)]


def kw_match(title: str, kw: list[str]) -> bool:
    """Ключевые слова подписчика: AND по заголовку (каждое должно найтись).
    Пусто — ограничений нет."""
    if not kw:
        return True
    h = _norm_title(title)
    return all(w.lower().replace("ё", "е") in h for w in kw)


def sub_matches(sub: dict, title: str, description: str = "") -> bool:
    """Подписка matчит вакансию? cats=None — не настраивал (никогда);
    cats=[] — «все категории»; иначе — пересечение с категориями вакансии.
    Категории вакансии — с фолбэком на описание (аудит 27.12: заголовок
    может быть неинформативным, роль проговорена в описании поста)."""
    cats = sub.get("cats")
    if cats is None:
        return False
    if cats == []:
        # «все»: ключевые слова всё же режут (тонкая настройка поверх всего)
        return kw_match(title, sub.get("kw") or [])
    vcats = job_categories_fallback(title, description)
    return bool(set(cats) & set(vcats)) and kw_match(title, sub.get("kw") or [])


def notify_text(card: dict) -> str:
    """Текст уведомления (СТАРЫЙ компакт-вид, 24.12 — оставлен для
    тестов/совместимости): жирный заголовок, строка-подпись «компания ·
    зарплата · категории», ссылка на пост канала.

    Доставка 25.12 ушла на КАРТОЧКУ КАК В КАНАЛЕ — notify_text больше
    не используется рассылкой (см. notify_subscribers)."""
    e = html.escape
    title = e(card.get("title") or "Вакансия")
    parts = [
        p
        for p in (
            e(card.get("company") or ""),
            e(card.get("salary") or ""),
        )
        if p
    ]
    cats = job_categories(card.get("title") or "")
    if cats:
        parts.append(" ".join(f"#{c}" for c in cats))
    out = f"🎯 <b>{title}</b>"
    if parts:
        out += f"\n<i>{' · '.join(parts)}</i>"
    url = card.get("post_url") or ""
    if url:
        out += f'\n\n<a href="{e(url)}">Пост в канале @gwvaki</a>'
    return out


def notify_markup(app_url: str, post_url: str) -> InlineKeyboardMarkup:
    """Кнопки уведомления: «Откликнуться» (пост/контакт) + «Каталог»
    (мини-апп). web_app-кнопка требует лички — уведомления только туда
    и уходят, так что кнопка валидна всегда.

    Доставка 25.12 строит клавиатуру КАК У ПОСТА КАНАЛА + «Больше
    вакансий» (см. notify_subscribers); эта — старой компакт-формы,
    оставлена для совместимости/тестов."""
    rows: list[list[InlineKeyboardButton]] = []
    if post_url:
        rows.append([InlineKeyboardButton(text="📨 Откликнуться", url=post_url)])
    if app_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎲 Больше вакансий", web_app=WebAppInfo(url=app_url)
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _notify_keyboard(v: Vacancy, app_url: str) -> InlineKeyboardMarkup:
    """Клавиатура уведомления: КАК У ПОСТА В КАНАЛЕ (inline_keyboard из
    cards — «✉️ Написать рекрутеру»/«Открыть контакт», тем же стилем
    primary) + строка «🎲 Больше вакансий» (мини-апп — фича лички,
    которой у поста нет). Пустая клавиатура канала (контакты в тексте) —
    остаётся только «Больше вакансий»."""
    rows = [list(row) for row in card_inline_keyboard(v).inline_keyboard]
    if app_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎲 Больше вакансий", web_app=WebAppInfo(url=app_url)
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_subscribers(bot, cfg, db: Database, job_id: int) -> int:
    """Разослать уведомление о свежеопубликованной вакансии подписчикам
    мини-аппа (cat_subs). Возвращает число доставленных.

    Вызывается крючком публикации (handlers/_mod_publish) — уже ПОСЛЕ
    mark_posted, когда chan_msg_id известен (пост в @gwvaki жив: кнопка
    «Откликнуться» ведёт в него). Карточку собираем как витрину:
    _job_card от строки БД (тот же clean_title/штамп-ремонт, один рендер).
    Ошибки доставки (бот заблокирован и пр.) — лог, не исключение.
    """
    subs = [s for s in db.cat_subs_all() if s["cats"] is not None]
    if not subs:
        return 0
    row = db.get_job(job_id)
    if row is None:
        return 0
    v = vacancy_from_payload(row.get("payload") or "")
    if v is None:
        return 0
    repair_counter_title(v)
    repair_stamp_title(v)
    card = _job_card(row, v, _channel_path())
    title = card.get("title") or "Вакансия"

    app_url = (getattr(cfg, "gwvaki_app_url", "") or "").strip()

    # ВИД КАК В КАНАЛЕ (25.12, заявка владельца «приходили как в
    # t.me/gwvaki»): уведомление — не компакт-строка, а ТА ЖЕ
    # классик-карточка, что уходит постом в канал: render_classic_html +
    # inline_keyboard из cards (заголовок, факты-панель, сворачиваемое
    # описание, контакт, синяя primary-кнопка). Кнопка «🎲 Больше
    # вакансий» (мини-апп) — бонус лички, его у поста нет.
    # Пересылка/копия поста (forward/copy_message) отвергнута: нужен
    # мини-апп-бот админом канала, шапка «переслано от…», а свои
    # кнопки у копии не заменяются.
    text = render_classic_html(v)
    markup = _notify_keyboard(v, app_url)

    sent = 0
    for s in subs:
        # описание — фолбэк-сено для категорий (аудит 27.12): заголовок
        # может быть неинформативен, роль проговорена в тексте поста
        if not sub_matches(s, title, v.description or ""):
            continue
        try:
            await bot.send_message(
                chat_id=s["chat_id"],
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                disable_notification=bool(s.get("muted")),
                reply_markup=markup,
            )
            sent += 1
        except Exception as e:  # noqa: BLE001 — один чат не роняет рассылку
            log.warning(
                "Уведомление мини-аппа: чат %s не получил job %s (%s)",
                s["chat_id"],
                job_id,
                e,
            )
    if sent:
        log.info(
            "Уведомления мини-аппа: job %s «%s» → %d подписчикам",
            job_id,
            title[:40],
            sent,
        )
    return sent
