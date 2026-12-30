"""Ядро: цикл мониторинга фида hirify.me и рассылка новых вакансий с прямыми TG-контактами."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from datetime import datetime, timezone
from typing import Optional

from .db import Database
from .channels import ChannelClient, ChannelTransientError, channel_job_id
from .config import RESOLVE_ONLY_SOURCES
from .group_source import is_remote_only, is_russian
from .tg_groups import GroupWebReader
from .moderation import moderation_active, queue_for_moderation
from .hirify import (
    ContactsResult, HirifyAttemptsExhausted, HirifyAutomationError,
    HirifyAuthError, HirifyClient, HirifyError, HirifyNotFound,
    HirifyRestrictedError, HirifySessionExpired,
)
from .hirify_rest import (
    HirifyApiError, HirifyAuthError as RestAuthError, HirifyQuotaError,
    HirifyRestClient,
)
from .parsing import (
    CRYPTO_RE, INDUSTRY_RE, NON_REMOTE_RE, _api_contacts, dedup_hash,
    parse_job_page, vacancy_from_api, vacancy_from_feed_item,
    vacancy_from_rest_detail,
)
from .reports import maybe_scheduled
from .resolver import cached_as_json, contacts_from_cached, resolve_contacts
from .sender import VacancySender
from .sources.hirify_rest import HirifyRestSource
from .textparse import looks_like_vacancy, parse_vacancy_text

log = logging.getLogger("hirify.monitor")

COOKIE_WARN_COOLDOWN_SEC = 6 * 3600  # не чаще раза в 6 часов
AUTOMATION_WARN_COOLDOWN_SEC = 6 * 3600
NUDGE_COOLDOWN_SEC = 60              # /start не должен дёргать фид чаще раза в минуту
MAX_FETCH_ATTEMPTS = 3               # столько раз пробуем загрузить страницу вакансии
MAX_SEND_ATTEMPTS = 10               # потолок ретраев доставки (send_failed → failed)
# Суточный ре-анкор чата-источника: окно над курсором доросло до потолка и
# пусто — чат мог прыгнуть через дыру id (волна удалений), ищем верх заново.
GROUP_REANCHOR_SEC = 86400
# Сайт помечает «автоматизацию» → доступ к вакансиям закрыт на ~24 ч. Долбить
# дальше бессмысленно и, похоже, вредно (каждая попытка может продлевать
# ограничение), поэтому пауза эскалируется с каждым повторным срабатыванием.
# Живёт пауза в БД: раны замещают друг друга — в памяти она бы терялась, и
# каждый новый ран снова дёргал бы закрытый API через минуту после старта.
AUTOMATION_BACKOFF_MIN = (90, 240, 480, 960, 1440)   # мин, с эскалацией
# Память эскалации: повторный флаг в течение этого окна после прошлого —
# счётчик эскалации НЕ сбрасывается «излечением» (сайт снял флаг ≠ урок
# усвоен). Полный сброс — только если флагов не было 48 ч подряд.
AUTOMATION_FLAG_MEMORY_SEC = 48 * 3600
# Люфт границы свежести вакансий, сек: сайт индексирует публикации в «newest»
# не мгновенно, да и ритм опроса плавает (джиттер ×0.8–1.35). Публикация
# МЕЖДУ проходами должна доставляться, даже если ей уже чуть больше
# «жёсткого» окна FRESH_WINDOW_MIN.
FEED_FRESH_SLACK_SEC = 600
# Пока сайт держит флаг, фиды тоже не дёргаем каждые 5 мин: раз в 30 мин
# хватит (бэклог копится и так), зато ограниченный аккаунт не палится
# непрерывным поллингом — возможно, каждая попытка продлевает ограничение.
# К концу паузы просыпаемся точно, чтобы сразу добрать накопленное.
AUTOMATION_POLL_SEC = 30 * 60
# Джиттер интервала опроса: «ровно каждые N минут» — классическая подпись
# бота; человек ходит по сайту неровно. X0.8–1.35 от базового интервала.
POLL_JITTER = (0.8, 1.35)
# Бесплатные попытки контактов на аккаунт в сутки (ведро free_attempt,
# проверено живьём): подсказка в памяти монитора — истину говорит
# remaining_attempts ответа сервера.
FREE_ATTEMPTS_PER_DAY = 3


def _utc_today() -> str:
    """Дата UTC (ключ суточного счётчика попыток; сброс в полночь UTC)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# Суточный ритм человека: ночью (01:00–06:59 МСК) мы спим — «тихие» проходы
# удлиняются втрое; утром первый проход за день глубокий («метла», та же
# что после паузы автоматизации) — собирает ночной бэклог с запасом страниц.
# Это НЕ маскировка под человека, а честное расписание: меньше ночных
# запросов — меньше поводов для флага и меньше нагрузки на сайт.
NIGHT_HOURS = (1, 7)    # МСК: [1, 7) — «спим»
NIGHT_SLOWDOWN = 3.0


def _msk_hour(ts: float | None = None) -> int:
    """Час по МСК (UTC+3 без переходов на летнее время) — для суточного ритма."""
    return int((time.time() if ts is None else ts) // 3600 + 3) % 24


class Monitor:
    def __init__(self, client: HirifyClient, db: Database, sender: VacancySender, config,
                 rest_client: HirifyRestClient | None = None,
                 moderation_sender: VacancySender | None = None):
        self.cfg = config
        self.client = client
        self.db = db
        self.sender = sender
        # витрина предложки (PROPOSE_BOT_TOKEN): панели модерации уходят от
        # неё; None — панели идут основным ботом (self.sender), как раньше.
        # Проставляется снаружи в start_propose_bot после валидации токена.
        self.moderation_sender = moderation_sender
        # rest-эпоха: официальный клиент (создаётся снаружи — общий с кнопкой
        # контактов; здесь — ленивое создание для тестов/совместимости)
        self.rest: HirifyRestClient | None = rest_client
        self._rest_owned = rest_client is None  # сами создали — сами закрываем
        self._rest_source: HirifyRestSource | None = None
        self._rest_key_warned = False
        # пауза квот официального API (429/quota_exhausted) — в БД, переживает раны
        self._quota_until = self._load_ts("hirify_quota_until")
        self._last_cookie_warn = 0.0
        self._last_automation_warn = 0.0
        # прошлый проход фида — из БД (переживает эстафету ранов): от него
        # считается граница свежести вакансий
        self._last_poll_ts = self._load_ts("last_poll_ts")
        # расписание фидов (30.12): у ТГ-каналов и hirify-фида РАЗНЫЕ ритмы —
        # каналы читаются анонимно каждые tg_poll_minutes, hirify — «суточный
        # цикл человека» poll_minutes. next — когда фид снова читать в
        # фоновом цикле (source=auto; /fresh и ручные проходы обходят гейт),
        # last — курсор свежести фида (граница «после прошлого прохода
        # ЭТОГО фида», общий last_poll здесь ложно резал бы hirify при
        # частых ТГ-проходах). Переживают только внутри рана — межрановая
        # эстафета живёт обычными ключами БД (last_poll_ts, дедуп).
        self._feed_next: dict[str, float] = {}
        self._feed_last: dict[str, float] = {}
        # курсоры «до этого прохода» (снапшот _feed_last на старте прохода —
        # для границы свежести: граница считается от ПРОШЛОГО чтения фида,
        # а не от текущего, иначе ритм режал бы своё же)
        self._feed_ref: dict[str, float] = {}
        # пауза после флага автоматизации — из БД (переживает замещение ранов).
        # Флаг относится к АККАУНТУ: смена cookie (ротация auth-воркфлоу /
        # /setcookie) — чистая история: эскалация и пауза сбрасываются, чтобы
        # свежий аккаунт не молчал сутки из-за прошлого.
        self._automation_until = self._load_ts("automation_until")
        self._automation_flag_count = int(self._load_ts("automation_flags"))
        self._automation_last_flag = self._load_ts("automation_last_flag")
        if self._automation_flag_count:
            flagged_fp = (self.db.get_setting("automation_cookie_fp") or "").strip()
            cur_cookie = getattr(self.client, "cookie", "") or ""
            cur_fp = self._cookie_fp(cur_cookie) if cur_cookie else ""
            # памяти «чей флаг» нет (до этой ревизии) или она указывает на
            # ДРУГОЙ аккаунт — считаем флаг чужим: свежая кука начинает с
            # чистой истории (цена ошибки — один лишний 403, не сутки тишины)
            if cur_fp and (not flagged_fp or flagged_fp != cur_fp):
                log.info("Смена cookie hirify: сбрасываю память флага "
                         "автоматизации прошлого аккаунта (флагов было %d)",
                         self._automation_flag_count)
                self._automation_until = 0.0
                self._automation_flag_count = 0
                self._automation_last_flag = 0.0
                for key in ("automation_until", "automation_flags",
                            "automation_last_flag"):
                    self.db.set_setting(key, "0")
        # legacy-БД (до ревизии с памятью эскалации) не хранила время флага:
        # прикидываем его по паузе (until ≈ момент флага + ступень(count)).
        # Лучше считать флаг «недавним», чем «давним» — лестница эскалации
        # при повторах не должна скатываться к минимуму из-за старой БД.
        if self._automation_flag_count and not self._automation_last_flag and self._automation_until:
            step = AUTOMATION_BACKOFF_MIN[
                min(self._automation_flag_count - 1, len(AUTOMATION_BACKOFF_MIN) - 1)]
            self._automation_last_flag = max(0.0, self._automation_until - step * 60)
            self.db.set_setting("automation_last_flag", str(int(self._automation_last_flag)))
        # квоты запросов от имени аккаунта: час — в памяти, сутки — в БД
        # (переживают замещение ранов, как и пауза автоматизации)
        self._auth_hour_ts: list[float] = []
        self._auth_day = int(self._load_ts("auth_views_count"))
        self._auth_day_date = (self.db.get_setting("auth_views_date") or "").strip()
        # бесплатные попытки /contacts (3/сутки): подсказка в памяти, истина —
        # remaining_attempts ответа; сброс в полночь UTC. Локальный счётчик —
        # в БД (T6): раны замещают друг друга, чтобы не гадать, сколько осталось
        self._attempts_day = _utc_today()
        self._free_attempts_left = max(
            0, FREE_ATTEMPTS_PER_DAY - self.db.contact_attempts_used(self._attempts_day))
        # «эпизод» протухшей сессии: до смены cookie повторных алертов нет,
        # /contacts не дёргаем вовсе (HirifySessionExpired без сети)
        self._session_alerted_cookie = ""
        self._session_expired_cookie = ""
        self._pause_just_expired = False
        self._running = False
        self._busy = False
        self._wake = asyncio.Event()
        self._bg_tasks: set[asyncio.Task] = set()  # сильные ссылки на fire-and-forget задачи
        # анонимный читатель ТГ-каналов (t.me/s/…) — лениво, если каналы заданы
        self._channels: ChannelClient | None = None
        # окна над курсором чатов-источников (в памяти; переживать эстафету
        # ранов не обязаны — курсор в БД, окно лишь ускорение догонa)
        self._group_windows: dict[str, int] = {}

    def mod_sender(self) -> VacancySender:
        """Отправитель панелей модерации: витрина предложки или основной бот."""
        return self.moderation_sender or self.sender

    @property
    def busy(self) -> bool:
        """Идёт ли прямо сейчас проход poll_once (чтобы не запускать параллельно)."""
        return self._busy

    @property
    def last_poll_ts(self) -> float:
        """Когда закончился последний проход (для кулдауна /fresh)."""
        return self._last_poll_ts

    @property
    def automation_left_sec(self) -> float:
        """Сколько ещё держится пауза после флага автоматизации (для /status и /fresh)."""
        return max(0.0, self._automation_until - time.time())

    # ------------------------------------------------- rest-эпоха (официальный API)

    def _ensure_rest(self) -> HirifyRestClient:
        """Ленивая инициализация клиента (если не передали снаружи)."""
        if self.rest is None:
            self.rest = HirifyRestClient(self.cfg)
            self._rest_owned = True
        return self.rest

    @property
    def rest_source(self) -> HirifyRestSource:
        """Источник вакансий официального API (лениво, один на монитор)."""
        if self._rest_source is None:
            self._rest_source = HirifyRestSource(self.cfg, self._ensure_rest(), self.db)
        return self._rest_source

    @property
    def quota_left_sec(self) -> float:
        """Остаток паузы квот официального API (для /status и кнопки)."""
        return max(0.0, self._quota_until - time.time())

    def _quota_paused(self) -> bool:
        return self._quota_until > time.time()

    def rest_quota_pause(self, e: HirifyQuotaError) -> float:
        """Квота исчерпана: пауза до reset_at/Retry-After, ОДНА строка лога,
        флаг в БД (переживает замещение ранов), БЕЗ ретраев в цикле —
        доставка карточек продолжается без контактов. Возврат — unix-время конца."""
        until = time.time() + max(float(e.retry_after or 0.0), 60.0)
        try:  # reset_at из /me точнее заголовка — если /me уже спрашивали
            reset = self._ensure_rest().reset_at()
        except Exception:  # noqa: BLE001 — кэша /me может не быть
            reset = None
        if reset and reset > time.time():
            until = reset
        self._quota_until = until
        self.db.set_setting("hirify_quota_until", str(int(until)))
        log.warning(
            "Квота hirify исчерпана (%s) — Agent API на паузе до %s UTC; "
            "доставка продолжается, контакты — кнопкой/резолвом",
            e.code, datetime.fromtimestamp(until, tz=timezone.utc).strftime("%d.%m %H:%M"),
        )
        return until

    def _warn_rest_key(self, e: RestAuthError) -> None:
        """Ключ не принимается: одно предупреждение за ран (не спамим каждый проход)."""
        if self._rest_key_warned:
            return
        self._rest_key_warned = True
        log.error("Ключ hirify Agent API не принимается (%s) — проверьте HIRIFY_AGENT_KEY; "
                  "работаю без reveal (контакты — резолв/кнопка)", e.code)
        self._fire_and_forget_text(
            self._ops_recipients(self.db.subscriber_settings()),
            "⚠️ Ключ hirify Agent API не принимается — контакты доступны только "
            "через резолв. Проверьте <code>HIRIFY_AGENT_KEY</code> (hirify.me/mcp-api).",
        )

    async def _rest_pass_begin(self) -> None:
        """Начало rest-прохода: ОДИН /me (лимиты/остатки/квоты). Квота уже
        исчерпана на сервере — пауза до reset_at сразу. Строка расхода
        логируется в КОНЦЕ прохода (poll_once) — с учётом этого прохода."""
        if not self.cfg.hirify_agent_key:
            return  # деградированный режим: предупреждение уже было на старте
        try:
            await asyncio.to_thread(self._ensure_rest().account)
        except RestAuthError as e:
            self._warn_rest_key(e)
        except HirifyQuotaError as e:
            self.rest_quota_pause(e)
        except HirifyApiError as e:
            log.warning("/me не ответил (%s) — расход считаю по локальным счётчикам", e.code)

    def _rest_pass_end_log(self) -> None:
        """КОНЕЦ rest-прохода: ОДНА строка расхода за сутки —
        requests=N/4500 reveal=M (+остаток из /me, если известен)."""
        if not self.cfg.hirify_agent_key:
            return
        line = self._ensure_rest().spend_line()
        try:
            remaining = self._ensure_rest().remaining()
        except Exception:  # noqa: BLE001 — остаток не критичен
            remaining = None
        if remaining is not None:
            line += f", по /me осталось {remaining}"
        log.info("hirify API сутки: %s", line)

    def _contacts_pass_log(self, stats: dict) -> None:
        """(T5) ОДНА строка прохода бесплатной эпохи контактов: что прошли по
        вёдрам, что взяли и чем, сколько попыток осталось, жива ли сессия.

        attempts_left — подсказка из памяти (истина — remaining_attempts
        ответа сервера); session=expired — был 401 на /contacts (алерт
        админу уже улетел, до /setcookie /contacts не дёргается)."""
        session = "expired" if stats.get("session_expired") else "ok"
        log.info(
            "hirify pass: fetched=%d telegram=%d scout=%d contacts_free=%d"
            " contacts_attempt=%d contacts_resolved=%d skip_no_contact=%d"
            " attempts_left=%d session=%s",
            stats.get("total", 0), stats.get("telegram", 0), stats.get("scout", 0),
            stats.get("contacts_free", 0), stats.get("contacts_attempt", 0),
            stats.get("contacts_resolved", 0), stats.get("skip_no_contact", 0),
            self._free_attempts_left, session,
        )

    def _channel_client(self) -> ChannelClient:
        """Анонимный читатель t.me/s/<канал> — общий для ТГ-источников и резолва."""
        if self._channels is None:
            self._channels = ChannelClient(self.cfg)
        return self._channels

    async def _collect_rest_feed(self, feed) -> list:
        """(1-rest) один раздел каталога через официальный API: свежие
        ПОЛНЫЕ вакансии (листинг → дедуп → detail; reveal здесь нет)."""
        since = None
        if self.cfg.fresh_window_min > 0:
            since = datetime.fromtimestamp(self._fresh_threshold_ts(), tz=timezone.utc)
        try:
            details = await self.rest_source.fetch_new(since, feed)
        except HirifyQuotaError as e:
            self.rest_quota_pause(e)
            return []
        except RestAuthError as e:
            self._warn_rest_key(e)
            return []
        except Exception as e:  # noqa: BLE001 — раздел упал — другие живут
            log.error("Раздел «%s» через REST не прочитан: %s", feed.key, e)
            return []
        out = []
        for d in details:
            card = d.card
            out.append((card.vacancy_id, card.short_slug, card.public_url, feed,
                        card.raw, d))
        return out

    async def _process_rest_job(self, job_id: int, slug: str, url: str, feed, item: dict,
                                detail, subscribers: list[dict], stats: dict) -> bool:
        """(3-rest) вакансия официального API: префильтр → адресаты → строгие
        фильтры → политика контактов (T3: кэш → бесплатное ведро → бережёные
        free_attempt → резолв; Plus-ключ — прежний reveal) → доставка.

        Контактов нет у автора (contacts_type пуст) — карточка «некуда
        откликаться» не нужна вовсе; не добыли — карточка с кнопкой
        (reveal по нажатию или ссылка на публичную страницу без ключа).
        Строгие фильтры — ДО контактов: попытки бесплатного аккаунта не
        тратятся на вакансии, которые до подписчиков не дойдут."""
        self.db.add_job(job_id, slug, url, source="hirify_rest", vacancy_id=job_id)
        stats["total"] += 1
        if detail is None:  # источник не смог открыть карточку — ретрай следующим проходом
            self.db.mark_job(job_id, "fetch_failed")
            stats["fetch_failed"] += 1
            return False

        # источник прохода — для строки наблюдаемости (T5): бесплатное ведро
        # против «платного моря» scout/global (считаем все взятые из каталога)
        src = (detail.card.source or "").lower()
        if src in self.cfg.hirify_free_sources:
            stats["telegram"] += 1
        elif src in RESOLVE_ONLY_SOURCES:
            stats["scout"] += 1

        # дешёвый префильтр по элементу каталога (без затрат бюджета)
        reason = self._prefilter_reason(item, feed)
        if reason:
            self.db.mark_job(job_id, reason)
            stats["filtered"] += 1
            log.debug("job %d: префильтр фида → %s (без доставки)", job_id, reason)
            return False

        recipients = self._recipients_for_key(feed.key, subscribers)
        if not recipients:
            self.db.mark_job(job_id, "sent")
            stats["no_audience"] += 1
            return False

        v = vacancy_from_rest_detail(detail, feed)

        # строгие фильтры ДО контактов (см. докстринг)
        skip = self._strict_filter_reason(v, feed)
        if skip:
            self.db.mark_job(job_id, skip)
            stats["filtered"] += 1
            log.debug("job %d: строгий фильтр → %s", job_id, skip)
            return False

        # политика контактов (T3); протухшая сессия — наверх: вакансия ждёт
        # свежей cookie (fetch_failed), тишины не будет
        try:
            got = await self._prefetch_contacts(detail, stats)
        except HirifySessionExpired as e:
            self._on_session_expired(job_id, stats, e)
            return False

        if got:
            v.contacts = detail.contacts
            self.db.update_job_parsed(
                job_id, title=v.title, company=v.company, salary=v.salary,
                tg_contacts=self._tg_contacts_json(v),
            )
            log.info("job %d: контакты получены — карточка с «Написать рекрутеру»", job_id)
        elif not detail.has_contacts:
            # КОНТАКТОВ НЕТ ВООБЩЕ (contacts_type пуст): карточка «некуда
            # откликаться» не нужна — как у TG-постов без контакта
            self.db.update_job_parsed(job_id, title=v.title, company=v.company, salary=v.salary)
            self.db.mark_job(job_id, "skipped_no_contact")
            stats["skipped"] += 1
            log.debug("job %d: contacts_type пуст — контактов нет, пропускаю", job_id)
            return False
        else:
            v.contacts_by_button = True
            v.reveal_available = bool(self.cfg.hirify_agent_key) \
                and self.cfg.effective_contacts_mode != "off"
            self.db.update_job_parsed(job_id, title=v.title, company=v.company, salary=v.salary)
            stats["button"] += 1
            log.info("job %d: контакты не получены — карточка с кнопкой (%s)", job_id,
                     "reveal по нажатию" if v.reveal_available else "открыть на hirify")
        await asyncio.sleep(self.cfg.fetch_delay_sec)  # вежливость между вакансиями
        await self._deliver_vacancy(job_id, v, recipients, stats)
        return False

    # --------------------------------------- политика контактов (бесплатная эпоха)

    async def _prefetch_contacts(self, job, stats: dict) -> bool:
        """(T3) Контакты бесплатного аккаунта, порядок строгий:

        0. contacts_type пуст — у автора контактов нет, не тратить ничего;
           кэш — повторно одни и те же контакты не достаём (для free_attempt
           это деньги); Plus-ключ — прежний reveal-конвейер Agent API;
        1. бесплатное ведро (HIRIFY_FREE_SOURCES, source=telegram ↔
           access_type=free_vacancy) — безлимит, берём всегда;
        2. платное ведро — попытки бережём: free_only → мимо; scout/global и
           contacts_type=[url] → только резолв; свои источники (hirify/ru/
           ru_global) — одна попытка, если остаток больше CONTACTS_MIN_ATTEMPTS;
        3. резолв в исходный ТГ-пост (без cookie и попыток).

        job — VacancyDetail (contacts_type/source/slug/contacts). True —
        контакты приделаны (карточка с «Написать рекрутеру»). Протухшая
        сессия пробрасывается наверх (алерт админу + fetch_failed)."""
        # политика бесплатного пути выключена — контакты не достаём вовсе
        # (Plus-путь живёт по CONTACTS_MODE, как раньше)
        if not self.cfg.hirify_agent_key and self.cfg.contacts_policy == "off":
            return False

        # 0. Контактов не было у автора — не тратить ничего.
        if not job.contacts_type:
            stats["skip_no_contact_type"] += 1
            return False

        vid = job.card.vacancy_id
        if vid:
            cached = self.db.get_resolved(vid)
            if cached and cached.get("contacts"):
                job.contacts = contacts_from_cached(cached["contacts"])
                stats["prefetch"] += 1
                log.debug("job %d: контакты из кэша (%s)", vid, cached.get("source"))
                return True

        # Plus-ключ: прежний конвейер reveal (Agent API — не для бесплатного
        # аккаунта, но имеющим ключ поведение не меняем)
        if self.cfg.hirify_agent_key:
            found = await self._rest_contacts(vid, job, stats)
            if found:
                job.contacts = found
                return True
            return False

        # 1. Бесплатное ведро: безлимит, берём всегда.
        if job.source in self.cfg.hirify_free_sources:
            res = await self._contacts_call(job, stats)
            if res is not None and res.access_type:
                self.db.set_job_access_type(job.card.vacancy_id, res.access_type)
            if res is not None and res.contacts:
                self._store_contacts(job, res.contacts, "free_vacancy",
                                     "contacts_free", stats)
                return True
            # пусто в бесплатном ведре (или сбой) -> падаем в резолв, не в счётчик
            return await self._resolve_contacts(job, stats)

        # 2. Платное ведро: бесплатные попытки бережём.
        if self.cfg.contacts_policy == "free_only":
            stats["skip_paid_source"] += 1
            return False

        # scout/global — «платное море» (223k карьерных url, они и так в
        # apply_url): попытки не тратим, контакт только резолвом (T4)
        if job.source in RESOLVE_ONLY_SOURCES:
            return await self._resolve_contacts(job, stats)

        # contacts_type=[url] — контакт это ссылка на карьерную страницу,
        # она уже лежит в apply_url: попытку не тратим
        if self._url_only_contacts(job):
            return await self._resolve_contacts(job, stats)

        if self._free_attempts_left > self.cfg.contacts_min_attempts:
            res = await self._contacts_call(job, stats)
            # попытка потрачена даже при пустом ответе — локальный счётчик (T6)
            self.db.bump_contact_attempt(self._attempts_day)
            if res is not None and res.access_type:
                self.db.set_job_access_type(job.card.vacancy_id, res.access_type)
            if res is not None and res.exhausted:
                self._free_attempts_left = 0
                stats["attempts_exhausted"] += 1
                return await self._resolve_contacts(job, stats)
            if res is not None and res.remaining_attempts is not None:
                self._free_attempts_left = res.remaining_attempts
            if res is not None and res.contacts:
                self._store_contacts(job, res.contacts, "free_attempt",
                                     "contacts_attempt", stats)
                return True

        return await self._resolve_contacts(job, stats)

    @staticmethod
    def _url_only_contacts(job) -> bool:
        """Контакт вакансии — только карьерная ссылка (contacts_type=[url]):
        она и так в apply_url карточки, попытку на неё не тратим."""
        types = {t.strip().lower() for t in (job.contacts_type or "").split(",")}
        return types == {"url"}

    async def _contacts_call(self, job, stats: dict) -> ContactsResult | None:
        """Один вызов POST /api/vacancies/{slug}/contacts (клиент синхронный
        → to_thread) с гигиеной бесплатной эпохи: без cookie не ходим,
        известную-протухшую сессию не дёргаем (HirifySessionExpired без
        сети), сбой сети/флага — не ошибка (резолв). None — «не сходили»."""
        if not self.client.has_cookie:
            log.debug("vacancy %s: /contacts без cookie невозможен — резолв", job.slug)
            return None
        if self.automation_left_sec > 0:
            # пауза флага ЭТОГО аккаунта ещё действует: в сеть не ходим —
            # каждый POST по помеченному аккаунту лишь подтверждает флаг
            log.debug("vacancy %s: /contacts на паузе флага (ещё %.0f мин) — резолв",
                      job.slug, self.automation_left_sec / 60)
            return None
        if self._session_expired_cookie and self._session_expired_cookie == self.client.cookie:
            # сессия уже известна как протухшая (до /setcookie): в сеть не
            # ходим, наверх — вакансия ждёт свежей сессии (fetch_failed)
            raise HirifySessionExpired(
                "сессия hirify известна как протухшая — обновите через /setcookie")
        try:
            return await asyncio.to_thread(self.client.contacts, job.slug)
        except HirifyAttemptsExhausted:
            # клиент помнит исчерпание этого дня — не дёргаем до сброса
            # (страховка: обычно _free_attempts_left блокирует раньше)
            self._free_attempts_left = 0
            stats["attempts_exhausted"] += 1
            return ContactsResult((), None, 0, exhausted=True)
        except HirifyAutomationError as e:
            minutes = self.register_automation_hit(e, [])
            self._warn_automation_flagged()
            log.warning("vacancy %s: /contacts поймал флаг автоматизации — пауза %d мин, дальше резолв",
                        job.slug, minutes)
            return None
        except HirifyError as e:
            # сеть/таймаут/5xx/битый формат — не роняем доставку: резолв
            log.debug("vacancy %s: /contacts не удался (%s) — резолв", job.slug, e)
            return None

    def _store_contacts(self, job, found: tuple, origin: str,
                        stat_key: str, stats: dict) -> None:
        """Материализовать добытые через /contacts контакты: на вакансию
        (job.contacts → карточка «Написать рекрутеру»), в кэш и таблицу
        контактов БД с происхождением origin (T6), в статистику прохода."""
        tg = [c.as_tg(origin) for c in found]
        job.contacts = tg
        self.db.save_resolved(job.card.vacancy_id, job.slug,
                              cached_as_json(tg), origin, 1.0)
        self.db.save_contacts(job.card.vacancy_id, cached_as_json(tg), origin)
        stats[stat_key] += 1
        stats["prefetch"] += 1

    async def _resolve_contacts(self, job, stats: dict) -> bool:
        """(T3·резолв) Контакт в исходном Telegram-посте (без cookie и
        попыток): отпечаток вокруг %contact_placeholder% + заголовок,
        поиск в application_channel и каналах CONTACTS_RESOLVE_CHANNELS
        (анонимно, t.me/s/). Пусто — не ошибка: карточка уйдёт с кнопкой."""
        if self.cfg.contacts_policy == "off" or not (
            job.application_channel or self.cfg.contacts_resolve_channels
        ):
            stats["skip_no_contact"] += 1
            return False
        resolved, score = await self._resolve_contacts_rest(job)
        if resolved:
            job.contacts = resolved
            self.db.save_resolved(job.card.vacancy_id, job.slug,
                                  cached_as_json(resolved), "resolve", score)
            self.db.save_contacts(job.card.vacancy_id,
                                  cached_as_json(resolved), "resolve")
            stats["contacts_resolved"] += 1
            stats["prefetch"] += 1
            return True
        stats["skip_no_contact"] += 1
        return False

    def _on_session_expired(self, job_id: int, stats: dict, e: Exception) -> None:
        """Протухшая сессия (401 на /contacts): вакансия — fetch_failed
        (ретрай после /setcookie), ОДИН алерт админу, session=expired в
        строке прохода. Остаток прохода /contacts не дёргает вовсе."""
        stats["session_expired"] = True
        self._session_expired_cookie = self.client.cookie
        self.db.mark_job(job_id, "fetch_failed")
        stats["fetch_failed"] += 1
        log.error("Сессия hirify (cookie) не принимается: %s — обновите через /setcookie", e)
        self._warn_session_expired()

    def _warn_session_expired(self) -> None:
        """Алерт о протухшей cookie — ОДИН раз до успешного обновления:
        смена cookie командой /setcookie снова разрешает алерт."""
        cookie = self.client.cookie
        if not cookie or self._session_alerted_cookie == cookie:
            return
        self._session_alerted_cookie = cookie
        from . import texts

        self._fire_and_forget_text(
            self._ops_recipients(self.db.subscriber_settings()),
            texts.SESSION_EXPIRED_HINT,
        )

    @staticmethod
    def _cookie_fp(cookie: str) -> str:
        """Отпечаток cookie (sha1/16) — ключ памяти «какой аккаунт во флаге»."""
        return hashlib.sha1((cookie or "").encode()).hexdigest()[:16]

    def _warn_automation_flagged(self) -> None:
        """Алерт: hirify пометил аккаунт automation_detected — /contacts
        закрыт, контакты деградировали до резолва. ОДИН раз на куку:
        отпечаток куки хранится в БД (переживает замещение ранов), ротация
        auth-воркфлоу даёт новую куку — алерт снова разрешён."""
        cookie = self.client.cookie
        if not cookie:
            return
        fp = self._cookie_fp(cookie)
        if self.db.get_setting("automation_alerted_fp", "") == fp:
            return
        self.db.set_setting("automation_alerted_fp", fp)
        # память «флаг у ЭТОГО аккаунта» — для сброса эскалации при ротации
        self.db.set_setting("automation_cookie_fp", fp)
        from . import texts

        self._fire_and_forget_text(
            self._ops_recipients(self.db.subscriber_settings()),
            texts.AUTOMATION_FLAG_HINT,
        )

    def _reset_attempts_day_if_due(self) -> None:
        """Полночь UTC — новые сутки: счётчик бесплатных попыток снова 3
        (подсказка; истину скажет remaining_attempts первого ответа)."""
        today = _utc_today()
        if today == self._attempts_day:
            return
        self._attempts_day = today
        self._free_attempts_left = FREE_ATTEMPTS_PER_DAY
        log.info("Полночь UTC: счётчик бесплатных попыток контактов сброшен (%d)",
                 FREE_ATTEMPTS_PER_DAY)

    async def _rest_contacts(self, job_id: int, detail, stats: dict) -> list:
        """(3-rest·контакты) порядок T4: кэш resolved → reveal (режим reveal,
        ключ есть, квота не на паузе) → резолв в исходный ТГ-пост → пусто.
        Пустой результат — не ошибка: карточка уйдёт с кнопкой."""
        mode = self.cfg.effective_contacts_mode
        if mode == "off":
            return []
        vid = detail.card.vacancy_id
        # повторный reveal одного vacancy_id — НИКОГДА: сначала кэш
        cached = self.db.get_resolved(vid)
        if cached and cached.get("contacts"):
            log.debug("job %d: контакты из кэша (%s)", job_id, cached.get("source"))
            stats["prefetch"] += 1  # контакт приделан до доставки — без сети
            return contacts_from_cached(cached["contacts"])

        contacts: list = []
        if mode == "reveal" and not self._quota_paused():
            try:
                found = await asyncio.to_thread(self._ensure_rest().reveal, vid)
            except HirifyQuotaError as e:
                self.rest_quota_pause(e)
                return []  # пауза до reset_at, НЕ ретраить в цикле
            except RestAuthError as e:
                self._warn_rest_key(e)
                # ключ не работает — ниже резолв (он без ключа)
            except HirifyApiError as e:
                log.warning("job %d: reveal не удался (%s) — пробую резолв", job_id, e.code)
            else:
                if found:
                    contacts = [c.as_tg() for c in found]
                    self.db.save_resolved(vid, detail.card.slug,
                                          cached_as_json(contacts), "reveal", 1.0)
                    stats["prefetch"] += 1
                    return contacts
                log.info("job %d: reveal вернул пусто — пробую резолв", job_id)

        resolved, score = await self._resolve_contacts_rest(detail)
        if resolved:
            self.db.save_resolved(vid, detail.card.slug,
                                  cached_as_json(resolved), "resolve", score)
            stats["prefetch"] += 1
            return resolved
        return []

    async def _resolve_contacts_rest(self, detail) -> tuple[list, float]:
        """Резолв контакта в исходном Telegram-посте (без ключа): отпечаток
        вокруг %contact_placeholder% + заголовок, поиск в application_channel
        и запасных каналах (анонимно, t.me/s/)."""
        if not (detail.application_channel or self.cfg.contacts_resolve_channels):
            return [], 0.0
        try:
            return await resolve_contacts(detail, self.cfg, self._channel_client())
        except Exception as e:  # noqa: BLE001 — резолв не должен ронять доставку
            log.warning("Резолв контактов не удался: %s", e)
            return [], 0.0

    # --------------------------------------------- кнопка «Показать контакты»

    def auth_quota_block(self) -> str | None:
        """Публичная обёртка квот auth-просмотров для callback-хендлера.

        Возвращает строку-причину, если часовой/суточный лимит исчерпан,
        иначе None (кнопка «Показать контакты» может сделать запрос).
        """
        return self._auth_quota_block()

    def register_automation_hit(self, e: Exception, chat_ids: list[int]) -> int:
        """Флаг automation_detected из кнопки «Показать контакты».

        Ставит эскалирующую паузу (в БД — переживает замещение ранов) и
        предупреждает перечисленные чаты. Возвращает длительность, мин.
        """
        return self._register_automation(e, [{"chat_id": cid} for cid in chat_ids])

    def automation_recovered(self) -> None:
        """Успешный auth-просмотр по кнопке после флага — сайт снял ограничение
        (сброс эскалации по правилам памяти 48 ч)."""
        self._automation_healed([], announce=False)

    def auth_view_spent(self) -> None:
        """Публичная обёртка счётчика auth-просмотров для callback-хендлера."""
        self._auth_view_spent()

    # ---------------------------------------------------------------- API

    @property
    def paused(self) -> bool:
        return self.db.get_setting("paused", "0") == "1"

    def pause(self) -> None:
        self.db.set_setting("paused", "1")

    def resume(self) -> None:
        self.db.set_setting("paused", "0")
        self.nudge()  # проснулись — проверяем фид сразу, без ожидания интервала

    def nudge(self) -> None:
        """Попросить цикл проверить фид при первой возможности (не чаще раза в минуту)."""
        if self._busy:
            return  # проход и так идёт — всё найдёт
        if time.time() - self._last_poll_ts < NUDGE_COOLDOWN_SEC:
            return
        self._wake.set()

    def next_interval(self, stats: dict) -> float:
        """Сколько ждать до следующего прохода.

        Ключ к «карточка приходит сразу, как только найдена": если в прошлом
        проходе было новое (отправили или отфильтровали) — пересматриваем фид
        уже через FAST_POLL_SEC секунд, а не через полный интервал.
        """
        if stats.get("total", 0) >= self.cfg.max_per_poll:
            return self.cfg.fast_poll_sec  # пачка не влезла в лимит — догоняем быстро
        if stats.get("sent", 0) > 0 or stats.get("total", 0) > 0:
            return self.cfg.fast_poll_sec  # было движение — вдруг появилось ещё
        return self.cfg.poll_minutes * 60

    def _post_poll_wait(self, stats: dict) -> float:
        """Интервал сна после прохода — с «человеческим» джиттером и суточным ритмом.

        Ровный метроном «раз в N минут, круглые сутки» — верный способ
        получить флаг automation_detected: так не browse'ит ни один человек.
        Поэтому базовый интервал гуляет (×0.8–1.35), а ночью (01:00–07:00 МСК)
        «тихие» проходы удлиняются втрое — как спящий человек. Быстрые
        повторы после находок не замедляются: ночной «хвост пачки» тоже
        надо добрать. Пока сайт держит флаг — фиды дёргаем редко и
        просыпаемся точно к концу паузы.
        """
        if stats.get("automation_pause"):
            left = self.automation_left_sec
            if left > 0:
                return min(AUTOMATION_POLL_SEC, left + 30.0)
        base = self.next_interval(stats)
        if base >= self.cfg.poll_minutes * 60:
            base *= self._night_slowdown()  # ночью «спим» — интервал ×3
        return max(60.0, base * random.uniform(*POLL_JITTER))

    def _night_slowdown(self) -> float:
        """Во сколько раз удлинять «тихие» ночные проходы (днём — 1.0)."""
        h = _msk_hour()
        return NIGHT_SLOWDOWN if NIGHT_HOURS[0] <= h < NIGHT_HOURS[1] else 1.0

    @staticmethod
    def _today_msk() -> str:
        """Дата (YYYY-MM-DD) по МСК — метка «сегодня уже мели»."""
        return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))

    def _morning_sweep_due(self) -> bool:
        """Первый за день проход ПОСЛЕ ночи (час ≥ 7 МСК) и глубокая проверка
        сегодня ещё не была. Ночью и до неё — False: разборка ночного бэклога
        на утреннем проходе, а не среди ночи.
        """
        if _msk_hour() < NIGHT_HOURS[1]:
            return False
        return self.db.get_setting("deep_sweep_date", "") != self._today_msk()

    def _db_prune_due(self) -> bool:
        """Гигиена БД раз в сутки: вакансии старше DB_PRUNE_DAYS дней не
        нужны дедупу (фид отдаёт только свежие страницы), файл БД коммитится
        в git и не должен расти вечно. Проверка чистая (метка ставится
        ПОСЛЕ чистки, как у «метлы»): оборванный на середине ран повторит
        чистку следующим проходом — DELETE идемпотентен, дублей не будет.
        """
        if self.cfg.db_prune_days <= 0:
            return False
        return self.db.get_setting("db_prune_date", "") != self._today_msk()

    def _db_prune(self) -> None:
        """Одна чистка: старьё прочь + VACUUM; метка дня ставится после.
        Отдельный метод — для тестов."""
        removed = self.db.prune_jobs(self.cfg.db_prune_days)
        self.db.set_setting("db_prune_date", self._today_msk())
        if removed:
            log.info("Гигиена БД: удалено %d вакансий старше %.0f дн. (VACUUM вернул место файлу)",
                     removed, self.cfg.db_prune_days)
        else:
            log.debug("Гигиена БД: удалять нечего (все вакансии свежее %.0f дн.)", self.cfg.db_prune_days)

    async def _sleep(self, seconds: float) -> None:
        """Сон, который можно прервать: /resume, /start (nudge) или stop()."""
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(1.0, seconds))
        except asyncio.TimeoutError:
            pass
        self._wake.clear()  # гасим событие после ожидания, чтобы не потерять nudge

    async def run_forever(self) -> None:
        """Фоновая задача: адаптивный цикл. Запускается из main().

        Обычный ритм — раз в POLL_MINUTES минут; сразу после находки —
        повторная проверка через FAST_POLL_SEC секунд, чтобы новые карточки
        уходили практически в момент появления на сайте. ТГ-каналы —
        расписание TG_POLL_MINUTES (анонимно, по умолчанию каждые 10 мин):
        сон цикла не длиннее ближайшего фида по расписанию.
        """
        self._running = True
        log.info(
            "Мониторинг запущен: hirify каждые %.0f мин., ТГ-каналы каждые %.0f мин., повтор после находки — через %.0f c",
            self.cfg.poll_minutes, self.cfg.tg_poll_minutes, self.cfg.fast_poll_sec,
        )
        if self._automation_until > time.time():
            log.warning(
                "Подхватил паузу после флага автоматизации из БД (ещё %.0f мин) — вакансии подождут",
                self.automation_left_sec / 60,
            )
        while self._running:
            wait = self.cfg.poll_minutes * 60
            if not self.paused:
                try:
                    stats = await self.poll_once(source="auto")
                    wait = self._post_poll_wait(stats)
                except Exception:  # noqa: BLE001
                    log.exception("Цикл мониторинга упал с ошибкой")
            # регулярные отчёты конвейера канала (вечерний дайджест — 21:00,
            # недельная аналитика — воскресенье): проверка каждый проход,
            # независимо от паузы мониторинга — посты уже в канале
            try:
                await maybe_scheduled(self.cfg, self.db, self.sender)
            except Exception:  # noqa: BLE001
                log.exception("Регулярные отчёты канала не отработали")
            due = self._earliest_feed_wait()   # не спать дольше ТГ-ритма:
            if due is not None and due < wait: # канал с постом 10-минутной
                wait = due                     # давности ждёт карты каждую мин
            await self._sleep(wait)
        log.info("Мониторинг остановлен")

    def stop(self) -> None:
        self._running = False
        self._wake.set()  # разбудить сон, чтобы цикл завершился сразу

    async def aclose(self) -> None:
        """Закрыть сессии: ТГ-каналы и rest-клиент, созданный монитором
        (клиент, переданный снаружи, закрывает владелец — main.py)."""
        if self._channels is not None:
            await self._channels.close()
            self._channels = None
        if self._rest_owned and self.rest is not None:
            self.rest.close()
            self.rest = None
            self._rest_owned = False

    @staticmethod
    def _new_stats() -> dict:
        return {
            "total": 0, "sent": 0, "skipped": 0, "filtered": 0, "failed": 0,
            "stale": 0, "fetch_failed": 0, "send_failed": 0, "no_audience": 0,
            "anon": 0, "button": 0, "prefetch": 0, "cookie_warn": False,
            "automation_pause": False,
            "quota_deferred": 0, "duplicates": 0,
            # бесплатная эпоха контактов (T3/T5): источники прохода и вёдра
            "telegram": 0, "scout": 0,
            "contacts_free": 0, "contacts_attempt": 0, "contacts_resolved": 0,
            "attempts_exhausted": 0, "skip_no_contact_type": 0,
            "skip_paid_source": 0, "skip_no_contact": 0,
            "session_expired": False,
        }

    @staticmethod
    def _recipients_for(v, subscribers: list[dict]) -> list[dict]:
        """Подписчики, которым интересен раздел этой вакансии.

        feeds=None — «по умолчанию» (все разделы бота); пустое множество —
        человек выключил всё; иначе — выбранные в /settings разделы.
        """
        return Monitor._recipients_for_key(v.feed_key, subscribers)

    @staticmethod
    def _recipients_for_key(feed_key: str, subscribers: list[dict]) -> list[dict]:
        """То же по ключу раздела (без вакансии): фильтр адресатов ДО
        открытия вакансии — не тратить ни GET, ни просмотры аккаунта."""
        out: list[dict] = []
        for s in subscribers:
            feeds = s.get("feeds")
            if feeds is not None and (feed_key or "") not in feeds:
                continue
            out.append(s)
        return out

    async def poll_once(self, source: str = "manual", limit: int | None = None) -> dict:
        """Один проход: фид → новые → парсинг → отправка подписчикам.

        Возвращает счётчики {total, sent, skipped, filtered, failed,
        fetch_failed, send_failed, no_audience, cookie_warn, automation_pause,
        quota_deferred, …} — полный набор см. _new_stats.
        """
        max_jobs = limit if limit is not None else self.cfg.max_per_poll
        if self._busy:
            log.warning("poll_once уже выполняется — пропускаю повторный запуск")
            return self._new_stats()
        self._busy = True
        stats = self._new_stats()
        try:
            stats = await self._poll_impl(source, max_jobs)
        finally:
            self._busy = False
            self._last_poll_ts = time.time()
            # в БД: следующий ран эстафеты продолжит отсчёт свежести с того же места
            self.db.set_setting("last_poll_ts", str(int(self._last_poll_ts)))
            # строки расхода — ровно по одной на проход, в КОНЦЕ (учитывают
            # этот проход): официальное API (Plus) и политика контактов (T5)
            if self.cfg.hirify_source_mode == "rest":
                try:
                    self._rest_pass_end_log()
                except Exception:  # noqa: BLE001 — лог не должен ронять цикл
                    log.exception("Не удалось записать строку расхода rest-API")
                self._contacts_pass_log(stats)
            # «сняли флаг»-сообщение — только про СВЕЖЕИСТЕКШУЮ паузу, один раз
            self._pause_just_expired = False
        return stats

    async def _poll_impl(self, source: str, max_jobs: int) -> dict:
        """Один проход, разложенный на именованные фазы (каждая — экран кода):

        _sweep_pages (гигиена БД + «метла» глубины) → _collect_links
        (источники) → _dedup_fresh (дедуп) → _apply_freshness (свежесть) →
        конвейер каждой вакансии: _process_channel_post (посты ТГ-каналов)
        или _process_hirify_job (элементы фида hirify).
        """
        stats = self._new_stats()

        # снапшот курсоров фидов ДО прохода: порог свежести «после прошлого
        # чтения ЭТОГО фида» — от снапшота, не от текущего (текущее — сейчас,
        # и ритм резал бы своё же)
        self._feed_ref = dict(self._feed_last)

        # полночь UTC — сброс суточного счётчика бесплатных попыток контактов
        self._reset_attempts_day_if_due()

        pages = self._sweep_pages()

        # rest-эпоха: один /me за проход + строка расхода (requests=N/4500
        # reveal=M); квота исчерпана на сервере — пауза до reset_at сразу
        if self.cfg.hirify_source_mode == "rest":
            await self._rest_pass_begin()

        links = await self._collect_links(pages, stats, source)
        if links is None:  # флаг автоматизации прилетел уже на запросе фида
            return stats

        fresh = self._apply_freshness(self._dedup_fresh(links), stats)

        # ДВИЖЕНИЕ ПОВЁРСТОВО (30.12): фид, где появились новые посты/вакансии,
        # переспрашиваем быстро (fast_poll_sec) — хвост пачки; тихие фиды
        # ждут своего полного интервала. Переполнение (len(fresh) ≥ max_jobs)
        # — пачка не влезла — тоже быстро все опрошенные фиды. Было глобально
        # «после находки — весь мир через 120 с», стало: только фиды с
        # движением (hirify без движения больше не дёргаем лишний раз).
        moved = {getattr(row[3], "key", "") or "" for row in fresh}
        moved.discard("")
        if moved:
            self._shorten_feed_wait(moved, self.cfg.fast_poll_sec * random.uniform(*POLL_JITTER))
        if len(fresh) >= max_jobs:
            self._shorten_feed_wait(
                set(self._feed_next.keys()), self.cfg.fast_poll_sec)

        if not fresh:
            log.debug("Новых вакансий нет")
            return stats

        # без подписчиков открывать вакансии смысла нет — экономим запросы
        subscribers = self.db.subscriber_settings()
        if not subscribers:
            log.debug("Подписчиков нет — новые вакансии пропускаю (вернутся как ретрай)")
            return stats

        # после флага «автоматизация» закрыты только auth-запросы (данные
        # вакансии и контакты от имени аккаунта) — АНОНИМНЫЙ путь (публичные
        # страницы вакансий) продолжает доставлять; ТГ-каналы и чаты под флаг
        # hirify не попадают — их обрабатываем всегда.
        tg_rows = [row for row in fresh
                   if getattr(row[3], "source", "hirify") in ("tg", "tg_group")]
        hy_rows = [row for row in fresh
                   if getattr(row[3], "source", "hirify") not in ("tg", "tg_group")]
        paused = time.time() < self._automation_until
        if paused and self.cfg.hirify_source_mode != "rest":
            log.info("Пауза после флага автоматизации (ещё %.0f мин) — вакансии hirify только через публичные страницы, auth не трогаем",
                     self.automation_left_sec / 60)
            stats["automation_pause"] = True

        fresh = tg_rows + hy_rows[:max_jobs]
        log.info("[%s] новых вакансий: %d (лимит %d, источники: %s)", source, len(fresh), max_jobs,
                 ", ".join(f.key for f in self.cfg.feeds))

        for job_id, slug, url, feed, item, detail in fresh:
            # пост ТГ-канала/сообщение чата: отдельный конвейер (детектор
            # вакансии → parse_vacancy_text → карточки), hirify-API не трогаем вовсе
            src = getattr(feed, "source", "hirify")
            if src == "tg":
                await self._process_channel_post(job_id, slug, url, feed, item, stats, subscribers)
                continue
            if src == "tg_group":
                await self._process_group_web_post(job_id, slug, url, feed, item, stats, subscribers)
                continue
            if await self._process_hirify_job(
                job_id, slug, url, feed, item, detail, subscribers, paused, len(fresh), stats,
            ):
                break  # квота/флаг — остаток пачки доберёт следующий проход
        return stats

    def _sweep_pages(self) -> int:
        """(0.5)+(0) подготовка прохода: гигиена БД и «метла» — сколько
        страниц фида читать.

        Гигиена БД — раз в сутки, ПЕРЕД основным разбором: старьё прочь +
        VACUUM сжимает файл ДО того, как этот ран закоммитит БД в git.
        Дедупу достаточно свежего окна, а раны замещают друг друга — маркер
        даты живёт в БД (см. _db_prune_due).

        «Метла» — глубокий первый проход (catchup_feed_pages), чтобы хвост
        бэклога не ушёл со страницы 1 навсегда. Два повода, один раз в сутки:
        (а) пауза автоматизации только что истекла — вакансии копились, пока
        сайт держал флаг; (б) утро после ночного затишья — «человек проснулся
        и пролистал ленту с запасом». Метка даты в БД — «метла» не
        повторяется каждый проход и переживает замещение ранов.
        """
        if self._db_prune_due():
            self._db_prune()
        pages = self.cfg.feed_pages
        if 0 < self._automation_until <= time.time():
            pages = max(pages, self.cfg.catchup_feed_pages)
            self._automation_until = 0.0
            self.db.set_setting("automation_until", "0")
            self.db.set_setting("deep_sweep_date", self._today_msk())
            self._pause_just_expired = True  # для единственного «сняли флаг»-сообщения
            log.info("Пауза автоматизации истекла — прохожу фид «метлой»: %d стр. на раздел", pages)
        elif self._morning_sweep_due():
            pages = max(pages, self.cfg.catchup_feed_pages)
            self.db.set_setting("deep_sweep_date", self._today_msk())
            log.info("Утренний проход после ночи — фид «метлой»: %d стр. на раздел", pages)
        return pages

    async def _collect_links(self, pages: int, stats: dict, source: str = "manual") -> Optional[list]:
        """(1) источники: ОФИЦИАЛЬНЫЙ REST API (режим rest) или cookie-фид
        (аварийный путь): только свежие ПОЛНЫЕ вакансии; ТГ-каналы —
        анонимное веб-превью t.me/s/<имя> (одна страница последних постов;
        «метла» глубины каналов не касается: свежесть постов ограничена
        окном FRESH_WINDOW_MIN).

        РАСПИСАНИЕ ФИДОВ (30.12): в фоновом цикле (source=auto) каждый фид
        ходит по СВОЕМУ ритму — анонимные ТГ-каналы/чаты каждые
        tg_poll_minutes (по умолчанию 10), hirify-фиды каждые poll_minutes
        («суточный цикл человека» — частота там защищает аккаунт от флага
        автоматизации, у t.me/s аккаунта нет вовсе). /fresh и ручные проходы
        читают всё сразу, гейт не действует.

        None — сайт пометил автоматизацию уже на запросе ФИДА (cookie-путь):
        пауза поставлена (см. _register_automation), проход останавливаем.

        Форма строки: (job_id, slug, url, feed, item, detail) — detail
        (VacancyDetail) заполнен только в rest-режиме, у ТГ-постов — None.
        """
        links: list[tuple[int, str, str, object, dict, object]] = []
        rest_mode = self.cfg.hirify_source_mode == "rest"
        gate = source == "auto"   # расписание — только фоновый цикл
        for feed in self.cfg.feeds:
            if gate and self._feed_next.get(feed.key, 0) > time.time():
                log.debug("Фид «%s»: не по расписанию ещё %.1f мин — пропускаю",
                          feed.key, (self._feed_next[feed.key] - time.time()) / 60)
                continue
            polled = time.time()
            if getattr(feed, "source", "hirify") == "tg_group":
                # чаты-источники: бот-участник (Bot API, хендлер групп в
                # handlers.py) читает мгновенно, а анонимный embed-проход
                # (app/tg_groups) добирает сообщения без бота в чате;
                # дедуп общий — job_id один (channel_job_id)
                for it in await self._collect_group_web_posts(feed):
                    mid = int(it.get("id") or 0)
                    if not mid:
                        continue
                    name = feed.channel or feed.key
                    links.append((
                        channel_job_id(name, mid),
                        f"{feed.key}-{mid}",
                        f"https://t.me/{name}/{mid}",
                        feed, it, None,
                    ))
                await asyncio.sleep(self.cfg.fetch_delay_sec)  # вежливость между чатами и каналами
                self._mark_feed_polled(feed, polled)
                continue
            if getattr(feed, "source", "hirify") == "tg":
                posts = await self._fetch_channel_posts(feed)
                for it in posts:
                    mid = int(it.get("id") or 0)
                    if not mid:
                        continue
                    name = feed.channel or feed.key
                    links.append((
                        channel_job_id(name, mid),
                        f"{feed.key}-{mid}",
                        f"https://t.me/{name}/{mid}",
                        feed, it, None,
                    ))
                await asyncio.sleep(self.cfg.fetch_delay_sec)  # вежливость между каналами
                self._mark_feed_polled(feed, polled)
                continue
            if rest_mode:
                links.extend(await self._collect_rest_feed(feed))
                await asyncio.sleep(self.cfg.fetch_delay_sec)  # вежливость между разделами
                self._mark_feed_polled(feed, polled)
                continue
            for page in range(1, max(1, pages) + 1):
                try:
                    items = await self.client.fetch_feed_api(feed, page)
                except HirifyAutomationError as e:
                    # флаг прилетел уже на запросе ФИДА: без паузы монитор
                    # продолжал бы дёргать закрытый API каждые 5 минут.
                    # Регистрируем так же, как для вакансий: пауза с эскалацией
                    # + предупреждение админу, проход останавливаем.
                    subscribers = self.db.subscriber_settings()
                    self._register_automation(e, subscribers)
                    stats["automation_pause"] = True
                    return None
                except HirifyError as e:
                    log.error("Не удалось загрузить фид «%s» (страница %d): %s", feed.key, page, e)
                    break
                for it in items:
                    try:
                        job_id = int(it.get("id") or 0)
                    except (TypeError, ValueError):
                        continue
                    if not job_id:
                        continue
                    full_slug = str(it.get("slug") or "")
                    short_slug = full_slug.split("-", 1)[1] if "-" in full_slug else full_slug
                    links.append((job_id, short_slug, f"{self.cfg.hirify_base}/jobs/{full_slug}", feed, it, None))
                if len(items) < 15:  # в странице фида 15 вакансий — дальше пусто
                    break
            self._mark_feed_polled(feed, polled)
        return links

    def _mark_feed_polled(self, feed, polled_at: float) -> None:
        """Фид прочитан сейчас: курсор свежести = время ЧТЕНИЯ, следующий
        опрос — через интервал фида (ТГ быстрый, hirify «человеческий»,
        ночью ×3). Движение фида потом СОКРАТИТ интервал (хвост пачки)."""
        self._feed_last[feed.key] = polled_at
        self._feed_next[feed.key] = polled_at + self._feed_poll_interval(feed)

    def _feed_poll_interval(self, feed) -> float:
        """Интервал до следующего опроса фида, с джиттером.

        ТГ-каналы/чаты (анонимные t.me/s, tg_poll_minutes): ночью НЕ
        замедляются — «человеческий» ритм защищает аккаунт hirify от
        флага автоматизации, а у анонимного чтения аккаунта нет. hirify —
        poll_minutes с ночным ×3 (как у спящего человека).
        """
        if getattr(feed, "source", "hirify") in ("tg", "tg_group"):
            base = self.cfg.tg_poll_minutes * 60
        else:
            base = self.cfg.poll_minutes * 60 * self._night_slowdown()
        return base * random.uniform(*POLL_JITTER)

    def _earliest_feed_wait(self) -> Optional[float]:
        """Секунд до ближайшего фида по расписанию (None — фидов нет).

        Фоновый цикл обязан просыпаться не реже ритма ТГ-каналов, иначе
        расписание простаивает: сон цикла = min(сон такта hirify, до фида).
        """
        now = time.time()
        nexts = [t for t in self._feed_next.values() if t > now]
        if not nexts:
            return None
        return max(60.0, min(nexts) - now)

    def _shorten_feed_wait(self, feed_keys: set[str], seconds: float) -> None:
        """Фид с движением/переполнением — повторить быстро (хвост пачки)."""
        now = time.time()
        for key in feed_keys:
            if key in self._feed_next:
                self._feed_next[key] = min(self._feed_next[key], now + seconds)

    def _dedup_fresh(self, links: list) -> list:
        """(2) оставить только невиданные: уникальные в рамках прохода и
        отсутствующие в БД (дедуп по всем разделам сразу).

        send_failed/fetch_failed/new known_job_ids не вернёт — будет
        ретрай; 'new' покрывает рестарт посреди прохода: незавершённые
        не теряются.
        """
        seen_in_run: set[int] = set()
        unique: list[tuple[int, str, str, object, dict]] = []
        for row in links:
            if row[0] in seen_in_run:
                continue
            seen_in_run.add(row[0])
            unique.append(row)
        known = self.db.known_job_ids([row[0] for row in unique])
        return [row for row in unique if row[0] not in known]

    def _apply_freshness(self, fresh: list, stats: dict) -> list:
        """(2.5) СВЕЖЕСТЬ: «новая для бота» ≠ «недавно опубликованная».

        Фид с only_direct_contact обновляется редко: на странице 1 висят
        вакансии возрастом часы и дни (бэклог за паузы, «утренняя метла»,
        переоткрытия), и если job_id мы раньше не видели — подписчику
        ушла бы карточка «опубликовано 03.11». Интересно только
        опубликованное недавно: всё старше границы свежести помечаем
        skipped_stale БЕЗ открытия вакансии (просмотры аккаунта не
        тратим) и навсегда — ретраить старьё незачем.

        Граница — ПОВЁРСТОВО (30.12): «после прошлого прохода ЭТОГО фида».
        Ритмы теперь разные (ТГ-каналы каждые ~10 мин, hirify каждые 60):
        общий last_poll фида ложно резал бы публикации hirify возрастом
        10–30 мин — их прошлый проход был ТГ-проходом и фид не читал.
        """
        if self.cfg.fresh_window_min <= 0:
            return fresh
        thresholds: dict[str, float] = {}
        kept: list[tuple[int, str, str, object, dict]] = []
        min_threshold = None
        for row in fresh:
            feed_key = getattr(row[3], "key", "") or ""
            if feed_key not in thresholds:
                thresholds[feed_key] = self._feed_fresh_threshold(row[3])
            if self._is_stale(row[4], thresholds[feed_key]):
                self.db.add_job(row[0], row[1], row[2])
                self.db.mark_job(row[0], "skipped_stale")
                stats["stale"] += 1
            else:
                kept.append(row)
        if stats["stale"]:
            min_threshold = min(thresholds.values()) if thresholds else None
            log.info(
                "Свежесть: %d вакансий опубликованы раньше границы %s — пропущены",
                stats["stale"],
                datetime.fromtimestamp(min_threshold or time.time(), tz=timezone.utc).strftime("%d.%m %H:%M UTC"),
            )
        return kept

    def _feed_fresh_threshold(self, feed) -> float:
        """Граница свежести для одного фида (UTC-таймстамп).

        Свежесть = «опубликовано не старше FRESH_WINDOW_MIN от сейчас» И
        «опубликовано после прошлого прохода ЭТОГО фида (минус люфт)».
        Второе покрывает публикации МЕЖДУ проходами фида: его ритм плавает
        (джиттер, ночное замедление), и жёсткое окно в одиночку отрезало бы
        своё же — при POLL_MINUTES=30 публикация возрастом 35 мин обязана
        уйти. Холодный старт фида (прошлого прохода нет) — только жёсткое
        окно: первый запуск не должен вываливать всю первую страницу как
        «новую». Флаг автоматизации — как в _fresh_threshold_ts: публикации,
        застрявшие на время паузы, не режутся свежестью после её снятия.
        """
        threshold = time.time() - self.cfg.fresh_window_min * 60
        last = self._feed_ref.get(getattr(feed, "key", "") or "", 0.0)
        if last <= 0:
            # фид этим раном ещё не читали (холодный старт): прошлый проход
            # ЛЮБОЙ (из БД) — как раньше; снапшот гарантированно «до прохода»
            last = self._last_poll_ts
        since = last - FEED_FRESH_SLACK_SEC
        if last > 0 and since < threshold:
            threshold = since
        if self._automation_last_flag > 0:
            if time.time() - self._automation_last_flag < AUTOMATION_BACKOFF_MIN[-1] * 60:
                threshold = min(threshold, self._automation_last_flag + FEED_FRESH_SLACK_SEC)
        return threshold

    async def _process_hirify_job(
        self, job_id: int, slug: str, url: str, feed, item: dict, detail,
        subscribers: list[dict], paused: bool, jobs_in_run: int, stats: dict,
    ) -> bool:
        """(3) один элемент фида hirify. Режим rest — свой конвейер
        (_process_rest_job); cookie-путь (аварийный) — прежний: префильтр →
        адресаты → анонимный путь (публичная страница) → кнопочный режим
        или auth-конвейер.

        Возврат True — остановить проход (квота аккаунта исчерпана или
        сайт пометил автоматизацию): остальные вакансии останутся 'new'
        и доберутся следующим проходом.
        """
        if self.cfg.hirify_source_mode == "rest":
            return await self._process_rest_job(
                job_id, slug, url, feed, item, detail, subscribers, stats)

        self.db.add_job(job_id, slug, url)
        stats["total"] += 1
        full_slug = f"{job_id}-{slug}"

        # ДЕШЁВЫЙ ПРЕФИЛЬТР: элемент фида уже содержит title/tldr/
        # стек/флаги скама — «мимо индустрии» видно без открытия
        # вакансии. Каждый пропущенный GET — минус один просмотр
        # аккаунта (и минус один повод для флага автоматизации).
        reason = self._prefilter_reason(item, feed)
        if reason:
            self.db.mark_job(job_id, reason)
            stats["filtered"] += 1
            log.debug("job %d: префильтр фида → %s (без открытия вакансии)", job_id, reason)
            return False

        # Адресатов нет — не открываем вовсе: ни анонимный GET, ни
        # auth-просмотры (feed_key вакансии = раздел, где она найдена)
        recipients = self._recipients_for_key(feed.key, subscribers)
        if not recipients:
            self.db.mark_job(job_id, "sent")
            stats["no_audience"] += 1
            log.debug("job %d: подписчиков раздела «%s» нет — обработана без доставки",
                      job_id, feed.key)
            return False

        # --- АНОНИМНЫЙ ПУТЬ: публичная страница вакансии БЕЗ cookie.
        # SEO-JSON-LD лендинга несёт ПОЛНОЕ описание вакансии, включая
        # блок «Контакты: Telegram @handle», поэтому большинство вакансий
        # уходит подписчикам вообще без запросов от имени аккаунта:
        # сайту нечего считать и нечего флагать (анти-automation_detected).
        v = await self._landing_vacancy(job_id, url, feed) if self.cfg.anon_first else None
        if v is not None and v.has_direct_contact:
            skip = self._strict_filter_reason(v, feed)
            if skip:
                self.db.mark_job(job_id, skip)
                stats["filtered"] += 1
                log.debug("job %d: строгий фильтр по публичным данным → %s", job_id, skip)
                return False
            self.db.update_job_parsed(
                job_id, title=v.title, company=v.company, salary=v.salary,
                tg_contacts=self._tg_contacts_json(v),
            )
            stats["anon"] += 1
            log.info("job %d: контакт есть на публичной странице — доставлено без запросов аккаунта", job_id)
            await self._deliver_vacancy(job_id, v, recipients, stats)
            return False

        # --- КНОПОЧНЫЙ РЕЖИМ (CONTACTS_MODE=button, ПО УМОЛЧАНИЮ):
        # карточка уходит подписчику СЕЙЧАС из анонимных данных; контакт
        # человек получит нажатием «Показать контакты» — один auth-запрос
        # от живого интереса вместо пачки авто-просмотров. Именно пачки
        # сайт и флажит (automation_detected), поэтому здесь их больше
        # нет в принципе; пауза флага и квоты не касаются доставки.
        if self.cfg.contacts_mode != "auto":
            await self._deliver_button_card(job_id, url, feed, item, v, recipients, stats)
            return False

        # --- ПАУЗА АВТОМАТИЗАЦИИ (только auto-режим): auth-запросы закрыты.
        # Вакансия остаётся 'new' — вернётся ретраем, когда сайт снимет
        # флаг; свежесть для публикаций, застрявших на паузе, расширена
        # (см. _fresh_threshold_ts).
        if paused:
            return False

        # квота запросов от имени аккаунта: сайт считает просмотры,
        # и именно пачки подряд — «автоматизация». Остальные вакансии
        # НЕ теряются: остаются невидимыми → следующий проход доберёт
        block = self._auth_quota_block()
        if block:
            stats["quota_deferred"] += 1
            log.info("Квота аккаунта (%s) — остальные %d вакансий подождут следующего прохода",
                     block, jobs_in_run - stats["total"])
            return True

        return await self._process_auth_job(
            job_id, full_slug, url, feed, recipients, subscribers, stats,
        )

    async def _landing_vacancy(self, job_id: int, url: str, feed):
        """Вакансия с публичной страницы БЕЗ cookie (анонимный путь).

        None — не отдалась или не разобралась: дальше идёт API-путь.
        """
        try:
            landing = await self.client.fetch_job(url)
            v = parse_job_page(landing, url)
            v.feed_key, v.feed_label = feed.key, feed.label
            return v
        except Exception as e:  # noqa: BLE001 — не отдался/не разобрался → API-путь
            log.debug("job %d: анонимный лендинг не пригодился (%s) — API-путь", job_id, e)
            return None

    async def _deliver_button_card(
        self, job_id: int, url: str, feed, item: dict, v,
        recipients: list[dict], stats: dict,
    ) -> None:
        """Кнопочный режим (CONTACTS_MODE=button): карточка подписчику сейчас —
        из анонимных данных (лендинг, а если не отдался — из полей фида).

        Если CONTACTS_PREFETCH включён, перед доставкой делаем ОДИН auth-запрос
        контактов (тот же, что делает кнопка «Показать контакты», только бот
        сам и раньше): вышел контакт → карточка уходит сразу с «Написать
        рекрутеру», как у вакансий из ТГ-каналов. Не вышел — карточка с
        кнопкой «Показать контакты», контакт по нажатию человека.
        """
        if v is None:
            # лендинг не отдался/не разобрался → карточка из полей
            # фида (короче, но без единого запроса аккаунта)
            v = vacancy_from_feed_item(item, url, feed)
        skip = self._strict_filter_reason(v, feed)
        if skip:
            self.db.mark_job(job_id, skip)
            stats["filtered"] += 1
            log.debug("job %d: строгий фильтр (кнопочный режим) → %s", job_id, skip)
            return
        if v.has_direct_contact:
            self.db.update_job_parsed(
                job_id, title=v.title, company=v.company, salary=v.salary,
                tg_contacts=self._tg_contacts_json(v),
            )
            stats["anon"] += 1
            log.info("job %d: контакт виден анонимно — доставлено без запросов аккаунта", job_id)
        elif await self._prefetch_contacts_button(job_id, url, v, stats):
            # контакт достали самим: карточка уходит как у ТГ-каналов —
            # с «Написать рекрутеру» (контакты уже в v.contacts, и в БД)
            self.db.update_job_parsed(
                job_id, title=v.title, company=v.company, salary=v.salary,
                tg_contacts=self._tg_contacts_json(v),
            )
            log.info("job %d: контакты достали запросом при доставке — карточка с «Написать рекрутеру»", job_id)
        else:
            v.contacts_by_button = True
            self.db.update_job_parsed(job_id, title=v.title, company=v.company, salary=v.salary)
            stats["button"] += 1
            log.info("job %d: карточка доставлена — контакты по кнопке (ноль запросов аккаунта)", job_id)
        await self._deliver_vacancy(job_id, v, recipients, stats)

    async def _prefetch_contacts_button(self, job_id: int, url: str, v, stats: dict) -> bool:
        """ОДИН auth-запрос контактов ПЕРЕД доставкой (CONTACTS_PREFETCH) —
        тот же, что делает кнопка «Показать контакты», только бот сам,
        без нажатия человека (решение владельца 01.12: владелец проверил —
        контакты по кнопке открываются, флага нет).

        Лимиты и темп ровно те же, что у кнопки: на паузе флага auth-запросы
        закрыты, квоты аккаунта действуют, клиент сам выдерживает
        «человеческий» разрыв (CONTACTS_GAP_SEC) между запросами.

        True — контакт достали и прикрепили к вакансии (карточка уйдёт с
        «Написать рекрутеру»); False — не вышло (пауза флага / квота / нет
        cookie / сайт не отдал / сбой) → карточка с кнопкой, ничего не
        теряем (кнопка попытается ещё раз по нажатию).
        """
        if not self.cfg.contacts_prefetch:
            return False
        left = self.automation_left_sec
        if left > 0:
            log.debug("job %d: префетч контактов пропущен — флаг автоматизации ещё ≈%.0f мин",
                      job_id, left / 60)
            return False
        block = self._auth_quota_block()
        if block:
            log.debug("job %d: префетч контактов пропущен (%s)", job_id, block)
            return False
        if not getattr(self.client, "has_cookie", False):
            log.debug("job %d: префетч контактов пропущен — cookie не задан", job_id)
            return False
        # полный слаг в URL вакансии (fetch_contacts ждёт <id>-<slug>) —
        # как это делает кнопка «Показать контакты»
        full_slug = url.rstrip("/").rsplit("/", 1)[-1] or v.slug or ""
        if not full_slug:
            return False
        try:
            contacts_data = await self.client.fetch_contacts(full_slug)
        except HirifyAutomationError as e:
            minutes = self.register_automation_hit(e, [])
            log.warning("job %d: префетч контактов поймал флаг — пауза %d мин, дальше карточки с кнопкой",
                        job_id, minutes)
            return False
        except HirifyRestrictedError:
            log.info("job %d: контакты недоступны (403) — карточка с кнопкой", job_id)
            return False
        except Exception as e:  # noqa: BLE001 — сеть/таймаут/5xx
            log.warning("job %d: префетч контактов не удался (%s) — карточка с кнопкой", job_id, e)
            return False
        self._auth_view_spent()
        contacts = _api_contacts(contacts_data or {})
        if not contacts:
            log.info("job %d: сайт контактов не отдал — карточка с кнопкой", job_id)
            return False
        v.contacts = contacts
        # полный просмотр прошёл — флага нет; сброс эскалации по правилам
        # памяти 48 ч (без объявлений: доставка не останавливалась)
        self._automation_healed([], announce=False)
        stats["prefetch"] += 1
        return True

    async def _process_auth_job(
        self, job_id: int, full_slug: str, url: str, feed,
        recipients: list[dict], subscribers: list[dict], stats: dict,
    ) -> bool:
        """auto-режим, запросы от имени аккаунта: этап 1 (данные вакансии) →
        фильтры → этап 2 (контакты, только для прошедших отбор) → доставка.

        Возврат True — прервать проход (флаг автоматизации).
        """
        # --- этап 1: данные вакансии (GET, от имени аккаунта). Фильтры
        # ниже решаемы уже по ним — контакты запрашиваем только для
        # прошедших отбор
        try:
            data = await self.client.fetch_vacancy(full_slug)
        except Exception as e:  # noqa: BLE001
            return self._handle_fetch_error(e, job_id, url, stats, subscribers) == "break"
        self._auth_view_spent()
        v = vacancy_from_api(data, None, feed.key, feed.label)

        # помеченные сайтом как скам/подозрительные — не рассылаем
        if data.get("is_scam") or data.get("is_potential_scam"):
            self.db.mark_job(job_id, "skipped_scam")
            stats["filtered"] += 1
            log.info("job %d: помечен как скам — пропускаю", job_id)
            return False

        self.db.update_job_parsed(job_id, title=v.title, company=v.company, salary=v.salary)

        # ФИЛЬТР 2+3: строгие проверки раздела (не-удалёнка, крипто-признаки)
        # и целевых индустрий — общий с анонимным путём. Решается по данным
        # вакансии — БЕЗ запроса контактов: их просмотры сайт считает,
        # и именно они чаще всего и вызывают флаг «автоматизации»
        skip = self._strict_filter_reason(v, feed)
        if skip:
            self.db.mark_job(job_id, skip)
            stats["filtered"] += 1
            log.debug("job %d: строгий фильтр → %s", job_id, skip)
            return False

        # --- этап 2: контакты (POST, от имени аккаунта) — «дорогой» запрос,
        # делаем его только для целевой вакансии с адресатами
        try:
            contacts_data = await self.client.fetch_contacts(full_slug)
        except Exception as e:  # noqa: BLE001
            return self._handle_fetch_error(e, job_id, url, stats, subscribers) == "break"
        self._auth_view_spent()

        v = vacancy_from_api(data, contacts_data, feed.key, feed.label)
        # полный просмотр прошёл — флага больше нет; «сняли флаг»-
        # сообщение шлём только если пауза только что истекла (не каждый чих)
        self._automation_healed(subscribers, announce=self._pause_just_expired)
        self.db.update_job_parsed(
            job_id, title=v.title, company=v.company, salary=v.salary,
            tg_contacts=self._tg_contacts_json(v),
        )

        # ФИЛЬТР 1: только вакансии с прямым Telegram-контактом
        # (фид уже фильтрует only_direct_contact — это страховка; проблемы
        # с самой сессией ловятся выше как HirifyAuthError)
        if not v.has_direct_contact:
            self.db.mark_job(job_id, "skipped_no_contact")
            stats["skipped"] += 1
            log.debug("job %d: TG-контакта нет — пропускаю", job_id)
            return False

        # считаем доставки — если НЕ УДАЛОСЬ НИ ОДНОЙ, вакансия
        # не финализируется (send_failed) и уйдёт ретраем в следующем проходе
        await self._deliver_vacancy(job_id, v, recipients, stats)
        return False

    @staticmethod
    def _tg_contacts_json(v) -> list[dict]:
        """Контакты Vacancy в формате БД (update_job_parsed/tg_contacts)."""
        return [{"kind": c.kind, "value": c.value, "display": c.display} for c in v.contacts]


    async def _process_group_web_post(
        self, job_id: int, slug: str, url: str, feed, item: dict, stats: dict,
        subscribers: list[dict],
    ) -> None:
        """Сообщение чата-источника из АНОНИМНОГО embed-прохода → карточка.

        Тот же конвейер и те же жёсткие фильтры владельца, что у бот-пути
        (process_group_message: ТОЛЬКО русский и ТОЛЬКО удалёнка), дальше —
        общий конвейер постов каналов (_process_channel_post). Дедуп с
        бот-путём автоматический: job_id один — channel_job_id(чат, id).
        """
        text = str(item.get("text") or "")
        self.db.add_job(job_id, slug, url)
        if not looks_like_vacancy(text):
            self.db.mark_job(job_id, "skipped_not_vacancy")
            stats["filtered"] += 1
            return
        if not is_russian(text):
            self.db.mark_job(job_id, "skipped_lang")
            stats["filtered"] += 1
            return
        if not is_remote_only(text):
            self.db.mark_job(job_id, "skipped_not_remote")
            stats["filtered"] += 1
            return
        await self._process_channel_post(job_id, slug, url, feed, item, stats, subscribers)

    async def _process_channel_post(
        self, job_id: int, slug: str, url: str, feed, item: dict, stats: dict, subscribers: list[dict],
    ) -> None:
        """Пост ТГ-канала → детектор вакансии → карточка → рассылка.

        Тот же конвейер, что для текста от юзера (/card и автокарточки):
        looks_like_vacancy отсекает болтовню/новости канала, parse_vacancy_text
        собирает Vacancy (зарплата/грейд/навыки/контакты прямо из текста),
        дальше — общие фильтры (индустрия) и общая доставка карточек.
        hirify-API НЕ задействован: ни просмотров аккаунта, ни квот.
        """
        self.db.add_job(job_id, slug, url)
        stats["total"] += 1
        text = str(item.get("text") or "").strip()
        if not looks_like_vacancy(text):
            self.db.mark_job(job_id, "skipped_not_vacancy")
            stats["filtered"] += 1
            log.debug("post %d: не похоже на вакансию — пропускаю", job_id)
            return

        v = parse_vacancy_text(
            text,
            date_posted=str(item.get("created_at") or "")[:10],
            # feed_key — маршрут рассылки (настройки /settings), а вот метку
            # источника в карточку НЕ кладём: «из какого канала вакансия» в
            # шапке не упоминается (решение владельца 13.11)
            feed_key=feed.key, feed_label="",
        )
        self.db.update_job_parsed(
            job_id, title=v.title, company=v.company, salary=v.salary,
            tg_contacts=self._tg_contacts_json(v),
        )

        # индустриальный фильтр каналов — отдельный выключатель (по умолчанию
        # выключен: канал уже вертикально курируемый, см. config.INDUSTRY_STRICT_TG)
        if self.cfg.industry_strict_tg and not v.is_target_industry:
            self.db.mark_job(job_id, "skipped_off_industry")
            stats["filtered"] += 1
            log.debug("post %d: целевых индустрий нет — пропускаю", job_id)
            return
        if not v.has_direct_contact:
            self.db.mark_job(job_id, "skipped_no_contact")
            stats["skipped"] += 1
            log.debug("post %d: TG-контакта в тексте нет — пропускаю", job_id)
            return

        recipients = self._recipients_for(v, subscribers)
        if not recipients:
            self.db.mark_job(job_id, "sent")
            stats["no_audience"] += 1
            log.debug("post %d: подписчиков раздела «%s» нет — обработан без доставки",
                      job_id, v.feed_key)
            return
        await self._deliver_vacancy(job_id, v, recipients, stats)

    # ---------------------------------------------------------------- чаты

    def _group_feed(self, chat_name: str):
        """Feed чата-источника по имени (source="tg_group") или None."""
        low = (chat_name or "").strip().lower()
        for feed in self.cfg.feeds:
            if feed.source == "tg_group" and (feed.channel or "").lower() == low:
                return feed
        return None

    async def process_group_message(self, chat_name: str, message_id: int,
                                    text: str) -> str:
        """Сообщение чата-источника (бот-участник) → вакансия подписчикам.

        Жёсткие фильтры владельца для чатов: ТОЛЬКО русский язык и ТОЛЬКО
        удалёнка; дальше общий конвейер постов каналов (детектор вакансии →
        parse_vacancy_text → прямой контакт → дедуп → доставка). Возвращает
        причину для лога: off | dup | not_vacancy | lang | not_remote |
        sent | skipped | send_failed | error. hirify-API не трогаем.
        """
        feed = self._group_feed(chat_name)
        if feed is None:
            return "off"
        job_id = channel_job_id(chat_name, message_id)
        url = f"https://t.me/{chat_name}/{message_id}"
        # уже обрабатывали это сообщение (перезапуск бота не дублирует)
        if job_id in self.db.known_job_ids([job_id]):
            return "dup"
        self.db.add_job(job_id, f"grp_{chat_name}-{message_id}", url)
        try:
            if not looks_like_vacancy(text):
                self.db.mark_job(job_id, "skipped_not_vacancy")
                return "not_vacancy"
            if not is_russian(text):
                self.db.mark_job(job_id, "skipped_lang")
                return "lang"
            if not is_remote_only(text):
                self.db.mark_job(job_id, "skipped_not_remote")
                return "not_remote"
            subscribers = self.db.subscriber_settings()
            stats = self._new_stats()
            item = {"id": message_id, "text": text,
                    "created_at": datetime.now(timezone.utc).isoformat()}
            await self._process_channel_post(
                job_id, f"grp_{chat_name}-{message_id}", url, feed, item,
                stats, subscribers)
            if stats.get("sent"):
                return "sent"
            if stats.get("send_failed"):
                return "send_failed"
            if stats.get("duplicates"):
                return "dup"
            if stats.get("skipped"):
                return "skipped"
            return "sent"  # no_audience тоже «sent» по семантике каналов
        except Exception:  # noqa: BLE001 — сообщение чата не должно ронять бот
            log.exception("Чат @%s: сообщение %d не обработано",
                          chat_name, message_id)
            return "error"

    async def _deliver_vacancy(self, job_id: int, v, recipients: list[dict], stats: dict) -> None:
        """Доставка карточки по адресатам + финализация статуса
        (общее для вакансий hirify и постов ТГ-каналов).

        ПЕРЕД доставкой — дедуп по СОДЕРЖИМОМУ: HR раскидывает один пост по
        нескольким каналам, копии приходят с разными id и дедупом по id не
        ловятся. Отпечаток — нормализованные заголовок+компания (нет её —
        заголовок+контакт). Копия уже доставленной вакансии помечается
        skipped_duplicate: до подписчиков и в очередь канала не идёт.

        rest-эпоха: у вакансий официального API готовый отпечаток
        (company+title+work_format+cities, v.dedup_key) — он же используется
        источником ДО detail: одинаковые ключи = дубли ловятся и на листинге,
        и на доставке.
        """
        h = v.dedup_key or dedup_hash(v)
        if h:
            self.db.set_dedup_hash(job_id, h)
            dup = self.db.duplicate_of(h, job_id)
            if dup:
                self.db.mark_job(job_id, "skipped_duplicate")
                stats["duplicates"] += 1
                log.info("job %d — дубль вакансии %d (дедуп по содержимому), пропускаю",
                         job_id, dup)
                return
        delivered = 0
        for s in recipients:
            try:
                await self.sender.send_vacancy(
                    s["chat_id"], v,
                    silent=s["silent"],
                    display=s.get("display", "auto"),
                )
                delivered += 1
            except Exception as e:  # noqa: BLE001
                log.error("Не отправилось сообщение в чат %s: %s", s["chat_id"], e)
        if delivered:
            self.db.mark_job(job_id, "sent")
            stats["sent"] += 1
            # канал владельца включён → карточка уходит и в очередь модерации
            # (панель с кнопками — под карточкой, в чат админа; состояние в БД)
            if moderation_active(self.cfg, self.db):
                admin_got = any(
                    s["chat_id"] == self.cfg.admin_chat_id for s in recipients
                )
                await queue_for_moderation(
                    job_id, v, self.cfg, self.db,
                    self.mod_sender(), admin_got,
                )
        else:
            attempts = self.db.bump_job_attempts(job_id)
            if attempts >= MAX_SEND_ATTEMPTS:
                self.db.mark_job(job_id, "failed")
                stats["failed"] += 1
                log.warning(
                    "job %d: доставка не удалась %d раз — снимаю с ретрая (failed)",
                    job_id, attempts,
                )
            else:
                self.db.mark_job(job_id, "send_failed")
                stats["send_failed"] += 1
                log.warning("job %d: ни одна отправка не прошла — повторю в следующем проходе", job_id)

    async def _fetch_channel_posts(self, feed) -> list[dict]:
        """Последние посты канала через анонимное веб-превью t.me/s/<имя>.

        Сбой канала не роняет проход: лог и [] — другие источники работают.
        """
        if self._channels is None:
            self._channels = ChannelClient(self.cfg)
        try:
            return await self._channels.fetch_posts(feed.channel or feed.key)
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось загрузить канал «%s»: %s", feed.key, e)
            return []

    # ---------------------------------------------------------------- чаты (веб)

    def _group_web_reader(self, name: str) -> GroupWebReader:
        """Анонимный читатель чата embed-виджетами (транспорт — общие каналы)."""
        return GroupWebReader(
            self._channel_client(), name,
            pause=self.cfg.group_web_pause,
            window=self.cfg.group_web_window,
        )

    async def _collect_group_web_posts(self, feed) -> list[dict]:
        """Новые сообщения чата-источника анонимно (без бота в чате).

        Курсор — settings-ключ grp_cursor:<чат> (переживает эстафету ранов):

        - первый проход: поиск верха (архипелаг-алгоритм app/tg_groups)
          + догон свежего хвоста GROUP_WEB_BACKFILL id вниз от верха
          (0 — только курсор, семантика холодного старта каналов);
        - дальше: окно над курсором (новые сообщения всегда выше), окно
          растёт ×2 на пустых проходах и сбрасывается при находке;
          у потолка GROUP_WEB_MAX_WINDOW — суточный ре-анкор поиском
          верха (чат мог прыгнуть через дыру id).

        Транзиент t.me (429/5xx) — «тихий час»: чат пропускается в этом
        проходе, курсор и окно не трогаем. Прочий сбой чата не роняет
        проход — другие источники работают.
        """
        name = (feed.channel or feed.key).strip()
        reader = self._group_web_reader(name)
        cur_key = f"grp_cursor:{name}"
        cursor = int((self.db.get_setting(cur_key) or "0").strip() or 0)
        try:
            if not cursor:
                # первый проход: якорь у верха + догон свежего хвоста
                top = await reader.find_top()
                if not top:
                    log.warning(
                        "Чат %s: верх не найден (пуст/недоступен) — "
                        "попробую в следующий проход", name)
                    return []
                self.db.set_setting(cur_key, str(top))
                self._group_windows[name] = self.cfg.group_web_window
                log.info("Чат %s: первый проход — курсор %d", name, top)
                backfill = self.cfg.group_web_backfill
                if backfill <= 0:
                    return []
                posts = []
                for mid in range(max(1, top - backfill + 1), top + 1):
                    m = await reader.fetch_message(mid)
                    if m:
                        posts.append(m)
                return posts

            window = self._group_windows.get(name, self.cfg.group_web_window)
            posts, top = await reader.scan_above(cursor, window)
            if posts:
                self.db.set_setting(cur_key, str(top))
                self._group_windows[name] = self.cfg.group_web_window
                return posts
            # пусто: тихий чат/волна удалений — окно растёт до потолка
            if window < self.cfg.group_web_max_window:
                self._group_windows[name] = min(
                    window * 2, self.cfg.group_web_max_window)
                return []
            # окно у потолка и пусто — ре-анкор не чаще раза/сутки
            ran_key = f"grp_reanchor_at:{name}"
            raw = (self.db.get_setting(ran_key) or "").strip()
            last = None
            if raw:
                try:
                    last = datetime.fromisoformat(raw)
                except ValueError:
                    last = None
            now = datetime.now(timezone.utc)
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)  # старая/битая запись без TZ
            if last is None or (now - last).total_seconds() > GROUP_REANCHOR_SEC:
                self.db.set_setting(ran_key, now.isoformat())
                new_top = await reader.find_top()
                if new_top > top:
                    log.warning(
                        "Чат %s: ре-анкор %d → %d (прыжок через дыру id, "
                        "хвост догоняем)", name, top, new_top)
                    self.db.set_setting(cur_key, str(new_top))
                    self._group_windows[name] = self.cfg.group_web_window
                else:
                    self._group_windows[name] = self.cfg.group_web_window
            return []
        except ChannelTransientError as e:
            # троттлинг t.me — не нездоровье чата: тихий час, курсор/окно целы
            log.warning("Чат %s: t.me душит embed-виджеты (%s) — тихий час",
                        name, e)
            return []
        except Exception as e:  # noqa: BLE001 — чат не роняет остальные источники
            log.error("Не удалось прочитать чат «%s»: %s", feed.key, e)
            return []

    # ---------------------------------------------------------------- helpers

    def _fresh_threshold_ts(self) -> float:
        """Самая ранняя допустимая дата публикации «свежей» вакансии.

        Свежесть = «опубликовано не старше FRESH_WINDOW_MIN от сейчас» И
        «опубликовано после прошлого прохода фида (минус люфт)». Второе
        покрывает публикации МЕЖДУ проходами: ритм опроса плавает (джиттер,
        ночное замедление ×3), и жёсткое окно в одиночку отрезало бы своё же —
        при POLL_MINUTES=30 публикация возрастом 35 мин обязана уйти.
        Холодный старт (прошлого прохода нет) — только жёсткое окно:
        первый запуск не должен вываливать всю первую страницу как «новую».
        """
        threshold = time.time() - self.cfg.fresh_window_min * 60
        since_poll = self._last_poll_ts - FEED_FRESH_SLACK_SEC
        if self._last_poll_ts > 0 and since_poll < threshold:
            threshold = since_poll
        if self._automation_last_flag > 0:
            # публикации, застрявшие на время паузы флага автоматизации, не
            # должны резаться свежестью после её снятия: пока флаг «горячий»
            # (не старше максимальной ступени паузы), границу не двигаем позже
            # момента флага (+ люфт). У остывшего флага расширения нет — иначе
            # старый флаг выплеснул бы весь бэклог фида как «свежий»
            if time.time() - self._automation_last_flag < AUTOMATION_BACKOFF_MIN[-1] * 60:
                threshold = min(threshold, self._automation_last_flag + FEED_FRESH_SLACK_SEC)
        return threshold

    def _is_stale(self, item: dict, threshold_ts: float) -> bool:
        """Опубликовано ли раньше границы свежести (created_at элемента фида, UTC).

        Нет created_at или формат не разобран — не считаем старьём:
        отсутствие поля у сайта не должно останавливать рассылку (fail-open).
        """
        raw = str(item.get("created_at") or "").strip()
        if not raw:
            return False
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() <= threshold_ts

    def _strict_filter_reason(self, v, feed) -> Optional[str]:
        """Полные фильтры по данным вакансии — общие для API-пути и анонимного
        (публичная страница): формат раздела (не-удалёнка) → крипто-признаки
        → целевые индустрии. Возврат — статус-причина (mark_job) или None."""
        if feed.key in ("remote", "global", "crypto_remote") and self.cfg.remote_strict and v.is_non_remote:
            return "skipped_not_remote"
        if feed.key == "crypto" and self.cfg.crypto_strict and not v.is_crypto:
            return "skipped_not_crypto"
        if self.cfg.industry_strict and not v.is_target_industry:
            return "skipped_off_industry"
        return None

    def _prefilter_reason(self, item: dict, feed) -> Optional[str]:
        """Дешёвый отбор ПО ЭЛЕМЕНТУ ФИДА, без открытия вакансии.

        Элемент фида уже содержит title/tldr/company_title/main_stack/tags/
        work_format и флаги скама — те же регекспы, что работают по полным
        данным (INDUSTRY_RE/CRYPTO_RE/NON_REMOTE_RE), можно применить заранее.
        Возврат — статус-причина (mark_job) или None («открываем как раньше»).

        Осторожность: элемент без title и tldr не судим (откроем — вдруг
        индустрия видна только в полном описании), и префильтр можно
        выключить env-ом FEED_PREFILTER=0.
        """
        if not self.cfg.feed_prefilter:
            return None
        if item.get("is_scam") or item.get("is_potential_scam"):
            return "skipped_scam"

        title = str(item.get("title") or item.get("original_title") or "")
        tldr = str(item.get("tldr") or "")
        if not (title.strip() or tldr.strip()):
            return None  # нечем судить — открываем, как раньше

        company = str(item.get("company_title") or "")
        wf = item.get("work_format")
        wf_s = ", ".join(x for x in wf if x) if isinstance(wf, list) else str(wf or "")

        # стек и теги — те же слова, что смотрит полный фильтр (skills)
        skills: list[str] = []
        stack = item.get("main_stack")
        if isinstance(stack, str):
            skills.append(stack)
        elif isinstance(stack, list):
            skills.extend(str(x) for x in stack if x)
        for t in item.get("tags") or []:
            if isinstance(t, dict):
                name = t.get("name")
                if name:
                    skills.append(str(name))
            elif t:
                skills.append(str(t))

        blob = " ".join(x for x in [title, company, " ".join(skills), tldr] if x)

        # порядок — как у полных фильтров ниже: не-удалёнка → не-крипта → индустрия
        if feed.key in ("remote", "global", "crypto_remote") and self.cfg.remote_strict \
                and NON_REMOTE_RE.search(wf_s):
            return "skipped_not_remote"
        if feed.key == "crypto" and self.cfg.crypto_strict and not CRYPTO_RE.search(blob):
            return "skipped_not_crypto"
        if self.cfg.industry_strict and not (INDUSTRY_RE.search(blob) or CRYPTO_RE.search(blob)):
            return "skipped_off_industry"
        return None

    def _auth_quota_block(self) -> Optional[str]:
        """Лимит запросов от имени аккаунта исчерпан? Причина или None.

        Часовое окно — в памяти (скользящее), суточное — в БД с датой по МСК:
        раны замещают друг друга каждые ~5.5 ч, счётчик должен переживать.
        """
        now = time.time()
        self._auth_hour_ts = [t for t in self._auth_hour_ts if now - t < 3600.0]
        hour_max = max(1, self.cfg.auth_views_hour_max)
        if len(self._auth_hour_ts) >= hour_max:
            return f"часовой лимит просмотров {hour_max} исчерпан"
        today = self._today_msk()
        if today != self._auth_day_date:  # новые сутки — новый счётчик
            self._auth_day_date = today
            self._auth_day = 0
            self.db.set_setting("auth_views_date", today)
            self.db.set_setting("auth_views_count", "0")
        day_max = max(1, self.cfg.auth_views_day_max)
        if self._auth_day >= day_max:
            return f"суточный лимит просмотров {day_max} исчерпан"
        return None

    def _auth_view_spent(self) -> None:
        """Учесть один «дорогой» запрос от имени аккаунта (вакансия/контакты)."""
        self._auth_hour_ts.append(time.time())
        self._auth_day += 1
        self.db.set_setting("auth_views_count", str(self._auth_day))

    def _load_ts(self, key: str) -> float:
        """Число из settings (пусто/мусор → 0): пауза автоматизации живёт в БД."""
        raw = (self.db.get_setting(key) or "0").strip() or "0"
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0

    def _handle_fetch_error(
        self, e: Exception, job_id: int, url: str, stats: dict, subscribers: list[dict],
    ) -> str:
        """Единая обработка ошибок загрузки данных/контактов вакансии.

        Возвращает действие для цикла: 'break' — сайт пометил автоматизацию,
        проход останавливаем до конца паузы; 'continue' — вакансия учтена,
        идём дальше.
        """
        if isinstance(e, HirifyAutomationError):
            # сайт пометил аккаунт: вакансии закрыты ~на 24 ч. Пауза с
            # эскалацией и в БД — попытки НЕ сгорают (bump не делаем)
            self._register_automation(e, subscribers)
            self.db.mark_job(job_id, "fetch_failed")
            stats["fetch_failed"] += 1
            return "break"
        if isinstance(e, HirifyRestrictedError):
            # премиум-вакансия или лимит бесплатных просмотров контактов —
            # ретраить бессмысленно, финализируем без рассылки
            log.info("job %d: контакты недоступны (403) — пропускаю: %s", job_id, e)
            self.db.mark_job(job_id, "skipped_restricted")
            stats["filtered"] += 1
            return "continue"
        if isinstance(e, HirifyNotFound):
            log.warning("Вакансия недоступна (удалена?): %s", e)
            self.db.mark_job(job_id, "failed")
            stats["failed"] += 1
            return "continue"
        if isinstance(e, HirifyAuthError):
            # сессия не работает: без неё контакты не получить — предупредим
            # админа и оставим вакансию на ретрай (когда cookie оживёт)
            log.error("Сессия hirify.me не принимается (%s) — обновите cookie", e)
            stats["cookie_warn"] = True
            self._warn_cookie(self._ops_recipients(subscribers))
            self.db.mark_job(job_id, "fetch_failed")
            stats["fetch_failed"] += 1
            return "continue"
        # сеть/таймаут/5xx/битый формат данных — ретрай в следующем проходе
        attempts = self.db.bump_job_attempts(job_id)
        if attempts >= MAX_FETCH_ATTEMPTS:
            self.db.mark_job(job_id, "failed")
            stats["failed"] += 1
        else:
            self.db.mark_job(job_id, "fetch_failed")
            stats["fetch_failed"] += 1
        if isinstance(e, HirifyError):
            log.warning("Не удалось загрузить %s (попытка %d/%d): %s",
                        url, attempts, MAX_FETCH_ATTEMPTS, e)
        else:
            # без этого ретраи 'new'-статуса могли бы зациклиться на битой вакансии
            log.exception("job %d: непредвиденная ошибка обработки — на ретрай", job_id)
        return "continue"

    def _register_automation(self, e: Exception, subscribers: list[dict]) -> int:
        """Флаг automation_detected: эскалирующая пауза (живёт в БД, переживает
        замещение ранов) + предупреждение админу. Возвращает длительность, мин.

        Вызывается и для вакансий (_handle_fetch_error), и для фидов (_poll_impl):
        без этого пауза не ставилась бы, если сайт закрыл доступ уже на запросе фида.
        """
        count = self._automation_flag_count + 1
        minutes = AUTOMATION_BACKOFF_MIN[min(count - 1, len(AUTOMATION_BACKOFF_MIN) - 1)]
        self._automation_flag_count = count
        self._automation_until = time.time() + minutes * 60
        self._automation_last_flag = time.time()
        self.db.set_setting("automation_until", str(int(self._automation_until)))
        self.db.set_setting("automation_flags", str(count))
        self.db.set_setting("automation_last_flag", str(int(self._automation_last_flag)))
        log.warning("Сайт заподозрил автоматизацию (срабатывание №%d) — пауза %d мин: %s",
                    count, minutes, e)
        self._warn_automation(self._ops_recipients(subscribers), minutes)
        return minutes

    def _automation_healed(self, subscribers: list[dict], announce: bool = False) -> None:
        """Успешный полный просмотр после флага — сайт снял ограничение.

        Счётчик эскалации сбрасываем ТОЛЬКО если с последнего флага прошло
        больше AUTOMATION_FLAG_MEMORY_SEC (48 ч): иначе сайт, снимающий флаг
        на пару часов и флажащий снова, каждый раз получал бы минимальную
        паузу 90 мин — лестница эскалации не работала бы вовсе. Пока счётчик
        держится, каждый следующий флаг сразу бьёт ступенью выше.
        Сообщение «сняли флаг» — только при announce (свежеистёкшая пауза),
        чтобы не спамить при каждом успешном просмотре.
        """
        if not self._automation_flag_count:
            return
        elapsed = time.time() - self._automation_last_flag
        self._automation_until = 0.0
        self.db.set_setting("automation_until", "0")
        if elapsed >= AUTOMATION_FLAG_MEMORY_SEC:
            self._automation_flag_count = 0
            self.db.set_setting("automation_flags", "0")
            log.info("Флаг автоматизации снят сайтом (тишина %.1f ч) — сброс счётчика эскалации",
                     elapsed / 3600)
        else:
            log.info("Флаг автоматизации снят сайтом, но сработал %.1f ч назад — счётчик "
                     "эскалации (%d) держу до 48 ч тишины", elapsed / 3600,
                     self._automation_flag_count)
        if announce:
            from . import texts

            self._fire_and_forget_text(
                self._ops_recipients(subscribers), texts.AUTOMATION_LIFTED,
            )

    def _ops_recipients(self, subscribers: list[dict]) -> list[int]:
        """Адресаты СЛУЖЕБНЫХ предупреждений (cookie умер / флаг автоматизации /
        «флаг снят»): владелец бота, если задан; иначе первый подписчик
        (режим личного бота без ADMIN_CHAT_ID).

        Раньше уходило подписчику №1 из таблицы — то есть случайному человеку,
        который не может исполнить инструкцию «/setcookie»: утечка служебных
        сообщений и путаница у пользователей.
        """
        if self.cfg.admin_chat_id:
            return [self.cfg.admin_chat_id]
        return [s["chat_id"] for s in subscribers[:1]]

    def _warn_cookie(self, recipients: list[int]) -> None:
        """Одно напоминание в 6 часов, если контакты выглядят скрытыми."""
        now = time.time()
        if now - self._last_cookie_warn < COOKIE_WARN_COOLDOWN_SEC:
            return
        self._last_cookie_warn = now
        from . import texts

        self._fire_and_forget_text(recipients, texts.COOKIE_HINT)

    def _warn_automation(self, recipients: list[int], minutes: int) -> None:
        """Одно сообщение в 6 часов, если сайт держит флаг автоматизации."""
        now = time.time()
        if now - self._last_automation_warn < AUTOMATION_WARN_COOLDOWN_SEC:
            return
        self._last_automation_warn = now
        from . import texts

        self._fire_and_forget_text(recipients, texts.AUTOMATION_HINT.format(minutes=minutes))

    def _fire_and_forget_text(self, recipients: list[int], html: str) -> None:
        """Отправить текстовое сообщение фоново (не роняя проход мониторинга)."""
        async def _task() -> None:
            for chat_id in recipients[:1]:
                try:
                    await self.sender.send_text(chat_id, html)
                except Exception as e:  # noqa: BLE001
                    log.debug("best-effort действие не удалось: %s", e)

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_task())
            # держим сильную ссылку: fire-and-forget задачи может собрать GC
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass
