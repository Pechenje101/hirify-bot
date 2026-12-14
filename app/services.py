"""Контейнер общих сервисов, доступный в хендлерах через workflow_data."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .db import Database
from .hirify import HirifyClient
from .hirify_rest import HirifyRestClient
from .monitor import Monitor
from .sender import VacancySender


@dataclass
class Services:
    cfg: Config
    db: Database
    client: HirifyClient            # легаси cookie-клиент (аварийный путь)
    sender: VacancySender
    monitor: Monitor
    rest: HirifyRestClient | None = None  # официальный REST/Agent API (rest-эпоха)
    # витрина предложки (PROPOSE_BOT_TOKEN): панели модерации и карточки
    # предложений уходят владельцу ЭТИМ ботом, кнопки жмутся в его чате;
    # None (предложка не выделена) — всё идёт основным ботом, как раньше.
    # Заполняется в start_propose_bot после валидации токена.
    moderation_sender: VacancySender | None = None
