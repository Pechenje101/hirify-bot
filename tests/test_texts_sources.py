"""Динамические строки источников: /start, /help и предложка показывают
фактический список каналов из env рана (TG_CHANNELS), а не захардкоженный.

Покрывает решение владельца 15.12: @recrutico_hiring добавлен в источники и
должен быть виден везде, где бот перечисляет «откуда парсим» — без ручной
правки текстов при следующем добавлении канала.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import texts  # noqa: E402
from app.config import Config  # noqa: E402

LIVE = ("cpa_people,opento_igaming,IT_iGaming,betting_job,igaming_work,"
        "igcwork,cryptoheadhunter,fintech_vacancy,HRCPAgram,holder_job_devs,"
        "iGamingoffice,gambling_vacancy,roi_hunters,fintech_work,"
        "workingincrypto,recrutico_hiring")


def test_channels_line_live_list():
    """Боевой список: 16 каналов, recrutico_hiring — последним (свежий)."""
    line = texts.channels_line(Config(tg_channels=LIVE))
    assert line.startswith("16 ТГ-каналов (")
    assert "от @cpa_people до @recrutico_hiring" in line


def test_channels_line_plurals_and_empty():
    assert texts.channels_line(Config(tg_channels="cpa_people")) == \
        "1 ТГ-канал (@cpa_people)"
    assert "2 ТГ-канала (" in texts.channels_line(
        Config(tg_channels="cpa_people,recrutico_hiring"))
    assert texts.channels_line(Config(tg_channels="")) == \
        "сейчас — только hirify.me"
    assert texts.channels_line(None) == "сейчас — только hirify.me"  # cfg нет


def test_channels_note_for_welcome():
    note = texts.channels_note(Config(tg_channels=LIVE))
    assert "16 ТГ-каналов" in note and "/help" in note
    assert "пока не подключены" in texts.channels_note(Config(tg_channels=""))


def test_channels_list_for_help():
    """Полный список /help: все каналы поимённо + чаты отдельной строкой."""
    lst = texts.channels_list(Config(tg_channels=LIVE,
                                     group_sources="@cyprusithr"))
    assert lst.startswith("ТГ-каналы (16):")
    assert "@recrutico_hiring" in lst and "@workingincrypto" in lst
    assert "чаты: @cyprusithr" in lst
    assert texts.channels_list(Config(tg_channels="")) == "пока не подключены"


def test_welcome_and_propose_placeholders():
    """Плейсхолдеры {channels_note}/{channels_line} реально заполняются —
    тексты без .format() не уедут в прод с сырыми скобками."""
    w = texts.WELCOME.format(rhythm="1", contacts_note="c",
                             channels_note=texts.channels_note(
                                 Config(tg_channels=LIVE)))
    assert "{channels_note}" not in w and "@recrutico_hiring" in w
    p = texts.PROPOSE_START.format(
        channels_line=texts.channels_line(Config(tg_channels=LIVE)))
    assert "{channels_line}" not in p and "@recrutico_hiring" in p
