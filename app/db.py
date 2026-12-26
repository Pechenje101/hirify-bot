"""SQLite-хранилище: дедупликация вакансий, подписчики, настройки.

Надёжность: WAL-журнал (переживает сбои, быстрее коммиты), busy_timeout,
потокобезопасность через один RLock. Ретраи: вакансии со статусом
send_failed/fetch_failed считаются «ещё не обработанными» — известные id
(known_job_ids) их не возвращает, поэтому монитор повторит попытку в
следующем проходе (ограничено счётчиком attempts).

Статус 'new' тоже не финальный: он означает «добавлена в этом проходе, но
обработка оборвалась» (например, рестарт GitHub Actions посреди прохода).
Если бы known_job_ids возвращал такие вакансии как «известные», они
навсегда выпадали бы из рассылки — поэтому и они ретраятся.

Настройки подписчика живут прямо в таблице subscribers:
- feeds  — JSON-список выбранных разделов (пустая строка = «по умолчанию»,
  то есть все разделы из HIRIFY_FEEDS);
- silent — 1 = тихий режим (без звука уведомлений);
- display — вид карточек: 'bubble' | 'rich' | 'classic' | '' (= auto).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

_LOCK = threading.RLock()

# Допустимые виды карточек (персональная настройка в /settings)
DISPLAY_MODES = ("auto", "bubble", "rich", "classic")
DEFAULT_DISPLAY = "auto"

# Статусы-«не финализировано»: монитор обязан повторить попытку.
# 'new' — добавлена в проход, который оборвался до mark_job (рестарт/сбой):
# такую вакансию нельзя считать обработанной, иначе она потеряется навсегда.
RETRYABLE_STATUSES = ("send_failed", "fetch_failed", "new")

# Для дайджеста (/digest) не показываем: посты-не-вакансии (болтовня каналов),
# скам, fetch_failed (страницы, которые так и не прочитали), дубли контента
# (та же вакансия уже доставлялась из другого источника).
DIGEST_HIDDEN_STATUSES = (
    "skipped_not_vacancy",
    "skipped_scam",
    "fetch_failed",
    "skipped_duplicate",
)

# Дедуп по содержимому работает в этом окне: репосты HR случаются за часы-дни;
# старше — уже не дубли, а «возобновили набор» (правильное решение — показать).
DEDUP_WINDOW_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id      INTEGER PRIMARY KEY,
    slug        TEXT,
    url         TEXT,
    title       TEXT,
    company     TEXT,
    salary      TEXT,
    tg_contacts TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    first_seen  TEXT NOT NULL,
    sent_at     TEXT,
    status      TEXT NOT NULL DEFAULT 'new',  -- new|sent|skipped_no_contact|failed|fetch_failed|send_failed
    -- rest-эпоха: числовой id вакансии hirify (NULL — легаси/ТГ) и источник
    vacancy_id  INTEGER,
    source      TEXT NOT NULL DEFAULT '',     -- hirify_rest | tg | '' (легаси-cookie)
    -- бесплатная эпоха контактов: access_type ответа /contacts
    -- (free_vacancy | free_attempt; NULL — не спрашивали/резолв)
    access_type TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

-- Кэш вскрытых/разрешённых контактов: повторный reveal одного vacancy_id —
-- НИКОГДА (квота контактов отдельная и дорогая). score — уверенность
-- резолва (reveal=1.0, резолв по отпечатку — ниже).
CREATE TABLE IF NOT EXISTS resolved (
    vacancy_id INTEGER PRIMARY KEY,
    slug       TEXT NOT NULL DEFAULT '',
    contacts   TEXT NOT NULL DEFAULT '[]',
    source     TEXT NOT NULL DEFAULT '',   -- free_vacancy | free_attempt | resolve | reveal
    score      REAL NOT NULL DEFAULT 0,
    ts         TEXT NOT NULL DEFAULT ''
);

-- Происхождение каждого контакта (T6): free_vacancy | free_attempt |
-- resolve — чем именно добыт, независимо от способа кэширования.
CREATE TABLE IF NOT EXISTS contacts (
    job_id  INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    value   TEXT NOT NULL,
    display TEXT NOT NULL DEFAULT '',
    origin  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_contacts_job ON contacts(job_id);

-- Локальный суточный счётчик бесплатных попыток /contacts (ведро
-- free_attempt, 3/сутки): раны замещают друг друга — чтобы не гадать,
-- сколько осталось, до первого ответа сервера.
CREATE TABLE IF NOT EXISTS contact_attempts (
    day  TEXT PRIMARY KEY,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS subscribers (
    chat_id     INTEGER PRIMARY KEY,
    username    TEXT,
    created_at  TEXT NOT NULL
);
-- настройки рассылки на подписчика добавляются миграцией в __init__
-- (feeds TEXT: JSON-массив ключей разделов, '' = по умолчанию; silent INTEGER)

-- Подписки уведомлений мини-аппа Gwaki Jobs (24.12): КАТЕГОРИИ, не разделы
-- hirify. Выбор делается в @Gwvaki_bot (/start → кнопки категорий) или в
-- мини-аппе («Мои уведомления»); уведомление уходит при ПУБЛИКАЦИИ вакансии
-- в канал @gwvaki (крючок в handlers/_mod_publish) — из выгрузки витрины,
-- матчингом заголовка по словарю CATS (app/gwvaki_site.notify_subscribers).
-- ПУСТОЙ cats = «все категории» (осознанный выбор всего), NULL/строки нет —
-- «настройки не открывал» (уведомлений нет: /start больше не включает
-- «все вакансии» молча — решение владельца 24.12). kw = ключевые слова
-- (необязательно, AND-матч по заголовку), muted — тихая доставка.
CREATE TABLE IF NOT EXISTS cat_subs (
    chat_id    INTEGER PRIMARY KEY,
    cats       TEXT,                -- NULL: не настраивал; '' : все; иначе JSON-массив
    kw         TEXT NOT NULL DEFAULT '',  -- ключевые слова, пробел (запятая)-разделённые
    muted      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Голосование вакансий в мини-аппе (26.12): один человек — один голос на
-- вакансию (UNIQUE(job_id, chat_id)): смена или снятие ставится UPSERT'ом.
-- voice: 'up' | 'down' | '' (снятие). Счётчики витрины — GROUP BY поверх
-- этой таблицы; персональных голосов наружу (в votes.json) не отдаём.
CREATE TABLE IF NOT EXISTS job_votes (
    job_id    INTEGER NOT NULL,
    chat_id   INTEGER NOT NULL,
    voice     TEXT    NOT NULL,
    voted_at  TEXT    NOT NULL,
    PRIMARY KEY (job_id, chat_id)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Тонкая обёртка над sqlite3, потокобезопасная (один замок)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            # WAL: безопаснее при сбоях и не блокирует читателей
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(SCHEMA)
            # 13.11 (вечер): воронка «Откликнуться» убрана — кнопка на постах
            # канала больше не ведёт в личку бота (читатель остаётся в канале,
            # пишет рекрутеру его кнопкой). Таблицу откликов и кеш username
            # бота сносим: код их больше не читает и не пишет.
            self.conn.execute("DROP TABLE IF EXISTS applies")
            self.conn.execute("DELETE FROM settings WHERE key='bot_username'")
            # миграция старых баз: колонка attempts
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")}
            if "attempts" not in cols:
                self.conn.execute(
                    "ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
                )
            # миграция старых баз: модерация публикаций (канал владельца):
            # mod_status — '' (обычная рассылка) | 'queue' | 'posted' | 'no';
            # payload — ПОЛНЫЙ JSON Vacancy при постановке в очередь: описание,
            # стек и контакты нужны для повторного рендера карточки в момент
            # нажатия «Опубликовать» (раны Actions самозамещаются — панель и
            # нажатие живут в разных ранах, между ними был рестарт)
            if "mod_status" not in cols:
                self.conn.execute(
                    "ALTER TABLE jobs ADD COLUMN mod_status TEXT NOT NULL DEFAULT ''"
                )
            if "payload" not in cols:
                self.conn.execute(
                    "ALTER TABLE jobs ADD COLUMN payload TEXT NOT NULL DEFAULT ''"
                )
            # миграция старых баз: дедуп контента + публикация в канал владельца:
            # dedup_hash — отпечаток «заголовок+компания» для межисточникового
            # дедупа (копии одной вакансии в разных ТГ-каналах имеют разные id);
            # chan_msg_id — id поста в канале (закрыть вакансию/удалить пост,
            # ссылки в вечернем дайджесте); posted_at — время публикации
            # (дайджест дня и недельная аналитика)
            for name, ddl in (
                ("dedup_hash", "TEXT NOT NULL DEFAULT ''"),
                ("chan_msg_id", "INTEGER NOT NULL DEFAULT 0"),
                ("posted_at", "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl}")
            # миграция старых баз: rest-эпоха — числовой vacancy_id hirify и
            # источник записи (hirify_rest | tg | '' = легаси-cookie);
            # бесплатная эпоха — access_type ответа /contacts (T6)
            for name, ddl in (
                ("vacancy_id", "INTEGER"),
                ("source", "TEXT NOT NULL DEFAULT ''"),
                ("access_type", "TEXT"),
            ):
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {ddl}")
            # миграция старых баз (15.12): переезд канала публикаций
            # @Gambleworkvac → @gwvaki. post_link — база ссылки «где лежит
            # пост» (https://t.me/<имя>): пишется при публикации; у постов
            # ДО переезда ведёт в старый канал (они там и остались), после —
            # в новый. Разметку истории делаем одной командой по времени
            # переезда: первый пост @gwvaki — 15.12 20:53 UTC, раньше —
            # публикации в @Gambleworkvac. Без колонки ссылки дайджеста и
            # витрины строились на «текущий канал» и у старых постов били
            # в несуществующие сообщения.
            if "post_link" not in cols:
                self.conn.execute(
                    "ALTER TABLE jobs ADD COLUMN post_link TEXT NOT NULL DEFAULT ''"
                )
                self.conn.execute(
                    "UPDATE jobs SET post_link='https://t.me/Gambleworkvac'"
                    " WHERE post_link='' AND chan_msg_id>0 AND posted_at!=''"
                    " AND datetime(posted_at) < '2026-12-15 20:53'"
                )
                self.conn.execute(
                    "UPDATE jobs SET post_link='https://t.me/gwvaki'"
                    " WHERE post_link='' AND chan_msg_id>0 AND posted_at!=''"
                )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_dedup ON jobs(dedup_hash)"
            )
            # индексы rest-эпохи — строго ПОСЛЕ миграции колонок: легаси-базы
            # приходят без vacancy_id, а CREATE INDEX в SCHEMA выполнялся бы
            # до ALTER'а и падал (индекс по несуществующей колонке)
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_vacancy_id"
                " ON jobs(vacancy_id) WHERE vacancy_id IS NOT NULL"
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_slug ON jobs(slug)")
            # миграция старых баз: настройки подписчика (feeds, silent, display)
            scols = {r[1] for r in self.conn.execute("PRAGMA table_info(subscribers)")}
            if "feeds" not in scols:
                self.conn.execute(
                    "ALTER TABLE subscribers ADD COLUMN feeds TEXT NOT NULL DEFAULT ''"
                )
            if "silent" not in scols:
                self.conn.execute(
                    "ALTER TABLE subscribers ADD COLUMN silent INTEGER NOT NULL DEFAULT 0"
                )
            if "display" not in scols:
                self.conn.execute(
                    "ALTER TABLE subscribers ADD COLUMN display TEXT NOT NULL DEFAULT ''"
                )
            self.conn.commit()

    # ---------- вакансии ----------

    def known_job_ids(self, ids: Iterable[int]) -> set[int]:
        """Вернуть подмножество ids, которые уже обработаны (не требуют попытки).

        send_failed/fetch_failed/new в результат НЕ попадают — монитор их
        повторит ('new' — проход оборвался до финализации, напр. рестарт).
        Запрос идёт чанками: SQLite ограничивает число подставляемых переменных.
        """
        ids = list(ids)
        if not ids:
            return set()
        out: set[int] = set()
        retry_clause = (
            " AND status NOT IN (" + ",".join("?" * len(RETRYABLE_STATUSES)) + ")"
        )
        with _LOCK:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                ph = ",".join("?" * len(chunk))
                rows = self.conn.execute(
                    f"SELECT job_id FROM jobs WHERE job_id IN ({ph}){retry_clause}",
                    chunk + list(RETRYABLE_STATUSES),
                ).fetchall()
                out.update(r["job_id"] for r in rows)
        return out

    def job_attempts(self, job_id: int) -> int:
        with _LOCK:
            row = self.conn.execute(
                "SELECT attempts FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return int(row["attempts"] or 0) if row else 0

    def bump_job_attempts(self, job_id: int) -> int:
        """+1 к счётчику попыток; возвращает новое значение."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET attempts=COALESCE(attempts,0)+1 WHERE job_id=?",
                (job_id,),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT attempts FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return int(row["attempts"] or 0) if row else 0

    def job_status(self, job_id: int) -> str | None:
        with _LOCK:
            row = self.conn.execute(
                "SELECT status FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return row["status"] if row else None

    def get_job(self, job_id: int) -> dict | None:
        """Вся строка вакансии (slug/url/title/tg_contacts/…) — для кнопки
        «Показать контакты» и модерации публикаций (mod_status + payload)."""
        with _LOCK:
            row = self.conn.execute(
                "SELECT job_id, slug, url, title, company, salary, tg_contacts,"
                " attempts, first_seen, sent_at, status, mod_status, payload,"
                " dedup_hash, chan_msg_id, posted_at, vacancy_id, source, access_type"
                " FROM jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def recent_jobs(
        self,
        limit: int = 12,
        exclude: Iterable[str] = DIGEST_HIDDEN_STATUSES,
    ) -> list[dict]:
        """Самые свежие вакансии (новые сверху) — кандидаты дайджеста /digest.

        Сортировка по first_seen DESC (записи одну секундой — job_id DESC как
        развязка). exclude — статусы, которые человеку показывать не нужно
        (не-вакансии, скам, нечитанные страницы); сами строки в БД остаются
        для /stats и дедупликации. tg_contacts — уже материализованные в БД
        контакты (рассылка в auto-режиме или кнопка «контакты»): дайджест
        читает их из кэша и НЕ ходит на сайт за новыми.
        """
        ex = tuple(exclude)
        q = (
            "SELECT job_id, slug, url, title, company, salary, tg_contacts,"
            " first_seen, sent_at, status FROM jobs"
        )
        args: list = []
        if ex:
            q += " WHERE status NOT IN (" + ",".join("?" * len(ex)) + ")"
            args.extend(ex)
        q += " ORDER BY first_seen DESC, job_id DESC LIMIT ?"
        args.append(limit)
        with _LOCK:
            rows = self.conn.execute(q, args).fetchall()
        return [dict(r) for r in rows]

    def add_job(
        self,
        job_id: int,
        slug: str,
        url: str,
        title: str = "",
        company: str = "",
        salary: str = "",
        tg_contacts: list | None = None,
        source: str = "",
        vacancy_id: int | None = None,
    ) -> None:
        """Новая вакансия (INSERT OR IGNORE: повторное добавление — noop).

        rest-эпоха: source='hirify_rest' и vacancy_id — числовой id hirify
        (уникальный индекс не даст задвоить одну вакансию разными job_id)."""
        with _LOCK:
            self.conn.execute(
                """INSERT OR IGNORE INTO jobs
                   (job_id, slug, url, title, company, salary, tg_contacts,
                    first_seen, status, source, vacancy_id)
                   VALUES (?,?,?,?,?,?,?,?, 'new', ?, ?)""",
                (
                    job_id,
                    slug,
                    url,
                    title,
                    company,
                    salary,
                    json.dumps(tg_contacts or [], ensure_ascii=False),
                    _now(),
                    source,
                    vacancy_id,
                ),
            )
            self.conn.commit()

    def update_job_parsed(
        self,
        job_id: int,
        title: str = "",
        company: str = "",
        salary: str = "",
        tg_contacts: list | None = None,
    ) -> None:
        with _LOCK:
            self.conn.execute(
                """UPDATE jobs SET title=?, company=?, salary=?, tg_contacts=? WHERE job_id=?""",
                (
                    title,
                    company,
                    salary,
                    json.dumps(tg_contacts or [], ensure_ascii=False),
                    job_id,
                ),
            )
            self.conn.commit()

    def set_job_contacts(self, job_id: int, tg_contacts: list[dict] | None) -> None:
        """Запомнить материализованные контакты кнопкой «Показать контакты».

        Пишет ТОЛЬКО tg_contacts: title/company/salary уже лежат в строке
        (update_job_parsed с дефолтами стирал бы их пустыми строками —
        дайджесты и панели модерации теряли бы название вакансии).
        """
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET tg_contacts=? WHERE job_id=?",
                (json.dumps(tg_contacts or [], ensure_ascii=False), job_id),
            )
            self.conn.commit()

    def mark_job(self, job_id: int, status: str) -> None:
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET status=?, sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END WHERE job_id=?",
                (status, status, _now(), job_id),
            )
            self.conn.commit()

    def prune_jobs(self, days: float, vacuum: bool = True) -> int:
        """Гигиена БД: удалить вакансии со first_seen старше days дней.

        Дедуп нужен только по свежим публикациям — фид отдаёт одни лишь
        последние страницы, вакансия недельной давимости в него уже не
        вернётся, поэтому старьё (включая зависшие ретраи send_failed/new)
        можно удалять безболезненно. Иначе таблица растёт вечно (~180 строк
        в сутки) и раздувает каждый коммит БД в git.

        vacuum=True — после удаления вернуть место файлу (VACUUM): коммит
        в репозиторий остаётся лёгким. Возвращает число удалённых строк.
        days<=0 — чистка выключена (0 удалений).
        """
        if days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
            timespec="seconds"
        )
        with _LOCK:
            cur = self.conn.execute("DELETE FROM jobs WHERE first_seen < ?", (cutoff,))
            removed = max(cur.rowcount or 0, 0)
            self.conn.commit()
            if removed and vacuum:
                try:
                    # В WAL-режиме VACUUM кладёт сжатую копию в -wal: без
                    # чекпоинта основной .db файл НЕ уменьшается (проверено:
                    # 774 КБ на диске при 6 страницах контента) — а именно
                    # его бот коммитит в git. Не в транзакции: после commit().
                    self.conn.execute("VACUUM")
                    self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:  # noqa: BLE001 — место вернём в следующий раз
                    pass
        return removed

    # ---------- дедуп контента ----------

    def set_dedup_hash(self, job_id: int, dedup_hash: str) -> None:
        """Запомнить отпечаток содержимого вакансии (для межисточникового дедупа).
        Пишется перед доставкой: если копия уже ушла — эта станет skipped_duplicate."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET dedup_hash=? WHERE job_id=?", (dedup_hash, job_id)
            )
            self.conn.commit()

    def duplicate_of(self, dedup_hash: str, job_id: int) -> int | None:
        """job_id УЖЕ ДОСТАВЛЕННОЙ вакансии с тем же отпечатком (иначе None).

        Смотрим только 'sent' (дошла до людей) в окне DEDUP_WINDOW_DAYS:
        пропущенные копии не считаются, старьё — «возобновили набор»."""
        if not dedup_hash:
            return None
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=DEDUP_WINDOW_DAYS)
        ).isoformat(timespec="seconds")
        with _LOCK:
            row = self.conn.execute(
                "SELECT job_id FROM jobs WHERE dedup_hash=? AND job_id!=?"
                " AND status='sent' AND first_seen>=? ORDER BY job_id LIMIT 1",
                (dedup_hash, job_id, cutoff),
            ).fetchone()
        return row["job_id"] if row else None

    # ---------- кэш контактов (rest-эпоха) ----------

    def get_resolved(self, vacancy_id: int) -> dict | None:
        """Кэш вскрытых/разрешённых контактов вакансии (reveal — дорогая
        отдельная квота: повторный reveal одного vacancy_id — НИКОГДА)."""
        with _LOCK:
            row = self.conn.execute(
                "SELECT vacancy_id, slug, contacts, source, score, ts"
                " FROM resolved WHERE vacancy_id=?",
                (int(vacancy_id),),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["contacts"] = json.loads(d.get("contacts") or "[]")
        except (TypeError, ValueError):
            d["contacts"] = []
        return d

    def save_resolved(
        self,
        vacancy_id: int,
        slug: str,
        contacts: list,
        source: str,
        score: float = 1.0,
    ) -> None:
        """Запомнить контакты вакансии (source: 'free_vacancy' |
        'free_attempt' | 'resolve' | 'reveal' — как добыты)."""
        with _LOCK:
            self.conn.execute(
                "INSERT INTO resolved (vacancy_id, slug, contacts, source, score, ts)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(vacancy_id) DO UPDATE SET"
                " contacts=excluded.contacts, source=excluded.source,"
                " score=excluded.score, ts=excluded.ts",
                (
                    int(vacancy_id),
                    slug or "",
                    json.dumps(contacts or [], ensure_ascii=False),
                    source,
                    float(score),
                    _now(),
                ),
            )
            self.conn.commit()

    def set_job_access_type(self, job_id: int, access_type: str | None) -> None:
        """(T6) access_type ответа /contacts (free_vacancy | free_attempt):
        чьё ведро у вакансии — пишем для каждой, где спрашивали."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET access_type=? WHERE job_id=?",
                (access_type, job_id),
            )
            self.conn.commit()

    def save_contacts(self, job_id: int, contacts: list[dict], origin: str) -> None:
        """(T6) Контакты вакансии с происхождением origin
        (free_vacancy | free_attempt | resolve): по строке на контакт —
        наблюдаемость «чем достаём контакты» без раскрытия кэша."""
        rows = [
            (
                job_id,
                str(c.get("kind") or ""),
                str(c.get("value") or ""),
                str(c.get("display") or ""),
                origin,
            )
            for c in contacts or []
            if isinstance(c, dict)
        ]
        with _LOCK:
            self.conn.execute("DELETE FROM contacts WHERE job_id=?", (job_id,))
            if rows:
                self.conn.executemany(
                    "INSERT INTO contacts (job_id, kind, value, display, origin)"
                    " VALUES (?,?,?,?,?)",
                    rows,
                )
            self.conn.commit()

    def job_contacts(self, job_id: int) -> list[dict]:
        """(T6) Контакты вакансии из таблицы contacts (kind/value/display/origin)."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT kind, value, display, origin FROM contacts"
                " WHERE job_id=? ORDER BY rowid",
                (job_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def contact_attempts_used(self, day: str) -> int:
        """(T6) Сколько бесплатных попыток /contacts потратили за day (UTC)."""
        with _LOCK:
            row = self.conn.execute(
                "SELECT used FROM contact_attempts WHERE day=?", (day,)
            ).fetchone()
        return int(row["used"] or 0) if row else 0

    def bump_contact_attempt(self, day: str) -> int:
        """(T6) +1 потраченная попытка за day (UTC); возвращает счётчик дня."""
        with _LOCK:
            self.conn.execute(
                "INSERT INTO contact_attempts (day, used) VALUES (?, 1)"
                " ON CONFLICT(day) DO UPDATE SET used=used+1",
                (day,),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT used FROM contact_attempts WHERE day=?", (day,)
            ).fetchone()
        return int(row["used"] or 0) if row else 0

    # ---------- модерация публикаций ----------

    def save_moderation(
        self, job_id: int, payload: str, mod_status: str = "queue"
    ) -> None:
        """Поставить вакансию в очередь модерации: полный payload карточки
        и статус одним UPDATE (атомарно)."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET payload=?, mod_status=? WHERE job_id=?",
                (payload, mod_status, job_id),
            )
            self.conn.commit()

    def set_mod(self, job_id: int, mod_status: str) -> None:
        """Сменить решение модерации: 'posted' | 'no' (снять с очереди)."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET mod_status=? WHERE job_id=?", (mod_status, job_id)
            )
            self.conn.commit()

    def mark_posted(
        self, job_id: int, chan_msg_id: int = 0, post_link: str = ""
    ) -> None:
        """Пост в канале вышел: время + id поста + база ссылок на пост
        («где лежит»: https://t.me/<имя> — закрывать/удалять пост, собирать
        ссылки в дайджестах и витрине). Пусто post_link — канал не
        разрезолвился, рендеры подставят текущий канал (лучшая догадка)."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET mod_status='posted', posted_at=?,"
                " chan_msg_id=?, post_link=? WHERE job_id=?",
                (_now(), chan_msg_id, post_link, job_id),
            )
            self.conn.commit()

    def mark_channel_post_gone(self, job_id: int, mod_status: str) -> None:
        """Поста в канале больше нет: 'closed' (текст дополнен «🔒 закрыта») или
        'deleted' (сообщение удалено) — из дайджеста дня оба выбывают."""
        with _LOCK:
            self.conn.execute(
                "UPDATE jobs SET mod_status=?, chan_msg_id=0 WHERE job_id=?",
                (mod_status, job_id),
            )
            self.conn.commit()

    def pending_moderation(self, limit: int = 10) -> list[dict]:
        """Очередь модерации (старые сверху — FIFO, как пришли)."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT job_id, title, company, salary, first_seen, mod_status"
                " FROM jobs WHERE mod_status='queue'"
                " ORDER BY first_seen ASC, job_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def pending_older_count(self, cutoff_iso: str) -> int:
        """Сколько вакансий в очереди СТАРШЕ cutoff (first_seen < cutoff).

        Предпросмотр для /pendingtrim: владелец видит, сколько хвоста
        спишется, ДО подтверждения.
        """
        with _LOCK:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM jobs"
                " WHERE mod_status='queue' AND first_seen < ?",
                (cutoff_iso,),
            ).fetchone()
        return int(row["n"] or 0)

    def trim_pending(self, cutoff_iso: str) -> int:
        """Списать хвост очереди: mod_status='no' для queue-вакансий старше
        cutoff. Возвращает сколько списано. Повторный вызов — noop (уже
        решённые не трогает). Решение записывается как «отклонено», поэтому
        попадает и в moderation_stats, и в гигиену БД (prune)."""
        with _LOCK:
            cur = self.conn.execute(
                "UPDATE jobs SET mod_status='no'"
                " WHERE mod_status='queue' AND first_seen < ?",
                (cutoff_iso,),
            )
            self.conn.commit()
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def moderation_stats(self) -> dict:
        """Счётчики решений модерации — для шапки /pending и недельного отчёта."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT mod_status, COUNT(*) AS n FROM jobs"
                " WHERE mod_status != '' GROUP BY mod_status"
            ).fetchall()
        d = {r["mod_status"]: r["n"] for r in rows}
        return {
            "queue": d.get("queue", 0),
            "posted": d.get("posted", 0),
            "closed": d.get("closed", 0),
            "deleted": d.get("deleted", 0),
            "rejected": d.get("no", 0),
        }

    def recent_channel_posts(self, days: int = 7) -> list[dict]:
        """Публикации канала за последние N дней — витрина мини-аппа
        (app/gwvaki_site): свежие сверху, вместе с payload и chan_msg_id
        (ссылка на пост t.me/<канал>/<id>). Удалённые посты НЕ входят
        ('deleted'), закрытые — входят (в витрине помечаются).
        posted_at — T-формат ISO, datetime('now') — с пробелом: строгое
        сравнение строк врало (день 'T16:41' > ' 22:39'), поэтому сравниваем
        нормализованно: datetime(posted_at) >= datetime('now', ?)."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT job_id, title, company, salary, mod_status, posted_at,"
                " chan_msg_id, post_link, source, payload FROM jobs"
                " WHERE mod_status IN ('posted','closed')"
                " AND posted_at != ''"
                " AND datetime(posted_at) >= datetime('now', ?)"
                " ORDER BY posted_at DESC",
                (f"-{days} day",),
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        with _LOCK:
            rows = self.conn.execute(
                """SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"""
            ).fetchall()
        by_status = {r["status"]: r["n"] for r in rows}
        sent_today = 0
        with _LOCK:
            row = self.conn.execute(
                """SELECT COUNT(*) AS n FROM jobs
                   WHERE datetime(sent_at, '+3 hours')
                       >= date('now', '+3 hours', 'start of day')"""
            ).fetchone()
            sent_today = row["n"]
        return {
            "total": sum(by_status.values()),
            "sent": by_status.get("sent", 0),
            "skipped_no_contact": by_status.get("skipped_no_contact", 0),
            "skipped_not_remote": by_status.get("skipped_not_remote", 0),
            "skipped_not_crypto": by_status.get("skipped_not_crypto", 0),
            "failed": by_status.get("failed", 0),
            "new": by_status.get("new", 0),
            "fetch_failed": by_status.get("fetch_failed", 0),
            "send_failed": by_status.get("send_failed", 0),
            "sent_today": sent_today,
            # «Не-рассылательные» группы для /stats: без контакта — отдельно,
            # всё отсеянное фильтрами (раздел/индустрия/скам/недоступные контакты) — в filtered.
            # РАНЬШЕ skipped сюда не попадал вовсе, а filtered не знал про
            # индустриальный фильтр — /stats занижал реальные цифры.
            "skipped": by_status.get("skipped_no_contact", 0),
            "filtered": (
                by_status.get("skipped_not_remote", 0)
                + by_status.get("skipped_not_crypto", 0)
                + by_status.get("skipped_off_industry", 0)
                + by_status.get("skipped_scam", 0)
                + by_status.get("skipped_restricted", 0)
                + by_status.get(
                    "skipped_not_vacancy", 0
                )  # посты ТГ-каналов не про вакансии
            ),
            # «Слишком старые»: опубликованы раньше границы свежести — не присылались
            "stale": by_status.get("skipped_stale", 0),
            # Дубли контента: та же вакансия уже доставлялась из другого источника
            # (межисточниковый дедуп — в комментариях к parsing.dedup_hash)
            "duplicates": by_status.get("skipped_duplicate", 0),
        }

    # ---------- аналитика канала (дайджест дня / недельный отчёт) ----------

    def posted_since(self, since_iso: str, limit: int = 10) -> list[dict]:
        """Активные посты канала за окно (старые→новые, как читается канал):
        только 'posted' с живым chan_msg_id — закрытые и удалённые выбывают."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT job_id, title, company, salary, chan_msg_id, posted_at"
                " FROM jobs WHERE mod_status='posted' AND chan_msg_id>0"
                " AND posted_at>=? ORDER BY posted_at ASC, job_id ASC LIMIT ?",
                (since_iso, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def posted_between(self, since_iso: str, until_iso: str) -> list[dict]:
        """Все активные посты канала в календарном окне [since, until).

        БЕЗ лимита на выборку (правка 02.12): дайджесту нужен полный день —
        раньше молчаливая обрезка SQL LIMIT-ом выкидывала самые свежие посты
        дня (при 12 постах за день дайджест терял 2 последних). Обрезка
        только на показ, с честным хвостом «…и ещё N» (reports.py).
        """
        with _LOCK:
            rows = self.conn.execute(
                "SELECT job_id, title, company, salary, chan_msg_id, posted_at"
                " FROM jobs WHERE mod_status='posted' AND chan_msg_id>0"
                " AND posted_at>=? AND posted_at<?"
                " ORDER BY posted_at ASC, job_id ASC",
                (since_iso, until_iso),
            ).fetchall()
        return [dict(r) for r in rows]

    def posted_count_since(self, since_iso: str) -> int:
        """Сколько постов вышло за окно (posted + closed: удалённые не считаем)."""
        with _LOCK:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE posted_at>=?"
                " AND mod_status IN ('posted','closed')",
                (since_iso,),
            ).fetchone()
        return int(row["n"] or 0)

    # ---------- подписчики ----------

    def add_subscriber(self, chat_id: int, username: str | None) -> None:
        with _LOCK:
            self.conn.execute(
                """INSERT OR IGNORE INTO subscribers (chat_id, username, created_at)
                   VALUES (?,?,?)""",
                (chat_id, username, _now()),
            )
            self.conn.commit()

    def remove_subscriber(self, chat_id: int) -> None:
        with _LOCK:
            self.conn.execute("DELETE FROM subscribers WHERE chat_id=?", (chat_id,))
            self.conn.commit()

    def subscriber_ids(self) -> list[int]:
        with _LOCK:
            rows = self.conn.execute("SELECT chat_id FROM subscribers").fetchall()
        return [r["chat_id"] for r in rows]

    # ---------- настройки подписчика ----------

    @staticmethod
    def _parse_feeds(raw: str | None) -> set[str] | None:
        """'' → None («по умолчанию»), иначе множество ключей разделов."""
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, list):
            return None
        return {str(x) for x in data if x}

    @staticmethod
    def _parse_display(raw: str | None) -> str:
        """'' / мусор → 'auto'; иначе допустимый вид карточек."""
        raw = (raw or "").strip().lower()
        return raw if raw in DISPLAY_MODES else DEFAULT_DISPLAY

    def subscriber(self, chat_id: int) -> dict | None:
        """Один подписчик: {chat_id, username, feeds: set|None, silent: bool, display: str}."""
        with _LOCK:
            row = self.conn.execute(
                "SELECT chat_id, username, feeds, silent, display FROM subscribers WHERE chat_id=?",
                (chat_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "chat_id": row["chat_id"],
            "username": row["username"],
            "feeds": self._parse_feeds(row["feeds"]),
            "silent": bool(row["silent"]),
            "display": self._parse_display(row["display"]),
        }

    def subscriber_settings(self) -> list[dict]:
        """Все подписчики с настройками:
        [{chat_id, feeds: set|None, silent: bool, display: str}]."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT chat_id, feeds, silent, display FROM subscribers"
            ).fetchall()
        return [
            {
                "chat_id": r["chat_id"],
                "feeds": self._parse_feeds(r["feeds"]),
                "silent": bool(r["silent"]),
                "display": self._parse_display(r["display"]),
            }
            for r in rows
        ]

    def update_subscriber_settings(
        self,
        chat_id: int,
        feeds: list[str] | None,
        silent: bool,
        display: str = DEFAULT_DISPLAY,
    ) -> None:
        """Сохранить настройки подписчика.

        feeds=None — сброс на «по умолчанию» (все разделы из HIRIFY_FEEDS);
        feeds=[] — ничего не присылать; иначе — выбранные ключи разделов.
        display — вид карточек: auto/bubble/rich/classic.
        Подписчика создаём при необходимости (чтобы настройки можно было
        менять и до /start).
        """
        display = self._parse_display(display)
        with _LOCK:
            self.conn.execute(
                "INSERT OR IGNORE INTO subscribers (chat_id, username, created_at) VALUES (?,NULL,?)",
                (chat_id, _now()),
            )
            raw = "" if feeds is None else json.dumps(sorted(feeds), ensure_ascii=False)
            self.conn.execute(
                "UPDATE subscribers SET feeds=?, silent=?, display=? WHERE chat_id=?",
                (raw, int(bool(silent)), display, chat_id),
            )
            self.conn.commit()

    # ---------- подписки уведомлений мини-аппа (cat_subs, 24.12) ----------

    def cat_sub(self, chat_id: int) -> dict | None:
        """Подписка мини-аппа: {chat_id, cats: list|None (None=не настраивал,
        [] нет — «все» хранится пустой строкой JSON '[]'… см. save), kw, muted}.

        Семантика cats: None — настроек нет (уведомлений не было); [] —
        «все категории» (осознанный выбор всего); иначе — список выбранных.
        """
        with _LOCK:
            row = self.conn.execute(
                "SELECT chat_id, cats, kw, muted FROM cat_subs WHERE chat_id=?",
                (chat_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "chat_id": row["chat_id"],
            "cats": self._parse_cats(row["cats"]),
            "kw": self._parse_kw(row["kw"]),
            "muted": bool(row["muted"]),
        }

    @staticmethod
    def _parse_cats(raw) -> list | None:
        """cats-колонка → None (не настраивал) | список (пустой = все)."""
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, list):
            return None
        return [str(x) for x in data if x]

    @staticmethod
    def _parse_kw(raw) -> list[str]:
        """kw-колонка → список ключевых слов (пустой = нет ограничений)."""
        s = (raw or "").strip()
        if not s:
            return []
        return [w for w in re.split(r"[,\s]+", s) if w]

    def cat_subs_all(self) -> list[dict]:
        """Все подписки мини-аппа (для рассылки уведомлений)."""
        with _LOCK:
            rows = self.conn.execute(
                "SELECT chat_id, cats, kw, muted FROM cat_subs"
            ).fetchall()
        return [
            {
                "chat_id": r["chat_id"],
                "cats": self._parse_cats(r["cats"]),
                "kw": self._parse_kw(r["kw"]),
                "muted": bool(r["muted"]),
            }
            for r in rows
        ]

    def save_cat_sub(
        self,
        chat_id: int,
        cats: list | None,
        kw: str = "",
        muted: bool = False,
    ) -> None:
        """Записать/обновить подписку мини-аппа.

        cats=None — сброс («не настраивал»: уведомлений нет); [] — «все
        категории»; иначе выбранные. Строкой сохраняем '[]' для «все»
        (пустая строка занята совместимостью: пусто = NULL-семантика при
        чтении легаси-строк из ранних попыток).
        """
        raw = (
            None if cats is None else json.dumps(sorted(set(cats)), ensure_ascii=False)
        )
        with _LOCK:
            self.conn.execute(
                """INSERT INTO cat_subs (chat_id, cats, kw, muted, created_at, updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                     cats=excluded.cats, kw=excluded.kw, muted=excluded.muted,
                     updated_at=excluded.updated_at""",
                (chat_id, raw, (kw or "").strip(), int(bool(muted)), _now(), _now()),
            )
            self.conn.commit()

    def remove_cat_sub(self, chat_id: int) -> None:
        """Убрать подписку мини-аппа (/stop в @Gwvaki_bot)."""
        with _LOCK:
            self.conn.execute("DELETE FROM cat_subs WHERE chat_id=?", (chat_id,))
            self.conn.commit()

    # ---------- голосование вакансий в мини-аппе (job_votes, 26.12) ----------

    def save_vote(self, job_id: int, chat_id: int, voice: str) -> None:
        """Записать голос пользователя по вакансии: 'up' | 'down' | '' (снять).

        Один человек — один голос на вакансию: PRIMARY KEY(job_id, chat_id),
        UPSERT перезаписывает прошлый выбор (смена 👍→👎 — тот же эффект).
        '' — обнуление голоса (строка остаётся, счётчики её не считают;
        так повторное голосование после снятия не создаёт дублей).
        """
        if voice not in ("up", "down", ""):
            raise ValueError(f"неизвестный голос: {voice!r}")
        with _LOCK:
            self.conn.execute(
                """INSERT INTO job_votes (job_id, chat_id, voice, voted_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(job_id, chat_id) DO UPDATE SET
                     voice=excluded.voice, voted_at=excluded.voted_at""",
                (job_id, chat_id, voice, _now()),
            )
            self.conn.commit()

    def get_vote(self, job_id: int, chat_id: int) -> str:
        """Текущий голос пользователя по вакансии: 'up' | 'down' | ''."""
        with _LOCK:
            row = self.conn.execute(
                "SELECT voice FROM job_votes WHERE job_id=? AND chat_id=?",
                (job_id, chat_id),
            ).fetchone()
        return (row["voice"] if row else "") or ""

    def vote_counts(self, job_ids: list[int] | None = None) -> dict[int, dict]:
        """Счётчики голосов: {job_id: {'up': n, 'down': m}}.

        Без аргумента — все вакансии с голосами; список job_ids — только
        экспортируемые в витрину (окно 7 дней). Персональные chat_id
        наружу не отдаём — только суммы.
        """
        q = (
            "SELECT job_id, "
            "SUM(CASE WHEN voice='up' THEN 1 ELSE 0 END) AS up, "
            "SUM(CASE WHEN voice='down' THEN 1 ELSE 0 END) AS down "
            "FROM job_votes WHERE voice IN ('up','down')"
        )
        params: list = []
        if job_ids is not None:
            if not job_ids:  # пустое окно — считать нечего
                return {}
            marks = ",".join("?" * len(job_ids))
            q += f" AND job_id IN ({marks})"
            params.extend(job_ids)
        q += " GROUP BY job_id"
        with _LOCK:
            rows = self.conn.execute(q, params).fetchall()
        return {
            r["job_id"]: {"up": int(r["up"] or 0), "down": int(r["down"] or 0)}
            for r in rows
        }

    # ---------- настройки ----------

    def get_setting(self, key: str, default: str = "") -> str:
        with _LOCK:
            row = self.conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with _LOCK:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self.conn.commit()

    def close(self) -> None:
        with _LOCK:
            try:
                # вливаем WAL в основной файл: после close состояние должно
                # целиком лежать в .db (важно для коммита БД в git воркфлоуом)
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self.conn.close()
