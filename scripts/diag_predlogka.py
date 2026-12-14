"""Диагностика предложки: почему вакансии не доходят до модерации и канала.

Запуск из корня репозитория (там, где .env и data/):
    python scripts/diag_predlogka.py                 # хост/VPS
    docker compose exec hirify-bot python scripts/diag_predlogka.py

Проверяет всю цепочку «предложка → очередь → панель владельца → канал»:
  1) конфиг (.env): ADMIN_CHAT_ID, канал публикаций, GROUP_SOURCES, фильтры;
  2) БД: очередь модерации, журнал предложки, свежие вакансии, публикации;
  3) Telegram Bot API: getMe, getWebhookInfo (вебхук = polling молчит),
     бот-админ канала с правом постинга;
  4) чат-источник (GROUP_SOURCES): жив ли анонимный embed-путь прямо сейчас.

Только читает — ничего не меняет и не публикует. Токен не печатается.
Выход-код: 0 — критичных проблем нет; 1 — есть (см. ВЕРДИКТ).
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app.config import load_config  # noqa: E402
from app.db import Database  # noqa: E402
from app.moderation import moderation_target  # noqa: E402
from app.tg_groups import parse_embed_html  # noqa: E402

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
# пробы верха чата: шаг 1000 id накрывает кластеры живого чата; при живом
# декабрьском верхе cyprusithr ~1.2e5 (см. app/tg_groups.py) — с небольшим
# запасом вверх и вниз. Нашедшиеся id покажут даты — видно, «дышит» ли чат.
EMBED_PROBES = list(range(127000, 117999, -1000))


def head(title: str) -> None:
    print(f"\n—— {title} " + "—" * max(0, 58 - len(title)))


def mask_token(token: str) -> str:
    left = token.split(":", 1)[0]
    return f"{left}:…{token[-4:]}" if ":" in token else "…"


def tg(token: str, method: str, params: dict | None = None) -> dict:
    """Прямой вызов Bot API (без aiogram — не мешает поллингу живого бота)."""
    try:
        r = httpx.get(f"https://api.telegram.org/bot{token}/{method}",
                      params=params or {}, timeout=15,
                      headers={"User-Agent": UA})
        return r.json()
    except Exception as e:  # noqa: BLE001 — сеть/таймаут: вернём ошибку
        return {"ok": False, "description": f"сеть недоступна: {e}"}


async def probe_group_embed(name: str) -> list[dict]:
    """Анонимные пробы t.me/<чат>/<id>?embed=1 — тот же путь, что у бота."""
    found: list[dict] = []
    async with httpx.AsyncClient(headers={"User-Agent": UA},
                                 timeout=15, follow_redirects=True) as cx:
        for mid in EMBED_PROBES:
            try:
                r = await cx.get(f"https://t.me/{name}/{mid}?embed=1&mode=tme")
                m = parse_embed_html(r.text, name)
            except Exception:  # noqa: BLE001 — проба не удалась: идём дальше
                m = None
            if m:
                found.append(m)
            await asyncio.sleep(0.35)
    return found


def main() -> int:
    cfg = load_config()
    problems: list[str] = []
    ok: list[str] = []

    head("1. КОНФИГ (.env)")
    token = (cfg.bot_token or "").strip()
    print(f"BOT_TOKEN: {'задан (' + mask_token(token) + ')' if token else 'ПУСТО'}")
    print(f"ADMIN_CHAT_ID (владелец, куда идут панели): {cfg.admin_chat_id or '0 — НЕ ЗАДАН'}")
    print(f"POST_CHANNEL_ID (канал публикаций из env): {cfg.post_channel_id or '0 — не задан'}")
    print(f"GROUP_SOURCES (чаты-источники): {cfg.group_sources or 'ПУСТО'}")
    print(f"TG_CHANNELS (каналы-источники): "
          f"{len(cfg.tg_channels.split(',')) if cfg.tg_channels else 0} шт.")
    print(f"HIRIFY_FEEDS: {cfg.hirify_feeds}")
    print(f"Фильтры: industry_strict={cfg.industry_strict}, "
          f"remote_strict={cfg.remote_strict}, crypto_strict={cfg.crypto_strict}")
    print(f"RUN_MAX_MINUTES: {cfg.run_max_minutes or '0 — без лимита (сервер)'}")
    if not token:
        problems.append("BOT_TOKEN пуст — бот вообще не может запуститься. "
                        "Впишите токен от @BotFather в .env.")
    if not cfg.admin_chat_id:
        problems.append(
            "ADMIN_CHAT_ID=0 — модерация ВЫКЛЮЧЕНА навсегда: панели не уходят, "
            "предложка падает молча (чужие вакансии до вас НЕ ДОХОДЯТ). "
            "Узнайте свой id (напишите @userinfobot) и впишите "
            "ADMIN_CHAT_ID=<ваш_id> в .env, затем перезапустите бота.")
    else:
        ok.append("ADMIN_CHAT_ID задан")
    if not cfg.group_sources:
        problems.append(
            "GROUP_SOURCES пуст — чат cyprusithr (предложка вакансий) "
            "не читается ВООБЩЕ. Впишите GROUP_SOURCES=cyprusithr в .env "
            "и перезапустите бота.")

    head("2. БАЗА ДАННЫХ")
    db_path = Path(cfg.db_path)
    db_existed = db_path.exists()
    db = Database(db_path)
    if not db_existed:
        problems.append(f"БД {db_path} не существовала — создана пустая. Бот "
                        "в ЭТОМ окружении ни разу не запускался (или запускался "
                        "в другом месте: проверьте, где живёт боевой .env/data).")
    else:
        ok.append("БД существует")
    target = moderation_target(cfg, db)
    print(f"Канал публикаций (итог: БД /setchannel перекрывает env): {target or 'НЕ ЗАДАН'}")
    if target:
        ok.append("канал публикаций задан")
    else:
        problems.append(
            "Канал публикаций НЕ задан — moderation_active=False: панели "
            "«Опубликовать/Отклонить» не уходят даже владельцу, предложка "
            "работать не будет. Лечится командой владельца в личке бота: "
            "/setchannel @имя_канала (бот уже должен быть админом канала) "
            "или POST_CHANNEL_ID=-100… в .env.")
    st = db.moderation_stats()
    print(f"Модерация: в очереди={st['queue']}, опубликовано={st['posted']}, "
          f"отклонено={st['rejected']}, закрыто={st['closed']}, удалено={st['deleted']}")
    if st["queue"] > 0:
        ok.append(f"в очереди {st['queue']} — решайте их через /pending "
                  "(панели могли потеряться при выключенном боте)")
    raw = db.get_setting("propose_log", "")
    try:
        propose_map = json.loads(raw) if raw else {}
    except ValueError:
        propose_map = {}
    day_ago = time.time() - 24 * 3600
    recent_props = sum(
        len([t for t in ts if isinstance(t, (int, float)) and t > day_ago])
        for ts in propose_map.values() if isinstance(ts, list))
    print(f"Предложка: авторов всего={len(propose_map)}, "
          f"предложений за 24 ч={recent_props}")
    manual = db.conn.execute(
        "SELECT COUNT(*) AS n FROM jobs WHERE job_id >= 700000000").fetchone()["n"]
    manual_last = db.conn.execute(
        "SELECT first_seen, mod_status, substr(title,1,40) AS t FROM jobs"
        " WHERE job_id >= 700000000 ORDER BY first_seen DESC LIMIT 3"
    ).fetchall()
    print(f"Ручные вакансии в личку (PM-предложка) за всё время: {manual}")
    for r in manual_last:
        print(f"   {r['first_seen'][:16]} -- mod:{r['mod_status'] or '-'} -- {r['t']}")
    if manual:
        ok.append(f"PM-предложка РАБОТАЛА: {manual} ручных вакансий, "
                  f"последняя {manual_last[0]['first_seen'][:16] if manual_last else '?'}")
    else:
        problems.append(
            "PM-предложка: ни одной ручной вакансии за всю историю. Если вы "
            "шлёте тексты боту — они не доходят: либо вы пишете НЕ ТУ боту "
            "(сверьте @username из раздела 3 с тем, кому пишете в Telegram), "
            "либо текст не похож на вакансию (тогда бот всё равно ответил бы "
            "подсказкой — а у вас тишина?).")
    subs = db.subscriber_settings()
    masked = [str(s["chat_id"])[:3] + "***" + str(s["chat_id"])[-2:]
              for s in subs]
    print(f"Подписчики рассылки: {len(subs)} {masked}")
    recent = db.recent_jobs(6, exclude=())
    print("Последние вакансии в БД (новые сверху):")
    grp_seen = 0
    now = datetime.now(timezone.utc)
    newest_seen = None
    for j in recent:
        mod = (db.get_job(j["job_id"]) or {}).get("mod_status") or "-"
        if str(j.get("slug") or "").startswith("grp_"):
            grp_seen += 1
        fs = str(j.get("first_seen") or "")
        print(f"  #{j['job_id']} {fs[:16]} [{j['status']}|mod:{mod}] "
              f"{str(j.get('title') or '')[:44]}")
        if fs:
            newest_seen = fs
    week_ago = (now - timedelta(days=7)).isoformat(timespec="seconds")
    posted_week = db.posted_since(week_ago, limit=5)
    print(f"Публикаций в канал за 7 дней: {db.posted_count_since(week_ago)}")
    for j in posted_week[:3]:
        print(f"  posted #{j['job_id']} {j.get('posted_at', '')[:16]} "
              f"{str(j.get('title') or '')[:44]}")
    if not recent:
        problems.append("В БД нет ни одной вакансии — бот не собирал данные "
                        "вообще (не запущен или БД не та).")
    elif newest_seen:
        try:
            age = now - datetime.fromisoformat(newest_seen)
            if age > timedelta(hours=6):
                problems.append(
                    f"Новая вакансия последний раз появлялась "
                    f"{int(age.total_seconds() // 3600)} ч назад — бот скорее "
                    "всего НЕ ЗАПУЩЕН (или всё отсеивают фильтры). Проверьте "
                    "процесс: docker compose ps / journalctl; учтите "
                    "INDUSTRY_STRICT=1 — только iGaming/крипта/дейтинг/"
                    "high-risk, а из чата — только русский + только удалёнка.")
        except ValueError:
            pass
    if grp_seen:
        ok.append(f"в БД есть вакансии из чата-источника ({grp_seen} из "
                  f"последних {len(recent)}) — конвейер чата работал")

    head("3. TELEGRAM BOT API")
    me = tg(token, "getMe") if token else {}
    if not token:
        print("пропущено: токена нет")
    elif not me.get("ok"):
        print(f"getMe: НЕ ПРОЙДЕН — {me.get('description')}")
        problems.append("Токен не принимается Telegram (getMe) — бот не "
                        "запускается с этим BOT_TOKEN.")
        return _verdict(problems, ok, None)
    else:
        bot_id = me["result"]["id"]
        bot_username = me["result"].get("username") or "?"
        print(f"getMe: ок — @{bot_username} (id {bot_id})")
        print(">>> СВЕРЬТЕ этот @username с ботом, которому вы пишете в "
              "Telegram! Если имена разные — вы пишете НЕ ТУ боту: весь "
              "работающий конвейер живёт у бота из .env.")
        wh = tg(token, "getWebhookInfo")["result"]
        print(f"Webhook: url={wh.get('url') or 'нет'} · "
              f"pending_updates={wh.get('pending_update_count', 0)}")
        lem = (wh.get("last_error_message") or "").strip()
        if wh.get("url"):
            problems.append(
                "УСТАНОВЛЕН ВЕБХУК — режим polling (dp.start_polling) при этом "
                "получает 409 и НИЧЕГО не принимает: бот молчит на любые "
                "сообщения, предложка не работает. Лечится одноразовым "
                "deleteWebhook (см. команду ниже) — потом перезапустить бота.")
        elif "conflict" in lem.lower():
            problems.append(
                "Telegram вернул 409 Conflict: апдейты забирает ДРУГОЙ процесс "
                "с тем же токеном (второй копия бота). Один экземпляр должен "
                "умереть: docker ps / ps aux | grep main.py, оставьте один.")
        elif lem:
            print(f"Последняя ошибка доставки: {lem}")
        # 3б) propose-бот (витрина предложки, PROPOSE_BOT_TOKEN)
        ptok = (getattr(cfg, "propose_bot_token", "") or "").strip()
        if not ptok:
            print("Предложка-бот (PROPOSE_BOT_TOKEN): НЕ ЗАДАН — предложку "
                  "принимает сам основной бот в личке")
        elif ptok == token:
            problems.append(
                "PROPOSE_BOT_TOKEN совпадает с BOT_TOKEN: два поллинга одного "
                "токена = 409 Conflict. Впишите в секрет токен ДРУГОГО бота "
                "(витрина, например «Предложка…»).")
        else:
            pme = tg(ptok, "getMe")
            if pme.get("ok"):
                print(f"Предложка-бот: ок — @{pme['result'].get('username')} "
                      f"(id {pme['result']['id']}) — вакансии на модерацию "
                      "шлют ЕМУ; карточки и панели уходят владельцу из "
                      f"основного бота @{bot_username}")
                ok.append("предложка-бот @"
                          f"{pme['result'].get('username')} жив")
            else:
                problems.append(
                    f"PROPOSE_BOT_TOKEN невалиден ({pme.get('description')}): "
                    "предложка-бот не запустится. Возьмите свежий токен в "
                    "@BotFather (/mybots → API Token) и обновите секрет.")
        admin_id = cfg.admin_chat_id
        if admin_id:
            chat = tg(token, "getChat", {"chat_id": admin_id})
            if chat.get("ok"):
                print(f"Чат владельца {admin_id}: ок "
                      f"({chat['result'].get('type')})")
            else:
                problems.append(
                    f"ADMIN_CHAT_ID={admin_id} не существует/неверен "
                    f"({chat.get('description')}): панели модерации и "
                    "предложка шлются «в никуда». Узнайте свой id "
                    "(@userinfobot) и исправьте в .env.")
        if target:
            ch = tg(token, "getChat", {"chat_id": target})
            if not ch.get("ok"):
                problems.append(
                    f"Канал публикаций {target} не читается ботом "
                    f"({ch.get('description')}) — бот не админ канала, "
                    "«✅ Опубликовать» падает.")
            else:
                r = ch["result"]
                print(f"Канал публикаций: {(r.get('title') or '')} "
                      f"({r.get('username') or r.get('id')})")
                memb = tg(token, "getChatMember",
                          {"chat_id": target, "user_id": bot_id})
                status = (memb.get("result") or {}).get("status", "?")
                can_post = (memb.get("result") or {}).get("can_post_messages")
                print(f"Бот в канале: {status}, право постинга: {can_post}")
                if status != "administrator" or can_post is False:
                    problems.append(
                        f"Бот НЕ админ канала публикаций (статус: {status}) — "
                        "публикация не сработает. Добавьте бота админом с "
                        "правом «Публикация сообщений».")

    head("4. ЧАТ-ИСТОЧНИК (анонимный embed-путь)")
    names = [x.strip().lstrip("@") for x in cfg.group_sources.split(",")
             if x.strip()]
    if not names:
        print("GROUP_SOURCES пуст — нечего проверять")
    else:
        for name in names:
            t0 = time.time()
            try:
                found = asyncio.run(probe_group_embed(name))
            except Exception as e:  # noqa: BLE001
                found = []
                print(f"@{name}: проба сломалась: {e}")
            dt = time.time() - t0
            print(f"@{name}: проб {len(EMBED_PROBES)}, найдено постов: "
                  f"{len(found)} ({dt:.1f} c)")
            for m in found[:3]:
                print(f"  id {m['id']} · {(m.get('created_at') or '?')[:16]} · "
                      f"{m['text'][:60]!r}")
            if found:
                ok.append(f"@{name}: анонимное чтение чата ЖИВО (embed-путь "
                          "работает, бот в чате не нужен)")
            else:
                problems.append(
                    f"@{name}: из {len(EMBED_PROBES)} проб ни один пост не "
                    "нашёлся. Или чат стал ПРИВАТНЫМ (у супергрупп с закрытой "
                    "ссылкой embed не работает — тогда бот-участник обязателен, "
                    "см. ниже), или t.me закрыт из этой сети. Заметьте: "
                    "бот в чате НЕ НУЖЕН для этого пути — проблема "
                    "CHAT_ADMIN_REQUIRED при добавлении не влияет.")

    return _verdict(problems, ok, db)


def _verdict(problems: list[str], ok: list[str], db: Database | None = None) -> int:
    head("ВЕРДИКТ")
    for line in ok:
        print(f"  ✓ {line}")
    if problems:
        print()
        for i, p in enumerate(problems, 1):
            print(f"  ✗ {i}) {p}")
        print("\nЕсли рядом с ботом стоит вебхук, снять его разово:")
        print("  curl \"https://api.telegram.org/bot<ТОКЕН>/deleteWebhook\"")
    else:
        print("  критичных проблем не найдено — проверьте живой тест ниже")
    print("\n—— ЖИВОЙ ТЕСТ ПРЕДЛОЖКИ (в Telegram) ——")
    print(" 1. /status владельцем в личке — бот отвечает? (нет = не запущен)")
    print(" 2. /setchannel без аргументов — показывает канал публикаций?")
    print(" 3. Прислать ТЕКСТ вакансии в личку (владельцем): ждём сводку +")
    print("    3 карточки + панель «✅ Опубликовать / ❌ Отклонить».")
    print(" 4. Прислать вакансию с ДРУГОГО аккаунта: вам приходит карточка +")
    print("    панель «🙋 Предложил: …», автору — «Спасибо! ... на модерацию».")
    print(" 5. Нажать «✅ Опубликовать» — пост должен появиться в канале.")
    if db is not None:
        db.close()
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
