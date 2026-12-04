"""Резолв контактов в исходном Telegram-посте вакансии (без ключа агента).

Зачем: в публичной карточке hirify контакт вырезан (%contact_placeholder%),
а reveal — платная отдельная квота Agent API. Когда ключа нет (деградированный
режим) или reveal не дал контакта, мы можем найти ИСХОДНЫЙ пост вакансии в
Telegram-канале рекрутера (application_channel) и достать контакт оттуда —
анонимно, через веб-превью t.me/s/<канал> (как обычные ТГ-источники бота).

Как: hirify агрегирует посты из каналов, поэтому текст вакансии — переработка
исходного поста. Надёжный отпечаток — СЛОВА ВОКРУГ плейсхолдера контакта
(то, что в оригинале стоит рядом с «пишите: @hr») плюс заголовок/компания.
Пост канала считается исходником, когда содержит и отпечаток, и заголовок.

Ничего не логируем из вскрытых контактов; каналы читаем анонимно (без
аккаунта), не чаще страницы последних постов на канал за вызов.
"""
from __future__ import annotations

import logging
import re
from .hirify_rest import VacancyDetail, _parse_contact_string
from .parsing import TGContact

log = logging.getLogger("hirify.resolver")

PLACEHOLDER = "%contact_placeholder%"
# Минимальная уверенность, чтобы принять резолв (0..1): заголовок обязан
# совпасть, отпечаток — желательно; иначе рискуем взять контакт чужого поста.
MIN_SCORE = 0.6

# Окно вокруг плейсхолдера, в котором публичный текст нередко «протекает»:
# hirify вырезает контакт, но исходный ТГ-пост часто повторяет хэндл строкой
# ниже («пиши: …\n\n@hr_team»). Берём только это окно — остальной текст
# вакансии не трогаем (там бывают чужие упоминания, меньше ложных срабатываний).
PUBLIC_TEXT_WINDOW_BEFORE = 60
PUBLIC_TEXT_WINDOW_AFTER = 140
# Сколько каналов максимум обходим за один резолв (application_channel +
# запасные из CONTACTS_RESOLVE_CHANNELS).
MAX_CHANNELS = 3

_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{4,}")
_CHANNEL_RE = re.compile(
    r"(?:https?://)?(?:t\.me/|@)([a-zA-Z][a-zA-Z0-9_]{3,31})", re.IGNORECASE)


def _words(text: str) -> set[str]:
    """Информативные слова (≥4 символа) в нижнем регистре."""
    return {w.lower() for w in _WORD_RE.findall(text or "")}


def parse_channel_name(raw: str) -> str:
    """'@acme_hr' | 'https://t.me/acme_hr' | 't.me/s/acme_hr' → 'acme_hr'."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    m = _CHANNEL_RE.search(raw)
    if not m:
        return raw.lstrip("@").strip() if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", raw) else ""
    name = m.group(1)
    return "" if name.lower() in ("s", "share", "joinchat") else name


def fingerprint(detail: VacancyDetail) -> set[str]:
    """Слова вокруг плейсхолдера контакта — «соседи» вырезанного контакта
    в исходном посте (обычно «Пишите: … / Telegram: …»)."""
    text = (detail.clear_text or detail.text or "")
    idx = text.find(PLACEHOLDER)
    if idx < 0:
        return set()
    window = text[max(0, idx - 100): idx + len(PLACEHOLDER) + 60]
    return _words(window.replace(PLACEHOLDER, " "))


def _score_post(post_text: str, fp: set[str], title_words: set[str]) -> float:
    """Насколько пост канала похож на исходник этой вакансии: заголовок
    обязан совпасть целиком (или почти), отпечаток — поддержать."""
    if not title_words:
        return 0.0
    words = _words(post_text)
    if not words:
        return 0.0
    title_hit = len(title_words & words) / len(title_words)
    if title_hit < 0.99 and title_hit < 0.6:
        return 0.0  # заголовок не совпал — чужой пост
    score = 0.6 * min(1.0, title_hit / 0.6) if title_hit else 0.0
    if fp:
        fp_hit = len(fp & words) / len(fp)
        score = 0.6 + 0.4 * fp_hit  # заголовок совпал → база 0.6, отпечаток добирает
    return score


def _contacts_from_post(text: str, channel_name: str) -> list[TGContact]:
    """Контакты из текста поста: тот же защитный разбор, что у reveal
    (блок-лист хэндлов и служебных путей), плюс исключение ссылок на сам канал."""
    from .hirify_rest import Contact

    found: list[Contact] = []
    _parse_contact_string(text or "", found)
    out: list[TGContact] = []
    low_ch = (channel_name or "").lower()
    for c in found:
        if c.kind in ("username", "channel") and c.value.lower().rstrip("/0123456789").split("/")[0] == low_ch:
            continue  # ссылка поста на свой же канал — не контакт рекрутера
        if c.kind == "link":
            continue  # ссылка-вебсайт не «прямой контакт» — кнопку не собираем
        out.append(c.as_tg())
    return out


def contacts_from_public_text(detail: VacancyDetail) -> list[TGContact]:
    """Прямые контакты из ПУБЛИЧНОГО текста карточки (без ключа и каналов).

    Маскировка hirify вырезает контакт в %contact_placeholder%, но исходный
    ТГ-пост нередко повторяет хэндл строкой ниже (подпись автора, дубль
    контакта) — и он остаётся в публичном text/clear_text, который сайт
    отдаёт каждому анонимному посетителю. Разбор — тот же защитный, что у
    reveal (блок-лист хэндлов и служебных путей); ссылки-«сайты» (kind=link)
    не берём — это не прямой контакт рекрутера. Смотрим только в окно
    вокруг плейсхолдера: по структуре поста контакт стоит именно там.
    """
    from .hirify_rest import Contact

    text = (detail.clear_text or detail.text or "")
    idx = text.find(PLACEHOLDER)
    if idx < 0:
        return []
    window = text[max(0, idx - PUBLIC_TEXT_WINDOW_BEFORE):
                  idx + len(PLACEHOLDER) + PUBLIC_TEXT_WINDOW_AFTER]
    found: list[Contact] = []
    _parse_contact_string(window.replace(PLACEHOLDER, " "), found)
    out: list[TGContact] = []
    seen: set[tuple[str, str]] = set()
    for c in found:
        if c.kind == "link":
            continue  # сайт-ссылка — не «прямой контакт»
        key = (c.kind, c.value.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(c.as_tg())
    return out


async def resolve_contacts(detail: VacancyDetail, cfg, channel_client) -> tuple[list[TGContact], float]:
    """Найти прямой контакт вакансии без ключа агента.

    Шаг 0 — публичный текст карточки: маскировка контакта нередко
    «протекает» (хэндл стоит строкой ниже плейсхолдера) — берём оттуда,
    это дешевле и надёжнее поиска канала. Шаг 1 — исходный пост в
    Telegram-канале (application_channel + запасные из
    CONTACTS_RESOLVE_CHANNELS, не больше MAX_CHANNELS).

    Возвращает (контакты, score 0..1). Пусто — не нашли (кнопка «Открыть на
    hirify» / повтор по нажатию).
    """
    # 0) «протёкший» контакт в публичном тексте — уверенность полная:
    # хэндл стоит в самой карточке, которую сайт отдаёт всем
    direct = contacts_from_public_text(detail)
    if direct:
        log.info("Резолв вакансии %s: контакт найден в публичном тексте карточки",
                 detail.card.slug)
        return direct, 1.0

    names: list[str] = []
    for raw in (detail.application_channel, cfg.contacts_resolve_channels):
        for part in (raw or "").replace(",", " ").split():
            name = parse_channel_name(part)
            if name and name.lower() not in {n.lower() for n in names}:
                names.append(name)
    names = names[:MAX_CHANNELS]
    if not names:
        return [], 0.0

    fp = fingerprint(detail)
    title_words = _words(detail.card.title or detail.original_title or "")
    if not fp and not title_words:
        return [], 0.0

    best: tuple[list[TGContact], float] = ([], 0.0)
    for name in names:
        try:
            posts = await channel_client.fetch_posts(name)
        except Exception as e:  # noqa: BLE001 — канал не читается — идём дальше
            log.debug("Канал резолва %s не читается (%s)", name, e)
            continue
        for post in posts:
            text = str(post.get("text") or "")
            if not text:
                continue
            score = _score_post(text, fp, title_words)
            if score < MIN_SCORE or score <= best[1]:
                continue
            contacts = _contacts_from_post(text, name)
            if contacts:
                best = (contacts, score)
    if best[0]:
        log.info("Резолв вакансии %s: контакт найден в исходном канале (уверенность %.2f)",
                 detail.card.slug, best[1])
    return best


def contacts_from_cached(raw_list: list) -> list[TGContact]:
    """Кэш БД (resolved.contacts) → TGContact (kind/value/display/url/origin)."""
    out: list[TGContact] = []
    for c in raw_list or []:
        if not isinstance(c, dict):
            continue
        kind = str(c.get("kind") or "")
        value = str(c.get("value") or "")
        if not kind or not value:
            continue
        out.append(TGContact(kind, value,
                             str(c.get("display") or value),
                             str(c.get("url") or ""),
                             str(c.get("origin") or c.get("source") or "cached")))
    return out


def cached_as_json(contacts: list[TGContact]) -> list[dict]:
    """TGContact → JSON для кэша resolved.contacts и таблицы contacts (T6):
    kind/value/display + origin — как именно добыт контакт (free_vacancy |
    free_attempt | resolve | reveal)."""
    return [{"kind": c.kind, "value": c.value, "display": c.display,
             "url": c.url, "origin": c.source}
            for c in contacts]


def fingerprint_preview(detail: VacancyDetail) -> str:
    """Отладочный вид отпечатка (для тестов и диагностики; без контактов)."""
    return " ".join(sorted(fingerprint(detail)))[:120]
