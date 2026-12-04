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
