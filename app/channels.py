"""Источник-дополнение: публичные Telegram-каналы с вакансиями.

Зачем: hirify.me — не единственный кладезь; целевые индустрии (iGaming,
CPA/маркетинг, пейменты) плотнее живут в тематических ТГ-каналах. Каналы
публичные, поэтому читаем их БЕЗ Telegram-аккаунта и БЕЗ бота в канале:
страница веб-превью https://t.me/s/<name> отдаёт последние ~20 постов как
обычный HTML — анонимный GET, как фиды hirify (cookie и «просмотры»
аккаунта не тратятся вовсе).

Каждый пост проходит тем же конвейером, что и текст от юзера (/card,
автокарточки): детектор looks_like_vacancy → parse_vacancy_text → Vacancy
→ карточки (Пузырь/Rich/Классика) → рассылка подписчикам раздела канала.

Дедуп: детерминированный ОТРИЦАТЕЛЬНЫЙ job_id из (имя канала, id поста) —
в минус-пространство, куда реальные id вакансий hirify (положительные) не
достают; вакансии из /card живут в 700M+, идём ещё левее.

Свежесть: datetime поста (UTC) ложится в item["created_at"] — общий фильтр
монитора (FRESH_WINDOW_MIN) режет старьё точно так же, как для фида hirify.
"""
from __future__ import annotations

import logging
import re
import zlib
from html.parser import HTMLParser

from .config import Config

log = logging.getLogger("hirify.channels")

HAS_CURL_CFFI = False
try:
    from curl_cffi import CurlAsyncSession  # type: ignore[import-untyped]

    HAS_CURL_CFFI = True
except Exception:  # noqa: BLE001 - ImportError или битая библиотека
    CurlAsyncSession = None  # type: ignore[assignment]

import httpx  # noqa: E402  (после try-импорта: curl_cffi может отсутствовать)

# --- разбор HTML-превью t.me/s/<channel> ---------------------------------------

_CHANNEL_PAGE_URL = "https://t.me/s/{name}"
# embed-виджет одного поста: работает и у КАНАЛОВ, и у СУПЕРГРУПП (чатов) —
# единственный анонимный путь читать чаты (t.me/s у них пустой)
_EMBED_URL = "https://t.me/{name}/{mid}?embed=1&mode=tme"
# маркеры страницы-заглушки t.me/<name> («канал приватный/не существует») —
# только для диагностики в логе, разбор не блокируем: валидная s-страница
# тоже содержит кнопки шапки, и посты важнее догадок по маркерам
_NOT_PUBLIC_MARKERS = ("tgme_page_action", "If you have Telegram")


class ChannelTransientError(Exception):
    """Временный отказ t.me (HTTP 429 / 5xx) — троттлинг Telegram.

    Для embed-виджетов чатов (app/tg_groups): транзиент НЕ значит «поста
    нет» — поиск верха и курсор от него не должны ломаться; вызывающий
    пропускает источник в этом проходе без штрафа ("тихий час").
    """


def channel_job_id(channel: str, message_id: int) -> int:
    """Детерминированный id поста канала: ОТРИЦАТЕЛЬНЫЙ (не пересекается
    с hirify ~1,4M и карточками /card 700M+). crc32(канал)·2^28 + id поста
    (id постов сейчас ~сотни миллионов — в 2^28 влезает с запасом)."""
    h = zlib.crc32(channel.encode("utf-8")) & 0xFFFFFFFF
    return -((h << 28) | (message_id & 0xFFFFFFF))


# Контакт в href, а не в тексте: каналы вакансий (напр. iGamingoffice) дают
# ссылку рекрутера якорем «✅ Контакт для связи» — видимый текст лишь маркер,
# username спрятан в href (t.me/<username>). Без вытаскивания href пост
# отбраковывается фильтром «нет контакта» целиком. Слова-признаки якоря
# (RU/EN), по которым href считаем контактом вакансии: мимо — промо-подписки
# («Подпишитесь на канал»), инвайты t.me/+…, ссылки на другие посты.
_CONTACT_ANCHOR_RE = re.compile(
    r"(контакт|связ|отклик|резюме|написать|писать|в\s*лс|личк|hr\b"
    r"|contact|apply|dm\b|cv\b|resume|message)",
    re.IGNORECASE,
)
# Ссылка на юзера (рекрутера): t.me/<username> БЕЗ хвоста пути. Инвайты
# (t.me/+…), посты каналов (t.me/<name>/<id>) и сервисные пути не подходят.
_TG_USER_LINK_RE = re.compile(
    r"^(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?$", re.IGNORECASE)


class _PostExtractor(HTMLParser):
    """Вытаскивает из t.me/s посты: id (data-post="канал/123"), текст
    (div.tgme_widget_message_text) и дату (<time datetime=…>).

    Пост «закрыт» началом следующего (посты — сиблинги), а не </div>:
    внутри wrap вложенные div'ы, точный трекинг глубины лишний.

    Реальная разметка t.me/s (сверено живой пробой с Actions): id поста —
    data-post на ВНУТРЕННЕМ div (tgme_widget_message), а НЕ на wrap —
    там его нет; поэтому id берём с первого data-post внутри открытого поста.

    Особенности разметки, которые учитываем: <br/> → \\n, <img alt="🔥"> →
    эмодзи из alt, <a>текст</a> → текст (юserнеймы Telegram сам оборачивает
    ссылкой — текст и есть @упоминание), сущности (&amp;…) — convert_charrefs.

    Контакт в href: у каналов-вакансий (напр. iGamingoffice) ссылка
    рекрутера живёт в href якоря «✅ Контакт для связи», видимый текст —
    лишь маркер. Такой username собираем отдельно и дописываем в текст
    поста строкой «✉️ Контакт: @…» (если его нет в @упоминаниях/ссылках
    текста) — иначе конвейер отбракует пост «нет контакта».
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[dict] = []
        self._id: int | None = None
        self._dt: str = ""
        self._parts: list[str] = []
        self._capture = False
        self._in_anchor = False
        self._post_open = False
        self._channel = ""           # имя канала (ссылки на себя — не контакт)
        self._anchor_href = ""       # href открытого внутри-текстового якоря
        self._anchor_parts: list[str] = []  # видимый текст открытого якоря
        self._contact_candidates: list[str] = []  # username'ы из contact-якорей

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class") or ""
        if tag == "div" and "tgme_widget_message_wrap" in cls:
            self._flush()
            self._id = None
            self._dt = ""
            self._parts = []
            self._contact_candidates = []
            self._post_open = True
            # старая структура держала data-post прямо на wrap — берём и его
            dp = a.get("data-post") or ""
            if dp:
                mid = dp.partition("/")[2]
                self._id = int(mid) if mid.isdigit() else None
            return
        if not self._post_open:
            return
        data_post = a.get("data-post") or ""
        if tag == "div" and data_post and self._id is None:
            mid = data_post.partition("/")[2]
            self._id = int(mid) if mid.isdigit() else None
            if not self._channel:
                self._channel = data_post.partition("/")[0]
        elif tag == "time" and not self._dt:
            self._dt = a.get("datetime") or ""
        elif tag == "div" and "tgme_widget_message_text" in cls:
            self._capture = True
        if self._capture:
            if tag == "br":
                self._parts.append("\n")
            elif tag == "img":
                alt = a.get("alt") or ""
                if alt:
                    self._parts.append(alt)  # эмодзи-картинки: текст = alt
                    if self._in_anchor:
                        self._anchor_parts.append(alt)
            elif tag == "a":
                self._in_anchor = True
                if not self._anchor_href:
                    self._anchor_href = a.get("href") or ""
                    self._anchor_parts = []

    def handle_endtag(self, tag: str) -> None:
        if self._capture and tag == "div":
            self._capture = False
        if tag == "a":
            self._in_anchor = False
            if self._anchor_href and self._capture:
                self._register_contact(
                    self._anchor_href, "".join(self._anchor_parts))
            self._anchor_href = ""
            self._anchor_parts = []

    def handle_data(self, data: str) -> None:
        if self._capture and data:
            self._parts.append(data)
            if self._in_anchor:
                self._anchor_parts.append(data)

    def _register_contact(self, href: str, anchor_text: str) -> None:
        """Якорь с href t.me/<username>: контакт вакансии, если текст якоря —
        маркер («Контакт для связи»/«Откликнуться»/…) либо сам username.
        Инвайты t.me/+…, посты t.me/<канал>/<id> и промо-подписки (имя
        стороннего канала без слов-маркеров) мимо — не контакт."""
        m = _TG_USER_LINK_RE.match((href or "").strip())
        if not m:
            return
        username = m.group(1)
        low = (anchor_text or "").strip().lower()
        if username.lower() == self._channel.lower():
            return  # канал ссылается на себя — не контакт
        if not (_CONTACT_ANCHOR_RE.search(low)
                or username.lower() in low
                or f"@{username}".lower() in low):
            return
        if username not in self._contact_candidates:
            self._contact_candidates.append(username)

    def _flush(self) -> None:
        if self._id is None:
            return
        text = "".join(self._parts).strip()
        if text and self._contact_candidates:
            # контакт из href, не попавший в текст — дописываем строкой;
            # username уже есть в тексте (@упоминание/ссылка) — не дублируем
            low = text.lower()
            for u in self._contact_candidates:
                if (f"@{u}".lower() not in low
                        and f"t.me/{u}".lower() not in low):
                    text += f"\n✉️ Контакт: @{u}"
                    low = text.lower()
        if text:
            self.posts.append({"id": self._id, "created_at": self._dt, "text": text})
        self._id = None
        self._post_open = False
        self._contact_candidates = []

    def close(self) -> None:  # последний пост не имеет «следующего»
        self._flush()
        super().close()


def parse_channel_html(html: str) -> list[dict]:
    """HTML страницы t.me/s/<name> → [{id, created_at, text}].

    Пусто/канал не публичный → []. Никогда не бросает исключение.
    """
    if not html:
        return []
    try:
        p = _PostExtractor()
        p.feed(html)
        p.close()
        return p.posts
    except Exception:  # noqa: BLE001 — разбор НИКОГДА не роняет проход
        log.exception("Разбор HTML канала сломался — пропускаю страницу")
        return []


# --- клиент --------------------------------------------------------------------


class ChannelClient:
    """Анонимный читатель t.me/s: curl_cffi (Chrome TLS/HTTP2) с откатом на httpx."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._curl = None
        self._httpx: httpx.AsyncClient | None = None

    async def open(self) -> None:
        if self._curl is not None or self._httpx is not None:
            return
        target = (getattr(self.cfg, "impersonate_target", "") or "chrome").strip()
        if HAS_CURL_CFFI:
            try:
                self._curl = CurlAsyncSession(impersonate=target)  # type: ignore[misc]
                log.info("Каналы: curl_cffi, имперсонация %s", target)
                return
            except Exception as e:  # noqa: BLE001
                log.warning("curl_cffi не поднялся (%s) — каналы читаем httpx", e)
        self._httpx = httpx.AsyncClient(
            timeout=self.cfg.request_timeout_sec, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/131.0.0.0 Safari/537.36"},
        )

    async def close(self) -> None:
        if self._curl is not None:
            await self._curl.close()
            self._curl = None
        if self._httpx is not None:
            await self._httpx.aclose()
            self._httpx = None

    async def fetch_page(self, name: str) -> tuple[str, int, str]:
        """(html, HTTP-статус, финальный URL) страницы веб-превью канала.

        Диагностика редиректов: t.me/s/<имя> непубличного канала уводит на
        заглушку t.me/<имя> («канал не существует»).
        """
        await self.open()
        url = _CHANNEL_PAGE_URL.format(name=name)
        if self._curl is not None:
            r = await self._curl.get(url, headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"})
            return r.text, r.status_code, str(r.url)
        assert self._httpx is not None
        r = await self._httpx.get(url)
        return r.text, r.status_code, str(r.url)

    async def fetch_posts(self, name: str) -> list[dict]:
        """Последние посты публичного канала (одна страница веб-превью)."""
        html, _status, _url = await self.fetch_page(name)
        posts = parse_channel_html(html)
        if not posts:
            hint = ""
            if any(m in html for m in _NOT_PUBLIC_MARKERS):
                hint = " (канал не публичный/не существует?)"
            elif not html.strip():
                hint = " (пустой ответ)"
            log.warning("Канал %s: постов не прочитано%s", name, hint)
        return posts

    async def fetch_embed(self, name: str, message_id: int) -> str:
        """HTML embed-виджета одного сообщения (чаты-источники, app/tg_groups).

        t.me/s не отдаёт историю супергрупп (чат ≠ канал), но виджет
        поста https://t.me/<name>/<id>?embed=1 отдаёт: data-post,
        дату и полный текст — анонимно, без бота в чате. Страница
        «пост не найден» (сообщение удалено/служебное/не существует)
        отвечает тем же 200, но без data-post — различает парсер
        app/tg_groups.parse_embed_html.

        HTTP 429/5xx — ChannelTransientError: троттлинг, а не «поста нет»."""
        await self.open()
        url = _EMBED_URL.format(name=name, mid=message_id)
        if self._curl is not None:
            r = await self._curl.get(url, headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"})
            status, text = r.status_code, r.text
        else:
            assert self._httpx is not None
            r = await self._httpx.get(url)
            status, text = r.status_code, r.text
        if status == 429 or 500 <= status < 600:
            raise ChannelTransientError(
                f"HTTP {status} от t.me/{name}/{message_id}")
        return text
