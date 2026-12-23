"""Browser-only Telegram Group Manager."""

from __future__ import annotations

import asyncio
import contextvars
import csv
import hashlib
import hmac
import json
import html as html_lib
import webbrowser
import logging
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from collections.abc import MutableMapping

from aiohttp import web
from dotenv import load_dotenv
from telethon import TelegramClient, errors as tg_errors, functions as tg_functions
from telethon import types as tg_types, utils as tg_utils

try:
    import pymorphy3
except ImportError:  # Поиск продолжит работать без морфологической библиотеки.
    pymorphy3 = None


# ============================================================
# НАСТРОЙКИ
# Все личные данные находятся в отдельном файле SETTINGS.env.
# В этот файл ничего вставлять не нужно.
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / "SETTINGS.env")

PROGRAM_VERSION = "1.2"


def required_setting(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value or value.startswith("ВСТАВЬ_"):
        raise RuntimeError(
            f"Не заполнено поле {name} в файле SETTINGS.env"
        )
    return value


API_ID = int(required_setting("API_ID"))
API_HASH = required_setting("API_HASH")

# PHONE больше не нужен для запуска программы.
# Новые Telegram-аккаунты авторизуются только через Web Panel.
# Значение оставлено как необязательное только для совместимости
# со старым SETTINGS.env.
PHONE = os.getenv("PHONE", "").strip()

# Значения из SETTINGS.env используются как стартовые. После первого запуска
# их можно менять в браузерной панели.
DEFAULT_MAX_PER_RUN = min(20, max(1, int(os.getenv("MAX_PER_RUN", "3"))))
DEFAULT_DELAY_SECONDS = min(1800, max(30, int(os.getenv("DELAY_SECONDS", "180"))))
DEFAULT_SEARCH_LIMIT = min(200, max(1, int(os.getenv("SEARCH_LIMIT", "30"))))
DEFAULT_SYNONYM_LEVEL = min(3, max(0, int(os.getenv("SYNONYM_LEVEL", "3"))))
# Поиск связей обрабатывает небольшой пакет публичных username, затем делает
# фиксированную паузу. Это ограничивает всплески API-запросов, но не является
# гарантией отсутствия FloodWait: серверная пауза Telegram всегда главнее.
DEFAULT_LINK_BATCH_SIZE = min(10, max(1, int(os.getenv("LINK_BATCH_SIZE", "3"))))
DEFAULT_LINK_BATCH_PAUSE_SECONDS = min(3600, max(60, int(os.getenv("LINK_BATCH_PAUSE_SECONDS", "600"))))
DEFAULT_LINK_MAX_BATCHES = min(20, max(1, int(os.getenv("LINK_MAX_BATCHES", "6"))))

# Фильтр качества групп.
# Значения можно при необходимости переопределить в SETTINGS.env:
# MIN_GROUP_MEMBERS=50
# MAX_GROUP_INACTIVE_DAYS=90
DEFAULT_MIN_GROUP_MEMBERS = min(
    1000000,
    max(1, int(os.getenv("MIN_GROUP_MEMBERS", "50"))),
)
DEFAULT_MAX_GROUP_INACTIVE_DAYS = min(
    3650,
    max(1, int(os.getenv("MAX_GROUP_INACTIVE_DAYS", "90"))),
)
QUALITY_FILTER_ENABLED = os.getenv(
    "QUALITY_FILTER_ENABLED",
    "1",
).strip() != "0"
GROUP_ACTIVITY_SCAN_LIMIT = 10

# Сохранённые каналы-источники перечитываются внутри уже запущенного worker.
# Один источник обрабатывается за раз, повторно — не чаще указанного интервала.
SOURCE_RESCAN_INTERVAL_SECONDS = min(
    7 * 86400,
    max(3600, int(os.getenv("SOURCE_RESCAN_INTERVAL_SECONDS", "86400"))),
)
SOURCE_RESCAN_BETWEEN_SOURCES_SECONDS = min(
    86400,
    max(60, int(os.getenv("SOURCE_RESCAN_BETWEEN_SOURCES_SECONDS", "300"))),
)
SOURCE_RESCAN_MESSAGE_LIMIT = min(
    100,
    max(3, int(os.getenv("SOURCE_RESCAN_MESSAGE_LIMIT", "25"))),
)
SOURCE_RESCAN_LINK_LIMIT = min(
    50,
    max(1, int(os.getenv("SOURCE_RESCAN_LINK_LIMIT", "10"))),
)

# Telegram учитывает суммарную активность аккаунта, а не только отдельную
# кнопку в панели. После смены тяжёлой операции даём аккаунту короткую общую
# паузу, чтобы поиск/индексация/связи/очередь не стартовали вплотную друг к
# другу. Серверный FloodWait всегда длиннее и имеет приоритет.
SMART_OPERATION_SWITCH_COOLDOWN_SECONDS = min(
    3600,
    max(60, int(os.getenv("SMART_OPERATION_SWITCH_COOLDOWN_SECONDS", "300"))),
)

# Ручной массовый импорт работает заметно спокойнее автоматического поиска:
# один Telegram lookup за раз, небольшие пакеты и обязательная пауза между
# пакетами. Это особенно важно для списков на 100+ ссылок.
MANUAL_LINK_IMPORT_MAX_ITEMS = min(
    5000,
    max(1, int(os.getenv("MANUAL_LINK_IMPORT_MAX_ITEMS", "1000"))),
)
MANUAL_LINK_IMPORT_BATCH_SIZE = min(
    50,
    max(1, int(os.getenv("MANUAL_LINK_IMPORT_BATCH_SIZE", "10"))),
)
MANUAL_LINK_IMPORT_ITEM_DELAY_SECONDS = min(
    300,
    max(1, int(os.getenv("MANUAL_LINK_IMPORT_ITEM_DELAY_SECONDS", "4"))),
)
MANUAL_LINK_IMPORT_BATCH_PAUSE_SECONDS = min(
    3600,
    max(30, int(os.getenv("MANUAL_LINK_IMPORT_BATCH_PAUSE_SECONDS", "120"))),
)
MANUAL_LINK_IMPORT_SOURCE_MESSAGE_LIMIT = min(
    50,
    max(3, int(os.getenv("MANUAL_LINK_IMPORT_SOURCE_MESSAGE_LIMIT", "12"))),
)
MANUAL_LINK_IMPORT_MAX_DISCOVERED_LINKS = min(
    10000,
    max(50, int(os.getenv("MANUAL_LINK_IMPORT_MAX_DISCOVERED_LINKS", "2000"))),
)
MANUAL_LINK_IMPORT_MAX_CHANNEL_DEPTH = min(
    4,
    max(0, int(os.getenv("MANUAL_LINK_IMPORT_MAX_CHANNEL_DEPTH", "2"))),
)

DATABASE_FILE = BASE_DIR / "manager.db"
SYNONYMS_FILE = BASE_DIR / "synonyms.json"

WEB_PANEL_HOST = os.getenv("WEB_PANEL_HOST", "127.0.0.1").strip() or "127.0.0.1"
WEB_PANEL_PORT = min(65535, max(1, int(os.getenv("WEB_PANEL_PORT", "8080"))))
WEB_PANEL_PASSWORD = os.getenv("WEB_PANEL_PASSWORD", "").strip()
WEB_PANEL_AUTO_OPEN = os.getenv("WEB_PANEL_AUTO_OPEN", "1").strip() != "0"
WEB_AUTH_SESSION_TTL_SECONDS = 7 * 86400
LOGIN_FLOW_TTL_SECONDS = 10 * 60
MAX_PENDING_LOGIN_FLOWS = 3
WEB_FULL_FOLDER_PERCENT = min(
    100,
    max(1, int(os.getenv("WEB_FULL_FOLDER_PERCENT", "100"))),
)
SESSIONS_DIR = BASE_DIR / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
SESSION_ARCHIVE_DIR = BASE_DIR / "session_archive"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("group-manager")


class CrossProcessFileLock:
    """Неблокирующая блокировка файла для Windows и Unix."""

    def __init__(self, path: Path, description: str) -> None:
        self.path = path
        self.description = description
        self._handle: object | None = None

    def acquire(self) -> None:
        if self._handle is not None:
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)

            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(
                    handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
        except Exception as error:
            handle.close()
            raise RuntimeError(
                f"{self.description} уже используется другим процессом. "
                "Закройте второе окно программы и повторите запуск."
            ) from error

        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return

        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            logger.debug(
                "Не удалось явно освободить lock %s",
                self.path,
                exc_info=True,
            )
        finally:
            handle.close()
            self._handle = None


process_instance_lock = CrossProcessFileLock(
    BASE_DIR / "telegram_group_manager.instance.lock",
    "Telegram Group Manager",
)
session_file_locks: dict[str, CrossProcessFileLock] = {}

web_panel_runner: web.AppRunner | None = None
web_panel_site: web.BaseSite | None = None

# Telegram-аккаунты, которыми управляет браузерная панель.
web_account_clients: dict[int, TelegramClient] = {}
web_login_flows: dict[str, dict[str, object]] = {}
web_auth_sessions: dict[str, datetime] = {}
manual_link_import_tasks: dict[int, asyncio.Task] = {}
manual_link_import_stop_events: dict[int, asyncio.Event] = {}

class FolderCapacityError(RuntimeError):
    """Нет места ни в одной доступной папке и нельзя создать новую."""


# Соединение открывается только после захвата process_instance_lock в main().
# Поэтому второй экземпляр не успевает даже открыть manager.db перед тем, как
# получит понятную ошибку о уже запущенной программе. Аннотация без значения
# сохраняет совместимость с функциями ниже и с изолированными тестами, которые
# подставляют собственное SQLite-соединение.
connection: sqlite3.Connection


def open_database_connection() -> sqlite3.Connection:
    global connection

    existing = globals().get("connection")
    if isinstance(existing, sqlite3.Connection):
        try:
            existing.execute("SELECT 1")
            return existing
        except sqlite3.ProgrammingError:
            # Соединение уже закрыто; создаём новое только после process lock.
            pass

    connection = sqlite3.connect(
        DATABASE_FILE,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def database_quick_check() -> None:
    row = connection.execute("PRAGMA quick_check").fetchone()
    result = str(row[0] if row is not None else "").strip().casefold()
    if result != "ok":
        raise RuntimeError(
            "Проверка manager.db не пройдена. Работа остановлена, чтобы не "
            f"повредить данные: {result or 'неизвестная ошибка'}"
        )


def checkpoint_database() -> None:
    """Безопасно переносит подтверждённые WAL-изменения в manager.db."""

    db = globals().get("connection")
    if not isinstance(db, sqlite3.Connection):
        return

    try:
        db.commit()
        result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result is not None and int(result[0] or 0) != 0:
            logger.warning(
                "WAL checkpoint отложен: база ещё занята (result=%s)",
                tuple(result),
            )
    except Exception:
        logger.exception("Не удалось выполнить безопасный WAL checkpoint")

# ============================================================
# БАЗА ДАННЫХ
# ============================================================


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _init_database_core() -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL UNIQUE,
            access_hash TEXT,
            username TEXT,
            title TEXT NOT NULL,
            folder TEXT NOT NULL DEFAULT 'Новые',
            status TEXT NOT NULL DEFAULT 'FOUND',
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    # Миграция существующей базы: новые поля формируют локальный каталог
    # найденных публичных групп. Он позволяет искать не только в текущем
    # ответе Telegram, но и среди всех результатов прошлых запусков.
    existing_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(groups)").fetchall()
    }
    extra_columns = {
        "about": "TEXT NOT NULL DEFAULT ''",
        "participants_count": "INTEGER NOT NULL DEFAULT 0",
        "verified": "INTEGER NOT NULL DEFAULT 0",
        "scam": "INTEGER NOT NULL DEFAULT 0",
        "fake": "INTEGER NOT NULL DEFAULT 0",
        "source_query": "TEXT NOT NULL DEFAULT ''",
        "relevance": "INTEGER NOT NULL DEFAULT 0",
        "country_code": "TEXT NOT NULL DEFAULT ''",
        "last_activity_at": "TEXT NOT NULL DEFAULT ''",
    }
    for column_name, column_sql in extra_columns.items():
        if column_name not in existing_columns:
            connection.execute(
                f"ALTER TABLE groups ADD COLUMN {column_name} {column_sql}"
            )

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            name TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS ui_state (
            name TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog_link_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            source_username TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS smart_operation_state (
            operation TEXT PRIMARY KEY,
            risk INTEGER NOT NULL DEFAULT 35,
            success_streak INTEGER NOT NULL DEFAULT 0,
            flood_count INTEGER NOT NULL DEFAULT 0,
            last_flood_seconds INTEGER NOT NULL DEFAULT 0,
            load_mode INTEGER NOT NULL DEFAULT 1,
            last_event TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS smart_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation TEXT NOT NULL,
            event_type TEXT NOT NULL,
            load_mode INTEGER NOT NULL DEFAULT 1,
            floodwait_seconds INTEGER NOT NULL DEFAULT 0,
            details TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS smart_terms (
            query_key TEXT NOT NULL,
            term TEXT NOT NULL,
            seen_count INTEGER NOT NULL DEFAULT 0,
            useful_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (query_key, term)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS smart_link_sources (
            source_username TEXT PRIMARY KEY,
            checked INTEGER NOT NULL DEFAULT 0,
            valid INTEGER NOT NULL DEFAULT 0,
            new_groups INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS web_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            session_path TEXT NOT NULL UNIQUE,
            is_primary INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            telegram_user_id INTEGER NOT NULL DEFAULT 0,
            telegram_username TEXT NOT NULL DEFAULT '',
            telegram_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS smart_search_topics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query TEXT NOT NULL,
            query_key TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL DEFAULT 1,
            search_count INTEGER NOT NULL DEFAULT 0,
            result_count INTEGER NOT NULL DEFAULT 0,
            new_groups INTEGER NOT NULL DEFAULT 0,
            last_result_count INTEGER NOT NULL DEFAULT 0,
            last_new_groups INTEGER NOT NULL DEFAULT 0,
            last_search_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS smart_country_search_state (
            country_code TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            cursor INTEGER NOT NULL DEFAULT 0,
            search_count INTEGER NOT NULL DEFAULT 0,
            result_count INTEGER NOT NULL DEFAULT 0,
            new_groups INTEGER NOT NULL DEFAULT 0,
            last_result_count INTEGER NOT NULL DEFAULT 0,
            last_new_groups INTEGER NOT NULL DEFAULT 0,
            last_search_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    # После аварийного завершения недоделанный элемент снова становится доступен.
    connection.execute(
        "UPDATE catalog_link_queue SET status = 'PENDING' WHERE status = 'PROCESSING'"
    )
    defaults = {
        "SEARCH_LIMIT": DEFAULT_SEARCH_LIMIT,
    "SEARCH_CYCLE_PAUSE_SECONDS": 900,
        "MAX_PER_RUN": DEFAULT_MAX_PER_RUN,
        "DELAY_SECONDS": DEFAULT_DELAY_SECONDS,
        "SYNONYM_LEVEL": DEFAULT_SYNONYM_LEVEL,
        "LINK_BATCH_SIZE": DEFAULT_LINK_BATCH_SIZE,
        "LINK_BATCH_PAUSE_SECONDS": DEFAULT_LINK_BATCH_PAUSE_SECONDS,
        "LINK_MAX_BATCHES": DEFAULT_LINK_MAX_BATCHES,
        "SMART_MODE": 0,
        "SMART_AUTOSTART": 1,
        "SMART_AUTO_QUEUE": 1,
        "SMART_AUTO_LINKS": 1,
        "SMART_AUTO_CATALOG": 1,
        "SMART_AUTO_INDEX": 0,
        "SMART_AUTO_SEARCH": 1,
        "SMART_LEARNING": 1,
        "SMART_MAX_LOAD": 2,
    }
    for name, value in defaults.items():
        connection.execute(
            "INSERT OR IGNORE INTO app_settings (name, value) VALUES (?, ?)",
            (name, value),
        )

    for country_code in SMART_COUNTRY_PROFILES:
        connection.execute(
            """
            INSERT OR IGNORE INTO smart_country_search_state (
                country_code, enabled, cursor, search_count,
                result_count, new_groups, last_result_count,
                last_new_groups, last_search_at, updated_at
            ) VALUES (?, 0, 0, 0, 0, 0, 0, 0, '', ?)
            """,
            (country_code, utc_now()),
        )

    # Один раз маркируем накопленную до странового режима базу как Украину.
    # Это не удаляет записи и не меняет их текущие статусы.
    backfill_done = connection.execute(
        "SELECT value FROM ui_state WHERE name = 'country_backfill_ua_v1'"
    ).fetchone()
    if backfill_done is None:
        cursor = connection.execute(
            """
            UPDATE groups
            SET country_code = 'UA'
            WHERE username IS NOT NULL
              AND COALESCE(country_code, '') = ''
            """
        )
        connection.execute(
            """
            INSERT OR REPLACE INTO ui_state (name, value)
            VALUES ('country_backfill_ua_v1', ?)
            """,
            (str(max(0, int(cursor.rowcount or 0))),),
        )

    # Первый запуск странового режима: если пользователь ещё ничего не выбирал,
    # начинаем с Чехии. Уже существующий выбор стран сохраняется.
    country_init = connection.execute(
        "SELECT value FROM ui_state WHERE name = 'country_mode_default_v1'"
    ).fetchone()
    if country_init is None:
        selected_row = connection.execute(
            """
            SELECT COUNT(*) AS total
            FROM smart_country_search_state
            WHERE enabled = 1
            """
        ).fetchone()
        if int(selected_row["total"] or 0) == 0:
            connection.execute(
                """
                UPDATE smart_country_search_state
                SET enabled = CASE WHEN country_code = 'CZ' THEN 1 ELSE 0 END,
                    updated_at = ?
                """,
                (utc_now(),),
            )
        connection.execute(
            """
            INSERT OR REPLACE INTO ui_state (name, value)
            VALUES ('country_mode_default_v1', '1')
            """
        )

    # То, что уже известно локально: группы с явно маленьким числом участников
    # сразу убираем из активной обработки без Telegram-запросов.
    connection.execute(
        """
        UPDATE groups
        SET status = 'SKIPPED_LOW_QUALITY',
            reason = ?,
            updated_at = ?
        WHERE status IN ('FOUND', 'QUEUED')
          AND participants_count > 0
          AND participants_count < ?
        """,
        (
            f"Низкое качество: меньше {DEFAULT_MIN_GROUP_MEMBERS} участников",
            utc_now(),
            DEFAULT_MIN_GROUP_MEMBERS,
        ),
    )

    connection.commit()


def _save_search_result_core(
    chat: tg_types.Channel,
    folder: str,
    *,
    about: str = "",
    source_query: str = "",
    relevance: int = 0,
    participants_count: int | None = None,
    country_code: str = "",
    last_activity_at: str = "",
) -> int:
    now = utc_now()
    if participants_count is None:
        participants_count = int(getattr(chat, "participants_count", 0) or 0)
    else:
        participants_count = max(0, int(participants_count))
    verified = 1 if bool(getattr(chat, "verified", False)) else 0
    scam = 1 if bool(getattr(chat, "scam", False)) else 0
    fake = 1 if bool(getattr(chat, "fake", False)) else 0

    connection.execute(
        """
        INSERT INTO groups (
            telegram_id, access_hash, username, title, folder,
            status, reason, created_at, updated_at,
            about, participants_count, verified, scam, fake,
            source_query, relevance, country_code, last_activity_at
        ) VALUES (?, ?, ?, ?, ?, 'FOUND', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET
            access_hash = excluded.access_hash,
            username = excluded.username,
            title = excluded.title,
            folder = excluded.folder,
            about = CASE
                WHEN excluded.about <> '' THEN excluded.about
                ELSE groups.about
            END,
            participants_count = CASE
                WHEN excluded.participants_count > 0
                THEN excluded.participants_count
                ELSE groups.participants_count
            END,
            verified = excluded.verified,
            scam = excluded.scam,
            fake = excluded.fake,
            source_query = CASE
                WHEN excluded.source_query <> '' THEN excluded.source_query
                ELSE groups.source_query
            END,
            relevance = excluded.relevance,
            country_code = CASE
                WHEN groups.country_code <> '' THEN groups.country_code
                ELSE excluded.country_code
            END,
            last_activity_at = CASE
                WHEN excluded.last_activity_at <> '' THEN excluded.last_activity_at
                ELSE groups.last_activity_at
            END,
            updated_at = excluded.updated_at
        """,
        (
            int(chat.id),
            str(chat.access_hash) if chat.access_hash is not None else None,
            chat.username,
            chat.title or "Без названия",
            folder,
            now,
            now,
            about[:4000],
            participants_count,
            verified,
            scam,
            fake,
            source_query[:300],
            int(relevance),
            str(country_code).upper()[:8],
            str(last_activity_at)[:40],
        ),
    )
    connection.commit()
    row = connection.execute(
        "SELECT id FROM groups WHERE telegram_id = ?",
        (int(chat.id),),
    ).fetchone()
    return int(row["id"])


















ACTIVE_OR_ADDED_STATUSES = {
    "QUEUED",
    "JOINING",
    "FOLDERED",
    "JOINED_NO_FOLDER",
    "WAITING_APPROVAL",
    "SKIPPED_LOW_QUALITY",
}






def _queue_catalog_batch_core(limit: int | None = None) -> tuple[int, int]:
    """Добавляет следующую качественную порцию FOUND в очередь.

    Если в страновом режиме выбрана одна или несколько стран, берутся только
    группы этих стран. Накопленная база остальных стран остаётся нетронутой.
    """
    batch_limit = max(1, int(limit or current_max_per_run()))

    # Быстрая локальная очистка применяется только при включённом фильтре.
    if QUALITY_FILTER_ENABLED:
        connection.execute(
            """
            UPDATE groups
            SET status = 'SKIPPED_LOW_QUALITY',
                reason = ?,
                updated_at = ?
            WHERE status = 'FOUND'
              AND participants_count > 0
              AND participants_count < ?
            """,
            (
                f"Низкое качество: меньше {DEFAULT_MIN_GROUP_MEMBERS} участников",
                utc_now(),
                DEFAULT_MIN_GROUP_MEMBERS,
            ),
        )
        connection.commit()

    selected_countries = smart_selected_country_codes()
    where_parts = [
        "username IS NOT NULL",
        "status = 'FOUND'",
    ]
    params: list[object] = []
    if QUALITY_FILTER_ENABLED:
        where_parts.append(
            "(participants_count = 0 OR participants_count >= ?)"
        )
        params.append(DEFAULT_MIN_GROUP_MEMBERS)

    if selected_countries:
        placeholders = ",".join("?" for _ in selected_countries)
        where_parts.append(
            f"""(
                country_code IN ({placeholders})
                OR EXISTS (
                    SELECT 1 FROM group_country_hits AS h
                    WHERE h.group_id=groups.id
                      AND h.country_code IN ({placeholders})
                )
            )"""
        )
        params.extend(selected_countries)
        params.extend(selected_countries)

    where_sql = " AND ".join(where_parts)

    rows = connection.execute(
        f"""
        SELECT id FROM groups
        WHERE {where_sql}
        ORDER BY relevance DESC, participants_count DESC, updated_at ASC, id ASC
        LIMIT ?
        """,
        (*params, batch_limit),
    ).fetchall()

    for row in rows:
        update_group_status(int(row["id"]), "QUEUED", "")

    remaining_row = connection.execute(
        f"""
        SELECT COUNT(*) AS total FROM groups
        WHERE {where_sql}
        """,
        tuple(params),
    ).fetchone()
    return len(rows), int(remaining_row["total"] or 0)


# В Web Panel верхние пользовательские лимиты для рабочих числовых
# параметров сняты. 2_000_000_000 здесь только технический предел SQLite/
# datetime (~63 года для таймеров), а не рабочая рекомендация.
PRACTICAL_INTEGER_CEILING = 2_000_000_000

SETTING_LIMITS: dict[str, tuple[int, int]] = {
    "SEARCH_LIMIT": (1, PRACTICAL_INTEGER_CEILING),
    "SEARCH_CYCLE_PAUSE_SECONDS": (0, PRACTICAL_INTEGER_CEILING),
    "MAX_PER_RUN": (1, PRACTICAL_INTEGER_CEILING),
    "DELAY_SECONDS": (0, PRACTICAL_INTEGER_CEILING),
    "SYNONYM_LEVEL": (0, 3),
    "LINK_BATCH_SIZE": (1, PRACTICAL_INTEGER_CEILING),
    "LINK_BATCH_PAUSE_SECONDS": (0, PRACTICAL_INTEGER_CEILING),
    "LINK_MAX_BATCHES": (1, PRACTICAL_INTEGER_CEILING),
    "SMART_MODE": (0, 1),
    "SMART_AUTOSTART": (0, 1),
    "SMART_AUTO_QUEUE": (0, 1),
    "SMART_AUTO_LINKS": (0, 1),
    "SMART_AUTO_CATALOG": (0, 1),
    "SMART_AUTO_INDEX": (0, 1),
    "SMART_AUTO_SEARCH": (0, 1),
    "SMART_LEARNING": (0, 1),
    "SMART_MAX_LOAD": (0, 2),
}

SETTING_DEFAULTS: dict[str, int] = {
    "SEARCH_LIMIT": DEFAULT_SEARCH_LIMIT,
    "SEARCH_CYCLE_PAUSE_SECONDS": 900,
    "MAX_PER_RUN": DEFAULT_MAX_PER_RUN,
    "DELAY_SECONDS": DEFAULT_DELAY_SECONDS,
    "SYNONYM_LEVEL": DEFAULT_SYNONYM_LEVEL,
    "LINK_BATCH_SIZE": DEFAULT_LINK_BATCH_SIZE,
    "LINK_BATCH_PAUSE_SECONDS": DEFAULT_LINK_BATCH_PAUSE_SECONDS,
    "LINK_MAX_BATCHES": DEFAULT_LINK_MAX_BATCHES,
    "SMART_MODE": 0,
    "SMART_AUTOSTART": 1,
    "SMART_AUTO_QUEUE": 1,
    "SMART_AUTO_LINKS": 1,
    "SMART_AUTO_CATALOG": 1,
    "SMART_AUTO_INDEX": 0,
    "SMART_AUTO_SEARCH": 1,
    "SMART_LEARNING": 1,
    "SMART_MAX_LOAD": 2,
}








def current_search_limit() -> int:
    return get_runtime_setting("SEARCH_LIMIT")


def current_search_cycle_pause_seconds() -> int:
    return get_runtime_setting("SEARCH_CYCLE_PAUSE_SECONDS")


def current_max_per_run() -> int:
    return get_runtime_setting("MAX_PER_RUN")


def current_delay_seconds() -> int:
    return get_runtime_setting("DELAY_SECONDS")


def current_synonym_level() -> int:
    return get_runtime_setting("SYNONYM_LEVEL")


def current_link_batch_size() -> int:
    return get_runtime_setting("LINK_BATCH_SIZE")


def current_link_batch_pause_seconds() -> int:
    return get_runtime_setting("LINK_BATCH_PAUSE_SECONDS")


def current_link_max_batches() -> int:
    return get_runtime_setting("LINK_MAX_BATCHES")









# ============================================================
# УМНЫЙ РЕЖИМ / АВТОПИЛОТ
# ============================================================

SMART_LOAD_LOW = 0
SMART_LOAD_MEDIUM = 1
SMART_LOAD_HIGH = 2
SMART_SCHEDULER_INTERVAL_SECONDS = 10
SMART_RUNNING_POLL_SECONDS = 2
SMART_UI_REFRESH_SECONDS = 2

SMART_OPERATION_LABELS: dict[str, str] = {
    "queue": "📦 Очередь + папки",
    "links": "🧭 Связи",
    "search": "🔎 Поисковый модуль",
    "catalog_index": "📥 Индексация",
    "source_rescan": "📡 Каналы-источники",
}


def smart_load_title(mode: int) -> str:
    return {
        SMART_LOAD_LOW: "🟢 Низкая",
        SMART_LOAD_MEDIUM: "🟡 Средняя",
        SMART_LOAD_HIGH: "🟠 Высокая",
    }.get(int(mode), "🟡 Средняя")


def smart_risk_title(risk: int) -> str:
    value = max(0, min(100, int(risk)))
    if value >= 60:
        return "🔴 высокий"
    if value >= 30:
        return "🟡 средний"
    return "🟢 низкий"




def smart_enabled() -> bool:
    return bool(get_runtime_setting("SMART_MODE"))


def smart_autostart_enabled() -> bool:
    return bool(get_runtime_setting("SMART_AUTOSTART"))


def smart_learning_enabled() -> bool:
    return bool(get_runtime_setting("SMART_LEARNING"))


def smart_emergency_stopped() -> bool:
    return ui_state_get("smart_emergency_stop", "0") == "1"


def smart_set_emergency_stop(enabled: bool) -> None:
    ui_state_set("smart_emergency_stop", "1" if enabled else "0")


def _smart_parse_dt(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except ValueError:
        return None


def smart_next_allowed_at(operation: str) -> datetime | None:
    return _smart_parse_dt(ui_state_get(f"smart_next_allowed:{operation}", ""))


def smart_set_next_allowed(operation: str, seconds: int) -> datetime:
    target = datetime.now(timezone.utc) + timedelta(seconds=max(0, int(seconds)))
    ui_state_set(
        f"smart_next_allowed:{operation}",
        target.isoformat(timespec="seconds"),
    )
    return target


def smart_last_action_at(operation: str) -> datetime | None:
    return _smart_parse_dt(ui_state_get(f"smart_last_action:{operation}", ""))


def smart_mark_action(operation: str) -> None:
    now = utc_now()
    ui_state_set(f"smart_last_action:{operation}", now)
    ui_state_set("smart_account_last_operation", str(operation))
    ui_state_set("smart_account_last_operation_at", now)


def smart_operation_switch_resume_at(operation: str) -> datetime | None:
    previous = ui_state_get("smart_account_last_operation", "")
    if not previous or previous == str(operation):
        return None
    changed_at = _smart_parse_dt(
        ui_state_get("smart_account_last_operation_at", "")
    )
    if changed_at is None:
        return None
    return changed_at + timedelta(
        seconds=SMART_OPERATION_SWITCH_COOLDOWN_SECONDS
    )














def smart_queue_profile(mode: int) -> tuple[int, int, int]:
    """(размер пула, пауза между успешными добавлениями, пауза между сессиями)."""
    base_count = current_max_per_run()
    base_delay = current_delay_seconds()

    if mode <= SMART_LOAD_LOW:
        return (
            max(1, min(base_count, max(1, round(base_count * 0.30)))),
            max(base_delay, 300),
            3600,
        )
    if mode == SMART_LOAD_MEDIUM:
        return (
            max(1, min(base_count, max(1, round(base_count * 0.60)))),
            max(base_delay, 120),
            1800,
        )
    return base_count, base_delay, 900


def smart_links_profile(mode: int) -> tuple[int, int, int, int]:
    """(размер пакета, профильная пауза, пакетов за сессию, пауза до следующей сессии).

    В Smart Mode одна сессия связей = один пакет. Поэтому диспетчер может
    между пакетами переключиться на очередь или другую доступную задачу.
    """
    base_batch = current_link_batch_size()
    base_pause = current_link_batch_pause_seconds()

    if mode <= SMART_LOAD_LOW:
        pause = max(base_pause, 1800)
        return (
            max(1, min(base_batch, max(1, round(base_batch * 0.30)))),
            pause,
            1,
            pause,
        )
    if mode == SMART_LOAD_MEDIUM:
        pause = max(base_pause, 900)
        return (
            max(1, min(base_batch, max(1, round(base_batch * 0.60)))),
            pause,
            1,
            pause,
        )
    pause = max(base_pause, 300)
    return base_batch, pause, 1, pause


def smart_index_profile(mode: int) -> tuple[int, int]:
    """(диалогов за один пакет, пауза до следующего пакета индексации).

    Индексация больше не проходит весь аккаунт за один раз. Smart Core
    сохраняет позицию и продолжает с неё в следующем цикле.
    """
    if mode <= SMART_LOAD_LOW:
        return 10, 3600
    if mode == SMART_LOAD_MEDIUM:
        return 20, 1800
    return 30, 900


def smart_operation_available(operation: str) -> bool:
    now = datetime.now(timezone.utc)

    resume_at = floodwait_resume_at(operation)
    if resume_at is not None and resume_at > now:
        return False

    allowed = smart_next_allowed_at(operation)
    if allowed is not None and allowed > now:
        return False

    switch_resume = smart_operation_switch_resume_at(operation)
    if switch_resume is not None and switch_resume > now:
        return False
    return True


def smart_operation_wait_text(operation: str) -> str:
    now = datetime.now(timezone.utc)

    floodwait = floodwait_resume_at(operation)
    local_wait = smart_next_allowed_at(operation)
    switch_wait = smart_operation_switch_resume_at(operation)

    if floodwait is not None and floodwait > now:
        # Если одновременно есть старая локальная пауза, серверный FloodWait
        # всё равно главнее и именно его показываем пользователю.
        target = floodwait
        if local_wait is not None and local_wait > target:
            target = local_wait
        if target == floodwait:
            return (
                f"⛔ FloodWait Telegram: "
                f"{_format_countdown(floodwait)}"
            )

    if local_wait is not None and local_wait > now:
        return (
            f"⏳ локальная пауза: "
            f"{_format_countdown(local_wait)}"
        )

    if switch_wait is not None and switch_wait > now:
        return (
            f"⏳ пауза перед сменой действия: "
            f"{_format_countdown(switch_wait)}"
        )

    if floodwait is not None and floodwait > now:
        return (
            f"⛔ FloodWait Telegram: "
            f"{_format_countdown(floodwait)}"
        )

    return "✅ доступно сейчас"












SMART_SEARCH_TOPICS_LIMIT = 100
SMART_SEARCH_PAGE_SIZE = 7

# Страновой режим не удаляет ручные темы. Если выбрана хотя бы одна страна,
# автопоиск временно использует страновые профили. Снять выбор со всех стран
# = вернуться к обычным сохранённым темам.
SMART_COUNTRY_PROFILES: dict[str, dict[str, object]] = {
    "UA": {
        "flag": "🇺🇦",
        "name": "Украина",
        "queries": [
            "робота Україна", "вакансії Україна", "робота Київ",
            "вакансії Київ", "робота Харків", "робота Одеса",
            "робота Дніпро", "робота Львів", "робота Запоріжжя",
            "робота Вінниця", "віддалена робота Україна",
            "робота без досвіду Україна",
        ],
    },
    "GE": {
        "flag": "🇬🇪",
        "name": "Грузия",
        "queries": [
            "სამუშაო საქართველო", "ვაკანსიები საქართველო",
            "სამუშაო თბილისი", "ვაკანსიები თბილისი",
            "სამუშაო ბათუმი", "სამუშაო ქუთაისი",
            "jobs Georgia", "jobs Tbilisi", "работа Грузия",
            "работа Тбилиси", "remote jobs Georgia",
            "სამუშაო უცხოელებისთვის",
        ],
    },
    "MD": {
        "flag": "🇲🇩",
        "name": "Молдова",
        "queries": [
            "locuri de muncă Moldova", "joburi Moldova", "angajare Moldova",
            "locuri de muncă Chișinău", "joburi Chișinău",
            "locuri de muncă Bălți", "locuri de muncă Cahul",
            "работа Молдова", "работа Кишинев", "вакансии Молдова",
            "remote jobs Moldova", "lucru de acasă Moldova",
        ],
    },
    "CY": {
        "flag": "🇨🇾",
        "name": "Кипр",
        "queries": [
            "jobs Cyprus", "work Cyprus", "jobs Nicosia", "jobs Limassol",
            "jobs Larnaca", "jobs Paphos", "εργασία Κύπρος",
            "θέσεις εργασίας Κύπρος", "εργασία Λευκωσία",
            "εργασία Λεμεσός", "работа Кипр", "вакансии Кипр",
        ],
    },
    "VN": {
        "flag": "🇻🇳",
        "name": "Вьетнам",
        "queries": [
            "việc làm Việt Nam", "tuyển dụng Việt Nam", "việc làm Hà Nội",
            "tuyển dụng Hà Nội", "việc làm Hồ Chí Minh",
            "tuyển dụng Hồ Chí Minh", "việc làm Đà Nẵng",
            "việc làm Hải Phòng", "jobs Vietnam", "jobs Hanoi",
            "jobs Ho Chi Minh City", "remote jobs Vietnam",
        ],
    },
    "ID": {
        "flag": "🇮🇩",
        "name": "Индонезия",
        "queries": [
            "lowongan kerja Indonesia", "loker Indonesia",
            "lowongan kerja Jakarta", "loker Jakarta",
            "lowongan kerja Surabaya", "loker Bandung",
            "lowongan kerja Medan", "lowongan kerja Semarang",
            "lowongan kerja Bali", "jobs Indonesia", "jobs Jakarta",
            "remote jobs Indonesia",
        ],
    },
    "PH": {
        "flag": "🇵🇭",
        "name": "Филиппины",
        "queries": [
            "jobs Philippines", "hiring Philippines", "jobs Manila",
            "hiring Manila", "jobs Cebu", "hiring Cebu", "jobs Davao",
            "jobs Quezon City", "jobs Makati", "work from home Philippines",
            "remote jobs Philippines", "jobs for foreigners Philippines",
        ],
    },
    "AZ": {
        "flag": "🇦🇿",
        "name": "Азербайджан",
        "queries": [
            "iş elanları Azərbaycan", "vakansiya Azərbaycan", "iş Bakı",
            "iş elanları Bakı", "vakansiya Bakı", "iş Gəncə",
            "iş Sumqayıt", "iş Mingəçevir", "работа Азербайджан",
            "работа Баку", "jobs Azerbaijan", "jobs Baku",
        ],
    },
    "CZ": {
        "flag": "🇨🇿",
        "name": "Чехия",
        "queries": [
            "práce Česko", "nabídka práce Česko", "volná místa Česko",
            "práce Praha", "volná místa Praha", "práce Brno",
            "práce Ostrava", "práce Plzeň", "práce Liberec",
            "práce Olomouc", "jobs Czech Republic", "jobs Prague",
            "práce pro cizince", "práce bez zkušeností",
        ],
    },
}

SMART_COUNTRY_ORDER = tuple(SMART_COUNTRY_PROFILES.keys())


def smart_country_profile(country_code: str) -> dict[str, object] | None:
    return SMART_COUNTRY_PROFILES.get(str(country_code).upper())


def smart_country_label(country_code: str) -> str:
    profile = smart_country_profile(country_code)
    if profile is None:
        return str(country_code).upper()
    return f"{profile['flag']} {profile['name']}"






def smart_country_mode_enabled() -> bool:
    return bool(smart_selected_country_codes())








def smart_country_catalog_count(country_code: str) -> int:
    code = str(country_code).upper()
    row = connection.execute(
        """
        SELECT COUNT(DISTINCT g.id) AS total
        FROM groups AS g
        LEFT JOIN group_country_hits AS h
          ON h.group_id = g.id
         AND h.country_code = ?
        WHERE g.username IS NOT NULL
          AND (g.country_code = ? OR h.group_id IS NOT NULL)
        """,
        (code, code),
    ).fetchone()
    return int(row["total"] or 0)



















def smart_search_topic_rows() -> list[sqlite3.Row]:
    return list(
        connection.execute(
            """
            SELECT * FROM smart_search_topics
            ORDER BY enabled DESC,
                     CASE WHEN last_search_at = '' THEN 0 ELSE 1 END ASC,
                     last_search_at ASC,
                     id ASC
            """
        ).fetchall()
    )












def smart_search_profile(mode: int) -> tuple[int, int, int, int, int, int, int]:
    """Профиль автопоиска.

    v67: SEARCH_CYCLE_PAUSE_SECONDS используется КАК ЕСТЬ.
    Smart Core может уменьшать ширину/интенсивность одного поискового цикла
    по уровню риска, но больше не умножает пользовательскую паузу на x2/x4.

    FloodWait Telegram всегда имеет приоритет над локальной паузой.
    """
    base_results = current_search_limit()
    base_synonyms = current_synonym_level()
    cooldown = max(0, current_search_cycle_pause_seconds())

    if mode <= SMART_LOAD_LOW:
        return (
            min(base_results, 10),
            min(base_synonyms, 1),
            3,
            20,
            20,
            cooldown,
            cooldown,
        )

    if mode == SMART_LOAD_MEDIUM:
        return (
            min(base_results, 25),
            min(base_synonyms, 2),
            6,
            40,
            30,
            cooldown,
            cooldown,
        )

    return (
        min(base_results, 50),
        base_synonyms,
        10,
        70,
        50,
        cooldown,
        cooldown,
    )

def smart_topic_efficiency(row: sqlite3.Row) -> float:
    results = int(row["result_count"] or 0)
    new_groups = int(row["new_groups"] or 0)
    if results <= 0:
        return 0.0
    return max(0.0, min(1.0, new_groups / results))


def smart_topic_interval_seconds(row: sqlite3.Row, mode: int) -> int:
    *_, base_interval = smart_search_profile(mode)
    searches = int(row["search_count"] or 0)
    if searches < 2:
        return base_interval

    efficiency = smart_topic_efficiency(row)
    interval = float(base_interval)
    if efficiency >= 0.35:
        interval *= 0.75
    elif efficiency <= 0.08:
        interval *= 1.50

    if searches >= 3 and int(row["last_new_groups"] or 0) == 0:
        interval *= 1.20

    return max(3 * 3600, int(interval))


def smart_topic_due_at(row: sqlite3.Row, mode: int) -> datetime:
    last = _smart_parse_dt(str(row["last_search_at"] or ""))
    if last is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return last + timedelta(seconds=smart_topic_interval_seconds(row, mode))


def smart_next_search_topic(mode: int) -> sqlite3.Row | None:
    now = datetime.now(timezone.utc)
    eligible: list[tuple[datetime, float, int, sqlite3.Row]] = []
    for row in smart_search_topic_rows():
        if not int(row["enabled"] or 0):
            continue
        due = smart_topic_due_at(row, mode)
        if due > now:
            continue
        # Старые/ещё не проверенные темы идут первыми. При одинаковом времени
        # более результативная тема имеет небольшой приоритет.
        eligible.append(
            (
                due,
                -smart_topic_efficiency(row),
                int(row["search_count"] or 0),
                row,
            )
        )
    if not eligible:
        return None
    eligible.sort(key=lambda item: (item[0], item[1], item[2], int(item[3]["id"])))
    return eligible[0][3]








def smart_save_last_auto_search(
    *,
    topic: str,
    result_count: int,
    new_group_ids: list[int],
    country_code: str = "",
) -> None:
    """Сохраняет результат последнего автопоиска между циклами и перезапусками."""
    payload = {
        "topic": str(topic)[:180],
        "result_count": max(0, int(result_count)),
        "new_group_ids": [int(item) for item in new_group_ids[:200]],
        "country_code": str(country_code).upper()[:8],
        "finished_at": utc_now(),
    }
    ui_state_set(
        "smart_last_auto_search_result",
        json.dumps(payload, ensure_ascii=False),
    )








def smart_update_search_topic_after_run(
    topic_id: int,
    *,
    result_count: int,
    new_groups: int,
) -> None:
    connection.execute(
        """
        UPDATE smart_search_topics
        SET search_count = search_count + 1,
            result_count = result_count + ?,
            new_groups = new_groups + ?,
            last_result_count = ?,
            last_new_groups = ?,
            last_search_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            max(0, int(result_count)),
            max(0, int(new_groups)),
            max(0, int(result_count)),
            max(0, int(new_groups)),
            utc_now(),
            utc_now(),
            int(topic_id),
        ),
    )
    connection.commit()










SMART_TERM_STOPWORDS = {
    "telegram", "group", "chat", "канал", "группа", "группы", "чат", "чаты",
    "https", "http", "www", "com", "org", "для", "или", "это", "как", "все",
    "the", "and", "for", "with", "your", "you", "from", "this", "that",
    "что", "как", "при", "без", "про", "под", "над", "есть", "где", "кто",
    "цей", "для", "або", "про", "без", "який", "яка", "які",
}


def smart_learned_terms_for_query(raw_query: str, limit: int = 4) -> list[str]:
    if not smart_learning_enabled():
        return []
    query_key = normalize_search_text(parse_search_expression(raw_query).base_query)
    if not query_key:
        return []
    rows = connection.execute(
        """
        SELECT term, seen_count, useful_count
        FROM smart_terms
        WHERE query_key = ?
          AND seen_count >= 3
          AND useful_count >= 2
        ORDER BY
          (CAST(useful_count AS REAL) / seen_count) DESC,
          useful_count DESC,
          seen_count DESC
        LIMIT ?
        """,
        (query_key, max(1, int(limit))),
    ).fetchall()
    return [str(row["term"]) for row in rows]


def learn_from_search_results(
    query: str,
    results: list[PublicGroupSearchResult],
) -> None:
    if not smart_learning_enabled() or not results:
        return

    expression = parse_search_expression(query)
    query_key = normalize_search_text(expression.base_query)
    if not query_key:
        return

    query_tokens = {
        normalize_search_text(token)
        for token in re.findall(
            r"[A-Za-zА-Яа-яЁёІіЇїЄєҐґ'-]{4,}",
            expression.base_query,
        )
    }

    for result in results[:50]:
        row = get_group(result.row_id)
        if row is None:
            continue
        content = f"{row['title']} {row['about']}"
        tokens = {
            normalize_search_text(token)
            for token in re.findall(
                r"[A-Za-zА-Яа-яЁёІіЇїЄєҐґ'-]{4,}",
                content,
            )
        }
        useful = 1 if int(result.relevance) >= 15 else 0
        for token in list(tokens)[:80]:
            if (
                not token
                or token in query_tokens
                or token in SMART_TERM_STOPWORDS
                or len(token) > 32
            ):
                continue
            connection.execute(
                """
                INSERT INTO smart_terms (
                    query_key, term, seen_count, useful_count, updated_at
                ) VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(query_key, term) DO UPDATE SET
                    seen_count = smart_terms.seen_count + 1,
                    useful_count = smart_terms.useful_count + excluded.useful_count,
                    updated_at = excluded.updated_at
                """,
                (query_key, token, useful, utc_now()),
            )
    connection.commit()


def smart_record_link_source_result(source_username: str, result: str) -> None:
    if not smart_learning_enabled():
        return
    source = (source_username or "").strip().lower()
    if not source:
        return

    valid = 1 if result in {"IMPORTED", "IMPORTED_CACHED"} else 0
    new_group = 1 if result == "IMPORTED" else 0
    skipped = 1 if result == "SKIPPED" else 0
    errors = 1 if result == "ERROR" else 0

    connection.execute(
        """
        INSERT INTO smart_link_sources (
            source_username, checked, valid, new_groups,
            skipped, errors, updated_at
        ) VALUES (?, 1, ?, ?, ?, ?, ?)
        ON CONFLICT(source_username) DO UPDATE SET
            checked = smart_link_sources.checked + 1,
            valid = smart_link_sources.valid + excluded.valid,
            new_groups = smart_link_sources.new_groups + excluded.new_groups,
            skipped = smart_link_sources.skipped + excluded.skipped,
            errors = smart_link_sources.errors + excluded.errors,
            updated_at = excluded.updated_at
        """,
        (source, valid, new_group, skipped, errors, utc_now()),
    )
    connection.commit()

















async def refresh_smart_screen_if_open(*, notice: str = "") -> None:
    """Browser-only build: live state is read by the Web Panel API."""
    return None







# ============================================================
# ВЫБОР И АВТОМАТИЧЕСКОЕ ЗАПОЛНЕНИЕ ПАПОК
# ============================================================


def selected_folder_id() -> int:
    raw = ui_state_get("selected_folder_id", "0")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def selected_folder_title() -> str:
    return ui_state_get("selected_folder_title", "").strip()


def set_selected_folder(folder_id: int, title: str) -> None:
    ui_state_set("selected_folder_id", max(0, int(folder_id)))
    ui_state_set("selected_folder_title", (title.strip() or "Новые")[:12])


def _json_value_to_python(value: object) -> object:
    """Преобразует Telegram JSONValue из help.getAppConfig в Python."""
    class_name = type(value).__name__
    if class_name == "JsonObject":
        result: dict[str, object] = {}
        for item in list(getattr(value, "value", []) or []):
            key = str(getattr(item, "key", ""))
            if key:
                result[key] = _json_value_to_python(getattr(item, "value", None))
        return result
    if class_name == "JsonArray":
        return [
            _json_value_to_python(item)
            for item in list(getattr(value, "value", []) or [])
        ]
    if class_name in {"JsonString", "JsonNumber", "JsonBool"}:
        return getattr(value, "value", None)
    if class_name == "JsonNull" or value is None:
        return None
    if isinstance(value, (str, int, float, bool, dict, list)):
        return value
    return getattr(value, "value", None)




def _is_editable_dialog_folder(item: object) -> bool:
    # Импортированные общие папки DialogFilterChatlist не редактируем.
    return isinstance(item, tg_types.DialogFilter)






def dialog_folder_peer_ids(folder: tg_types.DialogFilter) -> set[int]:
    peer_ids: set[int] = set()
    for peer in [
        *list(getattr(folder, "pinned_peers", []) or []),
        *list(getattr(folder, "include_peers", []) or []),
    ]:
        try:
            peer_ids.add(int(tg_utils.get_peer_id(peer)))
        except Exception:
            continue
    return peer_ids


def dialog_folder_usage(folder: tg_types.DialogFilter) -> int:
    return len(dialog_folder_peer_ids(folder))


def _folder_title_value(folder: object) -> str:
    value = getattr(folder, "title", "")
    if hasattr(value, "text"):
        return str(getattr(value, "text") or "")
    return str(value or "")


def _folder_by_id(
    folders: list[tg_types.DialogFilter],
    folder_id: int,
) -> tg_types.DialogFilter | None:
    for folder in folders:
        if int(getattr(folder, "id", 0) or 0) == int(folder_id):
            return folder
    return None


def _ensure_selected_folder(
    folders: list[tg_types.DialogFilter],
) -> tg_types.DialogFilter | None:
    selected = _folder_by_id(folders, selected_folder_id())
    if selected is not None:
        title = _folder_title_value(selected)
        if title != selected_folder_title():
            set_selected_folder(int(selected.id), title)
        return selected

    if folders:
        selected = folders[0]
        set_selected_folder(int(selected.id), _folder_title_value(selected))
        return selected
    return None


def _next_folder_title(base_title: str, existing_titles: set[str]) -> str:
    cleaned = " ".join((base_title or "Новые").split()).strip() or "Новые"
    # Если выбрана уже пронумерованная папка «Работа 2», продолжаем серию
    # от корня «Работа». Внутренние цифры, например «Работ1а», сохраняются.
    root = re.sub(r"\s+\d+$", "", cleaned).strip() or cleaned
    normalized_existing = {title.casefold() for title in existing_titles}
    plain_candidate = root[:12]
    series_exists = plain_candidate.casefold() in normalized_existing or any(
        re.fullmatch(
            re.escape(root) + r"\s+\d+",
            title,
            flags=re.IGNORECASE,
        )
        for title in existing_titles
    )
    if not series_exists:
        return plain_candidate

    for number in range(2, 1000):
        suffix = f" {number}"
        room = max(1, 12 - len(suffix))
        candidate = f"{root[:room]}{suffix}"[:12]
        if candidate.casefold() not in normalized_existing:
            return candidate
    raise FolderCapacityError("Не удалось подобрать имя для новой папки")


def _next_free_folder_id(folders: list[tg_types.DialogFilter]) -> int | None:
    used_ids = {
        int(getattr(folder, "id", 0) or 0)
        for folder in folders
        if isinstance(getattr(folder, "id", None), int)
    }
    return next((folder_id for folder_id in range(2, 256) if folder_id not in used_ids), None)


async def resolve_folder_destination_plan(
    *,
    force_refresh: bool = False,
) -> dict[str, object]:
    """Выбирает папку: выбранная -> другая свободная -> новая."""
    folders = await get_editable_dialog_folders(force_refresh=force_refresh)
    folder_limit, chats_limit, premium = await get_dialog_folder_limits()
    selected = _ensure_selected_folder(folders)

    ordered: list[tg_types.DialogFilter] = []
    if selected is not None:
        ordered.append(selected)
    ordered.extend(folder for folder in folders if folder is not selected)

    for folder in ordered:
        if dialog_folder_usage(folder) < chats_limit:
            return {
                "kind": "existing",
                "folder": folder,
                "folder_id": int(folder.id),
                "title": _folder_title_value(folder),
                "folder_limit": folder_limit,
                "chats_limit": chats_limit,
                "premium": premium,
            }

    if len(folders) < folder_limit:
        base_title = (
            _folder_title_value(selected)
            if selected is not None
            else selected_folder_title() or "Новые"
        )
        new_title = _next_folder_title(
            base_title,
            {_folder_title_value(folder) for folder in folders},
        )
        folder_id = _next_free_folder_id(folders)
        if folder_id is not None:
            return {
                "kind": "new",
                "folder": None,
                "folder_id": folder_id,
                "title": new_title,
                "folder_limit": folder_limit,
                "chats_limit": chats_limit,
                "premium": premium,
            }

    return {
        "kind": "full",
        "folder": None,
        "folder_id": 0,
        "title": "",
        "folder_limit": folder_limit,
        "chats_limit": chats_limit,
        "premium": premium,
    }


def _is_folder_capacity_rpc_error(error: Exception) -> bool:
    value = str(error).upper()
    return any(
        marker in value
        for marker in (
            "FILTERS_TOO_MUCH",
            "FILTER_INCLUDE_TOO_MUCH",
            "DIALOG_FILTERS_TOO_MUCH",
            "FILTER_ID_INVALID",
        )
    )


async def _apply_folder_plan(
    entity: tg_types.Channel,
    plan: dict[str, object],
) -> str:
    kind = str(plan.get("kind", "full"))
    if kind == "full":
        raise FolderCapacityError(
            "Все доступные папки заполнены, а лимит количества папок достигнут"
        )

    input_peer = await user_client.get_input_entity(entity)
    target_peer_id = int(tg_utils.get_peer_id(input_peer))
    folder_id = int(plan.get("folder_id", 0) or 0)
    title = str(plan.get("title", "") or "Новые")[:12]

    if kind == "existing":
        folder = plan.get("folder")
        if not isinstance(folder, tg_types.DialogFilter):
            raise FolderCapacityError("Выбранная папка больше недоступна")

        existing_peer_ids = dialog_folder_peer_ids(folder)
        if target_peer_id not in existing_peer_ids:
            peers = list(getattr(folder, "include_peers", []) or [])
            peers.append(input_peer)
            folder.include_peers = peers
            await user_client(
                tg_functions.messages.UpdateDialogFilterRequest(
                    id=folder_id,
                    filter=folder,
                )
            )
        invalidate_folder_snapshot()
        return title

    new_filter = tg_types.DialogFilter(
        id=folder_id,
        title=tg_types.TextWithEntities(text=title, entities=[]),
        pinned_peers=[],
        include_peers=[input_peer],
        exclude_peers=[],
        contacts=False,
        non_contacts=False,
        groups=False,
        broadcasts=False,
        bots=False,
        exclude_muted=False,
        exclude_read=False,
        exclude_archived=True,
    )
    await user_client(
        tg_functions.messages.UpdateDialogFilterRequest(
            id=folder_id,
            filter=new_filter,
        )
    )
    set_selected_folder(folder_id, title)
    invalidate_folder_snapshot()
    return title


async def add_chat_to_selected_folder(
    entity: tg_types.Channel,
    initial_plan: dict[str, object] | None = None,
) -> str:
    plan = initial_plan or await resolve_folder_destination_plan(force_refresh=True)
    try:
        return await _apply_folder_plan(entity, plan)
    except tg_errors.RPCError as error:
        if not _is_folder_capacity_rpc_error(error):
            raise

    # Папки могли измениться в другом клиенте между проверкой и добавлением.
    retry_plan = await resolve_folder_destination_plan(force_refresh=True)
    try:
        return await _apply_folder_plan(entity, retry_plan)
    except tg_errors.RPCError as error:
        if _is_folder_capacity_rpc_error(error):
            raise FolderCapacityError(str(error)) from error
        raise




FLOODWAIT_OPERATION_LABELS: tuple[tuple[str, str], ...] = (
    ("search", "Основной поиск"),
    ("queue", "Очередь групп"),
    ("links", "Поиск связей"),
    ("catalog_global", "Поиск по сообщениям"),
    ("catalog_index", "Индексация моих чатов"),
    ("catalog_import", "Импорт публичных ссылок"),
    ("catalog_folder", "Импорт общей папки"),
    ("source_rescan", "Сканирование каналов-источников"),
)


def floodwait_resume_at(operation: str) -> datetime | None:
    """Возвращает общую/операционную серверную паузу аккаунта."""
    if operation == "links":
        operation_resume = link_discovery_resume_at()
    else:
        raw = ui_state_get(f"floodwait_resume_at:{operation}", "")
        operation_resume = _smart_parse_dt(raw)

    global_resume = _smart_parse_dt(
        ui_state_get("floodwait_resume_at:account_global", "")
    )
    candidates = [
        item
        for item in (operation_resume, global_resume)
        if item is not None
    ]
    return max(candidates) if candidates else None


def set_account_global_floodwait_after(seconds: int) -> datetime:
    target = datetime.now(timezone.utc) + timedelta(
        seconds=max(1, int(seconds))
    )
    current = _smart_parse_dt(
        ui_state_get("floodwait_resume_at:account_global", "")
    )
    if current is not None and current > target:
        target = current
    ui_state_set(
        "floodwait_resume_at:account_global",
        target.isoformat(timespec="seconds"),
    )
    return target


def set_floodwait_after(operation: str, seconds: int) -> datetime:
    """Сохраняет FloodWait, чтобы таймер переживал перезапуск бота."""
    resume_at = datetime.now(timezone.utc) + timedelta(
        seconds=max(1, int(seconds))
    )
    ui_state_set(
        f"floodwait_resume_at:{operation}",
        resume_at.isoformat(timespec="seconds"),
    )
    resume_at = set_account_global_floodwait_after(seconds)
    try:
        smart_record_floodwait(operation, seconds)
    except Exception:
        logger.debug("Не удалось записать FloodWait в Smart Core", exc_info=True)
    return resume_at









def _set_queue_runtime_next_at(value: datetime | None) -> None:
    queue_runtime_state["next_at"] = (
        value.isoformat(timespec="seconds") if value is not None else ""
    )


def _format_countdown(target: datetime) -> str:
    remaining = max(
        0,
        int((target - datetime.now(timezone.utc)).total_seconds()),
    )
    hours, remainder = divmod(remaining, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {seconds} сек"
    return f"{seconds} сек"
































# ============================================================
# ДОСТУП К УПРАВЛЯЮЩЕМУ БОТУ
# ============================================================








async def notify_owner(text: str) -> None:
    """Record background progress without external notifications."""
    value = str(text).strip()
    if value:
        smart_runtime_state["last_action"] = value[:500]
        if current_account_id() > 0:
            return
        logger.info("Worker: %s", value)


# ============================================================
# ПОИСК ПУБЛИЧНЫХ ГРУПП
# ============================================================


def short_text(value: str, length: int = 32) -> str:
    value = " ".join(value.split())
    return value if len(value) <= length else value[: length - 1] + "…"


def filtered_candidates_text(value: int) -> str:
    count = max(0, int(value))
    mod100 = count % 100
    mod10 = count % 10
    if 11 <= mod100 <= 14:
        word = "отсеяно"
    elif mod10 == 1:
        word = "отсеяна"
    elif 2 <= mod10 <= 4:
        word = "отсеяны"
    else:
        word = "отсеяно"
    return f"{count} {word}"


@dataclass(frozen=True)
class SearchExpression:
    raw: str
    base_query: str
    positive_terms: tuple[str, ...]
    exact_phrases: tuple[str, ...]
    excluded_terms: tuple[str, ...]


@dataclass(frozen=True)
class PublicGroupSearchResult:
    row_id: int
    telegram_id: int
    title: str
    username: str
    participants_count: int
    verified: bool
    relevance: int


@dataclass
class SearchDiagnostics:
    """Прозрачная статистика одного поискового цикла."""

    catalog_matches: int = 0
    contacts_requests: int = 0
    contacts_raw: int = 0
    message_requests: int = 0
    message_hits: int = 0
    discovery_sources: int = 0
    source_messages_scanned: int = 0
    linked_usernames: int = 0
    link_usernames_checked: int = 0
    rejected_link_entities: int = 0
    resolved_link_groups: int = 0
    unique_candidates: int = 0
    duplicate_candidates: int = 0
    rejected_not_group: int = 0
    rejected_not_public: int = 0
    rejected_flagged: int = 0
    skipped_active: int = 0
    skipped_catalog: int = 0
    rejected_irrelevant: int = 0
    rejected_quality: int = 0
    accepted_total: int = 0
    accepted_telegram: int = 0
    global_new_ids: list[int] = field(default_factory=list)
    country_new_ids: list[int] = field(default_factory=list)

    @property
    def telegram_hits(self) -> int:
        return self.contacts_raw + self.message_hits

    @property
    def rejected_total(self) -> int:
        return (
            self.rejected_not_group
            + self.rejected_not_public
            + self.rejected_flagged
            + self.skipped_active
            + self.rejected_irrelevant
            + self.rejected_quality
        )

    @property
    def filtered_candidates(self) -> int:
        """Уникальные группы из выдачи, не прошедшие проверку."""
        return max(
            0,
            self.unique_candidates
            - self.skipped_active
            - self.skipped_catalog
            - self.accepted_telegram,
        )

    @property
    def known_candidates(self) -> int:
        """Прошедшие/пропущенные кандидаты, уже известные каталогу."""
        return max(
            0,
            self.unique_candidates
            - self.filtered_candidates
            - len(self.global_new_ids),
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "telegram_hits": self.telegram_hits,
            "contacts_requests": self.contacts_requests,
            "contacts_raw": self.contacts_raw,
            "message_requests": self.message_requests,
            "message_hits": self.message_hits,
            "discovery_sources": self.discovery_sources,
            "source_messages_scanned": self.source_messages_scanned,
            "linked_usernames": self.linked_usernames,
            "link_usernames_checked": self.link_usernames_checked,
            "rejected_link_entities": self.rejected_link_entities,
            "resolved_link_groups": self.resolved_link_groups,
            "unique_candidates": self.unique_candidates,
            "known_candidates": self.known_candidates,
            "filtered_candidates": self.filtered_candidates,
            "duplicate_candidates": self.duplicate_candidates,
            "catalog_matches": self.catalog_matches,
            "accepted_total": self.accepted_total,
            "rejected_total": self.rejected_total,
            "rejected_not_group": self.rejected_not_group,
            "rejected_not_public": self.rejected_not_public,
            "rejected_flagged": self.rejected_flagged,
            "skipped_active": self.skipped_active,
            "skipped_catalog": self.skipped_catalog,
            "rejected_irrelevant": self.rejected_irrelevant,
            "rejected_quality": self.rejected_quality,
            "accepted_telegram": self.accepted_telegram,
            "global_new": len(self.global_new_ids),
            "country_new": len(self.country_new_ids),
        }


def normalize_search_text(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def parse_search_expression(raw_query: str) -> SearchExpression:
    """Поддерживает синтаксис, похожий на поисковые системы.

    Примеры:
    - ``"работа без опыта"`` — точная фраза должна встретиться в карточке;
    - ``вакансии -крипта -ставки`` — исключить нежелательные слова;
    - ``-"сетевой маркетинг"`` — исключить точную фразу.
    """
    raw_query = " ".join(raw_query.split()).strip()

    excluded_phrases = [
        item.strip()
        for item in re.findall(r'-"([^"]+)"', raw_query)
        if item.strip()
    ]
    working = re.sub(r'-"[^"]+"', ' ', raw_query)

    exact_phrases = [
        item.strip()
        for item in re.findall(r'"([^"]+)"', working)
        if item.strip()
    ]
    working = re.sub(r'"[^"]+"', ' ', working)

    positive_terms: list[str] = []
    excluded_terms: list[str] = list(excluded_phrases)
    for token in working.split():
        if token.startswith("-") and len(token) > 1:
            excluded_terms.append(token[1:])
        else:
            positive_terms.append(token)

    base_parts = [*positive_terms, *exact_phrases]
    base_query = " ".join(base_parts).strip()

    return SearchExpression(
        raw=raw_query,
        base_query=base_query,
        positive_terms=tuple(positive_terms),
        exact_phrases=tuple(exact_phrases),
        excluded_terms=tuple(excluded_terms),
    )



_SYNONYM_CACHE: dict[str, object] = {"mtime": None, "data": None}
_MORPH_ANALYZERS: list[object] | None = None


def load_synonym_dictionary() -> dict[str, object]:
    """Загружает редактируемый словарь из synonyms.json.

    Файл перечитывается автоматически после сохранения, поэтому новые слова
    можно добавлять без изменения main.py. Если файл отсутствует или повреждён,
    поиск продолжит работать только по исходному запросу.
    """
    try:
        mtime = SYNONYMS_FILE.stat().st_mtime
    except OSError:
        return {"families": {}, "locations": {}, "templates": []}

    if _SYNONYM_CACHE["data"] is not None and _SYNONYM_CACHE["mtime"] == mtime:
        return _SYNONYM_CACHE["data"]  # type: ignore[return-value]

    try:
        payload = json.loads(SYNONYMS_FILE.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("корень словаря должен быть объектом")
    except Exception as error:
        logger.warning("Не удалось загрузить synonyms.json: %s", error)
        payload = {"families": {}, "locations": {}, "templates": []}

    _SYNONYM_CACHE["mtime"] = mtime
    _SYNONYM_CACHE["data"] = payload
    return payload


def get_morph_analyzers() -> list[object]:
    """Лениво создаёт русско-украинские морфологические анализаторы."""
    global _MORPH_ANALYZERS
    if _MORPH_ANALYZERS is not None:
        return _MORPH_ANALYZERS

    analyzers: list[object] = []
    if pymorphy3 is not None:
        for language in ("ru", "uk"):
            try:
                analyzers.append(pymorphy3.MorphAnalyzer(lang=language))
            except Exception as error:
                logger.info("Морфология %s недоступна: %s", language, error)
    _MORPH_ANALYZERS = analyzers
    return analyzers


def morphological_word_variants(word: str, limit: int = 8) -> list[str]:
    """Возвращает полезные формы слова, не превращая запрос в тысячи строк."""
    cleaned = word.strip(".,:;!?()[]{}\"'«»").casefold()
    if len(cleaned) < 4 or not re.search(r"[а-яёіїєґ]", cleaned, re.IGNORECASE):
        return []

    variants: list[str] = []
    seen: set[str] = {normalize_search_text(cleaned)}
    useful_grammemes = (
        {"nomn", "sing"}, {"nomn", "plur"},
        {"gent", "sing"}, {"gent", "plur"},
    )

    for analyzer in get_morph_analyzers():
        try:
            parses = analyzer.parse(cleaned)[:2]
        except Exception:
            continue
        for parsed in parses:
            normal = str(getattr(parsed, "normal_form", "") or "")
            if normal and normalize_search_text(normal) not in seen:
                seen.add(normalize_search_text(normal))
                variants.append(normal)
            for grammemes in useful_grammemes:
                try:
                    inflected = parsed.inflect(grammemes)
                except Exception:
                    inflected = None
                candidate = str(getattr(inflected, "word", "") or "")
                key = normalize_search_text(candidate)
                if candidate and key not in seen:
                    seen.add(key)
                    variants.append(candidate)
                if len(variants) >= limit:
                    return variants
    return variants


def _query_cap_for_level(level: int, target_limit: int | None = None) -> int:
    target = current_search_limit() if target_limit is None else max(1, int(target_limit))
    if level <= 0:
        return 10
    if level == 1:
        return min(70, max(35, target))
    if level == 2:
        return min(140, max(80, target * 2))
    return min(220, max(140, target * 3))


def build_search_queries(
    raw_query: str,
    *,
    level_override: int | None = None,
    target_limit_override: int | None = None,
    query_cap_override: int | None = None,
) -> list[str]:
    """Строит большой набор тематических запросов.

    Источники расширения:
    1. редактируемые многоязычные семьи из synonyms.json;
    2. варианты написания городов и стран;
    3. поисковые шаблоны «чат», «группа», «сообщество» и т. п.;
    4. формы русских и украинских слов через pymorphy3 в максимальном режиме.

    Количество запросов ограничено, чтобы один поиск не создавал бесконечный
    поток API-вызовов. Дубли удаляются до обращения к Telegram.
    """
    parts = [
        part.strip()
        for part in re.split(r"[,;\n]+", raw_query)
        if part.strip()
    ]
    if not parts:
        return []

    level = (
        current_synonym_level()
        if level_override is None
        else min(3, max(0, int(level_override)))
    )
    dictionary = load_synonym_dictionary()
    families_raw = dictionary.get("families", {})
    locations_raw = dictionary.get("locations", {})
    templates_raw = dictionary.get("templates", [])

    families: list[list[str]] = []
    if isinstance(families_raw, dict):
        for values in families_raw.values():
            if isinstance(values, list):
                family = [str(item).strip() for item in values if str(item).strip()]
                if family:
                    families.append(family)

    location_variants: dict[str, list[str]] = {}
    if isinstance(locations_raw, dict):
        for key, values in locations_raw.items():
            if isinstance(values, list):
                location_variants[normalize_search_text(str(key))] = [
                    str(item).strip() for item in values if str(item).strip()
                ]

    templates = [
        str(item) for item in templates_raw
        if isinstance(item, str) and "{term}" in item
    ]

    expanded: list[str] = []
    seen: set[str] = set()
    cap = (
        max(1, int(query_cap_override))
        if query_cap_override is not None
        else _query_cap_for_level(level, target_limit_override)
    )

    def add(value: str) -> bool:
        normalized = " ".join(value.split()).strip()
        key = normalize_search_text(normalized)
        if not normalized or key in seen:
            return False
        seen.add(key)
        expanded.append(normalized)
        return len(expanded) >= cap

    def replace_ci(value: str, source: str, replacement: str) -> str:
        return re.sub(re.escape(source), replacement, value, flags=re.IGNORECASE)

    for part in parts:
        if add(part):
            break
        if level <= 0:
            continue

        lowered = normalize_search_text(part)
        matched: list[tuple[str, list[str]]] = []
        for family in families:
            family_matches = [
                term for term in family
                if normalize_search_text(term) in lowered
            ]
            if family_matches:
                source = max(family_matches, key=len)
                matched.append((source, family))

        # Сначала независимые замены внутри исходной фразы.
        for source, family in matched:
            for related in family:
                if add(replace_ci(part, source, related)):
                    break
            if len(expanded) >= cap:
                break

        # В широком и максимальном режиме комбинируем две смысловые семьи.
        # Например: «удалённая работа» -> «remote jobs», «онлайн вакансии».
        if level >= 2 and len(matched) >= 2 and len(expanded) < cap:
            (source_a, family_a), (source_b, family_b) = matched[:2]
            for related_a in family_a[:18]:
                first = replace_ci(part, source_a, related_a)
                for related_b in family_b[:18]:
                    if add(replace_ci(first, source_b, related_b)):
                        break
                if len(expanded) >= cap:
                    break

        # Для точного короткого термина добавляем самостоятельные варианты.
        for source, family in matched:
            if normalize_search_text(source) == lowered:
                for related in family:
                    if add(related):
                        break
            if len(expanded) >= cap:
                break

        # Поисковые форматы хорошо находят группы, где в названии есть
        # «чат», «комьюнити», «объявления», «telegram» и т. п.
        if level >= 2 and len(expanded) < cap:
            template_terms = [part]
            for _, family in matched[:2]:
                template_terms.extend(family[:30])
            for term in template_terms:
                for template in templates:
                    if add(template.format(term=term)):
                        break
                if len(expanded) >= cap:
                    break

        # Варианты географии: Киев/Київ/Kyiv/Kiev и аналогично для других мест.
        if level >= 1 and len(expanded) < cap:
            snapshot = list(expanded)
            for location, variants in location_variants.items():
                if location not in lowered:
                    continue
                for current_query in snapshot:
                    current_normalized = normalize_search_text(current_query)
                    if location not in current_normalized:
                        continue
                    for variant in variants:
                        if add(replace_ci(current_query, location, variant)):
                            break
                    if len(expanded) >= cap:
                        break
                if len(expanded) >= cap:
                    break

        # Морфология добавляет «вакансия/вакансии/вакансий»,
        # «работа/работы» и другие формы, отсутствующие в ручном словаре.
        if level >= 3 and len(expanded) < cap:
            tokens = re.findall(r"[A-Za-zА-Яа-яЁёІіЇїЄєҐґ'-]+", part)
            for token in tokens[:6]:
                for variant in morphological_word_variants(token):
                    if add(replace_ci(part, token, variant)):
                        break
                if len(expanded) >= cap:
                    break

    learned_terms = smart_learned_terms_for_query(raw_query, limit=4)
    if learned_terms:
        # Не увеличиваем общий лимит Telegram-запросов: обученные варианты
        # заменяют часть хвоста, а не добавляются сверх cap.
        reserve = min(len(learned_terms), 4)
        base_expanded = expanded[: max(1, cap - reserve)]
        learned_queries: list[str] = []
        existing_keys = {normalize_search_text(item) for item in base_expanded}
        for term in learned_terms:
            candidate = f"{parts[0]} {term}".strip()
            key = normalize_search_text(candidate)
            if key and key not in existing_keys:
                existing_keys.add(key)
                learned_queries.append(candidate)
        expanded = [*base_expanded, *learned_queries]

    return expanded[:cap]




def relevance_score(
    expression: SearchExpression,
    *,
    title: str,
    username: str,
    about: str,
    source_query: str,
    verified: bool,
    participants_count: int,
) -> int:
    title_n = normalize_search_text(title)
    username_n = normalize_search_text(username)
    about_n = normalize_search_text(about)
    full_n = f"{title_n} {username_n} {about_n}"
    message_source = source_query.startswith("message:")
    source_value = (
        source_query.split(":", 1)[1]
        if message_source
        else source_query
    )
    source_n = normalize_search_text(source_value)

    for excluded in expression.excluded_terms:
        if normalize_search_text(excluded) in full_n:
            return -1

    for phrase in expression.exact_phrases:
        phrase_n = normalize_search_text(phrase)
        if phrase_n not in full_n and phrase_n not in source_n:
            return -1

    score = 0
    base_n = normalize_search_text(expression.base_query)
    if base_n:
        if base_n == title_n:
            score += 45
        elif base_n in title_n:
            score += 28
        elif base_n in username_n:
            score += 18
        elif base_n in about_n:
            score += 8

    for phrase in expression.exact_phrases:
        phrase_n = normalize_search_text(phrase)
        if phrase_n in title_n:
            score += 35
        elif phrase_n in username_n:
            score += 22
        elif phrase_n in about_n:
            score += 14

    for term in expression.positive_terms:
        term_n = normalize_search_text(term)
        if term_n in title_n:
            score += 12
        elif term_n in username_n:
            score += 8
        elif term_n in about_n:
            score += 3

    if source_n:
        if source_n in title_n:
            score += 12
        elif source_n in username_n:
            score += 8
        elif source_n in about_n:
            score += 3

    # Для глобального поиска сам факт найденного сообщения является
    # доказательством релевантности. Раньше префикс ``message:`` попадал в
    # сравнение целиком, поэтому практически все такие группы получали 0 и
    # отбрасывались, даже когда нужная фраза была в сообщении.
    if message_source and source_n:
        score += 18

    if verified:
        score += 4
    if participants_count >= 100000:
        score += 4
    elif participants_count >= 10000:
        score += 3
    elif participants_count >= 1000:
        score += 2

    return score


async def fetch_public_group_metadata(
    chat: tg_types.Channel,
) -> tuple[str, int]:
    about = ""
    participants_count = int(getattr(chat, "participants_count", 0) or 0)
    try:
        full = await user_client(
            tg_functions.channels.GetFullChannelRequest(channel=chat)
        )
        about = str(getattr(full.full_chat, "about", "") or "")
        participants_count = int(
            getattr(full.full_chat, "participants_count", participants_count)
            or participants_count
            or 0
        )
    except tg_errors.FloodWaitError:
        raise
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        # Название и username всё равно позволяют сохранить результат.
        pass
    return about, participants_count


def _parse_activity_time(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except ValueError:
        return None


def local_group_quality_reason(
    *,
    participants_count: int,
    last_activity_at: str = "",
) -> str | None:
    if not QUALITY_FILTER_ENABLED:
        return None

    participants = max(0, int(participants_count or 0))
    if 0 < participants < DEFAULT_MIN_GROUP_MEMBERS:
        return (
            f"меньше {DEFAULT_MIN_GROUP_MEMBERS} участников "
            f"({participants})"
        )

    last_activity = _parse_activity_time(last_activity_at)
    if last_activity is not None:
        age = datetime.now(timezone.utc) - last_activity
        if age > timedelta(days=DEFAULT_MAX_GROUP_INACTIVE_DAYS):
            return (
                "нет свежей активности больше "
                f"{DEFAULT_MAX_GROUP_INACTIVE_DAYS} дней"
            )

    return None


async def inspect_public_group_quality(
    entity: tg_types.Channel,
    *,
    participants_count: int = 0,
    metadata_checked: bool = False,
    activity_hint_at: str = "",
) -> tuple[bool, str, int, str]:
    """Проверяет ликвидность группы до сохранения/вступления.

    Возвращает:
    (подходит, причина, участников, ISO последней активности).

    FloodWait всегда пробрасывается наверх. Обычная временная RPC-ошибка
    проверки активности не превращает группу в "плохую": её можно перепроверить
    позже на этапе очереди.
    """
    participants = max(0, int(participants_count or 0))

    # Настоящее отключение: не запрашиваем историю, не проверяем участников
    # и не создаём новые статусы SKIPPED_LOW_QUALITY.
    if not QUALITY_FILTER_ENABLED:
        hinted_activity = _parse_activity_time(activity_hint_at)
        return (
            True,
            "",
            participants,
            (
                hinted_activity.isoformat(timespec="seconds")
                if hinted_activity is not None
                else ""
            ),
        )

    if participants <= 0 and not metadata_checked:
        _about, participants = await fetch_public_group_metadata(entity)

    if participants <= 0:
        return (
            False,
            "не удалось подтвердить количество участников",
            participants,
            "",
        )

    if participants < DEFAULT_MIN_GROUP_MEMBERS:
        return (
            False,
            f"меньше {DEFAULT_MIN_GROUP_MEMBERS} участников ({participants})",
            participants,
            "",
        )

    # Глобальный поиск уже вернул конкретное сообщение и его дату. Используем
    # это как подтверждение активности и не делаем второй запрос истории.
    hinted_activity = _parse_activity_time(activity_hint_at)
    if hinted_activity is not None:
        age = datetime.now(timezone.utc) - hinted_activity
        hinted_at = hinted_activity.isoformat(timespec="seconds")
        if age > timedelta(days=DEFAULT_MAX_GROUP_INACTIVE_DAYS):
            days = max(1, int(age.total_seconds() // 86400))
            return (
                False,
                f"найденное сообщение было {days} дн. назад",
                participants,
                hinted_at,
            )
        return True, "", participants, hinted_at

    try:
        recent = await user_client.get_messages(
            entity,
            limit=GROUP_ACTIVITY_SCAN_LIMIT,
        )
    except tg_errors.FloodWaitError:
        raise
    except (
        tg_errors.ChannelPrivateError,
        tg_errors.ChatAdminRequiredError,
    ):
        return False, "история сообщений недоступна", participants, ""
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        # Не считаем временную RPC-ошибку доказательством неактивности.
        return True, "", participants, ""
    except Exception as error:
        if is_session_loss_error(error):
            raise
        return True, "", participants, ""

    real_messages = [
        item
        for item in list(recent or [])
        if isinstance(item, tg_types.Message)
    ]
    if not real_messages:
        return False, "в группе нет сообщений", participants, ""

    dated = [
        item.date
        for item in real_messages
        if isinstance(getattr(item, "date", None), datetime)
    ]
    if not dated:
        return True, "", participants, ""

    last_activity = max(dated).astimezone(timezone.utc)
    age = datetime.now(timezone.utc) - last_activity
    last_activity_at = last_activity.isoformat(timespec="seconds")

    if age > timedelta(days=DEFAULT_MAX_GROUP_INACTIVE_DAYS):
        days = max(1, int(age.total_seconds() // 86400))
        return (
            False,
            f"последняя активность была {days} дн. назад",
            participants,
            last_activity_at,
        )

    return True, "", participants, last_activity_at


def update_group_quality_metadata(
    group_id: int,
    *,
    participants_count: int,
    last_activity_at: str = "",
) -> None:
    connection.execute(
        """
        UPDATE groups
        SET participants_count = CASE
                WHEN ? > 0 THEN ?
                ELSE participants_count
            END,
            last_activity_at = CASE
                WHEN ? <> '' THEN ?
                ELSE last_activity_at
            END,
            updated_at = ?
        WHERE id = ?
        """,
        (
            int(participants_count),
            int(participants_count),
            str(last_activity_at),
            str(last_activity_at),
            utc_now(),
            int(group_id),
        ),
    )
    connection.commit()


def _catalog_rows_for_expression_core(
    expression: SearchExpression,
    limit: int = 1000,
    *,
    country_code: str = "",
) -> list[sqlite3.Row]:
    country = str(country_code).upper().strip()
    rows = connection.execute(
        """
        SELECT * FROM groups AS g
        WHERE g.username IS NOT NULL
          AND (
                ? = ''
                OR g.country_code = ?
                OR EXISTS (
                    SELECT 1
                    FROM group_country_hits AS h
                    WHERE h.group_id = g.id
                      AND h.country_code = ?
                )
          )
        ORDER BY g.updated_at DESC
        LIMIT ?
        """,
        (country, country, country, limit),
    ).fetchall()

    matched: list[tuple[int, sqlite3.Row]] = []
    for row in rows:
        if (
            QUALITY_FILTER_ENABLED
            and str(row["status"]) == "SKIPPED_LOW_QUALITY"
        ):
            continue
        quality_reason = local_group_quality_reason(
            participants_count=int(row["participants_count"] or 0),
            last_activity_at=str(row["last_activity_at"] or ""),
        )
        if quality_reason is not None:
            continue

        score = relevance_score(
            expression,
            title=str(row["title"] or ""),
            username=str(row["username"] or ""),
            about=str(row["about"] or ""),
            source_query=str(row["source_query"] or ""),
            verified=bool(row["verified"]),
            participants_count=int(row["participants_count"] or 0),
        )
        if score > 0:
            matched.append((score, row))

    matched.sort(
        key=lambda item: (
            item[0],
            int(item[1]["participants_count"] or 0),
        ),
        reverse=True,
    )
    return [row for _, row in matched]


async def search_public_groups(
    query: str,
    folder: str,
    *,
    target_limit_override: int | None = None,
    synonym_level_override: int | None = None,
    query_cap_override: int | None = None,
    candidate_limit_override: int | None = None,
    per_request_limit_override: int | None = None,
    include_global_messages: bool = True,
    global_query_limit_override: int = 1,
    global_message_limit_override: int = 50,
    country_code_override: str = "",
) -> tuple[
    list[PublicGroupSearchResult],
    list[str],
    SearchDiagnostics,
]:
    diagnostics = SearchDiagnostics()
    target_limit = (
        max(1, int(current_search_limit()))
        if target_limit_override is None
        else max(1, int(target_limit_override))
    )
    expression = parse_search_expression(query)
    if not expression.base_query:
        return [], [], diagnostics

    search_queries = build_search_queries(
        expression.base_query,
        level_override=synonym_level_override,
        target_limit_override=target_limit,
        query_cap_override=query_cap_override,
    )
    if not search_queries:
        return [], [], diagnostics

    # Сначала используем собственный накопленный каталог. Это ключевое
    # отличие от прежней версии: уже найденные группы остаются доступными
    # для будущего поиска по названию, username и сохранённому описанию.
    result_by_telegram_id: dict[int, PublicGroupSearchResult] = {}
    country_code = str(country_code_override).upper().strip()
    for row in catalog_rows_for_expression(
        expression,
        country_code=country_code,
    ):
        if str(row["status"]) in ACTIVE_OR_ADDED_STATUSES:
            continue
        telegram_id = int(row["telegram_id"])
        row_id = int(row["id"])
        # Группа, найденная из каталога, должна получить папку текущего
        # запроса, а не старую техническую метку «Каталог»/«Импорт».
        update_group_folder(row_id, folder)
        result_by_telegram_id[telegram_id] = PublicGroupSearchResult(
            row_id=row_id,
            telegram_id=telegram_id,
            title=str(row["title"]),
            username=str(row["username"]),
            participants_count=int(row["participants_count"] or 0),
            verified=bool(row["verified"]),
            relevance=int(row["relevance"] or 0),
        )
        diagnostics.catalog_matches += 1
        if len(result_by_telegram_id) >= target_limit:
            break

    candidate_chats: dict[
        int,
        tuple[tg_types.Channel, str, str],
    ] = {}
    # Каналы не являются конечной целью, но служат источниками групп. Их
    # сообщения, описание и связанное обсуждение сканируются ниже в этом же
    # поисковом цикле. Раньше такие результаты сразу попадали в «не группы» и
    # полезные t.me-ссылки терялись.
    discovery_channels: dict[
        int,
        tuple[tg_types.Channel, str],
    ] = {}
    candidate_limit = (
        max(target_limit * 3, 80)
        if candidate_limit_override is None
        else max(target_limit, int(candidate_limit_override))
    )
    per_request_limit = (
        min(100, max(30, target_limit))
        if per_request_limit_override is None
        else min(100, max(1, int(per_request_limit_override)))
    )

    # Оставляем часть кандидатов для поиска по сообщениям. Раньше обычная
    # contacts.SearchRequest заполняла весь лимит первой повторяющейся выдачей,
    # и до широкого источника выполнение фактически не доходило.
    message_reserve = (
        max(5, candidate_limit // 3)
        if include_global_messages
        else 0
    )
    contacts_candidate_limit = max(
        1,
        candidate_limit - message_reserve,
    )

    stagnant_contacts_requests = 0
    for search_query in search_queries:
        if len(candidate_chats) >= contacts_candidate_limit:
            break

        candidates_before_request = len(candidate_chats)
        diagnostics.contacts_requests += 1
        result = await user_client(
            tg_functions.contacts.SearchRequest(
                q=search_query,
                limit=per_request_limit,
            )
        )

        for chat in result.chats:
            diagnostics.contacts_raw += 1
            if not isinstance(chat, tg_types.Channel):
                diagnostics.rejected_not_group += 1
                continue
            if not getattr(chat, "username", None):
                diagnostics.rejected_not_public += 1
                continue
            if bool(getattr(chat, "scam", False)) or bool(getattr(chat, "fake", False)):
                diagnostics.rejected_flagged += 1
                continue

            if not getattr(chat, "megagroup", False):
                if bool(getattr(chat, "broadcast", False)):
                    discovery_channels.setdefault(
                        int(chat.id),
                        (chat, search_query),
                    )
                else:
                    diagnostics.rejected_not_group += 1
                continue
            if getattr(chat, "gigagroup", False):
                diagnostics.rejected_not_group += 1
                continue

            telegram_id = int(chat.id)
            if telegram_id in candidate_chats:
                diagnostics.duplicate_candidates += 1
            else:
                candidate_chats[telegram_id] = (chat, search_query, "")
            if len(candidate_chats) >= contacts_candidate_limit:
                break

        if len(candidate_chats) == candidates_before_request:
            stagnant_contacts_requests += 1
        else:
            stagnant_contacts_requests = 0

        # Три подряд полностью повторившиеся выдачи означают, что следующие
        # близкие варианты почти наверняка снова вернут тот же набор. Вместо
        # бессмысленных запросов переходим к поиску по сообщениям.
        if stagnant_contacts_requests >= 3:
            break

        if len(candidate_chats) < contacts_candidate_limit:
            await asyncio.sleep(0.5)

    # Дополнительно ищем сообщения с этими словами и сохраняем публичные
    # группы, в которых они были опубликованы. Это помогает найти чаты,
    # название которых не содержит сам запрос.
    if include_global_messages:
        await add_global_message_candidates(
            search_queries,
            candidate_chats,
            candidate_limit,
            discovery_channels=discovery_channels,
            query_limit=global_query_limit_override,
            per_query_limit=global_message_limit_override,
            country_code=country_code,
            diagnostics=diagnostics,
        )

    diagnostics.unique_candidates = len(candidate_chats)

    # Загружаем описания публичных групп. Это даёт возможность применять
    # точные фразы, исключения и более качественную сортировку.
    for index, (
        telegram_id,
        (chat, source_query, activity_hint_at),
    ) in enumerate(
        candidate_chats.items(),
        start=1,
    ):
        existing_row = get_group_by_telegram_id(telegram_id)
        if existing_row is not None and str(existing_row["status"]) in ACTIVE_OR_ADDED_STATUSES:
            diagnostics.skipped_active += 1
            continue

        if telegram_id in result_by_telegram_id:
            diagnostics.skipped_catalog += 1
            continue

        if existing_row is not None:
            known_quality_reason = local_group_quality_reason(
                participants_count=int(existing_row["participants_count"] or 0),
                last_activity_at=str(existing_row["last_activity_at"] or ""),
            )
            if (
                str(existing_row["status"]) == "SKIPPED_LOW_QUALITY"
                and known_quality_reason is not None
            ):
                diagnostics.rejected_quality += 1
                continue

        about, participants_count = await fetch_public_group_metadata(chat)
        try:
            chat.participants_count = participants_count
        except Exception:
            pass

        score = relevance_score(
            expression,
            title=chat.title or "Без названия",
            username=chat.username or "",
            about=about,
            source_query=source_query,
            verified=bool(getattr(chat, "verified", False)),
            participants_count=participants_count,
        )
        if score <= 0:
            diagnostics.rejected_irrelevant += 1
            continue

        quality_ok, quality_reason, participants_count, last_activity_at = (
            await inspect_public_group_quality(
                chat,
                participants_count=participants_count,
                metadata_checked=True,
                activity_hint_at=activity_hint_at,
            )
        )
        if not quality_ok:
            diagnostics.rejected_quality += 1
            # Если такая группа уже была в старом каталоге, запоминаем причину,
            # чтобы она больше не возвращалась в активную обработку.
            if existing_row is not None:
                update_group_status(
                    int(existing_row["id"]),
                    "SKIPPED_LOW_QUALITY",
                    f"Низкое качество: {quality_reason}",
                )
                update_group_quality_metadata(
                    int(existing_row["id"]),
                    participants_count=participants_count,
                    last_activity_at=last_activity_at,
                )
            continue

        # Повторно проверяем существование непосредственно перед UPSERT: пока
        # выполнялись сетевые запросы, другой account worker мог сохранить ту
        # же группу. Так глобальная статистика не завышает «новые».
        globally_new = get_group_by_telegram_id(telegram_id) is None
        row_id = save_search_result(
            chat,
            folder,
            about=about,
            source_query=source_query,
            relevance=score,
            participants_count=participants_count,
            country_code=country_code,
            last_activity_at=last_activity_at,
        )
        if globally_new:
            diagnostics.global_new_ids.append(row_id)
        if country_code and record_group_country_hit(
            row_id,
            country_code,
            account_id=current_account_id(),
        ):
            diagnostics.country_new_ids.append(row_id)
        result_by_telegram_id[telegram_id] = PublicGroupSearchResult(
            row_id=row_id,
            telegram_id=telegram_id,
            title=chat.title or "Без названия",
            username=chat.username or "",
            participants_count=participants_count,
            verified=bool(getattr(chat, "verified", False)),
            relevance=score,
        )
        diagnostics.accepted_telegram += 1

        # Не создаём слишком плотный поток служебных запросов метаданных.
        if index % 10 == 0:
            await asyncio.sleep(0.5)

    results = list(result_by_telegram_id.values())
    diagnostics.accepted_total = len(results)
    results.sort(
        key=lambda item: (
            item.relevance,
            item.participants_count,
            item.verified,
        ),
        reverse=True,
    )
    final_results = results[:target_limit]
    try:
        learn_from_search_results(query, final_results)
        smart_record_success(
            "search",
            amount=len(final_results),
            details=f"Запрос «{query}»: найдено {len(final_results)}",
        )
    except Exception:
        logger.debug("Не удалось обновить Smart Learning поиска", exc_info=True)
    return final_results, search_queries, diagnostics


# ============================================================
# НАПОЛНЕНИЕ И ЭКСПОРТ КАТАЛОГА
# ============================================================

PUBLIC_USERNAME_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/(?:s/)?([A-Za-z0-9_]{5,})"
    r"|(?<![\w@])@([A-Za-z0-9_]{5,})",
    re.IGNORECASE,
)

CHATLIST_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/addlist/([A-Za-z0-9_-]+)"
    r"|tg://addlist\?slug=([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)








def extract_public_usernames(value: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in PUBLIC_USERNAME_RE.finditer(value or ""):
        username = (match.group(1) or match.group(2) or "").strip().lower()
        if not username or username in seen:
            continue
        if username in {"joinchat", "addlist", "share", "addstickers", "proxy"}:
            continue
        seen.add(username)
        found.append(username)
    return found


def is_public_megagroup(entity: object) -> bool:
    return bool(
        isinstance(entity, tg_types.Channel)
        and getattr(entity, "megagroup", False)
        and not getattr(entity, "gigagroup", False)
        and getattr(entity, "username", None)
        and not getattr(entity, "scam", False)
        and not getattr(entity, "fake", False)
    )


async def save_entity_to_catalog(
    entity: tg_types.Channel,
    *,
    folder: str = "Каталог",
    source_query: str = "",
    country_code: str = "",
) -> int | None:
    """Сохраняет только группы, прошедшие фильтр качества."""
    about, participants_count = await fetch_public_group_metadata(entity)

    quality_ok, quality_reason, participants_count, last_activity_at = (
        await inspect_public_group_quality(
            entity,
            participants_count=participants_count,
            metadata_checked=True,
        )
    )
    if not quality_ok:
        existing = get_group_by_telegram_id(int(entity.id))
        if existing is not None:
            update_group_quality_metadata(
                int(existing["id"]),
                participants_count=participants_count,
                last_activity_at=last_activity_at,
            )
            if str(existing["status"]) not in {"FOLDERED", "JOINED_NO_FOLDER"}:
                update_group_status(
                    int(existing["id"]),
                    "SKIPPED_LOW_QUALITY",
                    f"Низкое качество: {quality_reason}",
                )
        return None

    return save_search_result(
        entity,
        folder,
        about=about,
        source_query=source_query,
        relevance=1,
        participants_count=participants_count,
        country_code=country_code,
        last_activity_at=last_activity_at,
    )


def _smart_index_peer_dump(peer: object) -> dict[str, object] | None:
    if isinstance(peer, tg_types.InputPeerChannel):
        return {
            "kind": "channel",
            "id": int(peer.channel_id),
            "access_hash": int(peer.access_hash),
        }
    if isinstance(peer, tg_types.InputPeerUser):
        return {
            "kind": "user",
            "id": int(peer.user_id),
            "access_hash": int(peer.access_hash),
        }
    if isinstance(peer, tg_types.InputPeerChat):
        return {"kind": "chat", "id": int(peer.chat_id)}
    return None


def _smart_index_peer_load(payload: object) -> object | None:
    if not isinstance(payload, dict):
        return None
    kind = str(payload.get("kind", ""))
    try:
        peer_id = int(payload.get("id", 0) or 0)
        if kind == "channel":
            return tg_types.InputPeerChannel(
                channel_id=peer_id,
                access_hash=int(payload.get("access_hash", 0) or 0),
            )
        if kind == "user":
            return tg_types.InputPeerUser(
                user_id=peer_id,
                access_hash=int(payload.get("access_hash", 0) or 0),
            )
        if kind == "chat":
            return tg_types.InputPeerChat(chat_id=peer_id)
    except (TypeError, ValueError):
        return None
    return None


def smart_index_cursor() -> dict[str, object] | None:
    raw = ui_state_get("smart_index_cursor", "")
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def smart_index_reset_cursor() -> None:
    ui_state_set("smart_index_cursor", "")
    ui_state_set("smart_index_cycle_scanned", 0)
    ui_state_set("smart_index_cycle_indexed", 0)


def smart_index_cycle_counts() -> tuple[int, int]:
    try:
        scanned = max(0, int(ui_state_get("smart_index_cycle_scanned", "0")))
    except ValueError:
        scanned = 0
    try:
        indexed = max(0, int(ui_state_get("smart_index_cycle_indexed", "0")))
    except ValueError:
        indexed = 0
    return scanned, indexed




async def index_account_dialogs_batch_to_catalog(
    batch_size: int,
) -> tuple[int, int, int, bool]:
    """Индексирует небольшой пакет диалогов и сохраняет точку продолжения.

    Возвращает (просмотрено, сохранено, пропущено, цикл_завершён).
    Серверный FloodWait пробрасывается наверх без попыток его обойти.
    """
    batch_size = max(1, min(50, int(batch_size)))
    cursor = smart_index_cursor()

    async def collect(active_cursor: dict[str, object] | None) -> list[object]:
        kwargs: dict[str, object] = {"limit": batch_size}
        if active_cursor:
            offset_date = _smart_parse_dt(str(active_cursor.get("offset_date", "") or ""))
            offset_id = int(active_cursor.get("offset_id", 0) or 0)
            offset_peer = _smart_index_peer_load(active_cursor.get("peer"))
            if offset_date is not None:
                kwargs["offset_date"] = offset_date
            if offset_id > 0:
                kwargs["offset_id"] = offset_id
            if offset_peer is not None:
                kwargs["offset_peer"] = offset_peer

        result: list[object] = []
        async for dialog in user_client.iter_dialogs(**kwargs):
            result.append(dialog)
        return result

    try:
        dialogs = await collect(cursor)
    except tg_errors.FloodWaitError:
        raise
    except tg_errors.RPCError:
        raise
    except Exception:
        # Если Telegram/Telethon больше не принимает сохранённый offset,
        # сбрасываем только курсор и начинаем новый цикл, не ломая Smart Core.
        if cursor is None:
            raise
        logger.info("Курсор автоиндексации устарел, начинаю новый цикл")
        smart_index_reset_cursor()
        dialogs = await collect(None)

    scanned = indexed = skipped = 0
    for dialog in dialogs:
        scanned += 1
        entity = getattr(dialog, "entity", None)
        if not is_public_megagroup(entity):
            skipped += 1
            continue

        existing = get_group_by_telegram_id(int(entity.id))
        if existing is not None and str(existing["status"]) in ACTIVE_OR_ADDED_STATUSES:
            # Не меняем служебную папку уже активной/добавленной группы.
            skipped += 1
            continue

        saved_id = await save_entity_to_catalog(
            entity,
            folder="Мои чаты",
            source_query="smart_index_batch",
        )
        if saved_id is None:
            skipped += 1
            continue
        indexed += 1

    cycle_scanned, cycle_indexed = smart_index_cycle_counts()
    cycle_scanned += scanned
    cycle_indexed += indexed
    ui_state_set("smart_index_cycle_scanned", cycle_scanned)
    ui_state_set("smart_index_cycle_indexed", cycle_indexed)

    cycle_complete = len(dialogs) < batch_size
    if not dialogs:
        cycle_complete = True

    if cycle_complete:
        ui_state_set(
            "smart_index_last_cycle",
            json.dumps(
                {
                    "scanned": cycle_scanned,
                    "indexed": cycle_indexed,
                    "finished_at": utc_now(),
                },
                ensure_ascii=False,
            ),
        )
        smart_index_reset_cursor()
        return scanned, indexed, skipped, True

    last_dialog = dialogs[-1]
    last_entity = getattr(last_dialog, "entity", None)
    last_message = getattr(last_dialog, "message", None)
    last_date = getattr(last_dialog, "date", None)
    if last_date is None and last_message is not None:
        last_date = getattr(last_message, "date", None)
    offset_id = int(getattr(last_message, "id", 0) or 0)

    input_peer = None
    if last_entity is not None:
        try:
            input_peer = await user_client.get_input_entity(last_entity)
        except Exception as error:
            if is_session_loss_error(error):
                raise
            input_peer = None
    peer_payload = _smart_index_peer_dump(input_peer)

    if isinstance(last_date, datetime) and offset_id > 0 and peer_payload is not None:
        ui_state_set(
            "smart_index_cursor",
            json.dumps(
                {
                    "offset_date": last_date.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    "offset_id": offset_id,
                    "peer": peer_payload,
                },
                ensure_ascii=False,
            ),
        )
    else:
        # Курсор нельзя надёжно сохранить: следующий пакет начнёт новый цикл.
        smart_index_reset_cursor()
        cycle_complete = True

    return scanned, indexed, skipped, cycle_complete








def link_discovery_resume_at() -> datetime | None:
    raw = ui_state_get("link_discovery_resume_at", "")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def set_link_discovery_resume_after(seconds: int) -> datetime:
    resume_at = datetime.now(timezone.utc) + timedelta(seconds=max(1, int(seconds)))
    ui_state_set("link_discovery_resume_at", resume_at.isoformat(timespec="seconds"))
    resume_at = set_account_global_floodwait_after(seconds)
    try:
        smart_record_floodwait("links", seconds)
    except Exception:
        logger.debug("Не удалось записать FloodWait связей в Smart Core", exc_info=True)
    return resume_at


def clear_link_discovery_resume_at() -> None:
    ui_state_set("link_discovery_resume_at", "")


def _seed_catalog_link_queue_core(
    source_limit: int = 500,
) -> tuple[int, int, int]:
    """Локально извлекает ссылки из описаний, не обращаясь к Telegram API."""
    rows = connection.execute(
        """
        SELECT id, username, about
        FROM groups
        WHERE about <> ''
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (max(1, int(source_limit)),),
    ).fetchall()

    discovered = 0
    inserted = 0
    now = utc_now()
    for row in rows:
        source_username = str(row["username"] or "")
        for username in extract_public_usernames(str(row["about"] or "")):
            if username == source_username.lower():
                continue
            discovered += 1
            before = connection.total_changes
            connection.execute(
                """
                INSERT OR IGNORE INTO catalog_link_queue (
                    username, source_username, status, attempts,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, 'PENDING', 0, '', ?, ?)
                """,
                (username, source_username, now, now),
            )
            if connection.total_changes > before:
                inserted += 1
    connection.commit()
    return len(rows), discovered, inserted














def _set_link_runtime_next_at(value: datetime | None) -> None:
    link_runtime_state["next_at"] = (
        value.isoformat(timespec="seconds") if value is not None else ""
    )








async def refresh_link_screen_if_open(
    chat_id: int,
    *,
    notice: str = "",
) -> None:
    """Browser-only build: link progress is exposed through Web Panel."""
    return None






async def process_catalog_link_item(row: sqlite3.Row) -> str:
    """Обрабатывает ровно один username и делает не больше одного API lookup."""
    item_id = int(row["id"])
    username = str(row["username"] or "").lower()
    source_username = str(row["source_username"] or "")
    source_country_row = connection.execute(
        """
        SELECT country_code
        FROM groups
        WHERE lower(username) = lower(?)
        LIMIT 1
        """,
        (source_username,),
    ).fetchone()
    source_country_code = (
        str(source_country_row["country_code"] or "").upper()
        if source_country_row is not None
        else ""
    )
    update_catalog_link_item(item_id, "PROCESSING", increment_attempts=True)

    # Уже известная группа не требует повторного обращения к Telegram.
    existing = connection.execute(
        "SELECT id FROM groups WHERE lower(username) = lower(?) LIMIT 1",
        (username,),
    ).fetchone()
    if existing is not None:
        if current_account_id() > 0:
            _ensure_account_group_state(int(existing["id"]), "Связанные")
        update_catalog_link_item(item_id, "IMPORTED")
        smart_record_link_source_result(source_username, "IMPORTED_CACHED")
        return "IMPORTED_CACHED"

    try:
        entity = await user_client.get_entity(username)
        if not is_public_megagroup(entity):
            update_catalog_link_item(item_id, "SKIPPED", error="не публичная супергруппа")
            smart_record_link_source_result(source_username, "SKIPPED")
            return "SKIPPED"

        saved_id = await save_entity_to_catalog(
            entity,
            folder="Связанные",
            source_query=f"linked_from:@{source_username}",
            country_code=source_country_code,
        )
        if saved_id is None:
            update_catalog_link_item(
                item_id,
                "SKIPPED",
                error="низкое качество группы",
            )
            smart_record_link_source_result(source_username, "SKIPPED")
            return "SKIPPED"

        update_catalog_link_item(item_id, "IMPORTED")
        smart_record_link_source_result(source_username, "IMPORTED")
        return "IMPORTED"

    except tg_errors.FloodWaitError as error:
        update_catalog_link_item(
            item_id,
            "PENDING",
            error=f"FloodWait {int(error.seconds)} сек.",
        )
        raise
    except (
        tg_errors.UsernameInvalidError,
        tg_errors.UsernameNotOccupiedError,
        tg_errors.ChannelPrivateError,
    ) as error:
        update_catalog_link_item(item_id, "SKIPPED", error=str(error))
        smart_record_link_source_result(source_username, "SKIPPED")
        return "SKIPPED"
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            update_catalog_link_item(
                item_id,
                "PENDING",
                error="Telegram-session требует проверки",
            )
            raise
        update_catalog_link_item(item_id, "ERROR", error=str(error))
        smart_record_link_source_result(source_username, "ERROR")
        return "ERROR"
    except Exception as error:
        if is_session_loss_error(error):
            update_catalog_link_item(
                item_id,
                "PENDING",
                error="Telegram-session требует проверки",
            )
            raise
        update_catalog_link_item(item_id, "ERROR", error=str(error))
        smart_record_link_source_result(source_username, "ERROR")
        return "ERROR"


async def catalog_link_discovery_worker(
    chat_id: int,
    *,
    batch_size_override: int | None = None,
    pause_seconds_override: int | None = None,
    max_batches_override: int | None = None,
    smart_started: bool = False,
    smart_cooldown_seconds: int = 0,
) -> None:
    batch_size = max(1, int(batch_size_override or current_link_batch_size()))
    pause_seconds = max(
        0,
        int(
            current_link_batch_pause_seconds()
            if pause_seconds_override is None
            else pause_seconds_override
        ),
    )
    max_batches = max(1, int(max_batches_override or current_link_max_batches()))
    smart_flood_before = int(smart_operation_state("links")["flood_count"])
    link_discovery_stop_requested.clear()

    processed = imported = cached = skipped = failed = 0
    completed_batches = 0
    server_wait_notice: str | None = None

    link_runtime_state.update(
        {
            "phase": "starting",
            "batch_no": 0,
            "max_batches": max_batches,
            "batch_size": batch_size,
            "pause_seconds": pause_seconds,
            "batch_total": 0,
            "batch_done": 0,
            "processed": 0,
            "imported": 0,
            "cached": 0,
            "skipped": 0,
            "failed": 0,
            "current_username": "",
            "next_at": "",
        }
    )
    await refresh_link_screen_if_open(chat_id)

    try:
        while completed_batches < max_batches:
            if link_discovery_stop_requested.is_set():
                link_runtime_state["phase"] = "stopping"
                break

            batch = next_catalog_link_batch(batch_size)
            if not batch:
                clear_link_discovery_resume_at()
                break

            completed_batches += 1
            link_runtime_state.update(
                {
                    "phase": "running",
                    "batch_no": completed_batches,
                    "batch_total": len(batch),
                    "batch_done": 0,
                    "current_username": "",
                }
            )
            await refresh_link_screen_if_open(chat_id)

            for item_index, row in enumerate(batch, start=1):
                if link_discovery_stop_requested.is_set():
                    link_runtime_state["phase"] = "stopping"
                    break

                username = str(row["username"] or "")
                link_runtime_state.update(
                    {
                        "phase": "running",
                        "current_username": username,
                        "batch_done": item_index - 1,
                    }
                )
                await refresh_link_screen_if_open(chat_id)

                try:
                    result = await process_catalog_link_item(row)
                except tg_errors.FloodWaitError as error:
                    seconds = max(1, int(error.seconds))
                    resume_at = set_link_discovery_resume_after(seconds)
                    _set_link_runtime_next_at(resume_at)
                    link_runtime_state["phase"] = "floodwait"
                    local_time = resume_at.astimezone().strftime("%d.%m %H:%M")
                    server_wait_notice = (
                        "Telegram потребовал серверную паузу "
                        f"{seconds} сек. Продолжить можно после {local_time}."
                    )
                    await refresh_link_screen_if_open(
                        chat_id,
                        notice=server_wait_notice,
                    )
                    return

                processed += 1
                if result == "IMPORTED":
                    imported += 1
                elif result == "IMPORTED_CACHED":
                    cached += 1
                elif result == "SKIPPED":
                    skipped += 1
                else:
                    failed += 1

                link_runtime_state.update(
                    {
                        "batch_done": item_index,
                        "processed": processed,
                        "imported": imported,
                        "cached": cached,
                        "skipped": skipped,
                        "failed": failed,
                        "current_username": "",
                    }
                )
                await refresh_link_screen_if_open(chat_id)

            counts = catalog_link_queue_counts()
            pending = int(counts.get("PENDING", 0))

            if link_discovery_stop_requested.is_set() or pending == 0:
                break
            if completed_batches >= max_batches:
                break

            next_at = datetime.now(timezone.utc) + timedelta(
                seconds=pause_seconds
            )
            link_runtime_state["phase"] = "waiting"
            _set_link_runtime_next_at(next_at)
            await refresh_link_screen_if_open(chat_id)

            # Пауза прерывается кнопкой «Стоп».
            try:
                await asyncio.wait_for(
                    link_discovery_stop_requested.wait(),
                    timeout=pause_seconds,
                )
            except asyncio.TimeoutError:
                pass
            finally:
                _set_link_runtime_next_at(None)

            if link_discovery_stop_requested.is_set():
                link_runtime_state["phase"] = "stopping"
                break

    finally:
        counts = catalog_link_queue_counts()
        pending = int(counts.get("PENDING", 0))
        link_runtime_state["current_username"] = ""

        if server_wait_notice is not None:
            link_runtime_state["phase"] = "floodwait"
            final = server_wait_notice
        elif link_discovery_stop_requested.is_set():
            link_runtime_state["phase"] = "idle"
            final = (
                "Поиск связей остановлен. "
                f"Проверено: {processed}, новых: {imported}, осталось: {pending}."
            )
        elif pending == 0:
            clear_link_discovery_resume_at()
            _set_link_runtime_next_at(None)
            link_runtime_state["phase"] = "idle"
            final = (
                "Поиск связей завершён. "
                f"Проверено: {processed}, новых: {imported}, "
                f"уже были: {cached}, пропущено: {skipped}."
            )
        else:
            link_runtime_state["phase"] = "idle"
            final = (
                "Сессия завершена. "
                f"Пакетов: {completed_batches}/{max_batches}. "
                f"Проверено: {processed}, новых: {imported}, осталось: {pending}."
            )

        try:
            smart_flood_after = int(
                smart_operation_state("links")["flood_count"]
            )
            if smart_flood_after == smart_flood_before and processed > 0:
                smart_record_success(
                    "links",
                    amount=processed,
                    details=(
                        f"Проверено {processed}, новых {imported}, "
                        f"пропущено {skipped}"
                    ),
                )
            if smart_started and smart_cooldown_seconds > 0:
                smart_set_next_allowed("links", smart_cooldown_seconds)
        except Exception:
            logger.debug("Не удалось обновить опыт Smart Links", exc_info=True)

        await refresh_link_screen_if_open(chat_id, notice=final)
        await refresh_smart_screen_if_open()








_MESSAGE_SEARCH_GENERIC_TERMS = {
    "job", "jobs", "work", "hiring", "vacancy", "vacancies",
    "prace", "práce", "pracovni", "pracovní", "nabidka", "nabídka",
    "robota", "робота", "работа", "вакансии", "вакансія", "vakansiya",
    "iş", "elanları", "munca", "muncă", "locuri", "joburi", "lucru",
    "angajare", "lowongan", "kerja", "loker", "việc", "làm", "tuyển",
    "dụng", "εργασία", "εργασίας", "θέσεις", "სამუშაო", "ვაკანსიები",
}


def message_discovery_queries(
    search_queries: list[str],
    limit: int,
) -> list[str]:
    """Даёт глобальному поиску и точную фразу, и более широкий запасной ключ."""
    limit = max(1, min(4, int(limit)))
    result: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        value = " ".join(str(value).split()).strip()
        key = normalize_search_text(value)
        if value and key not in seen and len(result) < limit:
            seen.add(key)
            result.append(value)

    if not search_queries:
        return result

    add(search_queries[0])

    # Полные фразы Telegram нередко трактует слишком строго. Вторым запросом
    # берём наиболее содержательное слово (город, отрасль, тип работы), но не
    # общее «работа/jobs». Это особенно важно для длинных страновых словарей.
    for source in search_queries[:3]:
        tokens = re.findall(r"[^\W_][\w'’.-]*", source, flags=re.UNICODE)
        meaningful = [
            token.strip(".'’-_")
            for token in tokens
            if len(token.strip(".'’-_")) >= 2
            and normalize_search_text(token.strip(".'’-_"))
            not in _MESSAGE_SEARCH_GENERIC_TERMS
        ]
        if len(meaningful) >= 2:
            # Сохраняем многословные географии: «Hà Nội», «Czech Republic»,
            # «Ústí nad Labem». Один отдельный токен здесь заметно хуже.
            add(" ".join(meaningful[-3:]))
            if len(result) >= limit:
                return result

        specific = [token for token in meaningful if len(token) >= 4]
        specific.sort(key=len, reverse=True)
        for token in specific:
            add(token)
            if len(result) >= limit:
                return result

    for source in search_queries[1:]:
        add(source)
        if len(result) >= limit:
            break
    return result


def message_link_text(item: object) -> str:
    """Собирает обычный текст, скрытые text-url и URL-кнопки сообщения."""
    parts: list[str] = []
    raw_text = str(
        getattr(item, "raw_text", "")
        or getattr(item, "message", "")
        or ""
    )
    if raw_text:
        parts.append(raw_text)

    for entity in list(getattr(item, "entities", None) or []):
        url = str(getattr(entity, "url", "") or "")
        if url:
            parts.append(url)

    reply_markup = getattr(item, "reply_markup", None)
    for row in list(getattr(reply_markup, "rows", None) or []):
        for button in list(getattr(row, "buttons", None) or []):
            url = str(getattr(button, "url", "") or "")
            if url:
                parts.append(url)

    return "\n".join(parts)


def search_source_scan_due(
    source_telegram_id: int,
    country_code: str,
    *,
    max_age_hours: int = 24,
) -> bool:
    row = connection.execute(
        """
        SELECT last_scanned_at
        FROM search_source_scans
        WHERE account_id=? AND source_telegram_id=? AND country_code=?
        """,
        (
            max(0, current_account_id()),
            int(source_telegram_id),
            str(country_code).upper()[:8],
        ),
    ).fetchone()
    if row is None:
        return True
    last = _smart_parse_dt(str(row["last_scanned_at"] or ""))
    if last is None:
        return True
    return datetime.now(timezone.utc) - last >= timedelta(
        hours=max(1, int(max_age_hours))
    )


def record_search_source_scan(
    source: tg_types.Channel,
    country_code: str,
    query: str,
    links_found: int,
) -> None:
    now = utc_now()
    connection.execute(
        """
        INSERT INTO search_source_scans(
            account_id,source_telegram_id,country_code,source_username,
            last_query,scan_count,links_found,last_scanned_at
        ) VALUES(?,?,?,?,?,1,?,?)
        ON CONFLICT(account_id,source_telegram_id,country_code) DO UPDATE SET
            source_username=excluded.source_username,
            last_query=excluded.last_query,
            scan_count=search_source_scans.scan_count+1,
            links_found=excluded.links_found,
            last_scanned_at=excluded.last_scanned_at
        """,
        (
            max(0, current_account_id()),
            int(source.id),
            str(country_code).upper()[:8],
            str(getattr(source, "username", "") or "")[:80],
            str(query)[:180],
            max(0, int(links_found)),
            now,
        ),
    )
    connection.commit()


async def add_global_message_candidates(
    search_queries: list[str],
    candidate_chats: dict[int, tuple[tg_types.Channel, str, str]],
    candidate_limit: int,
    *,
    discovery_channels: dict[
        int,
        tuple[tg_types.Channel, str],
    ] | None = None,
    query_limit: int = 2,
    per_query_limit: int = 40,
    country_code: str = "",
    diagnostics: SearchDiagnostics | None = None,
) -> None:
    """Ищет группы напрямую и через ссылки внутри найденных источников.

    Конечный результат всегда остаётся публичной супергруппой. Каналы не
    сохраняются в каталог: они открываются как источники, из подходящих
    сообщений/описаний извлекаются t.me и @username, затем каждая ссылка
    разрешается и проходит те же фильтры группы ниже в search_public_groups.
    """
    query_limit = max(2, min(4, int(query_limit)))
    per_query_limit = max(10, min(70, int(per_query_limit)))
    discovery_channels = discovery_channels if discovery_channels is not None else {}
    linked_username_queries: dict[str, str] = {}

    def add_link_usernames(value: str, query: str) -> None:
        for username in extract_public_usernames(value):
            linked_username_queries.setdefault(username, query)

    def add_candidate(
        entity: tg_types.Channel,
        query: str,
        activity_at: str = "",
        *,
        resolved_from_link: bool = False,
    ) -> None:
        telegram_id = int(entity.id)
        existing = candidate_chats.get(telegram_id)
        if existing is None:
            candidate_chats[telegram_id] = (
                entity,
                f"message:{query}",
                activity_at,
            )
            if resolved_from_link and diagnostics is not None:
                diagnostics.resolved_link_groups += 1
        else:
            if diagnostics is not None:
                diagnostics.duplicate_candidates += 1
            if not existing[2] and activity_at:
                candidate_chats[telegram_id] = (
                    existing[0],
                    existing[1],
                    activity_at,
                )

    message_queries = message_discovery_queries(
        search_queries,
        query_limit,
    )
    for query in message_queries:
        if len(candidate_chats) >= candidate_limit:
            break

        if diagnostics is not None:
            diagnostics.message_requests += 1

        async for item in user_client.iter_messages(
            None,
            search=query,
            limit=per_query_limit,
        ):
            if diagnostics is not None:
                diagnostics.message_hits += 1
            add_link_usernames(message_link_text(item), query)

            try:
                entity = await item.get_chat()
            except Exception as error:
                if isinstance(error, tg_errors.FloodWaitError):
                    raise
                if is_session_loss_error(error):
                    raise
                continue

            if not isinstance(entity, tg_types.Channel):
                if diagnostics is not None:
                    diagnostics.rejected_not_group += 1
                continue
            if not getattr(entity, "username", None):
                if diagnostics is not None:
                    diagnostics.rejected_not_public += 1
                continue
            if bool(getattr(entity, "scam", False)) or bool(
                getattr(entity, "fake", False)
            ):
                if diagnostics is not None:
                    diagnostics.rejected_flagged += 1
                continue

            activity_at = ""
            item_date = getattr(item, "date", None)
            if isinstance(item_date, datetime):
                if item_date.tzinfo is None:
                    item_date = item_date.replace(tzinfo=timezone.utc)
                activity_at = item_date.astimezone(timezone.utc).isoformat(
                    timespec="seconds"
                )

            if (
                getattr(entity, "megagroup", False)
                and not getattr(entity, "gigagroup", False)
            ):
                add_candidate(entity, query, activity_at)
            elif bool(getattr(entity, "broadcast", False)):
                discovery_channels.setdefault(
                    int(entity.id),
                    (entity, query),
                )
            elif diagnostics is not None:
                diagnostics.rejected_not_group += 1

            if len(candidate_chats) >= candidate_limit:
                break

        await asyncio.sleep(0.3)

    # Открываем несколько наиболее релевантных каналов-источников. Сканируем
    # не только видимый текст, но и описание, скрытые ссылки, кнопки и
    # привязанную группу обсуждений. Один и тот же источник не перечитывается
    # чаще раза в сутки для одного аккаунта и страны.
    source_scan_limit = max(2, min(5, query_limit + 1))
    source_message_limit = 12
    scanned_sources = 0

    async def scan_source_channel(
        source: tg_types.Channel,
        query: str,
    ) -> bool:
        if not search_source_scan_due(int(source.id), country_code):
            return False

        links_before = len(linked_username_queries)
        try:
            full = await user_client(
                tg_functions.channels.GetFullChannelRequest(channel=source)
            )
            add_link_usernames(
                str(getattr(full.full_chat, "about", "") or ""),
                query,
            )

            linked_chat_id = int(
                getattr(full.full_chat, "linked_chat_id", 0) or 0
            )
            if linked_chat_id:
                for linked in list(getattr(full, "chats", None) or []):
                    if int(getattr(linked, "id", 0) or 0) != linked_chat_id:
                        continue
                    if is_public_megagroup(linked):
                        add_candidate(
                            linked,
                            query,
                            resolved_from_link=True,
                        )
                    break
        except tg_errors.FloodWaitError:
            raise
        except tg_errors.RPCError as error:
            if is_session_loss_error(error):
                raise
        except Exception as error:
            if is_session_loss_error(error):
                raise

        try:
            recent = await user_client.get_messages(
                source,
                limit=source_message_limit,
            )
            for item in list(recent or []):
                if diagnostics is not None:
                    diagnostics.source_messages_scanned += 1
                add_link_usernames(message_link_text(item), query)
        except tg_errors.FloodWaitError:
            raise
        except tg_errors.RPCError as error:
            if is_session_loss_error(error):
                raise
        except Exception as error:
            if is_session_loss_error(error):
                raise

        record_search_source_scan(
            source,
            country_code,
            query,
            len(linked_username_queries) - links_before,
        )
        await asyncio.sleep(0.3)
        return True

    for source, query in list(discovery_channels.values()):
        if scanned_sources >= source_scan_limit or len(candidate_chats) >= candidate_limit:
            break
        if await scan_source_channel(source, query):
            scanned_sources += 1

    # Проверяем ограниченное число ссылок прямо сейчас. Это принципиально:
    # найденные ссылки больше не ждут отдельного режима «Связи» и не теряются
    # при переходе к следующей поисковой фразе.
    link_resolution_limit = max(8, min(20, candidate_limit // 3))
    resolved = 0
    source_usernames = {
        str(getattr(source, "username", "") or "").casefold()
        for source, _ in discovery_channels.values()
    }
    resolution_queue = list(linked_username_queries.items())
    queued_usernames = {username for username, _ in resolution_queue}
    resolution_index = 0
    while resolution_index < len(resolution_queue):
        if resolved >= link_resolution_limit or len(candidate_chats) >= candidate_limit:
            break
        username, query = resolution_queue[resolution_index]
        resolution_index += 1
        if username.casefold() in source_usernames:
            continue
        resolved += 1
        if diagnostics is not None:
            diagnostics.link_usernames_checked += 1
        try:
            entity = await user_client.get_entity(username)
        except tg_errors.FloodWaitError:
            raise
        except (
            tg_errors.UsernameInvalidError,
            tg_errors.UsernameNotOccupiedError,
            tg_errors.ChannelPrivateError,
        ):
            if diagnostics is not None:
                diagnostics.rejected_link_entities += 1
            continue
        except tg_errors.RPCError as error:
            if is_session_loss_error(error):
                raise
            if diagnostics is not None:
                diagnostics.rejected_link_entities += 1
            continue
        except Exception as error:
            if is_session_loss_error(error):
                raise
            if diagnostics is not None:
                diagnostics.rejected_link_entities += 1
            continue

        if is_public_megagroup(entity):
            add_candidate(
                entity,
                query,
                resolved_from_link=True,
            )
        elif isinstance(entity, tg_types.Channel) and bool(
            getattr(entity, "broadcast", False)
        ):
            is_new_source = int(entity.id) not in discovery_channels
            discovery_channels.setdefault(int(entity.id), (entity, query))
            source_usernames.add(
                str(getattr(entity, "username", "") or "").casefold()
            )
            if (
                is_new_source
                and scanned_sources < source_scan_limit
                and len(candidate_chats) < candidate_limit
                and await scan_source_channel(entity, query)
            ):
                scanned_sources += 1
                # Ссылки из канала второго уровня тоже проверяются в этом же
                # цикле, а не теряются до следующего запуска.
                for discovered_username, discovered_query in (
                    linked_username_queries.items()
                ):
                    if discovered_username in queued_usernames:
                        continue
                    queued_usernames.add(discovered_username)
                    resolution_queue.append(
                        (discovered_username, discovered_query)
                    )
        elif diagnostics is not None:
            diagnostics.rejected_link_entities += 1

        if resolved % 5 == 0:
            await asyncio.sleep(0.3)

    if diagnostics is not None:
        diagnostics.discovery_sources = len(discovery_channels)
        diagnostics.linked_usernames = len(linked_username_queries)


# ============================================================
# ПРОВЕРКА ГРУППЫ ПОСЛЕ ВСТУПЛЕНИЯ
# ============================================================

REQUIREMENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "требование пригласить людей",
        re.compile(
            r"(?:приглас(?:и|ите|ить)|добав(?:ь|ьте|ить))"
            r".{0,35}\b\d+\b.{0,25}(?:друз|человек|людей|участник)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "требование пригласить людей",
        re.compile(
            r"\b(?:invite|add)\s+\d+\s+(?:friends|members|people|users)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "CAPTCHA",
        re.compile(r"\b(?:captcha|капча|капчу)\b", re.IGNORECASE),
    ),
    (
        "обязательная верификация",
        re.compile(
            r"(?:пройд(?:и|ите|ти)|заверш(?:и|ите|ить)|complete|pass)"
            r".{0,30}(?:верификац|verification|verify)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "проверка через стороннего бота",
        re.compile(
            r"(?:нажм(?:и|ите)|click|open).{0,35}"
            r"(?:бот|bot|verify|провер)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "обязательная подписка",
        re.compile(
            r"(?:подпиш(?:ись|итесь)|subscribe).{0,40}"
            r"(?:канал|channel)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
]


def text_sending_is_blocked(rights: object | None) -> bool:
    """Поля ChatBannedRights инвертированы: True означает запрет."""
    if rights is None:
        return False

    return bool(
        getattr(rights, "send_messages", False)
        or getattr(rights, "send_plain", False)
    )


async def find_writing_block(entity: tg_types.Channel) -> str | None:
    """Проверяет право текущего аккаунта отправлять обычный текст.

    Тестовое сообщение не отправляется. Проверка основана на персональных
    и общих правах группы, которые возвращает Telegram API.
    """
    if getattr(entity, "broadcast", False) or getattr(entity, "gigagroup", False):
        return "в этом чате обычные участники не могут писать"

    try:
        personal = await user_client.get_permissions(entity, "me")
    except tg_errors.UserNotParticipantError:
        personal = None
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        personal = None

    if personal is not None:
        if getattr(personal, "is_admin", False) or getattr(personal, "is_creator", False):
            return None

        participant = getattr(personal, "participant", None)
        if isinstance(participant, tg_types.ChannelParticipantBanned):
            rights = getattr(participant, "banned_rights", None)
            if getattr(rights, "view_messages", False):
                return "аккаунт заблокирован в этой группе"
            if text_sending_is_blocked(rights):
                return "для этого аккаунта запрещена отправка сообщений"

    try:
        default_rights = await user_client.get_permissions(entity)
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        default_rights = getattr(entity, "default_banned_rights", None)

    if text_sending_is_blocked(default_rights):
        return "в группе писать могут только администраторы"

    return None


async def leave_group_safely(entity: tg_types.Channel) -> None:
    try:
        await user_client(
            tg_functions.channels.LeaveChannelRequest(channel=entity)
        )
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        logger.exception("Не удалось выйти из неподходящей группы")


async def collect_group_text(entity: tg_types.Channel) -> str:
    parts: list[str] = []

    try:
        full = await user_client(
            tg_functions.channels.GetFullChannelRequest(channel=entity)
        )
        about = getattr(full.full_chat, "about", "")
        if about:
            parts.append(str(about))

        pinned_message_id = getattr(full.full_chat, "pinned_msg_id", None)
        if pinned_message_id:
            pinned = await user_client.get_messages(entity, ids=pinned_message_id)
            if pinned and getattr(pinned, "message", None):
                parts.append(str(pinned.message))
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        logger.exception("Не удалось получить описание или закреп группы")

    try:
        recent_messages = await user_client.get_messages(entity, limit=20)
        for item in recent_messages:
            text = getattr(item, "message", None)
            if text:
                parts.append(str(text))
    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            raise
        logger.exception("Не удалось прочитать последние сообщения группы")

    return "\n".join(parts)


async def find_blocking_requirement(entity: tg_types.Channel) -> str | None:
    combined_text = await collect_group_text(entity)
    if not combined_text:
        return None

    for reason, pattern in REQUIREMENT_PATTERNS:
        if pattern.search(combined_text):
            return reason

    return None


# ============================================================
# НАСТОЯЩИЕ ПАПКИ TELEGRAM
# ============================================================


def folder_title(filter_object: object) -> str:
    value = getattr(filter_object, "title", "")
    if hasattr(value, "text"):
        return str(value.text)
    return str(value)




# ============================================================
# ОЧЕРЕДЬ
# ============================================================


async def interruptible_sleep(seconds: int) -> bool:
    """Возвращает True, если пауза была прервана командой /pause."""
    try:
        await asyncio.wait_for(pause_requested.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


async def resolve_group(row: sqlite3.Row) -> tg_types.Channel:
    username = row["username"]
    if not username:
        raise RuntimeError("У группы отсутствует публичный username")

    entity = await user_client.get_entity(username)
    if not isinstance(entity, tg_types.Channel):
        raise RuntimeError("Найденный объект не является супергруппой")
    return entity


async def process_group(row: sqlite3.Row) -> str:
    group_id = int(row["id"])
    title = str(row["title"])
    folder = str(row["folder"])

    update_group_status(group_id, "JOINING", "")
    await notify_owner(f"⏳ Обрабатываю: {title}")

    try:
        entity = await resolve_group(row)

        known_participants = int(row["participants_count"] or 0)
        known_activity = str(row["last_activity_at"] or "")

        local_quality_reason = local_group_quality_reason(
            participants_count=known_participants,
            last_activity_at=known_activity,
        )
        if local_quality_reason is not None:
            update_group_status(
                group_id,
                "SKIPPED_LOW_QUALITY",
                f"Низкое качество: {local_quality_reason}",
            )
            await notify_owner(
                f"🧹 Пропущено: {title}\n"
                f"Причина: низкое качество — {local_quality_reason}"
            )
            return "SKIPPED"

        # Старые записи ещё не имеют сохранённой активности. Проверяем её
        # перед вступлением, чтобы не расходовать место папки на пустой/мертвый чат.
        if not known_activity or known_participants <= 0:
            metadata_checked = known_participants > 0
            if known_participants <= 0:
                _about, known_participants = await fetch_public_group_metadata(entity)
                metadata_checked = True

            quality_ok, quality_reason, known_participants, last_activity_at = (
                await inspect_public_group_quality(
                    entity,
                    participants_count=known_participants,
                    metadata_checked=metadata_checked,
                )
            )
            update_group_quality_metadata(
                group_id,
                participants_count=known_participants,
                last_activity_at=last_activity_at,
            )

            if not quality_ok:
                update_group_status(
                    group_id,
                    "SKIPPED_LOW_QUALITY",
                    f"Низкое качество: {quality_reason}",
                )
                await notify_owner(
                    f"🧹 Пропущено: {title}\n"
                    f"Причина: низкое качество — {quality_reason}"
                )
                return "SKIPPED"

        # Проверяем место в папках до вступления. Выбранная папка имеет
        # приоритет, затем используется любая другая свободная папка,
        # а при необходимости создаётся новая.
        folder_plan = await resolve_folder_destination_plan(force_refresh=True)
        if str(folder_plan.get("kind")) == "full":
            update_group_status(group_id, "QUEUED", "Все доступные папки заполнены")
            queue_runtime_state["phase"] = "folders_full"
            await notify_owner(
                "🛑 Добавление остановлено: все обычные папки заполнены, "
                "а лимит количества папок уже достигнут. "
                "Освободи место или выбери другую папку."
            )
            return "STOP_FOLDERS_FULL"

        joined_now = False

        try:
            await user_client(
                tg_functions.channels.JoinChannelRequest(channel=entity)
            )
            joined_now = True
        except tg_errors.UserAlreadyParticipantError:
            # Не выходим автоматически из групп, в которых аккаунт состоял
            # ещё до запуска этой программы.
            joined_now = False
        except tg_errors.InviteRequestSentError:
            update_group_status(
                group_id,
                "WAITING_APPROVAL",
                "Telegram отправил заявку администраторам группы",
            )
            await notify_owner(f"🕓 Заявка на вступление отправлена: {title}")
            return "SKIPPED"

        # Ничего не отправляем в группу. Сначала проверяем, может ли
        # текущий аккаунт отправлять обычные текстовые сообщения.
        await asyncio.sleep(3)
        writing_block = await find_writing_block(entity)

        if writing_block:
            if joined_now:
                await leave_group_safely(entity)
            update_group_status(group_id, "SKIPPED_READ_ONLY", writing_block)
            await notify_owner(
                f"⏭ Пропущено: {title}\nПричина: {writing_block}"
            )
            return "SKIPPED"

        blocking_reason = await find_blocking_requirement(entity)

        if blocking_reason:
            if joined_now:
                await leave_group_safely(entity)
            update_group_status(group_id, "SKIPPED_REQUIREMENTS", blocking_reason)
            await notify_owner(
                f"⏭ Пропущено: {title}\nПричина: {blocking_reason}"
            )
            return "SKIPPED"

        try:
            actual_folder = await add_chat_to_selected_folder(entity, folder_plan)
        except tg_errors.FloodWaitError:
            # Работа с Telegram-папками — часть операции "Очередь".
            # FloodWait должен учитываться Smart Core как риск очереди,
            # а не превращаться в JOINED_NO_FOLDER.
            raise
        except FolderCapacityError as folder_error:
            if joined_now:
                await leave_group_safely(entity)
            update_group_status(group_id, "QUEUED", str(folder_error))
            queue_runtime_state["phase"] = "folders_full"
            await notify_owner(
                "🛑 Добавление остановлено: папки заполнены и новую создать нельзя. "
                "Текущая группа возвращена в очередь."
            )
            return "STOP_FOLDERS_FULL"
        except Exception as folder_error:
            if is_session_loss_error(folder_error):
                update_group_status(
                    group_id,
                    "QUEUED",
                    "Telegram-session требует проверки",
                )
                raise
            update_group_status(
                group_id,
                "JOINED_NO_FOLDER",
                f"Вступление выполнено, но папка не обновлена: {folder_error}",
            )
            await notify_owner(
                f"⚠️ Вступили в {title}, но не удалось добавить в папку.\n"
                f"Ошибка: {folder_error}"
            )
            return "ADDED"

        update_group_folder(group_id, actual_folder)
        update_group_status(group_id, "FOLDERED", "")

        try:
            await maybe_backup_just_filled_folder(
                folder_plan,
                actual_folder,
            )
        except Exception as error:
            if is_session_loss_error(error):
                raise
            logger.debug(
                "Не удалось выполнить резервный экспорт папки",
                exc_info=True,
            )

        await notify_owner(
            f"✅ Добавлено: {title}\nПапка: {actual_folder}"
        )
        return "ADDED"

    except tg_errors.FloodWaitError as error:
        seconds = max(1, int(error.seconds))
        resume_at = set_floodwait_after("queue", seconds)
        queue_runtime_state["phase"] = "floodwait"
        _set_queue_runtime_next_at(resume_at)
        update_group_status(
            group_id,
            "QUEUED",
            f"Telegram потребовал паузу {seconds} секунд",
        )
        await notify_owner(
            f"⏸ Telegram потребовал паузу {seconds} сек.\n"
            "Эта операция остановлена на серверную паузу."
        )

        # В умном режиме очередь завершается. Общий FloodWait аккаунта не даст
        # Smart Scheduler запустить другую Telegram-операцию до конца паузы.
        if smart_enabled():
            _set_queue_runtime_next_at(resume_at)
            return "STOP"

        interrupted = await interruptible_sleep(seconds)
        _set_queue_runtime_next_at(None)
        if not interrupted:
            queue_runtime_state["phase"] = "starting"
        return "STOP" if interrupted else "RETRY"

    except tg_errors.ChannelsTooMuchError:
        update_group_status(
            group_id,
            "FAILED",
            "Достигнут лимит групп/каналов для аккаунта",
        )
        await notify_owner(
            "🛑 Telegram сообщил, что аккаунт уже состоит в слишком большом "
            "количестве групп или каналов. Очередь остановлена."
        )
        return "STOP"

    except tg_errors.UserBannedInChannelError:
        update_group_status(group_id, "FAILED", "Аккаунт заблокирован в этой группе")
        await notify_owner(f"🚫 Аккаунт заблокирован в группе: {title}")
        return "SKIPPED"

    except tg_errors.ChannelPrivateError:
        update_group_status(group_id, "FAILED", "Группа стала приватной или недоступна")
        await notify_owner(f"🚫 Группа недоступна: {title}")
        return "SKIPPED"

    except tg_errors.RPCError as error:
        if is_session_loss_error(error):
            update_group_status(
                group_id,
                "QUEUED",
                "Telegram-session требует проверки",
            )
            raise
        update_group_status(group_id, "FAILED", f"Telegram API: {error}")
        await notify_owner(f"❌ Ошибка Telegram для {title}: {error}")
        return "SKIPPED"

    except Exception as error:
        if is_session_loss_error(error):
            update_group_status(
                group_id,
                "QUEUED",
                "Telegram-session требует проверки",
            )
            raise
        logger.exception("Необработанная ошибка при обработке группы")
        update_group_status(group_id, "FAILED", str(error))
        await notify_owner(f"❌ Ошибка при обработке {title}: {error}")
        return "SKIPPED"


async def queue_worker(
    *,
    max_per_run_override: int | None = None,
    delay_seconds_override: int | None = None,
    smart_started: bool = False,
    smart_cooldown_seconds: int = 0,
) -> None:
    pause_requested.clear()
    max_per_run = max(
        1,
        int(max_per_run_override or current_max_per_run()),
    )
    delay_seconds = max(
        0,
        int(
            current_delay_seconds()
            if delay_seconds_override is None
            else delay_seconds_override
        ),
    )
    smart_flood_before = int(smart_operation_state("queue")["flood_count"])
    initial_total = count_by_status("QUEUED")
    run_target = min(initial_total, max_per_run)
    completed = 0
    added = 0
    skipped = 0
    folders_full_stop = False

    queue_runtime_state.update(
        {
            "phase": "starting",
            "run_target": run_target,
            "completed": 0,
            "added": 0,
            "skipped": 0,
            "current_title": "",
            "next_at": "",
        }
    )

    await notify_owner(
        f"▶️ Очередь запущена. В текущем пуле: {run_target} групп."
    )

    try:
        while completed < max_per_run:
            if pause_requested.is_set():
                break

            row = get_next_queued_group()
            if row is None:
                await notify_owner("✅ Очередь пуста.")
                break

            queue_runtime_state["phase"] = "processing"
            queue_runtime_state["current_title"] = str(row["title"] or "")
            _set_queue_runtime_next_at(None)

            result = await process_group(row)

            if result == "STOP":
                break
            if result == "STOP_FOLDERS_FULL":
                folders_full_stop = True
                break
            if result == "RETRY":
                queue_runtime_state["phase"] = "starting"
                queue_runtime_state["current_title"] = ""
                continue

            completed += 1
            if result == "ADDED":
                added += 1
            else:
                skipped += 1

            queue_runtime_state["completed"] = completed
            queue_runtime_state["added"] = added
            queue_runtime_state["skipped"] = skipped
            queue_runtime_state["current_title"] = ""

            if completed >= max_per_run:
                break

            if get_next_queued_group() is None:
                break

            # Локальная пауза нужна только после успешного добавления.
            # Если группа не прошла проверку или оказалась недоступной,
            # следующая группа обрабатывается сразу.
            if result == "ADDED":
                next_at = datetime.now(timezone.utc) + timedelta(
                    seconds=delay_seconds
                )
                queue_runtime_state["phase"] = "waiting"
                _set_queue_runtime_next_at(next_at)
                await notify_owner(
                    "⏳ Следующая группа через "
                    f"{_format_countdown(next_at)}."
                )
                interrupted = await interruptible_sleep(delay_seconds)
                _set_queue_runtime_next_at(None)
                if interrupted:
                    break

            queue_runtime_state["phase"] = "starting"

    finally:
        remaining = count_by_status("QUEUED")
        was_paused = pause_requested.is_set()
        final_phase = (
            "folders_full"
            if folders_full_stop
            else ("paused" if was_paused else "idle")
        )
        queue_runtime_state.update(
            {
                "phase": final_phase,
                "run_target": 0,
                "completed": 0,
                "added": 0,
                "skipped": 0,
                "current_title": "",
                "next_at": "",
            }
        )
        if folders_full_stop:
            await notify_owner(
                "🛑 Очередь остановлена: в доступных папках нет места, "
                f"а новую папку создать нельзя. Осталось: {remaining}."
            )
        elif was_paused:
            await notify_owner(
                f"⏸ Очередь приостановлена. Осталось: {remaining}."
            )
        else:
            await notify_owner(
                f"🏁 Запуск завершён. Обработано: {completed}. "
                f"Добавлено: {added}. Пропущено: {skipped}. "
                f"Осталось в очереди: {remaining}."
            )
        try:
            smart_flood_after = int(
                smart_operation_state("queue")["flood_count"]
            )
            if smart_flood_after == smart_flood_before and completed > 0:
                smart_record_success(
                    "queue",
                    amount=completed,
                    details=(
                        f"Обработано {completed}, добавлено {added}, "
                        f"пропущено {skipped}"
                    ),
                )
            if smart_started and smart_cooldown_seconds > 0:
                smart_set_next_allowed("queue", smart_cooldown_seconds)
        except Exception:
            logger.debug("Не удалось обновить опыт Smart Queue", exc_info=True)

        await refresh_smart_screen_if_open()


# ============================================================
# ЗАПУСК ОЧЕРЕДИ ИЗ WEB PANEL
# ============================================================



# ============================================================
# БРАУЗЕРНАЯ ПАНЕЛЬ УПРАВЛЕНИЯ
# ============================================================

def _mask_phone(phone: str) -> str:
    value = str(phone or "").strip()
    digits = re.sub(r"\D+", "", value)
    if len(digits) <= 4:
        return value or "—"
    prefix = "+" if value.startswith("+") else ""
    return f"{prefix}{digits[:3]}••••{digits[-4:]}"


def _web_title_value(folder: object) -> str:
    value = getattr(folder, "title", "")
    if hasattr(value, "text"):
        return str(getattr(value, "text", "") or "")
    return str(value or "")


def _is_shared_dialog_folder(folder: object) -> bool:
    """True для общей папки, импортированной по t.me/addlist/...."""
    shared_type = getattr(tg_types, "DialogFilterChatlist", None)
    return shared_type is not None and isinstance(folder, shared_type)


def _dialog_folder_counts(filters: object) -> dict[str, int]:
    editable = 0
    shared = 0
    for folder in list(filters or []):
        if isinstance(folder, tg_types.DialogFilter):
            editable += 1
        elif _is_shared_dialog_folder(folder):
            shared += 1
    return {
        "total": editable + shared,
        "editable": editable,
        "shared": shared,
    }


def save_account_dialog_folder_snapshot(
    account_id: int,
    filters: object,
) -> dict[str, int]:
    """Сохраняет только счётчики, чтобы dashboard не опрашивал Telegram."""
    counts = _dialog_folder_counts(filters)
    checked_at = utc_now()
    connection.execute(
        """
        UPDATE web_accounts
        SET telegram_folder_count=?,
            telegram_editable_folder_count=?,
            telegram_shared_folder_count=?,
            telegram_folders_checked_at=?,
            updated_at=?
        WHERE id=?
        """,
        (
            int(counts["total"]),
            int(counts["editable"]),
            int(counts["shared"]),
            checked_at,
            checked_at,
            int(account_id),
        ),
    )
    connection.commit()
    return counts


def _web_folder_peer_ids(folder: object) -> set[int]:
    result: set[int] = set()
    for peer in [
        *list(getattr(folder, "pinned_peers", []) or []),
        *list(getattr(folder, "include_peers", []) or []),
    ]:
        try:
            result.add(int(tg_utils.get_peer_id(peer)))
        except Exception:
            continue
    return result


def _web_folder_peers(folder: object) -> list[object]:
    peers: list[object] = []
    seen: set[int] = set()
    for peer in [
        *list(getattr(folder, "pinned_peers", []) or []),
        *list(getattr(folder, "include_peers", []) or []),
    ]:
        try:
            peer_id = int(tg_utils.get_peer_id(peer))
        except Exception:
            continue
        if peer_id in seen:
            continue
        seen.add(peer_id)
        peers.append(peer)
    return peers




def web_account_row(account_id: int) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT *
        FROM web_accounts
        WHERE id = ?
          AND COALESCE(deleted_at, '') = ''
        """,
        (int(account_id),),
    ).fetchone()


















async def web_get_folder_limits(
    client: TelegramClient,
) -> tuple[int, int, bool]:
    account = await client.get_me()
    premium = bool(getattr(account, "premium", False))
    folder_limit = 30 if premium else 10
    chats_limit = 200 if premium else 100

    try:
        app_config = await client(
            tg_functions.help.GetAppConfigRequest(hash=0)
        )
        payload = _json_value_to_python(getattr(app_config, "config", None))
        if isinstance(payload, dict):
            folder_key = (
                "dialog_filters_limit_premium"
                if premium
                else "dialog_filters_limit_default"
            )
            chats_key = (
                "dialog_filters_chats_limit_premium"
                if premium
                else "dialog_filters_chats_limit_default"
            )
            folder_limit = max(1, int(payload.get(folder_key, folder_limit)))
            chats_limit = max(1, int(payload.get(chats_key, chats_limit)))
    except Exception:
        logger.debug("Web: не удалось получить лимиты папок", exc_info=True)

    return folder_limit, chats_limit, premium


async def web_get_exported_folder_url(
    client: TelegramClient,
    folder_id: int,
) -> str:
    chatlist = tg_types.InputChatlistDialogFilter(
        filter_id=int(folder_id)
    )
    response = await client(
        tg_functions.chatlists.GetExportedInvitesRequest(
            chatlist=chatlist,
        )
    )
    invites = list(getattr(response, "invites", []) or [])
    for invite in invites:
        url = str(getattr(invite, "url", "") or "")
        if url:
            return url
    return ""


async def _web_export_folder_link_core(
    client: TelegramClient,
    folder: object,
) -> str:
    folder_id = int(getattr(folder, "id", 0) or 0)
    if folder_id <= 0:
        raise RuntimeError("Некорректный ID папки")

    existing_url = await web_get_exported_folder_url(client, folder_id)
    if existing_url:
        return existing_url

    peers = _web_folder_peers(folder)
    if not peers:
        raise RuntimeError("В папке нет чатов, которые можно экспортировать")

    chatlist = tg_types.InputChatlistDialogFilter(
        filter_id=folder_id
    )
    response = await client(
        tg_functions.chatlists.ExportChatlistInviteRequest(
            chatlist=chatlist,
            title=_web_title_value(folder)[:32],
            peers=peers,
        )
    )
    invite = getattr(response, "invite", response)
    url = str(getattr(invite, "url", "") or "")
    if not url:
        raise RuntimeError("Telegram не вернул ссылку папки")
    return url




async def _web_account_folders_core(
    account_id: int,
) -> dict[str, object]:
    client = await web_get_account_client(account_id)
    folder_limit, chats_limit, premium = await web_get_folder_limits(client)

    response = await client(
        tg_functions.messages.GetDialogFiltersRequest()
    )
    raw_filters = list(getattr(response, "filters", response) or [])
    folder_counts = save_account_dialog_folder_snapshot(
        account_id,
        raw_filters,
    )
    folders: list[dict[str, object]] = []

    for item in raw_filters:
        editable = isinstance(item, tg_types.DialogFilter)
        shared = _is_shared_dialog_folder(item)
        if not editable and not shared:
            continue

        folder_id = int(getattr(item, "id", 0) or 0)
        used = len(_web_folder_peer_ids(item))
        percent = int(round((used / max(1, chats_limit)) * 100))
        full = percent >= WEB_FULL_FOLDER_PERCENT

        url = ""
        if editable:
            try:
                url = await web_get_exported_folder_url(client, folder_id)
            except Exception:
                # Наличие ссылки — вспомогательная информация; сам список папок
                # всё равно должен открыться.
                pass

        folders.append(
            {
                "id": folder_id,
                "title": _web_title_value(item),
                "used": used,
                "limit": chats_limit,
                "percent": percent,
                "full": full,
                "url": url,
                "editable": editable,
                "shared": shared,
            }
        )

    folders.sort(
        key=lambda item: (
            not bool(item["editable"]),
            not bool(item["full"]),
            -int(item["used"]),
        )
    )
    return {
        "account_id": int(account_id),
        "premium": premium,
        "folder_limit": folder_limit,
        "chats_limit": chats_limit,
        "full_percent": WEB_FULL_FOLDER_PERCENT,
        "folders": folders,
        "folder_counts": folder_counts,
    }


async def _web_export_all_full_folders_core(
    account_id: int,
) -> list[dict[str, object]]:
    client = await web_get_account_client(account_id)
    snapshot = await web_account_folders(account_id)

    response = await client(
        tg_functions.messages.GetDialogFiltersRequest()
    )
    by_id = {
        int(getattr(item, "id", 0) or 0): item
        for item in list(getattr(response, "filters", response) or [])
        if isinstance(item, tg_types.DialogFilter)
    }

    results: list[dict[str, object]] = []
    for folder_info in list(snapshot["folders"]):
        if not bool(folder_info.get("editable", True)):
            continue
        if not bool(folder_info["full"]):
            continue

        folder_id = int(folder_info["id"])
        folder = by_id.get(folder_id)
        if folder is None:
            continue

        try:
            url = str(folder_info.get("url", "") or "")
            if not url:
                url = await web_export_folder_link(client, folder)
            results.append(
                {
                    "id": folder_id,
                    "title": str(folder_info["title"]),
                    "used": int(folder_info["used"]),
                    "limit": int(folder_info["limit"]),
                    "url": url,
                    "ok": True,
                }
            )
        except tg_errors.FloodWaitError as error:
            results.append(
                {
                    "id": folder_id,
                    "title": str(folder_info["title"]),
                    "used": int(folder_info["used"]),
                    "limit": int(folder_info["limit"]),
                    "url": "",
                    "ok": False,
                    "error": f"FloodWait {int(error.seconds)} сек.",
                }
            )
            break
        except Exception as error:
            results.append(
                {
                    "id": folder_id,
                    "title": str(folder_info["title"]),
                    "used": int(folder_info["used"]),
                    "limit": int(folder_info["limit"]),
                    "url": "",
                    "ok": False,
                    "error": str(error),
                }
            )
    return results


def _web_login_required(request: web.Request) -> bool:
    if not WEB_PANEL_PASSWORD:
        return False
    now = datetime.now(timezone.utc)
    for stale_token, stale_expiry in list(web_auth_sessions.items()):
        if stale_expiry <= now:
            web_auth_sessions.pop(stale_token, None)
    token = request.cookies.get("tg_manager_session", "")
    expires_at = web_auth_sessions.get(token)
    if expires_at is None:
        return True
    return False


def normalize_login_phone(value: str) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    return f"+{digits}" if digits else ""


async def discard_login_flow(
    token: str,
    *,
    archive_reason: str,
) -> bool:
    """Закрывает незавершённый login и сохраняет его session для диагностики."""

    flow = web_login_flows.pop(str(token), None)
    if flow is None:
        return False

    client = flow.get("client")
    if isinstance(client, TelegramClient):
        try:
            await client.disconnect()
        except Exception:
            logger.debug(
                "Не удалось закрыть незавершённый login client",
                exc_info=True,
            )

    session_path = str(flow.get("session_path", "") or "")
    release_session_file_lock(session_path)
    if session_path:
        try:
            archive_session_files(
                session_path,
                label=archive_reason,
            )
        except Exception:
            logger.exception(
                "Не удалось архивировать незавершённую login session"
            )
    return True


async def cleanup_expired_login_flows() -> int:
    now = datetime.now(timezone.utc)
    expired: list[str] = []

    for token, flow in list(web_login_flows.items()):
        created_at = flow.get("created_at")
        lock = flow.get("lock")
        if isinstance(lock, asyncio.Lock) and lock.locked():
            continue
        if not isinstance(created_at, datetime):
            expired.append(token)
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if (now - created_at).total_seconds() >= LOGIN_FLOW_TTL_SECONDS:
            expired.append(token)

    for token in expired:
        await discard_login_flow(
            token,
            archive_reason="login_expired",
        )
    return len(expired)


@web.middleware
async def web_auth_middleware(
    request: web.Request,
    handler,
):
    if request.path in {"/login", "/api/login"}:
        return await handler(request)

    if _web_login_required(request):
        if request.path.startswith("/api/"):
            return web.json_response(
                {"ok": False, "error": "Требуется вход"},
                status=401,
            )
        raise web.HTTPFound("/login")

    return await handler(request)


async def web_login_page(request: web.Request) -> web.Response:
    if not WEB_PANEL_PASSWORD:
        raise web.HTTPFound("/")

    return web.Response(
        text="""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram Group Manager — Вход</title>
<style>
body{margin:0;background:#0b1020;color:#eef2ff;font-family:Inter,Segoe UI,Arial,sans-serif;display:grid;place-items:center;min-height:100vh}
.card{width:min(420px,calc(100% - 36px));background:#151b2f;border:1px solid #29314b;border-radius:22px;padding:28px;box-shadow:0 20px 80px #0008}
h1{font-size:24px;margin:0 0 8px}.muted{color:#98a2c2;margin-bottom:22px}
input,button{box-sizing:border-box;width:100%;border-radius:12px;padding:13px 14px;font:inherit}
input{background:#0e1426;border:1px solid #323b59;color:white}
button{margin-top:12px;border:0;background:#6d74ff;color:white;font-weight:700;cursor:pointer}
.err{color:#ff8d98;min-height:22px;margin-top:10px}
</style></head>
<body><div class="card"><h1>🔐 Web Panel</h1>
<div class="muted">Введите пароль панели управления.</div>
<input id="p" type="password" placeholder="Пароль">
<button onclick="go()">Войти</button><div id="e" class="err"></div></div>
<script>
async function go(){const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('p').value})});const j=await r.json();if(j.ok)location='/';else document.getElementById('e').textContent=j.error||'Ошибка';}
document.getElementById('p').addEventListener('keydown',e=>{if(e.key==='Enter')go()});
</script></body></html>""",
        content_type="text/html",
    )


async def web_api_login(request: web.Request) -> web.Response:
    if not WEB_PANEL_PASSWORD:
        return web.json_response({"ok": True})

    payload = await request.json()
    provided = str(payload.get("password", ""))
    if not hmac.compare_digest(provided, WEB_PANEL_PASSWORD):
        return web.json_response(
            {"ok": False, "error": "Неверный пароль"},
            status=403,
        )

    token = secrets.token_urlsafe(32)
    web_auth_sessions[token] = (
        datetime.now(timezone.utc)
        + timedelta(seconds=WEB_AUTH_SESSION_TTL_SECONDS)
    )
    response = web.json_response({"ok": True})
    response.set_cookie(
        "tg_manager_session",
        token,
        httponly=True,
        samesite="Strict",
        max_age=7 * 86400,
    )
    return response


















async def web_api_accounts_start_login(
    request: web.Request,
) -> web.Response:
    await cleanup_expired_login_flows()
    payload = await request.json()
    phone = normalize_login_phone(str(payload.get("phone", "")))
    name = str(payload.get("name", "")).strip()[:80]

    if len(phone) < 8:
        return web.json_response(
            {"ok": False, "error": "Введите корректный номер"},
            status=400,
        )

    existing_rows = connection.execute(
        """
        SELECT id, phone
        FROM web_accounts
        WHERE COALESCE(deleted_at, '') = ''
        """,
    ).fetchall()
    if any(
        normalize_login_phone(str(row["phone"] or "")) == phone
        for row in existing_rows
    ):
        return web.json_response(
            {"ok": False, "error": "Этот номер уже есть в панели"},
            status=409,
        )

    for old_token, old_flow in list(web_login_flows.items()):
        if normalize_login_phone(str(old_flow.get("phone", ""))) == phone:
            await discard_login_flow(
                old_token,
                archive_reason="login_restarted",
            )

    if len(web_login_flows) >= MAX_PENDING_LOGIN_FLOWS:
        return web.json_response(
            {
                "ok": False,
                "error": (
                    "Уже открыто слишком много авторизаций. "
                    "Завершите начатый вход или подождите 10 минут."
                ),
            },
            status=429,
        )

    token = secrets.token_urlsafe(16)
    session_path = str(SESSIONS_DIR / f"account_{token}")
    try:
        acquire_session_file_lock(session_path)
    except RuntimeError as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=409,
        )
    client = TelegramClient(
        session_path,
        API_ID,
        API_HASH,
        receive_updates=False,
    )

    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except tg_errors.FloodWaitError as error:
        try:
            await client.disconnect()
        except Exception:
            pass
        release_session_file_lock(session_path)
        cleanup_session_base(Path(session_path))
        return web.json_response(
            {
                "ok": False,
                "error": f"Telegram попросил подождать {int(error.seconds)} сек.",
            },
            status=429,
        )
    except Exception as error:
        try:
            await client.disconnect()
        except Exception:
            pass
        release_session_file_lock(session_path)
        cleanup_session_base(Path(session_path))
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )

    web_login_flows[token] = {
        "client": client,
        "phone": phone,
        "name": name,
        "session_path": session_path,
        "phone_code_hash": str(getattr(sent, "phone_code_hash", "") or ""),
        "created_at": datetime.now(timezone.utc),
        "need_password": False,
        "lock": asyncio.Lock(),
    }

    return web.json_response(
        {
            "ok": True,
            "login_token": token,
            "message": "Код отправлен в Telegram",
        }
    )


async def web_api_accounts_confirm_login(
    request: web.Request,
) -> web.Response:
    await cleanup_expired_login_flows()
    payload = await request.json()
    token = str(payload.get("login_token", ""))
    code = str(payload.get("code", "")).strip()
    password = str(payload.get("password", ""))

    flow = web_login_flows.get(token)
    if flow is None:
        return web.json_response(
            {"ok": False, "error": "Авторизация устарела. Начните заново."},
            status=410,
        )

    flow_lock = flow.get("lock")
    if not isinstance(flow_lock, asyncio.Lock):
        return web.json_response(
            {"ok": False, "error": "Сессия авторизации повреждена"},
            status=500,
        )

    async with flow_lock:
        # Повторный двойной клик может прислать второй запрос уже после того,
        # как первый завершил и удалил flow. Не запускаем sign_in второй раз.
        if web_login_flows.get(token) is not flow:
            return web.json_response(
                {
                    "ok": False,
                    "error": "Авторизация уже завершена или устарела.",
                },
                status=410,
            )

        client = flow.get("client")
        if not isinstance(client, TelegramClient):
            await discard_login_flow(
                token,
                archive_reason="login_corrupted",
            )
            return web.json_response(
                {"ok": False, "error": "Сессия авторизации повреждена"},
                status=500,
            )

        try:
            if bool(flow.get("need_password")):
                if not password:
                    return web.json_response(
                        {
                            "ok": False,
                            "need_password": True,
                            "error": "Введите пароль двухэтапной проверки",
                        },
                        status=400,
                    )
                await client.sign_in(password=password)
            else:
                if not code:
                    return web.json_response(
                        {"ok": False, "error": "Введите код Telegram"},
                        status=400,
                    )
                try:
                    await client.sign_in(
                        phone=str(flow["phone"]),
                        code=code,
                        phone_code_hash=(
                            str(flow.get("phone_code_hash", "") or "")
                            or None
                        ),
                    )
                except tg_errors.SessionPasswordNeededError:
                    flow["need_password"] = True
                    return web.json_response(
                        {
                            "ok": True,
                            "need_password": True,
                            "login_token": token,
                            "message": "Нужен пароль двухэтапной проверки",
                        }
                    )

            account_info = await _web_finalize_login(token, flow)
            return web.json_response(
                {
                    "ok": True,
                    "complete": True,
                    "account": account_info,
                }
            )

        except tg_errors.PhoneCodeInvalidError:
            return web.json_response(
                {"ok": False, "error": "Неверный код Telegram"},
                status=400,
            )
        except tg_errors.PhoneCodeExpiredError:
            await discard_login_flow(
                token,
                archive_reason="login_code_expired",
            )
            return web.json_response(
                {"ok": False, "error": "Код истёк. Начните вход заново."},
                status=410,
            )
        except tg_errors.PasswordHashInvalidError:
            return web.json_response(
                {
                    "ok": False,
                    "need_password": True,
                    "error": "Неверный пароль 2FA",
                },
                status=400,
            )
        except Exception as error:
            return web.json_response(
                {"ok": False, "error": str(error)},
                status=400,
            )






async def web_api_account_folders(request: web.Request) -> web.Response:
    account_id = 0
    try:
        account_id = int(request.match_info["account_id"])
        data = await web_account_folders(account_id)
        return web.json_response({"ok": True, **data})
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )
    finally:
        if account_id > 0:
            await web_release_temporary_account_client(account_id)


async def web_api_export_folder(request: web.Request) -> web.Response:
    account_id = 0
    try:
        account_id = int(request.match_info["account_id"])
        folder_id = int(request.match_info["folder_id"])
        client = await web_get_account_client(account_id)
        response = await client(
            tg_functions.messages.GetDialogFiltersRequest()
        )
        folder = next(
            (
                item
                for item in list(getattr(response, "filters", response) or [])
                if isinstance(item, tg_types.DialogFilter)
                and int(getattr(item, "id", 0) or 0) == folder_id
            ),
            None,
        )
        if folder is None:
            raise RuntimeError("Папка не найдена")
        url = await web_export_folder_link(client, folder)
        return web.json_response({"ok": True, "url": url})
    except tg_errors.FloodWaitError as error:
        return web.json_response(
            {
                "ok": False,
                "error": f"FloodWait {int(error.seconds)} сек.",
            },
            status=429,
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )
    finally:
        if account_id > 0:
            await web_release_temporary_account_client(account_id)


async def web_api_export_full_folders(
    request: web.Request,
) -> web.Response:
    account_id = 0
    try:
        account_id = int(request.match_info["account_id"])
        items = await web_export_all_full_folders(account_id)
        return web.json_response({"ok": True, "items": items})
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )
    finally:
        if account_id > 0:
            await web_release_temporary_account_client(account_id)




async def web_index_page(request: web.Request) -> web.Response:
    return web.Response(text=WEB_PANEL_HTML, content_type="text/html")




async def start_web_panel() -> None:
    global web_panel_runner, web_panel_site

    if (
        WEB_PANEL_HOST not in {"127.0.0.1", "localhost", "::1"}
        and not WEB_PANEL_PASSWORD
    ):
        raise RuntimeError(
            "WEB_PANEL_PASSWORD обязателен, если панель слушает не localhost"
        )

    app = create_web_panel_app()
    web_panel_runner = web.AppRunner(app)
    await web_panel_runner.setup()
    web_panel_site = web.TCPSite(
        web_panel_runner,
        WEB_PANEL_HOST,
        WEB_PANEL_PORT,
    )
    await web_panel_site.start()

    panel_url = f"http://{WEB_PANEL_HOST}:{WEB_PANEL_PORT}"
    logger.info("Web Panel: %s", panel_url)
    logger.info("Режим интерфейса: только браузер")

    if WEB_PANEL_AUTO_OPEN and WEB_PANEL_HOST in {
        "127.0.0.1",
        "localhost",
    }:
        asyncio.create_task(asyncio.to_thread(webbrowser.open, panel_url))





# ============================================================
# MULTI ACCOUNT CORE v52
# Поздние определения намеренно переопределяют single-account слой v51.
# ============================================================

CURRENT_ACCOUNT_ID: contextvars.ContextVar[int] = contextvars.ContextVar(
    "current_account_id_v52", default=0
)
CURRENT_ACCOUNT_CLIENT: contextvars.ContextVar[TelegramClient | None] = contextvars.ContextVar(
    "current_account_client_v52", default=None
)


def current_account_id() -> int:
    try:
        return max(0, int(CURRENT_ACCOUNT_ID.get()))
    except (TypeError, ValueError):
        return 0


class _ContextTelegramClientProxy:
    def _client(self) -> TelegramClient:
        client = CURRENT_ACCOUNT_CLIENT.get()
        if client is None:
            raise RuntimeError(
                "Эта Telegram-операция не привязана к аккаунту. "
                "Управляй рабочими аккаунтами через Web Panel."
            )
        return client

    def is_connected(self) -> bool:
        client = CURRENT_ACCOUNT_CLIENT.get()
        return bool(client is not None and client.is_connected())

    async def disconnect(self) -> None:
        client = CURRENT_ACCOUNT_CLIENT.get()
        if client is not None and client.is_connected():
            await client.disconnect()

    def __call__(self, *args, **kwargs):
        return self._client()(*args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._client(), name)


class _ContextEventProxy:
    def __init__(self) -> None:
        self.default = asyncio.Event()
        self.by_account: dict[int, asyncio.Event] = {}

    def event_for(self, account_id: int) -> asyncio.Event:
        account_id = max(0, int(account_id))
        if account_id <= 0:
            return self.default
        return self.by_account.setdefault(account_id, asyncio.Event())

    def _event(self) -> asyncio.Event:
        return self.event_for(current_account_id())

    def set(self) -> None:
        self._event().set()

    def clear(self) -> None:
        self._event().clear()

    def is_set(self) -> bool:
        return self._event().is_set()

    async def wait(self):
        return await self._event().wait()


class _ContextRuntimeState(MutableMapping[str, object]):
    def __init__(self, template: dict[str, object]) -> None:
        self.template = dict(template)
        self.default = dict(template)
        self.by_account: dict[int, dict[str, object]] = {}

    def state_for(self, account_id: int) -> dict[str, object]:
        account_id = max(0, int(account_id))
        if account_id <= 0:
            return self.default
        return self.by_account.setdefault(account_id, dict(self.template))

    def _state(self) -> dict[str, object]:
        return self.state_for(current_account_id())

    def snapshot(self, account_id: int) -> dict[str, object]:
        return dict(self.state_for(account_id))

    def __getitem__(self, key: str) -> object:
        return self._state()[key]

    def __setitem__(self, key: str, value: object) -> None:
        self._state()[key] = value

    def __delitem__(self, key: str) -> None:
        del self._state()[key]

    def __iter__(self):
        return iter(self._state())

    def __len__(self) -> int:
        return len(self._state())

    def get(self, key: str, default=None):
        return self._state().get(key, default)

    def update(self, *args, **kwargs) -> None:
        self._state().update(*args, **kwargs)


# Вся старая логика теперь видит client/runtime/event именно текущего worker.
user_client = _ContextTelegramClientProxy()
pause_requested = _ContextEventProxy()
link_discovery_stop_requested = _ContextEventProxy()
smart_runtime_state = _ContextRuntimeState({
    "phase": "off", "current_task": "", "current_load": "",
    "decision": "Аккаунт остановлен", "next_at": "", "last_action": "",
})
queue_runtime_state = _ContextRuntimeState({
    "phase": "idle", "run_target": 0, "completed": 0, "added": 0,
    "skipped": 0, "current_title": "", "next_at": "",
})
link_runtime_state = _ContextRuntimeState({
    "phase": "idle", "batch_no": 0, "max_batches": 0, "batch_size": 0,
    "pause_seconds": 0, "batch_total": 0, "batch_done": 0,
    "processed": 0, "imported": 0, "cached": 0, "skipped": 0,
    "failed": 0, "current_username": "", "next_at": "",
})

account_worker_tasks: dict[int, asyncio.Task] = {}
web_account_client_locks: dict[int, asyncio.Lock] = {}
account_worker_stop_events: dict[int, asyncio.Event] = {}

# Папочные caches тоже раздельные.
_v52_folder_limits_cache: dict[int, dict[str, object]] = {}
_v52_folder_snapshot_cache: dict[int, dict[str, object]] = {}


def _v52_folder_limits() -> dict[str, object]:
    return _v52_folder_limits_cache.setdefault(current_account_id(), {
        "expires_at": None, "folder_limit": 10, "chats_limit": 100, "premium": False,
    })


def _v52_folder_snapshot() -> dict[str, object]:
    return _v52_folder_snapshot_cache.setdefault(current_account_id(), {
        "expires_at": None, "folders": [],
    })


# ---------- DB migration ----------
def init_database() -> None:
    open_database_connection()
    database_quick_check()
    _init_database_core()
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA wal_autocheckpoint=1000")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS account_settings (
            account_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            value INTEGER NOT NULL,
            PRIMARY KEY (account_id, name)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS account_country_search_state (
            account_id INTEGER NOT NULL,
            country_code TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            cursor INTEGER NOT NULL DEFAULT 0,
            search_count INTEGER NOT NULL DEFAULT 0,
            result_count INTEGER NOT NULL DEFAULT 0,
            new_groups INTEGER NOT NULL DEFAULT 0,
            last_result_count INTEGER NOT NULL DEFAULT 0,
            last_new_groups INTEGER NOT NULL DEFAULT 0,
            last_search_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, country_code)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS account_group_state (
            account_id INTEGER NOT NULL,
            group_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'FOUND',
            folder TEXT NOT NULL DEFAULT 'Новые',
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, group_id)
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_account_group_state_status
        ON account_group_state(account_id, status, updated_at)
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS account_link_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            source_username TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(account_id, username)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS account_operation_state (
            account_id INTEGER NOT NULL,
            operation TEXT NOT NULL,
            risk INTEGER NOT NULL DEFAULT 35,
            success_streak INTEGER NOT NULL DEFAULT 0,
            flood_count INTEGER NOT NULL DEFAULT 0,
            last_flood_seconds INTEGER NOT NULL DEFAULT 0,
            load_mode INTEGER NOT NULL DEFAULT 1,
            last_event TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, operation)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS account_smart_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            operation TEXT NOT NULL,
            event_type TEXT NOT NULL,
            load_mode INTEGER NOT NULL DEFAULT 1,
            floodwait_seconds INTEGER NOT NULL DEFAULT 0,
            details TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    connection.execute(
        "UPDATE account_link_queue SET status='PENDING' WHERE status='PROCESSING'"
    )

    cols={str(r[1]) for r in connection.execute("PRAGMA table_info(web_accounts)").fetchall()}
    for name, sql in {
        "auto_start": "INTEGER NOT NULL DEFAULT 0",
        "last_started_at": "TEXT NOT NULL DEFAULT ''",
        "last_stopped_at": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if name not in cols:
            connection.execute(f"ALTER TABLE web_accounts ADD COLUMN {name} {sql}")
    connection.commit()


# ---------- scoped ui_state ----------
def _v52_state_key(name: str) -> str:
    aid=current_account_id()
    if aid<=0 or name.startswith("dashboard_message_id:") or name.startswith("legacy_keyboard_removed:"):
        return name
    return f"account:{aid}:{name}"


def ui_state_get(name: str, default: str = "") -> str:
    try:
        row=connection.execute("SELECT value FROM ui_state WHERE name=?", (_v52_state_key(name),)).fetchone()
    except sqlite3.OperationalError:
        return default
    return str(row["value"]) if row is not None else default


def ui_state_set(name: str, value: object) -> None:
    connection.execute("""
        INSERT INTO ui_state(name,value) VALUES(?,?)
        ON CONFLICT(name) DO UPDATE SET value=excluded.value
    """, (_v52_state_key(name), str(value)))
    connection.commit()


# ---------- account settings ----------
def ensure_web_account_profile(account_id: int) -> None:
    account_id=int(account_id)
    if account_id<=0:
        return
    for name, default in SETTING_DEFAULTS.items():
        profile_default = 1 if name == 'SMART_MODE' else int(default)
        connection.execute("""
            INSERT OR IGNORE INTO account_settings(account_id,name,value)
            VALUES(?,?,?)
        """, (account_id,name,profile_default))
    count=connection.execute(
        "SELECT COUNT(*) total FROM account_country_search_state WHERE account_id=?",
        (account_id,),
    ).fetchone()
    if int(count["total"] or 0)==0:
        now=utc_now()
        for code in SMART_COUNTRY_ORDER:
            connection.execute("""
                INSERT INTO account_country_search_state(
                    account_id,country_code,enabled,cursor,search_count,result_count,
                    new_groups,last_result_count,last_new_groups,last_search_at,updated_at
                ) VALUES(?,?,?,0,0,0,0,0,0,'',?)
            """, (account_id,code,1 if code=='CZ' else 0,now))
    connection.commit()


def get_runtime_setting(name: str) -> int:
    if name not in SETTING_LIMITS:
        raise KeyError(name)
    aid=current_account_id()
    if aid>0:
        row=connection.execute(
            "SELECT value FROM account_settings WHERE account_id=? AND name=?",
            (aid,name),
        ).fetchone()
    else:
        row=connection.execute("SELECT value FROM app_settings WHERE name=?",(name,)).fetchone()
    fallback = SETTING_DEFAULTS.get(name)
    if row is None and fallback is None:
        raise KeyError(
            f"Для настройки {name} не задано значение по умолчанию"
        )
    value=int(row["value"]) if row is not None else int(fallback)
    lo,hi=SETTING_LIMITS[name]
    return min(hi,max(lo,value))


def set_runtime_setting(name: str, value: int) -> int:
    if name not in SETTING_LIMITS:
        raise KeyError(name)
    lo,hi=SETTING_LIMITS[name]
    value=min(hi,max(lo,int(value)))
    aid=current_account_id()
    if aid>0:
        connection.execute("""
            INSERT INTO account_settings(account_id,name,value) VALUES(?,?,?)
            ON CONFLICT(account_id,name) DO UPDATE SET value=excluded.value
        """,(aid,name,value))
    else:
        connection.execute("""
            INSERT INTO app_settings(name,value) VALUES(?,?)
            ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """,(name,value))
    connection.commit()
    return value


# ---------- per-account countries ----------


def smart_selected_country_codes() -> list[str]:
    aid=current_account_id()
    if aid<=0:
        rows=connection.execute("SELECT country_code FROM smart_country_search_state WHERE enabled=1").fetchall()
    else:
        rows=connection.execute(
            "SELECT country_code FROM account_country_search_state WHERE account_id=? AND enabled=1",
            (aid,),
        ).fetchall()
    selected={str(r["country_code"]).upper() for r in rows}
    return [c for c in SMART_COUNTRY_ORDER if c in selected]


def smart_toggle_country(country_code: str) -> bool:
    code=str(country_code).upper()
    if code not in SMART_COUNTRY_PROFILES:
        raise KeyError(code)
    aid=current_account_id()
    if aid<=0:
        row=connection.execute("SELECT enabled FROM smart_country_search_state WHERE country_code=?",(code,)).fetchone()
        val=0 if row is not None and int(row["enabled"] or 0) else 1
        connection.execute("UPDATE smart_country_search_state SET enabled=?,updated_at=? WHERE country_code=?",(val,utc_now(),code))
    else:
        ensure_web_account_profile(aid)
        row=connection.execute(
            "SELECT enabled FROM account_country_search_state WHERE account_id=? AND country_code=?",
            (aid,code),
        ).fetchone()
        val=0 if row is not None and int(row["enabled"] or 0) else 1
        connection.execute(
            "UPDATE account_country_search_state SET enabled=?,updated_at=? WHERE account_id=? AND country_code=?",
            (val,utc_now(),aid,code),
        )
    connection.commit()
    return bool(val)








# ---------- per-account group status ----------
def _ensure_account_group_state(group_id: int, folder: str | None=None) -> None:
    aid=current_account_id()
    if aid<=0:
        return
    claim = connection.execute(
        """
        SELECT account_id
        FROM group_account_claims
        WHERE group_id = ?
        """,
        (int(group_id),),
    ).fetchone()
    if claim is not None and int(claim["account_id"]) != aid:
        return
    row=connection.execute("SELECT folder FROM groups WHERE id=?",(int(group_id),)).fetchone()
    if row is None:
        return
    folder=((folder or str(row['folder'] or 'Новые')).strip() or 'Новые')[:40]
    now=utc_now()
    connection.execute("""
        INSERT OR IGNORE INTO account_group_state(account_id,group_id,status,folder,reason,created_at,updated_at)
        VALUES(?,?,'FOUND',?,'',?,?)
    """,(aid,int(group_id),folder,now,now))
    connection.commit()


def _effective_group(row):
    if row is None:
        return None
    d=dict(row); aid=current_account_id()
    if aid<=0:
        return d
    st=connection.execute(
        "SELECT status,folder,reason,updated_at FROM account_group_state WHERE account_id=? AND group_id=?",
        (aid,int(d['id'])),
    ).fetchone()
    if st is not None:
        d['status']=str(st['status']); d['folder']=str(st['folder']); d['reason']=str(st['reason']); d['updated_at']=str(st['updated_at'])
    elif str(d.get('status',''))!='SKIPPED_LOW_QUALITY':
        d['status']='FOUND'; d['reason']=''
    return d


def update_group_status(group_id: int, status: str, reason: str='') -> None:
    aid=current_account_id()
    if aid<=0:
        connection.execute("UPDATE groups SET status=?,reason=?,updated_at=? WHERE id=?",(status,reason[:1000],utc_now(),int(group_id)))
    else:
        if status in GLOBAL_CLAIM_HELD_STATUSES and not claim_group_for_account(
            int(group_id),
            aid,
            commit=False,
        ):
            raise GroupClaimConflict(
                "Группа уже закреплена за другим аккаунтом"
            )
        _ensure_account_group_state(group_id)
        connection.execute("UPDATE account_group_state SET status=?,reason=?,updated_at=? WHERE account_id=? AND group_id=?",(status,reason[:1000],utc_now(),aid,int(group_id)))
        if status not in GLOBAL_CLAIM_HELD_STATUSES:
            release_group_claim_for_account(
                int(group_id),
                aid,
                commit=False,
            )
    connection.commit()


def get_group(group_id: int):
    return _effective_group(connection.execute("SELECT * FROM groups WHERE id=?",(int(group_id),)).fetchone())


def get_group_by_telegram_id(telegram_id: int):
    return _effective_group(connection.execute("SELECT * FROM groups WHERE telegram_id=?",(int(telegram_id),)).fetchone())


def get_next_queued_group():
    aid=current_account_id()
    if aid<=0:
        return connection.execute("SELECT * FROM groups WHERE status='QUEUED' ORDER BY updated_at,id LIMIT 1").fetchone()
    row=connection.execute("""
        SELECT g.*
        FROM account_group_state s
        JOIN groups g ON g.id=s.group_id
        JOIN group_account_claims claim
          ON claim.group_id=s.group_id
         AND claim.account_id=s.account_id
        WHERE s.account_id=? AND s.status='QUEUED'
        ORDER BY s.updated_at,g.id LIMIT 1
    """,(aid,)).fetchone()
    return _effective_group(row)




def count_by_status(status: str) -> int:
    aid=current_account_id()
    if aid<=0:
        row=connection.execute("SELECT COUNT(*) total FROM groups WHERE status=?",(status,)).fetchone()
    else:
        row=connection.execute("SELECT COUNT(*) total FROM account_group_state WHERE account_id=? AND status=?",(aid,status)).fetchone()
    return int(row['total'] or 0)






def catalog_status_snapshot() -> dict[str,int]:
    aid=current_account_id()
    if aid<=0:
        table='groups'; where='username IS NOT NULL'; params=()
        status='status'
    else:
        row=connection.execute("""
            SELECT COUNT(*) total,
            SUM(CASE WHEN s.status='FOUND' THEN 1 ELSE 0 END) found,
            SUM(CASE WHEN s.status='QUEUED' THEN 1 ELSE 0 END) queued,
            SUM(CASE WHEN s.status='JOINING' THEN 1 ELSE 0 END) joining,
            SUM(CASE WHEN s.status IN ('FOLDERED','JOINED_NO_FOLDER') THEN 1 ELSE 0 END) added,
            SUM(CASE WHEN s.status='WAITING_APPROVAL' THEN 1 ELSE 0 END) approval,
            SUM(CASE WHEN s.status IN ('SKIPPED_REQUIREMENTS','SKIPPED_READ_ONLY') THEN 1 ELSE 0 END) skipped,
            SUM(CASE WHEN s.status='SKIPPED_LOW_QUALITY' THEN 1 ELSE 0 END) low_quality,
            SUM(CASE WHEN s.status='FAILED' THEN 1 ELSE 0 END) failed
            FROM account_group_state s JOIN groups g ON g.id=s.group_id
            WHERE s.account_id=? AND g.username IS NOT NULL
        """,(aid,)).fetchone()
        return {k:int(row[k] or 0) for k in ('total','found','queued','joining','added','approval','skipped','low_quality','failed')}
    row=connection.execute("""
        SELECT COUNT(*) total,
        SUM(CASE WHEN status='FOUND' THEN 1 ELSE 0 END) found,
        SUM(CASE WHEN status='QUEUED' THEN 1 ELSE 0 END) queued,
        SUM(CASE WHEN status='JOINING' THEN 1 ELSE 0 END) joining,
        SUM(CASE WHEN status IN ('FOLDERED','JOINED_NO_FOLDER') THEN 1 ELSE 0 END) added,
        SUM(CASE WHEN status='WAITING_APPROVAL' THEN 1 ELSE 0 END) approval,
        SUM(CASE WHEN status IN ('SKIPPED_REQUIREMENTS','SKIPPED_READ_ONLY') THEN 1 ELSE 0 END) skipped,
        SUM(CASE WHEN status='SKIPPED_LOW_QUALITY' THEN 1 ELSE 0 END) low_quality,
        SUM(CASE WHEN status='FAILED' THEN 1 ELSE 0 END) failed
        FROM groups WHERE username IS NOT NULL
    """).fetchone()
    return {k:int(row[k] or 0) for k in ('total','found','queued','joining','added','approval','skipped','low_quality','failed')}


def update_group_folder(group_id: int, folder: str) -> None:
    folder=(folder.strip() or 'Новые')[:40]; aid=current_account_id()
    if aid<=0:
        connection.execute("UPDATE groups SET folder=?,updated_at=? WHERE id=?",(folder,utc_now(),int(group_id)))
    else:
        _ensure_account_group_state(group_id,folder)
        connection.execute("UPDATE account_group_state SET folder=?,updated_at=? WHERE account_id=? AND group_id=?",(folder,utc_now(),aid,int(group_id)))
    connection.commit()


CROSS_ACCOUNT_BLOCK_STATUSES = (
    'QUEUED',
    'FOLDERED',
    'JOINED_NO_FOLDER',
    'WAITING_APPROVAL',
    'JOINING',
)

GLOBAL_CLAIM_ACTIVE_STATUSES = (
    'QUEUED',
    'JOINING',
)

GLOBAL_CLAIM_COMPLETED_STATUSES = (
    'FOLDERED',
    'JOINED_NO_FOLDER',
    'WAITING_APPROVAL',
)

GLOBAL_CLAIM_HELD_STATUSES = (
    *GLOBAL_CLAIM_ACTIVE_STATUSES,
    *GLOBAL_CLAIM_COMPLETED_STATUSES,
)


class GroupClaimConflict(RuntimeError):
    """Группа уже закреплена за другим Telegram-аккаунтом."""


def release_stale_global_group_claims(*, commit: bool = True) -> int:
    """Освобождает закрепления, которые больше не подтверждены статусом.

    AUTH_REQUIRED намеренно продолжает удерживать группы: временная проблема
    авторизации не должна передавать уже добавленные группы другому аккаунту.
    LOST/DELETED, напротив, освобождают их для действующих аккаунтов.
    """

    placeholders = ",".join("?" for _ in GLOBAL_CLAIM_HELD_STATUSES)
    cursor = connection.execute(
        f"""
        DELETE FROM group_account_claims AS claim
        WHERE NOT EXISTS (
            SELECT 1
            FROM account_group_state AS state
            JOIN web_accounts AS account ON account.id = state.account_id
            WHERE state.group_id = claim.group_id
              AND state.account_id = claim.account_id
              AND state.status IN ({placeholders})
              AND COALESCE(account.deleted_at, '') = ''
              AND COALESCE(account.account_state, 'READY')
                  NOT IN ('LOST', 'DELETED')
        )
        """,
        GLOBAL_CLAIM_HELD_STATUSES,
    )
    released = max(0, int(cursor.rowcount or 0))
    connection.execute(
        """
        DELETE FROM account_group_state
        WHERE status = 'FOUND'
          AND EXISTS (
              SELECT 1
              FROM group_account_claims AS claim
              WHERE claim.group_id = account_group_state.group_id
                AND claim.account_id <> account_group_state.account_id
          )
        """
    )
    if commit:
        connection.commit()
    return released


def claim_group_for_account(
    group_id: int,
    account_id: int,
    *,
    commit: bool = True,
) -> bool:
    """Атомарно закрепляет одну группу за одним аккаунтом."""

    group_id = int(group_id)
    account_id = int(account_id)
    if group_id <= 0 or account_id <= 0:
        return False

    now = utc_now()
    connection.execute(
        """
        INSERT OR IGNORE INTO group_account_claims (
            group_id, account_id, claimed_at, updated_at
        ) VALUES (?, ?, ?, ?)
        """,
        (group_id, account_id, now, now),
    )
    row = connection.execute(
        """
        SELECT account_id
        FROM group_account_claims
        WHERE group_id = ?
        """,
        (group_id,),
    ).fetchone()
    owned = row is not None and int(row["account_id"]) == account_id
    if owned:
        connection.execute(
            """
            UPDATE group_account_claims
            SET updated_at = ?
            WHERE group_id = ? AND account_id = ?
            """,
            (now, group_id, account_id),
        )
        connection.execute(
            """
            DELETE FROM account_group_state
            WHERE group_id = ?
              AND account_id <> ?
              AND status = 'FOUND'
            """,
            (group_id, account_id),
        )
    if commit:
        connection.commit()
    return owned


def release_group_claim_for_account(
    group_id: int,
    account_id: int,
    *,
    commit: bool = True,
) -> bool:
    """Снимает закрепление только у его текущего владельца."""

    cursor = connection.execute(
        """
        DELETE FROM group_account_claims
        WHERE group_id = ? AND account_id = ?
        """,
        (int(group_id), int(account_id)),
    )
    released = int(cursor.rowcount or 0) > 0
    if commit:
        connection.commit()
    return released


def ensure_global_group_claim_schema() -> dict[str, int]:
    """Создаёт глобальное закрепление и исправляет старые пересечения.

    При миграции уже завершённая обработка важнее JOINING/QUEUED. Если два
    аккаунта успели поставить группу в очередь в старой версии, владельцем
    становится только один, а чужая очередь удаляется. Сами группы и история
    уже выполненных добавлений не удаляются.
    """

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS group_account_claims (
            group_id INTEGER PRIMARY KEY,
            account_id INTEGER NOT NULL,
            claimed_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_group_account_claims_account
        ON group_account_claims(account_id, updated_at)
        """
    )

    released_stale = release_stale_global_group_claims(commit=False)
    placeholders = ",".join("?" for _ in GLOBAL_CLAIM_HELD_STATUSES)
    rows = connection.execute(
        f"""
        SELECT state.group_id, state.account_id
        FROM account_group_state AS state
        JOIN web_accounts AS account ON account.id = state.account_id
        WHERE state.status IN ({placeholders})
          AND COALESCE(account.deleted_at, '') = ''
          AND COALESCE(account.account_state, 'READY')
              NOT IN ('LOST', 'DELETED')
        ORDER BY
            state.group_id,
            CASE state.status
                WHEN 'FOLDERED' THEN 0
                WHEN 'JOINED_NO_FOLDER' THEN 1
                WHEN 'WAITING_APPROVAL' THEN 2
                WHEN 'JOINING' THEN 3
                WHEN 'QUEUED' THEN 4
                ELSE 5
            END,
            state.updated_at,
            state.account_id
        """,
        GLOBAL_CLAIM_HELD_STATUSES,
    ).fetchall()

    now = utc_now()
    seeded = 0
    for row in rows:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO group_account_claims (
                group_id, account_id, claimed_at, updated_at
            ) VALUES (?, ?, ?, ?)
            """,
            (
                int(row["group_id"]),
                int(row["account_id"]),
                now,
                now,
            ),
        )
        seeded += max(0, int(cursor.rowcount or 0))

    # Старые QUEUED/JOINING другого аккаунта больше не являются очередью.
    cursor = connection.execute(
        """
        UPDATE account_group_state
        SET status = 'FOUND',
            reason = 'Освобождено: группа закреплена за другим аккаунтом',
            updated_at = ?
        WHERE status IN ('QUEUED', 'JOINING')
          AND EXISTS (
              SELECT 1
              FROM group_account_claims AS claim
              WHERE claim.group_id = account_group_state.group_id
                AND claim.account_id <> account_group_state.account_id
          )
        """,
        (now,),
    )
    normalized_pending = max(0, int(cursor.rowcount or 0))

    # При аварийном закрытии программа могла остановиться между JOINING и
    # итоговым статусом. На старте workers ещё не запущены, поэтому такое
    # закрепление безопасно возвращается владельцу в QUEUED. Повторный Join
    # для уже вступившего аккаунта обрабатывается как AlreadyParticipant.
    cursor = connection.execute(
        """
        UPDATE account_group_state
        SET status = 'QUEUED',
            reason = 'Возвращено в очередь после перезапуска программы',
            updated_at = ?
        WHERE status = 'JOINING'
          AND EXISTS (
              SELECT 1
              FROM group_account_claims AS claim
              WHERE claim.group_id = account_group_state.group_id
                AND claim.account_id = account_group_state.account_id
          )
        """,
        (now,),
    )
    recovered_joining = max(0, int(cursor.rowcount or 0))

    # Чужие FOUND не должны висеть в карточках мёртвым грузом. После
    # освобождения закрепления они снова создадутся из общего каталога.
    cursor = connection.execute(
        """
        DELETE FROM account_group_state
        WHERE status = 'FOUND'
          AND EXISTS (
              SELECT 1
              FROM group_account_claims AS claim
              WHERE claim.group_id = account_group_state.group_id
                AND claim.account_id <> account_group_state.account_id
          )
        """
    )
    removed_foreign_candidates = max(0, int(cursor.rowcount or 0))
    connection.commit()
    return {
        "seeded": seeded,
        "released_stale": released_stale,
        "normalized_pending": normalized_pending,
        "recovered_joining": recovered_joining,
        "removed_foreign_candidates": removed_foreign_candidates,
    }

def cross_account_repeat_block_enabled() -> bool:
    # v53: повторную обработку между аккаунтами блокируем.
    return True




def _ensure_account_catalog_candidates() -> None:
    aid=current_account_id(); countries=smart_selected_country_codes()
    if aid<=0 or not countries:return
    ph=','.join('?' for _ in countries)
    block_ph=','.join('?' for _ in CROSS_ACCOUNT_BLOCK_STATUSES)
    now=utc_now()
    quality_sql = """
          AND g.status<>'SKIPPED_LOW_QUALITY'
          AND (g.participants_count=0 OR g.participants_count>=?)
    """ if QUALITY_FILTER_ENABLED else ""
    quality_params: tuple[object, ...] = (
        (DEFAULT_MIN_GROUP_MEMBERS,)
        if QUALITY_FILTER_ENABLED
        else ()
    )
    connection.execute(f"""
        INSERT OR IGNORE INTO account_group_state(account_id,group_id,status,folder,reason,created_at,updated_at)
        SELECT ?,g.id,'FOUND',g.folder,'',?,? FROM groups g
        WHERE g.username IS NOT NULL
          AND (
                g.country_code IN ({ph})
                OR EXISTS (
                    SELECT 1 FROM group_country_hits h
                    WHERE h.group_id=g.id
                      AND h.country_code IN ({ph})
                )
          )
          {quality_sql}
          AND NOT EXISTS (
                SELECT 1
                FROM group_account_claims claim
                WHERE claim.group_id = g.id
          )
          AND (
                ? = 0
                OR NOT EXISTS (
                    SELECT 1 FROM account_group_state s2
                    WHERE s2.group_id = g.id
                      AND s2.account_id <> ?
                      AND s2.status IN ({block_ph})
                )
          )
    """,(
        aid,now,now,*countries,*countries,*quality_params,
        1 if cross_account_repeat_block_enabled() else 0,
        aid,*CROSS_ACCOUNT_BLOCK_STATUSES
    ))
    connection.commit()


def queue_catalog_batch(limit: int|None=None) -> tuple[int,int]:
    aid=current_account_id(); batch=max(1,int(limit or current_max_per_run()))
    if aid<=0:
        return _queue_catalog_batch_core(batch)
    release_stale_global_group_claims()
    _ensure_account_catalog_candidates()
    block_ph=','.join('?' for _ in CROSS_ACCOUNT_BLOCK_STATUSES)
    quality_sql = (
        "AND (g.participants_count=0 OR g.participants_count>=?)"
        if QUALITY_FILTER_ENABLED
        else ""
    )
    quality_params: tuple[object, ...] = (
        (DEFAULT_MIN_GROUP_MEMBERS,)
        if QUALITY_FILTER_ENABLED
        else ()
    )
    rows=connection.execute(f"""
        SELECT g.id FROM account_group_state s JOIN groups g ON g.id=s.group_id
        WHERE s.account_id=?
          AND s.status='FOUND'
          AND g.username IS NOT NULL
          {quality_sql}
          AND NOT EXISTS (
                SELECT 1
                FROM group_account_claims claim
                WHERE claim.group_id = g.id
          )
          AND (
                ? = 0
                OR NOT EXISTS (
                    SELECT 1 FROM account_group_state s2
                    WHERE s2.group_id = g.id
                      AND s2.account_id <> ?
                      AND s2.status IN ({block_ph})
                )
          )
        ORDER BY g.relevance DESC,g.participants_count DESC,s.updated_at,g.id LIMIT ?
    """,(
        aid,*quality_params,
        1 if cross_account_repeat_block_enabled() else 0,
        aid,*CROSS_ACCOUNT_BLOCK_STATUSES,batch
    )).fetchall()
    queued = 0
    now = utc_now()
    for r in rows:
        group_id = int(r['id'])
        if not claim_group_for_account(group_id, aid, commit=False):
            continue
        cursor = connection.execute(
            """
            UPDATE account_group_state
            SET status='QUEUED', reason='', updated_at=?
            WHERE account_id=? AND group_id=? AND status='FOUND'
            """,
            (now, aid, group_id),
        )
        if int(cursor.rowcount or 0) > 0:
            queued += 1
        else:
            release_group_claim_for_account(
                group_id,
                aid,
                commit=False,
            )
    connection.commit()
    rem=connection.execute(f"""
        SELECT COUNT(*) total
        FROM account_group_state s JOIN groups g ON g.id=s.group_id
        WHERE s.account_id=?
          AND s.status='FOUND'
          AND g.username IS NOT NULL
          AND NOT EXISTS (
                SELECT 1
                FROM group_account_claims claim
                WHERE claim.group_id = g.id
          )
          AND (
                ? = 0
                OR NOT EXISTS (
                    SELECT 1 FROM account_group_state s2
                    WHERE s2.group_id = g.id
                      AND s2.account_id <> ?
                      AND s2.status IN ({block_ph})
                )
          )
    """,(
        aid,
        1 if cross_account_repeat_block_enabled() else 0,
        aid,*CROSS_ACCOUNT_BLOCK_STATUSES
    )).fetchone()
    return queued,int(rem['total'] or 0)




# Search save/result overrides: keep shared group data, attach account state.
def save_search_result(*args, **kwargs):
    row_id=_save_search_result_core(*args, **kwargs)
    if current_account_id()>0:
        folder=kwargs.get('folder')
        if folder is None and len(args)>=2: folder=args[1]
        _ensure_account_group_state(int(row_id), str(folder or 'Новые'))
    return row_id


def catalog_rows_for_expression(*args, **kwargs):
    rows=_catalog_rows_for_expression_core(*args, **kwargs)
    if current_account_id()>0:
        return [_effective_group(r) for r in rows]
    return rows


# ---------- per-account Smart risk ----------
def _smart_ensure_operation_row(operation: str):
    aid=current_account_id()
    if aid<=0:
        row=connection.execute("SELECT * FROM smart_operation_state WHERE operation=?",(operation,)).fetchone()
        if row is None:
            connection.execute("INSERT INTO smart_operation_state(operation,risk,success_streak,flood_count,last_flood_seconds,load_mode,last_event,updated_at) VALUES(?,35,0,0,0,1,'',?)",(operation,utc_now()));connection.commit()
            row=connection.execute("SELECT * FROM smart_operation_state WHERE operation=?",(operation,)).fetchone()
        return row
    row=connection.execute("SELECT * FROM account_operation_state WHERE account_id=? AND operation=?",(aid,operation)).fetchone()
    if row is None:
        connection.execute("INSERT INTO account_operation_state(account_id,operation,risk,success_streak,flood_count,last_flood_seconds,load_mode,last_event,updated_at) VALUES(?,?,35,0,0,0,1,'',?)",(aid,operation,utc_now()));connection.commit()
        row=connection.execute("SELECT * FROM account_operation_state WHERE account_id=? AND operation=?",(aid,operation)).fetchone()
    return row


def smart_operation_state(operation: str) -> dict[str,int|str]:
    row=_smart_ensure_operation_row(operation); risk=int(row['risk'] or 0)
    return {'risk':risk,'success_streak':int(row['success_streak'] or 0),'flood_count':int(row['flood_count'] or 0),'last_flood_seconds':int(row['last_flood_seconds'] or 0),'load_mode':int(row['load_mode'] or 1),'last_event':str(row['last_event'] or '')}


def _v52_update_operation(operation: str, sql_set: str, values: tuple) -> None:
    aid=current_account_id()
    if aid<=0:
        connection.execute(f"UPDATE smart_operation_state SET {sql_set} WHERE operation=?",(*values,operation))
    else:
        connection.execute(f"UPDATE account_operation_state SET {sql_set} WHERE account_id=? AND operation=?",(*values,aid,operation))
    connection.commit()


def smart_record_event(operation: str,event_type: str,*,details: str='',floodwait_seconds: int=0,load_mode: int|None=None)->None:
    if load_mode is None:
        load_mode=smart_effective_load(operation); load_mode=SMART_LOAD_LOW if load_mode<0 else load_mode
    aid=current_account_id()
    if aid<=0:
        connection.execute("INSERT INTO smart_events(operation,event_type,load_mode,floodwait_seconds,details,created_at) VALUES(?,?,?,?,?,?)",(operation,event_type,int(load_mode),max(0,int(floodwait_seconds)),details[:1000],utc_now()))
    else:
        connection.execute("INSERT INTO account_smart_events(account_id,operation,event_type,load_mode,floodwait_seconds,details,created_at) VALUES(?,?,?,?,?,?,?)",(aid,operation,event_type,int(load_mode),max(0,int(floodwait_seconds)),details[:1000],utc_now()))
    connection.commit()


def smart_record_floodwait(operation: str, seconds: int)->None:
    seconds=max(1,int(seconds)); penalty=10 if seconds<=60 else 20 if seconds<=600 else 35 if seconds<=3600 else 50
    row=_smart_ensure_operation_row(operation); risk=min(100,int(row['risk'] or 0)+penalty)
    _v52_update_operation(operation,"risk=?,success_streak=0,flood_count=flood_count+1,last_flood_seconds=?,load_mode=0,last_event=?,updated_at=?",(risk,seconds,f"FloodWait {seconds} сек.",utc_now()))
    smart_record_event(operation,'FLOODWAIT',details=f'Telegram потребовал паузу {seconds} сек.',floodwait_seconds=seconds,load_mode=SMART_LOAD_LOW)


def smart_record_success(operation: str,*,amount: int=1,details: str='')->None:
    row=_smart_ensure_operation_row(operation); streak=int(row['success_streak'] or 0)+1; risk=max(0,int(row['risk'] or 0)-(3 if streak<5 else 5))
    _v52_update_operation(operation,"risk=?,success_streak=?,last_event=?,updated_at=?",(risk,streak,details[:300] or f'Успешно: {amount}',utc_now()))
    smart_record_event(operation,'SUCCESS',details=details or f'Успешно: {amount}')


def smart_effective_load(operation: str)->int:
    resume=floodwait_resume_at(operation); now=datetime.now(timezone.utc)
    if resume is not None and resume>now:return -1
    state=smart_operation_state(operation); risk=int(state['risk']); max_mode=get_runtime_setting('SMART_MAX_LOAD')
    mode=SMART_LOAD_LOW if risk>=60 else min(SMART_LOAD_MEDIUM,max_mode) if risk>=30 else min(SMART_LOAD_HIGH,max_mode)
    _v52_update_operation(operation,'load_mode=?',(mode,))
    return mode


# ---------- account link queue ----------
def seed_catalog_link_queue(source_limit: int=500)->tuple[int,int,int]:
    aid=current_account_id()
    if aid<=0:return _seed_catalog_link_queue_core(source_limit)
    countries=smart_selected_country_codes()
    if not countries:return 0,0,0
    ph=','.join('?' for _ in countries)
    rows=connection.execute(f"SELECT id,username,about FROM groups WHERE about<>'' AND country_code IN ({ph}) ORDER BY updated_at DESC LIMIT ?",(*countries,max(1,int(source_limit)))).fetchall()
    discovered=inserted=0; now=utc_now()
    for row in rows:
        source=str(row['username'] or '')
        for username in extract_public_usernames(str(row['about'] or '')):
            if username==source.lower():continue
            discovered+=1; before=connection.total_changes
            connection.execute("INSERT OR IGNORE INTO account_link_queue(account_id,username,source_username,status,attempts,last_error,created_at,updated_at) VALUES(?,?,?,'PENDING',0,'',?,?)",(aid,username,source,now,now))
            if connection.total_changes>before:inserted+=1
    connection.commit(); return len(rows),discovered,inserted




def catalog_link_queue_counts()->dict[str,int]:
    aid=current_account_id()
    if aid<=0:
        rows=connection.execute("SELECT status,COUNT(*) total FROM catalog_link_queue GROUP BY status").fetchall()
    else:
        rows=connection.execute("SELECT status,COUNT(*) total FROM account_link_queue WHERE account_id=? GROUP BY status",(aid,)).fetchall()
    d={str(r['status']):int(r['total']) for r in rows}; d['TOTAL']=sum(d.values()); return d


def next_catalog_link_batch(limit: int):
    aid=current_account_id()
    if aid<=0:return list(connection.execute("SELECT * FROM catalog_link_queue WHERE status='PENDING' ORDER BY created_at,id LIMIT ?",(max(1,int(limit)),)).fetchall())
    return list(connection.execute("SELECT * FROM account_link_queue WHERE account_id=? AND status='PENDING' ORDER BY created_at,id LIMIT ?",(aid,max(1,int(limit)))).fetchall())


def update_catalog_link_item(item_id: int,status: str,*,error: str='',increment_attempts: bool=False)->None:
    aid=current_account_id(); inc=1 if increment_attempts else 0
    if aid<=0:
        connection.execute("UPDATE catalog_link_queue SET status=?,last_error=?,attempts=attempts+?,updated_at=? WHERE id=?",(status,error[:500],inc,utc_now(),int(item_id)))
    else:
        connection.execute("UPDATE account_link_queue SET status=?,last_error=?,attempts=attempts+?,updated_at=? WHERE account_id=? AND id=?",(status,error[:500],inc,utc_now(),aid,int(item_id)))
    connection.commit()


# ---------- per-account folder caches ----------
async def get_dialog_folder_limits(*,force_refresh: bool=False)->tuple[int,int,bool]:
    cache=_v52_folder_limits(); now=datetime.now(timezone.utc); expires=cache.get('expires_at')
    if not force_refresh and isinstance(expires,datetime) and expires>now:
        return int(cache['folder_limit']),int(cache['chats_limit']),bool(cache['premium'])
    account=await user_client.get_me(); premium=bool(getattr(account,'premium',False)); folder_limit=30 if premium else 10; chats_limit=200 if premium else 100
    try:
        app=await user_client(tg_functions.help.GetAppConfigRequest(hash=0)); payload=_json_value_to_python(getattr(app,'config',None))
        if isinstance(payload,dict):
            folder_limit=max(1,int(payload.get('dialog_filters_limit_premium' if premium else 'dialog_filters_limit_default',folder_limit)))
            chats_limit=max(1,int(payload.get('dialog_filters_chats_limit_premium' if premium else 'dialog_filters_chats_limit_default',chats_limit)))
    except Exception as error:
        if is_session_loss_error(error):
            raise
    cache.update({'expires_at':now+timedelta(hours=6),'folder_limit':folder_limit,'chats_limit':chats_limit,'premium':premium})
    return folder_limit,chats_limit,premium


async def get_editable_dialog_folders(*,force_refresh: bool=False):
    cache=_v52_folder_snapshot(); now=datetime.now(timezone.utc); expires=cache.get('expires_at'); cached=cache.get('folders')
    if not force_refresh and isinstance(expires,datetime) and expires>now and isinstance(cached,list):return list(cached)
    response=await user_client(tg_functions.messages.GetDialogFiltersRequest())
    raw_filters=list(getattr(response,'filters',response) or [])
    aid=current_account_id()
    if aid>0:
        save_account_dialog_folder_snapshot(aid,raw_filters)
    folders=[x for x in raw_filters if _is_editable_dialog_folder(x)]
    folders.sort(key=lambda x:int(getattr(x,'id',0) or 0)); cache.update({'expires_at':now+timedelta(seconds=8),'folders':folders}); return folders


def invalidate_folder_snapshot()->None:
    cache=_v52_folder_snapshot(); cache['expires_at']=None; cache['folders']=[]


# ============================================================
# ВОССТАНОВЛЕНИЕ ПОСЛЕ ПОТЕРИ TELEGRAM-АККАУНТА
# ============================================================

RECOVERABLE_ACCOUNT_STATUSES = (
    "FOLDERED",
    "JOINED_NO_FOLDER",
    "WAITING_APPROVAL",
    "JOINING",
)

LEGACY_RECOVERY_STATUSES = (
    "FOLDERED",
    "JOINED_NO_FOLDER",
    "WAITING_APPROVAL",
    "JOINING",
    "QUEUED",
)


def ensure_recovery_schema() -> None:
    """Миграция v54 без удаления каталога."""

    web_cols = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(web_accounts)"
        ).fetchall()
    }
    for name, ddl in {
        "account_state": "TEXT NOT NULL DEFAULT 'READY'",
        "lost_at": "TEXT NOT NULL DEFAULT ''",
        "last_reconciled_at": "TEXT NOT NULL DEFAULT ''",
        "last_reconcile_note": "TEXT NOT NULL DEFAULT ''",
        "deleted_at": "TEXT NOT NULL DEFAULT ''",
        # Это реальные папки, полученные через messages.getDialogFilters.
        # Раньше карточка аккаунта показывала число папок, в которые бот уже
        # что-то добавил, поэтому вручную созданная папка выглядела невидимой.
        "telegram_folder_count": "INTEGER NOT NULL DEFAULT 0",
        "telegram_editable_folder_count": "INTEGER NOT NULL DEFAULT 0",
        "telegram_shared_folder_count": "INTEGER NOT NULL DEFAULT 0",
        "telegram_folders_checked_at": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if name not in web_cols:
            connection.execute(
                f"ALTER TABLE web_accounts ADD COLUMN {name} {ddl}"
            )

    state_cols = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(account_group_state)"
        ).fetchall()
    }
    for name, ddl in {
        "previous_status": "TEXT NOT NULL DEFAULT ''",
        "lost_at": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if name not in state_cols:
            connection.execute(
                f"ALTER TABLE account_group_state ADD COLUMN {name} {ddl}"
            )

    group_cols = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(groups)"
        ).fetchall()
    }
    for name, ddl in {
        "legacy_previous_status": "TEXT NOT NULL DEFAULT ''",
        "legacy_lost_at": "TEXT NOT NULL DEFAULT ''",
    }.items():
        if name not in group_cols:
            connection.execute(
                f"ALTER TABLE groups ADD COLUMN {name} {ddl}"
            )

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS account_folder_exports (
            account_id INTEGER NOT NULL,
            folder_id INTEGER NOT NULL,
            folder_title TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            chat_count INTEGER NOT NULL DEFAULT 0,
            chats_limit INTEGER NOT NULL DEFAULT 0,
            exported_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, folder_id)
        )
        """
    )

    # Старые версии записывали FOLDERED прямо в общей таблице groups.
    # После потери старого аккаунта эти статусы больше не означают,
    # что группа реально находится в действующем аккаунте.
    marker = connection.execute(
        """
        SELECT value
        FROM ui_state
        WHERE name = 'v54_legacy_foldered_released'
        """
    ).fetchone()

    if marker is None:
        now = utc_now()
        placeholders = ",".join("?" for _ in LEGACY_RECOVERY_STATUSES)

        rows = connection.execute(
            f"""
            SELECT id, status
            FROM groups
            WHERE status IN ({placeholders})
            """,
            LEGACY_RECOVERY_STATUSES,
        ).fetchall()

        for row in rows:
            connection.execute(
                """
                UPDATE groups
                SET legacy_previous_status = ?,
                    legacy_lost_at = ?,
                    status = 'FOUND',
                    reason = 'Возвращено в общий каталог после перехода на multi-account',
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    str(row["status"]),
                    now,
                    now,
                    int(row["id"]),
                ),
            )

        connection.execute(
            """
            INSERT INTO ui_state (name, value)
            VALUES ('v54_legacy_foldered_released', ?)
            ON CONFLICT(name) DO UPDATE SET value = excluded.value
            """,
            (str(len(rows)),),
        )

    connection.commit()


def legacy_recovery_count() -> int:
    row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM groups
        WHERE legacy_previous_status IN (
            'FOLDERED',
            'JOINED_NO_FOLDER',
            'WAITING_APPROVAL',
            'JOINING',
            'QUEUED'
        )
        """
    ).fetchone()
    return int(row["total"] or 0)


def account_lost_groups_count(account_id: int) -> int:
    row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM account_group_state
        WHERE account_id = ?
          AND status IN ('ACCOUNT_LOST', 'MISSING_FROM_ACCOUNT')
        """,
        (int(account_id),),
    ).fetchone()
    return int(row["total"] or 0)


def account_cached_folder_links_count(account_id: int) -> int:
    row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM account_folder_exports
        WHERE account_id = ?
          AND url <> ''
        """,
        (int(account_id),),
    ).fetchone()
    return int(row["total"] or 0)


def account_cached_folder_exports(account_id: int) -> list[dict[str, object]]:
    rows = connection.execute(
        """
        SELECT folder_id, folder_title, url, chat_count,
               chats_limit, exported_at, updated_at
        FROM account_folder_exports
        WHERE account_id = ?
          AND url <> ''
        ORDER BY folder_id
        """,
        (int(account_id),),
    ).fetchall()

    result: list[dict[str, object]] = []
    for row in rows:
        limit_value = int(row["chats_limit"] or 0)
        used = int(row["chat_count"] or 0)
        percent = (
            int(round((used / max(1, limit_value)) * 100))
            if limit_value
            else 0
        )
        result.append(
            {
                "id": int(row["folder_id"]),
                "title": str(row["folder_title"] or "Папка"),
                "used": used,
                "limit": limit_value,
                "percent": percent,
                "full": True,
                "url": str(row["url"] or ""),
                "cached": True,
                "exported_at": str(row["exported_at"] or ""),
            }
        )
    return result


def save_account_folder_export(
    account_id: int,
    folder_id: int,
    folder_title: str,
    url: str,
    *,
    chat_count: int = 0,
    chats_limit: int = 0,
) -> None:
    if account_id <= 0 or not url:
        return
    now = utc_now()
    connection.execute(
        """
        INSERT INTO account_folder_exports (
            account_id, folder_id, folder_title, url,
            chat_count, chats_limit, exported_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, folder_id) DO UPDATE SET
            folder_title = excluded.folder_title,
            url = excluded.url,
            chat_count = excluded.chat_count,
            chats_limit = excluded.chats_limit,
            exported_at = CASE
                WHEN account_folder_exports.exported_at = ''
                THEN excluded.exported_at
                ELSE account_folder_exports.exported_at
            END,
            updated_at = excluded.updated_at
        """,
        (
            int(account_id),
            int(folder_id),
            str(folder_title)[:80],
            str(url),
            max(0, int(chat_count)),
            max(0, int(chats_limit)),
            now,
            now,
        ),
    )
    connection.commit()


def account_id_for_client(client: TelegramClient) -> int:
    for account_id, existing in web_account_clients.items():
        if existing is client:
            return int(account_id)
    return 0


def is_session_loss_error(error: Exception) -> bool:
    name = type(error).__name__
    if name in {
        "AuthKeyUnregisteredError",
        "AuthKeyDuplicatedError",
        "SessionRevokedError",
        "UserDeactivatedError",
        "UserDeactivatedBanError",
    }:
        return True

    value = str(error).upper()
    return any(
        marker in value
        for marker in (
            "AUTH_KEY_UNREGISTERED",
            "AUTH_KEY_DUPLICATED",
            "SESSION_REVOKED",
            "USER_DEACTIVATED",
            "USER_DEACTIVATED_BAN",
            "AUTHORIZATION HAS BEEN INVALIDATED",
            "USER TERMINATING ALL SESSIONS",
            "СЕССИЯ АККАУНТА БОЛЬШЕ НЕ АВТОРИЗОВАНА",
        )
    )


def mark_account_lost_state(
    account_id: int,
    reason: str = "Telegram-сессия недоступна",
) -> dict[str, int]:
    """Освобождает группы потерянного аккаунта, но сохраняет историю."""

    account_id = int(account_id)
    now = utc_now()

    recoverable = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM account_group_state
        WHERE account_id = ?
          AND status IN (
              'FOLDERED',
              'JOINED_NO_FOLDER',
              'WAITING_APPROVAL',
              'JOINING'
          )
        """,
        (account_id,),
    ).fetchone()
    recoverable_count = int(recoverable["total"] or 0)

    # Эти группы действительно могли находиться в потерянном аккаунте.
    # Сохраняем прежний статус и переводим в ACCOUNT_LOST.
    connection.execute(
        """
        UPDATE account_group_state
        SET previous_status = status,
            status = 'ACCOUNT_LOST',
            lost_at = ?,
            reason = ?,
            updated_at = ?
        WHERE account_id = ?
          AND status IN (
              'FOLDERED',
              'JOINED_NO_FOLDER',
              'WAITING_APPROVAL',
              'JOINING'
          )
        """,
        (
            now,
            str(reason)[:900],
            now,
            account_id,
        ),
    )

    # FOUND/QUEUED ничего не добавляли в аккаунт.
    # Удаляем только их локальные состояния — сами группы остаются
    # в общей таблице groups и могут быть взяты другим аккаунтом.
    pending = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM account_group_state
        WHERE account_id = ?
          AND status IN ('FOUND', 'QUEUED')
        """,
        (account_id,),
    ).fetchone()
    released_pending = int(pending["total"] or 0)

    connection.execute(
        """
        DELETE FROM account_group_state
        WHERE account_id = ?
          AND status IN ('FOUND', 'QUEUED')
        """,
        (account_id,),
    )

    # LOST означает явное подтверждение, что этот аккаунт больше не должен
    # удерживать ни очередь, ни уже добавленные группы.
    connection.execute(
        """
        DELETE FROM group_account_claims
        WHERE account_id = ?
        """,
        (account_id,),
    )

    connection.execute(
        """
        UPDATE web_accounts
        SET account_state = 'LOST',
            lost_at = ?,
            enabled = 0,
            last_stopped_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (now, now, now, account_id),
    )
    connection.commit()

    try:
        account_session_event(
            account_id,
            "MANUAL_LOST",
            reason,
        )
    except Exception:
        pass

    return {
        "lost_groups": recoverable_count,
        "released_pending": released_pending,
    }


async def mark_account_lost(
    account_id: int,
    reason: str = "Telegram-сессия недоступна",
) -> dict[str, int]:
    account_id = int(account_id)

    stop = account_stop_event(account_id)
    stop.set()
    pause_requested.event_for(account_id).set()
    link_discovery_stop_requested.event_for(account_id).set()

    task = account_worker_tasks.get(account_id)
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug(
                "Worker потерянного аккаунта завершился с ошибкой",
                exc_info=True,
            )

    client = web_account_clients.pop(account_id, None)
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass

    return mark_account_lost_state(account_id, reason)





async def web_export_folder_link(
    client: TelegramClient,
    folder: object,
) -> str:
    url = await _web_export_folder_link_core(client, folder)

    account_id = account_id_for_client(client)
    if account_id > 0 and url:
        try:
            _, chats_limit, _ = await web_get_folder_limits(client)
            save_account_folder_export(
                account_id,
                int(getattr(folder, "id", 0) or 0),
                _web_title_value(folder),
                url,
                chat_count=len(_web_folder_peer_ids(folder)),
                chats_limit=chats_limit,
            )
        except Exception:
            logger.debug(
                "Не удалось локально сохранить ссылку папки",
                exc_info=True,
            )
    return url


async def web_account_folders(account_id: int) -> dict[str, object]:
    account_id = int(account_id)
    row = web_account_row(account_id)

    if (
        row is not None
        and str(row["account_state"] or "READY") == "LOST"
    ):
        cached = account_cached_folder_exports(account_id)
        return {
            "account_id": account_id,
            "premium": False,
            "folder_limit": 0,
            "chats_limit": 0,
            "full_percent": WEB_FULL_FOLDER_PERCENT,
            "folders": cached,
            "account_lost": True,
            "cached_only": True,
        }

    data = await _web_account_folders_core(account_id)
    for item in list(data.get("folders", []) or []):
        url = str(item.get("url", "") or "")
        if not url:
            continue
        save_account_folder_export(
            account_id,
            int(item.get("id", 0) or 0),
            str(item.get("title", "") or ""),
            url,
            chat_count=int(item.get("used", 0) or 0),
            chats_limit=int(item.get("limit", 0) or 0),
        )

    data["account_lost"] = False
    data["cached_only"] = False
    return data


async def web_export_all_full_folders(
    account_id: int,
) -> list[dict[str, object]]:
    account_id = int(account_id)
    row = web_account_row(account_id)

    if (
        row is not None
        and str(row["account_state"] or "READY") == "LOST"
    ):
        return [
            {
                **item,
                "ok": bool(item.get("url")),
            }
            for item in account_cached_folder_exports(account_id)
        ]

    results = await _web_export_all_full_folders_core(account_id)
    for item in results:
        if not bool(item.get("ok")):
            continue
        url = str(item.get("url", "") or "")
        if not url:
            continue
        save_account_folder_export(
            account_id,
            int(item.get("id", 0) or 0),
            str(item.get("title", "") or ""),
            url,
            chat_count=int(item.get("used", 0) or 0),
            chats_limit=int(item.get("limit", 0) or 0),
        )
    return results


async def maybe_backup_just_filled_folder(
    folder_plan: dict[str, object],
    actual_folder: str,
) -> None:
    """Когда папка стала заполненной — автоматически сохраняет share-link."""

    account_id = current_account_id()
    client = CURRENT_ACCOUNT_CLIENT.get()
    if account_id <= 0 or client is None:
        return

    chats_limit = max(
        1,
        int(folder_plan.get("chats_limit", 0) or 0),
    )
    kind = str(folder_plan.get("kind", ""))

    if kind == "existing":
        folder = folder_plan.get("folder")
        if not isinstance(folder, tg_types.DialogFilter):
            return
        before = dialog_folder_usage(folder)
        after = before + 1
        folder_id = int(getattr(folder, "id", 0) or 0)

    elif kind == "new":
        after = 1
        folder_id = int(folder_plan.get("folder_id", 0) or 0)

    else:
        return

    percent = int(round((after / chats_limit) * 100))
    if percent < WEB_FULL_FOLDER_PERCENT:
        return

    try:
        response = await client(
            tg_functions.messages.GetDialogFiltersRequest()
        )
        folder = next(
            (
                item
                for item in list(
                    getattr(response, "filters", response) or []
                )
                if isinstance(item, tg_types.DialogFilter)
                and int(getattr(item, "id", 0) or 0) == folder_id
            ),
            None,
        )
        if folder is None:
            return

        await web_export_folder_link(client, folder)

    except tg_errors.FloodWaitError:
        # Backup ссылки никогда не должен останавливать основную очередь.
        logger.info(
            "Автоэкспорт заполненной папки отложен из-за FloodWait"
        )
    except Exception as error:
        if is_session_loss_error(error):
            raise
        logger.debug(
            "Не удалось автоматически сохранить ссылку заполненной папки %s",
            actual_folder,
            exc_info=True,
        )


# ---------- Context helpers / worker lifecycle ----------
def _ctx(account_id: int, client: TelegramClient|None=None):
    return CURRENT_ACCOUNT_ID.set(int(account_id)),CURRENT_ACCOUNT_CLIENT.set(client)

def _ctx_reset(tokens):
    a,c=tokens; CURRENT_ACCOUNT_CLIENT.reset(c); CURRENT_ACCOUNT_ID.reset(a)

def account_stop_event(account_id: int)->asyncio.Event:
    return account_worker_stop_events.setdefault(int(account_id),asyncio.Event())

def account_worker_running(account_id: int)->bool:
    task=account_worker_tasks.get(int(account_id)); return bool(task is not None and not task.done())


def account_worker_done(
    account_id: int,
    task: asyncio.Task,
) -> None:
    if account_worker_tasks.get(int(account_id)) is task:
        account_worker_tasks.pop(int(account_id), None)

    if task.cancelled():
        return
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error is not None:
        logger.error(
            "Account worker %s аварийно завершился",
            account_id,
            exc_info=(type(error), error, error.__traceback__),
        )








async def account_smart_worker(account_id: int, client: TelegramClient)->None:
    account_id=int(account_id); stop=account_stop_event(account_id); tokens=_ctx(account_id,client)
    try:
        ensure_web_account_profile(account_id)
        if not selected_folder_title():
            row=web_account_row(account_id); set_selected_folder(0,(str(row['name'] or '') if row else 'Новые')[:12] or 'Новые')
        while not stop.is_set():
            try:
                # Каналы-источники перечитываются постоянно, пока этот
                # аккаунт явно запущен. Сканирование встроено в тот же worker,
                # поэтому одна Telegram-session не используется параллельно.
                source_due = recurring_source_due_row(account_id)
                if (
                    source_due is not None
                    and not smart_emergency_stopped()
                    and smart_operation_available("source_rescan")
                ):
                    source_title = str(
                        source_due["title"]
                        or source_due["username"]
                        or "канал"
                    )
                    smart_runtime_state.update({
                        "phase": "running",
                        "current_task": "📡 Каналы-источники",
                        "current_load": "🟢 По одному",
                        "decision": (
                            "Проверяю новые публикации: "
                            f"{short_text(source_title, 42)}"
                        ),
                    })
                    smart_mark_action("source_rescan")
                    result = await recurring_source_scan_one(
                        client,
                        account_id,
                    )
                    smart_set_next_allowed(
                        "source_rescan",
                        SOURCE_RESCAN_BETWEEN_SOURCES_SECONDS,
                    )
                    if result is not None and not result.get("error"):
                        smart_record_success(
                            "source_rescan",
                            amount=int(result.get("new_groups", 0) or 0),
                            details=(
                                f"@{result.get('source', '')}: "
                                f"сообщений {result.get('messages', 0)}, "
                                f"ссылок {result.get('links', 0)}, "
                                f"новых групп +{result.get('new_groups', 0)}"
                            ),
                        )
                    elif result is not None:
                        smart_runtime_state.update({
                            "phase": "idle",
                            "current_task": "📡 Каналы-источники",
                            "decision": (
                                "Источник отложен после ошибки: "
                                f"{short_text(str(result.get('error', '')), 80)}"
                            ),
                        })
                    await asyncio.sleep(1)
                    continue

                # V70: отдельный режим общего наполнения каталога.
                # Он работает независимо от SMART_MODE: выбранный аккаунт
                # занимается только поиском по своим странам/фразам.
                # FloodWait и пауза поиска этого аккаунта соблюдаются полностью.
                if catalog_fill_active_for_account(account_id):
                    if smart_emergency_stopped():
                        smart_runtime_state.update({
                            'phase':'emergency',
                            'current_task':'🌐 Наполнение каталога',
                            'decision':'Аварийный стоп этого аккаунта'
                        })
                        await asyncio.sleep(2)
                        continue

                    if not smart_country_mode_enabled():
                        catalog_fill_account_event(
                            account_id,
                            'Нет выбранных стран поиска'
                        )
                        smart_runtime_state.update({
                            'phase':'idle',
                            'current_task':'🌐 Наполнение каталога',
                            'decision':'Для общего поиска не выбрана страна'
                        })
                        await asyncio.sleep(2)
                        continue

                    # Для общего поиска фраза резервируется за аккаунтом
                    # заранее. Поэтому остальные аккаунты сразу видят уже
                    # следующую свободную фразу, даже пока этот ждёт паузу.
                    next_item=smart_claim_next_country_search()
                    if next_item is None:
                        catalog_fill_account_event(
                            account_id,
                            'Нет включённых поисковых фраз'
                        )
                        smart_runtime_state.update({
                            'phase':'idle',
                            'current_task':'🌐 Наполнение каталога',
                            'decision':'У выбранных стран нет включённых фраз'
                        })
                        await asyncio.sleep(2)
                        continue

                    if not smart_operation_available('search'):
                        smart_runtime_state.update({
                            'phase':'idle',
                            'current_task':'🌐 Наполнение каталога',
                            'decision':(
                                f"Следующий общий поиск: "
                                f"{short_text(str(next_item['query']), 32)} · "
                                f"{smart_operation_wait_text('search')}"
                            )
                        })
                        await asyncio.sleep(2)
                        continue

                    mode=smart_effective_load('search')
                    if mode < 0:
                        smart_runtime_state.update({
                            'phase':'idle',
                            'current_task':'🌐 Наполнение каталога',
                            'decision':smart_operation_wait_text('search')
                        })
                        await asyncio.sleep(2)
                        continue

                    await _account_search_cycle(mode)
                    await asyncio.sleep(1)
                    continue

                if not smart_enabled():
                    smart_runtime_state.update({'phase':'idle','current_task':'','decision':'Smart Mode выключен'}); await asyncio.sleep(2); continue
                if smart_emergency_stopped():
                    smart_runtime_state.update({'phase':'emergency','current_task':'','decision':'Аварийный стоп'}); await asyncio.sleep(2); continue
                if not smart_autostart_enabled():
                    smart_runtime_state.update({'phase':'idle','current_task':'','decision':'Автозапуск выключен'}); await asyncio.sleep(2); continue
                now=datetime.now(timezone.utc)
                if get_runtime_setting('SMART_AUTO_CATALOG') and count_by_status('QUEUED')==0:
                    qm=max(SMART_LOAD_LOW,smart_effective_load('queue')); qn,_,_=smart_queue_profile(qm); queue_catalog_batch(qn)
                pending=int(catalog_link_queue_counts().get('PENDING',0))
                if get_runtime_setting('SMART_AUTO_LINKS') and pending==0:
                    last=_smart_parse_dt(ui_state_get('smart_links_last_seed',''))
                    if last is None or (now-last).total_seconds()>=21600:
                        seed_catalog_link_queue(); ui_state_set('smart_links_last_seed',utc_now()); pending=int(catalog_link_queue_counts().get('PENDING',0))
                candidates=[]
                if get_runtime_setting('SMART_AUTO_QUEUE') and not pause_requested.is_set() and count_by_status('QUEUED')>0 and smart_operation_available('queue') and str(queue_runtime_state.get('phase',''))!='folders_full':
                    m=smart_effective_load('queue'); candidates.append((int(smart_operation_state('queue')['risk']),smart_last_action_at('queue') or datetime.min.replace(tzinfo=timezone.utc),'queue',m))
                if get_runtime_setting('SMART_AUTO_LINKS') and pending>0 and smart_operation_available('links'):
                    m=smart_effective_load('links'); candidates.append((int(smart_operation_state('links')['risk']),smart_last_action_at('links') or datetime.min.replace(tzinfo=timezone.utc),'links',m))
                if get_runtime_setting('SMART_AUTO_SEARCH') and smart_country_mode_enabled() and smart_operation_available('search'):
                    m=smart_effective_load('search'); has= m>=0 and smart_next_country_search() is not None
                    if has:candidates.append((int(smart_operation_state('search')['risk']),smart_last_action_at('search') or datetime.min.replace(tzinfo=timezone.utc),'search',m))
                if get_runtime_setting('SMART_AUTO_INDEX') and smart_operation_available('catalog_index'):
                    m=smart_effective_load('catalog_index'); candidates.append((int(smart_operation_state('catalog_index')['risk']),smart_last_action_at('catalog_index') or datetime.min.replace(tzinfo=timezone.utc),'catalog_index',m))
                if not candidates:
                    decision='Нет доступных задач.'
                    if get_runtime_setting('SMART_AUTO_SEARCH'):
                        if not smart_country_mode_enabled():
                            decision='Автопоиск включён, но у аккаунта не выбрана страна.'
                        else:
                            next_search=smart_next_country_search()
                            if next_search is None:
                                decision='У выбранных стран нет включённых поисковых фраз.'
                            else:
                                decision=(
                                    f"Следующий поиск: "
                                    f"{short_text(str(next_search['query']), 38)} · "
                                    f"{smart_operation_wait_text('search')}"
                                )
                    smart_runtime_state.update({
                        'phase':'idle',
                        'current_task':'',
                        'current_load':'',
                        'decision':decision
                    })
                    await asyncio.sleep(2)
                    continue
                candidates.sort(key=lambda x:(x[0],x[1])); _,_,op,mode=candidates[0]
                if op=='queue':
                    run,delay,cooldown=smart_queue_profile(mode); smart_runtime_state.update({'phase':'running','current_task':'📦 Очередь','current_load':smart_load_title(mode),'decision':f'До {run} групп'}); smart_mark_action('queue'); await queue_worker(max_per_run_override=run,delay_seconds_override=delay,smart_started=True,smart_cooldown_seconds=cooldown)
                elif op=='links':
                    batch,pause,_,cooldown=smart_links_profile(mode); smart_runtime_state.update({'phase':'running','current_task':'🧭 Связи','current_load':smart_load_title(mode),'decision':f'Пакет {batch} ссылок'}); smart_mark_action('links'); link_discovery_stop_requested.clear(); await catalog_link_discovery_worker(0,batch_size_override=batch,pause_seconds_override=pause,max_batches_override=1,smart_started=True,smart_cooldown_seconds=cooldown)
                elif op=='search':
                    await _account_search_cycle(mode)
                else:
                    batch,cooldown=smart_index_profile(mode); smart_runtime_state.update({'phase':'running','current_task':'📥 Индексация','current_load':smart_load_title(mode),'decision':f'До {batch} диалогов'}); smart_mark_action('catalog_index')
                    try:
                        scanned,indexed,skipped,complete=await index_account_dialogs_batch_to_catalog(batch); smart_record_success('catalog_index',amount=indexed,details=f'{scanned} просмотрено, {indexed} сохранено'); smart_set_next_allowed('catalog_index',86400 if complete else cooldown)
                    except tg_errors.FloodWaitError as e:set_floodwait_after('catalog_index',int(e.seconds))
                await asyncio.sleep(1)
            except asyncio.CancelledError:raise
            except Exception as e:
                if is_session_loss_error(e):
                    mark_account_auth_required_state(
                        account_id,
                        f'Telegram session error во время worker: {e}',
                    )
                    smart_runtime_state.update({
                        'phase':'off',
                        'current_task':'',
                        'decision':'Сессия требует проверки. Группы НЕ освобождены.'
                    })
                    break

                logger.exception(
                    'Account worker %s error',
                    account_id,
                )
                smart_runtime_state.update({
                    'phase':'idle',
                    'current_task':'',
                    'decision':f'Ошибка worker: {e}',
                })
                await asyncio.sleep(3)
    finally:
        try:
            release_shared_country_search_claims([account_id])
            smart_runtime_state.update({
                'phase':'off',
                'current_task':'',
                'current_load':'',
                'decision':'Аккаунт остановлен',
            })
            try:
                await client.disconnect()
            except Exception:
                logger.debug(
                    "Не удалось отключить client аккаунта %s",
                    account_id,
                    exc_info=True,
                )
            if web_account_clients.get(account_id) is client:
                web_account_clients.pop(account_id, None)
            try:
                now = utc_now()
                connection.execute(
                    """
                    UPDATE web_accounts
                    SET last_stopped_at=?, updated_at=?
                    WHERE id=?
                    """,
                    (now, now, account_id),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                logger.exception(
                    "Не удалось записать остановку аккаунта %s",
                    account_id,
                )
        finally:
            _ctx_reset(tokens)




async def web_stop_account_worker(account_id: int)->tuple[bool,str]:
    account_id=int(account_id); task=account_worker_tasks.get(account_id)
    if task is None or task.done():
        await web_release_temporary_account_client(account_id); return False,'Аккаунт уже остановлен.'
    account_stop_event(account_id).set(); pause_requested.event_for(account_id).set(); link_discovery_stop_requested.event_for(account_id).set()
    return True,'Остановка запрошена. Остальные аккаунты не затрагиваются.'


# ---------- account statistics ----------
def _account_folder_stat_count(account_id: int)->int:
    row=connection.execute("SELECT COUNT(DISTINCT folder) total FROM account_group_state WHERE account_id=? AND status IN ('FOLDERED','JOINED_NO_FOLDER') AND folder<>''",(int(account_id),)).fetchone(); return int(row['total'] or 0)


def _account_tokens(account_id: int,client=None):return _ctx(account_id,client)


async def web_account_summaries()->list[dict[str,object]]:
    rows=connection.execute(
        """
        SELECT *
        FROM web_accounts
        WHERE COALESCE(deleted_at, '') = ''
        ORDER BY id
        """
    ).fetchall(); result=[]
    for row in rows:
        aid=int(row['id']); ensure_web_account_profile(aid); client=web_account_clients.get(aid); running=account_worker_running(aid); tokens=_account_tokens(aid,client if running else None)
        try:
            stats=catalog_status_snapshot(); countries=smart_selected_country_codes(); links=catalog_link_queue_counts(); runtime=smart_runtime_state.snapshot(aid)
            operations=[]
            for op in ('queue','links','search','catalog_index','source_rescan'):
                st=smart_operation_state(op); mode=smart_effective_load(op); operations.append({'key':op,'label':SMART_OPERATION_LABELS[op],'risk':int(st['risk']),'risk_title':smart_risk_title(int(st['risk'])),'load':'⏸ пауза' if mode<0 else smart_load_title(mode),'wait':smart_operation_wait_text(op)})
            settings={name:get_runtime_setting(name) for name in SETTING_DEFAULTS}
        finally:_ctx_reset(tokens)
        session_event_row=connection.execute(
            "SELECT event,details,created_at FROM account_session_events WHERE account_id=? ORDER BY id DESC LIMIT 1",
            (aid,)
        ).fetchone()
        result.append({
            'id':aid,
            'name':str(row['name'] or ''),
            'phone':_mask_phone(str(row['phone'] or '')),
            'username':str(row['telegram_username'] or ''),
            'telegram_name':str(row['telegram_name'] or ''),
            'running':running,
            'connected':bool(client and client.is_connected()),
            'stopping':bool(running and account_stop_event(aid).is_set()),
            'account_state':str(row['account_state'] or 'READY'),
            'lost_at':str(row['lost_at'] or ''),
            'last_reconciled_at':str(row['last_reconciled_at'] or ''),
            'last_reconcile_note':str(row['last_reconcile_note'] or ''),
            'stats':stats,
            'countries':countries,
            'country_labels':[smart_country_label(c) for c in countries],
            'links_pending':int(links.get('PENDING',0)),
            # Реальные папки Telegram из последней явной сверки/операции.
            'telegram_folders':int(row['telegram_folder_count'] or 0),
            'editable_folders':int(row['telegram_editable_folder_count'] or 0),
            'shared_folders':int(row['telegram_shared_folder_count'] or 0),
            'telegram_folders_checked_at':str(row['telegram_folders_checked_at'] or ''),
            # Оставляем старый показатель для совместимости API: это число
            # папок, в которые бот уже записал хотя бы одну группу.
            'folders_collected':_account_folder_stat_count(aid),
            'lost_groups':account_lost_groups_count(aid),
            'cached_folder_links':account_cached_folder_links_count(aid),
            'last_session_event':(
                {
                    'event':str(session_event_row['event'] or ''),
                    'details':str(session_event_row['details'] or ''),
                    'created_at':str(session_event_row['created_at'] or '')
                }
                if session_event_row is not None else {}
            ),
            'runtime':runtime,
            'operations':operations,
            'settings':settings
        })
    return result


# ---------- Web APIs ----------
async def web_dashboard_api(request: web.Request) -> web.Response:
    catalog = catalog_status_snapshot()
    accounts = await web_account_summaries()
    payload = {
        "ok": True,
        "interface": "browser-only",
        "program_version": PROGRAM_VERSION,
        "accounts": accounts,
        "running_accounts": sum(1 for account in accounts if account["running"]),
        "catalog": catalog,
        "quality": {
            "enabled": QUALITY_FILTER_ENABLED,
            "min_members": DEFAULT_MIN_GROUP_MEMBERS,
            "max_inactive_days": DEFAULT_MAX_GROUP_INACTIVE_DAYS,
        },
        "source_rescan": recurring_source_scan_snapshot(),
        "cross_account_dedupe": cross_account_repeat_block_enabled(),
        "legacy_recovery_count": legacy_recovery_count(),
        "countries_reference": [
            {
                "code": code,
                "label": smart_country_label(code),
                "groups": smart_country_catalog_count(code),
                "channels": manual_channel_source_count(code),
            }
            for code in SMART_COUNTRY_ORDER
        ],
        "tdata": tdata_support_status(),
        "catalog_fill": catalog_fill_state(),
    }
    return web.json_response(payload)


async def web_api_activate_account(request: web.Request)->web.Response:
    try:aid=int(request.match_info['account_id']); started,msg=await web_start_account_worker(aid); return web.json_response({'ok':True,'started':started,'message':msg})
    except Exception as e:return web.json_response({'ok':False,'error':str(e)},status=400)

async def web_api_stop_account(request: web.Request)->web.Response:
    try:aid=int(request.match_info['account_id']); stopped,msg=await web_stop_account_worker(aid); return web.json_response({'ok':True,'stopped':stopped,'message':msg})
    except Exception as e:return web.json_response({'ok':False,'error':str(e)},status=400)

def _account_session_files_for_delete(session_path_raw: str) -> list[Path]:
    """Возвращает только безопасные session-файлы внутри папки sessions/."""

    raw = Path(str(session_path_raw or ""))
    if not raw.is_absolute():
        raw = (BASE_DIR / raw).resolve()
    else:
        raw = raw.resolve()

    sessions_root = SESSIONS_DIR.resolve()
    try:
        raw.relative_to(sessions_root)
    except ValueError:
        # Никогда не удаляем legacy user_session или произвольный путь.
        return []

    if raw.suffix == ".session":
        session_file = raw
    else:
        session_file = Path(str(raw) + ".session")

    candidates = [
        raw,
        session_file,
        Path(str(session_file) + "-journal"),
        Path(str(session_file) + "-wal"),
        Path(str(session_file) + "-shm"),
        Path(str(session_file) + ".manager.lock"),
    ]

    unique: list[Path] = []
    seen: set[str] = set()
    for item in candidates:
        key = str(item)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def restore_archived_session_files(
    moves: list[tuple[Path, Path]],
) -> None:
    for original, archived in reversed(moves):
        try:
            if archived.exists() and not original.exists():
                archived.replace(original)
        except OSError:
            logger.exception(
                "Не удалось вернуть session-файл из архива: %s",
                archived,
            )


def archive_session_files(
    session_path_raw: str,
    *,
    label: str,
) -> tuple[Path | None, list[tuple[Path, Path]]]:
    """Перемещает session в диагностический архив вместо удаления."""

    candidates = [
        item
        for item in _account_session_files_for_delete(session_path_raw)
        if item.exists() and item.is_file()
    ]
    if not candidates:
        return None, []

    safe_label = re.sub(
        r"[^A-Za-z0-9_.-]+",
        "_",
        str(label or "session")[:60],
    ).strip("._") or "session"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    archive_dir = SESSION_ARCHIVE_DIR / f"{stamp}_{safe_label}"
    archive_dir.mkdir(parents=True, exist_ok=False)

    moves: list[tuple[Path, Path]] = []
    try:
        for original in candidates:
            archived = archive_dir / original.name
            original.replace(archived)
            moves.append((original, archived))
    except Exception:
        restore_archived_session_files(moves)
        try:
            archive_dir.rmdir()
        except OSError:
            pass
        raise

    return archive_dir, moves


async def delete_lost_account(account_id: int) -> dict[str, int]:
    """Убирает потерянный аккаунт из панели и архивирует его session-файл.

    Общая таблица groups не затрагивается.
    История потерянного аккаунта и сохранённые ссылки папок остаются
    в manager.db как архив и больше не блокируют другие аккаунты.
    """

    account_id = int(account_id)
    row = connection.execute(
        """
        SELECT *
        FROM web_accounts
        WHERE id = ?
          AND COALESCE(deleted_at, '') = ''
        """,
        (account_id,),
    ).fetchone()

    if row is None:
        raise KeyError("Аккаунт уже удалён или не найден")

    if str(row["account_state"] or "READY") != "LOST":
        raise RuntimeError(
            "Удалять можно только аккаунт со статусом «потерян». "
            "Сначала нажми «🚨 Аккаунт потерян»."
        )

    if account_worker_running(account_id):
        await web_stop_account_worker(account_id)
        task = account_worker_tasks.get(account_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=8)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    client = web_account_clients.pop(account_id, None)
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass

    session_path = str(row["session_path"] or "")
    release_session_file_lock(session_path)
    archive_dir: Path | None = None
    archived_moves: list[tuple[Path, Path]] = []
    try:
        archive_dir, archived_moves = archive_session_files(
            session_path,
            label=f"account_{account_id}_lost",
        )
    except OSError as error:
        # Не скрываем аккаунт из панели, если его диагностическую session
        # не удалось безопасно сохранить.
        try:
            acquire_session_file_lock(session_path)
        except RuntimeError:
            pass
        raise RuntimeError(
            f"Не удалось сохранить session в архиве: {error}"
        ) from error

    now = utc_now()
    try:
        connection.execute(
            """
            UPDATE web_accounts
            SET account_state = 'DELETED',
                enabled = 0,
                deleted_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now, now, account_id),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        restore_archived_session_files(archived_moves)
        try:
            if archive_dir is not None:
                archive_dir.rmdir()
        except OSError:
            pass
        try:
            acquire_session_file_lock(session_path)
        except RuntimeError:
            pass
        raise

    account_worker_tasks.pop(account_id, None)
    account_worker_stop_events.pop(account_id, None)
    web_account_client_locks.pop(account_id, None)
    web_account_worker_start_locks.pop(account_id, None)

    return {
        "removed_session_files": 0,
        "archived_session_files": len(archived_moves),
        "session_archive": (
            os.path.relpath(archive_dir, BASE_DIR)
            if archive_dir is not None
            else ""
        ),
        "archived_groups": account_lost_groups_count(account_id),
        "archived_folder_links": account_cached_folder_links_count(account_id),
    }


async def web_api_delete_lost_account(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
        result = await delete_lost_account(account_id)
        return web.json_response(
            {
                "ok": True,
                "message": (
                    "Потерянный аккаунт убран из панели. "
                    "Его session сохранена в диагностическом архиве; "
                    "общий каталог не затронут."
                ),
                **result,
            }
        )
    except KeyError as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=404,
        )
    except RuntimeError as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=409,
        )
    except Exception as error:
        logger.exception("Не удалось удалить потерянный аккаунт")
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_mark_account_lost(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
        result = await mark_account_lost(
            account_id,
            "Пользователь отметил Telegram-аккаунт как потерянный",
        )
        return web.json_response(
            {
                "ok": True,
                "message": (
                    "Аккаунт помечен потерянным. "
                    f"Групп на восстановление: {result['lost_groups']}; "
                    f"незавершённых возвращено в общий пул: "
                    f"{result['released_pending']}."
                ),
                **result,
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )




async def web_api_disconnect_worker(request: web.Request)->web.Response:
    for aid in list(account_worker_tasks):await web_stop_account_worker(aid)
    return web.json_response({'ok':True,'message':'Остановка всех аккаунтов запрошена'})

async def web_api_toggle_country(request: web.Request)->web.Response:
    p=await request.json(); aid=int(p.get('account_id',0) or 0); code=str(p.get('code','')).upper()
    if aid<=0 or web_account_row(aid) is None:return web.json_response({'ok':False,'error':'Выбери аккаунт'},status=400)
    tokens=_ctx(aid)
    try:enabled=smart_toggle_country(code)
    finally:_ctx_reset(tokens)
    return web.json_response({'ok':True,'enabled':enabled})

async def web_api_toggle_setting(request: web.Request)->web.Response:
    p=await request.json(); aid=int(p.get('account_id',0) or 0); name=str(p.get('name',''))
    allowed={'SMART_MODE','SMART_AUTOSTART','SMART_AUTO_QUEUE','SMART_AUTO_LINKS','SMART_AUTO_CATALOG','SMART_AUTO_INDEX','SMART_AUTO_SEARCH','SMART_LEARNING'}
    if aid<=0 or name not in allowed:return web.json_response({'ok':False,'error':'Некорректная настройка'},status=400)
    tokens=_ctx(aid)
    try:
        value=0 if get_runtime_setting(name) else 1; set_runtime_setting(name,value)
        if name=='SMART_MODE' and value:smart_set_emergency_stop(False)
    finally:_ctx_reset(tokens)
    return web.json_response({'ok':True,'value':value})

async def web_api_settings_update(request: web.Request)->web.Response:
    p=await request.json(); aid=int(p.get('account_id',0) or 0); vals=p.get('settings',{})
    if aid<=0 or not isinstance(vals,dict):return web.json_response({'ok':False,'error':'Выбери аккаунт'},status=400)
    allowed={'SEARCH_LIMIT','SEARCH_CYCLE_PAUSE_SECONDS','MAX_PER_RUN','DELAY_SECONDS','SYNONYM_LEVEL','LINK_BATCH_SIZE','LINK_BATCH_PAUSE_SECONDS','LINK_MAX_BATCHES'}; tokens=_ctx(aid)
    try:
        for name,val in vals.items():
            if name in allowed:set_runtime_setting(name,int(val))
    finally:_ctx_reset(tokens)
    return web.json_response({'ok':True})

async def web_api_queue_start(request: web.Request)->web.Response:
    p=await request.json(); aid=int(p.get('account_id',0) or 0)
    if not account_worker_running(aid):return web.json_response({'ok':False,'error':'Сначала запусти этот аккаунт'},status=400)
    pause_requested.event_for(aid).clear(); return web.json_response({'ok':True,'message':'Очередь этого аккаунта разрешена'})

async def web_api_queue_pause(request: web.Request)->web.Response:
    p=await request.json(); aid=int(p.get('account_id',0) or 0); pause_requested.event_for(aid).set(); return web.json_response({'ok':True,'message':'Пауза очереди этого аккаунта запрошена'})


# ---------- Web Panel HTML ----------


# ---------- routes include per-account stop ----------


async def stop_web_panel()->None:
    global web_panel_runner,web_panel_site
    for aid in list(account_worker_tasks):
        account_stop_event(aid).set(); pause_requested.event_for(aid).set(); link_discovery_stop_requested.event_for(aid).set()
    tasks=[t for t in account_worker_tasks.values() if t and not t.done()]
    if tasks:
        done,pending=await asyncio.wait(tasks,timeout=10)
        for t in pending:t.cancel()
        if pending:await asyncio.gather(*pending,return_exceptions=True)
    account_worker_tasks.clear()
    for aid,client in list(web_account_clients.items()):
        try:await client.disconnect()
        except Exception:pass
        web_account_clients.pop(aid,None)
    for token in list(web_login_flows):
        await discard_login_flow(
            token,
            archive_reason="login_interrupted_by_shutdown",
        )
    web_auth_sessions.clear()
    if web_panel_runner is not None:
        await web_panel_runner.cleanup(); web_panel_runner=None; web_panel_site=None



# ============================================================
# V56: РАЗДЕЛЁННАЯ WEB PANEL + РЕДАКТОР ПОИСКА ПО СТРАНАМ
# ============================================================


def ensure_search_profile_schema() -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS account_country_queries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            country_code TEXT NOT NULL,
            query TEXT NOT NULL,
            query_key TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL DEFAULT 'custom',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(account_id, country_code, query_key)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_country_queries
        ON account_country_queries(
            account_id, country_code, enabled, sort_order, id
        )
        """
    )
    connection.commit()


def _country_query_key(value: str) -> str:
    return " ".join((value or "").casefold().replace("ё", "е").split())


















# ------------------------------------------------------------
# Поисковая ротация теперь использует редактируемые фразы Web Panel.
# ------------------------------------------------------------

def smart_next_country_search() -> dict[str, object] | None:
    selected = smart_selected_country_codes()
    if not selected:
        return None

    account_id = current_account_id()
    placeholders = ",".join("?" for _ in selected)

    if account_id <= 0:
        rows = connection.execute(
            f"""
            SELECT *
            FROM smart_country_search_state
            WHERE enabled = 1
              AND country_code IN ({placeholders})
            ORDER BY
                CASE WHEN last_search_at = '' THEN 0 ELSE 1 END,
                last_search_at ASC,
                search_count ASC,
                country_code ASC
            """,
            tuple(selected),
        ).fetchall()
    else:
        rows = connection.execute(
            f"""
            SELECT *
            FROM account_country_search_state
            WHERE account_id = ?
              AND enabled = 1
              AND country_code IN ({placeholders})
            ORDER BY
                CASE WHEN last_search_at = '' THEN 0 ELSE 1 END,
                last_search_at ASC,
                search_count ASC,
                country_code ASC
            """,
            (account_id, *selected),
        ).fetchall()

    for row in rows:
        code = str(row["country_code"]).upper()
        if account_id > 0:
            queries = active_account_country_queries(account_id, code)
        else:
            profile = smart_country_profile(code)
            queries = list(profile.get("queries", []) or []) if profile else []

        if not queries:
            continue

        cursor = max(0, int(row["cursor"] or 0))
        query = str(queries[cursor % len(queries)])
        return {
            "country_code": code,
            "country_label": smart_country_label(code),
            "query": query,
            "cursor": cursor,
        }

    return None


def smart_update_country_after_run(
    country_code: str,
    *,
    result_count: int,
    new_groups: int,
) -> None:
    code = str(country_code).upper()
    account_id = current_account_id()

    if account_id > 0:
        queries = active_account_country_queries(account_id, code)
        row = connection.execute(
            """
            SELECT cursor
            FROM account_country_search_state
            WHERE account_id = ?
              AND country_code = ?
            """,
            (account_id, code),
        ).fetchone()
    else:
        profile = smart_country_profile(code)
        queries = list(profile.get("queries", []) or []) if profile else []
        row = connection.execute(
            """
            SELECT cursor
            FROM smart_country_search_state
            WHERE country_code = ?
            """,
            (code,),
        ).fetchone()

    cursor = max(0, int(row["cursor"] or 0)) if row else 0
    next_cursor = (cursor + 1) % max(1, len(queries))
    params = (
        next_cursor,
        max(0, int(result_count)),
        max(0, int(new_groups)),
        max(0, int(result_count)),
        max(0, int(new_groups)),
        utc_now(),
        utc_now(),
    )

    if account_id > 0:
        connection.execute(
            """
            UPDATE account_country_search_state
            SET cursor = ?,
                search_count = search_count + 1,
                result_count = result_count + ?,
                new_groups = new_groups + ?,
                last_result_count = ?,
                last_new_groups = ?,
                last_search_at = ?,
                updated_at = ?
            WHERE account_id = ?
              AND country_code = ?
            """,
            (*params, account_id, code),
        )
    else:
        connection.execute(
            """
            UPDATE smart_country_search_state
            SET cursor = ?,
                search_count = search_count + 1,
                result_count = result_count + ?,
                new_groups = new_groups + ?,
                last_result_count = ?,
                last_new_groups = ?,
                last_search_at = ?,
                updated_at = ?
            WHERE country_code = ?
            """,
            (*params, code),
        )
    connection.commit()


# ------------------------------------------------------------
# SEARCH CONFIG API
# ------------------------------------------------------------

async def web_api_search_config(request: web.Request) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
    except (ValueError, TypeError):
        return web.json_response(
            {"ok": False, "error": "Некорректный аккаунт"},
            status=400,
        )

    if web_account_row(account_id) is None:
        return web.json_response(
            {"ok": False, "error": "Аккаунт не найден"},
            status=404,
        )

    code = str(request.query.get("country", "") or "").upper()
    if code not in SMART_COUNTRY_PROFILES:
        code = ""

    ensure_web_account_profile(account_id)
    tokens = _ctx(account_id)
    try:
        selected = smart_selected_country_codes()

        country_items: list[dict[str, object]] = []
        for country_code in SMART_COUNTRY_ORDER:
            total, enabled = account_country_query_stats(
                account_id,
                country_code,
            )
            state = connection.execute(
                """
                SELECT cursor, search_count, result_count,
                       new_groups, last_search_at
                FROM account_country_search_state
                WHERE account_id = ?
                  AND country_code = ?
                """,
                (account_id, country_code),
            ).fetchone()
            country_items.append(
                {
                    "code": country_code,
                    "label": smart_country_label(country_code),
                    "selected": country_code in selected,
                    "queries_total": total,
                    "queries_enabled": enabled,
                    "cursor": int(state["cursor"] or 0) if state else 0,
                    "search_count": int(state["search_count"] or 0) if state else 0,
                    "result_count": int(state["result_count"] or 0) if state else 0,
                    "new_groups": int(state["new_groups"] or 0) if state else 0,
                    "last_search_at": (
                        str(state["last_search_at"] or "")
                        if state
                        else ""
                    ),
                }
            )

        if not code:
            code = (
                selected[0]
                if selected
                else SMART_COUNTRY_ORDER[0]
            )

        queries = [
            {
                "id": int(row["id"]),
                "query": str(row["query"]),
                "enabled": bool(row["enabled"]),
                "source": str(row["source"]),
            }
            for row in account_country_query_rows(account_id, code)
        ]

        next_item = smart_next_country_search()
        return web.json_response(
            {
                "ok": True,
                "account_id": account_id,
                "countries": country_items,
                "country_code": code,
                "country_label": smart_country_label(code),
                "queries": queries,
                "query_scope": "shared_country",
                "next_search": next_item,
                "last_search": latest_search_run(account_id),
            }
        )
    finally:
        _ctx_reset(tokens)


async def web_api_search_query_add(request: web.Request) -> web.Response:
    account_id = int(request.match_info["account_id"])
    payload = await request.json()
    code = str(payload.get("country_code", "")).upper()
    query = str(payload.get("query", ""))

    ok, info = add_account_country_query(
        account_id,
        code,
        query,
    )
    return web.json_response(
        {"ok": ok, "message": info},
        status=200 if ok else 400,
    )



SEARCH_QUERY_IMPORT_MAX_BYTES = 2 * 1024 * 1024
SEARCH_QUERY_IMPORT_MAX_ITEMS = 1000


def decode_search_query_file(raw: bytes) -> str:
    if not raw:
        return ""

    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue

    raise ValueError(
        "Не удалось прочитать кодировку файла. "
        "Сохрани его как UTF-8 в Блокноте."
    )


def parse_search_query_file_text(
    raw_text: str,
) -> tuple[list[str], int]:
    """Одна строка = одна поисковая фраза.

    Также можно разделить несколько фраз в одной строке через ;
    Пустые строки и комментарии (# или //) игнорируются.
    """

    result: list[str] = []
    seen: set[str] = set()
    invalid = 0

    for source_line in str(raw_text or "").splitlines():
        line = source_line.strip()

        if (
            not line
            or line.startswith("#")
            or line.startswith("//")
        ):
            continue

        for chunk in re.split(r"[;\t]+", line):
            query = " ".join(chunk.split()).strip()
            key = _country_query_key(query)

            if len(query) < 3 or len(query) > 160 or not key:
                invalid += 1
                continue

            if key in seen:
                continue

            seen.add(key)
            result.append(query)

            if len(result) >= SEARCH_QUERY_IMPORT_MAX_ITEMS:
                return result, invalid

    return result, invalid




async def web_api_search_query_import_file(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
    except (TypeError, ValueError):
        return web.json_response(
            {"ok": False, "error": "Некорректный аккаунт"},
            status=400,
        )

    try:
        reader = await request.multipart()
    except Exception:
        return web.json_response(
            {"ok": False, "error": "Ожидалась загрузка файла."},
            status=400,
        )

    country_code = ""
    filename = "queries.txt"
    raw_file = b""

    async for part in reader:
        if part.name == "country_code":
            country_code = (
                await part.text()
            ).strip().upper()
            continue

        if part.name != "file":
            continue

        filename = Path(
            str(part.filename or "queries.txt")
        ).name

        suffix = Path(filename).suffix.casefold()
        if suffix not in {".txt", ".lst"}:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "Поддерживаются .txt и .lst. "
                        "Для Блокнота используй обычный .txt."
                    ),
                },
                status=400,
            )

        chunks: list[bytes] = []
        total = 0

        while True:
            chunk = await part.read_chunk(size=64 * 1024)
            if not chunk:
                break

            total += len(chunk)
            if total > SEARCH_QUERY_IMPORT_MAX_BYTES:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "Файл слишком большой. Максимум 2 МБ.",
                    },
                    status=413,
                )

            chunks.append(chunk)

        raw_file = b"".join(chunks)

    if country_code not in SMART_COUNTRY_PROFILES:
        return web.json_response(
            {"ok": False, "error": "Сначала выбери страну."},
            status=400,
        )

    if not raw_file:
        return web.json_response(
            {"ok": False, "error": "Файл пустой или не выбран."},
            status=400,
        )

    try:
        decoded = decode_search_query_file(raw_file)
        queries, invalid = parse_search_query_file_text(decoded)

        if not queries:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "В файле не найдено подходящих фраз. "
                        "Используй одну фразу на строку."
                    ),
                },
                status=400,
            )

        result = bulk_import_account_country_queries(
            account_id,
            country_code,
            queries,
            filename=filename,
        )

        limited = len(queries) >= SEARCH_QUERY_IMPORT_MAX_ITEMS

        message = (
            f"Файл обработан: добавлено {result['added']}, "
            f"дубликатов {result['duplicates']}, "
            f"некорректных {invalid}."
        )
        if limited:
            message += (
                f" За один импорт берём максимум "
                f"{SEARCH_QUERY_IMPORT_MAX_ITEMS} фраз."
            )

        return web.json_response(
            {
                "ok": True,
                "filename": filename,
                "country_code": country_code,
                "parsed": len(queries),
                "invalid": invalid,
                "limited": limited,
                "message": message,
                **result,
            }
        )

    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_search_query_toggle(request: web.Request) -> web.Response:
    account_id = int(request.match_info["account_id"])
    payload = await request.json()
    try:
        query_id = int(payload.get("query_id", 0))
    except (TypeError, ValueError):
        query_id = 0

    value = toggle_account_country_query(account_id, query_id)
    if value is None:
        return web.json_response(
            {"ok": False, "error": "Фраза не найдена"},
            status=404,
        )
    return web.json_response(
        {"ok": True, "enabled": value}
    )


async def web_api_search_query_delete(request: web.Request) -> web.Response:
    account_id = int(request.match_info["account_id"])
    payload = await request.json()
    try:
        query_id = int(payload.get("query_id", 0))
    except (TypeError, ValueError):
        query_id = 0

    deleted = delete_account_country_query(account_id, query_id)
    if not deleted:
        return web.json_response(
            {
                "ok": False,
                "error": (
                    "Встроенную фразу удалить нельзя - её можно выключить. "
                    "Свои фразы и фразы из файла удаляются."
                ),
            },
            status=409,
        )
    return web.json_response({"ok": True})


async def web_api_search_query_reset(request: web.Request) -> web.Response:
    account_id = int(request.match_info["account_id"])
    payload = await request.json()
    code = str(payload.get("country_code", "")).upper()
    if code not in SMART_COUNTRY_PROFILES:
        return web.json_response(
            {"ok": False, "error": "Неизвестная страна"},
            status=400,
        )
    count = reset_account_country_queries(account_id, code)
    return web.json_response(
        {
            "ok": True,
            "message": f"Восстановлено встроенных фраз: {count}",
        }
    )


# ------------------------------------------------------------
# V74: МАССОВЫЙ ИМПОРТ ОБЩИХ ПАПОК T.ME/ADDLIST С ВЫБОРОМ СТРАНЫ
# ------------------------------------------------------------

MANUAL_LINK_IMPORT_FINAL_STATUSES = {
    "FOLDER_IMPORTED",
    "INVALID",
    "UNAVAILABLE",
    "ERROR",
}


def extract_chatlist_slugs(value: str) -> list[str]:
    """Извлекает уникальные slug из t.me/addlist и tg://addlist."""
    found: list[str] = []
    seen: set[str] = set()
    for match in CHATLIST_LINK_RE.finditer(value or ""):
        slug = str(match.group(1) or match.group(2) or "").strip()
        key = slug.casefold()
        if not slug or key in seen:
            continue
        seen.add(key)
        found.append(slug)
    return found


def _manual_text_value(value: object | None) -> str:
    if value is None:
        return ""
    if hasattr(value, "text"):
        return str(getattr(value, "text", "") or "")
    return str(value)


def ensure_manual_link_import_schema() -> None:
    """Создаёт очередь ручного импорта без изменения старого каталога."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_link_import_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            country_code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            total_items INTEGER NOT NULL DEFAULT 0,
            processed_items INTEGER NOT NULL DEFAULT 0,
            duplicate_inputs INTEGER NOT NULL DEFAULT 0,
            groups_new INTEGER NOT NULL DEFAULT 0,
            groups_existing INTEGER NOT NULL DEFAULT 0,
            groups_country_added INTEGER NOT NULL DEFAULT 0,
            channels_new INTEGER NOT NULL DEFAULT 0,
            channels_existing INTEGER NOT NULL DEFAULT 0,
            invalid_items INTEGER NOT NULL DEFAULT 0,
            error_items INTEGER NOT NULL DEFAULT 0,
            source_channels_scanned INTEGER NOT NULL DEFAULT 0,
            source_messages_scanned INTEGER NOT NULL DEFAULT 0,
            source_links_found INTEGER NOT NULL DEFAULT 0,
            linked_groups_new INTEGER NOT NULL DEFAULT 0,
            linked_groups_existing INTEGER NOT NULL DEFAULT 0,
            linked_channels_new INTEGER NOT NULL DEFAULT 0,
            linked_channels_existing INTEGER NOT NULL DEFAULT 0,
            last_username TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            resume_at TEXT NOT NULL DEFAULT '',
            stop_requested INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    run_columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(manual_link_import_runs)"
        ).fetchall()
    }
    for name in (
        "source_channels_scanned",
        "source_messages_scanned",
        "source_links_found",
        "linked_groups_new",
        "linked_groups_existing",
        "linked_channels_new",
        "linked_channels_existing",
    ):
        if name not in run_columns:
            connection.execute(
                f"ALTER TABLE manual_link_import_runs "
                f"ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
            )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_manual_link_import_runs_account
        ON manual_link_import_runs(account_id, id DESC)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_link_import_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            sort_order INTEGER NOT NULL,
            username TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            entity_type TEXT NOT NULL DEFAULT '',
            entity_id INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_id, username),
            FOREIGN KEY(run_id) REFERENCES manual_link_import_runs(id)
                ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_manual_link_import_items_pending
        ON manual_link_import_items(run_id, status, sort_order, id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_channel_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            access_hash TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            country_code TEXT NOT NULL,
            first_account_id INTEGER NOT NULL DEFAULT 0,
            source_import_run_id INTEGER NOT NULL DEFAULT 0,
            scan_status TEXT NOT NULL DEFAULT 'PENDING',
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            last_scanned_at TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            last_message_id INTEGER NOT NULL DEFAULT 0,
            next_scan_at TEXT NOT NULL DEFAULT '',
            scan_count INTEGER NOT NULL DEFAULT 0,
            links_found_total INTEGER NOT NULL DEFAULT 0,
            groups_found_total INTEGER NOT NULL DEFAULT 0,
            rescan_enabled INTEGER NOT NULL DEFAULT 1,
            UNIQUE(telegram_id, country_code)
        )
        """
    )
    source_columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(manual_channel_sources)"
        ).fetchall()
    }
    source_column_defs = {
        "last_message_id": "INTEGER NOT NULL DEFAULT 0",
        "next_scan_at": "TEXT NOT NULL DEFAULT ''",
        "scan_count": "INTEGER NOT NULL DEFAULT 0",
        "links_found_total": "INTEGER NOT NULL DEFAULT 0",
        "groups_found_total": "INTEGER NOT NULL DEFAULT 0",
        "rescan_enabled": "INTEGER NOT NULL DEFAULT 1",
    }
    for name, definition in source_column_defs.items():
        if name not in source_columns:
            connection.execute(
                f"ALTER TABLE manual_channel_sources "
                f"ADD COLUMN {name} {definition}"
            )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_manual_channel_sources_country
        ON manual_channel_sources(country_code, scan_status, id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_manual_channel_sources_rescan
        ON manual_channel_sources(
            first_account_id,rescan_enabled,next_scan_at,id
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_channel_scan_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            telegram_id INTEGER NOT NULL,
            access_hash TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            country_code TEXT NOT NULL,
            depth INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING',
            links_found INTEGER NOT NULL DEFAULT 0,
            messages_scanned INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_id, telegram_id),
            FOREIGN KEY(run_id) REFERENCES manual_link_import_runs(id)
                ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_manual_channel_scan_queue_pending
        ON manual_channel_scan_queue(run_id,status,depth,id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_discovered_link_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            source_username TEXT NOT NULL DEFAULT '',
            country_code TEXT NOT NULL,
            depth INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING',
            entity_type TEXT NOT NULL DEFAULT '',
            entity_id INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_id, username),
            FOREIGN KEY(run_id) REFERENCES manual_link_import_runs(id)
                ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_manual_discovered_link_queue_pending
        ON manual_discovered_link_queue(run_id,status,depth,id)
        """
    )

    # После закрытия окна незаконченный список не теряется. Его можно
    # продолжить кнопкой «Продолжить остаток» после следующего запуска.
    connection.execute(
        """
        UPDATE manual_link_import_runs
        SET status='INTERRUPTED',
            last_error=CASE
                WHEN last_error='' THEN 'Программа была закрыта до завершения импорта'
                ELSE last_error
            END,
            updated_at=?
        WHERE status IN ('RUNNING','WAITING','PENDING','SCANNING')
        """,
        (utc_now(),),
    )
    connection.execute(
        """
        UPDATE manual_link_import_items
        SET status='PENDING', updated_at=?
        WHERE status='PROCESSING'
        """,
        (utc_now(),),
    )
    connection.execute(
        """
        UPDATE manual_channel_scan_queue
        SET status='PENDING',updated_at=?
        WHERE status='PROCESSING'
        """,
        (utc_now(),),
    )
    connection.execute(
        """
        UPDATE manual_discovered_link_queue
        SET status='PENDING',updated_at=?
        WHERE status='PROCESSING'
        """,
        (utc_now(),),
    )
    connection.execute(
        """
        UPDATE manual_channel_sources
        SET scan_status='PENDING',next_scan_at=''
        WHERE scan_status='PROCESSING'
        """
    )
    connection.commit()


def manual_channel_source_count(country_code: str = "") -> int:
    code = str(country_code or "").upper().strip()
    if code:
        row = connection.execute(
            """
            SELECT COUNT(*) AS total
            FROM manual_channel_sources
            WHERE country_code=?
            """,
            (code,),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT COUNT(*) AS total FROM manual_channel_sources"
        ).fetchone()
    return int(row["total"] or 0)


def recurring_source_scan_snapshot(
    account_id: int = 0,
) -> dict[str, object]:
    """Короткий статус автоматического повторного обхода источников."""
    account_id = max(0, int(account_id or 0))
    where = "WHERE rescan_enabled=1"
    params: list[object] = []
    if account_id:
        where += " AND first_account_id=?"
        params.append(account_id)
    now = utc_now()
    row = connection.execute(
        f"""
        SELECT
            COUNT(*) AS total,
            SUM(
                CASE
                    WHEN next_scan_at='' OR next_scan_at<=? THEN 1
                    ELSE 0
                END
            ) AS due,
            SUM(CASE WHEN scan_status='PROCESSING' THEN 1 ELSE 0 END)
                AS scanning,
            COALESCE(SUM(scan_count),0) AS scans,
            COALESCE(SUM(groups_found_total),0) AS groups_found,
            COALESCE(SUM(links_found_total),0) AS links_found,
            COALESCE(MAX(last_scanned_at),'') AS last_scanned_at,
            COALESCE(MIN(NULLIF(next_scan_at,'')),'') AS next_scan_at
        FROM manual_channel_sources
        {where}
        """,
        (now, *params),
    ).fetchone()
    return {
        "enabled": True,
        "interval_hours": max(
            1,
            SOURCE_RESCAN_INTERVAL_SECONDS // 3600,
        ),
        "total": int(row["total"] or 0),
        "due": int(row["due"] or 0),
        "scanning": int(row["scanning"] or 0),
        "scans": int(row["scans"] or 0),
        "groups_found": int(row["groups_found"] or 0),
        "links_found": int(row["links_found"] or 0),
        "last_scanned_at": str(row["last_scanned_at"] or ""),
        "next_scan_at": str(row["next_scan_at"] or ""),
    }


def recurring_source_due_row(account_id: int) -> sqlite3.Row | None:
    """Возвращает один источник, назначенный текущему аккаунту и уже due."""
    return connection.execute(
        """
        SELECT *
        FROM manual_channel_sources
        WHERE first_account_id=?
          AND rescan_enabled=1
          AND scan_status<>'PROCESSING'
          AND (next_scan_at='' OR next_scan_at<=?)
        ORDER BY
            CASE WHEN last_scanned_at='' THEN 0 ELSE 1 END,
            last_scanned_at,
            id
        LIMIT 1
        """,
        (int(account_id), utc_now()),
    ).fetchone()


async def _save_recurring_source_entity(
    entity: tg_types.Channel,
    *,
    country_code: str,
    account_id: int,
    source_username: str,
) -> tuple[int, int]:
    """Возвращает (новых групп, новых каналов-источников)."""
    if bool(getattr(entity, "scam", False)) or bool(
        getattr(entity, "fake", False)
    ):
        return 0, 0
    if not getattr(entity, "username", None):
        return 0, 0

    if bool(getattr(entity, "megagroup", False)) and not bool(
        getattr(entity, "gigagroup", False)
    ):
        existing = get_group_by_telegram_id(int(entity.id))
        saved_id = await save_entity_to_catalog(
            entity,
            folder="Связи источников",
            source_query=f"source_rescan:@{source_username}",
            country_code=country_code,
        )
        if saved_id is None:
            return 0, 0
        record_group_country_hit(
            int(saved_id),
            country_code,
            account_id=account_id,
        )
        return (1 if existing is None else 0), 0

    if bool(getattr(entity, "broadcast", False)):
        added = save_manual_channel_source(
            entity,
            country_code,
            account_id=account_id,
            run_id=0,
        )
        return 0, (1 if added else 0)

    return 0, 0


async def recurring_source_scan_one(
    client: TelegramClient,
    account_id: int,
) -> dict[str, object] | None:
    """Сканирует один due-источник, читая только новые публикации."""
    row = recurring_source_due_row(account_id)
    if row is None:
        return None

    source_id = int(row["id"])
    source_username = str(row["username"] or "").strip().lower()
    country_code = str(row["country_code"] or "").strip().upper()
    last_message_id = max(0, int(row["last_message_id"] or 0))
    connection.execute(
        """
        UPDATE manual_channel_sources
        SET scan_status='PROCESSING',last_error='',last_seen_at=?
        WHERE id=?
        """,
        (utc_now(), source_id),
    )
    connection.commit()

    requests_used = 0
    messages_scanned = 0
    new_groups = 0
    new_channels = 0
    linked_usernames: set[str] = set()
    direct_entities: dict[int, tg_types.Channel] = {}

    try:
        entity = await client.get_entity(source_username)
        requests_used += 1
        if not isinstance(entity, tg_types.Channel):
            raise RuntimeError("источник больше не является каналом")

        if bool(getattr(entity, "megagroup", False)):
            groups_added, _channels_added = await _save_recurring_source_entity(
                entity,
                country_code=country_code,
                account_id=account_id,
                source_username=source_username,
            )
            connection.execute(
                """
                UPDATE manual_channel_sources
                SET scan_status='BECAME_GROUP',rescan_enabled=0,
                    groups_found_total=groups_found_total+?,
                    last_scanned_at=?,last_error='',next_scan_at=''
                WHERE id=?
                """,
                (groups_added, utc_now(), source_id),
            )
            connection.commit()
            return {
                "source": source_username,
                "messages": 0,
                "links": 0,
                "new_groups": groups_added,
                "new_channels": 0,
            }

        full = await client(
            tg_functions.channels.GetFullChannelRequest(channel=entity)
        )
        requests_used += 1
        linked_usernames.update(
            extract_public_usernames(
                str(getattr(full.full_chat, "about", "") or "")
            )
        )
        linked_chat_id = int(
            getattr(full.full_chat, "linked_chat_id", 0) or 0
        )
        for linked in list(getattr(full, "chats", None) or []):
            if not isinstance(linked, tg_types.Channel):
                continue
            if int(getattr(linked, "id", 0) or 0) == linked_chat_id:
                direct_entities[int(linked.id)] = linked
                linked_username = str(
                    getattr(linked, "username", "") or ""
                ).strip().lower()
                if linked_username:
                    linked_usernames.add(linked_username)

        message_kwargs: dict[str, object] = {
            "limit": SOURCE_RESCAN_MESSAGE_LIMIT,
        }
        if last_message_id > 0:
            message_kwargs["min_id"] = last_message_id
        recent = await client.get_messages(entity, **message_kwargs)
        requests_used += 1
        newest_message_id = last_message_id
        for message in list(recent or []):
            messages_scanned += 1
            newest_message_id = max(
                newest_message_id,
                int(getattr(message, "id", 0) or 0),
            )
            linked_usernames.update(
                extract_public_usernames(message_link_text(message))
            )

        linked_usernames.discard(source_username)
        processed_usernames: set[str] = set()

        for linked in direct_entities.values():
            username = str(
                getattr(linked, "username", "") or ""
            ).strip().lower()
            if username:
                processed_usernames.add(username)
            groups_added, channels_added = await _save_recurring_source_entity(
                linked,
                country_code=country_code,
                account_id=account_id,
                source_username=source_username,
            )
            new_groups += groups_added
            new_channels += channels_added

        lookup_count = 0
        for username in sorted(linked_usernames):
            if username in processed_usernames:
                continue

            known_group = connection.execute(
                """
                SELECT id FROM groups
                WHERE lower(username)=lower(?)
                LIMIT 1
                """,
                (username,),
            ).fetchone()
            if known_group is not None:
                record_group_country_hit(
                    int(known_group["id"]),
                    country_code,
                    account_id=account_id,
                )
                continue

            known_source = connection.execute(
                """
                SELECT id FROM manual_channel_sources
                WHERE lower(username)=lower(?) AND country_code=?
                LIMIT 1
                """,
                (username, country_code),
            ).fetchone()
            if known_source is not None:
                continue

            if lookup_count >= SOURCE_RESCAN_LINK_LIMIT:
                break
            try:
                linked = await client.get_entity(username)
                requests_used += 1
                lookup_count += 1
            except tg_errors.FloodWaitError:
                raise
            except Exception as error:
                if is_session_loss_error(error):
                    raise
                lookup_count += 1
                continue
            if isinstance(linked, tg_types.Channel):
                groups_added, channels_added = (
                    await _save_recurring_source_entity(
                        linked,
                        country_code=country_code,
                        account_id=account_id,
                        source_username=source_username,
                    )
                )
                new_groups += groups_added
                new_channels += channels_added
            if lookup_count < SOURCE_RESCAN_LINK_LIMIT:
                await asyncio.sleep(MANUAL_LINK_IMPORT_ITEM_DELAY_SECONDS)

        now = utc_now()
        next_scan_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=SOURCE_RESCAN_INTERVAL_SECONDS)
        ).isoformat(timespec="seconds")
        connection.execute(
            """
            UPDATE manual_channel_sources
            SET scan_status='SCANNED',last_scanned_at=?,last_error='',
                last_seen_at=?,last_message_id=MAX(last_message_id,?),
                next_scan_at=?,scan_count=scan_count+1,
                links_found_total=links_found_total+?,
                groups_found_total=groups_found_total+?
            WHERE id=?
            """,
            (
                now,
                now,
                newest_message_id,
                next_scan_at,
                len(linked_usernames),
                new_groups,
                source_id,
            ),
        )
        connection.commit()
        return {
            "source": source_username,
            "messages": messages_scanned,
            "links": len(linked_usernames),
            "new_groups": new_groups,
            "new_channels": new_channels,
            "requests": requests_used,
        }

    except tg_errors.FloodWaitError as error:
        seconds = max(1, int(error.seconds))
        resume_at = set_floodwait_after("source_rescan", seconds)
        connection.execute(
            """
            UPDATE manual_channel_sources
            SET scan_status='PENDING',last_error=?,next_scan_at=?
            WHERE id=?
            """,
            (
                f"FloodWait {seconds} сек.",
                resume_at.isoformat(timespec="seconds"),
                source_id,
            ),
        )
        connection.commit()
        raise
    except Exception as error:
        if is_session_loss_error(error):
            connection.execute(
                """
                UPDATE manual_channel_sources
                SET scan_status='PENDING',last_error=?
                WHERE id=?
                """,
                ("Telegram-session требует проверки", source_id),
            )
            connection.commit()
            raise

        retry_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=min(SOURCE_RESCAN_INTERVAL_SECONDS, 21600))
        ).isoformat(timespec="seconds")
        connection.execute(
            """
            UPDATE manual_channel_sources
            SET scan_status='ERROR',last_error=?,next_scan_at=?
            WHERE id=?
            """,
            (str(error)[:900], retry_at, source_id),
        )
        connection.commit()
        return {
            "source": source_username,
            "messages": messages_scanned,
            "links": len(linked_usernames),
            "new_groups": 0,
            "new_channels": 0,
            "error": str(error),
        }


def manual_link_import_task_active(account_id: int) -> bool:
    task = manual_link_import_tasks.get(int(account_id))
    return bool(task is not None and not task.done())


def manual_link_import_stop_event(account_id: int) -> asyncio.Event:
    return manual_link_import_stop_events.setdefault(
        int(account_id),
        asyncio.Event(),
    )


def manual_link_import_status_snapshot(
    account_id: int = 0,
) -> dict[str, object]:
    account_id = max(0, int(account_id or 0))
    if account_id:
        row = connection.execute(
            """
            SELECT *
            FROM manual_link_import_runs
            WHERE account_id=?
            ORDER BY id DESC
            LIMIT 1
            """,
            (account_id,),
        ).fetchone()
    else:
        row = connection.execute(
            """
            SELECT *
            FROM manual_link_import_runs
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

    if row is None:
        return {
            "exists": False,
            "active": False,
            "channels_total": manual_channel_source_count(),
        }

    result = dict(row)
    run_account_id = int(result.get("account_id", 0) or 0)
    total = int(result.get("total_items", 0) or 0)
    processed = int(result.get("processed_items", 0) or 0)
    pending_sources_row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM manual_channel_scan_queue
        WHERE run_id=? AND status='PENDING'
        """,
        (int(result.get("id", 0) or 0),),
    ).fetchone()
    pending_links_row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM manual_discovered_link_queue
        WHERE run_id=? AND status='PENDING'
        """,
        (int(result.get("id", 0) or 0),),
    ).fetchone()
    pending_sources = int(pending_sources_row["total"] or 0)
    pending_links = int(pending_links_row["total"] or 0)
    result.update(
        {
            "exists": True,
            "active": manual_link_import_task_active(run_account_id),
            "remaining_items": max(0, total - processed),
            "pending_sources": pending_sources,
            "pending_links": pending_links,
            "remaining_work": (
                max(0, total - processed) + pending_sources + pending_links
            ),
            "country_label": smart_country_label(
                str(result.get("country_code", ""))
            ),
            "channels_total": manual_channel_source_count(),
            "channels_country": manual_channel_source_count(
                str(result.get("country_code", ""))
            ),
        }
    )
    return result


def create_manual_link_import_run(
    account_id: int,
    country_code: str,
    usernames: list[str],
    *,
    duplicate_inputs: int = 0,
) -> int:
    now = utc_now()
    cursor = connection.execute(
        """
        INSERT INTO manual_link_import_runs(
            account_id,country_code,status,total_items,duplicate_inputs,
            created_at,updated_at
        ) VALUES(?,?,'PENDING',?,?,?,?)
        """,
        (
            int(account_id),
            str(country_code).upper()[:8],
            len(usernames),
            max(0, int(duplicate_inputs)),
            now,
            now,
        ),
    )
    run_id = int(cursor.lastrowid)
    connection.executemany(
        """
        INSERT INTO manual_link_import_items(
            run_id,sort_order,username,status,created_at,updated_at
        ) VALUES(?,?,?,'PENDING',?,?)
        """,
        [
            (run_id, index, username, now, now)
            for index, username in enumerate(usernames, start=1)
        ],
    )
    connection.commit()
    return run_id


def _manual_import_update_run(
    run_id: int,
    sql_set: str,
    values: tuple[object, ...] = (),
) -> None:
    connection.execute(
        f"""
        UPDATE manual_link_import_runs
        SET {sql_set}, updated_at=?
        WHERE id=?
        """,
        (*values, utc_now(), int(run_id)),
    )
    connection.commit()


def _manual_import_finish_item(
    run_id: int,
    item_id: int,
    status: str,
    *,
    counter: str,
    entity_type: str = "",
    entity_id: int = 0,
    error: str = "",
    country_added: bool = False,
) -> None:
    allowed_counters = {
        "groups_new",
        "groups_existing",
        "channels_new",
        "channels_existing",
        "invalid_items",
        "error_items",
    }
    if status not in MANUAL_LINK_IMPORT_FINAL_STATUSES:
        raise ValueError(f"Неизвестный статус импорта: {status}")
    if counter not in allowed_counters:
        raise ValueError(f"Неизвестный счётчик импорта: {counter}")

    now = utc_now()
    connection.execute(
        """
        UPDATE manual_link_import_items
        SET status=?, entity_type=?, entity_id=?, error=?, updated_at=?
        WHERE id=? AND run_id=?
        """,
        (
            status,
            str(entity_type)[:20],
            int(entity_id or 0),
            str(error)[:900],
            now,
            int(item_id),
            int(run_id),
        ),
    )
    country_sql = ", groups_country_added=groups_country_added+1" if country_added else ""
    connection.execute(
        f"""
        UPDATE manual_link_import_runs
        SET processed_items=processed_items+1,
            {counter}={counter}+1
            {country_sql},
            last_error=?,
            updated_at=?
        WHERE id=?
        """,
        (
            str(error)[:900],
            now,
            int(run_id),
        ),
    )
    connection.commit()


def _manual_import_finish_folder(
    run_id: int,
    item_id: int,
    *,
    folder_title: str,
    groups_new: int,
    groups_existing: int,
    groups_country_added: int,
    channels_new: int,
    channels_existing: int,
    skipped_chats: int,
) -> None:
    """Фиксирует результат одной общей папки и всех чатов внутри неё."""
    now = utc_now()
    summary = (
        f"{folder_title}: групп новых {groups_new}, уже были {groups_existing}; "
        f"каналов новых {channels_new}, уже были {channels_existing}; "
        f"пропущено {skipped_chats}"
    )
    connection.execute(
        """
        UPDATE manual_link_import_items
        SET status='FOLDER_IMPORTED',entity_type='chatlist',
            entity_id=0,error=?,updated_at=?
        WHERE id=? AND run_id=?
        """,
        (summary[:900], now, int(item_id), int(run_id)),
    )
    connection.execute(
        """
        UPDATE manual_link_import_runs
        SET processed_items=processed_items+1,
            groups_new=groups_new+?,
            groups_existing=groups_existing+?,
            groups_country_added=groups_country_added+?,
            channels_new=channels_new+?,
            channels_existing=channels_existing+?,
            invalid_items=invalid_items+?,
            last_error='',
            updated_at=?
        WHERE id=?
        """,
        (
            max(0, int(groups_new)),
            max(0, int(groups_existing)),
            max(0, int(groups_country_added)),
            max(0, int(channels_new)),
            max(0, int(channels_existing)),
            max(0, int(skipped_chats)),
            now,
            int(run_id),
        ),
    )
    connection.commit()


def save_manual_channel_source(
    entity: tg_types.Channel,
    country_code: str,
    *,
    account_id: int,
    run_id: int,
) -> bool:
    """Сохраняет канал как источник; True означает впервые для страны."""
    code = str(country_code).upper()[:8]
    existing = connection.execute(
        """
        SELECT id
        FROM manual_channel_sources
        WHERE telegram_id=? AND country_code=?
        """,
        (int(entity.id), code),
    ).fetchone()
    now = utc_now()
    connection.execute(
        """
        INSERT INTO manual_channel_sources(
            telegram_id,access_hash,username,title,country_code,
            first_account_id,source_import_run_id,scan_status,
            first_seen_at,last_seen_at
        ) VALUES(?,?,?,?,?,?,?,'PENDING',?,?)
        ON CONFLICT(telegram_id,country_code) DO UPDATE SET
            access_hash=excluded.access_hash,
            username=excluded.username,
            title=excluded.title,
            last_seen_at=excluded.last_seen_at
        """,
        (
            int(entity.id),
            str(getattr(entity, "access_hash", "") or ""),
            str(getattr(entity, "username", "") or "")[:80],
            str(getattr(entity, "title", "") or "Без названия")[:300],
            code,
            int(account_id),
            int(run_id),
            now,
            now,
        ),
    )
    connection.commit()
    return existing is None


def queue_manual_channel_scan(
    entity: tg_types.Channel,
    *,
    run_id: int,
    country_code: str,
    depth: int,
) -> bool:
    """Ставит канал в фоновый обход конкретного импорта."""
    now = utc_now()
    before = connection.total_changes
    connection.execute(
        """
        INSERT OR IGNORE INTO manual_channel_scan_queue(
            run_id,telegram_id,access_hash,username,title,country_code,
            depth,status,created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,'PENDING',?,?)
        """,
        (
            int(run_id),
            int(entity.id),
            str(getattr(entity, "access_hash", "") or ""),
            str(getattr(entity, "username", "") or "")[:80],
            str(getattr(entity, "title", "") or "Без названия")[:300],
            str(country_code).upper()[:8],
            max(0, int(depth)),
            now,
            now,
        ),
    )
    inserted = connection.total_changes > before
    connection.commit()
    return inserted


def enqueue_manual_discovered_links(
    run_id: int,
    country_code: str,
    usernames: Iterable[str],
    *,
    source_username: str,
    depth: int,
) -> int:
    row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM manual_discovered_link_queue
        WHERE run_id=?
        """,
        (int(run_id),),
    ).fetchone()
    room = max(
        0,
        MANUAL_LINK_IMPORT_MAX_DISCOVERED_LINKS - int(row["total"] or 0),
    )
    if room <= 0:
        return 0

    added = 0
    now = utc_now()
    source_key = str(source_username or "").casefold()
    for username in usernames:
        username = str(username or "").strip().lower()
        if not username or username.casefold() == source_key:
            continue
        before = connection.total_changes
        connection.execute(
            """
            INSERT OR IGNORE INTO manual_discovered_link_queue(
                run_id,username,source_username,country_code,depth,
                status,created_at,updated_at
            ) VALUES(?,?,?,?,?,'PENDING',?,?)
            """,
            (
                int(run_id),
                username,
                str(source_username)[:80],
                str(country_code).upper()[:8],
                max(0, int(depth)),
                now,
                now,
            ),
        )
        if connection.total_changes > before:
            added += 1
            room -= 1
            if room <= 0:
                break
    connection.commit()
    return added


async def scan_manual_channel_source(
    client: TelegramClient,
    run_id: int,
    row: sqlite3.Row,
) -> int:
    """Сканирует один канал. Возвращает примерное число Telegram-запросов."""
    queue_id = int(row["id"])
    username = str(row["username"] or "").lower()
    country_code = str(row["country_code"] or "").upper()
    depth = max(0, int(row["depth"] or 0))
    connection.execute(
        """
        UPDATE manual_channel_scan_queue
        SET status='PROCESSING',last_error='',updated_at=?
        WHERE id=?
        """,
        (utc_now(), queue_id),
    )
    connection.commit()

    requests_used = 0
    messages_scanned = 0
    last_message_id = 0
    linked_usernames: set[str] = set()
    try:
        entity = await client.get_entity(username)
        requests_used += 1
        if not isinstance(entity, tg_types.Channel):
            raise RuntimeError("источник больше не является каналом")

        full = await client(
            tg_functions.channels.GetFullChannelRequest(channel=entity)
        )
        requests_used += 1
        linked_usernames.update(
            extract_public_usernames(
                str(getattr(full.full_chat, "about", "") or "")
            )
        )
        linked_chat_id = int(
            getattr(full.full_chat, "linked_chat_id", 0) or 0
        )
        if linked_chat_id:
            for linked in list(getattr(full, "chats", None) or []):
                if int(getattr(linked, "id", 0) or 0) != linked_chat_id:
                    continue
                linked_username = str(
                    getattr(linked, "username", "") or ""
                ).lower()
                if linked_username:
                    linked_usernames.add(linked_username)
                break

        recent = await client.get_messages(
            entity,
            limit=MANUAL_LINK_IMPORT_SOURCE_MESSAGE_LIMIT,
        )
        requests_used += 1
        for message in list(recent or []):
            messages_scanned += 1
            last_message_id = max(
                last_message_id,
                int(getattr(message, "id", 0) or 0),
            )
            linked_usernames.update(
                extract_public_usernames(message_link_text(message))
            )

        added = enqueue_manual_discovered_links(
            run_id,
            country_code,
            linked_usernames,
            source_username=username,
            depth=depth,
        )
        now = utc_now()
        next_scan_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=SOURCE_RESCAN_INTERVAL_SECONDS)
        ).isoformat(timespec="seconds")
        connection.execute(
            """
            UPDATE manual_channel_scan_queue
            SET status='SCANNED',links_found=?,messages_scanned=?,
                last_error='',updated_at=?
            WHERE id=?
            """,
            (len(linked_usernames), messages_scanned, now, queue_id),
        )
        connection.execute(
            """
            UPDATE manual_channel_sources
            SET scan_status='SCANNED',last_scanned_at=?,last_error='',
                last_seen_at=?,last_message_id=MAX(last_message_id,?),
                next_scan_at=?,scan_count=scan_count+1,
                links_found_total=links_found_total+?
            WHERE telegram_id=? AND country_code=?
            """,
            (
                now,
                now,
                last_message_id,
                next_scan_at,
                len(linked_usernames),
                int(entity.id),
                country_code,
            ),
        )
        connection.execute(
            """
            UPDATE manual_link_import_runs
            SET source_channels_scanned=source_channels_scanned+1,
                source_messages_scanned=source_messages_scanned+?,
                source_links_found=source_links_found+?,
                last_username=?,last_error='',updated_at=?
            WHERE id=?
            """,
            (
                messages_scanned,
                added,
                f"@{username}",
                now,
                int(run_id),
            ),
        )
        connection.commit()
        return max(1, requests_used)

    except tg_errors.FloodWaitError:
        connection.execute(
            """
            UPDATE manual_channel_scan_queue
            SET status='PENDING',last_error='FloodWait',updated_at=?
            WHERE id=?
            """,
            (utc_now(), queue_id),
        )
        connection.commit()
        raise
    except Exception as error:
        if is_session_loss_error(error):
            connection.execute(
                """
                UPDATE manual_channel_scan_queue
                SET status='PENDING',last_error=?,updated_at=?
                WHERE id=?
                """,
                ("Telegram-session требует проверки", utc_now(), queue_id),
            )
            connection.commit()
            raise
        now = utc_now()
        connection.execute(
            """
            UPDATE manual_channel_scan_queue
            SET status='ERROR',last_error=?,updated_at=?
            WHERE id=?
            """,
            (str(error)[:900], now, queue_id),
        )
        connection.execute(
            """
            UPDATE manual_link_import_runs
            SET error_items=error_items+1,last_error=?,updated_at=?
            WHERE id=?
            """,
            (f"Канал @{username}: {error}"[:900], now, int(run_id)),
        )
        connection.commit()
        return max(1, requests_used)


async def process_manual_discovered_link(
    client: TelegramClient,
    run_id: int,
    account_id: int,
    row: sqlite3.Row,
) -> int:
    """Проверяет одну найденную в канале ссылку и сохраняет результат."""
    item_id = int(row["id"])
    username = str(row["username"] or "").lower()
    country_code = str(row["country_code"] or "").upper()
    depth = max(0, int(row["depth"] or 0))
    now = utc_now()
    connection.execute(
        """
        UPDATE manual_discovered_link_queue
        SET status='PROCESSING',last_error='',updated_at=?
        WHERE id=?
        """,
        (now, item_id),
    )
    connection.commit()

    # Уже известная группа привязывается к стране локально, без API lookup.
    existing_group = connection.execute(
        """
        SELECT id,telegram_id FROM groups
        WHERE lower(username)=lower(?) LIMIT 1
        """,
        (username,),
    ).fetchone()
    if existing_group is not None:
        country_added = record_group_country_hit(
            int(existing_group["id"]),
            country_code,
            account_id=account_id,
        )
        _ensure_account_group_state(int(existing_group["id"]), "Связи")
        connection.execute(
            """
            UPDATE manual_discovered_link_queue
            SET status='GROUP_CACHED',entity_type='group',entity_id=?,updated_at=?
            WHERE id=?
            """,
            (int(existing_group["telegram_id"]), utc_now(), item_id),
        )
        connection.execute(
            """
            UPDATE manual_link_import_runs
            SET linked_groups_existing=linked_groups_existing+1,
                groups_country_added=groups_country_added+?,
                last_username=?,last_error='',updated_at=?
            WHERE id=?
            """,
            (1 if country_added else 0, f"@{username}", utc_now(), int(run_id)),
        )
        connection.commit()
        return 0

    try:
        entity = await client.get_entity(username)
        if not isinstance(entity, tg_types.Channel):
            status = "SKIPPED"
            entity_type = ""
            entity_id = 0
        elif not getattr(entity, "username", None):
            status = "SKIPPED"
            entity_type = ""
            entity_id = int(entity.id)
        elif bool(getattr(entity, "scam", False)) or bool(
            getattr(entity, "fake", False)
        ):
            status = "SKIPPED"
            entity_type = ""
            entity_id = int(entity.id)
        elif bool(getattr(entity, "megagroup", False)) and not bool(
            getattr(entity, "gigagroup", False)
        ):
            before = connection.execute(
                "SELECT id FROM groups WHERE telegram_id=?",
                (int(entity.id),),
            ).fetchone()
            saved_id = save_search_result(
                entity,
                "Связи",
                about="",
                source_query=f"manual_channel_link:{run_id}",
                relevance=900,
                participants_count=int(
                    getattr(entity, "participants_count", 0) or 0
                ),
                country_code=country_code,
                last_activity_at="",
            )
            country_added = record_group_country_hit(
                int(saved_id),
                country_code,
                account_id=account_id,
            )
            status = "GROUP_NEW" if before is None else "GROUP_EXISTING"
            entity_type = "group"
            entity_id = int(entity.id)
            connection.execute(
                f"""
                UPDATE manual_link_import_runs
                SET {'linked_groups_new' if before is None else 'linked_groups_existing'}=
                    {'linked_groups_new' if before is None else 'linked_groups_existing'}+1,
                    groups_country_added=groups_country_added+?,
                    last_username=?,last_error='',updated_at=?
                WHERE id=?
                """,
                (
                    1 if country_added else 0,
                    f"@{username}",
                    utc_now(),
                    int(run_id),
                ),
            )
        else:
            channel_added = save_manual_channel_source(
                entity,
                country_code,
                account_id=account_id,
                run_id=run_id,
            )
            if depth < MANUAL_LINK_IMPORT_MAX_CHANNEL_DEPTH:
                queue_manual_channel_scan(
                    entity,
                    run_id=run_id,
                    country_code=country_code,
                    depth=depth + 1,
                )
            status = "CHANNEL_NEW" if channel_added else "CHANNEL_EXISTING"
            entity_type = "channel"
            entity_id = int(entity.id)
            counter = (
                "linked_channels_new"
                if channel_added
                else "linked_channels_existing"
            )
            connection.execute(
                f"""
                UPDATE manual_link_import_runs
                SET {counter}={counter}+1,last_username=?,last_error='',updated_at=?
                WHERE id=?
                """,
                (f"@{username}", utc_now(), int(run_id)),
            )

        connection.execute(
            """
            UPDATE manual_discovered_link_queue
            SET status=?,entity_type=?,entity_id=?,last_error='',updated_at=?
            WHERE id=?
            """,
            (status, entity_type, entity_id, utc_now(), item_id),
        )
        connection.commit()
        return 1

    except tg_errors.FloodWaitError:
        connection.execute(
            """
            UPDATE manual_discovered_link_queue
            SET status='PENDING',last_error='FloodWait',updated_at=?
            WHERE id=?
            """,
            (utc_now(), item_id),
        )
        connection.commit()
        raise
    except Exception as error:
        if is_session_loss_error(error):
            connection.execute(
                """
                UPDATE manual_discovered_link_queue
                SET status='PENDING',last_error=?,updated_at=?
                WHERE id=?
                """,
                ("Telegram-session требует проверки", utc_now(), item_id),
            )
            connection.commit()
            raise
        connection.execute(
            """
            UPDATE manual_discovered_link_queue
            SET status='ERROR',last_error=?,updated_at=?
            WHERE id=?
            """,
            (str(error)[:900], utc_now(), item_id),
        )
        connection.execute(
            """
            UPDATE manual_link_import_runs
            SET error_items=error_items+1,last_error=?,updated_at=?
            WHERE id=?
            """,
            (f"Ссылка @{username}: {error}"[:900], utc_now(), int(run_id)),
        )
        connection.commit()
        return 1


async def _manual_import_interruptible_wait(
    stop_event: asyncio.Event,
    seconds: int,
) -> bool:
    """True, если ожидание было прервано кнопкой «Стоп»."""
    try:
        await asyncio.wait_for(
            stop_event.wait(),
            timeout=max(0, int(seconds)),
        )
        return True
    except asyncio.TimeoutError:
        return False


async def manual_link_import_worker(
    run_id: int,
    account_id: int,
) -> None:
    account_id = int(account_id)
    run_id = int(run_id)
    stop_event = manual_link_import_stop_event(account_id)
    stop_event.clear()
    client: TelegramClient | None = None
    tokens = None
    processed_in_batch = 0

    try:
        run_row = connection.execute(
            "SELECT * FROM manual_link_import_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if run_row is None:
            return
        country_code = str(run_row["country_code"] or "").upper()

        _manual_import_update_run(
            run_id,
            "status='RUNNING', stop_requested=0, last_error='', resume_at='', finished_at=''",
        )
        client = await web_get_account_client(account_id)
        tokens = _ctx(account_id, client)
        smart_mark_action("catalog_import")

        while not stop_event.is_set():
            wait_until = floodwait_resume_at("catalog_import")
            now_dt = datetime.now(timezone.utc)
            if wait_until is not None and wait_until > now_dt:
                _manual_import_update_run(
                    run_id,
                    "status='FLOODWAIT', resume_at=?, last_error=?",
                    (
                        wait_until.isoformat(timespec="seconds"),
                        "Действует общий FloodWait Telegram для аккаунта",
                    ),
                )
                return

            item = connection.execute(
                """
                SELECT *
                FROM manual_link_import_items
                WHERE run_id=? AND status='PENDING'
                ORDER BY sort_order,id
                LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if item is None:
                source_item = connection.execute(
                    """
                    SELECT * FROM manual_channel_scan_queue
                    WHERE run_id=? AND status='PENDING'
                    ORDER BY depth,id LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()
                discovered_item = None
                if source_item is None:
                    discovered_item = connection.execute(
                        """
                        SELECT * FROM manual_discovered_link_queue
                        WHERE run_id=? AND status='PENDING'
                        ORDER BY depth,id LIMIT 1
                        """,
                        (run_id,),
                    ).fetchone()

                if source_item is not None or discovered_item is not None:
                    _manual_import_update_run(
                        run_id,
                        "status='SCANNING',resume_at=''",
                    )
                    try:
                        if source_item is not None:
                            work_weight = await scan_manual_channel_source(
                                client,
                                run_id,
                                source_item,
                            )
                        else:
                            work_weight = await process_manual_discovered_link(
                                client,
                                run_id,
                                account_id,
                                discovered_item,
                            )
                    except tg_errors.FloodWaitError as error:
                        seconds = max(1, int(error.seconds))
                        resume_at = set_floodwait_after(
                            "catalog_import",
                            seconds,
                        )
                        _manual_import_update_run(
                            run_id,
                            "status='FLOODWAIT',resume_at=?,last_error=?",
                            (
                                resume_at.isoformat(timespec="seconds"),
                                f"Telegram потребовал паузу {seconds} сек. во время сканирования каналов",
                            ),
                        )
                        return
                    except Exception as error:
                        if is_session_loss_error(error):
                            mark_account_auth_required_state(
                                account_id,
                                f"Фоновое сканирование каналов: {error}",
                            )
                        raise

                    processed_in_batch += max(0, int(work_weight))
                    if processed_in_batch >= MANUAL_LINK_IMPORT_BATCH_SIZE:
                        processed_in_batch = 0
                        resume_at = datetime.now(timezone.utc) + timedelta(
                            seconds=MANUAL_LINK_IMPORT_BATCH_PAUSE_SECONDS
                        )
                        _manual_import_update_run(
                            run_id,
                            "status='WAITING',resume_at=?",
                            (resume_at.isoformat(timespec="seconds"),),
                        )
                        stopped = await _manual_import_interruptible_wait(
                            stop_event,
                            MANUAL_LINK_IMPORT_BATCH_PAUSE_SECONDS,
                        )
                    else:
                        stopped = await _manual_import_interruptible_wait(
                            stop_event,
                            MANUAL_LINK_IMPORT_ITEM_DELAY_SECONDS,
                        )
                    if stopped:
                        break
                    continue

                _manual_import_update_run(
                    run_id,
                    "status='COMPLETED', last_username='', last_error='', resume_at='', finished_at=?",
                    (utc_now(),),
                )
                try:
                    row = connection.execute(
                        """
                        SELECT processed_items,groups_new,channels_new,
                               linked_groups_new,linked_channels_new
                        FROM manual_link_import_runs WHERE id=?
                        """,
                        (run_id,),
                    ).fetchone()
                    smart_record_success(
                        "catalog_import",
                        amount=int(row["processed_items"] or 0),
                        details=(
                            f"Ручной импорт: групп +{int(row['groups_new'] or 0)}, "
                            f"каналов +{int(row['channels_new'] or 0)}, "
                            f"из связей групп +{int(row['linked_groups_new'] or 0)}, "
                            f"каналов +{int(row['linked_channels_new'] or 0)}"
                        ),
                    )
                except Exception:
                    logger.debug(
                        "Не удалось обновить Smart Core ручного импорта",
                        exc_info=True,
                    )
                return

            item_id = int(item["id"])
            slug = str(item["username"] or "").strip()
            connection.execute(
                """
                UPDATE manual_link_import_items
                SET status='PROCESSING',error='',updated_at=?
                WHERE id=?
                """,
                (utc_now(), item_id),
            )
            connection.execute(
                """
                UPDATE manual_link_import_runs
                SET last_username=?,status='RUNNING',resume_at='',updated_at=?
                WHERE id=?
                """,
                (slug, utc_now(), run_id),
            )
            connection.commit()

            try:
                invite = await client(
                    tg_functions.chatlists.CheckChatlistInviteRequest(
                        slug=slug
                    )
                )
                folder_title = _manual_text_value(
                    getattr(invite, "title", None)
                ).strip()
                folder_title = (folder_title or "Общая папка")[:80]

                groups_new = 0
                groups_existing = 0
                groups_country_added = 0
                channels_new = 0
                channels_existing = 0
                skipped_chats = 0

                for chat in list(getattr(invite, "chats", None) or []):
                    if not isinstance(chat, tg_types.Channel):
                        skipped_chats += 1
                        continue
                    if not getattr(chat, "username", None):
                        # Закрытые чаты из общей папки локально не сохраняем:
                        # очередь каталога не сможет повторно открыть их по
                        # public username без импорта папки в аккаунт.
                        skipped_chats += 1
                        continue
                    if bool(getattr(chat, "scam", False)) or bool(
                        getattr(chat, "fake", False)
                    ):
                        skipped_chats += 1
                        continue

                    if bool(getattr(chat, "megagroup", False)) and not bool(
                        getattr(chat, "gigagroup", False)
                    ):
                        existing = connection.execute(
                            "SELECT id FROM groups WHERE telegram_id=?",
                            (int(chat.id),),
                        ).fetchone()
                        saved_id = save_search_result(
                            chat,
                            folder_title[:40],
                            about="",
                            source_query=f"chatlist:{slug}",
                            relevance=1000,
                            participants_count=int(
                                getattr(chat, "participants_count", 0) or 0
                            ),
                            country_code=country_code,
                            last_activity_at="",
                        )
                        if existing is None:
                            groups_new += 1
                        else:
                            groups_existing += 1
                        if record_group_country_hit(
                            int(saved_id),
                            country_code,
                            account_id=account_id,
                        ):
                            groups_country_added += 1
                        continue

                    channel_added = save_manual_channel_source(
                        chat,
                        country_code,
                        account_id=account_id,
                        run_id=run_id,
                    )
                    queue_manual_channel_scan(
                        chat,
                        run_id=run_id,
                        country_code=country_code,
                        depth=0,
                    )
                    if channel_added:
                        channels_new += 1
                    else:
                        channels_existing += 1

                _manual_import_finish_folder(
                    run_id,
                    item_id,
                    folder_title=folder_title,
                    groups_new=groups_new,
                    groups_existing=groups_existing,
                    groups_country_added=groups_country_added,
                    channels_new=channels_new,
                    channels_existing=channels_existing,
                    skipped_chats=skipped_chats,
                )

            except tg_errors.FloodWaitError as error:
                seconds = max(1, int(error.seconds))
                connection.execute(
                    """
                    UPDATE manual_link_import_items
                    SET status='PENDING',error=?,updated_at=?
                    WHERE id=?
                    """,
                    (f"FloodWait {seconds} сек.", utc_now(), item_id),
                )
                resume_at = set_floodwait_after(
                    "catalog_import",
                    seconds,
                )
                _manual_import_update_run(
                    run_id,
                    "status='FLOODWAIT',resume_at=?,last_error=?",
                    (
                        resume_at.isoformat(timespec="seconds"),
                        f"Telegram потребовал паузу {seconds} сек.",
                    ),
                )
                logger.warning(
                    "Импорт addlist account=%s run=%s: FloodWait %s сек. на %s",
                    account_id,
                    run_id,
                    seconds,
                    slug,
                )
                return
            except (
                tg_errors.UsernameInvalidError,
                tg_errors.UsernameNotOccupiedError,
                tg_errors.ChannelPrivateError,
            ) as error:
                _manual_import_finish_item(
                    run_id,
                    item_id,
                    "UNAVAILABLE",
                    counter="invalid_items",
                    error=str(error),
                )
            except tg_errors.RPCError as error:
                if is_session_loss_error(error):
                    connection.execute(
                        """
                        UPDATE manual_link_import_items
                        SET status='PENDING',error=?,updated_at=?
                        WHERE id=?
                        """,
                        ("Telegram-session требует проверки", utc_now(), item_id),
                    )
                    connection.commit()
                    mark_account_auth_required_state(
                        account_id,
                        f"Ручной импорт ссылок: {error}",
                    )
                    raise
                _manual_import_finish_item(
                    run_id,
                    item_id,
                    "ERROR",
                    counter="error_items",
                    error=str(error),
                )
            except Exception as error:
                if is_session_loss_error(error):
                    connection.execute(
                        """
                        UPDATE manual_link_import_items
                        SET status='PENDING',error=?,updated_at=?
                        WHERE id=?
                        """,
                        ("Telegram-session требует проверки", utc_now(), item_id),
                    )
                    connection.commit()
                    mark_account_auth_required_state(
                        account_id,
                        f"Ручной импорт ссылок: {error}",
                    )
                    raise
                _manual_import_finish_item(
                    run_id,
                    item_id,
                    "ERROR",
                    counter="error_items",
                    error=str(error),
                )

            processed_in_batch += 1
            if stop_event.is_set():
                break

            if processed_in_batch >= MANUAL_LINK_IMPORT_BATCH_SIZE:
                processed_in_batch = 0
                resume_at = datetime.now(timezone.utc) + timedelta(
                    seconds=MANUAL_LINK_IMPORT_BATCH_PAUSE_SECONDS
                )
                _manual_import_update_run(
                    run_id,
                    "status='WAITING',resume_at=?",
                    (resume_at.isoformat(timespec="seconds"),),
                )
                stopped = await _manual_import_interruptible_wait(
                    stop_event,
                    MANUAL_LINK_IMPORT_BATCH_PAUSE_SECONDS,
                )
                if stopped:
                    break
                _manual_import_update_run(
                    run_id,
                    "status='RUNNING',resume_at=''",
                )
            else:
                stopped = await _manual_import_interruptible_wait(
                    stop_event,
                    MANUAL_LINK_IMPORT_ITEM_DELAY_SECONDS,
                )
                if stopped:
                    break

        _manual_import_update_run(
            run_id,
            "status='STOPPED',stop_requested=1,last_username='',resume_at='',finished_at=?",
            (utc_now(),),
        )

    except asyncio.CancelledError:
        _manual_import_update_run(
            run_id,
            "status='INTERRUPTED',last_error=?,resume_at=''",
            ("Импорт прерван остановкой программы",),
        )
        raise
    except Exception as error:
        _manual_import_update_run(
            run_id,
            "status='FAILED',last_error=?,resume_at='',finished_at=?",
            (str(error)[:900], utc_now()),
        )
        logger.exception(
            "Ручной импорт ссылок завершился ошибкой account=%s run=%s",
            account_id,
            run_id,
        )
    finally:
        if tokens is not None:
            _ctx_reset(tokens)
        if client is not None:
            await web_release_temporary_account_client(account_id)


def manual_link_import_task_done(
    account_id: int,
    task: asyncio.Task,
) -> None:
    if manual_link_import_tasks.get(int(account_id)) is task:
        manual_link_import_tasks.pop(int(account_id), None)
    if task.cancelled():
        return
    try:
        task.exception()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Не удалось получить результат ручного импорта")


def start_manual_link_import_task(run_id: int, account_id: int) -> None:
    task = asyncio.create_task(
        manual_link_import_worker(run_id, account_id),
        name=f"manual-link-import-{account_id}-{run_id}",
    )
    manual_link_import_tasks[int(account_id)] = task
    task.add_done_callback(
        lambda finished, aid=int(account_id): manual_link_import_task_done(
            aid,
            finished,
        )
    )


def _manual_import_account_error(account_id: int) -> str:
    row = web_account_row(account_id)
    if row is None:
        return "Аккаунт не найден"
    state = str(row["account_state"] or "READY")
    if state in {"LOST", "AUTH_REQUIRED"}:
        return "Сначала восстанови или проверь Telegram-session аккаунта"
    if account_worker_running(account_id):
        return (
            "Сначала останови worker этого аккаунта. Ручной импорт не "
            "запускается одновременно с поиском, индексацией или очередью."
        )
    if manual_link_import_task_active(account_id):
        return "Для этого аккаунта уже идёт импорт ссылок"
    return ""


async def web_api_manual_link_import_start(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
        payload = await request.json()
        country_code = str(payload.get("country_code", "")).upper().strip()
        raw_links = str(payload.get("links", "") or "")

        if country_code not in SMART_COUNTRY_PROFILES:
            return web.json_response(
                {"ok": False, "error": "Выбери страну назначения"},
                status=400,
            )

        account_error = _manual_import_account_error(account_id)
        if account_error:
            return web.json_response(
                {"ok": False, "error": account_error},
                status=409,
            )

        wait_until = None
        client = web_account_clients.get(account_id)
        tokens = _ctx(account_id, client)
        try:
            wait_until = floodwait_resume_at("catalog_import")
        finally:
            _ctx_reset(tokens)
        if wait_until is not None and wait_until > datetime.now(timezone.utc):
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "На аккаунте ещё действует FloodWait Telegram: "
                        f"{_format_countdown(wait_until)}"
                    ),
                },
                status=429,
            )

        extracted = extract_chatlist_slugs(raw_links)
        if not extracted:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "Не найдено ссылок общей папки формата "
                        "https://t.me/addlist/..."
                    ),
                },
                status=400,
            )
        if len(extracted) > MANUAL_LINK_IMPORT_MAX_ITEMS:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        f"За один импорт можно обработать до "
                        f"{MANUAL_LINK_IMPORT_MAX_ITEMS} уникальных addlist-ссылок"
                    ),
                },
                status=413,
            )

        raw_mentions = CHATLIST_LINK_RE.findall(raw_links)
        raw_count = sum(1 for left, right in raw_mentions if left or right)
        duplicate_inputs = max(0, raw_count - len(extracted))
        run_id = create_manual_link_import_run(
            account_id,
            country_code,
            extracted,
            duplicate_inputs=duplicate_inputs,
        )
        start_manual_link_import_task(run_id, account_id)
        return web.json_response(
            {
                "ok": True,
                "run_id": run_id,
                "accepted": len(extracted),
                "duplicates": duplicate_inputs,
                "country_code": country_code,
                "message": (
                    f"Импорт запущен: {len(extracted)} общих папок → "
                    f"{smart_country_label(country_code)}"
                ),
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_manual_link_import_resume(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
        account_error = _manual_import_account_error(account_id)
        if account_error:
            return web.json_response(
                {"ok": False, "error": account_error},
                status=409,
            )

        run = connection.execute(
            """
            SELECT * FROM manual_link_import_runs
            WHERE account_id=?
            ORDER BY id DESC LIMIT 1
            """,
            (account_id,),
        ).fetchone()
        if run is None:
            return web.json_response(
                {"ok": False, "error": "Нет незавершённого импорта"},
                status=404,
            )
        remaining_folders = max(
            0,
            int(run["total_items"] or 0)
            - int(run["processed_items"] or 0),
        )
        pending_sources = int(
            connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM manual_channel_scan_queue
                WHERE run_id=? AND status='PENDING'
                """,
                (int(run["id"]),),
            ).fetchone()["total"]
            or 0
        )
        pending_links = int(
            connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM manual_discovered_link_queue
                WHERE run_id=? AND status='PENDING'
                """,
                (int(run["id"]),),
            ).fetchone()["total"]
            or 0
        )
        remaining = remaining_folders + pending_sources + pending_links
        if remaining <= 0:
            return web.json_response(
                {"ok": False, "error": "Этот импорт уже завершён"},
                status=409,
            )

        client = web_account_clients.get(account_id)
        tokens = _ctx(account_id, client)
        try:
            wait_until = floodwait_resume_at("catalog_import")
        finally:
            _ctx_reset(tokens)
        if wait_until is not None and wait_until > datetime.now(timezone.utc):
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "FloodWait Telegram ещё действует: "
                        f"{_format_countdown(wait_until)}"
                    ),
                },
                status=429,
            )

        manual_link_import_stop_event(account_id).clear()
        _manual_import_update_run(
            int(run["id"]),
            "status='PENDING',stop_requested=0,last_error='',resume_at='',finished_at=''",
        )
        start_manual_link_import_task(int(run["id"]), account_id)
        return web.json_response(
            {
                "ok": True,
                "message": f"Импорт продолжен, осталось задач: {remaining}",
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_manual_link_import_stop(
    request: web.Request,
) -> web.Response:
    account_id = int(request.match_info["account_id"])
    if not manual_link_import_task_active(account_id):
        return web.json_response(
            {"ok": True, "message": "Активного импорта уже нет"}
        )
    manual_link_import_stop_event(account_id).set()
    row = connection.execute(
        """
        SELECT id FROM manual_link_import_runs
        WHERE account_id=? ORDER BY id DESC LIMIT 1
        """,
        (account_id,),
    ).fetchone()
    if row is not None:
        _manual_import_update_run(
            int(row["id"]),
            "stop_requested=1,last_error='Остановка запрошена пользователем'",
        )
    return web.json_response(
        {"ok": True, "message": "Остановка импорта запрошена"}
    )


async def web_api_manual_link_import_status(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.query.get("account_id", "0") or 0)
    except ValueError:
        account_id = 0
    return web.json_response(
        {
            "ok": True,
            "import": manual_link_import_status_snapshot(account_id),
        }
    )


# ------------------------------------------------------------
# V56 WEB UI: НЕ ОДНА ДЛИННАЯ СТРАНИЦА, А ОТДЕЛЬНЫЕ ЭКРАНЫ
# ------------------------------------------------------------

WEB_PANEL_HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram Manager</title>
<style>
:root{
 --bg:#090d18;--panel:#121827;--panel2:#0f1626;--line:#28324b;
 --text:#f5f7ff;--muted:#97a1bb;--accent:#747cff;--green:#4ed49b;
 --yellow:#f1c45f;--red:#ff7581;--blue:#66b7ff
}
*{box-sizing:border-box}
body{margin:0;background:#090d18;color:var(--text);font-family:Inter,Segoe UI,Arial,sans-serif}
.shell{display:grid;grid-template-columns:230px minmax(0,1fr);min-height:100vh}
aside{height:100vh;position:sticky;top:0;background:#0c111e;border-right:1px solid var(--line);padding:22px 14px}
.brand{font-size:19px;font-weight:850;padding:0 10px 7px}.brand span{color:#9198ff}
.version{margin:0 10px 18px;color:var(--muted);font-size:12px}.version b{color:#cfd5ff}
.nav{display:flex;flex-direction:column;gap:3px}
.nav button{border:0;background:transparent;color:var(--muted);text-align:left;padding:11px 12px;border-radius:10px;font:inherit;cursor:pointer}
.nav button:hover,.nav button.active{background:#1a2237;color:#fff}
main{padding:25px;max-width:1500px;width:100%;margin:0 auto}
.view{display:none}.view.active{display:block}
.pagehead{display:flex;justify-content:space-between;align-items:center;gap:15px;margin-bottom:18px}
.pagehead h1{font-size:27px;margin:0}.muted{color:var(--muted);font-size:13px}.small{font-size:12px}
.status{padding:7px 11px;border:1px solid #2a5a45;border-radius:99px;background:#143125;color:#88e8bb;font-size:12px}
.card{background:linear-gradient(180deg,#151c2e,#111724);border:1px solid var(--line);border-radius:16px;padding:16px}
.grid4{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.grid3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.metric .label{font-size:11px;color:var(--muted)}.metric .num{font-size:28px;font-weight:850;margin-top:7px}
.section{margin-top:15px}.section h2{font-size:17px;margin:0 0 11px}
.btn{border:1px solid #394463;background:#202a43;color:#fff;border-radius:9px;padding:9px 11px;font-weight:650;cursor:pointer}
.btn:hover{background:#2b3656}.btn.primary{background:var(--accent);border-color:var(--accent)}.btn.danger{background:#3b2029;border-color:#67333d}.btn.good{background:#17372b;border-color:#2b684e}
.buttons{display:flex;gap:7px;flex-wrap:wrap}
.pill{display:inline-block;background:#252e47;color:#d0d6ed;padding:5px 8px;border-radius:99px;font-size:11px}
.ok{color:var(--green)}.warn{color:var(--yellow)}.bad{color:var(--red)}
.accounts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.account{border:1px solid var(--line);background:#111827;border-radius:15px;padding:15px}.account.running{border-color:#327258}.account h3{margin:0 0 4px;font-size:16px}
.account-head{display:flex;justify-content:space-between;gap:10px}
.statgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin:12px 0}.mini{background:#0d1422;border:1px solid #222b42;border-radius:9px;padding:8px}.mini b{display:block;font-size:17px}.mini span{font-size:10px;color:var(--muted)}
.task{background:#0b1220;border:1px solid #242e47;border-radius:10px;padding:10px;margin:9px 0;min-height:52px;font-size:12px}
.toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}
select,input,textarea{background:#0b1220;color:#fff;border:1px solid #313b59;border-radius:9px;padding:10px;font:inherit}
textarea{width:100%;resize:vertical;min-height:84px}
.toolbar select{min-width:230px}
.country-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}.country{position:relative;z-index:1;border:1px solid var(--line);background:#101725;color:#fff;border-radius:10px;padding:11px;text-align:left;cursor:pointer;pointer-events:auto;transition:border-color .15s ease,background .15s ease,transform .15s ease}.country:hover,.country:focus-visible{background:#171f34;border-color:#59678f;outline:none;transform:translateY(-1px)}.country.sel{background:#1c2445;border-color:#7079ff}.country b{display:block;margin-bottom:3px}.country-main{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}.country-import-btn{flex:0 0 auto;padding:7px 9px;font-size:11px}
.query-list{display:flex;flex-direction:column;gap:7px}.query{display:grid;grid-template-columns:auto 1fr auto;gap:9px;align-items:center;background:#0f1626;border:1px solid #25304a;border-radius:10px;padding:9px}.query.off{opacity:.58}.query-text{min-width:0;overflow-wrap:anywhere}.query-source{font-size:10px;color:var(--muted)}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid #232c42}.row:last-child{border-bottom:0}
.settings-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}.field{border:1px solid var(--line);background:#101725;border-radius:10px;padding:10px}.field label{display:block;font-size:11px;color:var(--muted);margin-bottom:5px}.field input,.field select{width:100%}
.folder{display:grid;grid-template-columns:1fr auto auto;gap:9px;align-items:center;padding:10px;border-bottom:1px solid #242d44}.folder:last-child{border-bottom:0}
.linkbox{white-space:pre-wrap;background:#0b101c;border:1px solid #29334c;padding:12px;border-radius:10px;color:#c8d3ff;max-height:300px;overflow:auto}
.notice{border:1px solid #31405f;background:#111a2c;border-radius:11px;padding:11px 12px;color:#cdd5ef;font-size:12px}
.formgrid{display:grid;grid-template-columns:1fr 1fr auto;gap:8px}
.hidden{display:none!important}
.toast{display:none;position:fixed;right:20px;bottom:20px;background:#202a43;border:1px solid #4b5b84;border-radius:10px;padding:11px 14px;z-index:10}
@media(max-width:1050px){.shell{grid-template-columns:1fr}aside{height:auto;position:static;border-right:0;border-bottom:1px solid var(--line)}.nav{flex-direction:row;overflow:auto}.nav button{white-space:nowrap}.accounts,.grid2{grid-template-columns:1fr}.grid4{grid-template-columns:repeat(2,1fr)}}
@media(max-width:650px){main{padding:14px}.grid3,.settings-grid,.country-grid{grid-template-columns:1fr}.statgrid{grid-template-columns:repeat(2,1fr)}.formgrid{grid-template-columns:1fr}.query{grid-template-columns:auto 1fr}.query .buttons{grid-column:2}}
</style>
</head>
<body>
<div class="shell">
<aside>
 <div class="brand">Telegram <span>Manager</span></div>
 <div class="version">Версия <b id="programVersion">1.1</b></div>
 <div class="nav">
  <button data-nav="dashboard" class="active" onclick="showView('dashboard')">🏠 Dashboard</button>
  <button data-nav="accounts" onclick="showView('accounts')">👥 Аккаунты</button>
  <button data-nav="search" onclick="showView('search')">🔎 Поиск</button>
  <button data-nav="catalog" onclick="showView('catalog')">📚 Каталог</button>
  <button data-nav="catalogfill" onclick="showView('catalogfill')">🌐 Общий поиск</button>
  <button data-nav="automation" onclick="showView('automation')">🧠 Автоматизация</button>
  <button data-nav="folders" onclick="showView('folders')">📁 Папки</button>
  <button data-nav="settings" onclick="showView('settings')">🛠 Настройки</button>
  <button data-nav="quality" onclick="showView('quality')">🧹 Качество</button>
  <button data-nav="recovery" onclick="showView('recovery')">♻️ Восстановление</button>
 </div>
</aside>
<main>

<section id="view-dashboard" class="view active">
 <div class="pagehead"><div><h1>Dashboard</h1><div class="muted" id="botline">Загрузка…</div></div><div class="status">● WEB ONLINE</div></div>
 <div class="grid4">
  <div class="card metric"><div class="label">Общий каталог</div><div class="num" id="dCatalog">—</div></div>
  <div class="card metric"><div class="label">Аккаунтов</div><div class="num" id="dAccounts">—</div></div>
  <div class="card metric"><div class="label">Работают сейчас</div><div class="num" id="dRunning">—</div></div>
  <div class="card metric"><div class="label">На восстановление</div><div class="num" id="dRecovery">—</div></div>
 </div>

 <div class="section card">
  <div class="account-head">
   <div>
    <h2 style="margin:0">🌐 Общий поиск групп</h2>
    <div class="muted" id="catalogFillDashText" style="margin-top:5px">
     Выбранные аккаунты могут отдельно наполнять общий каталог.
    </div>
   </div>
   <span class="pill" id="catalogFillDashState">⚪ остановлен</span>
  </div>
  <div class="buttons" style="margin-top:11px">
   <button class="btn primary" onclick="showView('catalogfill')">⚙️ Настроить / запустить</button>
   <button class="btn danger hidden" id="catalogFillDashStop" onclick="stopCatalogFill()">⏹ Остановить общий поиск</button>
  </div>
 </div>

 <div class="section"><h2>Управление аккаунтами</h2><div class="muted" style="margin-bottom:10px">Все сохранённые аккаунты всегда видны здесь. Можно запускать, останавливать и переходить к их основным разделам прямо с Dashboard.</div><div id="dashboardAccounts" class="accounts"></div></div>
</section>

<section id="view-accounts" class="view">
 <div class="pagehead"><div><h1>👥 Аккаунты</h1><div class="muted">Подключение, запуск, остановка и состояние каждого Telegram-профиля.</div></div></div>
 <div id="accountGrid" class="accounts"></div>
 <div class="section grid2">
  <div class="card">
   <h2>📱 По номеру / коду Telegram</h2>
   <div class="notice" style="margin-bottom:10px">Основной способ входа. Работает как раньше и никак не зависит от поддержки tdata.</div>
   <div class="formgrid">
    <input id="accName" placeholder="Название, например Czech #2">
    <input id="accPhone" placeholder="+420...">
    <button class="btn primary" id="phoneLoginBtn" onclick="startLogin()">Получить код</button>
   </div>
   <div id="loginSecond" class="formgrid hidden" style="margin-top:8px">
    <input id="accCode" placeholder="Код Telegram">
    <input id="accPassword" type="password" placeholder="2FA пароль">
    <button class="btn primary" onclick="confirmLogin()">Подключить</button>
   </div>
   <div id="loginMsg" class="muted" style="margin-top:8px"></div>
  </div>

  <div class="card">
   <div class="toolbar" style="margin-bottom:8px">
    <h2 style="margin:0">📂 Telegram Desktop tdata</h2>
    <span class="pill">дополнительный способ</span>
   </div>
   <div class="notice" style="margin-bottom:10px">Импорт из уже авторизованного Telegram Desktop. Исходная tdata не удаляется и не перезаписывается. Для Manager создаётся отдельная .session.</div>

   <input id="tdataName" placeholder="Название, например Czech tdata">

   <div class="toolbar" style="align-items:stretch;margin-top:6px">
    <input id="tdataPath" style="flex:1;min-width:260px" placeholder="Путь к папке tdata">
    <button class="btn" id="tdataBrowseBtn" onclick="selectTdataFolder()">📂 Выбрать папку</button>
    <button class="btn" id="tdataScanBtn" onclick="scanTdataAccounts()">🔍 Найти аккаунты</button>
   </div>

   <input id="tdataLocalPasscode" type="password" placeholder="Local Passcode Telegram Desktop (если есть)">

   <div id="tdataAccountBox" class="hidden" style="margin-top:10px">
    <div class="muted" style="margin-bottom:6px">Какой локальный профиль из этой tdata импортировать:</div>
    <select id="tdataAccountSelect" style="width:100%" onchange="tdataAccountChanged()"></select>
    <div id="tdataAccountInfo" class="notice" style="margin-top:8px"></div>
   </div>

   <input id="tdata2fa" type="password" style="margin-top:8px" placeholder="2FA пароль выбранного аккаунта (если есть)">

   <div class="buttons" style="margin-top:10px">
    <button class="btn" onclick="useDefaultTdataPath()">📍 Стандартная AppData</button>
    <button class="btn primary" id="tdataImportBtn" onclick="importTdataAccount()">📥 Импортировать выбранный</button>
   </div>

   <div id="tdataStatus" class="muted" style="margin-top:9px">Проверяю поддержку tdata…</div>
  </div>
 </div>
</section>

<section id="view-search" class="view">
 <div class="pagehead"><div><h1>🔎 Поиск</h1><div class="muted">Страны выбираются отдельно для каждого аккаунта, а поисковые фразы теперь общие внутри каждой страны.</div></div></div>
 <div class="toolbar"><span class="muted">Аккаунт:</span><select id="searchAccount" onchange="loadSearchConfig()"></select></div>
 <div class="grid2">
  <div class="card">
   <h2>🌍 Страны</h2>
   <div class="notice" style="margin-bottom:10px">Страны остаются индивидуальными для аккаунта. Но словарь каждой страны общий: загрузил Czech-слова один раз - их используют все аккаунты, у которых выбрана Чехия.</div>
   <div id="searchCountries" class="country-grid"></div>
  </div>
  <div class="card">
   <h2>⏭ Следующий поиск</h2>
   <div id="nextSearchBox" class="notice">Нет данных.</div>
   <div class="muted" style="margin-top:9px">Автопоиск берёт одну включённую фразу за цикл, затем двигает курсор дальше.</div>
   <h2 style="margin-top:16px">📊 Последний поиск</h2>
   <div id="lastSearchBox" class="notice">Ещё не запускался.</div>
  </div>
 </div>
 <div class="section card">
  <div class="toolbar">
   <h2 style="margin:0">📝 Общие поисковые фразы страны</h2>
   <select id="searchCountryEditor" onchange="loadSearchConfig(this.value)"></select>
   <button class="btn" onclick="resetCountryQueries()">↩ Восстановить встроенные</button>
  </div>
  <div id="queryList" class="query-list"></div>
  <div class="toolbar" style="margin-top:12px">
   <input id="newQuery" style="flex:1;min-width:260px" placeholder="Добавить свою фразу, например: brigáda Praha">
   <button class="btn primary" onclick="addSearchQuery()">➕ Добавить</button>
  </div>

  <div class="notice" style="margin-top:12px">
   <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
    <div>
     <b>📄 Массовое добавление из Блокнота</b>
     <div class="muted" style="margin-top:4px">
      Загрузи .txt: одна строка = одно слово или поисковая фраза.
      Файл добавляется в ОБЩИЙ словарь выбранной страны и сразу доступен всем аккаунтам этой страны.
     </div>
    </div>
    <div class="buttons">
     <input id="queryFileInput" class="hidden" type="file" accept=".txt,.lst,text/plain">
     <button class="btn" onclick="queryFileInput.click()">📂 Выбрать файл</button>
     <button class="btn primary" id="queryFileUploadBtn" onclick="uploadQueryFile()">⬆ Добавить из файла</button>
    </div>
   </div>
   <div id="queryFileInfo" class="muted" style="margin-top:8px">
    Оптимально: 50-300 тематических слов/фраз. За один файл принимается до 1000.
   </div>
  </div>
 </div>
</section>

<section id="view-catalog" class="view">
 <div class="pagehead"><div><h1>📚 Общий каталог</h1><div class="muted">Группы общие для всех аккаунтов. Повторная успешная обработка между аккаунтами блокируется.</div></div></div>
 <div class="grid4">
  <div class="card metric"><div class="label">Всего</div><div class="num" id="cTotal">—</div></div>
  <div class="card metric"><div class="label">FOUND</div><div class="num" id="cFound">—</div></div>
  <div class="card metric"><div class="label">Неликвид</div><div class="num" id="cLow">—</div></div>
  <div class="card metric"><div class="label">Старые на восстановление</div><div class="num" id="cRecovery">—</div></div>
 </div>
 <div class="section card">
  <h2>По странам</h2>
  <div class="muted" style="margin-bottom:10px">Нажми на страну, чтобы импортировать в неё общие папки Telegram формата t.me/addlist/...</div>
  <div id="catalogCountries" class="country-grid"></div>
 </div>

 <div id="sourceRescanStatus" class="section notice">
  📡 Автосканирование каналов-источников: загрузка…
 </div>

 <div id="countryImportPanel" class="section card hidden">
  <div class="account-head">
   <div>
    <h2 id="countryImportTitle" style="margin:0">📥 Импорт общих папок</h2>
    <div class="muted" style="margin-top:5px">Одна ссылка может содержать сразу много групп и каналов. Папка в Telegram-аккаунт не добавляется и вступления в чаты не происходит.</div>
   </div>
   <button class="btn" onclick="closeCountryImport()">✕ Закрыть</button>
  </div>

  <div class="toolbar" style="margin-top:13px">
   <span class="muted">Аккаунт для проверки ссылок:</span>
   <select id="linkImportAccount" onchange="loadLinkImportStatus()"></select>
  </div>

  <textarea id="linkImportText" style="min-height:150px" placeholder="https://t.me/addlist/XXXXXXXXXXXX&#10;https://t.me/addlist/ДРУГАЯ_ССЫЛКА&#10;&#10;Можно вставить сразу большой список - по одной ссылке на строку."></textarea>

  <div class="buttons" style="margin-top:10px">
   <button class="btn good" id="linkImportStartBtn" onclick="startCountryLinkImport()">▶ Начать импорт</button>
   <button class="btn primary" id="linkImportResumeBtn" onclick="resumeCountryLinkImport()">↻ Продолжить остаток</button>
   <button class="btn danger" id="linkImportStopBtn" onclick="stopCountryLinkImport()">⏹ Стоп</button>
  </div>

  <div id="linkImportStatus" class="notice" style="margin-top:12px">Выбери аккаунт и вставь addlist-ссылки.</div>
  <div class="muted" style="margin-top:9px">Публичные группы сохраняются в общий каталог выбранной страны. Публичные каналы сохраняются отдельно как источники этой страны. Закрытые чаты без public username пропускаются.</div>
 </div>
 <div class="section notice">🔒 Если группа уже реально добавляется/добавлена одним аккаунтом, другой аккаунт её больше не получает в свою очередь. Если аккаунт потерян — его группы освобождаются.</div>
</section>

<section id="view-catalogfill" class="view">
 <div class="pagehead">
  <div>
   <h1>🌐 Общий поиск и наполнение каталога</h1>
   <div class="muted">
    Выбери аккаунты. Каждый ищет только по СВОИМ выбранным странам и включённым фразам,
    а новые группы сохраняются в общий каталог.
   </div>
  </div>
  <span class="status" id="catalogFillState">● ОСТАНОВЛЕН</span>
 </div>

 <div class="grid3">
  <div class="card metric"><div class="label">Новых за текущий запуск</div><div class="num" id="fillNewGroups">0</div></div>
  <div class="card metric"><div class="label">Выполнено поисков</div><div class="num" id="fillSearches">0</div></div>
  <div class="card metric"><div class="label">Общий каталог сейчас</div><div class="num" id="fillCatalogTotal">0</div></div>
 </div>

 <div class="section grid2">
  <div class="card">
   <h2>👥 Аккаунты для поиска</h2>
   <div class="notice" style="margin-bottom:10px">
    Аккаунты можно выбрать независимо. Если выбранный аккаунт остановлен,
    кнопка запуска общего поиска сама запустит его worker.
   </div>
   <div id="catalogFillAccounts"></div>
  </div>

  <div class="card">
   <h2>🎯 Цель наполнения</h2>
   <div class="field">
    <label>Сколько НОВЫХ групп добавить в общий каталог</label>
    <input id="catalogFillTarget" type="number" min="0" step="1" value="500">
   </div>
   <div class="muted" style="margin-top:8px">
    0 = работать без конечной цели, пока не нажмёшь «Стоп».
   </div>

   <div class="buttons" style="margin-top:13px">
    <button class="btn good" id="catalogFillStartBtn" onclick="startCatalogFill()">▶ Запустить общий поиск</button>
    <button class="btn danger" id="catalogFillStopBtn" onclick="stopCatalogFill()">⏹ Стоп</button>
   </div>

   <div id="catalogFillMessage" class="notice" style="margin-top:12px">
    Поиск идёт по кругу: после последней включённой фразы страна снова начинается с первой.
   </div>
  </div>
 </div>

 <div class="section card">
  <h2>📊 Аккаунты в текущем запуске</h2>
  <div id="catalogFillStats"></div>
 </div>

 <div class="section notice">
  Важно: это отдельный режим НАПОЛНЕНИЯ КАТАЛОГА. Пока аккаунт участвует в нём,
  он не вступает в группы и не собирает папки - только ищет и сохраняет новые группы.
  Если один аккаунт получает FloodWait, он ждёт свою серверную паузу; задачи не
  перебрасываются на другой аккаунт для обхода ограничения.
 </div>
</section>

<section id="view-automation" class="view">
 <div class="pagehead"><div><h1>🧠 Автоматизация</h1><div class="muted">Smart Core, очередь, связи и риски отдельно для выбранного аккаунта.</div></div></div>
 <div class="toolbar"><span class="muted">Аккаунт:</span><select id="autoAccount" onchange="renderAutomation()"></select></div>
 <div class="grid2">
  <div class="card"><h2>Переключатели</h2><div id="smartRows"></div></div>
  <div class="card"><h2>🚦 Операции</h2><div id="ops"></div></div>
 </div>
 <div class="section card">
  <h2>📦 Очередь</h2>
  <div id="queueSummary" class="notice"></div>
  <div class="buttons" style="margin-top:10px">
   <button class="btn good" onclick="queueResume()">▶ Разрешить очередь</button>
   <button class="btn" onclick="queuePause()">⏸ Пауза очереди</button>
  </div>
 </div>
</section>

<section id="view-folders" class="view">
 <div class="pagehead"><div><h1>📁 Папки и ссылки</h1><div class="muted">Папки каждого аккаунта отдельно. Заполненные папки можно выгружать ссылками.</div></div></div>
 <div class="toolbar"><span class="muted">Аккаунт:</span><select id="folderAccountSelect" onchange="loadFolders(Number(this.value))"></select></div>
 <div class="card">
  <div id="folderList" class="muted">Выбери аккаунт.</div>
  <div class="buttons" style="margin-top:10px">
   <button class="btn primary" id="exportAllBtn" onclick="exportFull()" disabled>🔗 Выгрузить заполненные</button>
   <button class="btn" onclick="copyLinks()">📋 Скопировать ссылки</button>
  </div>
  <div id="exportLinks" class="linkbox hidden" style="margin-top:10px"></div>
 </div>
</section>

<section id="view-settings" class="view">
 <div class="pagehead"><div><h1>🛠 Настройки</h1><div class="muted">Числовые параметры конкретного аккаунта.</div></div></div>
 <div class="toolbar"><span class="muted">Аккаунт:</span><select id="settingsAccount" onchange="settingsAccountChanged()"></select></div>
 <div class="card">
  <div class="settings-grid">
   <div class="field"><label>Лимит поиска</label><input id="setSearchLimit" type="number" min="1" step="1"></div><div class="field"><label>Пауза автопоиска между фразами, сек.</label><input id="setSearchPause" type="number" min="0" step="1"></div>
   <div class="field"><label>Групп за запуск</label><input id="setMaxRun" type="number" min="1" step="1"></div>
   <div class="field"><label>Пауза после добавления, сек.</label><input id="setDelay" type="number" min="0" step="1"></div>
   <div class="field"><label>Синонимы</label><select id="setSyn"><option value="0">Выкл</option><option value="1">База</option><option value="2">Широко</option><option value="3">Максимум</option></select></div>
   <div class="field"><label>Ссылок в пакете</label><input id="setLinkBatch" type="number" min="1" step="1"></div>
   <div class="field"><label>Пауза связей, сек.</label><input id="setLinkPause" type="number" min="0" step="1"></div>
   <div class="field"><label>Пакетов связей</label><input id="setLinkBatches" type="number" min="1" step="1"></div>
  </div>
  <div class="buttons" style="margin-top:11px"><button class="btn primary" onclick="saveSettings()">💾 Сохранить</button><span id="settingsDraftHint" class="muted" style="align-self:center"></span></div>
 </div>
 <div class="section notice">
  🔓 Верхние лимиты числовых настроек сняты. Можно ставить свои значения.
  Для количества минимально 1, для пауз можно поставить 0.
  Smart Core при повышенном риске всё равно может самостоятельно увеличить фактическую паузу,
  а серверный FloodWait Telegram всегда имеет приоритет.
 </div>
 <div class="section notice">🔎 Пауза автопоиска теперь точная: если указано 900 сек., следующий обычный поисковый цикл будет разрешён через 900 сек. Smart Core может уменьшить ширину одного поиска при высоком риске, но больше не умножает время. FloodWait Telegram всегда имеет приоритет.</div><div class="section notice">🧹 Фильтр качества вынесен в отдельный раздел «Качество».</div>
</section>

<section id="view-quality" class="view">
 <div class="pagehead"><div><h1>🧹 Фильтр качества</h1><div class="muted">Глобальные правила общего каталога. Они одинаковы для всех аккаунтов.</div></div></div>

 <div class="section card">
  <div class="account-head">
   <div>
    <h2 id="qualityStateTitle" style="margin:0">Фильтр качества</h2>
    <div id="qualityStateText" class="muted" style="margin-top:5px">Загрузка…</div>
   </div>
   <button id="qualityToggleBtn" class="btn" onclick="toggleQuality()">Загрузка…</button>
  </div>
 </div>

 <div class="grid3">
  <div class="card metric"><div class="label">Минимум участников</div><div class="num" id="qMinMembers">—</div></div>
  <div class="card metric"><div class="label">Макс. неактивность</div><div class="num" id="qMaxDays">—</div></div>
  <div class="card metric"><div class="label">Отсеяно качеством</div><div class="num" id="qLowCount">—</div></div>
 </div>

 <div class="section card">
  <h2>⚡ Готовые режимы</h2>
  <div class="notice" style="margin-bottom:10px">Для поиска рабочих/вакансионных групп я бы использовал «Баланс»: не слишком мелкие группы и не слишком старые, но без чрезмерного отсечения локальных сообществ.</div>
  <div class="buttons">
   <button class="btn" onclick="qualityPreset('soft')">🌱 Мягкий · 50 / 90 дней</button>
   <button class="btn primary" onclick="qualityPreset('balanced')">⚖️ Баланс · 100 / 45 дней</button>
   <button class="btn" onclick="qualityPreset('strict')">🛡 Строгий · 250 / 30 дней</button>
  </div>
 </div>

 <div class="section card">
  <h2>🎚 Свои значения</h2>
  <div class="grid2">
   <div class="field"><label>Минимальное количество участников</label><input id="qualityMinMembers" type="number" min="1" max="1000000"></div>
   <div class="field"><label>Последняя активность не старше, дней</label><input id="qualityMaxDays" type="number" min="1" max="3650"></div>
  </div>
  <div class="buttons" style="margin-top:11px">
   <button class="btn primary" onclick="saveQuality()">💾 Сохранить и применить</button>
  </div>
  <div id="qualityResult" class="muted" style="margin-top:10px"></div>
 </div>

 <div class="section grid2">
  <div class="card">
   <h2>Как работает</h2>
   <div class="muted">
    Группа отсеивается, если известное число участников ниже минимума или последняя известная активность старше выбранного срока.
    При выключении проверки участников, активности и наличия сообщений полностью пропускаются во всех новых операциях.
   </div>
  </div>
  <div class="card">
   <h2>Что происходит после сохранения</h2>
   <div class="muted">
    Manager сразу пересчитывает уже известные данные локально без дополнительных запросов Telegram.
    При выключении ранее отсеянные качеством группы возвращаются в FOUND. Добавленные FOLDERED-группы не удаляются.
   </div>
  </div>
 </div>
</section>

<section id="view-recovery" class="view">
 <div class="pagehead"><div><h1>♻️ Восстановление</h1><div class="muted">Потерянные аккаунты, сверка FOLDERED и старые группы.</div></div></div>
 <div class="grid3">
  <div class="card metric"><div class="label">Legacy-групп</div><div class="num" id="rLegacy">—</div></div>
  <div class="card metric"><div class="label">Потерянных аккаунтов</div><div class="num" id="rLostAccounts">—</div></div>
  <div class="card metric"><div class="label">Групп ACCOUNT_LOST</div><div class="num" id="rLostGroups">—</div></div>
 </div>
 <div class="section"><div id="recoveryAccounts" class="accounts"></div></div>
</section>

</main>
</div>
<div id="toast" class="toast"></div>

<script>
let DATA=null, loginToken='', searchCountry='', linkImportCountry='', folderAccount=0, exportedText='', tdataAccounts=[], settingsDirty=false, settingsDraftAccountId=0, catalogFillSelectionDirty=false;

function esc(s){return String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#039;'}[m]))}
function escJs(s){return String(s??'').replace(/\\/g,'\\\\').replace(/'/g,"\\'")}
function filteredCandidatesText(value){
 const n=Math.max(0,Number(value)||0);
 const mod100=n%100;
 const mod10=n%10;
 if(mod100>=11&&mod100<=14)return `${n} отсеяно`;
 if(mod10===1)return `${n} отсеяна`;
 if(mod10>=2&&mod10<=4)return `${n} отсеяны`;
 return `${n} отсеяно`;
}
function toast(t){const e=document.getElementById('toast');e.textContent=t;e.style.display='block';setTimeout(()=>e.style.display='none',2400)}
function localTime(value){if(!value)return '—';const d=new Date(value);return Number.isNaN(d.getTime())?String(value):d.toLocaleString('ru-RU')}
async function api(url,opt={}){const r=await fetch(url,opt);let j={};try{j=await r.json()}catch(e){}if(!r.ok||j.ok===false)throw new Error(j.error||('HTTP '+r.status));return j}
async function post(url,obj={}){return api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(obj)})}
function account(id){return DATA?.accounts?.find(a=>a.id===Number(id))}
function currentId(selectId){return Number(document.getElementById(selectId)?.value||0)}

function showView(name){
 document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
 document.querySelectorAll('[data-nav]').forEach(b=>b.classList.remove('active'));
 document.getElementById('view-'+name)?.classList.add('active');
 document.querySelector(`[data-nav="${name}"]`)?.classList.add('active');
 localStorage.setItem('tg_view',name);
 if(name==='search')loadSearchConfig();
 if(name==='catalog'&&linkImportCountry)loadLinkImportStatus();
 if(name==='catalogfill')renderCatalogFill();
 if(name==='automation')renderAutomation();
 if(name==='settings')renderSettings();
 if(name==='quality')loadQuality();
 if(name==='recovery')renderRecovery();
}

function accountOptions(selected){
 return (DATA?.accounts||[]).map(a=>`<option value="${a.id}" ${Number(selected)===a.id?'selected':''}>${esc(a.name||a.telegram_name||('Account #'+a.id))}</option>`).join('');
}

async function load(){
 try{
  DATA=await api('/api/dashboard');
  if(document.getElementById('programVersion'))programVersion.textContent=DATA.program_version||'1.1';
  const authCount=(DATA.accounts||[]).filter(a=>a.account_state==='AUTH_REQUIRED').length;
  const stoppedCount=(DATA.accounts||[]).filter(a=>!a.running&&!['LOST','AUTH_REQUIRED'].includes(a.account_state)).length;
  const lostCount=(DATA.accounts||[]).filter(a=>a.account_state==='LOST').length;
  botline.textContent='только браузер · '+
   `${DATA.running_accounts||0} работает · ${stoppedCount} остановлено · ${authCount} проверить · ${lostCount} потеряно`+
   (DATA.cross_account_dedupe?' · повторы выключены':'');

  dCatalog.textContent=DATA.catalog.total||0;
  dAccounts.textContent=DATA.accounts.length;
  dRunning.textContent=DATA.running_accounts||0;
  dRecovery.textContent=DATA.legacy_recovery_count||0;

  cTotal.textContent=DATA.catalog.total||0;
  cFound.textContent=DATA.catalog.found||0;
  cLow.textContent=DATA.catalog.low_quality||0;
  cRecovery.textContent=DATA.legacy_recovery_count||0;

  const countryGrid=document.getElementById('catalogCountries');
  if(countryGrid){
   countryGrid.innerHTML=(DATA.countries_reference||[]).map(c=>`<div class="country ${linkImportCountry===c.code?'sel':''}" role="button" tabindex="0" data-country-code="${esc(c.code)}"><div class="country-main"><div><b>${esc(c.label)}</b><span class="muted">${c.groups} групп · ${c.channels||0} каналов-источников</span></div><button type="button" class="btn primary country-import-btn" data-country-code="${esc(c.code)}">📥 Импорт addlist</button></div></div>`).join('');
  }

  const sr=DATA.source_rescan||{};
  if(document.getElementById('sourceRescanStatus')){
   sourceRescanStatus.innerHTML=sr.total
    ? `📡 <b>Автосканирование каналов включено</b> · источников ${sr.total} · ожидают проверки ${sr.due||0} · обходов ${sr.scans||0} · найдено новых групп +${sr.groups_found||0}<br><span class="muted">Каждый источник проверяется раз в ${sr.interval_hours||24} ч., читаются только новые публикации. Последняя проверка: ${esc(localTime(sr.last_scanned_at))}. Работает внутри запущенного worker соответствующего аккаунта.</span>`
    : '📡 <b>Автосканирование каналов включено</b> · сохранённых каналов-источников пока нет.';
  }

  renderCatalogFillDashboard();
  renderDashboardAccounts();
  renderAccounts();
  fillSelectors();
  renderAutomation();
  renderSettings();
  renderRecovery();
  const td=DATA.tdata||{};
  if(document.getElementById('tdataPath') && !tdataPath.value && td.default_path){tdataPath.value=td.default_path}
  if(document.getElementById('tdataStatus')){
   tdataStatus.innerHTML=td.available
    ? `✅ Поддержка tdata установлена · современный bridge <span class="pill">opentele2</span><br><span class="muted">Сначала выбери папку и нажми «Найти аккаунты». В безопасном режиме список читается локально без подключения текущего Desktop auth key.</span>`
    : `⚠️ tdata не готова: ${td.python_ready&&!td.module_ready?'модуль opentele2 не установлен':'Python 3.11 / окружение не установлено'}.<br><span class="muted">Запусти новый INSTALL_TDATA_SUPPORT.cmd. Он сам попробует установить Python 3.11, если его нет.</span>`;
   tdataImportBtn.disabled=!td.available;
   tdataScanBtn.disabled=!td.available;
  }

  const saved=localStorage.getItem('tg_view')||'dashboard';
  showView(saved);
 }catch(e){console.error(e)}
}

function renderCatalogFillDashboard(){
 const f=DATA?.catalog_fill||{};
 const running=Boolean(f.running);

 catalogFillDashState.textContent=running?'🟢 работает':'⚪ остановлен';
 catalogFillDashStop.classList.toggle('hidden',!running);

 if(running){
  const target=Number(f.target_new||0);
  const progress=target>0?`${f.new_groups||0}/${target}`:`${f.new_groups||0} новых`;
  catalogFillDashText.textContent=
   `Идёт общий поиск · ${f.selected_count||0} аккаунт(а) · ${progress} · поисков ${f.searches||0}`;
 }else if(f.last_stop_reason){
  catalogFillDashText.textContent=`Остановлен · ${f.last_stop_reason}`;
 }else{
  catalogFillDashText.textContent='Выбранные аккаунты могут отдельно наполнять общий каталог.';
 }
}

function catalogFillAccountRow(a, selectedIds){
 const selected=selectedIds.includes(Number(a.id));
 const countries=(a.country_labels||[]).join(', ')||'страны не выбраны';
 const disabled=['LOST','AUTH_REQUIRED'].includes(a.account_state);
 return `<label class="row" style="cursor:${disabled?'not-allowed':'pointer'}">
  <div>
   <b>${esc(a.name||a.telegram_name||('Account #'+a.id))}</b>
   <div class="muted">${esc(a.phone)} · 🌍 ${esc(countries)} · ${a.running?'🟢 запущен':'⚪ остановлен'}</div>
  </div>
  <input type="checkbox" class="fill-account-check" value="${a.id}"
   ${selected?'checked':''} ${disabled?'disabled':''}
   onchange="catalogFillSelectionDirty=true">
 </label>`;
}

function compactCatalogFillEvent(value){
 const text=String(value||'');
 return text.split(' · сырых попаданий Telegram')[0];
}

function renderCatalogFill(){
 const f=DATA?.catalog_fill||{};
 const running=Boolean(f.running);

 catalogFillState.textContent=running?'● РАБОТАЕТ':'● ОСТАНОВЛЕН';
 fillNewGroups.textContent=f.new_groups||0;
 fillSearches.textContent=f.searches||0;
 fillCatalogTotal.textContent=DATA?.catalog?.total||0;

 catalogFillStartBtn.disabled=running;
 catalogFillStopBtn.disabled=!running;
 catalogFillTarget.disabled=running;

 if(!catalogFillSelectionDirty || running){
  const selected=(f.selected_account_ids||[]).map(Number);
  catalogFillAccounts.innerHTML=(DATA?.accounts||[])
   .map(a=>catalogFillAccountRow(a,selected))
   .join('')||'<div class="muted">Нет доступных аккаунтов.</div>';

  if(running){
   catalogFillTarget.value=Number(f.target_new||0);
  }else if(!catalogFillTarget.value){
   catalogFillTarget.value=Number(f.target_new||500);
  }
 }

 const rows=f.accounts||[];
 catalogFillStats.innerHTML=rows.map(x=>`
  <div class="row">
   <div>
    <b>${esc(x.name||('Account #'+x.account_id))}</b>
    <div class="muted">
     поисков ${x.searches||0} · новых ${x.new_groups||0}
     ${x.last_country?(' · '+esc(x.last_country)):''}
     ${x.last_query?('<br>последний: '+esc(x.last_query)):''}
     ${x.last_event?('<br>'+esc(compactCatalogFillEvent(x.last_event))):''}
    </div>
   </div>
   <span class="pill">${x.running?'🟢 worker':'⚪ worker'}</span>
  </div>
 `).join('')||'<div class="muted">Текущий запуск ещё не создан.</div>';

 if(running){
  const target=Number(f.target_new||0);
  catalogFillMessage.textContent=target>0
   ? `Ищем, пока общий запуск не добавит ${target} новых уникальных групп. Сейчас: ${f.new_groups||0}/${target}.`
   : `Поиск работает без конечной цели. Сейчас добавлено новых групп: ${f.new_groups||0}.`;
 }else{
  catalogFillMessage.textContent=f.last_stop_reason
   ? `Последний запуск: ${f.last_stop_reason}`
   : 'Поиск идёт по кругу: после последней включённой фразы страна снова начинается с первой.';
 }
}

async function startCatalogFill(){
 const ids=[...document.querySelectorAll('.fill-account-check:checked')]
  .map(x=>Number(x.value))
  .filter(Boolean);

 if(!ids.length){
  toast('Выбери хотя бы один аккаунт');
  return;
 }

 const target=Math.max(0,Number(catalogFillTarget.value||0));

 try{
  const j=await post('/api/catalog-fill/start',{
   account_ids:ids,
   target_new:target
  });
  catalogFillSelectionDirty=false;
  toast(j.message||'Общий поиск запущен');
  await load();
  renderCatalogFill();
 }catch(e){
  catalogFillMessage.textContent='❌ '+e.message;
  toast(e.message);
 }
}

async function stopCatalogFill(){
 try{
  const j=await post('/api/catalog-fill/stop');
  catalogFillSelectionDirty=false;
  toast(j.message||'Общий поиск остановлен');
  await load();
  renderCatalogFill();
 }catch(e){
  toast(e.message);
 }
}

function compactAccountCard(a){
 const s=a.stats||{};
 const rt=a.runtime||{};
 const countries=(a.country_labels||[]).join(', ')||'страны не выбраны';
 const lost=a.account_state==='LOST';
 const authRequired=a.account_state==='AUTH_REQUIRED';

 let primaryAction='';
 if(lost){
  primaryAction=`<button class="btn" onclick="reconcileAccount(${a.id})">🔄 Проверить сессию</button><button class="btn" onclick="openDashboardFolders(${a.id})">🔗 Ссылки</button><button class="btn danger" onclick="deleteLostAccount(${a.id})">🗑 Удалить</button>`;
 }else if(authRequired){
  primaryAction=`<button class="btn primary" onclick="reconcileAccount(${a.id})">🔄 Проверить сессию</button><button class="btn danger" onclick="markLost(${a.id})">🚨 Потерян</button>`;
 }else if(a.running){
  primaryAction=`<button class="btn danger" onclick="stopAccount(${a.id})">⏹ Стоп</button>`;
 }else{
  primaryAction=`<button class="btn primary" onclick="startAccount(${a.id})">▶ Старт</button>`;
 }

 return `<div class="account ${a.running?'running':''}">
  <div class="account-head">
   <div>
    <h3>${esc(a.name||a.telegram_name||('Account #'+a.id))}</h3>
    <div class="muted">${esc(a.phone)} ${a.username?('· @'+esc(a.username)):''}</div>
   </div>
   <span class="pill">${lost?'🚨 LOST':(authRequired?'⚠️ проверить сессию':(a.running?'🟢 работает':'⚪ остановлен'))}</span>
  </div>

  <div class="muted" style="margin-top:7px">🌍 ${esc(countries)}</div>

  <div class="statgrid">
   <div class="mini"><b>${s.found||0}</b><span>FOUND</span></div>
   <div class="mini"><b>${s.queued||0}</b><span>очередь</span></div>
   <div class="mini"><b>${s.added||0}</b><span>добавлено</span></div>
   <div class="mini" title="Обычных для наполнения: ${a.editable_folders||0}; общих addlist: ${a.shared_folders||0}"><b>${a.telegram_folders_checked_at?(a.telegram_folders||0):'—'}</b><span>папок TG</span></div>
   <div class="mini"><b>${a.links_pending||0}</b><span>связей</span></div>
   <div class="mini"><b>${a.lost_groups||0}</b><span>восстановить</span></div>
  </div>

  <div class="task">
   <b>${lost?'Аккаунт потерян':(authRequired?'Сессия требует проверки':esc(rt.current_task||'Нет активной задачи'))}</b><br>
   <span class="muted">${lost?'Группы аккаунта освобождены для восстановления другими аккаунтами.':(authRequired?esc(a.last_reconcile_note||'Сессия не подтверждена. Группы НЕ освобождены.'):esc(rt.decision||''))}</span>
  </div>

  <div class="buttons">
   ${primaryAction}
   ${(!lost&&!authRequired)?`<button class="btn" onclick="openAccountSearch(${a.id})">🔎 Поиск</button><button class="btn" onclick="openAccountAutomation(${a.id})">🧠 Автоматизация</button>`:''}
   <button class="btn" onclick="openAccountSettings(${a.id})">🛠 Настройки</button>
   <button class="btn" onclick="openDashboardFolders(${a.id})">📁 Папки</button>
   ${(!lost&&!a.running)?`<button class="btn" onclick="reconcileAccount(${a.id})">🔄 Сверить</button>`:''}
  </div>
 </div>`;
}

function renderDashboardAccounts(){
 const rows=DATA.accounts||[];
 dashboardAccounts.innerHTML=rows.map(compactAccountCard).join('')||'<div class="muted">Сохранённых аккаунтов пока нет. Добавь первый аккаунт в разделе «Аккаунты».</div>';
}

function renderAccounts(){
 accountGrid.innerHTML=(DATA.accounts||[]).map(a=>{
  const s=a.stats||{},countries=(a.country_labels||[]).join(', ')||'не выбраны';
  return `<div class="account ${a.running?'running':''}">
   <div class="account-head"><div><h3>${esc(a.name||a.telegram_name||('Account #'+a.id))}</h3><div class="muted">${esc(a.phone)} ${a.username?('· @'+esc(a.username)):''}</div></div><span class="pill">${a.account_state==='LOST'?'🚨 потерян':(a.account_state==='AUTH_REQUIRED'?'⚠️ проверить сессию':(a.running?'🟢 работает':'⚪ остановлен'))}</span></div>
   <div class="muted" style="margin-top:7px">🌍 ${esc(countries)}</div>
   <div class="statgrid"><div class="mini"><b>${s.total||0}</b><span>база</span></div><div class="mini"><b>${s.found||0}</b><span>FOUND</span></div><div class="mini"><b>${s.queued||0}</b><span>очередь</span></div><div class="mini"><b>${s.added||0}</b><span>добавлено</span></div><div class="mini" title="Обычных для наполнения: ${a.editable_folders||0}; общих addlist: ${a.shared_folders||0}"><b>${a.telegram_folders_checked_at?(a.telegram_folders||0):'—'}</b><span>папок TG</span></div><div class="mini"><b>${a.links_pending||0}</b><span>связей</span></div><div class="mini"><b>${a.lost_groups||0}</b><span>восстановить</span></div><div class="mini"><b>${a.cached_folder_links||0}</b><span>ссылок папок</span></div></div>
   <div class="buttons">${a.running?`<button class="btn danger" onclick="stopAccount(${a.id})">⏹ Стоп</button>`:(a.account_state==='LOST'?`<button class="btn primary" onclick="reconcileAccount(${a.id})">🔄 Проверить сессию</button><button class="btn" onclick="loadFolders(${a.id});showView('folders')">🔗 Ссылки</button><button class="btn danger" onclick="deleteLostAccount(${a.id})">🗑 Удалить</button>`:(a.account_state==='AUTH_REQUIRED'?`<button class="btn primary" onclick="reconcileAccount(${a.id})">🔄 Проверить сессию</button><button class="btn danger" onclick="markLost(${a.id})">🚨 Потерян</button>`:`<button class="btn primary" onclick="startAccount(${a.id})">▶ Старт</button><button class="btn" onclick="reconcileAccount(${a.id})">🔄 Сверить</button><button class="btn danger" onclick="markLost(${a.id})">🚨 Потерян</button>`))}${(!['LOST','AUTH_REQUIRED'].includes(a.account_state))?`<button class="btn" onclick="openAccountSearch(${a.id})">🔎 Поиск</button>`:''}<button class="btn" onclick="openAccountSettings(${a.id})">🛠 Настройки</button></div>
  </div>`;
 }).join('')||'<div class="muted">Добавь первый аккаунт.</div>';
}

function fillSelectors(){
 const ids=['searchAccount','linkImportAccount','autoAccount','folderAccountSelect','settingsAccount'];
 for(const id of ids){
  const el=document.getElementById(id); if(!el)continue;
  const old=Number(el.value||0);
  el.innerHTML=accountOptions(old);
 }
 if(!folderAccount&&DATA.accounts[0])folderAccount=DATA.accounts[0].id;
}

function bindCatalogCountryHandlers(){
 const container=document.getElementById('catalogCountries');
 if(!container||container.dataset.clickBound==='1')return;
 container.dataset.clickBound='1';
 const activate=e=>{
  const target=e.target.closest('[data-country-code]');
  if(!target||!container.contains(target))return;
  e.preventDefault();
  openCountryImport(String(target.dataset.countryCode||'').toUpperCase());
 };
 container.addEventListener('click',activate);
 container.addEventListener('keydown',e=>{
  if(e.key!=='Enter'&&e.key!==' ')return;
  activate(e);
 });
}

function openCountryImport(code){
 const country=(DATA?.countries_reference||[]).find(c=>c.code===code);
 const panel=document.getElementById('countryImportPanel');
 const title=document.getElementById('countryImportTitle');
 const container=document.getElementById('catalogCountries');
 if(!country||!panel||!title||!container){toast('Не удалось открыть импорт. Обнови страницу панели.');return}
 linkImportCountry=code;
 title.textContent=`📥 Импорт общих папок → ${country.label}`;
 panel.classList.remove('hidden');
 container.querySelectorAll('.country').forEach(x=>x.classList.remove('sel'));
 const selected=[...container.querySelectorAll('.country')].find(x=>x.dataset.countryCode===code);
 if(selected)selected.classList.add('sel');
 loadLinkImportStatus();
 window.requestAnimationFrame(()=>panel.scrollIntoView({behavior:'smooth',block:'start'}));
}

function closeCountryImport(){
 linkImportCountry='';
 document.getElementById('countryImportPanel')?.classList.add('hidden');
 document.getElementById('catalogCountries')?.querySelectorAll('.country').forEach(x=>x.classList.remove('sel'));
}

function linkImportStatusLabel(status){
 return ({
  PENDING:'подготовка',RUNNING:'идёт импорт папок',SCANNING:'фоновое сканирование каналов',WAITING:'пауза между пакетами',
  FLOODWAIT:'FloodWait Telegram',STOPPED:'остановлен',COMPLETED:'завершён',
  INTERRUPTED:'прерван закрытием программы',FAILED:'ошибка'
 })[status]||String(status||'нет данных');
}

async function loadLinkImportStatus(){
 const id=currentId('linkImportAccount');
 const statusBox=document.getElementById('linkImportStatus');
 const startBtn=document.getElementById('linkImportStartBtn');
 const stopBtn=document.getElementById('linkImportStopBtn');
 const resumeBtn=document.getElementById('linkImportResumeBtn');
 if(!id||!statusBox||!startBtn||!stopBtn||!resumeBtn)return;
 try{
  const j=await api('/api/link-import/status?account_id='+id);
  const x=j.import||{};
  startBtn.disabled=Boolean(x.active);
  stopBtn.disabled=!x.active;
  resumeBtn.disabled=Boolean(x.active)||!x.exists||Number(x.remaining_work||0)<=0;

  if(!x.exists){
   statusBox.innerHTML=`Для этого аккаунта импорт ещё не запускался.<br><span class="muted">Выбрано направление: ${esc((DATA?.countries_reference||[]).find(c=>c.code===linkImportCountry)?.label||'нажми страну выше')}.</span>`;
   return;
  }

  const wait=x.resume_at?`<br>Продолжение после: ${esc(new Date(x.resume_at).toLocaleString())}`:'';
  const err=x.last_error?`<br><span class="${x.status==='FLOODWAIT'?'warn':'bad'}">${esc(x.last_error)}</span>`:'';
  statusBox.innerHTML=`
   <b>${esc(linkImportStatusLabel(x.status))} · ${esc(x.country_label||x.country_code||'')}</b><br>
   Папок обработано: ${x.processed_items||0}/${x.total_items||0} · осталось ${x.remaining_items||0} · дублей ссылок ${x.duplicate_inputs||0}<br>
   Групп новых: +${x.groups_new||0} · уже были: ${x.groups_existing||0} · впервые для страны: +${x.groups_country_added||0}<br>
   Каналов-источников новых: +${x.channels_new||0} · уже были: ${x.channels_existing||0} · пропущено объектов: ${x.invalid_items||0} · ошибок папок: ${x.error_items||0}
   <br>Фоновый обход: каналов просканировано ${x.source_channels_scanned||0} · сообщений ${x.source_messages_scanned||0} · ссылок найдено ${x.source_links_found||0}
   <br>Из связей: групп новых +${x.linked_groups_new||0} · уже были ${x.linked_groups_existing||0} · каналов новых +${x.linked_channels_new||0} · уже были ${x.linked_channels_existing||0}
   <br>В очереди фона: каналов ${x.pending_sources||0} · ссылок ${x.pending_links||0}
   ${x.last_username?`<br>Последняя папка: <span class="muted">t.me/addlist/${esc(x.last_username)}</span>`:''}${wait}${err}`;
 }catch(e){
  statusBox.innerHTML='<span class="bad">❌ '+esc(e.message)+'</span>';
 }
}

async function startCountryLinkImport(){
 const id=currentId('linkImportAccount');
 const textBox=document.getElementById('linkImportText');
 const startBtn=document.getElementById('linkImportStartBtn');
 const statusBox=document.getElementById('linkImportStatus');
 const links=textBox?.value.trim()||'';
 if(!id){toast('Выбери аккаунт');return}
 if(!linkImportCountry){toast('Сначала нажми страну в каталоге');return}
 if(!links){toast('Вставь хотя бы одну ссылку t.me/addlist/...');return}
 if(startBtn)startBtn.disabled=true;
 try{
  const j=await post(`/api/accounts/${id}/link-import/start`,{
   country_code:linkImportCountry,
   links
  });
  toast(j.message||'Импорт запущен');
  await loadLinkImportStatus();
 }catch(e){
  toast(e.message);
  if(statusBox)statusBox.innerHTML='<span class="bad">❌ '+esc(e.message)+'</span>';
 }finally{
  if(startBtn)startBtn.disabled=false;
 }
}

async function resumeCountryLinkImport(){
 const id=currentId('linkImportAccount');
 if(!id)return;
 try{
  const j=await post(`/api/accounts/${id}/link-import/resume`);
  toast(j.message||'Импорт продолжен');
  await loadLinkImportStatus();
 }catch(e){toast(e.message)}
}

async function stopCountryLinkImport(){
 const id=currentId('linkImportAccount');
 if(!id)return;
 try{
  const j=await post(`/api/accounts/${id}/link-import/stop`);
  toast(j.message||'Остановка запрошена');
  await loadLinkImportStatus();
 }catch(e){toast(e.message)}
}

const SETTINGS_FIELD_IDS=[
 'setSearchLimit','setSearchPause','setMaxRun','setDelay','setSyn',
 'setLinkBatch','setLinkPause','setLinkBatches'
];

function markSettingsDirty(){
 settingsDirty=true;
 settingsDraftAccountId=currentId('settingsAccount');
 const hint=document.getElementById('settingsDraftHint');
 if(hint)hint.textContent='● есть несохранённые изменения';
}

function bindSettingsDraftHandlers(){
 for(const id of SETTINGS_FIELD_IDS){
  const el=document.getElementById(id);
  if(!el||el.dataset.draftBound==='1')continue;
  el.dataset.draftBound='1';
  el.addEventListener('input',markSettingsDirty);
  el.addEventListener('change',markSettingsDirty);
 }
}

function settingsAccountChanged(){
 settingsDirty=false;
 settingsDraftAccountId=currentId('settingsAccount');
 renderSettings(true);
}

function openAccountSearch(id){
 searchAccount.value=String(id);
 showView('search');
}

function openAccountAutomation(id){
 autoAccount.value=String(id);
 showView('automation');
 renderAutomation();
}

function openAccountSettings(id){
 settingsDirty=false;
 settingsDraftAccountId=Number(id);
 settingsAccount.value=String(id);
 showView('settings');
 renderSettings(true);
}

function openDashboardFolders(id){
 folderAccount=Number(id);
 folderAccountSelect.value=String(id);
 showView('folders');
 loadFolders(Number(id));
}

async function startAccount(id){try{const j=await post('/api/accounts/'+id+'/activate');toast(j.message);await load()}catch(e){toast(e.message)}}
async function stopAccount(id){try{const j=await post('/api/accounts/'+id+'/stop');toast(j.message);await load()}catch(e){toast(e.message)}}
async function markLost(id){if(!confirm('Отметить аккаунт как потерянный? Его группы будут освобождены для других аккаунтов.'))return;try{const j=await post('/api/accounts/'+id+'/mark-lost');toast(j.message);await load()}catch(e){toast(e.message)}}
async function deleteLostAccount(id){if(!confirm('Удалить потерянный аккаунт из панели? Session-файл будет удалён, общий каталог останется.'))return;if(!confirm('Подтверждаешь окончательное удаление session-файла?'))return;try{const j=await post('/api/accounts/'+id+'/delete-lost');toast(j.message);await load()}catch(e){toast(e.message)}}
async function reconcileAccount(id){try{const j=await post('/api/accounts/'+id+'/reconcile');toast(j.message);await load()}catch(e){toast(e.message)}}

async function startLogin(){try{const j=await post('/api/accounts/start-login',{name:accName.value,phone:accPhone.value});loginToken=j.login_token;loginSecond.classList.remove('hidden');loginMsg.textContent=j.message}catch(e){loginMsg.textContent=e.message}}
async function confirmLogin(){try{const j=await post('/api/accounts/confirm-login',{login_token:loginToken,code:accCode.value,password:accPassword.value});if(j.need_password){loginMsg.textContent='Нужен пароль 2FA';return}loginMsg.textContent='Аккаунт сохранён';loginSecond.classList.add('hidden');loginToken='';accCode.value='';accPassword.value='';toast('Аккаунт добавлен');await load()}catch(e){loginMsg.textContent=e.message}}

function useDefaultTdataPath(){
 const p=DATA?.tdata?.default_path||'';
 if(!p){toast('APPDATA путь не найден автоматически');return}
 tdataPath.value=p;
 tdataAccounts=[];
 tdataAccountBox.classList.add('hidden');
}

async function selectTdataFolder(){
 const btn=tdataBrowseBtn;
 btn.disabled=true;
 const old=btn.textContent;
 btn.textContent='⏳ Выбор…';
 tdataStatus.textContent='Открываю обычное Windows-окно выбора папки…';
 try{
  const j=await api('/api/tdata/select-folder');
  if(!j.path){tdataStatus.textContent='Выбор папки отменён.';return}
  tdataPath.value=j.path;
  tdataAccounts=[];
  tdataAccountBox.classList.add('hidden');
  tdataStatus.textContent='✅ Папка выбрана. Теперь нажми «Найти аккаунты».';
 }catch(e){
  tdataStatus.textContent='❌ '+e.message;
  toast(e.message);
 }finally{
  btn.disabled=false;
  btn.textContent=old;
 }
}

function tdataAccountLabel(a){
 const main=a.main?'⭐ ':'';
 const phone=a.phone?('+'+String(a.phone).replace(/^\+/,'')):'номер не определён';
 const user=a.username?(' · @'+a.username):'';
 return `${main}${phone}${user} · ID ${a.user_id||'?'}`;
}

function tdataAccountChanged(){
 const idx=Number(tdataAccountSelect.value||0);
 const a=tdataAccounts.find(x=>Number(x.index)===idx);
 if(!a){tdataAccountInfo.textContent='';return}
 tdataAccountInfo.innerHTML=`<b>${esc(tdataAccountLabel(a))}</b><br><span class="muted">${a.main?'Основной аккаунт Telegram Desktop':'Дополнительный аккаунт'}${a.lookup_error?'<br>⚠️ Номер не удалось прочитать: '+esc(a.lookup_error):''}</span>`;
 if(!tdataName.value.trim()){
  tdataName.value=a.username?('@'+a.username):(a.phone?('+'+String(a.phone).replace(/^\+/,'')):('Telegram '+(a.user_id||'')));
 }
}

async function scanTdataAccounts(){
 if(!DATA?.tdata?.available){toast('Сначала запусти INSTALL_TDATA_SUPPORT.cmd');return}
 const path=tdataPath.value.trim();
 if(!path){toast('Сначала выбери папку tdata');return}

 const btn=tdataScanBtn;
 btn.disabled=true;
 const old=btn.textContent;
 btn.textContent='⏳ Читаю…';
 tdataStatus.textContent='Читаю tdata и определяю аккаунты. Исходные файлы не изменяются…';

 try{
  const j=await post('/api/tdata/inspect',{
   tdata_path:path,
   local_passcode:tdataLocalPasscode.value
  });
  if(j.path)tdataPath.value=j.path;
  tdataAccounts=j.accounts||[];
  if(!tdataAccounts.length){
   tdataAccountBox.classList.add('hidden');
   throw new Error('В этой tdata не найдено аккаунтов');
  }
  tdataAccountSelect.innerHTML=tdataAccounts.map(a=>`<option value="${a.index}">${esc(tdataAccountLabel(a))}</option>`).join('');
  tdataAccountBox.classList.remove('hidden');
  tdataAccountChanged();
  tdataStatus.textContent=`✅ Найдено аккаунтов: ${tdataAccounts.length}. Выбери нужный номер и нажми «Импортировать выбранный».`;
 }catch(e){
  tdataAccounts=[];
  tdataAccountBox.classList.add('hidden');
  tdataStatus.textContent='❌ '+e.message;
  toast(e.message);
 }finally{
  btn.disabled=!(DATA?.tdata?.available);
  btn.textContent=old;
 }
}

async function importTdataAccount(){
 if(!DATA?.tdata?.available){toast('Сначала запусти INSTALL_TDATA_SUPPORT.cmd');return}
 const path=tdataPath.value.trim();
 if(!path){toast('Сначала выбери папку tdata');return}
 if(!tdataAccounts.length){toast('Сначала нажми «Найти аккаунты»');return}

 const selectedIndex=Number(tdataAccountSelect.value||0);
 const btn=tdataImportBtn;
 btn.disabled=true;
 const old=btn.textContent;
 btn.textContent='⏳ Импорт…';
 tdataStatus.textContent='Создаю отдельную session для выбранного аккаунта Manager…';

 try{
  const j=await post('/api/accounts/import-tdata',{
   name:tdataName.value,
   tdata_path:path,
   local_passcode:tdataLocalPasscode.value,
   password:tdata2fa.value,
   account_index:selectedIndex
  });
  tdataStatus.textContent=j.message||'Импорт завершён';
  tdata2fa.value='';
  toast('Выбранный аккаунт импортирован');
  await load();
 }catch(e){
  tdataStatus.textContent='❌ '+e.message;
  toast(e.message);
 }finally{
  btn.disabled=!(DATA?.tdata?.available);
  btn.textContent=old;
 }
}

async function loadSearchConfig(forceCountry=''){
 const id=currentId('searchAccount'); if(!id){searchCountries.innerHTML='<div class="muted">Нет аккаунтов.</div>';return}
 if(forceCountry)searchCountry=forceCountry;
 try{
  const url='/api/accounts/'+id+'/search-config'+(searchCountry?('?country='+encodeURIComponent(searchCountry)):'');
  const j=await api(url);
  searchCountry=j.country_code;
  searchCountries.innerHTML=j.countries.map(c=>`<button class="country ${c.selected?'sel':''}" onclick="toggleSearchCountry('${c.code}')"><b>${esc(c.label)}</b><span class="muted">${c.selected?'✅ включена':'▫️ выключена'} · фраз ${c.queries_enabled}/${c.queries_total}<br>поисков ${c.search_count} · новых глобально ${c.new_groups}</span></button>`).join('');
  searchCountryEditor.innerHTML=j.countries.map(c=>`<option value="${c.code}" ${c.code===searchCountry?'selected':''}>${esc(c.label)}</option>`).join('');
  const n=j.next_search;nextSearchBox.innerHTML=n?`<b>${esc(n.country_label)}</b><br>${esc(n.query)}<br><span class="muted">Словарь этой страны общий для всех аккаунтов.</span>`:'Нет включённых стран/фраз.';
  const last=j.last_search;
  lastSearchBox.innerHTML=last?`<b>${esc(last.query||'')}</b><br><b>${last.unique_candidates||0} уникальных в выдаче · ${last.known_candidates||0} уже известны · ${filteredCandidatesText(last.filtered_candidates||0)} · новых +${last.global_new||0}</b><br>Впервые для страны: +${last.country_new||0} · найдено в каталоге по запросу: ${last.catalog_matches||0}<br><span class="muted">Сырых попаданий Telegram: ${last.telegram_hits||0} · повторных появлений: ${last.duplicate_candidates||0} · каналов-источников: ${last.discovery_sources||0}<br>Сообщений найдено: ${last.message_hits||0} · сообщений в источниках проверено: ${last.source_messages_scanned||0}<br>Ссылок извлечено: ${last.linked_usernames||0} · проверено: ${last.link_usernames_checked||0} · групп по ссылкам: ${last.resolved_link_groups||0} · ссылок не на группы: ${last.rejected_link_entities||0}<br>Дополнительная диагностика: не группы ${last.rejected_not_group||0}, без public username ${last.rejected_not_public||0}, нерелевантные ${last.rejected_irrelevant||0}, низкое качество ${last.rejected_quality||0}, уже активные ${last.skipped_active||0}</span>`:'Ещё не запускался.';
  queryList.innerHTML=j.queries.map(q=>{const sourceValue=String(q.source||'');const src=q.source==='default'?'встроенная':(sourceValue.startsWith('file:')?('из файла '+sourceValue.slice(5)):'добавлена вручную');const removable=q.source!=='default';return `<div class="query ${q.enabled?'':'off'}"><button class="btn" onclick="toggleQuery(${q.id})">${q.enabled?'✅':'⏸'}</button><div class="query-text">${esc(q.query)}<div class="query-source">${esc(src)}</div></div><div class="buttons">${removable?`<button class="btn danger" onclick="deleteQuery(${q.id})">🗑</button>`:''}</div></div>`}).join('')||'<div class="muted">Нет поисковых фраз.</div>';
 }catch(e){toast(e.message)}
}

async function toggleSearchCountry(code){const id=currentId('searchAccount');try{await post('/api/countries/toggle',{account_id:id,code});searchCountry=code;await load();await loadSearchConfig(code)}catch(e){toast(e.message)}}
async function addSearchQuery(){const id=currentId('searchAccount');const q=newQuery.value.trim();if(!q)return;try{const j=await post('/api/accounts/'+id+'/search-query/add',{country_code:searchCountryEditor.value,query:q});newQuery.value='';toast(j.message||'Добавлено');await loadSearchConfig(searchCountryEditor.value)}catch(e){toast(e.message)}}

queryFileInput.addEventListener('change',()=>{
 const file=queryFileInput.files?.[0];
 queryFileInfo.textContent=file
  ? `Выбран файл: ${file.name} · ${(file.size/1024).toFixed(1)} КБ`
  : 'Файл не выбран.';
});

async function uploadQueryFile(){
 const id=currentId('searchAccount');
 const file=queryFileInput.files?.[0];
 const country=searchCountryEditor.value;

 if(!id){toast('Выбери аккаунт');return}
 if(!country){toast('Выбери страну');return}
 if(!file){toast('Сначала выбери .txt файл');return}

 const button=queryFileUploadBtn;
 const oldText=button.textContent;
 button.disabled=true;
 button.textContent='⏳ Обрабатываю…';
 queryFileInfo.textContent=`Читаю ${file.name}…`;

 try{
  const form=new FormData();
  form.append('country_code',country);
  form.append('file',file,file.name);

  const response=await fetch(
   `/api/accounts/${id}/search-query/import-file`,
   {method:'POST',body:form}
  );

  let result={};
  try{result=await response.json()}catch(e){}

  if(!response.ok||result.ok===false){
   throw new Error(result.error||('HTTP '+response.status));
  }

  queryFileInfo.textContent=
   `✅ ${result.message} Всего фраз у страны: ${result.total_after}.`;

  toast(`Добавлено из файла: ${result.added}`);
  queryFileInput.value='';
  await loadSearchConfig(country);

 }catch(e){
  queryFileInfo.textContent='❌ '+e.message;
  toast(e.message);
 }finally{
  button.disabled=false;
  button.textContent=oldText;
 }
}

async function toggleQuery(idq){const id=currentId('searchAccount');try{await post('/api/accounts/'+id+'/search-query/toggle',{query_id:idq});await loadSearchConfig(searchCountryEditor.value)}catch(e){toast(e.message)}}
async function deleteQuery(idq){const id=currentId('searchAccount');if(!confirm('Удалить эту дополнительную фразу?'))return;try{await post('/api/accounts/'+id+'/search-query/delete',{query_id:idq});await loadSearchConfig(searchCountryEditor.value)}catch(e){toast(e.message)}}
async function resetCountryQueries(){const id=currentId('searchAccount');if(!confirm('Вернуть встроенный набор фраз этой страны? Пользовательские фразы этой страны будут удалены.'))return;try{const j=await post('/api/accounts/'+id+'/search-query/reset',{country_code:searchCountryEditor.value});toast(j.message);await loadSearchConfig(searchCountryEditor.value)}catch(e){toast(e.message)}}

function renderAutomation(){
 const id=currentId('autoAccount');const a=account(id)||DATA?.accounts?.[0];if(!a)return;
 const st=a.settings||{},tog=[['SMART_MODE','Умный режим'],['SMART_AUTOSTART','Автозапуск'],['SMART_AUTO_QUEUE','Очередь'],['SMART_AUTO_LINKS','Связи'],['SMART_AUTO_CATALOG','Каталог → очередь'],['SMART_AUTO_SEARCH','Автопоиск'],['SMART_AUTO_INDEX','Индексация'],['SMART_LEARNING','Обучение']];
 smartRows.innerHTML=tog.map(x=>`<div class="row"><span>${x[1]}</span><button class="btn" onclick="smartToggle('${x[0]}')">${Number(st[x[0]]||0)?'✅ ВКЛ':'❌ ВЫКЛ'}</button></div>`).join('');
 ops.innerHTML=(a.operations||[]).map(o=>`<div class="row"><div><b>${esc(o.label)}</b><div class="muted">${esc(o.risk_title)} · риск ${o.risk}/100<br>${esc(o.wait)}</div></div><span class="pill">${esc(o.load)}</span></div>`).join('');
 queueSummary.innerHTML=`<b>${a.running?'Аккаунт работает':'Аккаунт остановлен'}</b><br>В очереди: ${a.stats?.queued||0} · FOUND: ${a.stats?.found||0}<br>${esc(a.runtime?.decision||'')}`;
}
async function smartToggle(name){const id=currentId('autoAccount');try{await post('/api/smart/toggle',{account_id:id,name});await load()}catch(e){toast(e.message)}}
async function queueResume(){const id=currentId('autoAccount');try{const j=await post('/api/queue/start',{account_id:id});toast(j.message);await load()}catch(e){toast(e.message)}}
async function queuePause(){const id=currentId('autoAccount');try{const j=await post('/api/queue/pause',{account_id:id});toast(j.message);await load()}catch(e){toast(e.message)}}

function renderSettings(force=false){
 bindSettingsDraftHandlers();

 const id=currentId('settingsAccount');
 const a=account(id)||DATA?.accounts?.[0];
 if(!a)return;

 // Автообновление Dashboard каждые несколько секунд раньше постоянно
 // перезаписывал поля значениями из manager.db. Поэтому выбранные
 // «Выкл / База / Широко» визуально возвращались на «Максимум» ещё до Save.
 if(settingsDirty && settingsDraftAccountId===id && !force){
  return;
 }

 const s=a.settings||{};
 setSearchLimit.value=s.SEARCH_LIMIT??30;
 setSearchPause.value=s.SEARCH_CYCLE_PAUSE_SECONDS??900;
 setMaxRun.value=s.MAX_PER_RUN??3;
 setDelay.value=s.DELAY_SECONDS??180;
 setSyn.value=String(s.SYNONYM_LEVEL??3);
 setLinkBatch.value=s.LINK_BATCH_SIZE??3;
 setLinkPause.value=s.LINK_BATCH_PAUSE_SECONDS??600;
 setLinkBatches.value=s.LINK_MAX_BATCHES??6;

 settingsDraftAccountId=id;
 if(force)settingsDirty=false;
 const hint=document.getElementById('settingsDraftHint');
 if(hint)hint.textContent=settingsDirty?'● есть несохранённые изменения':'';
}

async function saveSettings(){
 const id=currentId('settingsAccount');
 if(!id)return;

 try{
  await post('/api/settings/update',{
   account_id:id,
   settings:{
    SEARCH_LIMIT:Number(setSearchLimit.value),
    SEARCH_CYCLE_PAUSE_SECONDS:Number(setSearchPause.value),
    MAX_PER_RUN:Number(setMaxRun.value),
    DELAY_SECONDS:Number(setDelay.value),
    SYNONYM_LEVEL:Number(setSyn.value),
    LINK_BATCH_SIZE:Number(setLinkBatch.value),
    LINK_BATCH_PAUSE_SECONDS:Number(setLinkPause.value),
    LINK_MAX_BATCHES:Number(setLinkBatches.value)
   }
  });

  settingsDirty=false;
  settingsDraftAccountId=id;
  const hint=document.getElementById('settingsDraftHint');
  if(hint)hint.textContent='';
  toast('Настройки сохранены');

  await load();
  renderSettings(true);

 }catch(e){
  // При ошибке пользовательский ввод остаётся на экране,
  // чтобы его не приходилось набирать заново.
  settingsDirty=true;
  settingsDraftAccountId=id;
  toast(e.message);
 }
}

async function loadQuality(){
 try{
  const j=await api('/api/quality');
  const enabled=Boolean(j.enabled);
  qualityStateTitle.textContent=enabled?'✅ Фильтр качества включён':'⏸ Фильтр качества выключен';
  qualityStateText.textContent=enabled
   ?'Новые группы проверяются по участникам, активности и наличию сообщений.'
   :'Все проверки качества полностью пропускаются. Значения ниже сохранены для следующего включения.';
  qualityToggleBtn.textContent=enabled?'Выключить фильтр':'Включить фильтр';
  qualityToggleBtn.className=enabled?'btn danger':'btn good';
  qualityToggleBtn.dataset.enabled=enabled?'1':'0';
  qMinMembers.textContent=j.min_members;
  qMaxDays.textContent=j.max_inactive_days+' д';
  qLowCount.textContent=j.low_quality||0;
  qualityMinMembers.value=j.min_members;
  qualityMaxDays.value=j.max_inactive_days;
  qualityResult.textContent=enabled
   ?`Текущий режим: ${j.preset_label||'свои значения'}.`
   :'Фильтр выключен. Настройки сохраняются, но сейчас не применяются.';
 }catch(e){qualityResult.textContent='❌ '+e.message}
}

async function toggleQuality(){
 try{
  const currentlyEnabled=qualityToggleBtn.dataset.enabled==='1';
  qualityToggleBtn.disabled=true;
  const j=await post('/api/quality/toggle',{enabled:!currentlyEnabled});
  toast(j.message);
  await load();
  await loadQuality();
 }catch(e){toast(e.message)}finally{qualityToggleBtn.disabled=false}
}

async function saveQuality(){
 try{
  const j=await post('/api/quality/update',{
   min_members:Number(qualityMinMembers.value),
   max_inactive_days:Number(qualityMaxDays.value)
  });
  qualityResult.textContent=j.message;
  toast('Фильтр качества обновлён');
  await load();
  await loadQuality();
 }catch(e){toast(e.message)}
}

async function qualityPreset(name){
 try{
  const j=await post('/api/quality/preset',{preset:name});
  qualityResult.textContent=j.message;
  toast(j.preset_label||'Режим применён');
  await load();
  await loadQuality();
 }catch(e){toast(e.message)}
}

async function loadFolders(id){
 id=Number(id||currentId('folderAccountSelect'));if(!id)return;folderAccount=id;folderAccountSelect.value=String(id);exportAllBtn.disabled=false;exportLinks.classList.add('hidden');exportedText='';folderList.textContent='Загрузка…';
 try{
  const j=await api('/api/accounts/'+id+'/folders');
  const prefix=j.account_lost?'<div class="notice" style="margin-bottom:10px">🚨 Аккаунт недоступен. Показаны локально сохранённые ссылки.</div>':'';
  const c=j.folder_counts||{};
  const summary=j.account_lost?'':`<div class="notice" style="margin-bottom:10px">Папок Telegram: ${c.total||0} · для наполнения: ${c.editable||0} · общих addlist: ${c.shared||0}</div>`;
  folderList.innerHTML=prefix+summary+(j.folders||[]).map(f=>`<div class="folder"><div><b>${esc(f.title)}</b><div class="muted">${f.used}/${f.limit} · ${f.percent}% ${f.full?'· ✅ заполнена':''}${f.shared?' · общая addlist, только чтение':' · можно наполнять'}</div></div><span class="pill">${f.shared?'👁 видна':(f.url?'🔗 ссылка есть':'без ссылки')}</span>${f.shared?'':(f.url?`<button class="btn" onclick="copyText('${escJs(f.url)}')">Копировать</button>`:`<button class="btn" onclick="exportOne(${id},${f.id})">Создать ссылку</button>`)}</div>`).join('')||'<div class="muted">Папок нет.</div>';
 }catch(e){folderList.innerHTML='<span class="bad">'+esc(e.message)+'</span>'}
}
async function exportOne(a,f){try{const j=await post(`/api/accounts/${a}/folders/${f}/export`);await navigator.clipboard.writeText(j.url);toast('Ссылка скопирована');loadFolders(a)}catch(e){toast(e.message)}}
async function exportFull(){if(!folderAccount)return;exportAllBtn.disabled=true;try{const j=await post('/api/accounts/'+folderAccount+'/folders/export-full');const good=(j.items||[]).filter(x=>x.ok&&x.url);exportedText=good.map(x=>`${x.title} (${x.used}/${x.limit})\n${x.url}`).join('\n\n');exportLinks.textContent=exportedText||'Заполненных папок нет.';exportLinks.classList.remove('hidden')}catch(e){toast(e.message)}finally{exportAllBtn.disabled=false}}
async function copyLinks(){if(!exportedText){toast('Сначала выгрузи ссылки');return}await navigator.clipboard.writeText(exportedText);toast('Скопировано')}
async function copyText(t){await navigator.clipboard.writeText(t);toast('Скопировано')}

function renderRecovery(){
 const lost=(DATA?.accounts||[]).filter(a=>a.account_state==='LOST');
 rLegacy.textContent=DATA?.legacy_recovery_count||0;
 rLostAccounts.textContent=lost.length;
 rLostGroups.textContent=lost.reduce((s,a)=>s+(a.lost_groups||0),0);
 recoveryAccounts.innerHTML=lost.map(a=>`<div class="account"><div class="account-head"><div><h3>${esc(a.name||'Account #'+a.id)}</h3><div class="muted">${esc(a.phone)}</div></div><span class="pill">🚨 LOST</span></div><div class="statgrid"><div class="mini"><b>${a.lost_groups||0}</b><span>групп</span></div><div class="mini"><b>${a.cached_folder_links||0}</b><span>ссылок папок</span></div></div><div class="buttons"><button class="btn" onclick="loadFolders(${a.id});showView('folders')">🔗 Ссылки папок</button><button class="btn danger" onclick="deleteLostAccount(${a.id})">🗑 Удалить аккаунт</button></div></div>`).join('')||'<div class="muted">Потерянных аккаунтов нет.</div>';
}

bindCatalogCountryHandlers();
load();setInterval(load,3500);
</script>
</body>
</html>
"""


def create_web_panel_app() -> web.Application:
    app = web.Application(middlewares=[web_auth_middleware])

    app.router.add_get("/", web_index_page)
    app.router.add_get("/login", web_login_page)
    app.router.add_post("/api/login", web_api_login)

    app.router.add_get("/api/dashboard", web_dashboard_api)

    app.router.add_post("/api/countries/toggle", web_api_toggle_country)
    app.router.add_post("/api/smart/toggle", web_api_toggle_setting)
    app.router.add_post("/api/settings/update", web_api_settings_update)
    app.router.add_post("/api/queue/start", web_api_queue_start)
    app.router.add_post("/api/queue/pause", web_api_queue_pause)

    app.router.add_post("/api/accounts/start-login", web_api_accounts_start_login)
    app.router.add_post("/api/accounts/confirm-login", web_api_accounts_confirm_login)
    app.router.add_post("/api/accounts/{account_id:\\d+}/activate", web_api_activate_account)
    app.router.add_post("/api/accounts/{account_id:\\d+}/stop", web_api_stop_account)
    app.router.add_post("/api/accounts/{account_id:\\d+}/mark-lost", web_api_mark_account_lost)
    app.router.add_post("/api/accounts/{account_id:\\d+}/delete-lost", web_api_delete_lost_account)
    app.router.add_post("/api/accounts/{account_id:\\d+}/reconcile", web_api_reconcile_account)
    app.router.add_post("/api/accounts/disconnect-worker", web_api_disconnect_worker)

    app.router.add_get("/api/accounts/{account_id:\\d+}/folders", web_api_account_folders)
    app.router.add_post("/api/accounts/{account_id:\\d+}/folders/{folder_id:\\d+}/export", web_api_export_folder)
    app.router.add_post("/api/accounts/{account_id:\\d+}/folders/export-full", web_api_export_full_folders)

    app.router.add_get("/api/accounts/{account_id:\\d+}/search-config", web_api_search_config)
    app.router.add_post("/api/accounts/{account_id:\\d+}/search-query/add", web_api_search_query_add)
    app.router.add_post("/api/accounts/{account_id:\\d+}/search-query/toggle", web_api_search_query_toggle)
    app.router.add_post("/api/accounts/{account_id:\\d+}/search-query/delete", web_api_search_query_delete)
    app.router.add_post("/api/accounts/{account_id:\\d+}/search-query/reset", web_api_search_query_reset)

    app.router.add_get(
        "/api/link-import/status",
        web_api_manual_link_import_status,
    )
    app.router.add_post(
        "/api/accounts/{account_id:\\d+}/link-import/start",
        web_api_manual_link_import_start,
    )
    app.router.add_post(
        "/api/accounts/{account_id:\\d+}/link-import/resume",
        web_api_manual_link_import_resume,
    )
    app.router.add_post(
        "/api/accounts/{account_id:\\d+}/link-import/stop",
        web_api_manual_link_import_stop,
    )

    app.router.add_get(
        "/api/tdata/select-folder",
        web_api_tdata_select_folder,
    )
    app.router.add_post(
        "/api/tdata/inspect",
        web_api_tdata_inspect,
    )
    app.router.add_post(
        "/api/accounts/import-tdata",
        web_api_accounts_import_tdata,
    )

    app.router.add_get("/api/quality", web_api_quality)
    app.router.add_post("/api/quality/toggle", web_api_quality_toggle)
    app.router.add_post("/api/quality/update", web_api_quality_update)
    app.router.add_post("/api/quality/preset", web_api_quality_preset)

    app.router.add_post(
        "/api/accounts/{account_id:\\d+}/search-query/import-file",
        web_api_search_query_import_file,
    )

    app.router.add_post(
        "/api/catalog-fill/start",
        web_api_catalog_fill_start,
    )
    app.router.add_post(
        "/api/catalog-fill/stop",
        web_api_catalog_fill_stop,
    )

    return app



# ============================================================
# V57: ИЗОЛИРОВАННЫЙ ИМПОРТ TELEGRAM DESKTOP TDATA
# ============================================================

TDATA_HELPER_FILE = BASE_DIR / "tdata_import_helper.py"
TDATA_VENV_DIR = BASE_DIR / ".tdata_venv"
TDATA_IMPORT_TIMEOUT_SECONDS = 240
_tdata_import_lock = asyncio.Lock()


def tdata_helper_python() -> Path:
    windows = TDATA_VENV_DIR / "Scripts" / "python.exe"
    if windows.exists():
        return windows
    unix = TDATA_VENV_DIR / "bin" / "python"
    return unix


def tdata_default_path() -> str:
    appdata = os.getenv("APPDATA", "").strip()
    if not appdata:
        return ""
    return str(Path(appdata) / "Telegram Desktop" / "tdata")


def _tdata_bridge_module_exists() -> bool:
    candidates = [
        TDATA_VENV_DIR / "Lib" / "site-packages" / "opentele2",
        TDATA_VENV_DIR / "lib" / "site-packages" / "opentele2",
    ]
    lib_dir = TDATA_VENV_DIR / "lib"
    if lib_dir.exists():
        for py_dir in lib_dir.glob("python*"):
            candidates.append(py_dir / "site-packages" / "opentele2")
    return any(path.exists() and path.is_dir() for path in candidates)


def tdata_support_status() -> dict[str, object]:
    helper_python = tdata_helper_python()
    python_ready = bool(helper_python.exists())
    module_ready = _tdata_bridge_module_exists()
    return {
        "available": bool(
            TDATA_HELPER_FILE.exists()
            and python_ready
            and module_ready
        ),
        "python_ready": python_ready,
        "module_ready": module_ready,
        "default_path": tdata_default_path(),
        "helper_file": TDATA_HELPER_FILE.name,
        "venv": TDATA_VENV_DIR.name,
        "mode": "CreateNewSession",
    }


def normalize_tdata_path(raw_path: str) -> Path:
    raw = os.path.expandvars(
        os.path.expanduser(str(raw_path or "").strip().strip('"'))
    )
    if not raw:
        raw = tdata_default_path()
    if not raw:
        raise RuntimeError("Не указан путь к Telegram Desktop tdata")

    path = Path(raw)
    if path.name.casefold() != "tdata" and (path / "tdata").is_dir():
        path = path / "tdata"

    try:
        path = path.resolve()
    except OSError:
        pass

    if not path.exists() or not path.is_dir():
        raise RuntimeError(f"Папка tdata не найдена: {path}")
    return path


def _session_base_files(base: Path) -> list[Path]:
    session_file = Path(str(base) + ".session")
    return [
        base,
        session_file,
        Path(str(session_file) + "-journal"),
        Path(str(session_file) + "-wal"),
        Path(str(session_file) + "-shm"),
    ]


def cleanup_session_base(base: Path) -> None:
    for item in _session_base_files(base):
        try:
            if item.exists() and item.is_file():
                item.unlink()
        except OSError:
            logger.debug(
                "Не удалось удалить временный tdata session-файл %s",
                item,
                exc_info=True,
            )


def friendly_tdata_error(error_type: str, message: str) -> str:
    name = str(error_type or "")
    raw = str(message or "").strip()

    if name == "TDataBadDecryptKey":
        return (
            "tdata защищена Local Passcode Telegram Desktop. "
            "Введи правильный Local Passcode."
        )
    if "No account has been loaded" in raw or name in {
        "TDesktopHasNoAccount",
        "OpenTeleException",
    } and "account" in raw.casefold():
        return (
            "Не удалось прочитать аккаунты из этой tdata. "
            "Проверь, что выбрана именно папка tdata из авторизованного "
            "Telegram Desktop. В v61 используется новый opentele2 с "
            "поддержкой актуальных форматов Telegram Desktop."
        )
    if name == "NoPasswordProvided":
        return (
            "На аккаунте включена двухэтапная проверка. "
            "Введи 2FA пароль аккаунта."
        )
    if name in {"PasswordIncorrect", "PasswordHashInvalidError"}:
        return "Неверный 2FA пароль аккаунта."
    if name in {"FloodWaitError", "FloodWait"}:
        return raw or "Telegram потребовал серверную паузу."
    if name == "TimeoutError":
        return (
            "Telegram не успел авторизовать новую session через существующую "
            "tdata. Попробуй позже; обычный вход по номеру не затронут."
        )
    return raw or name or "Неизвестная ошибка импорта tdata"


async def run_tdata_helper(payload: dict[str, object]) -> dict[str, object]:
    status = tdata_support_status()
    if not bool(status["available"]):
        raise RuntimeError(
            "Поддержка tdata не установлена полностью. "
            "Запусти INSTALL_TDATA_SUPPORT.cmd ещё раз. "
            "Установщик теперь сам проверяет import opentele2."
        )

    python_exe = tdata_helper_python()
    process = await asyncio.create_subprocess_exec(
        str(python_exe),
        str(TDATA_HELPER_FILE),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(BASE_DIR),
    )

    request_bytes = json.dumps(
        payload,
        ensure_ascii=False,
    ).encode("utf-8")

    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(request_bytes),
            timeout=TDATA_IMPORT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise RuntimeError(
            "Импорт tdata превысил лимит ожидания. "
            "Обычный вход по номеру продолжает работать."
        )

    raw_out = stdout.decode("utf-8", errors="replace").strip()
    raw_err = stderr.decode("utf-8", errors="replace").strip()

    data: dict[str, object] = {}
    if raw_out:
        # Helper пишет в последней строке один JSON-объект.
        for line in reversed(raw_out.splitlines()):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                data = parsed
                break

    if process.returncode != 0 or not bool(data.get("ok")):
        error_type = str(data.get("error_type", "") or "")
        message = str(
            data.get("error", "")
            or raw_err
            or raw_out
            or f"helper exited with code {process.returncode}"
        )
        raise RuntimeError(
            friendly_tdata_error(error_type, message)
        )

    return data


async def import_account_from_tdata(
    *,
    name: str,
    tdata_path: str,
    local_passcode: str = "",
    password: str = "",
    account_index: int = 0,
) -> dict[str, object]:
    """Создаёт новую независимую Telethon session из существующей tdata.

    Исходная tdata только читается. Для Manager используется CreateNewSession,
    а результат дополнительно проверяется обычным Telethon текущей программы.
    """

    async with _tdata_import_lock:
        source = normalize_tdata_path(tdata_path)
        token = secrets.token_urlsafe(12)
        temp_base = SESSIONS_DIR / f"tdata_import_{token}_tmp"
        final_base = SESSIONS_DIR / f"account_tdata_{token}"
        cleanup_session_base(temp_base)
        cleanup_session_base(final_base)

        payload = {
            "action": "import",
            "tdata_path": str(source),
            "session_base": str(temp_base),
            "api_id": int(API_ID),
            "api_hash": str(API_HASH),
            "local_passcode": str(local_passcode or ""),
            "password": str(password or ""),
            "account_index": max(0, int(account_index)),
        }

        helper_result: dict[str, object] = {}
        verify_client: TelegramClient | None = None
        try:
            helper_result = await run_tdata_helper(payload)

            temp_session = Path(str(temp_base) + ".session")
            if not temp_session.exists():
                raise RuntimeError(
                    "tdata helper завершился без session-файла"
                )

            # Критическая проверка совместимости:
            # открываем результат тем же Telethon/API, которым работает Manager.
            acquire_session_file_lock(str(temp_base))
            verify_client = TelegramClient(
                str(temp_base),
                API_ID,
                API_HASH,
                receive_updates=False,
            )
            await verify_client.connect()
            if not await verify_client.is_user_authorized():
                raise RuntimeError(
                    "Созданная из tdata session не прошла проверку авторизации"
                )

            account = await verify_client.get_me()
            if account is None:
                raise RuntimeError(
                    "Telegram не вернул данные импортированного аккаунта"
                )

            auth_snapshot: dict[str, object] = {
                "found_current": False,
                "unconfirmed": False,
            }
            auth_error = ""
            try:
                authorization_response = await verify_client(
                    tg_functions.account.GetAuthorizationsRequest()
                )
                auth_snapshot = _authorization_snapshot_from_list(
                    authorization_response
                )
            except Exception as error:
                auth_error = str(error)
                logger.warning(
                    "Не удалось проверить current authorization после "
                    "импорта tdata: %s",
                    error,
                )

            current_found = bool(
                auth_snapshot.get("found_current", False)
            )
            current_unconfirmed = bool(
                auth_snapshot.get("unconfirmed", False)
            )
            needs_confirmation = (
                bool(auth_error)
                or not current_found
                or current_unconfirmed
            )

            if auth_error:
                auth_note = (
                    "tdata session сохранена, но Telegram не дал проверить "
                    f"current authorization: {auth_error}"
                )
                login_event = "TDATA_VERIFY_ERROR"
            elif not current_found:
                auth_note = (
                    "tdata session сохранена, но Telegram не вернул "
                    "current authorization. Перед запуском нужна проверка."
                )
                login_event = "TDATA_VERIFY_ERROR"
            elif current_unconfirmed:
                auth_note = (
                    "Telegram пометил новую tdata authorization как "
                    "UNCONFIRMED. Worker заблокирован до подтверждения."
                )
                login_event = "TDATA_UNCONFIRMED"
            else:
                auth_note = (
                    "Telegram current authorization подтверждена после "
                    "импорта tdata"
                )
                login_event = "TDATA_VERIFIED"

            telegram_user_id = int(getattr(account, "id", 0) or 0)
            if telegram_user_id <= 0:
                raise RuntimeError("Не удалось определить Telegram user_id")

            duplicate = connection.execute(
                """
                SELECT id
                FROM web_accounts
                WHERE telegram_user_id = ?
                  AND COALESCE(deleted_at, '') = ''
                LIMIT 1
                """,
                (telegram_user_id,),
            ).fetchone()
            if duplicate is not None:
                raise RuntimeError(
                    "Этот Telegram-аккаунт уже есть в панели"
                )

            phone = str(getattr(account, "phone", "") or "")
            username = str(getattr(account, "username", "") or "")
            first = str(getattr(account, "first_name", "") or "")
            last = str(getattr(account, "last_name", "") or "")
            display = " ".join(
                part for part in (first, last) if part
            ).strip()

            await verify_client.disconnect()
            verify_client = None
            release_session_file_lock(str(temp_base))

            temp_session = Path(str(temp_base) + ".session")
            final_session = Path(str(final_base) + ".session")
            if final_session.exists():
                raise RuntimeError(
                    "Целевой session-файл уже существует"
                )
            temp_session.replace(final_session)
            try:
                acquire_session_file_lock(str(final_base))
            except Exception:
                try:
                    archive_session_files(
                        str(final_base),
                        label="tdata_lock_failed",
                    )
                except Exception:
                    logger.exception(
                        "Не удалось архивировать tdata session после "
                        "ошибки блокировки"
                    )
                raise

            try:
                cursor = connection.execute(
                    """
                    INSERT INTO web_accounts (
                        name, phone, session_path, is_primary, enabled,
                        telegram_user_id, telegram_username, telegram_name,
                        created_at, updated_at,
                        account_state, lost_at, last_reconcile_note
                    ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, '', ?)
                    """,
                    (
                        (str(name or "").strip()[:80]
                         or display
                         or username
                         or f"Telegram {telegram_user_id}"),
                        phone,
                        str(final_base),
                        0 if needs_confirmation else 1,
                        telegram_user_id,
                        username,
                        display,
                        utc_now(),
                        utc_now(),
                        "AUTH_REQUIRED" if needs_confirmation else "READY",
                        auth_note,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                release_session_file_lock(str(final_base))
                try:
                    archive_session_files(
                        str(final_base),
                        label="tdata_database_failed",
                    )
                except Exception:
                    logger.exception(
                        "Не удалось архивировать tdata session после "
                        "ошибки базы"
                    )
                raise

            account_id = int(cursor.lastrowid)
            post_setup_warning = ""
            try:
                ensure_web_account_profile(account_id)
                account_session_event(
                    account_id,
                    login_event,
                    (
                        f"{auth_note}; "
                        f"app={auth_snapshot.get('app_name', '')}; "
                        f"version={auth_snapshot.get('app_version', '')}; "
                        f"device={auth_snapshot.get('device_model', '')}; "
                        f"platform={auth_snapshot.get('platform', '')}; "
                        f"current_hash={auth_snapshot.get('hash', 0)}"
                    ),
                )
            except Exception as error:
                post_setup_warning = (
                    "Аккаунт импортирован, но не удалось записать часть "
                    f"диагностики: {error}"
                )
                logger.exception(
                    "tdata аккаунт #%s добавлен с неполной диагностикой",
                    account_id,
                )

            return {
                "id": account_id,
                "name": (
                    str(name or "").strip()
                    or display
                    or username
                    or f"Telegram {telegram_user_id}"
                ),
                "phone": _mask_phone(phone),
                "username": username,
                "telegram_user_id": telegram_user_id,
                "tdata_accounts_detected": int(
                    helper_result.get("accounts_count", 1) or 1
                ),
                "authorization_unconfirmed": needs_confirmation,
                "message": auth_note,
                "warning": post_setup_warning,
            }

        finally:
            if verify_client is not None:
                try:
                    await verify_client.disconnect()
                except Exception:
                    pass
            release_session_file_lock(str(temp_base))
            cleanup_session_base(temp_base)


async def web_api_accounts_import_tdata(
    request: web.Request,
) -> web.Response:
    try:
        payload = await request.json()
        result = await import_account_from_tdata(
            name=str(payload.get("name", "") or ""),
            tdata_path=str(payload.get("tdata_path", "") or ""),
            local_passcode=str(payload.get("local_passcode", "") or ""),
            password=str(payload.get("password", "") or ""),
            account_index=int(payload.get("account_index", 0) or 0),
        )
        return web.json_response(
            {
                "ok": True,
                "account": result,
                "message": str(
                    result.get("message", "")
                    or "tdata импортирована. Создана отдельная session "
                       "для Manager; обычный вход по номеру не изменён."
                ),
            }
        )
    except tg_errors.FloodWaitError as error:
        return web.json_response(
            {
                "ok": False,
                "error": (
                    "Telegram потребовал паузу "
                    f"{int(error.seconds)} сек. "
                    "Повторять запрос раньше не нужно."
                ),
            },
            status=429,
        )
    except Exception as error:
        logger.warning("Импорт tdata не выполнен: %s", error)
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def _native_windows_folder_dialog() -> str:
    """Открывает FolderBrowserDialog на том же Windows-ПК, где работает Manager."""

    if os.name != "nt":
        raise RuntimeError(
            "Кнопка «Выбрать папку» сейчас поддерживается только на Windows"
        )

    script = r"""
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Выберите Telegram Desktop tdata'
$dialog.ShowNewFolderButton = $false
if ($env:APPDATA) {
    $candidate = Join-Path $env:APPDATA 'Telegram Desktop\tdata'
    if (Test-Path $candidate) { $dialog.SelectedPath = $candidate }
}
$result = $dialog.ShowDialog()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
    Write-Output $dialog.SelectedPath
}
"""

    process = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-STA",
        "-Command",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()

    if process.returncode != 0:
        error = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            error or "Windows не смог открыть окно выбора папки"
        )

    selected = stdout.decode("utf-8", errors="replace").strip()
    if not selected:
        return ""

    path = Path(selected)
    if path.name.casefold() != "tdata" and (path / "tdata").is_dir():
        path = path / "tdata"
    return str(path)


async def web_api_tdata_select_folder(
    request: web.Request,
) -> web.Response:
    try:
        path = await _native_windows_folder_dialog()
        return web.json_response(
            {"ok": True, "path": path}
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def inspect_tdata_accounts(
    *,
    tdata_path: str,
    local_passcode: str = "",
) -> dict[str, object]:
    source = normalize_tdata_path(tdata_path)
    result = await run_tdata_helper(
        {
            "action": "inspect",
            "tdata_path": str(source),
            "local_passcode": str(local_passcode or ""),
        }
    )
    result["path"] = str(source)
    return result


async def web_api_tdata_inspect(
    request: web.Request,
) -> web.Response:
    try:
        payload = await request.json()
        result = await inspect_tdata_accounts(
            tdata_path=str(payload.get("tdata_path", "") or ""),
            local_passcode=str(payload.get("local_passcode", "") or ""),
        )
        return web.json_response(
            {
                "ok": True,
                "path": str(result.get("path", "") or ""),
                "accounts": list(result.get("accounts", []) or []),
                "accounts_count": int(result.get("accounts_count", 0) or 0),
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


# ============================================================
# V62: ГЛОБАЛЬНЫЙ ФИЛЬТР КАЧЕСТВА
# ============================================================

QUALITY_MIN_KEY = "QUALITY_MIN_GROUP_MEMBERS"
QUALITY_DAYS_KEY = "QUALITY_MAX_INACTIVE_DAYS"
QUALITY_ENABLED_KEY = "QUALITY_FILTER_ENABLED"

QUALITY_PRESETS: dict[str, tuple[int, int, str]] = {
    "soft": (50, 90, "🌱 Мягкий"),
    "balanced": (100, 45, "⚖️ Баланс"),
    "strict": (250, 30, "🛡 Строгий"),
}


def ensure_quality_settings_schema() -> None:
    global QUALITY_FILTER_ENABLED
    global DEFAULT_MIN_GROUP_MEMBERS
    global DEFAULT_MAX_GROUP_INACTIVE_DAYS

    connection.execute(
        """
        INSERT OR IGNORE INTO app_settings(name, value)
        VALUES(?, ?)
        """,
        (QUALITY_ENABLED_KEY, 1 if QUALITY_FILTER_ENABLED else 0),
    )

    connection.execute(
        """
        INSERT OR IGNORE INTO app_settings(name, value)
        VALUES(?, ?)
        """,
        (QUALITY_MIN_KEY, int(DEFAULT_MIN_GROUP_MEMBERS)),
    )
    connection.execute(
        """
        INSERT OR IGNORE INTO app_settings(name, value)
        VALUES(?, ?)
        """,
        (QUALITY_DAYS_KEY, int(DEFAULT_MAX_GROUP_INACTIVE_DAYS)),
    )
    connection.commit()
    apply_quality_runtime_settings()
    reclassify_catalog_quality()


def quality_setting_value(name: str, default: int) -> int:
    row = connection.execute(
        "SELECT value FROM app_settings WHERE name = ?",
        (name,),
    ).fetchone()
    return int(row["value"]) if row is not None else int(default)


def quality_values() -> tuple[int, int]:
    minimum = min(
        1_000_000,
        max(
            1,
            quality_setting_value(
                QUALITY_MIN_KEY,
                DEFAULT_MIN_GROUP_MEMBERS,
            ),
        ),
    )
    days = min(
        3650,
        max(
            1,
            quality_setting_value(
                QUALITY_DAYS_KEY,
                DEFAULT_MAX_GROUP_INACTIVE_DAYS,
            ),
        ),
    )
    return minimum, days


def quality_enabled_value() -> bool:
    return bool(
        quality_setting_value(
            QUALITY_ENABLED_KEY,
            1 if QUALITY_FILTER_ENABLED else 0,
        )
    )


def apply_quality_runtime_settings() -> tuple[int, int]:
    global QUALITY_FILTER_ENABLED
    global DEFAULT_MIN_GROUP_MEMBERS
    global DEFAULT_MAX_GROUP_INACTIVE_DAYS

    minimum, days = quality_values()
    QUALITY_FILTER_ENABLED = quality_enabled_value()
    DEFAULT_MIN_GROUP_MEMBERS = minimum
    DEFAULT_MAX_GROUP_INACTIVE_DAYS = days
    return minimum, days


def quality_preset_name(minimum: int, days: int) -> str:
    for _, (preset_min, preset_days, label) in QUALITY_PRESETS.items():
        if int(minimum) == preset_min and int(days) == preset_days:
            return label
    return "🎚 Свои значения"


def _quality_threshold_reason_for_row(row: sqlite3.Row) -> str | None:
    return local_group_quality_reason(
        participants_count=int(row["participants_count"] or 0),
        last_activity_at=str(row["last_activity_at"] or ""),
    )


def _quality_skip_is_threshold_only(reason: str) -> bool:
    normalized = str(reason or "").casefold()
    return (
        "меньше" in normalized
        or "последняя активность" in normalized
        or "нет свежей активности" in normalized
    )


def reclassify_catalog_quality() -> dict[str, int]:
    """Пересчитывает уже известные метаданные без Telegram API."""

    global_skipped = global_restored = 0
    account_skipped = account_restored = 0
    now = utc_now()

    if not QUALITY_FILTER_ENABLED:
        cursor = connection.execute(
            """
            UPDATE groups
            SET status='FOUND', reason='', updated_at=?
            WHERE username IS NOT NULL
              AND status='SKIPPED_LOW_QUALITY'
            """,
            (now,),
        )
        global_restored = max(0, int(cursor.rowcount or 0))
        cursor = connection.execute(
            """
            UPDATE account_group_state
            SET status='FOUND', reason='', updated_at=?
            WHERE status='SKIPPED_LOW_QUALITY'
            """,
            (now,),
        )
        account_restored = max(0, int(cursor.rowcount or 0))
        release_stale_global_group_claims(commit=False)
        connection.commit()
        return {
            "global_skipped": 0,
            "global_restored": global_restored,
            "account_skipped": 0,
            "account_restored": account_restored,
        }

    rows = connection.execute(
        """
        SELECT id, status, reason, participants_count, last_activity_at
        FROM groups
        WHERE username IS NOT NULL
          AND status IN ('FOUND', 'QUEUED', 'SKIPPED_LOW_QUALITY')
        """
    ).fetchall()

    for row in rows:
        group_id = int(row["id"])
        status = str(row["status"] or "")
        reason = str(row["reason"] or "")
        quality_reason = _quality_threshold_reason_for_row(row)

        if quality_reason is not None:
            if status in {"FOUND", "QUEUED"}:
                connection.execute(
                    """
                    UPDATE groups
                    SET status='SKIPPED_LOW_QUALITY',
                        reason=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        f"Низкое качество: {quality_reason}",
                        now,
                        group_id,
                    ),
                )
                global_skipped += 1
        elif (
            status == "SKIPPED_LOW_QUALITY"
            and _quality_skip_is_threshold_only(reason)
        ):
            connection.execute(
                """
                UPDATE groups
                SET status='FOUND',
                    reason='',
                    updated_at=?
                WHERE id=?
                """,
                (now, group_id),
            )
            global_restored += 1

    # У уже распределённых account states синхронизируем только FOUND/QUEUED
    # и старые threshold-only SKIPPED_LOW_QUALITY.
    state_rows = connection.execute(
        """
        SELECT s.account_id, s.group_id, s.status, s.reason,
               g.participants_count, g.last_activity_at
        FROM account_group_state AS s
        JOIN groups AS g ON g.id = s.group_id
        WHERE s.status IN ('FOUND', 'QUEUED', 'SKIPPED_LOW_QUALITY')
        """
    ).fetchall()

    for row in state_rows:
        quality_reason = local_group_quality_reason(
            participants_count=int(row["participants_count"] or 0),
            last_activity_at=str(row["last_activity_at"] or ""),
        )
        status = str(row["status"] or "")
        reason = str(row["reason"] or "")

        if quality_reason is not None:
            if status in {"FOUND", "QUEUED"}:
                connection.execute(
                    """
                    UPDATE account_group_state
                    SET status='SKIPPED_LOW_QUALITY',
                        reason=?,
                        updated_at=?
                    WHERE account_id=? AND group_id=?
                    """,
                    (
                        f"Низкое качество: {quality_reason}",
                        now,
                        int(row["account_id"]),
                        int(row["group_id"]),
                    ),
                )
                account_skipped += 1
        elif (
            status == "SKIPPED_LOW_QUALITY"
            and _quality_skip_is_threshold_only(reason)
        ):
            connection.execute(
                """
                UPDATE account_group_state
                SET status='FOUND',
                    reason='',
                    updated_at=?
                WHERE account_id=? AND group_id=?
                """,
                (
                    now,
                    int(row["account_id"]),
                    int(row["group_id"]),
                ),
            )
            account_restored += 1

    # QUEUED может быть переведён в SKIPPED_LOW_QUALITY прямым SQL выше.
    # Такое закрепление больше не активно и должно стать доступным другим.
    release_stale_global_group_claims(commit=False)
    connection.commit()
    return {
        "global_skipped": global_skipped,
        "global_restored": global_restored,
        "account_skipped": account_skipped,
        "account_restored": account_restored,
    }


def set_quality_values(
    minimum: int,
    days: int,
) -> tuple[int, int, dict[str, int]]:
    minimum = min(1_000_000, max(1, int(minimum)))
    days = min(3650, max(1, int(days)))

    connection.execute(
        """
        INSERT INTO app_settings(name, value)
        VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """,
        (QUALITY_MIN_KEY, minimum),
    )
    connection.execute(
        """
        INSERT INTO app_settings(name, value)
        VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """,
        (QUALITY_DAYS_KEY, days),
    )
    connection.commit()

    apply_quality_runtime_settings()
    changes = reclassify_catalog_quality()
    return minimum, days, changes


def set_quality_enabled(enabled: bool) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO app_settings(name, value)
        VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """,
        (QUALITY_ENABLED_KEY, 1 if enabled else 0),
    )
    connection.commit()
    apply_quality_runtime_settings()
    return reclassify_catalog_quality()


async def web_api_quality(request: web.Request) -> web.Response:
    minimum, days = quality_values()
    stats = catalog_status_snapshot()
    return web.json_response(
        {
            "ok": True,
            "enabled": QUALITY_FILTER_ENABLED,
            "min_members": minimum,
            "max_inactive_days": days,
            "low_quality": int(stats.get("low_quality", 0)),
            "preset_label": quality_preset_name(minimum, days),
            "presets": {
                key: {
                    "min_members": values[0],
                    "max_inactive_days": values[1],
                    "label": values[2],
                }
                for key, values in QUALITY_PRESETS.items()
            },
        }
    )


async def web_api_quality_toggle(
    request: web.Request,
) -> web.Response:
    try:
        payload = await request.json()
        enabled = bool(payload.get("enabled", True))
        changes = set_quality_enabled(enabled)
        restored = (
            changes["global_restored"] + changes["account_restored"]
        )
        skipped = changes["global_skipped"] + changes["account_skipped"]
        if enabled:
            message = (
                "Фильтр качества включён. "
                f"Локально отсеяно: {skipped}."
            )
        else:
            message = (
                "Фильтр качества полностью выключен. "
                f"Возвращено в обработку: {restored}."
            )
        return web.json_response(
            {
                "ok": True,
                "enabled": QUALITY_FILTER_ENABLED,
                "changes": changes,
                "message": message,
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_quality_update(
    request: web.Request,
) -> web.Response:
    try:
        payload = await request.json()
        minimum, days, changes = set_quality_values(
            int(payload.get("min_members", DEFAULT_MIN_GROUP_MEMBERS)),
            int(
                payload.get(
                    "max_inactive_days",
                    DEFAULT_MAX_GROUP_INACTIVE_DAYS,
                )
            ),
        )
        return web.json_response(
            {
                "ok": True,
                "min_members": minimum,
                "max_inactive_days": days,
                "changes": changes,
                "message": (
                    f"Применено: от {minimum} участников, "
                    f"активность не старше {days} дней. "
                    f"Локально отсеяно: "
                    f"{changes['global_skipped'] + changes['account_skipped']}; "
                    f"возвращено: "
                    f"{changes['global_restored'] + changes['account_restored']}."
                ),
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_quality_preset(
    request: web.Request,
) -> web.Response:
    try:
        payload = await request.json()
        preset = str(payload.get("preset", "") or "")
        values = QUALITY_PRESETS.get(preset)
        if values is None:
            return web.json_response(
                {"ok": False, "error": "Неизвестный режим"},
                status=400,
            )

        minimum, days, changes = set_quality_values(
            values[0],
            values[1],
        )
        return web.json_response(
            {
                "ok": True,
                "min_members": minimum,
                "max_inactive_days": days,
                "preset_label": values[2],
                "changes": changes,
                "message": (
                    f"{values[2]} применён: "
                    f"{minimum}+ участников, до {days} дней неактивности."
                ),
            }
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


# ============================================================
# V63: ROUTE ДЛЯ ЗАГРУЗКИ ФАЙЛА ПОИСКОВЫХ ФРАЗ
# ============================================================

# ============================================================
# V67: МИГРАЦИЯ СТАРОЙ ЛОКАЛЬНОЙ ПАУЗЫ ПОИСКА
# ============================================================

def ensure_v67_exact_search_pause_migration() -> None:
    marker = connection.execute(
        """
        SELECT value
        FROM ui_state
        WHERE name = 'v67_exact_search_pause_migrated'
        """
    ).fetchone()

    if marker is not None:
        return

    # Убираем только старый локальный smart_next_allowed для поиска.
    # floodwait_resume_at:search НЕ трогаем — серверная пауза Telegram
    # должна полностью сохраняться.
    connection.execute(
        """
        UPDATE ui_state
        SET value = ''
        WHERE name = 'smart_next_allowed:search'
           OR name LIKE 'account:%:smart_next_allowed:search'
        """
    )

    connection.execute(
        """
        INSERT OR REPLACE INTO ui_state(name, value)
        VALUES('v67_exact_search_pause_migrated', '1')
        """
    )
    connection.commit()



# ============================================================
# V69: REPAIR SEARCH_CYCLE_PAUSE_SECONDS FOR EXISTING ACCOUNTS
# ============================================================

def ensure_v69_search_pause_setting() -> None:
    now_value = 900

    # Глобальная запись для совместимости.
    connection.execute(
        """
        INSERT OR IGNORE INTO app_settings(name, value)
        VALUES('SEARCH_CYCLE_PAUSE_SECONDS', ?)
        """,
        (now_value,),
    )

    # Все существующие аккаунты получают настройку, если её ещё нет.
    rows = connection.execute(
        """
        SELECT id
        FROM web_accounts
        WHERE COALESCE(deleted_at, '') = ''
        """
    ).fetchall()

    for row in rows:
        connection.execute(
            """
            INSERT OR IGNORE INTO account_settings(account_id, name, value)
            VALUES(?, 'SEARCH_CYCLE_PAUSE_SECONDS', ?)
            """,
            (int(row["id"]), now_value),
        )

    connection.commit()



# ============================================================
# V70: ОБЩИЙ ПОИСК / НАПОЛНЕНИЕ ОБЩЕГО КАТАЛОГА
# ============================================================

def ensure_catalog_fill_schema() -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog_fill_campaign (
            id INTEGER PRIMARY KEY CHECK(id=1),
            running INTEGER NOT NULL DEFAULT 0,
            target_new INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL DEFAULT '',
            stopped_at TEXT NOT NULL DEFAULT '',
            last_stop_reason TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog_fill_accounts (
            account_id INTEGER PRIMARY KEY,
            selected INTEGER NOT NULL DEFAULT 0,
            auto_started INTEGER NOT NULL DEFAULT 0,
            searches INTEGER NOT NULL DEFAULT 0,
            new_groups INTEGER NOT NULL DEFAULT 0,
            last_country TEXT NOT NULL DEFAULT '',
            last_query TEXT NOT NULL DEFAULT '',
            last_event TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS catalog_fill_groups (
            group_id INTEGER PRIMARY KEY,
            account_id INTEGER NOT NULL,
            added_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        INSERT OR IGNORE INTO catalog_fill_campaign(
            id,running,target_new,started_at,stopped_at,
            last_stop_reason,updated_at
        ) VALUES(1,0,0,'','','',?)
        """,
        (utc_now(),),
    )

    # После аварийного закрытия старый campaign не должен автоматически
    # стартовать аккаунты при следующем запуске программы.
    connection.execute(
        """
        UPDATE catalog_fill_campaign
        SET running=0,
            last_stop_reason=CASE
                WHEN running=1 THEN 'Программа была перезапущена'
                ELSE last_stop_reason
            END,
            stopped_at=CASE
                WHEN running=1 THEN ?
                ELSE stopped_at
            END,
            updated_at=?
        WHERE id=1
        """,
        (utc_now(), utc_now()),
    )
    connection.execute(
        "UPDATE catalog_fill_accounts SET auto_started=0"
    )
    connection.commit()


def catalog_fill_campaign_row() -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM catalog_fill_campaign WHERE id=1"
    ).fetchone()
    assert row is not None
    return row


def catalog_fill_running() -> bool:
    return bool(int(catalog_fill_campaign_row()["running"] or 0))


def catalog_fill_active_for_account(account_id: int) -> bool:
    if not catalog_fill_running():
        return False
    row = connection.execute(
        """
        SELECT selected
        FROM catalog_fill_accounts
        WHERE account_id=?
        """,
        (int(account_id),),
    ).fetchone()
    return bool(row is not None and int(row["selected"] or 0))


def catalog_fill_group_count() -> int:
    row = connection.execute(
        "SELECT COUNT(*) AS total FROM catalog_fill_groups"
    ).fetchone()
    return int(row["total"] or 0)


def catalog_fill_account_event(
    account_id: int,
    message: str,
) -> None:
    connection.execute(
        """
        INSERT INTO catalog_fill_accounts(
            account_id,selected,auto_started,searches,new_groups,
            last_country,last_query,last_event,updated_at
        ) VALUES(?,1,0,0,0,'','',?,?)
        ON CONFLICT(account_id) DO UPDATE SET
            last_event=excluded.last_event,
            updated_at=excluded.updated_at
        """,
        (
            int(account_id),
            str(message)[:500],
            utc_now(),
        ),
    )
    connection.commit()


def catalog_fill_finish_state(reason: str) -> None:
    if not catalog_fill_running():
        return

    now = utc_now()
    auto_rows = connection.execute(
        """
        SELECT account_id
        FROM catalog_fill_accounts
        WHERE selected=1 AND auto_started=1
        """
    ).fetchall()

    connection.execute(
        """
        UPDATE catalog_fill_campaign
        SET running=0,
            stopped_at=?,
            last_stop_reason=?,
            updated_at=?
        WHERE id=1
        """,
        (now, str(reason)[:500], now),
    )
    connection.commit()

    # Останавливаем только те workers, которые campaign запустил сам.
    # Аккаунты, которые пользователь запустил до campaign, продолжают
    # обычную Smart-работу после завершения общего поиска.
    for row in auto_rows:
        aid = int(row["account_id"])
        account_stop_event(aid).set()
        pause_requested.event_for(aid).set()
        link_discovery_stop_requested.event_for(aid).set()


def catalog_fill_record_search(
    account_id: int,
    *,
    country_label: str,
    query: str,
    new_group_ids: list[int],
    result_count: int,
    diagnostics: SearchDiagnostics,
) -> None:
    if not catalog_fill_active_for_account(account_id):
        return

    account_id = int(account_id)
    now = utc_now()
    inserted = 0

    for group_id in new_group_ids:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO catalog_fill_groups(
                group_id,account_id,added_at
            ) VALUES(?,?,?)
            """,
            (int(group_id), account_id, now),
        )
        if cursor.rowcount > 0:
            inserted += 1

    connection.execute(
        """
        INSERT INTO catalog_fill_accounts(
            account_id,selected,auto_started,searches,new_groups,
            last_country,last_query,last_event,updated_at
        ) VALUES(?,1,0,1,?,?,?,?,?)
        ON CONFLICT(account_id) DO UPDATE SET
            searches=catalog_fill_accounts.searches+1,
            new_groups=catalog_fill_accounts.new_groups+excluded.new_groups,
            last_country=excluded.last_country,
            last_query=excluded.last_query,
            last_event=excluded.last_event,
            updated_at=excluded.updated_at
        """,
        (
            account_id,
            inserted,
            str(country_label)[:80],
            str(query)[:180],
            (
                f"{diagnostics.unique_candidates} уникальных в выдаче · "
                f"{diagnostics.known_candidates} уже известны · "
                f"{filtered_candidates_text(diagnostics.filtered_candidates)} · "
                f"новых +{len(diagnostics.global_new_ids)}"
            ),
            now,
        ),
    )
    connection.commit()

    target = int(catalog_fill_campaign_row()["target_new"] or 0)
    current = catalog_fill_group_count()

    if target > 0 and current >= target:
        catalog_fill_finish_state(
            f"Цель достигнута: добавлено {current} новых уникальных групп"
        )


def catalog_fill_state() -> dict[str, object]:
    campaign = catalog_fill_campaign_row()
    rows = connection.execute(
        """
        SELECT f.*, w.name, w.telegram_name, w.telegram_username
        FROM catalog_fill_accounts AS f
        LEFT JOIN web_accounts AS w ON w.id=f.account_id
        WHERE f.selected=1
        ORDER BY f.account_id
        """
    ).fetchall()

    accounts: list[dict[str, object]] = []
    searches = 0

    for row in rows:
        searches += int(row["searches"] or 0)
        accounts.append(
            {
                "account_id": int(row["account_id"]),
                "name": (
                    str(row["name"] or "")
                    or str(row["telegram_name"] or "")
                    or f"Account #{int(row['account_id'])}"
                ),
                "searches": int(row["searches"] or 0),
                "new_groups": int(row["new_groups"] or 0),
                "last_country": str(row["last_country"] or ""),
                "last_query": str(row["last_query"] or ""),
                "last_event": str(row["last_event"] or ""),
                "auto_started": bool(row["auto_started"]),
                "running": account_worker_running(int(row["account_id"])),
            }
        )

    return {
        "running": bool(campaign["running"]),
        "target_new": int(campaign["target_new"] or 0),
        "new_groups": catalog_fill_group_count(),
        "searches": searches,
        "started_at": str(campaign["started_at"] or ""),
        "stopped_at": str(campaign["stopped_at"] or ""),
        "last_stop_reason": str(campaign["last_stop_reason"] or ""),
        "selected_count": len(accounts),
        "selected_account_ids": [
            int(item["account_id"]) for item in accounts
        ],
        "accounts": accounts,
    }


def catalog_fill_validate_account(account_id: int) -> str:
    row = web_account_row(account_id)
    if row is None:
        return "аккаунт не найден"
    if str(row["account_state"] or "READY") == "LOST":
        return "аккаунт потерян"

    tokens = _ctx(int(account_id), None)
    try:
        ensure_web_account_profile(account_id)
        countries = smart_selected_country_codes()

        if not countries:
            return "не выбрана страна"

        has_queries = False
        for code in countries:
            if active_account_country_queries(account_id, code):
                has_queries = True
                break

        if not has_queries:
            return "нет включённых поисковых фраз"

        return ""
    finally:
        _ctx_reset(tokens)


async def start_catalog_fill_campaign(
    account_ids: list[int],
    target_new: int,
) -> tuple[bool, str]:
    if catalog_fill_running():
        return False, "Общий поиск уже работает."

    clean_ids: list[int] = []
    seen: set[int] = set()

    for value in account_ids:
        try:
            aid = int(value)
        except (TypeError, ValueError):
            continue
        if aid <= 0 or aid in seen:
            continue
        seen.add(aid)
        clean_ids.append(aid)

    if not clean_ids:
        return False, "Выбери хотя бы один аккаунт."

    problems: list[str] = []
    for aid in clean_ids:
        reason = catalog_fill_validate_account(aid)
        if reason:
            row = web_account_row(aid)
            name = (
                str(row["name"] or "")
                if row is not None
                else f"#{aid}"
            )
            problems.append(f"{name}: {reason}")

    if problems:
        return False, "Нельзя запустить: " + "; ".join(problems[:6])

    target_new = max(0, int(target_new))
    now = utc_now()

    connection.execute("DELETE FROM catalog_fill_groups")
    connection.execute("DELETE FROM catalog_fill_accounts")

    connection.execute(
        """
        UPDATE catalog_fill_campaign
        SET running=1,
            target_new=?,
            started_at=?,
            stopped_at='',
            last_stop_reason='',
            updated_at=?
        WHERE id=1
        """,
        (target_new, now, now),
    )

    for aid in clean_ids:
        was_running = account_worker_running(aid)
        connection.execute(
            """
            INSERT INTO catalog_fill_accounts(
                account_id,selected,auto_started,searches,new_groups,
                last_country,last_query,last_event,updated_at
            ) VALUES(?,1,?,0,0,'','','Ожидает первого поиска',?)
            """,
            (
                aid,
                0 if was_running else 1,
                now,
            ),
        )

    connection.commit()

    started_now = 0
    failures: list[str] = []

    for aid in clean_ids:
        if account_worker_running(aid):
            continue

        ok, message = await web_start_account_worker(aid)
        if ok:
            started_now += 1
        else:
            failures.append(f"#{aid}: {message}")
            connection.execute(
                """
                UPDATE catalog_fill_accounts
                SET selected=0,
                    auto_started=0,
                    last_event=?,
                    updated_at=?
                WHERE account_id=?
                """,
                (message[:500], utc_now(), aid),
            )
            connection.commit()

    active = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM catalog_fill_accounts
        WHERE selected=1
        """
    ).fetchone()

    if int(active["total"] or 0) <= 0:
        catalog_fill_finish_state(
            "Не удалось запустить ни одного выбранного аккаунта"
        )
        return False, (
            "Не удалось запустить выбранные аккаунты. "
            + "; ".join(failures[:4])
        )

    target_text = (
        f"цель +{target_new} новых групп"
        if target_new > 0
        else "без конечной цели"
    )

    message = (
        f"Общий поиск запущен: аккаунтов {int(active['total'])}, "
        f"{target_text}. Автоматически запущено workers: {started_now}."
    )
    if failures:
        message += " Не запущены: " + "; ".join(failures[:3])

    return True, message


async def web_api_catalog_fill_start(
    request: web.Request,
) -> web.Response:
    try:
        payload = await request.json()
        raw_ids = payload.get("account_ids", [])
        if not isinstance(raw_ids, list):
            raise ValueError("account_ids должен быть списком")

        ok, message = await start_catalog_fill_campaign(
            raw_ids,
            int(payload.get("target_new", 0) or 0),
        )

        return web.json_response(
            {
                "ok": ok,
                "message": message,
                "catalog_fill": catalog_fill_state(),
            },
            status=200 if ok else 400,
        )
    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


async def web_api_catalog_fill_stop(
    request: web.Request,
) -> web.Response:
    if not catalog_fill_running():
        return web.json_response(
            {
                "ok": True,
                "message": "Общий поиск уже остановлен.",
                "catalog_fill": catalog_fill_state(),
            }
        )

    catalog_fill_finish_state("Остановлено пользователем")

    return web.json_response(
        {
            "ok": True,
            "message": "Общий поиск остановлен.",
            "catalog_fill": catalog_fill_state(),
        }
    )


# ------------------------------------------------------------
# Search override: same search engine, plus campaign accounting.
# ------------------------------------------------------------

async def _account_search_cycle(mode: int) -> None:
    candidate = (
        smart_claim_next_country_search()
        if smart_country_mode_enabled()
        else None
    )
    country_claim_finished = False
    topic = (
        None
        if candidate is not None
        else smart_next_search_topic(mode)
    )

    if candidate is None and topic is None:
        smart_runtime_state.update({
            'phase':'idle',
            'current_task':'',
            'decision':'Нет доступной темы поиска'
        })
        return

    (
        result_limit,
        syn,
        query_cap,
        candidate_limit,
        per_req,
        cooldown,
        _,
    ) = smart_search_profile(mode)

    country_code = ''
    country_label = ''
    topic_id = None

    if candidate is not None:
        query = str(candidate['query'])
        country_code = str(candidate['country_code'])
        country_label = str(candidate['country_label'])
        title = (
            f"🔎 {country_label}: "
            f"{short_text(query,25)}"
        )
    else:
        query = str(topic['query'])
        topic_id = int(topic['id'])
        title = f"🔎 {short_text(query,34)}"

    is_fill = catalog_fill_active_for_account(
        current_account_id()
    )

    smart_runtime_state.update({
        'phase':'running',
        'current_task':(
            f"🌐 {title[2:]}"
            if is_fill
            else title
        ),
        'current_load':smart_load_title(mode),
        'decision':(
            f"Наполняю общий каталог · «{query}»"
            if is_fill
            else f"Ищу «{query}»"
        )
    })

    smart_mark_action('search')

    try:
        global_query_limit = (
            2
            if mode <= SMART_LOAD_LOW
            else 3
            if mode == SMART_LOAD_MEDIUM
            else 4
        )
        global_message_limit = (
            25
            if mode <= SMART_LOAD_LOW
            else 40
            if mode == SMART_LOAD_MEDIUM
            else 60
        )
        results, used, diagnostics = await search_public_groups(
            query,
            selected_folder_title() or 'Новые',
            target_limit_override=result_limit,
            synonym_level_override=syn,
            query_cap_override=query_cap,
            candidate_limit_override=candidate_limit,
            per_request_limit_override=per_req,
            include_global_messages=True,
            global_query_limit_override=global_query_limit,
            global_message_limit_override=global_message_limit,
            country_code_override=country_code,
        )

        newids = list(diagnostics.global_new_ids)
        suitable_count = int(diagnostics.accepted_total)

        record_search_run(
            current_account_id(),
            country_code,
            query,
            diagnostics,
        )

        smart_save_last_auto_search(
            topic=query,
            result_count=suitable_count,
            new_group_ids=newids,
            country_code=country_code,
        )

        if country_code:
            smart_update_country_after_run(
                country_code,
                result_count=suitable_count,
                new_groups=len(newids),
            )
            smart_finish_country_search_claim(
                candidate,
                success=True,
            )
            country_claim_finished = True
        elif topic_id is not None:
            smart_update_search_topic_after_run(
                topic_id,
                result_count=suitable_count,
                new_groups=len(newids),
            )

        smart_set_next_allowed('search', cooldown)

        smart_record_event(
            'search',
            'CATALOG_FILL' if is_fill else (
                'AUTO_COUNTRY'
                if country_code
                else 'AUTO_TOPIC'
            ),
            details=(
                f'{query}: '
                f'{diagnostics.unique_candidates} уникальных в выдаче, '
                f'{diagnostics.known_candidates} уже известны, '
                f'{filtered_candidates_text(diagnostics.filtered_candidates)}, '
                f'новых {len(newids)}, '
                f'сырых попаданий Telegram {diagnostics.telegram_hits}, '
                f'из каталога {diagnostics.catalog_matches}, '
                f'ссылок {diagnostics.linked_usernames}, '
                f'групп по ссылкам {diagnostics.resolved_link_groups}, '
                f'для страны +{len(diagnostics.country_new_ids)}, '
                f'повторных появлений {diagnostics.duplicate_candidates}, '
                f'вариантов {len(used)}'
            ),
            load_mode=mode,
        )

        if is_fill:
            catalog_fill_record_search(
                current_account_id(),
                country_label=(
                    country_label
                    or 'Ручная тема'
                ),
                query=query,
                new_group_ids=newids,
                result_count=suitable_count,
                diagnostics=diagnostics,
            )

        smart_runtime_state.update({
            'phase':'idle',
            'current_task':'',
            'decision':(
                f"{diagnostics.unique_candidates} уникальных в выдаче · "
                f"{diagnostics.known_candidates} уже известны · "
                f"{filtered_candidates_text(diagnostics.filtered_candidates)} · "
                f"новых +{len(newids)}"
                if is_fill
                else (
                    f'{country_label or "Поиск"}: '
                    f'{diagnostics.unique_candidates} уникальных в выдаче, '
                    f'{diagnostics.known_candidates} уже известны, '
                    f'{filtered_candidates_text(diagnostics.filtered_candidates)}, '
                    f'новых {len(newids)}'
                )
            )
        })

    except tg_errors.FloodWaitError as error:
        seconds = max(1, int(error.seconds))
        set_floodwait_after('search', seconds)

        if is_fill:
            catalog_fill_account_event(
                current_account_id(),
                f"FloodWait Telegram {seconds} сек."
            )

        smart_runtime_state.update({
            'phase':'idle',
            'current_task':'',
            'decision':(
                f'FloodWait поиска {seconds} сек. '
                'Все Telegram-действия этого аккаунта ждут.'
            )
        })

    except Exception as error:
        # Ошибка авторизации должна дойти до account_smart_worker.
        # Там аккаунт переводится в AUTH_REQUIRED без освобождения групп.
        # Если обработать её здесь как обычную ошибку поиска, worker будет
        # продолжать Telegram-запросы уже отозванной session.
        if is_session_loss_error(error):
            raise

        smart_set_next_allowed(
            'search',
            max(1800, cooldown // 2),
        )
        smart_record_event(
            'search',
            'ERROR',
            details=str(error),
            load_mode=mode,
        )

        if is_fill:
            catalog_fill_account_event(
                current_account_id(),
                f"Ошибка поиска: {error}"
            )

        smart_runtime_state.update({
            'phase':'idle',
            'current_task':'',
            'decision':f'Ошибка поиска: {error}'
        })

    finally:
        # Включая остановку worker и потерю session: незавершённая фраза
        # возвращается в общую очередь и не остаётся навечно занятой.
        if candidate is not None and not country_claim_finished:
            smart_finish_country_search_claim(
                candidate,
                success=False,
            )


# ============================================================
# V71: ОБЩИЙ СЛОВАРЬ ПОИСКОВЫХ ФРАЗ ПО СТРАНАМ
# ============================================================

def ensure_shared_country_query_schema() -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_country_queries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            country_code TEXT NOT NULL,
            query TEXT NOT NULL,
            query_key TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL DEFAULT 'custom',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(country_code, query_key)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shared_country_queries
        ON shared_country_queries(
            country_code, enabled, sort_order, id
        )
        """
    )

    # Сначала создаём встроенные словари стран.
    for code in SMART_COUNTRY_ORDER:
        ensure_shared_country_query_defaults(code)

    # Одноразовая миграция: объединяем фразы, которые раньше были
    # сохранены отдельно по аккаунтам.
    marker = connection.execute(
        """
        SELECT value
        FROM ui_state
        WHERE name='v71_shared_country_queries_migrated'
        """
    ).fetchone()

    if marker is None:
        now = utc_now()
        rows = connection.execute(
            """
            SELECT country_code, query, query_key, source, sort_order
            FROM account_country_queries
            ORDER BY country_code, sort_order, id
            """
        ).fetchall()

        migrated = 0
        for row in rows:
            code = str(row["country_code"] or "").upper()
            if code not in SMART_COUNTRY_PROFILES:
                continue

            query = " ".join(str(row["query"] or "").split()).strip()
            key = _country_query_key(query)
            if not key:
                continue

            source = str(row["source"] or "custom")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO shared_country_queries(
                    country_code, query, query_key,
                    enabled, source, sort_order, created_at, updated_at
                ) VALUES(?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    code,
                    query[:160],
                    key[:180],
                    source[:120],
                    int(row["sort_order"] or 0),
                    now,
                    now,
                ),
            )
            if cursor.rowcount > 0:
                migrated += 1

        connection.execute(
            """
            INSERT OR REPLACE INTO ui_state(name, value)
            VALUES('v71_shared_country_queries_migrated', ?)
            """,
            (str(migrated),),
        )

    ensure_shared_country_search_rotation_schema()
    connection.commit()


def ensure_shared_country_query_defaults(country_code: str) -> None:
    code = str(country_code).upper()
    profile = smart_country_profile(code)
    if profile is None:
        return

    existing = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM shared_country_queries
        WHERE country_code=?
        """,
        (code,),
    ).fetchone()

    # Если словарь уже существует, не добавляем default повторно.
    if int(existing["total"] or 0) > 0:
        return

    now = utc_now()
    for order, query in enumerate(list(profile.get("queries", []) or [])):
        normalized = " ".join(str(query).split()).strip()
        key = _country_query_key(normalized)
        if not key:
            continue

        connection.execute(
            """
            INSERT OR IGNORE INTO shared_country_queries(
                country_code, query, query_key,
                enabled, source, sort_order, created_at, updated_at
            ) VALUES(?, ?, ?, 1, 'default', ?, ?, ?)
            """,
            (
                code,
                normalized[:160],
                key[:180],
                order,
                now,
                now,
            ),
        )


def shared_country_query_rows(
    country_code: str,
) -> list[sqlite3.Row]:
    code = str(country_code).upper()
    ensure_shared_country_query_defaults(code)
    return list(
        connection.execute(
            """
            SELECT *
            FROM shared_country_queries
            WHERE country_code=?
            ORDER BY sort_order ASC, id ASC
            """,
            (code,),
        ).fetchall()
    )


def active_shared_country_queries(
    country_code: str,
) -> list[str]:
    return [
        str(row["query"])
        for row in shared_country_query_rows(country_code)
        if int(row["enabled"] or 0)
    ]


# ============================================================
# V74: ЕДИНАЯ РОТАЦИЯ ФРАЗ МЕЖДУ ВСЕМИ АККАУНТАМИ
# ============================================================

def ensure_shared_country_search_rotation_schema() -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_country_search_rotation (
            country_code TEXT PRIMARY KEY,
            cursor INTEGER NOT NULL DEFAULT 0,
            cycle INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS shared_country_search_claims (
            country_code TEXT NOT NULL,
            query_id INTEGER NOT NULL,
            cycle INTEGER NOT NULL,
            account_id INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING',
            claimed_at TEXT NOT NULL DEFAULT '',
            finished_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY(country_code, query_id, cycle)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shared_search_claims_account
        ON shared_country_search_claims(account_id, status, cycle)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_shared_search_claims_cycle
        ON shared_country_search_claims(country_code, cycle, status)
        """
    )

    now = utc_now()
    for code in SMART_COUNTRY_ORDER:
        connection.execute(
            """
            INSERT OR IGNORE INTO shared_country_search_rotation(
                country_code, cursor, cycle, updated_at
            ) VALUES(?, 0, 0, ?)
            """,
            (str(code).upper(), now),
        )

    # При запуске процесса Telegram-запросов в работе уже нет. Фразы,
    # которые занимали оборванные workers, безопасно возвращаем в очередь.
    connection.execute(
        """
        UPDATE shared_country_search_claims
        SET status='PENDING',
            account_id=0,
            claimed_at='',
            updated_at=?
        WHERE status='CLAIMED'
        """,
        (now,),
    )
    connection.commit()


def _shared_country_rotation_row(country_code: str) -> sqlite3.Row:
    code = str(country_code).upper()
    row = connection.execute(
        """
        SELECT *
        FROM shared_country_search_rotation
        WHERE country_code=?
        """,
        (code,),
    ).fetchone()
    if row is not None:
        return row

    connection.execute(
        """
        INSERT INTO shared_country_search_rotation(
            country_code, cursor, cycle, updated_at
        ) VALUES(?, 0, 0, ?)
        """,
        (code, utc_now()),
    )
    connection.commit()
    return connection.execute(
        """
        SELECT *
        FROM shared_country_search_rotation
        WHERE country_code=?
        """,
        (code,),
    ).fetchone()


def _shared_country_state_rows(
    selected: list[str],
    account_id: int,
) -> list[sqlite3.Row]:
    if not selected:
        return []

    placeholders = ",".join("?" for _ in selected)
    if account_id > 0:
        return list(
            connection.execute(
                f"""
                SELECT *
                FROM account_country_search_state
                WHERE account_id=?
                  AND enabled=1
                  AND country_code IN ({placeholders})
                ORDER BY
                    CASE WHEN last_search_at='' THEN 0 ELSE 1 END,
                    last_search_at ASC,
                    search_count ASC,
                    country_code ASC
                """,
                (account_id, *selected),
            ).fetchall()
        )

    return list(
        connection.execute(
            f"""
            SELECT *
            FROM smart_country_search_state
            WHERE enabled=1
              AND country_code IN ({placeholders})
            ORDER BY
                CASE WHEN last_search_at='' THEN 0 ELSE 1 END,
                last_search_at ASC,
                search_count ASC,
                country_code ASC
            """,
            tuple(selected),
        ).fetchall()
    )


def _shared_country_search_payload(
    query_row: sqlite3.Row,
    *,
    country_code: str,
    cursor: int,
    cycle: int,
    claimed: bool,
) -> dict[str, object]:
    code = str(country_code).upper()
    return {
        "country_code": code,
        "country_label": smart_country_label(code),
        "query": str(query_row["query"]),
        "query_id": int(query_row["id"]),
        "cursor": max(0, int(cursor)),
        "claim_cycle": max(0, int(cycle)),
        "claimed": bool(claimed),
    }


def _shared_existing_country_claim(
    account_id: int,
    selected: list[str],
    *,
    release_invalid: bool,
) -> dict[str, object] | None:
    if account_id <= 0:
        return None

    rows = connection.execute(
        """
        SELECT
            c.country_code,
            c.query_id,
            c.cycle,
            q.query,
            q.enabled,
            r.cursor AS rotation_cursor,
            r.cycle AS rotation_cycle
        FROM shared_country_search_claims AS c
        LEFT JOIN shared_country_queries AS q ON q.id=c.query_id
        LEFT JOIN shared_country_search_rotation AS r
          ON r.country_code=c.country_code
        WHERE c.account_id=?
          AND c.status='CLAIMED'
        ORDER BY c.claimed_at ASC, c.query_id ASC
        """,
        (int(account_id),),
    ).fetchall()

    selected_set = {str(code).upper() for code in selected}
    valid: sqlite3.Row | None = None
    changed = False

    for row in rows:
        code = str(row["country_code"] or "").upper()
        is_valid = (
            valid is None
            and code in selected_set
            and row["query"] is not None
            and int(row["enabled"] or 0) == 1
            and int(row["cycle"] or 0)
            == int(row["rotation_cycle"] or 0)
        )
        if is_valid:
            valid = row
            continue
        if release_invalid:
            connection.execute(
                """
                UPDATE shared_country_search_claims
                SET status='PENDING',
                    account_id=0,
                    claimed_at='',
                    updated_at=?
                WHERE country_code=?
                  AND query_id=?
                  AND cycle=?
                  AND status='CLAIMED'
                """,
                (
                    utc_now(),
                    code,
                    int(row["query_id"]),
                    int(row["cycle"] or 0),
                ),
            )
            changed = True

    if changed:
        connection.commit()

    if valid is None:
        return None

    # sqlite3.Row из JOIN не содержит id, ожидаемый общим payload.
    query_data = {
        "id": int(valid["query_id"]),
        "query": str(valid["query"]),
    }
    code = str(valid["country_code"]).upper()
    return {
        "country_code": code,
        "country_label": smart_country_label(code),
        "query": query_data["query"],
        "query_id": query_data["id"],
        "cursor": max(0, int(valid["rotation_cursor"] or 0)),
        "claim_cycle": max(0, int(valid["cycle"] or 0)),
        "claimed": True,
    }


def _shared_country_candidate(
    country_code: str,
    account_id: int,
    *,
    claim: bool,
) -> dict[str, object] | None:
    code = str(country_code).upper()
    query_rows = [
        row
        for row in shared_country_query_rows(code)
        if int(row["enabled"] or 0) == 1
    ]
    if not query_rows:
        return None

    rotation = _shared_country_rotation_row(code)
    cursor = max(0, int(rotation["cursor"] or 0)) % len(query_rows)
    cycle = max(0, int(rotation["cycle"] or 0))

    claim_rows = connection.execute(
        """
        SELECT query_id, status
        FROM shared_country_search_claims
        WHERE country_code=? AND cycle=?
        """,
        (code, cycle),
    ).fetchall()
    statuses = {
        int(row["query_id"]): str(row["status"] or "PENDING")
        for row in claim_rows
    }

    ordered_indexes = list(range(cursor, len(query_rows))) + list(range(0, cursor))
    available_index: int | None = None
    for index in ordered_indexes:
        status = statuses.get(int(query_rows[index]["id"]), "PENDING")
        if status not in {"CLAIMED", "DONE"}:
            available_index = index
            break

    if available_index is None:
        enabled_ids = {int(row["id"]) for row in query_rows}
        has_claimed = any(
            query_id in enabled_ids and status == "CLAIMED"
            for query_id, status in statuses.items()
        )
        if has_claimed:
            return None

        # Все включённые фразы успешно пройдены. Только теперь начинается
        # следующий круг, поэтому внутри круга повторов между аккаунтами нет.
        cycle += 1
        connection.execute(
            """
            UPDATE shared_country_search_rotation
            SET cycle=?, updated_at=?
            WHERE country_code=?
            """,
            (cycle, utc_now(), code),
        )
        connection.execute(
            """
            DELETE FROM shared_country_search_claims
            WHERE country_code=? AND cycle < ?
            """,
            (code, max(0, cycle - 1)),
        )
        connection.commit()
        available_index = cursor

    query_row = query_rows[available_index]
    if claim:
        now = utc_now()
        connection.execute(
            """
            INSERT INTO shared_country_search_claims(
                country_code, query_id, cycle, account_id, status,
                claimed_at, finished_at, updated_at
            ) VALUES(?, ?, ?, ?, 'CLAIMED', ?, '', ?)
            ON CONFLICT(country_code, query_id, cycle) DO UPDATE SET
                account_id=excluded.account_id,
                status='CLAIMED',
                claimed_at=excluded.claimed_at,
                finished_at='',
                updated_at=excluded.updated_at
            """,
            (
                code,
                int(query_row["id"]),
                cycle,
                max(0, int(account_id)),
                now,
                now,
            ),
        )
        next_cursor = (available_index + 1) % len(query_rows)
        connection.execute(
            """
            UPDATE shared_country_search_rotation
            SET cursor=?, updated_at=?
            WHERE country_code=?
            """,
            (next_cursor, now, code),
        )
        connection.commit()
    else:
        next_cursor = cursor

    return _shared_country_search_payload(
        query_row,
        country_code=code,
        cursor=next_cursor,
        cycle=cycle,
        claimed=claim,
    )


def smart_next_country_search() -> dict[str, object] | None:
    """Показывает следующую общую фразу, но не занимает её."""
    selected = smart_selected_country_codes()
    if not selected:
        return None

    account_id = current_account_id()
    existing = _shared_existing_country_claim(
        account_id,
        selected,
        release_invalid=False,
    )
    if existing is not None:
        return existing

    for state in _shared_country_state_rows(selected, account_id):
        candidate = _shared_country_candidate(
            str(state["country_code"]),
            account_id,
            claim=False,
        )
        if candidate is not None:
            return candidate
    return None


def smart_claim_next_country_search() -> dict[str, object] | None:
    """Атомарно резервирует одну свободную фразу за текущим аккаунтом."""
    selected = smart_selected_country_codes()
    if not selected:
        return None

    account_id = current_account_id()
    existing = _shared_existing_country_claim(
        account_id,
        selected,
        release_invalid=True,
    )
    if existing is not None:
        return existing

    for state in _shared_country_state_rows(selected, account_id):
        candidate = _shared_country_candidate(
            str(state["country_code"]),
            account_id,
            claim=True,
        )
        if candidate is not None:
            return candidate
    return None


def smart_finish_country_search_claim(
    candidate: dict[str, object] | None,
    *,
    success: bool,
) -> None:
    if not candidate or not candidate.get("query_id"):
        return

    code = str(candidate.get("country_code", "")).upper()
    query_id = int(candidate.get("query_id", 0) or 0)
    cycle = int(candidate.get("claim_cycle", 0) or 0)
    account_id = current_account_id()
    now = utc_now()

    if success:
        connection.execute(
            """
            UPDATE shared_country_search_claims
            SET status='DONE', finished_at=?, updated_at=?
            WHERE country_code=?
              AND query_id=?
              AND cycle=?
              AND account_id=?
              AND status='CLAIMED'
            """,
            (now, now, code, query_id, cycle, account_id),
        )
    else:
        connection.execute(
            """
            UPDATE shared_country_search_claims
            SET status='PENDING',
                account_id=0,
                claimed_at='',
                updated_at=?
            WHERE country_code=?
              AND query_id=?
              AND cycle=?
              AND account_id=?
              AND status='CLAIMED'
            """,
            (now, code, query_id, cycle, account_id),
        )
    connection.commit()


def release_shared_country_search_claims(account_ids: list[int]) -> int:
    clean_ids = sorted({int(value) for value in account_ids if int(value) > 0})
    if not clean_ids:
        return 0

    placeholders = ",".join("?" for _ in clean_ids)
    cursor = connection.execute(
        f"""
        UPDATE shared_country_search_claims
        SET status='PENDING',
            account_id=0,
            claimed_at='',
            updated_at=?
        WHERE status='CLAIMED'
          AND account_id IN ({placeholders})
        """,
        (utc_now(), *clean_ids),
    )
    connection.commit()
    return max(0, int(cursor.rowcount or 0))


def smart_update_country_after_run(
    country_code: str,
    *,
    result_count: int,
    new_groups: int,
) -> None:
    """Обновляет статистику; общая позиция уже сдвинута при резервировании."""
    code = str(country_code).upper()
    account_id = current_account_id()
    rotation = _shared_country_rotation_row(code)
    shared_cursor = max(0, int(rotation["cursor"] or 0))
    result_count = max(0, int(result_count))
    new_groups = max(0, int(new_groups))
    now = utc_now()
    params = (
        shared_cursor,
        result_count,
        new_groups,
        result_count,
        new_groups,
        now,
        now,
    )

    connection.execute(
        """
        UPDATE smart_country_search_state
        SET cursor=?,
            search_count=search_count+1,
            result_count=result_count+?,
            new_groups=new_groups+?,
            last_result_count=?,
            last_new_groups=?,
            last_search_at=?,
            updated_at=?
        WHERE country_code=?
        """,
        (*params, code),
    )
    if account_id > 0:
        connection.execute(
            """
            UPDATE account_country_search_state
            SET cursor=?,
                search_count=search_count+1,
                result_count=result_count+?,
                new_groups=new_groups+?,
                last_result_count=?,
                last_new_groups=?,
                last_search_at=?,
                updated_at=?
            WHERE account_id=? AND country_code=?
            """,
            (*params, account_id, code),
        )
    connection.commit()


# ------------------------------------------------------------
# Compatibility overrides.
#
# Старый код продолжает вызывать account_country_query_*,
# но account_id больше НЕ определяет набор фраз.
# Он нужен только для выбранных стран и отдельной статистики.
# ------------------------------------------------------------



def account_country_query_rows(
    account_id: int,
    country_code: str,
) -> list[sqlite3.Row]:
    return shared_country_query_rows(country_code)


def active_account_country_queries(
    account_id: int,
    country_code: str,
) -> list[str]:
    return active_shared_country_queries(country_code)


def account_country_query_stats(
    account_id: int,
    country_code: str,
) -> tuple[int, int]:
    rows = shared_country_query_rows(country_code)
    return (
        len(rows),
        sum(1 for row in rows if int(row["enabled"] or 0)),
    )


def add_account_country_query(
    account_id: int,
    country_code: str,
    query: str,
) -> tuple[bool, str]:
    code = str(country_code).upper()

    if code not in SMART_COUNTRY_PROFILES:
        return False, "Неизвестная страна"

    normalized = " ".join((query or "").split()).strip()
    key = _country_query_key(normalized)

    if len(normalized) < 3 or len(normalized) > 160 or not key:
        return False, "Фраза должна содержать от 3 до 160 символов"

    ensure_shared_country_query_defaults(code)

    existing = connection.execute(
        """
        SELECT id
        FROM shared_country_queries
        WHERE country_code=?
          AND query_key=?
        """,
        (code, key),
    ).fetchone()

    if existing is not None:
        return False, "Такая поисковая фраза уже есть в общем словаре страны"

    max_order = connection.execute(
        """
        SELECT COALESCE(MAX(sort_order), 0) AS value
        FROM shared_country_queries
        WHERE country_code=?
        """,
        (code,),
    ).fetchone()

    now = utc_now()
    connection.execute(
        """
        INSERT INTO shared_country_queries(
            country_code, query, query_key,
            enabled, source, sort_order, created_at, updated_at
        ) VALUES(?, ?, ?, 1, 'custom', ?, ?, ?)
        """,
        (
            code,
            normalized,
            key,
            int(max_order["value"] or 0) + 1,
            now,
            now,
        ),
    )
    connection.commit()

    return True, normalized


def toggle_account_country_query(
    account_id: int,
    query_id: int,
) -> bool | None:
    row = connection.execute(
        """
        SELECT enabled
        FROM shared_country_queries
        WHERE id=?
        """,
        (int(query_id),),
    ).fetchone()

    if row is None:
        return None

    value = 0 if int(row["enabled"] or 0) else 1
    connection.execute(
        """
        UPDATE shared_country_queries
        SET enabled=?, updated_at=?
        WHERE id=?
        """,
        (
            value,
            utc_now(),
            int(query_id),
        ),
    )
    connection.commit()
    return bool(value)


def delete_account_country_query(
    account_id: int,
    query_id: int,
) -> bool:
    cursor = connection.execute(
        """
        DELETE FROM shared_country_queries
        WHERE id=?
          AND source <> 'default'
        """,
        (int(query_id),),
    )
    connection.commit()
    return cursor.rowcount > 0


def reset_account_country_queries(
    account_id: int,
    country_code: str,
) -> int:
    code = str(country_code).upper()

    connection.execute(
        """
        DELETE FROM shared_country_queries
        WHERE country_code=?
        """,
        (code,),
    )
    connection.commit()

    ensure_shared_country_query_defaults(code)
    connection.commit()

    return len(shared_country_query_rows(code))


# ------------------------------------------------------------
# TXT import becomes GLOBAL for selected country.
# ------------------------------------------------------------

def bulk_import_account_country_queries(
    account_id: int,
    country_code: str,
    queries: list[str],
    *,
    filename: str = "",
) -> dict[str, int]:
    code = str(country_code).upper()

    if code not in SMART_COUNTRY_PROFILES:
        raise ValueError("Неизвестная страна")

    # account_id оставлен в API только для совместимости Web Panel.
    if int(account_id) > 0 and web_account_row(int(account_id)) is None:
        raise ValueError("Аккаунт не найден")

    ensure_shared_country_query_defaults(code)

    existing_rows = connection.execute(
        """
        SELECT query_key
        FROM shared_country_queries
        WHERE country_code=?
        """,
        (code,),
    ).fetchall()

    existing = {
        str(row["query_key"])
        for row in existing_rows
    }

    order_row = connection.execute(
        """
        SELECT COALESCE(MAX(sort_order), 0) AS value
        FROM shared_country_queries
        WHERE country_code=?
        """,
        (code,),
    ).fetchone()

    sort_order = int(order_row["value"] or 0)
    clean_filename = Path(
        str(filename or "queries.txt")
    ).name[:80]
    source = f"file:{clean_filename}"[:120]
    now = utc_now()

    added = 0
    duplicates = 0

    for query in queries[:SEARCH_QUERY_IMPORT_MAX_ITEMS]:
        normalized = " ".join(str(query).split()).strip()
        key = _country_query_key(normalized)

        if not key or key in existing:
            duplicates += 1
            continue

        sort_order += 1
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO shared_country_queries(
                country_code, query, query_key,
                enabled, source, sort_order, created_at, updated_at
            ) VALUES(?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                code,
                normalized[:160],
                key[:180],
                source,
                sort_order,
                now,
                now,
            ),
        )

        if cursor.rowcount > 0:
            added += 1
            existing.add(key)
        else:
            duplicates += 1

    connection.commit()

    total_row = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM shared_country_queries
        WHERE country_code=?
        """,
        (code,),
    ).fetchone()

    return {
        "added": added,
        "duplicates": duplicates,
        "total_after": int(total_row["total"] or 0),
    }



# ============================================================
# V73: РАСШИРЕННОЕ ОБНАРУЖЕНИЕ И ЧЕСТНАЯ СТАТИСТИКА ПОИСКА
# ============================================================

def ensure_v73_search_discovery_schema() -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS group_country_hits (
            group_id INTEGER NOT NULL,
            country_code TEXT NOT NULL,
            first_account_id INTEGER NOT NULL DEFAULT 0,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (group_id, country_code)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_group_country_hits_country
        ON group_country_hits(country_code, group_id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS account_search_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            country_code TEXT NOT NULL DEFAULT '',
            query TEXT NOT NULL,
            telegram_hits INTEGER NOT NULL DEFAULT 0,
            contacts_requests INTEGER NOT NULL DEFAULT 0,
            contacts_raw INTEGER NOT NULL DEFAULT 0,
            message_requests INTEGER NOT NULL DEFAULT 0,
            message_hits INTEGER NOT NULL DEFAULT 0,
            discovery_sources INTEGER NOT NULL DEFAULT 0,
            source_messages_scanned INTEGER NOT NULL DEFAULT 0,
            linked_usernames INTEGER NOT NULL DEFAULT 0,
            link_usernames_checked INTEGER NOT NULL DEFAULT 0,
            rejected_link_entities INTEGER NOT NULL DEFAULT 0,
            resolved_link_groups INTEGER NOT NULL DEFAULT 0,
            unique_candidates INTEGER NOT NULL DEFAULT 0,
            duplicate_candidates INTEGER NOT NULL DEFAULT 0,
            catalog_matches INTEGER NOT NULL DEFAULT 0,
            accepted_total INTEGER NOT NULL DEFAULT 0,
            rejected_total INTEGER NOT NULL DEFAULT 0,
            rejected_not_group INTEGER NOT NULL DEFAULT 0,
            rejected_not_public INTEGER NOT NULL DEFAULT 0,
            rejected_flagged INTEGER NOT NULL DEFAULT 0,
            skipped_active INTEGER NOT NULL DEFAULT 0,
            skipped_catalog INTEGER NOT NULL DEFAULT 0,
            rejected_irrelevant INTEGER NOT NULL DEFAULT 0,
            rejected_quality INTEGER NOT NULL DEFAULT 0,
            accepted_telegram INTEGER NOT NULL DEFAULT 0,
            global_new INTEGER NOT NULL DEFAULT 0,
            country_new INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    search_run_columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(account_search_runs)"
        ).fetchall()
    }
    search_run_additions = {
        "discovery_sources": "INTEGER NOT NULL DEFAULT 0",
        "source_messages_scanned": "INTEGER NOT NULL DEFAULT 0",
        "linked_usernames": "INTEGER NOT NULL DEFAULT 0",
        "link_usernames_checked": "INTEGER NOT NULL DEFAULT 0",
        "rejected_link_entities": "INTEGER NOT NULL DEFAULT 0",
        "resolved_link_groups": "INTEGER NOT NULL DEFAULT 0",
        "accepted_telegram": "INTEGER NOT NULL DEFAULT 0",
    }
    for column_name, column_sql in search_run_additions.items():
        if column_name not in search_run_columns:
            connection.execute(
                f"ALTER TABLE account_search_runs "
                f"ADD COLUMN {column_name} {column_sql}"
            )

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS search_source_scans (
            account_id INTEGER NOT NULL DEFAULT 0,
            source_telegram_id INTEGER NOT NULL,
            country_code TEXT NOT NULL DEFAULT '',
            source_username TEXT NOT NULL DEFAULT '',
            last_query TEXT NOT NULL DEFAULT '',
            scan_count INTEGER NOT NULL DEFAULT 0,
            links_found INTEGER NOT NULL DEFAULT 0,
            last_scanned_at TEXT NOT NULL,
            PRIMARY KEY(account_id, source_telegram_id, country_code)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_search_source_scans_last
        ON search_source_scans(account_id, country_code, last_scanned_at)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_search_runs_latest
        ON account_search_runs(account_id, id DESC)
        """
    )

    # Старые данные не теряются: первоначальная страна каждой группы
    # становится первой записью в таблице многих-к-многим.
    now = utc_now()
    connection.execute(
        """
        INSERT OR IGNORE INTO group_country_hits(
            group_id, country_code, first_account_id,
            first_seen_at, last_seen_at, hit_count
        )
        SELECT id, upper(country_code), 0, created_at, ?, 1
        FROM groups
        WHERE COALESCE(country_code, '') <> ''
        """,
        (now,),
    )
    connection.commit()


def record_group_country_hit(
    group_id: int,
    country_code: str,
    *,
    account_id: int = 0,
) -> bool:
    """Запоминает принадлежность группе стране; True = впервые для страны."""
    code = str(country_code).upper().strip()[:8]
    if not code:
        return False

    existing = connection.execute(
        """
        SELECT 1
        FROM group_country_hits
        WHERE group_id=? AND country_code=?
        """,
        (int(group_id), code),
    ).fetchone()
    now = utc_now()
    if existing is None:
        connection.execute(
            """
            INSERT INTO group_country_hits(
                group_id, country_code, first_account_id,
                first_seen_at, last_seen_at, hit_count
            ) VALUES(?,?,?,?,?,1)
            """,
            (int(group_id), code, max(0, int(account_id)), now, now),
        )
        inserted = True
    else:
        connection.execute(
            """
            UPDATE group_country_hits
            SET last_seen_at=?, hit_count=hit_count+1
            WHERE group_id=? AND country_code=?
            """,
            (now, int(group_id), code),
        )
        inserted = False
    connection.commit()
    return inserted


def record_search_run(
    account_id: int,
    country_code: str,
    query: str,
    diagnostics: SearchDiagnostics,
) -> None:
    values = diagnostics.as_dict()
    columns = (
        "telegram_hits", "contacts_requests", "contacts_raw",
        "message_requests", "message_hits", "discovery_sources",
        "source_messages_scanned", "linked_usernames",
        "link_usernames_checked", "rejected_link_entities",
        "resolved_link_groups", "unique_candidates",
        "duplicate_candidates", "catalog_matches", "accepted_total",
        "rejected_total", "rejected_not_group", "rejected_not_public",
        "rejected_flagged", "skipped_active", "skipped_catalog",
        "rejected_irrelevant", "rejected_quality", "accepted_telegram",
        "global_new",
        "country_new",
    )
    connection.execute(
        f"""
        INSERT INTO account_search_runs(
            account_id, country_code, query, {', '.join(columns)}, created_at
        ) VALUES(?,?,?,{','.join('?' for _ in columns)},?)
        """,
        (
            max(0, int(account_id)),
            str(country_code).upper()[:8],
            str(query)[:180],
            *(int(values[name]) for name in columns),
            utc_now(),
        ),
    )
    # Для диагностики достаточно последних 300 циклов на аккаунт.
    connection.execute(
        """
        DELETE FROM account_search_runs
        WHERE account_id=?
          AND id NOT IN (
              SELECT id FROM account_search_runs
              WHERE account_id=?
              ORDER BY id DESC
              LIMIT 300
          )
        """,
        (max(0, int(account_id)), max(0, int(account_id))),
    )
    connection.commit()


def latest_search_run(account_id: int) -> dict[str, object] | None:
    row = connection.execute(
        """
        SELECT * FROM account_search_runs
        WHERE account_id=?
        ORDER BY id DESC
        LIMIT 1
        """,
        (max(0, int(account_id)),),
    ).fetchone()
    if row is None:
        return None

    result: dict[str, object] = dict(row)
    unique_candidates = max(0, int(row["unique_candidates"] or 0))
    accepted_telegram = max(0, int(row["accepted_telegram"] or 0))
    skipped_active = max(0, int(row["skipped_active"] or 0))
    skipped_catalog = max(0, int(row["skipped_catalog"] or 0))
    global_new = max(0, int(row["global_new"] or 0))
    filtered_candidates = max(
        0,
        unique_candidates
        - skipped_active
        - skipped_catalog
        - accepted_telegram,
    )
    result["filtered_candidates"] = filtered_candidates
    result["known_candidates"] = max(
        0,
        unique_candidates - filtered_candidates - global_new,
    )
    return result


# ============================================================
# V72: БЕЗОПАСНОЕ СОСТОЯНИЕ TELEGRAM-СЕССИЙ
# ============================================================

def ensure_v72_session_state_schema() -> None:
    # Эта миграция должна работать и после промежуточной сборки, где
    # колонка события называлась event_type. Ничего не удаляем и не
    # пересоздаём: добавляем актуальную event и переносим старые значения.
    ensure_recovery_schema()
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS account_session_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            event TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )

    columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(account_session_events)"
        ).fetchall()
    }
    if "event" not in columns:
        connection.execute(
            """
            ALTER TABLE account_session_events
            ADD COLUMN event TEXT NOT NULL DEFAULT ''
            """
        )
        columns.add("event")
    if "event_type" in columns:
        connection.execute(
            """
            UPDATE account_session_events
            SET event=event_type
            WHERE event='' AND event_type<>''
            """
        )

    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_account_session_events
        ON account_session_events(account_id, id DESC)
        """
    )
    connection.commit()


def account_session_event(
    account_id: int,
    event: str,
    details: str = "",
) -> None:
    event_value = str(event)[:80]
    detail_value = str(details)[:1000]
    created_at = utc_now()
    columns = {
        str(row[1])
        for row in connection.execute(
            "PRAGMA table_info(account_session_events)"
        ).fetchall()
    }

    if "event_type" in columns:
        connection.execute(
            """
            INSERT INTO account_session_events(
                account_id,event,event_type,details,created_at
            ) VALUES(?,?,?,?,?)
            """,
            (
                int(account_id),
                event_value,
                event_value,
                detail_value,
                created_at,
            ),
        )
    else:
        connection.execute(
            """
            INSERT INTO account_session_events(
                account_id,event,details,created_at
            ) VALUES(?,?,?,?)
            """,
            (
                int(account_id),
                event_value,
                detail_value,
                created_at,
            ),
        )
    connection.commit()


def is_session_revoked_error(error: Exception) -> bool:
    name = type(error).__name__
    if name in {
        "AuthKeyUnregisteredError",
        "AuthKeyDuplicatedError",
        "SessionRevokedError",
    }:
        return True

    value = str(error).upper()
    return any(
        marker in value
        for marker in (
            "AUTH_KEY_UNREGISTERED",
            "AUTH_KEY_DUPLICATED",
            "SESSION_REVOKED",
            "AUTHORIZATION HAS BEEN INVALIDATED",
            "USER TERMINATING ALL SESSIONS",
        )
    )


def _authorization_snapshot_from_list(
    response: object,
) -> dict[str, object]:
    result: dict[str, object] = {
        "found_current": False,
        "unconfirmed": False,
        "hash": 0,
        "app_name": "",
        "app_version": "",
        "device_model": "",
        "platform": "",
        "system_version": "",
    }

    for authorization in list(
        getattr(response, "authorizations", []) or []
    ):
        if not bool(getattr(authorization, "current", False)):
            continue

        result.update(
            {
                "found_current": True,
                "unconfirmed": bool(
                    getattr(authorization, "unconfirmed", False)
                ),
                "hash": int(
                    getattr(authorization, "hash", 0) or 0
                ),
                "app_name": str(
                    getattr(authorization, "app_name", "") or ""
                ),
                "app_version": str(
                    getattr(authorization, "app_version", "") or ""
                ),
                "device_model": str(
                    getattr(authorization, "device_model", "") or ""
                ),
                "platform": str(
                    getattr(authorization, "platform", "") or ""
                ),
                "system_version": str(
                    getattr(authorization, "system_version", "") or ""
                ),
            }
        )
        break

    return result


def mark_account_auth_required_state(
    account_id: int,
    reason: str,
) -> None:
    """Сессия не подтверждена, но аккаунт НЕ считается потерянным.

    Критически важно: account_group_state вообще не меняется.
    FOLDERED остаются FOLDERED, пока пользователь явно не подтвердит
    «Аккаунт потерян».
    """

    account_id = int(account_id)
    now = utc_now()

    # Если статус меняется из внешней проверки, работающий worker тоже
    # должен получить сигнал остановки. Состояния групп при этом не меняем.
    account_stop_event(account_id).set()
    pause_requested.event_for(account_id).set()
    link_discovery_stop_requested.event_for(account_id).set()

    connection.execute(
        """
        UPDATE web_accounts
        SET account_state='AUTH_REQUIRED',
            enabled=0,
            lost_at='',
            last_stopped_at=?,
            last_reconcile_note=?,
            updated_at=?
        WHERE id=?
        """,
        (
            now,
            str(reason)[:900],
            now,
            account_id,
        ),
    )
    connection.commit()
    account_session_event(
        account_id,
        "AUTH_REQUIRED",
        reason,
    )


def restore_account_lost_history(
    account_id: int,
) -> int:
    """Возвращает историю, если LOST оказался ложным и session жива."""

    account_id = int(account_id)
    rows = connection.execute(
        """
        SELECT group_id, previous_status
        FROM account_group_state
        WHERE account_id=?
          AND status='ACCOUNT_LOST'
        """,
        (account_id,),
    ).fetchall()

    restored = 0
    now = utc_now()

    allowed = {
        "FOLDERED",
        "JOINED_NO_FOLDER",
        "WAITING_APPROVAL",
        "JOINING",
    }

    for row in rows:
        previous = str(row["previous_status"] or "")
        status = previous if previous in allowed else "FOUND"

        # За время LOST группа могла быть закреплена за другим аккаунтом.
        # В этом случае сохраняем запись как кандидат, но не создаём второе
        # активное/завершённое закрепление.
        if status in GLOBAL_CLAIM_HELD_STATUSES and not claim_group_for_account(
            int(row["group_id"]),
            account_id,
            commit=False,
        ):
            status = "FOUND"

        connection.execute(
            """
            UPDATE account_group_state
            SET status=?,
                reason='Восстановлено после успешной проверки Telegram-сессии',
                lost_at='',
                updated_at=?
            WHERE account_id=? AND group_id=?
            """,
            (
                status,
                now,
                account_id,
                int(row["group_id"]),
            ),
        )
        restored += 1

    release_stale_global_group_claims(commit=False)
    connection.commit()
    return restored


# ------------------------------------------------------------
# V75 login: после sign_in не открываем тот же auth key вторым
# TelegramClient. Состояние новой authorization проверяется read-only
# запросом на уже существующем соединении, затем session сохраняется и
# соединение закрывается ровно один раз.
# ------------------------------------------------------------

async def _web_finalize_login(
    token: str,
    flow: dict[str, object],
) -> dict[str, object]:
    client = flow["client"]
    if not isinstance(client, TelegramClient):
        raise RuntimeError("Сессия авторизации повреждена")
    session_path = str(flow.get("session_path", "") or "")
    completed = False

    try:
        account = await client.get_me()
        if account is None:
            raise RuntimeError("Telegram не вернул данные аккаунта")

        phone = str(flow["phone"])
        name = str(flow["name"] or "").strip()
        telegram_user_id = int(getattr(account, "id", 0) or 0)
        username = str(getattr(account, "username", "") or "")
        first = str(getattr(account, "first_name", "") or "")
        last = str(getattr(account, "last_name", "") or "")
        display = " ".join(
            part for part in (first, last) if part
        ).strip()

        if telegram_user_id <= 0:
            raise RuntimeError("Telegram вернул некорректный ID аккаунта")

        duplicate = connection.execute(
            """
            SELECT id
            FROM web_accounts
            WHERE telegram_user_id=?
              AND COALESCE(deleted_at,'')=''
            LIMIT 1
            """,
            (telegram_user_id,),
        ).fetchone()

        if duplicate is not None:
            raise RuntimeError(
                "Этот Telegram-аккаунт уже существует в панели"
            )

        auth_snapshot: dict[str, object] = {
            "found_current": False,
            "unconfirmed": False,
        }
        auth_error = ""

        try:
            response = await client(
                tg_functions.account.GetAuthorizationsRequest()
            )
            auth_snapshot = _authorization_snapshot_from_list(
                response
            )
        except Exception as error:
            auth_error = str(error)
            logger.warning(
                "Не удалось проверить current authorization после login: %s",
                error,
            )

        # Явно сохраняем SQLiteSession на том же соединении. Второй
        # TelegramClient для проверки этого auth key не создаётся.
        try:
            client.session.save()
        except Exception as error:
            raise RuntimeError(
                f"Не удалось сохранить новую Telegram-session: {error}"
            ) from error

        current_found = bool(
            auth_snapshot.get("found_current", False)
        )
        current_unconfirmed = bool(
            auth_snapshot.get("unconfirmed", False)
        )
        needs_confirmation = (
            bool(auth_error)
            or not current_found
            or current_unconfirmed
        )

        if auth_error:
            auth_note = (
                "Session сохранена, но Telegram не дал проверить current "
                f"authorization: {auth_error}"
            )
            login_event = "LOGIN_VERIFY_ERROR"
        elif not current_found:
            auth_note = (
                "Session сохранена, но Telegram не вернул current "
                "authorization. Перед запуском нужна повторная проверка."
            )
            login_event = "LOGIN_VERIFY_ERROR"
        elif current_unconfirmed:
            auth_note = (
                "Telegram пометил новую authorization как UNCONFIRMED. "
                "Worker заблокирован до подтверждения session."
            )
            login_event = "LOGIN_UNCONFIRMED"
        else:
            auth_note = (
                "Telegram current authorization подтверждена после login"
            )
            login_event = "LOGIN_VERIFIED"

        cursor = connection.execute(
            """
            INSERT INTO web_accounts (
                name, phone, session_path, is_primary, enabled,
                telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at,
                account_state, lost_at, last_reconcile_note
            ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                name or display or _mask_phone(phone),
                phone,
                session_path,
                0 if needs_confirmation else 1,
                telegram_user_id,
                username,
                display,
                utc_now(),
                utc_now(),
                "AUTH_REQUIRED" if needs_confirmation else "READY",
                auth_note,
            ),
        )
        connection.commit()

        account_id = int(cursor.lastrowid)
        # Основная запись и session уже сохранены. Ошибка вторичного журнала
        # не должна превращать успешно добавленный аккаунт в невидимый orphan.
        completed = True
        post_setup_warning = ""
        try:
            ensure_web_account_profile(account_id)
            account_session_event(
                account_id,
                login_event,
                (
                    f"{auth_note}; "
                    f"app={auth_snapshot.get('app_name', '')}; "
                    f"version={auth_snapshot.get('app_version', '')}; "
                    f"device={auth_snapshot.get('device_model', '')}; "
                    f"platform={auth_snapshot.get('platform', '')}; "
                    f"current_hash={auth_snapshot.get('hash', 0)}"
                ),
            )
        except Exception as error:
            post_setup_warning = (
                "Аккаунт добавлен, но не удалось записать часть "
                f"диагностики: {error}"
            )
            logger.exception(
                "Аккаунт #%s добавлен с неполной диагностикой",
                account_id,
            )

        return {
            "id": account_id,
            "name": name or display or _mask_phone(phone),
            "phone": _mask_phone(phone),
            "username": username,
            "authorization_unconfirmed": needs_confirmation,
            "message": auth_note,
            "warning": post_setup_warning,
        }

    except Exception:
        if not completed:
            connection.rollback()
        raise

    finally:
        try:
            await client.disconnect()
        except Exception:
            logger.debug(
                "Не удалось закрыть login client",
                exc_info=True,
            )
        if not completed:
            release_session_file_lock(session_path)
            try:
                archive_session_files(
                    session_path,
                    label="login_finalize_failed",
                )
            except Exception:
                logger.exception(
                    "Не удалось архивировать session неудачного login"
                )
        web_login_flows.pop(token, None)


# ------------------------------------------------------------
# Перезапуск worker больше НИКОГДА не переводит аккаунт в LOST
# автоматически. Не подтверждённая session -> AUTH_REQUIRED.
# Только кнопка «Потерян» освобождает группы.
# ------------------------------------------------------------

async def _web_start_account_worker_unlocked(
    account_id: int,
) -> tuple[bool, str]:
    account_id = int(account_id)

    if account_worker_running(account_id):
        return False, "Аккаунт уже работает."

    row = web_account_row(account_id)
    if row is None:
        return False, "Аккаунт не найден."

    ensure_web_account_profile(account_id)

    stop = account_stop_event(account_id)
    stop.clear()
    pause_requested.event_for(account_id).clear()
    link_discovery_stop_requested.event_for(account_id).clear()

    try:
        client = await web_get_account_client(account_id)

    except Exception as error:
        value = str(error)

        if (
            is_session_loss_error(error)
            or "больше не авторизована" in value.casefold()
        ):
            revoked = is_session_revoked_error(error)
            mark_account_auth_required_state(
                account_id,
                (
                    f"SESSION_REVOKED: {error}"
                    if revoked
                    else f"Session не подтверждена при запуске: {error}"
                ),
            )
            if revoked:
                return False, (
                    "Telegram сообщает, что эта session отозвана. "
                    "Аккаунт переведён в «требует проверки», но его группы "
                    "НЕ освобождены. Для восстановления нужен новый вход."
                )
            return False, (
                "Telegram-сессия не подтверждена. "
                "Аккаунт НЕ помечен потерянным и его группы НЕ освобождены. "
                "Нажми «Проверить сессию» или вручную «Потерян», "
                "если доступа к аккаунту действительно больше нет."
            )

        account_session_event(
            account_id,
            "START_ERROR",
            str(error),
        )
        return False, f"Не удалось подключить: {error}"

    # До запуска worker проверяем server-side состояние именно текущей
    # authorization. UNCONFIRMED session не должна выполнять поиск,
    # индексацию или работу с папками.
    try:
        authorization_response = await client(
            tg_functions.account.GetAuthorizationsRequest()
        )
        authorization_snapshot = _authorization_snapshot_from_list(
            authorization_response
        )
    except Exception as error:
        account_session_event(
            account_id,
            "START_VERIFY_ERROR",
            str(error),
        )
        if is_session_loss_error(error):
            mark_account_auth_required_state(
                account_id,
                f"Session отозвана при проверке перед запуском: {error}",
            )
        await web_release_temporary_account_client(account_id)
        return False, (
            "Не удалось подтвердить состояние Telegram-session. "
            "Worker не запущен, группы аккаунта не изменены. "
            f"Ошибка: {error}"
        )

    if not bool(authorization_snapshot.get("found_current", False)):
        mark_account_auth_required_state(
            account_id,
            "Telegram не вернул current authorization перед запуском",
        )
        await web_release_temporary_account_client(account_id)
        return False, (
            "Telegram не подтвердил текущую session. Worker не запущен, "
            "группы аккаунта сохранены."
        )

    if bool(authorization_snapshot.get("unconfirmed", False)):
        mark_account_auth_required_state(
            account_id,
            "Telegram current authorization всё ещё UNCONFIRMED",
        )
        await web_release_temporary_account_client(account_id)
        return False, (
            "Telegram ещё не подтвердил новую session. Worker не запущен, "
            "группы аккаунта сохранены. Повторите проверку позже."
        )

    # Если это был старый ложный LOST/AUTH_REQUIRED и session снова жива,
    # сам Start возвращает карточку в READY. ACCOUNT_LOST история
    # восстанавливается через «Проверить сессию», где мы также сверяем
    # реальные Telegram-диалоги.
    connection.execute(
        """
        UPDATE web_accounts
        SET account_state='READY',
            lost_at='',
            enabled=1,
            last_reconcile_note='Session подтверждена при запуске worker',
            last_started_at=?,
            updated_at=?
        WHERE id=?
        """,
        (
            utc_now(),
            utc_now(),
            account_id,
        ),
    )
    connection.commit()

    account_session_event(
        account_id,
        "START_OK",
        (
            "Telegram current authorization подтверждена; "
            f"app={authorization_snapshot.get('app_name', '')}; "
            f"device={authorization_snapshot.get('device_model', '')}; "
            f"current_hash={authorization_snapshot.get('hash', 0)}"
        ),
    )

    task = asyncio.create_task(
        account_smart_worker(account_id, client),
        name=f"account-worker-{account_id}",
    )
    account_worker_tasks[account_id] = task
    task.add_done_callback(
        lambda finished, aid=account_id: account_worker_done(aid, finished)
    )

    return True, "Аккаунт запущен. Telegram-сессия подтверждена."


# ------------------------------------------------------------
# Сверка может ВОССТАНОВИТЬ старый ложный LOST.
# ------------------------------------------------------------

async def reconcile_account_membership(
    account_id: int,
) -> dict[str, int]:
    account_id = int(account_id)
    temporary = not account_worker_running(account_id)
    client: TelegramClient | None = None
    folder_counts = {"total": 0, "editable": 0, "shared": 0}

    try:
        try:
            client = await web_get_account_client(account_id)
        except Exception as error:
            if (
                is_session_loss_error(error)
                or "больше не авторизована" in str(error).casefold()
            ):
                mark_account_auth_required_state(
                    account_id,
                    f"Проверка session не пройдена: {error}",
                )
                return {
                    "checked": 0,
                    "missing": 0,
                    "present": 0,
                    "lost_session": 0,
                    "auth_required": 1,
                    "restored_history": 0,
                }
            raise

        if not await client.is_user_authorized():
            mark_account_auth_required_state(
                account_id,
                "Проверка session: Telegram не подтвердил авторизацию",
            )
            return {
                "checked": 0,
                "missing": 0,
                "present": 0,
                "lost_session": 0,
                "auth_required": 1,
                "restored_history": 0,
            }

        try:
            authorization_response = await client(
                tg_functions.account.GetAuthorizationsRequest()
            )
            authorization_snapshot = _authorization_snapshot_from_list(
                authorization_response
            )
        except Exception as error:
            if is_session_loss_error(error):
                mark_account_auth_required_state(
                    account_id,
                    f"Session отозвана при сверке: {error}",
                )
                return {
                    "checked": 0,
                    "missing": 0,
                    "present": 0,
                    "lost_session": 0,
                    "auth_required": 1,
                    "restored_history": 0,
                }

            if isinstance(error, tg_errors.FloodWaitError):
                raise

            # FloodWait, таймаут и временный сетевой сбой не доказывают, что
            # authorization отозвана. Сохраняем прежний статус и все группы.
            account_session_event(
                account_id,
                "RECONCILE_VERIFY_ERROR",
                str(error),
            )
            raise RuntimeError(
                "Telegram временно не дал проверить session. "
                "Статус аккаунта и группы не изменены. "
                f"Ошибка: {error}"
            ) from error

        if (
            not bool(authorization_snapshot.get("found_current", False))
            or bool(authorization_snapshot.get("unconfirmed", False))
        ):
            mark_account_auth_required_state(
                account_id,
                "Telegram current authorization не подтверждена",
            )
            return {
                "checked": 0,
                "missing": 0,
                "present": 0,
                "lost_session": 0,
                "auth_required": 1,
                "restored_history": 0,
            }

        # «Сверить» теперь обновляет не только session и членство, но и
        # реальные папки Telegram. Это один запрос по явному действию
        # пользователя, а не постоянный опрос dashboard.
        folder_response = await client(
            tg_functions.messages.GetDialogFiltersRequest()
        )
        folder_counts = save_account_dialog_folder_snapshot(
            account_id,
            list(
                getattr(folder_response, "filters", folder_response) or []
            ),
        )

        # Если раньше сработал ложный LOST, возвращаем прежние статусы,
        # а затем НЕМЕДЛЕННО сверяем их с реальными dialogs.
        restored_history = restore_account_lost_history(account_id)

        joined_ids: set[int] = set()
        async for dialog in client.iter_dialogs(limit=None):
            entity = getattr(dialog, "entity", None)
            if isinstance(entity, tg_types.Channel):
                joined_ids.add(int(entity.id))

        rows = connection.execute(
            """
            SELECT s.group_id, s.status, g.telegram_id
            FROM account_group_state AS s
            JOIN groups AS g ON g.id=s.group_id
            WHERE s.account_id=?
              AND s.status IN ('FOLDERED','JOINED_NO_FOLDER')
            """,
            (account_id,),
        ).fetchall()

        missing = 0
        present = 0
        now = utc_now()

        for row in rows:
            telegram_id = int(row["telegram_id"])

            if telegram_id in joined_ids:
                present += 1
                continue

            missing += 1
            connection.execute(
                """
                UPDATE account_group_state
                SET previous_status=status,
                    status='MISSING_FROM_ACCOUNT',
                    reason='Группа отсутствует в реальных диалогах аккаунта',
                    lost_at=?,
                    updated_at=?
                WHERE account_id=?
                  AND group_id=?
                """,
                (
                    now,
                    now,
                    account_id,
                    int(row["group_id"]),
                ),
            )

        connection.execute(
            """
            UPDATE web_accounts
            SET account_state='READY',
                enabled=1,
                lost_at='',
                last_reconciled_at=?,
                last_reconcile_note=?,
                updated_at=?
            WHERE id=?
            """,
            (
                now,
                (
                    f"Session подтверждена. Проверено {len(rows)}, "
                    f"на месте {present}, отсутствует {missing}. "
                    f"Папок Telegram {folder_counts['total']}: "
                    f"для наполнения {folder_counts['editable']}, "
                    f"общих {folder_counts['shared']}"
                ),
                now,
                account_id,
            ),
        )
        # MISSING_FROM_ACCOUNT больше не должно блокировать эту группу для
        # другого действующего аккаунта.
        release_stale_global_group_claims(commit=False)
        connection.commit()

        account_session_event(
            account_id,
            "RECONCILE_OK",
            (
                f"restored={restored_history}; "
                f"present={present}; missing={missing}"
            ),
        )

        return {
            "checked": len(rows),
            "missing": missing,
            "present": present,
            "lost_session": 0,
            "auth_required": 0,
            "restored_history": restored_history,
            "telegram_folders": int(folder_counts["total"]),
            "editable_folders": int(folder_counts["editable"]),
            "shared_folders": int(folder_counts["shared"]),
        }

    except Exception as error:
        if is_session_loss_error(error):
            mark_account_auth_required_state(
                account_id,
                f"Telegram session error: {error}",
            )
            return {
                "checked": 0,
                "missing": 0,
                "present": 0,
                "lost_session": 0,
                "auth_required": 1,
                "restored_history": 0,
            }
        raise

    finally:
        if temporary and client is not None:
            await web_release_temporary_account_client(account_id)


async def web_api_reconcile_account(
    request: web.Request,
) -> web.Response:
    try:
        account_id = int(request.match_info["account_id"])
        result = await reconcile_account_membership(account_id)

        if result.get("auth_required"):
            message = (
                "Telegram-сессия сейчас не подтверждена. "
                "Аккаунт НЕ переведён в LOST, а его группы НЕ освобождены. "
                "Если доступ восстановится - нажми проверку снова. "
                "Если аккаунт действительно утрачен - используй «Потерян»."
            )
        else:
            restored = int(result.get("restored_history", 0) or 0)
            message = (
                f"Session подтверждена: {result['present']} групп на месте, "
                f"{result['missing']} отсутствуют. "
                f"Папок Telegram: {int(result.get('telegram_folders', 0))}; "
                f"для наполнения: {int(result.get('editable_folders', 0))}; "
                f"общих addlist: {int(result.get('shared_folders', 0))}."
            )
            if restored:
                message += (
                    f" Восстановлено старых статусов после ложного LOST: "
                    f"{restored}."
                )

        return web.json_response(
            {
                "ok": True,
                "message": message,
                **result,
            }
        )

    except tg_errors.FloodWaitError as error:
        return web.json_response(
            {
                "ok": False,
                "error": (
                    f"Telegram попросил подождать "
                    f"{int(error.seconds)} сек."
                ),
            },
            status=429,
        )

    except Exception as error:
        return web.json_response(
            {"ok": False, "error": str(error)},
            status=400,
        )


# ------------------------------------------------------------
# Worker fatal auth errors also become AUTH_REQUIRED, not LOST.
# We wrap/redefine the worker with a small exception-policy shim by
# replacing the old destructive call inside its source at module build.
# (The actual source replacement is performed in the generated file.)
# ------------------------------------------------------------


# ============================================================
# V73: SESSION GUARD — НИ ОДНОГО AUTH KEY В ДВУХ MAIN CONNECTIONS
# ============================================================


def account_client_lock(account_id: int) -> asyncio.Lock:
    account_id = int(account_id)
    lock = web_account_client_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        web_account_client_locks[account_id] = lock
    return lock


web_account_worker_start_locks: dict[int, asyncio.Lock] = {}


def account_worker_start_lock(account_id: int) -> asyncio.Lock:
    account_id = int(account_id)
    lock = web_account_worker_start_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        web_account_worker_start_locks[account_id] = lock
    return lock


def session_sqlite_path(session_path_raw: str) -> Path:
    path = Path(str(session_path_raw or ""))
    if not path.is_absolute():
        path = (BASE_DIR / path)

    if path.suffix.casefold() != ".session":
        path = Path(str(path) + ".session")

    try:
        return path.resolve()
    except OSError:
        return path


def acquire_session_file_lock(
    session_path_raw: str,
) -> CrossProcessFileLock:
    """Запрещает второму процессу открыть тот же Telethon auth key."""

    session_path = session_sqlite_path(session_path_raw)
    key = os.path.normcase(str(session_path))
    existing = session_file_locks.get(key)
    if existing is not None:
        return existing

    lock = CrossProcessFileLock(
        Path(str(session_path) + ".manager.lock"),
        f"Telegram session {session_path.name}",
    )
    lock.acquire()
    session_file_locks[key] = lock
    return lock


def release_session_file_lock(session_path_raw: str) -> None:
    session_path = session_sqlite_path(session_path_raw)
    key = os.path.normcase(str(session_path))
    lock = session_file_locks.pop(key, None)
    if lock is not None:
        lock.release()


def release_all_session_file_locks() -> None:
    for lock in list(session_file_locks.values()):
        lock.release()
    session_file_locks.clear()


def session_auth_key_fingerprint(
    session_path_raw: str,
) -> str:
    """Offline fingerprint of Telethon authorization key.

    Никакого Telegram connection здесь нет.
    """

    path = session_sqlite_path(session_path_raw)
    if not path.exists() or not path.is_file():
        return ""

    db: sqlite3.Connection | None = None
    try:
        db = sqlite3.connect(
            f"file:{path.as_posix()}?mode=ro",
            uri=True,
            timeout=2,
        )
        row = db.execute(
            """
            SELECT auth_key
            FROM sessions
            WHERE auth_key IS NOT NULL
            LIMIT 1
            """
        ).fetchone()
        if row is None or row[0] is None:
            return ""

        raw = bytes(row[0])
        if not raw:
            return ""

        return hashlib.sha256(raw).hexdigest()

    except Exception:
        logger.debug(
            "Не удалось прочитать auth_key fingerprint %s",
            path,
            exc_info=True,
        )
        return ""

    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


def duplicate_session_auth_key_owner(
    account_id: int,
    session_path_raw: str,
) -> tuple[int, str] | None:
    fingerprint = session_auth_key_fingerprint(session_path_raw)
    if not fingerprint:
        return None

    rows = connection.execute(
        """
        SELECT id, name, session_path
        FROM web_accounts
        WHERE id <> ?
          AND COALESCE(deleted_at, '') = ''
        """,
        (int(account_id),),
    ).fetchall()

    for row in rows:
        other_fp = session_auth_key_fingerprint(
            str(row["session_path"] or "")
        )
        if other_fp and other_fp == fingerprint:
            return (
                int(row["id"]),
                str(row["name"] or f"Account #{int(row['id'])}"),
            )

    return None


async def web_get_account_client(
    account_id: int,
) -> TelegramClient:
    """Single creator/connector for one account session.

    The old implementation had a race:
    two simultaneous web actions could both see no cached client and both
    open the same .session before either one saved it in the cache.
    """

    account_id = int(account_id)
    lock = account_client_lock(account_id)

    async with lock:
        client = web_account_clients.get(account_id)

        if client is not None:
            if not client.is_connected():
                await client.connect()

            if not await client.is_user_authorized():
                raise RuntimeError(
                    "Сессия аккаунта больше не авторизована"
                )

            return client

        row = web_account_row(account_id)
        if row is None:
            raise KeyError("Аккаунт не найден")

        duplicate = duplicate_session_auth_key_owner(
            account_id,
            str(row["session_path"] or ""),
        )
        if duplicate is not None:
            other_id, other_name = duplicate
            raise RuntimeError(
                "DUPLICATE_AUTH_KEY: этот .session содержит тот же "
                f"Telegram auth key, что и {other_name} (#{other_id}). "
                "Одновременно открывать такие сессии нельзя."
            )

        acquire_session_file_lock(str(row["session_path"] or ""))
        client = TelegramClient(
            str(row["session_path"]),
            API_ID,
            API_HASH,
            receive_updates=False,
        )

        try:
            await client.connect()

            if not await client.is_user_authorized():
                raise RuntimeError(
                    "Сессия аккаунта больше не авторизована"
                )

            # Cache only after successful connect + authorization check.
            web_account_clients[account_id] = client
            return client

        except Exception:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise


async def web_release_temporary_account_client(
    account_id: int,
) -> None:
    account_id = int(account_id)
    lock = account_client_lock(account_id)

    async with lock:
        # If worker became active while web request was running,
        # its cached client must remain connected.
        if account_worker_running(account_id):
            return

        client = web_account_clients.get(account_id)
        if client is None:
            return

        try:
            await client.disconnect()
        finally:
            if web_account_clients.get(account_id) is client:
                web_account_clients.pop(account_id, None)




async def web_start_account_worker(
    account_id: int,
) -> tuple[bool, str]:
    if manual_link_import_task_active(account_id):
        return False, (
            "Сейчас аккаунт импортирует и сканирует общие папки. "
            "Сначала останови или дождись завершения импорта."
        )
    async with account_worker_start_lock(account_id):
        return await _web_start_account_worker_unlocked(
            account_id
        )


# ============================================================
# ЗАПУСК
# ============================================================


async def main() -> None:
    process_instance_lock.acquire()
    web_started = False

    try:
        init_database()
        ensure_recovery_schema()
        claim_migration = ensure_global_group_claim_schema()
        logger.info(
            "Глобальные закрепления групп: создано %s, "
            "освобождено устаревших %s, снято чужих очередей %s, "
            "восстановлено прерванных JOINING %s, "
            "убрано чужих кандидатов %s",
            claim_migration["seeded"],
            claim_migration["released_stale"],
            claim_migration["normalized_pending"],
            claim_migration["recovered_joining"],
            claim_migration["removed_foreign_candidates"],
        )
        ensure_search_profile_schema()
        ensure_shared_country_query_schema()
        ensure_v73_search_discovery_schema()
        ensure_quality_settings_schema()
        ensure_v72_session_state_schema()
        ensure_v67_exact_search_pause_migration()
        ensure_v69_search_pause_setting()
        ensure_catalog_fill_schema()
        ensure_manual_link_import_schema()

        # На старте не подключается ни одна пользовательская session.
        # Все аккаунты запускаются только явной кнопкой в Web Panel.
        await start_web_panel()
        web_started = True

        logger.info("Browser-only режим запущен.")

        # Веб-сервер работает до Ctrl+C или закрытия окна.
        await asyncio.Event().wait()

    finally:
        pause_requested.set()
        link_discovery_stop_requested.set()

        for event in manual_link_import_stop_events.values():
            event.set()
        pending_import_tasks = [
            task
            for task in manual_link_import_tasks.values()
            if not task.done()
        ]
        for task in pending_import_tasks:
            task.cancel()
        if pending_import_tasks:
            await asyncio.gather(
                *pending_import_tasks,
                return_exceptions=True,
            )

        if web_started:
            try:
                await stop_web_panel()
            except Exception:
                logger.exception("Ошибка при остановке Web Panel")

        try:
            if user_client.is_connected():
                await user_client.disconnect()
        except Exception:
            logger.debug(
                "Не удалось закрыть рабочий user client",
                exc_info=True,
            )

        release_all_session_file_locks()
        try:
            db = globals().get("connection")
            if isinstance(db, sqlite3.Connection):
                checkpoint_database()
                db.close()
        finally:
            process_instance_lock.release()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Программа остановлена.")
    except Exception as error:
        logger.exception("Программа завершилась с ошибкой: %s", error)
        input("Нажмите Enter, чтобы закрыть окно...")
