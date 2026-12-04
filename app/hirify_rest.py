"""Официальный REST + Agent API hirify (api.hirify.me) — замена cookie-скрейпингу.

Публичный слой (без ключа): каталог вакансий, карточка, facets, openapi.json.
Agent-слой (Bearer HIRIFY_AGENT_KEY): /me (лимиты), поиск, полные данные,
original, reveal («куда откликаться»), apply. Контракт — docs/hirify-agent-openapi.json.

Гигиена по спеке (info.description):
  · конверт: успех {"ok":true,"data":…,"meta":…}, ошибка {"ok":false,
    "error":{"code","message","http_status","retryable","retry_after",…}};
    публичные эндпоинты отвечают «голым» телом (Laravel-пагинатор/карточка) —
    распознаём оба формата;
  · 5000 запросов/сутки на аккаунт суммарно (повторные считаются, битые нет);
    429 reasonable_rate_limit_exceeded → ждать reset_at / Retry-After;
    reads и reveals могут иметь ОТДЕЛЬНЫЕ квоты — цифры только из /me;
  · логика — по error.code; action_required → показать error.notice
    человеку, подтвердить через POST /api/agent/notices/ack с операцией из
    error.ack_capability и повторить исходный запрос ОДИН раз;
  · НИКОГДА не логировать ключи, секреты вебхуков и вскрытые контакты
    (в логах — только количества);
  · GET можно ретраить с бэкоффом, записи (POST) вслепую не повторять.

Клиент СИНХРОННЫЙ (curl_cffi c имперсонацией Chrome; нет curl_cffi — откат
на httpx): монитор оборачивает вызовы в asyncio.to_thread. Сессия создаётся
лениво — в конструкторе нет ни одного сетевого вызова.
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx

from .parsing import TGContact, _salary_from_api, join_names

# синоним для старых импортов (источник/тесты)
_join_names = join_names

log = logging.getLogger("hirify.rest")

try:  # curl_cffi — основной двигатель (TLS-отпечаток Chrome), может отсутствовать
    from curl_cffi.requests import Session as CurlSession

    HAS_CURL_CFFI = True
except ImportError:  # pragma: no cover - зависит от окружения
    CurlSession = None  # type: ignore[assignment,misc]
    HAS_CURL_CFFI = False


# ---------------------------------------------------------------- контракты

# Коды ошибок, после которых запросы бессмысленны до reset_at/Retry-After.
QUOTA_CODES = frozenset({
    "rate_limited", "quota_exhausted", "reasonable_rate_limit_exceeded",
})
# Ошибки авторизации/прав: ключа нет, битый, отозван, нет способности.
AUTH_CODES = frozenset({"unauthenticated", "missing_ability", "access_restricted"})

# Фильтры, которые спека объявляет «not accepted» (422). Не отправляем НИГДЕ.
DEPRECATED_FILTER_KEYS = frozenset({
    "remote_type", "excluded_remote_type", "regions", "excluded_regions",
})

# Служебные хэндлы, которые не бывают контактами рекрутера (по ТЗ-миграции).
REVEAL_BLOCKLIST = frozenset({
    "telegram", "hirify", "hirify_support_bot", "admin", "support",
    "botfather", "durov",
})
# Служебные пути t.me — не личные контакты.
REVEAL_SERVICE_PATHS = frozenset({
    "joinchat", "share", "addstickers", "proxy", "iv", "login",
    "boost", "invoice", "giftcode", "s",
})

_TELEGRAM_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/([a-zA-Z][a-zA-Z0-9_]{2,31})(/[^\s\"'<>]*)?",
    re.IGNORECASE)
_MENTION_RE = re.compile(r"(?<![\w@])@([a-zA-Z][a-zA-Z0-9_]{3,31})\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_TG_USER_RE = re.compile(r"tg://user\?id=(\d{4,12})")
# Домены самого hirify: ссылки на них — не контакты.
_HIRIFY_DOMAIN_RE = re.compile(r"^https?://(?:[a-z0-9\-]+\.)*hirify\.me(?:/|$)", re.IGNORECASE)

MAX_LIST_PAGES = 3  # анти-скрейпинг: глубже 3 страниц каталога не листаем


# ---------------------------------------------------------------- модели

@dataclass
class Contact:
    """Контакт из reveal: kind — username | channel | email | link | user_id."""
    kind: str
    value: str
    display: str
    url: str = ""

    def as_tg(self) -> TGContact:
        """Приведение к «карточному» типу (source='reveal')."""
        return TGContact(self.kind, self.value, self.display, self.url or self.value, "reveal")


@dataclass
class VacancyCard:
    """Плоская карточка вакансии из каталога (listing) — поля читаем защитно,
    недокументированное остаётся в raw (additionalProperties)."""
    vacancy_id: int
    slug: str = ""
    title: str = ""
    company: str = ""
    tldr: str = ""
    remote_type: str = ""
    work_format: str = ""      # список сайта → строка
    grades: str = ""           # список грейдов → строка
    salary: str = ""           # отформатированная «от … до …»
    source: str = ""
    contacts_type: str = ""
    is_scam: bool = False
    can_apply_directly: bool = False
    valid_through: str = ""
    created_at: str = ""
    updated_at: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict) -> "VacancyCard":
        try:
            vid = int(raw.get("id") or 0)
        except (TypeError, ValueError):
            vid = 0
        return cls(
            vacancy_id=vid,
            slug=str(raw.get("slug") or ""),
            title=str(raw.get("title") or raw.get("original_title") or ""),
            company=str(raw.get("company_title") or ""),
            tldr=str(raw.get("tldr") or ""),
            remote_type=str(raw.get("remote_type") or ""),
            work_format=join_names(raw.get("work_format")),
            grades=join_names(raw.get("grades")),
            salary=_salary_from_api(raw.get("salary")),
            source=str(raw.get("source") or ""),
            # бывает и строкой, и списком (detail отдаёт ["telegram"])
            contacts_type=join_names(raw.get("contacts_type")),
            is_scam=bool(raw.get("is_scam") or raw.get("is_potential_scam") or False),
            can_apply_directly=bool(raw.get("can_apply_directly") or False),
            valid_through=str(raw.get("valid_through") or ""),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            raw=raw if isinstance(raw, dict) else {},
        )

    @property
    def short_slug(self) -> str:
        """«123456-kotlin-dev» → «kotlin-dev» (ключ БД, как в cookie-эпоху)."""
        s = self.slug
        return s.split("-", 1)[1] if "-" in s else s

    @property
    def public_url(self) -> str:
        return f"https://hirify.me/jobs/{self.slug}" if self.slug else ""


@dataclass
class VacancyDetail:
    """Полные данные вакансии: GET /api/vacancies/{slug} (публичный слой).

    text — HTML с <br />; контакт вырезан сайтом как %contact_placeholder%;
    clear_text — то же без разметки; application_channel — куда откликаться
    (исходный канал вакансии); contacts_type — тип контакта (пусто = контактов
    нет вовсе, reveal не нужен). contacts — приделанные монитором контакты
    (T3: /contacts бесплатной эпохи или резолв) — до доставки пусто.
    """
    card: VacancyCard
    text: str = ""
    clear_text: str = ""
    application_channel: str = ""
    contacts_type: str = ""
    original_title: str = ""
    raw: dict = field(default_factory=dict)
    contacts: list = field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict) -> "VacancyDetail":
        card = VacancyCard.from_raw(raw)
        return cls(
            card=card,
            text=str(raw.get("text") or ""),
            clear_text=str(raw.get("clear_text") or ""),
            application_channel=str(raw.get("application_channel") or ""),
            # бывает и строкой, и списком (detail отдаёт ["telegram"]);
            # пусто в detail — берём из карточки листинга
            contacts_type=join_names(raw.get("contacts_type")) or card.contacts_type,
            original_title=str(raw.get("original_title") or ""),
            raw=raw if isinstance(raw, dict) else {},
        )

    @property
    def has_contacts(self) -> bool:
        """Есть ли ЧТО вскрывать: contacts_type пустой → reveal не нужен вовсе."""
        return bool(self.contacts_type)

    @property
    def source(self) -> str:
        """Источник вакансии (telegram|scout|global|hirify|ru|ru_global|hh):
        решает, чьё ведро доступа у контактов (проверено живьём:
        telegram ↔ free_vacancy — безлимит; прочие — free_attempt, 3/сутки)."""
        return self.card.source

    @property
    def slug(self) -> str:
        """Полный слаг (id-имя) — ключ эндпоинта контактов и БД."""
        return self.card.slug


# join_names живёт в parsing.py (общий помощник полей сайта)

# ---------------------------------------------------------------- исключения

class HirifyApiError(Exception):
    """Ошибка API по контракту: логика — по code, message — для показа.

    В тексте исключения НИКОГДА нет ключа: Authorization не попадает в str().
    details хранит исходный error-объект (notice, ack_capability, quota…).
    """

    def __init__(self, code: str, status: int = 0, message: str = "",
                 retryable: bool = False, retry_after: float = 0.0,
                 details: Optional[dict] = None):
        self.code = code
        self.status = status
        self.retryable = retryable
        self.retry_after = float(retry_after or 0.0)
        self.details = details or {}
        super().__init__(message or code)

    @property
    def message(self) -> str:
        return str(self.args[0]) if self.args else self.code


class HirifyQuotaError(HirifyApiError):
    """Суточный/скоростной лимит исчерпан (или локальный бюджет): до reset_at
    запросы бессмысленны, ретраить в цикле запрещено."""


class HirifyAuthError(HirifyApiError):
    """Ключ не задан/бит/отозван или нет прав: agent-эндпоинты недоступны."""


# ---------------------------------------------------------------- контакты

def _parse_contact_string(s: str, out: list[Contact]) -> None:
    """Извлечь контакты из одной строки reveal-passthrough: t.me-ссылки,
    @хэндлы, e-mail, http(s)-ссылки вне домена hirify, tg://user?id=."""
    if not s or len(s) > 2000:
        return
    # 1) t.me/<username>[/path] — главный формат «куда откликаться»
    for m in _TELEGRAM_LINK_RE.finditer(s):
        username = m.group(1)
        rest = (m.group(2) or "").strip().rstrip(".,);")
        low = username.lower()
        if low in REVEAL_BLOCKLIST or low in REVEAL_SERVICE_PATHS:
            continue  # t.me/share?url=… и служебные хэндлы — не контакты
        if rest:
            out.append(Contact("channel", f"{username}{rest}", f"@{username}",
                               f"https://t.me/{username}{rest}"))
        else:
            out.append(Contact("username", username, f"@{username}",
                               f"https://t.me/{username}"))
    # 2) @упоминания в тексте (ссылки выше уже разобраны — вырезаем их)
    stripped = _TELEGRAM_LINK_RE.sub(" ", s)
    for m in _MENTION_RE.finditer(stripped):
        handle = m.group(1)
        if handle.lower() in REVEAL_BLOCKLIST:
            continue
        out.append(Contact("username", handle, f"@{handle}", f"https://t.me/{handle}"))
    # 3) tg://user?id=… (личный id без юзернейма)
    for m in _TG_USER_RE.finditer(s):
        out.append(Contact("user_id", m.group(1), f"tg://user?id={m.group(1)}",
                           f"tg://user?id={m.group(1)}"))
    # 4) e-mail
    for m in _EMAIL_RE.finditer(s):
        out.append(Contact("email", m.group(0), m.group(0), f"mailto:{m.group(0)}"))
    # 5) прочие http(s)-ссылки, кроме домена hirify и t.me (t.me — выше)
    for m in _URL_RE.finditer(s):
        url = m.group(0).rstrip(".,);")
        if _HIRIFY_DOMAIN_RE.match(url):
            continue
        host = re.sub(r"^https?://", "", url).split("/", 1)[0].lower()
        if host in ("t.me", "telegram.me") or host.endswith(".t.me"):
            continue  # телеграм-ссылки разобраны выше
        out.append(Contact("link", url, host, url))


def extract_contacts(data: Any) -> list[Contact]:
    """Контакты из reveal-passthrough произвольной формы: спека не фиксирует
    поля (additionalProperties: true) — обходим рекурсивно, собираем строки,
    из каждой достаём t.me/@хэндл/e-mail/ссылку. Порядок сохраняем, дубли
    (kind+value) убираем. Никогда не падаем и ничего не логируем (контакты
    в логи не попадают)."""
    strings: list[str] = []

    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, str):
            strings.append(node)
        elif isinstance(node, dict):
            for v in node.values():
                _walk(v, depth + 1)
        elif isinstance(node, (list, tuple)):
            for v in node:
                _walk(v, depth + 1)

    _walk(data)
    out: list[Contact] = []
    seen: set[tuple[str, str]] = set()
    for s in strings:
        found: list[Contact] = []
        _parse_contact_string(s, found)
        for c in found:
            key = (c.kind, c.value)
            if key not in seen:
                seen.add(key)
                out.append(c)
    return out


# ---------------------------------------------------------------- клиент

class HirifyRestClient:
    """Синхронный клиент официального API. Один экземпляр на процесс:
    держит сессию, локальный суточный счётчик и 60-секундный кэш /me."""

    TIMEOUT = 60.0
    ACCOUNT_CACHE_SEC = 60.0

    def __init__(self, cfg, session=None, min_gap: float = 0.5):
        self.cfg = cfg
        self._sess = session          # тесты подставляют фейк; прод — lazy
        self._own_session = session is None
        self.min_gap = min_gap        # пауза между запросами, сек (анти-метроном)
        self._last_request_ts = 0.0
        self.engine = "none"
        # локальный суточный счётчик (UTC-полночь — сброс)
        self._day_key = ""
        self._day_count = 0
        self._reveal_count = 0
        self._account_cache: tuple[float, Any] = (0.0, None)
        self._warned_filters: set[str] = set()

    # ---------- жизненный цикл ----------

    def _session(self):
        if self._sess is not None:
            return self._sess
        if HAS_CURL_CFFI:
            self._sess = CurlSession(impersonate=self.cfg.impersonate_target or "chrome")
            self.engine = f"curl_cffi({self.cfg.impersonate_target or 'chrome'})"
        else:  # pragma: no cover - зависит от окружения
            self._sess = httpx.Client(timeout=self.TIMEOUT)
            self.engine = "httpx"
        self._own_session = True
        log.info("Двигатель REST-клиента hirify: %s", self.engine)
        return self._sess

    def close(self) -> None:
        if self._sess is not None and self._own_session:
            try:
                close = getattr(self._sess, "close", None)
                if close:
                    close()
            except Exception as e:  # noqa: BLE001 — закрытие не должно ронять бот
                log.debug("Закрытие сессии REST: %s", e)
        self._sess = None

    # ---------- служебное ----------

    def _throttle(self) -> None:
        """Минимальный «человеческий» разрыв между запросами (джиттер)."""
        if self.min_gap <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.min_gap:
            time.sleep(self.min_gap - elapsed + random.uniform(0.05, 0.35))
        self._last_request_ts = time.monotonic()

    def _utc_today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _midnight_in(self) -> float:
        """Секунд до UTC-полуночи (сброса суточного счётчика сайта)."""
        now = datetime.now(timezone.utc)
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(1.0, (midnight - now).total_seconds())

    def _check_local_budget(self) -> None:
        """Локальный суточный бюджет: при исчерпании падаем БЕЗ похода в сеть."""
        today = self._utc_today()
        if today != self._day_key:
            self._day_key = today
            self._day_count = 0
            self._reveal_count = 0
        budget = max(1, self.cfg.hirify_daily_budget)
        if self._day_count >= budget:
            raise HirifyQuotaError(
                "local_daily_budget", 429,
                f"локальный суточный бюджет {budget} запросов исчерпан "
                f"(сделано {self._day_count})",
                retryable=True, retry_after=self._midnight_in())

    def _spend(self) -> None:
        self._day_count += 1

    @staticmethod
    def _retry_after_seconds(resp, error_obj: dict) -> float:
        """Retry-After (сек) из заголовка (RFC 7231: число или дата) или из
        error.retry_after; мусор → запасные 5 с."""
        raw = ""
        try:
            raw = (resp.headers.get("Retry-After") or "").strip()
        except Exception:  # noqa: BLE001 — заголовков может не быть у фейка
            raw = ""
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                try:
                    target = parsedate_to_datetime(raw)
                    if target.tzinfo is None:
                        target = target.replace(tzinfo=timezone.utc)
                    return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        ra = error_obj.get("retry_after")
        if isinstance(ra, (int, float)) and ra > 0:
            return float(ra)
        reset = (error_obj.get("quota") or {}).get("reset_at") if isinstance(error_obj.get("quota"), dict) else None
        if isinstance(reset, (int, float)) and reset > time.time():
            return float(reset - time.time())
        return 5.0

    @staticmethod
    def _unwrap(payload: Any, want_meta: bool = False) -> Any:
        """Конверт: {ok:true,data,meta} → data (+meta); {ok:false,error} →
        исключение; публичный слой (без ok) — как есть."""
        if isinstance(payload, dict) and "ok" in payload:
            if payload.get("ok"):
                if want_meta:
                    return payload.get("data"), payload.get("meta") or {}
                return payload.get("data")
            error = payload.get("error")
            raise HirifyRestClient._error_to_exc(error if isinstance(error, dict) else {})
        return (payload, {}) if want_meta else payload

    @staticmethod
    def _error_to_exc(error: dict, status: int = 0) -> HirifyApiError:
        code = str(error.get("code") or "http_error")
        message = str(error.get("message") or code)
        retryable = bool(error.get("retryable"))
        retry_after = error.get("retry_after")
        try:
            retry_after = float(retry_after) if retry_after is not None else 0.0
        except (TypeError, ValueError):
            retry_after = 0.0
        if code in QUOTA_CODES or status == 429:
            return HirifyQuotaError(code, status or int(error.get("http_status") or 429),
                                    message, retryable, retry_after, error)
        if status in (401, 403) or code in AUTH_CODES:
            return HirifyAuthError(code, status or int(error.get("http_status") or 401),
                                   message, retryable, retry_after, error)
        return HirifyApiError(code, status or int(error.get("http_status") or 0),
                              message, retryable, retry_after, error)

    def _clean_filters(self, filters: dict) -> dict:
        """Выкинуть устаревшие ключи фильтров (спека: not accepted → 422)."""
        out: dict[str, Any] = {}
        for k, v in (filters or {}).items():
            if k in DEPRECATED_FILTER_KEYS:
                if k not in self._warned_filters:
                    self._warned_filters.add(k)
                    log.warning("Фильтр %s устарел (not accepted) — не отправляю", k)
                continue
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                v = ",".join(str(x) for x in v)
            elif isinstance(v, bool):
                v = "true" if v else "false"
            if v != "":
                out[k] = v
        return out

    # ---------- транспорт ----------

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 body: dict | None = None, auth: bool = False) -> Any:
        """Один вызов API с разбором конверта. GET ретраится на транспорт/5xx
        (до 3 попыток с бэкоффом), POST не повторяется вслепую (спека)."""
        if auth and not self.cfg.hirify_agent_key:
            raise HirifyAuthError("unauthenticated", 401,
                                  "ключ Agent API не задан (HIRIFY_AGENT_KEY)")
        self._check_local_budget()
        url = self.cfg.hirify_api_base + path
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.cfg.hirify_agent_key}"
        params = self._clean_filters(params or {})

        attempts = 3 if method == "GET" else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            self._throttle()
            try:
                resp = self._session().request(
                    method, url, params=params or None, json=body,
                    headers=headers, timeout=self.TIMEOUT)
            except (httpx.HTTPError, OSError, ValueError) as e:
                # curl_cffi ошибки — тоже OSError-подобные; ловим широко,
                # но не молча: ретрай только для GET, иначе — наверх
                last_exc = e
                if method == "GET" and attempt < attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise HirifyApiError(
                    "external_unavailable", 0,
                    f"транспорт недоступен: {type(e).__name__}", True) from e
            self._spend()
            status = int(getattr(resp, "status_code", 0) or 0)
            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001 — не JSON: упадёт как external/parse
                payload = None
            if status == 429:
                error_obj = payload.get("error") if isinstance(payload, dict) else None
                error_obj = error_obj if isinstance(error_obj, dict) else {}
                retry_after = self._retry_after_seconds(resp, error_obj)
                raise HirifyQuotaError(
                    str(error_obj.get("code") or "reasonable_rate_limit_exceeded"),
                    429, str(error_obj.get("message") or "лимит запросов"),
                    True, retry_after, error_obj)
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict) and payload.get("ok") is False:
                raise self._error_to_exc(payload["error"], status)
            if status in (401, 403):
                # без тела-конверта: сайт иногда отвечает голым статусом
                raise HirifyAuthError(
                    "unauthenticated" if status == 401 else "missing_ability",
                    status, f"agent-ключ не принят (HTTP {status})")
            if status == 404 or status == 410:
                raise HirifyApiError("not_found", status, "не найдено (404)")
            if status == 422:
                raise HirifyApiError("validation_failed", status,
                                     "параметры запроса отклонены (422)")
            if 500 <= status < 600:
                last_exc = HirifyApiError("external_unavailable", status,
                                          f"hirify вернул HTTP {status}", True)
                if method == "GET" and attempt < attempts - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise last_exc
            if status >= 400:
                raise HirifyApiError("http_error", status,
                                     f"hirify вернул HTTP {status}")
            if payload is None:
                raise HirifyApiError("external_unavailable", status,
                                     "ответ не является JSON")
            return self._unwrap(payload)
        raise HirifyApiError("external_unavailable", 0,
                             f"не удалось выполнить {method} {path}", True)  # pragma: no cover

    # ---------- публичный слой (без ключа) ----------

    def list_page(self, page: int = 1, **filters) -> tuple[list[VacancyCard], int]:
        """GET /api/vacancies?page=N — страница каталога (всегда 15 записей;
        per_page сервер игнорирует — НЕ отправляем). Возвращает (карточки,
        last_page). Форма ответа — Laravel-пагинатор без ok-конверта."""
        params = dict(filters)
        params["page"] = max(1, int(page))
        data = self._request("GET", "/api/vacancies", params=params)
        items: list = []
        last_page = 1
        if isinstance(data, dict):
            raw_items = data.get("data")
            if isinstance(raw_items, list):
                items = raw_items
            try:
                last_page = max(1, int(data.get("last_page") or 1))
            except (TypeError, ValueError):
                last_page = 1
        elif isinstance(data, list):  # на всякий случай: голый список
            items = data
        cards = [VacancyCard.from_raw(it) for it in items if isinstance(it, dict)]
        return [c for c in cards if c.vacancy_id], last_page

    def recent(self, pages: int | None = None, **filters) -> list[VacancyCard]:
        """Свежие вакансии каталога: страницы 1..N (N ≤ 3 — анти-скрейпинг;
        глубже 3 страниц без узкого фильтра — ошибка конфигурации, падаем
        громко). Ходим пока есть данные и не вышли за last_page."""
        n = self.cfg.hirify_list_pages if pages is None else int(pages)
        if n > MAX_LIST_PAGES:
            raise ValueError(
                f"recent(pages={n}): глубже {MAX_LIST_PAGES} страниц каталога — "
                "анти-скрейпинг политика hirify (исправьте HIRIFY_LIST_PAGES)")
        out: list[VacancyCard] = []
        seen: set[int] = set()
        for page in range(1, max(1, n) + 1):
            cards, last_page = self.list_page(page=page, **filters)
            fresh = [c for c in cards if c.vacancy_id not in seen]
            seen.update(c.vacancy_id for c in cards)
            out.extend(fresh)
            if not cards or page >= last_page:
                break
        return out

    def detail(self, slug: str) -> VacancyDetail:
        """GET /api/vacancies/{slug} — полные данные (публично, без ключа).
        Контакт в text вырезан как %contact_placeholder% — сами не восстанавливаем."""
        data = self._request("GET", f"/api/vacancies/{slug}")
        if not isinstance(data, dict):
            raise HirifyApiError("external_unavailable", 0, "карточка вакансии не словарь")
        return VacancyDetail.from_raw(data)

    def facets(self) -> dict:
        """GET /api/vacancies/facets — справочник фильтров (26 групп)."""
        data = self._request("GET", "/api/vacancies/facets")
        return data if isinstance(data, dict) else {}

    # ---------- agent-слой (Bearer) ----------

    def account(self, force: bool = False) -> dict:
        """GET /api/agent/me — лимиты/остатки/квоты (кэш 60 с). Цифры квот
        читаем ТОЛЬКО отсюда. Без ключа — HirifyAuthError без похода в сеть."""
        now = time.monotonic()
        if not force and self._account_cache[1] is not None \
                and now - self._account_cache[0] < self.ACCOUNT_CACHE_SEC:
            return self._account_cache[1]
        data = self._request("GET", "/api/agent/me", auth=True)
        data = data if isinstance(data, dict) else {}
        self._account_cache = (now, data)
        return data

    def _find_first(self, names: tuple[str, ...]) -> Any:
        """Защитный поиск поля в /me: спека не фиксирует имена — обходим
        верхний уровень, meta/limits/quota/usage по одному уровню вниз."""
        data = self._account_cache[1]
        if not isinstance(data, dict):
            return None
        pools = [data]
        for key in ("meta", "limits", "quota", "usage", "rate_limits"):
            sub = data.get(key)
            if isinstance(sub, dict):
                pools.append(sub)
        for pool in pools:
            for name in names:
                if name in pool:
                    return pool[name]
        return None

    def remaining(self) -> int | None:
        """Остаток суточного бюджета запросов (только из /me; None — неизвестно)."""
        for name in ("remaining", "remaining_requests", "daily_remaining",
                     "requests_remaining", "remaining_today"):
            v = self._find_first((name,))
            if v is None:
                continue
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
        return None

    def reveal_allowance(self) -> int | None:
        """Суточный лимит reveal из /me (отдельная квота; None — неизвестно)."""
        data = self._account_cache[1]
        if not isinstance(data, dict):
            return None
        # ищем usage/quotas по операциям — защитно, без фиксированных имён
        for key in ("usage", "quotas", "operations", "by_operation"):
            node = data.get(key)
            if not isinstance(node, dict):
                continue
            for op_key, op in node.items():
                if "reveal" not in str(op_key).lower() or not isinstance(op, dict):
                    continue
                for name in ("limit", "allowed", "quota", "daily_limit", "total"):
                    try:
                        return int(op[name])
                    except (KeyError, TypeError, ValueError):
                        continue
        return None

    def reset_at(self) -> float | None:
        """Unix-time сброса суточного счётчика (из /me; None — неизвестно)."""
        raw = self._find_first(("reset_at", "resets_at", "reset_time", "daily_reset_at"))
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str) and raw:
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
        return None

    def _ack_notice(self, error: HirifyApiError) -> bool:
        """POST /api/agent/notices/ack с операцией из error.ack_capability.
        Лучшее усилие: не вышло — False (вызывающий не ретраит, просто падает)."""
        details = error.details or {}
        notice = details.get("notice")
        notice = notice if isinstance(notice, dict) else {}
        notice_id = str(notice.get("id") or (details.get("details") or {}).get("id") or "")
        action = str(details.get("ack_capability") or "")
        if notice and not notice_id:
            # в notice может лежать сам id без поля id
            for k in ("notice_id", "uuid"):
                if notice.get(k):
                    notice_id = str(notice[k])
                    break
        if not notice_id or not action:
            log.warning("action_required: нет данных для ack (notice.id/ack_capability) — ретрая не будет")
            return False
        try:
            self._request("POST", "/api/agent/notices/ack",
                          body={"id": notice_id, "action": action}, auth=True)
            return True
        except HirifyApiError as e:
            log.warning("ack_notice не прошёл (%s) — ретрая не будет", e.code)
            return False

    def _action_notice_to_log(self, error: HirifyApiError) -> None:
        """Показать notice человеку = в лог и админу (спека: показать
        error.notice.title и error.notice.message)."""
        notice = (error.details or {}).get("notice")
        notice = notice if isinstance(notice, dict) else {}
        title = str(notice.get("title") or "hirify: требуется подтверждение")
        message = str(notice.get("message") or error.message)
        log.warning("hirify notice: %s — %s (подтверждаю через ack и повторяю один раз)",
                    title, message)

    def reveal(self, vacancy_id: int) -> list[Contact]:
        """POST /api/agent/vacancies/{vacancy_id}/reveal — «куда откликаться».
        Числовой vacancy_id (НЕ slug; apply наоборот — по slug). Считает
        отдельную квоту контактов. action_required → notice в лог + ack +
        ОДИН повтор. Пустой результат = контактов не нашлось (не ошибка).
        НИКОГДА не повторять reveal одного vacancy_id без кэша выше."""
        vid = int(vacancy_id)
        if vid < 1:
            raise HirifyApiError("validation_failed", 422, "vacancy_id должен быть числом ≥ 1")
        reveal_budget = int(self.cfg.hirify_reveal_budget or 0)
        if reveal_budget > 0 and self._reveal_count >= reveal_budget:
            raise HirifyQuotaError(
                "local_reveal_budget", 429,
                f"локальный бюджет reveal ({reveal_budget}) исчерпан",
                True, self._midnight_in())
        try:
            data = self._request("POST", f"/api/agent/vacancies/{vid}/reveal", auth=True)
        except HirifyApiError as e:
            if e.code == "action_required":
                self._action_notice_to_log(e)
                if self._ack_notice(e):
                    data = self._request("POST", f"/api/agent/vacancies/{vid}/reveal", auth=True)
                else:
                    raise
            else:
                raise
        self._reveal_count += 1
        contacts = extract_contacts(data)
        log.info("reveal vacancy %d: найдено контактов %d (расход за сутки: reveal=%d)",
                 vid, len(contacts), self._reveal_count)
        return contacts

    def original(self, vacancy_id: int) -> dict:
        """GET /api/agent/vacancies/{vacancy_id}/original — исходный текст
        вакансии до AI-обработки (квота original-text). available=false —
        нечего показать, ничего не списано."""
        return self._request("GET", f"/api/agent/vacancies/{int(vacancy_id)}/original", auth=True) or {}

    def search_agent(self, page: int = 1, per_page: int = 20, **filters) -> tuple[list[dict], dict]:
        """GET /api/agent/vacancies — поиск по фильтрам (compact-карточки,
        per_page разрешён именно здесь). Возвращает (data, meta); meta.total —
        честный total. vacancy_id карточки → reveal/read по числовому id."""
        params = dict(filters)
        params["page"] = max(1, int(page))
        params["per_page"] = max(1, min(100, int(per_page)))
        data, meta = self._request("GET", "/api/agent/vacancies",
                                   params=params, auth=True, want_meta=True)
        items = data if isinstance(data, list) else []
        return items, meta if isinstance(meta, dict) else {}

    # ---------- отчётность ----------

    def spend_line(self) -> str:
        """Одна строка расхода для лога прохода: requests=N/budget reveal=M."""
        return (f"requests={self._day_count}/{max(1, self.cfg.hirify_daily_budget)} "
                f"reveal={self._reveal_count}")

    @property
    def day_count(self) -> int:
        return self._day_count

    @property
    def reveal_count(self) -> int:
        return self._reveal_count
