"""Конфигурация бота. Все настройки берутся из .env / переменных окружения."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

log = logging.getLogger("hirify.config")

# Переменные эпохи agent-ключа: в режиме rest (по умолчанию) больше не
# действуют. Читаются для обратной совместимости (аварийный cookie-путь живёт),
# но при работе через официальный REST API игнорируются — по одному
# предупреждению на переменную за запуск (не спамим лог на каждый poll).
# HIRIFY_COOKIE здесь НЕ живёт: в бесплатную эпоху cookie снова нужен (это
# фолбэк HIRIFY_SESSION_COOKIE для эндпоинта контактов), а не наследие.
_DEPRECATED_ENV = (
    "AUTH_VIEWS_HOUR_MAX",    # квоты просмотров аккаунта → лимиты берёт GET /api/agent/me
    "AUTH_VIEWS_DAY_MAX",
    "ANON_FIRST",              # анонимный лендинг → публичный REST и так без ключа
    "HIRIFY_PROXY",            # прокси от датацентр-IP → официальному API прокси не нужен
)
_warned_deprecated: set[str] = set()


def warn_deprecated_env(source_mode: str) -> None:
    """Предупредить (один раз на переменную) о env, не действующих в режиме rest."""
    if source_mode != "rest":
        return
    for name in _DEPRECATED_ENV:
        if name in _warned_deprecated:
            continue
        if (os.getenv(name) or "").strip():
            _warned_deprecated.add(name)
            log.warning("Переменная %s устарела (режим rest) и игнорируется: см. HIRIFY_AGENT_KEY", name)


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "да"}


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _get_tuple(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """'telegram, hirify' → ('telegram', 'hirify'); пусто/мусор — дефолт."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    return tuple(p.strip().lower() for p in raw.split(",") if p.strip()) or default


# «Платное море» каталога (facets.sources: global 223 198 + scout): контакт
# там — url карьерной страницы, который и так лежит в apply_url карточки.
# Три попытки в сутки на этот океан не тратим: при CONTACTS_POLICY=free_only
# эти источники не читаются вовсе, при free_then_resolve — контакт только
# резолвом в исходный ТГ-пост, без POST /contacts.
RESOLVE_ONLY_SOURCES: tuple[str, ...] = ("scout", "global")


# ---------------------------------------------------------------- фиды

@dataclass(frozen=True)
class Feed:
    """Один источник вакансий.

    source:
      "hirify" — раздел сайта hirify.me; api_params — параметры JSON-API
      (GET /api/vacancies?{api_params}&{feed_params}&page=N):
        remote  → work_format=remote
        global  → remote_type=global
        crypto  → search=crypto (+ клиентская проверка крипто-признаков)
      "tg"     — публичный Telegram-канал (читается анонимно через
      t.me/s/<channel>); channel — имя канала без @ и ссылок.
    """

    key: str          # короткое имя: remote / global / tg_cpa_people …
    label: str        # человекочитаемая метка для карточки и статуса
    base_url: str     # адрес лендинга (HTML-фолбэк и человеческие ссылки)
    api_params: str = ""  # фильтр раздела для JSON-API (hirify, cookie-путь)
    source: str = "hirify"  # "hirify" | "tg"
    channel: str = ""       # имя ТГ-канала (для source="tg")
    # Фильтры раздела для ОФИЦИАЛЬНОГО REST API (HIRIFY_SOURCE_MODE=rest).
    # Пусто → берём api_params (ключи совпадают). Отличается только «global»:
    # remote_type признан устаревшим (422), вместо него worldwide_remote.
    rest_params: str = ""


# Готовые «разделы» hirify.me. Лендинги — те же фид-страницы сайта с
# предустановленным серверным фильтром (проверено живыми запросами к API):
#   remote  → «Удалёнка» (полностью удалённые IT-вакансии)
#   global  → «Глобальная удалёнка» (work from anywhere)
#   crypto  → «Crypto & Web3» (крипто-индустрия, любой формат)
#   crypto_remote → пересечение: крипта + удалёнка
#   all     → общий фид без раздела (прежнее поведение)
# rest_params — те же разделы в терминах ОФИЦИАЛЬНОГО REST API (T-миграция):
# устаревшие ключи (remote_type и пр., 422) не используются нигде.
FEED_PRESETS: dict[str, Feed] = {
    "remote": Feed("remote", "🏠 Удалёнка", "https://hirify.me/remote-it-jobs",
                   api_params="work_format=remote"),
    "global": Feed("global", "🌍 Глобальная удалёнка", "https://hirify.me/remote-jobs",
                   api_params="remote_type=global",
                   rest_params="worldwide_remote=true"),
    "crypto": Feed("crypto", "🪙 Crypto & Web3", "https://hirify.me/web3-crypto-jobs",
                   api_params="search=crypto"),
    "crypto_remote": Feed("crypto_remote", "🪙🌍 Crypto Remote", "https://hirify.me/web3-crypto-remote-jobs",
                           api_params="search=crypto&work_format=remote"),
    "all": Feed("all", "🔎 Все вакансии", "https://hirify.me/"),
}


def feed_rest_params(feed: Feed) -> str:
    """Фильтры раздела для официального REST API (rest-режим).

    rest_params пресета → api_params (для remote/crypto ключи совпадают).
    """
    return feed.rest_params or feed.api_params


def parse_feeds(raw: str) -> list[Feed]:
    """'remote,global,crypto' → [Feed, Feed, Feed].

    Элемент может быть ключом пресета (remote/global/crypto/crypto_remote/all),
    путём ('/some-landing-jobs') или полным URL. Дубликаты выкидываем.

    Специальное значение none/off/disabled — hirify-источники ВЫКЛЮЧЕНЫ:
    пустой список без отката на пресеты (сайт заморожен до официального
    API; ТГ-каналы из TG_CHANNELS продолжают работать, auth-запросов
    к сайту нет вовсе — «none» в списке глушит всё).
    """
    feeds: list[Feed] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        token = part.strip().strip("/")
        if not token:
            continue
        if token.lower() in {"none", "off", "disabled"}:
            return []
        if token in FEED_PRESETS:
            feed = FEED_PRESETS[token]
        elif token.startswith("http"):
            feed = Feed(key=token, label="🔎 " + token.split("//")[-1].split("?")[0], base_url=token)
        else:
            feed = Feed(key=token, label="🔎 " + token, base_url="https://hirify.me/" + token)
        if feed.key in seen:
            continue
        seen.add(feed.key)
        feeds.append(feed)
    return feeds or [FEED_PRESETS[k] for k in ("remote", "global", "crypto")]


def _pretty_channel_label(name: str) -> str:
    """cpa_people → «Cpa People», payments_lenkep → «Payments Lenkep»."""
    return " ".join(w for w in name.replace("-", "_").split("_") if w).title()


def parse_tg_channels(raw: str) -> list[Feed]:
    """'cpa_people,opento_igaming' → каналы-источники (source="tg").

    Элемент — имя канала (с/без @, с/без https://t.me/… или t.me/s/…).
    Ключ — tg_<имя в нижнем регистре> (стабилен при любом регистра имён),
    подпись — человекочитаемая «📡 Cpa People». Пусто → [].
    """
    feeds: list[Feed] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        if "t.me/" in token:  # https://t.me/s/name | https://t.me/name | t.me/name
            token = token.split("t.me/", 1)[1]
            if token.startswith("s/"):
                token = token[2:]
        token = token.strip().strip("@").strip("/")
        if not token or " " in token:
            continue
        key = f"tg_{token.lower()}"
        if key in seen:
            continue
        seen.add(key)
        feeds.append(Feed(
            key=key,
            label=f"📡 {_pretty_channel_label(token)}",
            base_url=f"https://t.me/{token}",
            source="tg",
            channel=token,
        ))
    return feeds


def parse_group_sources(raw: str) -> list[Feed]:
    """'@CyprusIThr, t.me/cyprusithr' → чаты-источники (source="tg_group").

    Читает бот-участник через Bot API (t.me/s чаты не отдаёт); ключ —
    grp_<имя в нижнем регистре>, подпись — «💬 Имя». Пусто → []."""
    feeds: list[Feed] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        if "t.me/" in token:  # https://t.me/s/name | https://t.me/name
            token = token.split("t.me/", 1)[1]
            if token.startswith("s/"):
                token = token[2:]
        token = token.strip().strip("@").strip("/")
        if not token or " " in token:
            continue
        key = f"grp_{token.lower()}"
        if key in seen:
            continue
        seen.add(key)
        feeds.append(Feed(
            key=key,
            label=f"💬 {_pretty_channel_label(token)}",
            base_url=f"https://t.me/{token}",
            source="tg_group",
            channel=token,
        ))
    return feeds


@dataclass
class Config:
    """Все настройки бота."""

    # --- Telegram ---
    bot_token: str = field(default_factory=lambda: os.getenv("BOT_TOKEN", ""))

    # --- Hirify ---
    # Cookie-строка из браузера (см. README). Пусто = парсим без авторизации.
    hirify_cookie: str = field(default_factory=lambda: os.getenv("HIRIFY_COOKIE", "").strip())
    # Какие разделы hirify.me мониторим (через запятую):
    #   remote, global, crypto, crypto_remote, all  — или свой лендинг '/…'
    hirify_feeds: str = field(default_factory=lambda: os.getenv("HIRIFY_FEEDS", "remote,global,crypto"))
    # Публичные Telegram-каналы-источники (через запятую: имена/ссылки):
    # читаются АНОНИМНО через веб-превью t.me/s/<имя> — без аккаунта и без
    # бота в канале. Посты проходят тем же конвейером: детектор вакансии →
    # карточки → рассылка. Пусто (по умолчанию) = каналов нет; боевой список
    # задаётся окружением (bot.yml на Actions: cpa_people, opento_igaming,
    # payments_lenkep, IT_iGaming).
    tg_channels: str = field(default_factory=lambda: os.getenv("TG_CHANNELS", "").strip())
    # Чаты-источники (супергруппы, через запятую: имена/ссылки). ДВА пути
    # чтения, дедуп общий (job_id один): ОСНОВНОЙ — анонимные embed-виджеты
    # t.me/<чат>/<id>?embed=1 (app/tg_groups, порт v2.6 T3 из проекта Б):
    # работает БЕЗ бота в чате, монитор сам ходит окном над курсором; УСКОРИТЕЛЬ —
    # бот-участник через Bot API (хендлер групп): мгновенные сообщения, если
    # владелец добавил бота в чат (с выключенным privacy-режимом:
    # @BotFather → /setprivacy → Disable, ДО добавления). Вакансии из чатов
    # идут тем же конвейером, что и посты каналов, но с жёсткими фильтрами
    # владельца: ТОЛЬКО русский язык и ТОЛЬКО удалёнка. Как и TG_CHANNELS,
    # источник задают явно (боевой список — bot.yml на Actions); пусто = чатов
    # нет и embed-запросов к t.me монитор не делает.
    group_sources: str = field(default_factory=lambda: os.getenv("GROUP_SOURCES", "").strip())
    # Анонимное чтение чатов embed-виджетами t.me/<чат>/<id>?embed=1
    # (app/tg_groups — порт из проекта Б, v2.6 T3): сколько id над курсором
    # проверять за проход (новые сообщения всегда выше курсора; окно
    # растёт ×2 на пустых проходах — тихий чат/волна удалений).
    group_web_window: int = field(default_factory=lambda: _get_int("GROUP_WEB_WINDOW", 25))
    # Потолок роста окна: упершись и не найдя нового — суточный
    # ре-анкор поиском верха (прыжок чата через дыру id).
    group_web_max_window: int = field(default_factory=lambda: _get_int("GROUP_WEB_MAX_WINDOW", 800))
    # Догон свежего хвоста при первом проходе: сколько id вниз от верха
    # прочитать (0 — только курсор, семантика холодного старта каналов).
    group_web_backfill: int = field(default_factory=lambda: _get_int("GROUP_WEB_BACKFILL", 150))
    # Минимальная пауза между embed-запросами к t.me, сек.
    group_web_pause: float = field(default_factory=lambda: _get_float("GROUP_WEB_PAUSE", 0.6))
    # Общие параметры фида (добавляются к каждому разделу).
    # Полный список: см. README (only_direct_contact, contact_types, countries,
    # salary_from, grade, sort_by, page и т.д.)
    feed_params: str = field(
        default_factory=lambda: os.getenv(
            "HIRIFY_FEED_PARAMS",
            "only_direct_contact=1&contact_types=telegram&sort_by=newest",
        ).lstrip("?")
    )
    hirify_base: str = field(default_factory=lambda: os.getenv("HIRIFY_BASE", "https://hirify.me").rstrip("/"))
    # Официальный REST/Agent API (api.hirify.me). Публичный слой (каталог,
    # карточка, facets, openapi.json) открыт без ключа; agent-эндпоинты —
    # по Bearer-ключу. Переопределяется в тестах на локальный мок.
    hirify_api_base: str = field(default_factory=lambda: os.getenv("HIRIFY_API_BASE", "https://api.hirify.me").rstrip("/"))
    # Ключ Agent API (https://hirify.me/mcp-api, входит в Hirify Plus):
    # ТОЛЬКО из окружения/секретов — никогда в коде и никогда в БД.
    # Пусто = деградированный режим: бот работает на публичном слое без
    # контактов (CONTACTS_MODE автоматически падает до resolve), кнопка
    # карточки ведёт на публичную страницу вакансии.
    hirify_agent_key: str = field(default_factory=lambda: os.getenv("HIRIFY_AGENT_KEY", "").strip())
    # Режим источника данных hirify:
    #   "rest"   — официальный REST/Agent API (по умолчанию и после мержа);
    #   "cookie" — АВАРИЙНЫЙ путь скрейпинга с cookie (живёт в коде, но
    #              не используется, пока режим rest; /setcookie скрыт).
    hirify_source_mode: str = field(default_factory=lambda: (os.getenv("HIRIFY_SOURCE_MODE", "rest").strip().lower() or "rest"))
    # Глубина листинга каталога за один проход (страниц по 15 вакансий).
    # Анти-скрейпинг политика hirify: глубже 3 страниц без узкого фильтра —
    # ошибка конфигурации, поэтому значение выше 3 ломает конфиг на старте
    # (падаем громко, а не молча листаем 15 928 страниц каталога).
    hirify_list_pages: int = field(default_factory=lambda: _get_int("HIRIFY_LIST_PAGES", 2))
    # Минимальный период между запросами ЛИСТИНГА каталога, мин (анти-метроном):
    # сам монитор ходит не чаще POLL_MINUTES, это страховка для /fresh-нажатий
    # и «метлы», чтобы не дёргать каталог чаще раза в N минут.
    hirify_list_period_min: int = field(default_factory=lambda: _get_int("HIRIFY_LIST_PERIOD_MIN", 5))
    # Локальный суточный бюджет запросов к API (лимит аккаунта 5000/сутки,
    # локальный запас 4500). Счётчик в клиенте, сброс в UTC-полночь; при
    # исчерпании — HirifyQuotaError локально, без похода в сеть.
    hirify_daily_budget: int = field(default_factory=lambda: _get_int("HIRIFY_DAILY_BUDGET", 4500))
    # Локальный суточный бюджет reveal: 0 = не ограничивать локально,
    # реальные цифры квоты берём только из GET /api/agent/me.
    hirify_reveal_budget: int = field(default_factory=lambda: _get_int("HIRIFY_REVEAL_BUDGET", 0))

    # Строгая клиентская проверка поверх серверных лендингов:
    # remote_strict  — выкидывать вакансию, если на её странице явно указан
    #                  офисный/гибридный формат (пропускаем без признаков —
    #                  лендинг уже отфильтровал);
    # crypto_strict  — в разделе crypto оставлять только вакансии с явными
    #                  крипто-признаками (заголовок/навыки/описание).
    remote_strict: bool = field(default_factory=lambda: _get_bool("REMOTE_STRICT", True))
    crypto_strict: bool = field(default_factory=lambda: _get_bool("CRYPTO_STRICT", True))
    # Строгий фильтр целевых индустрий: рассылать ТОЛЬКО вакансии из iGaming /
    # гемблинга / беттинга, дейтинга, high-risk- и NDA-проектов, крипты и смежных
    # (признаки — INDUSTRY_RE в parsing.py). Обычные компании отсеиваются.
    industry_strict: bool = field(default_factory=lambda: _get_bool("INDUSTRY_STRICT", True))
    # Тот же фильтр для ПОСТОВ ТГ-КАНАЛОВ — по умолчанию ВЫКЛЮЧЕН. Каналы уже
    # вертикально курируемые (cpa_people — CPA, betting_job — беттинг и т.п.),
    # а INDUSTRY_RE знает только гемблинг/дейтинг/крипту: поверх их контента
    # он выкидывал ровно то, ради чего каналы подключали — половину постов
    # cpa_people (медиабаеры, пейменты, CPA-менеджеры без «гемблинг»-слова).
    # 1 = вернуть общий фильтр и для каналов.
    industry_strict_tg: bool = field(default_factory=lambda: _get_bool("INDUSTRY_STRICT_TG", False))
    # Дешёвый префильтр по элементу фида (title+tldr+company+стек, БЕЗ
    # открытия вакансии): вакансии мимо целевых индустрий не открываем вовсе —
    # именно «просмотры» аккаунта сайт считает и за них флажит автоматизацию.
    # Элементы без title/tldr всё равно открываем (нечем судить).
    feed_prefilter: bool = field(default_factory=lambda: _get_bool("FEED_PREFILTER", True))
    # АНОНИМНЫЙ ПУТЬ доставки (по умолчанию включён): публичную страницу
    # вакансии читаем БЕЗ cookie — SEO-разметка (JSON-LD) несёт ПОЛНОЕ
    # описание, включая блок «Контакты: Telegram @handle», даже когда
    # видимая страница прячет контакты за «Show contacts». Вакансия уходит
    # подписчикам вообще без запросов от имени аккаунта — сайту нечего
    # флагать (анти-automation_detected). API hirify (cookie) остаётся
    # фолбэком, когда на публичной странице контакта не нашлось.
    anon_first: bool = field(default_factory=lambda: _get_bool("ANON_FIRST", True))
    # РЕЖИМ КОНТАКТОВ (CONTACTS_MODE) — в режиме rest (по умолчанию):
    #   "reveal"  — перед доставкой звоним POST /api/agent/vacancies/{id}/reveal
    #               (нужен HIRIFY_AGENT_KEY). Вышел контакт → карточка сразу с
    #               «Написать рекрутеру». Дефолт после миграции на REST.
    #   "resolve" — без ключа: контакт ищем в исходном Telegram-посте по
    #               отпечатку вокруг %contact_placeholder% (resolver.py).
    #   "off"     — контакты не достаём вовсе; кнопка карточки ведёт на
    #               публичную страницу hirify.me/jobs/{slug}.
    # Без ключа «reveal» автоматически деградирует до «resolve» (см.
    # effective_contacts_mode). Аварийный cookie-путь понимает старые
    # значения «button»/«auto» (в rest-режиме они считаются «reveal»).
    contacts_mode: str = field(default_factory=lambda: (os.getenv("CONTACTS_MODE", "reveal").strip().lower() or "reveal"))
    # Дополнительные Telegram-каналы для резолва контактов (через запятую,
    # без @): к ним ходим, если application_channel вакансии пуст/нечитаем.
    # Читаются анонимно через t.me/s/<имя> — как обычные источники каналов.
    contacts_resolve_channels: str = field(default_factory=lambda: os.getenv("CONTACTS_RESOLVE_CHANNELS", "").strip())
    # ПРЕФЕТЧ КОНТАКТОВ (CONTACTS_PREFETCH, по умолчанию ВКЛ с 01.12.2026 —
    # решение владельца «оформлять hirify-вакансии как все»): в кнопочном
    # режиме ПЕРЕД доставкой делаем ОДИН auth-запрос контактов — тот же,
    # что делает кнопка «Показать контакты», только сам бот и раньше.
    # Вышел контакт → карточка уходит сразу с «Написать рекрутеру», как у
    # вакансий из ТГ-каналов. Не вышел (флаг automation_detected, квота
    # аккаунта, нет cookie, сайт не отдал контакты, сбой сети) — карточка
    # с кнопкой «Показать контакты», контакт по нажатию человека: ничего
    # не теряем. 0 — прежнее поведение (кнопка всегда).
    contacts_prefetch: bool = field(default_factory=lambda: _get_bool("CONTACTS_PREFETCH", True))
    # --- КОНТАКТЫ БЕСПЛАТНОЙ ЭПОХИ (cookie + POST /api/vacancies/{slug}/contacts) ---
    # Agent API (/api/agent/*) закрыт подпиской Plus (403 premium_required) —
    # на бесплатном аккаунте контакты берутся только сессионным эндпоинтом.
    # Cookie-сессия браузера hirify.me: публичный слой REST открыт без неё,
    # но контакты сервер отдаёт только авторизованному. Обновляется на ходу
    # командой /setcookie; хранить в секретах окружения.
    hirify_session_cookie: str = field(default_factory=lambda: os.getenv("HIRIFY_SESSION_COOKIE", "").strip())
    # Ведро БЕЗЛИМИТНЫХ контактов: source этих вакансий отдаёт /contacts без
    # счётчика (проверено живьём: source=telegram ↔ access_type=free_vacancy,
    # таких в каталоге 8 810). Остальные источники — ведро free_attempt:
    # 3 попытки в сутки на аккаунт.
    hirify_free_sources: tuple[str, ...] = field(default_factory=lambda: _get_tuple("HIRIFY_FREE_SOURCES", ("telegram",)))
    # Политика контактов бесплатного аккаунта:
    #   "free_only"         — просим вакансии только те, у которых контакт
    #                         достаётся бесплатно: каталог ходит с серверным
    #                         фильтром contact_types=telegram, клиент держит
    #                         только безлимитное ведро (telegram) — платные
    #                         источники не открываются вовсе, попытки не
    #                         тратятся никогда;
    #   "free_then_resolve" — безлимитное ведро + бережёные free_attempt на
    #                         своих источниках (hirify/ru/ru_global) + резолв
    #                         в исходном ТГ-посте для остальных (scout/global);
    #   "off"               — контакты не достаём вовсе, кнопка ведёт на
    #                         публичную страницу hirify.me/jobs/{slug}.
    contacts_policy: str = field(default_factory=lambda: (os.getenv("CONTACTS_POLICY", "free_then_resolve").strip().lower() or "free_then_resolve"))
    # Ниже этого остатка free_attempt не тратим (1 = держать запас; истина
    # всё равно в remaining_attempts ответа сервера — это лишь предохранитель).
    contacts_min_attempts: int = field(default_factory=lambda: _get_int("CONTACTS_MIN_ATTEMPTS", 1))
    # Квоты на запросы ОТ ИМЕНИ АККАУНТА (УСТАРЕЛИ в режиме rest — цифры
    # берём из GET /api/agent/me; живут только для аварийного cookie-пути).
    auth_views_hour_max: int = field(default_factory=lambda: _get_int("AUTH_VIEWS_HOUR_MAX", 12))
    auth_views_day_max: int = field(default_factory=lambda: _get_int("AUTH_VIEWS_DAY_MAX", 80))

    # Пауза между загрузками страниц фида, сек (вежливость к сайту).
    # Паузы «человеческого» темпа для дорогих запросов (диапазоны «lo,hi»,
    # сек): вакансию человек читает десяток секунд, контакты открывает
    # не мгновенно. Ровные 1.5 с между открытиями вакансий — метроном,
    # каким джоб-борды люди не листают.
    fetch_delay_sec: float = field(default_factory=lambda: _get_float("FETCH_DELAY_SEC", 1.5))
    # Гигиена БД: вакансии старше N дней удаляются раз в сутки (VACUUM
    # возвращает место файлу) — дедупу нужно только свежёе, а файл БД
    # коммитится в git и не должен пухнуть. 0 — чистка выключена.
    db_prune_days: float = field(default_factory=lambda: _get_float("DB_PRUNE_DAYS", 35.0))
    vacancy_gap_sec: str = field(default_factory=lambda: os.getenv("VACANCY_GAP_SEC", "6,14"))
    contacts_gap_sec: str = field(default_factory=lambda: os.getenv("CONTACTS_GAP_SEC", "4,9"))
    request_timeout_sec: float = field(default_factory=lambda: _get_float("REQUEST_TIMEOUT_SEC", 30.0))
    # Двигатель запросов: curl_cffi с имперсонацией Chrome — настоящий
    # TLS-отпечаток (JA3) и HTTP/2, как у браузера, вместо «питоновского»
    # TLS у httpx. Цель имперсонации: chrome (последняя известная библиотеке)
    # или конкретная — chrome142, safari17_0 и т.д.
    impersonate_target: str = field(default_factory=lambda: os.getenv("IMPERSONATE_TARGET", "chrome"))
    # Прокси для запросов к hirify (auth и анонимные): «http://user:pass@host:port»
    # или «socks5://…». ЗАЧЕМ: раннеры Actions — датацентр-IP Microsoft, НОВЫЙ
    # на каждый ран (замещение каждые ~5.5 ч) — аккаунт «входит» каждый раз
    # с нового датацентра и смотрит вакансии только через API без браузинга:
    # паттерн, который детектор флажит даже при крошечных объёмах. Жилой/
    # мобильный прокси с СТАТИЧНЫМ IP делает профиль неотличимым от человека.
    # TG-каналы (t.me) ходят напрямую — там нет аккаунта, скрывать нечего.
    # Пусто (по умолчанию) = без прокси. Хранить в секретах (HIRIFY_PROXY).
    hirify_proxy: str = field(default_factory=lambda: os.getenv("HIRIFY_PROXY", "").strip())

    # --- Мониторинг ---
    # Базовый интервал проверки фида, минут. Держим небольшим: карточка должна
    # приходить почти сразу после появления вакансии. Реальный ритм слегка
    # плавает (джиттер в monitor.py: ×0.8–1.35 от базового) — «ровно каждые N
    # минут, круглые сутки» — подпись бота, на которой сайты ловят автоматизацию.
    poll_minutes: float = field(default_factory=lambda: _get_float("POLL_MINUTES", 5.0))
    # Интервал опроса ТГ-каналов и чатов-источников (минут). Они читаются
    # АНОНИМНО (t.me/s и embed-виджеты) — аккаунта и флага автоматизации
    # там нет, частота ничем не рискует; 60-минутный общий цикл держал
    # посты каналов по полчаса-час (ночью до трёх) до первой карточки.
    # Ночь на ТГ-ритм НЕ действует (ночное ×3 — маскировка профиля
    # hirify-аккаунта, у анонимного чтения профиля нет).
    tg_poll_minutes: float = field(default_factory=lambda: _get_float("TG_POLL_MINUTES", 10.0))
    # Быстрая повторная проверка после прохода, в котором было новое (сек):
    # так «пачка» вакансий уходит подряд, а не ждёт следующего цикла.
    fast_poll_sec: float = field(default_factory=lambda: _get_float("FAST_POLL_SEC", 120.0))
    max_per_poll: int = field(default_factory=lambda: _get_int("MAX_PER_POLL", 8))
    # Сколько страниц каждого фида просматривать за один цикл
    feed_pages: int = field(default_factory=lambda: _get_int("FEED_PAGES", 1))
    # Глубина «метлы» после паузы автоматизации: пока сайт держал флаг, в фиде
    # копятся вакансии, и хвост может уйти со страницы 1 навсегда — первый
    # проход после снятия ограничения проходит столько страниц каждого фида.
    catchup_feed_pages: int = field(default_factory=lambda: _get_int("CATCHUP_FEED_PAGES", 4))
    # Свежесть вакансий, мин: «новая для бота» ≠ «недавно опубликованная».
    # Фид с only_direct_contact обновляется редко — на странице 1 висят
    # вакансии возрастом дни; без окна бот присылает их как «новые». Всё,
    # что опубликовано старше окна (или раньше прошлого прохода фида минус
    # люфт — публикации МЕЖДУ проходами всегда доставляются), помечается
    # skipped_stale и не рассылается. 0 = выключить (присылать и старьё).
    fresh_window_min: float = field(default_factory=lambda: _get_float("FRESH_WINDOW_MIN", 30.0))

    # --- Отправка ---
    # 1 = пробовать Rich Messages (Bot API 10.1+, красиво), с автооткатом на обычный HTML
    use_rich: bool = field(default_factory=lambda: _get_bool("USE_RICH", True))
    # 1 = разрешить HTML-виджеты (Bot API 10.4+, Telegram 13.2+) для подписчиков,
    # выбравших «Пузырь» в /settings; при сбое — откат на rich/классику
    use_widget: bool = field(default_factory=lambda: _get_bool("USE_WIDGET", True))
    # Лимиты описаний карточек НЕ настраиваются — автобюджет под лимиты Telegram:
    # rich — до 32768 символов html (полное описание в <details>), классика —
    # 4096 видимых символов (<blockquote expandable>), виджет — 32 КБ html /
    # 4096 байт zlib-9. См. app/cards.py и app/bubble.py.
    # Пауза между отправками сообщений (flood-контроль), сек
    send_delay_sec: float = field(default_factory=lambda: _get_float("SEND_DELAY_SEC", 1.2))

    # --- Служебное ---
    # ID чата администратора (личный чат владельца бота): если задан, критичные
    # команды (/setcookie, /pause, /resume) принимаются только от него — без
    # этого любой пользователь, нашедший бота, сможет подменить cookie или
    # остановить мониторинг для всех. 0 = гарда нет (личный бот).
    admin_chat_id: int = field(default_factory=lambda: _get_int("ADMIN_CHAT_ID", 0))
    # Канал публикаций владельца (модерация «по кнопке»): сюда «✅ Post»
    # отправляет карточку нативным постом. Бот должен быть админом канала.
    # Задаётся и через окружение, и командой /setchannel (хранится в БД,
    # перекрывает окружение). 0 = модерация выключена (обычная рассылка).
    post_channel_id: int = field(default_factory=lambda: _get_int("POST_CHANNEL_ID", 0))
    # Отдельный бот-приёмник предложки («витрина»): токен ВТОРОГО бота от
    # @BotFather. Живёт в том же процессе (одна БД, один конвейер): принимает
    # вакансии текстом/файлом в личку, карточка+панель уходят владельцу
    # ИЗ ОСНОВНОГО бота. Пусто — предложку принимает сам основной бот
    # (прежнее поведение). Совпадение с BOT_TOKEN отклоняется (409 Conflict).
    propose_bot_token: str = field(default_factory=lambda: os.getenv("PROPOSE_BOT_TOKEN", "").strip())
    # ============ Мини-апп Gwaki Jobs (витрина публикаций, 15.12) ============
    # Пользовательский бот @Gwvaki_bot: выдаёт кнопку-запуск мини-аппа на
    # /start и держит web_app-кнопку в меню (☰). Живёт в том же процессе,
    # как и propose-бот: поллинг отдельный, конвейер не трогает вовсе.
    # Токен — ТОЛЬКО в секретах (репо публичный!): GWVAKI_APP_TOKEN в bot.yml.
    # Пусто/бит/совпадает с BOT_TOKEN — бот не стартует, остальное живёт.
    gwvaki_app_token: str = field(default_factory=lambda: os.getenv("GWVAKI_APP_TOKEN", "").strip())
    # URL мини-аппа (GitHub Pages репо gwvaki-jobs): https-ссылка для
    # web_app-кнопок (Telegram требует https; github.io подходит).
    gwvaki_app_url: str = field(default_factory=lambda: os.getenv("GWVAKI_APP_URL", "").strip())
    # Username бота мини-аппа (@Gwvaki_bot) — для ДИПЛИНК-кнопок вне
    # приватных чатов: web_app-кнопки в каналах Telegram не разрешает, а
    # url-кнопка на https-адрес открывает БРАУЗЕР. t.me/<bot>?startapp=…
    # открывает главное мини-апп бота нативно в Telegram (меню-кнопку ☰
    # ставит start_gwvaki_bot при каждом старте). Дефолт — имя живого бота.
    gwvaki_app_bot: str = field(default_factory=lambda: os.getenv("GWVAKI_APP_BOT", "Gwvaki_bot").strip())
    # Куда Contents API пишет jobs.json: 'owner/repo' и PAT с правом push.
    # PAT — из секрета PAT_TOKEN (сеть в бою: репо-токен не пушит чужие
    # репо). Пусто GWVAKI_JOBS_TOKEN = витрина молча выключена (локально).
    gwvaki_jobs_repo: str = field(default_factory=lambda: os.getenv("GWVAKI_JOBS_REPO", "Pechenje101/gwvaki-jobs").strip())
    gwvaki_jobs_token: str = field(default_factory=lambda: os.getenv("GWVAKI_JOBS_TOKEN", "").strip())
    # Час (МСК) вечернего дайджеста канала — сводка постов дня одним
    # сообщением. 20:00 — решение владельца 02.12 (было 21:00). Состав —
    # ПОЛНЫЙ календарный день; посты, опубликованные позже 20:00 тем же
    # вечером, догоняются пересборкой по нажатию «Опубликовать».
    # 0 = выключить. Маркер даты в БД — раны самозамещаются.
    chan_digest_hour: int = field(default_factory=lambda: _get_int("CHAN_DIGEST_HOUR", 20))
    # Час (МСК) воскресной недельной аналитики владельцу (посты/отклики/топ).
    # 0 = только по команде /week.
    week_report_hour: int = field(default_factory=lambda: _get_int("WEEK_REPORT_HOUR", 20))
    # ============ Закреплённый пост-дайджест в канале-витрине (15.12) ======
    # Прежний канал публикаций (например @Gambleworkvac): лента вакансий уже
    # живёт в новом канале, а здесь бот держит ОДИН закреплённый пост —
    # живой дайджест «все публикации за последние N дней» со ссылками на
    # посты нового канала. Новые вакансии дописываются, старше N дней —
    # исчезают сами; внизу — кнопка-ссылка на мини-апп (gwvaki_app_url).
    # Пусто (дефолт) — выключено: задают явно в env РАЗВЁРТЫВАНИЯ, потому что
    # «прежний канал» знает только проект A (bot.yml = -1004316610491,
    # @Gambleworkvac; у проекта X своего прежнего канала нет).
    # Значение — @username или -100… (как POST_CHANNEL_ID).
    pin_digest_channel: str = field(default_factory=lambda: os.getenv("PIN_DIGEST_CHANNEL", "").strip())
    # Окно дайджеста, дней (владелец: «последние 5 дней»).
    pin_digest_days: int = field(default_factory=lambda: _get_int("PIN_DIGEST_DAYS", 5))
    # Потолок позиций в посте: лимит Telegram 4096 знаков, каждая строка
    # ~80-100; сверх потолка — честный хвост «…и ещё N — в каталоге».
    pin_digest_max_items: int = field(default_factory=lambda: _get_int("PIN_DIGEST_MAX_ITEMS", 40))
    # Как часто монитор пробует обновить пост (снятие устаревших без новых
    # публикаций): содержимое сравнивается хешем — реальная правка только
    # при изменении. 30 мин = вакансия исчезает не позже чем через полчаса
    # после 5-дневного юбилея.
    pin_digest_refresh_min: int = field(default_factory=lambda: _get_int("PIN_DIGEST_REFRESH_MIN", 30))
    db_path: Path = field(default_factory=lambda: BASE_DIR / os.getenv("DB_PATH", "data/hirify_bot.db"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    debug_dump_dir: Path = field(default_factory=lambda: BASE_DIR / "debug")

    # --- Хостинг с автоперезапуском (GitHub Actions и т.п.) ---
    # Лимит времени работы, минут: после него бот ПЛАВНО остананавливается
    # (monitor.stop + отменяем поллинг). Нужен на GitHub Actions, где job живёт
    # максимум 6 часов: выходим заранее, воркфлоу успевает сохранить БД и
    # перезапустить сам себя. 0 = без лимита (обычный режим «жить вечно»).
    run_max_minutes: float = field(default_factory=lambda: _get_float("RUN_MAX_MINUTES", 0.0))
    # Сбрасывать ли накопившиеся апдейты Telegram при старте (после долгого
    # офлайна пачка старых команд только мешает). В режиме Actions выключаем:
    # команды, присланные в минутный зазор между ранами, не должны теряться.
    drop_pending_updates: bool = field(default_factory=lambda: _get_bool("DROP_PENDING_UPDATES", True))

    def __post_init__(self) -> None:
        """Валидация на границе: плохое окружение должно падать громко
        (ошибка конфигурации видна в логе рана сразу, а не молча гасит фичи)."""
        self.hirify_source_mode = self.hirify_source_mode if self.hirify_source_mode in ("rest", "cookie") else "rest"
        if self.hirify_list_pages < 1:
            self.hirify_list_pages = 1
        if self.hirify_list_pages > 3:
            raise ValueError(
                f"HIRIFY_LIST_PAGES={self.hirify_list_pages}: глубже 3 страниц каталога "
                "без узкого фильтра — анти-скрейпинг политика hirify (ошибка конфигурации); "
                "максимум 3")
        # чаты-источники: анонимный embed-проход (app/tg_groups)
        if not 5 <= self.group_web_window <= 500:
            raise ValueError(
                f"GROUP_WEB_WINDOW={self.group_web_window}: интервал 5–500")
        if self.group_web_max_window < self.group_web_window:
            raise ValueError(
                f"GROUP_WEB_MAX_WINDOW={self.group_web_max_window}: не меньше "
                f"GROUP_WEB_WINDOW ({self.group_web_window})")
        if not 0 <= self.group_web_backfill <= 2000:
            raise ValueError(
                f"GROUP_WEB_BACKFILL={self.group_web_backfill}: интервал 0–2000")
        if self.group_web_pause < 0:
            self.group_web_pause = 0.0
        if self.hirify_daily_budget < 1:
            self.hirify_daily_budget = 1
        # политика контактов бесплатной эпохи (cookie + POST /contacts)
        policies = ("free_only", "free_then_resolve", "off")
        if self.contacts_policy not in policies:
            log.warning("CONTACTS_POLICY=%s не распознан — работаю как free_then_resolve", self.contacts_policy)
            self.contacts_policy = "free_then_resolve"
        if self.contacts_min_attempts < 0:
            self.contacts_min_attempts = 0
        if self.contacts_policy != "off" and not (
            self.hirify_session_cookie or self.hirify_cookie
        ):
            # одно предупреждение на запуск: без cookie бесплатный путь теряет
            # ВСЕ контакты (публичный слой их не отдаёт) — но бот продолжает
            # работать резолвом/кнопкой, это не ошибка конфигурации
            log.warning(
                "HIRIFY_SESSION_COOKIE не задан: POST /api/vacancies/{slug}/contacts "
                "недоступен — контакты бесплатного пути берутся только резолвом "
                "(обновить: /setcookie)")
        # режим контактов: rest-мир — reveal/resolve/off; cookie-путь —
        # старые button/auto. Легаси-значения в rest читаем как «reveal»
        # (button+prefetch и reveal — одно и то же поведение доставки).
        rest_modes = ("reveal", "resolve", "off")
        cookie_modes = ("button", "auto") + rest_modes
        if self.hirify_source_mode == "rest":
            if self.contacts_mode in cookie_modes and self.contacts_mode not in rest_modes:
                log.warning("CONTACTS_MODE=%s — легаси cookie-значение, в режиме rest работаю как reveal", self.contacts_mode)
                self.contacts_mode = "reveal"
            elif self.contacts_mode not in rest_modes:
                log.warning("CONTACTS_MODE=%s не распознан — работаю как reveal", self.contacts_mode)
                self.contacts_mode = "reveal"
        else:
            if self.contacts_mode not in cookie_modes:
                log.warning("CONTACTS_MODE=%s не распознан — работаю как button", self.contacts_mode)
                self.contacts_mode = "button"

    @property
    def effective_contacts_mode(self) -> str:
        """Действующий режим контактов с учётом наличия ключа.

        rest + reveal без HIRIFY_AGENT_KEY → resolve (деградация без падений:
        бот продолжает работать на публичном слое, контакты — резолвом).
        """
        if self.hirify_source_mode != "rest":
            return self.contacts_mode
        if self.contacts_mode == "reveal" and not self.hirify_agent_key:
            return "resolve"
        return self.contacts_mode

    @property
    def degraded(self) -> bool:
        """Деградированный режим: ключа нет, agent-эндпоинты недоступны."""
        return self.hirify_source_mode == "rest" and not self.hirify_agent_key

    @property
    def feeds(self) -> list[Feed]:
        """Активные источники мониторинга: разделы hirify + ТГ-каналы + чаты."""
        return (parse_feeds(self.hirify_feeds) + parse_tg_channels(self.tg_channels)
                + parse_group_sources(self.group_sources))

    def feed_url_for_page(self, feed: Feed, page: int) -> str:
        """URL лендинга раздела с общими параметрами и номером страницы."""
        params = "&".join(
            p for p in self.feed_params.split("&") if p and not p.startswith("page=")
        )
        sep = "&" if "?" in feed.base_url else "?"
        return f"{feed.base_url}{sep}{params}&page={page}"


def load_config() -> Config:
    """Читает .env рядом с проектом и возвращает конфиг."""
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)
    cfg = Config()
    if not cfg.bot_token:
        # Токен можно передать и просто переменной окружения
        cfg.bot_token = os.getenv("BOT_TOKEN", "")
    warn_deprecated_env(cfg.hirify_source_mode)
    return cfg
