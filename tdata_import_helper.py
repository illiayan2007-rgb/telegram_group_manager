from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path


def emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def safe_int(value, default=0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return int(default)


def telegram_desktop_running() -> bool:
    if sys.platform != "win32":
        return False

    try:
        result = subprocess.run(
            [
                "tasklist",
                "/FI",
                "IMAGENAME eq Telegram.exe",
                "/FO",
                "CSV",
                "/NH",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(
                subprocess,
                "CREATE_NO_WINDOW",
                0,
            ),
        )
        output = (result.stdout or "").casefold()
        return "telegram.exe" in output
    except Exception:
        # If detection itself fails, do not pretend Telegram is running.
        return False


async def load_tdesktop(path: Path, passcode: str):
    from opentele2.td import TDesktop

    tdesk = TDesktop(
        str(path),
        passcode=(passcode or None),
    )
    if not tdesk.isLoaded():
        raise RuntimeError(
            "В tdata не найден авторизованный аккаунт "
            "или формат не поддерживается"
        )
    return tdesk


def inspect_local_accounts(tdesk) -> list[dict]:
    """Read local account metadata ONLY.

    Critical v73 rule:
    do NOT create Telethon client with UseCurrentSession here.
    The source Telegram Desktop auth key is never connected during scan.
    """

    accounts = list(getattr(tdesk, "accounts", []) or [])
    main_account = getattr(tdesk, "mainAccount", None)
    main_user_id = safe_int(
        getattr(main_account, "UserId", 0)
    )

    result: list[dict] = []

    for index, account in enumerate(accounts):
        user_id = safe_int(getattr(account, "UserId", 0))
        result.append(
            {
                "index": index,
                "user_id": user_id,
                "main": bool(
                    account is main_account
                    or (
                        main_user_id > 0
                        and user_id == main_user_id
                    )
                ),
                # Phone/username are intentionally not fetched by network
                # during scan, because that would require reusing the
                # current Desktop authorization key.
                "phone": "",
                "username": "",
                "first_name": "",
                "last_name": "",
                "lookup_error": (
                    "Безопасный локальный просмотр: "
                    "номер появится после импорта"
                ),
            }
        )

    return result


async def import_selected_account(request: dict, tdesk) -> None:
    from opentele2.tl import TelegramClient as OpenTeleClient
    from opentele2.api import APIData, CreateNewSession

    if telegram_desktop_running():
        raise RuntimeError(
            "Telegram Desktop сейчас запущен. "
            "Полностью закрой Telegram Desktop перед импортом tdata. "
            "Это нужно, чтобы один и тот же Desktop auth key "
            "не использовался двумя main connections одновременно."
        )

    accounts = list(getattr(tdesk, "accounts", []) or [])
    index = safe_int(request.get("account_index", 0))

    if index < 0 or index >= len(accounts):
        raise IndexError(
            f"В tdata нет профиля с индексом {index}. "
            f"Доступно: {len(accounts)}"
        )

    account = accounts[index]
    session_base = str(request.get("session_base", ""))
    api_id = safe_int(request.get("api_id", 0))
    api_hash = str(request.get("api_hash", "") or "")
    password = str(request.get("password", "") or "")

    if not session_base or api_id <= 0 or not api_hash:
        raise ValueError(
            "Не переданы параметры новой Manager session"
        )

    manager_api = APIData(
        api_id,
        api_hash,
        device_model="Telegram Group Manager",
        system_version="Windows",
        app_version="1.0",
        lang_code="en",
        system_lang_code="en",
        lang_pack="",
    )

    client = await OpenTeleClient.FromTDesktop(
        account,
        session=session_base,
        flag=CreateNewSession,
        api=manager_api,
        password=(password or None),
    )

    try:
        if not client.is_connected():
            await client.connect()

        if not await client.is_user_authorized():
            raise RuntimeError(
                "Новая session не авторизована"
            )

        me = await client.get_me()
        if me is None:
            raise RuntimeError(
                "Telegram не вернул данные аккаунта"
            )

        emit(
            {
                "ok": True,
                "action": "import",
                "selected_index": index,
                "telegram_user_id": safe_int(
                    getattr(me, "id", 0)
                ),
                "username": str(
                    getattr(me, "username", "") or ""
                ),
                "phone": str(
                    getattr(me, "phone", "") or ""
                ),
                "first_name": str(
                    getattr(me, "first_name", "") or ""
                ),
                "last_name": str(
                    getattr(me, "last_name", "") or ""
                ),
                "accounts_count": len(accounts),
            }
        )

    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def main() -> None:
    try:
        request = json.loads(
            sys.stdin.buffer.read().decode("utf-8")
        )
        if not isinstance(request, dict):
            raise ValueError("Некорректный запрос helper")

        tdata_path = Path(
            str(request.get("tdata_path", "") or "")
        )
        passcode = str(
            request.get("local_passcode", "") or ""
        )
        action = str(
            request.get("action", "import") or "import"
        ).casefold()

        if not tdata_path.is_dir():
            raise FileNotFoundError(
                f"tdata не найдена: {tdata_path}"
            )

        tdesk = await load_tdesktop(
            tdata_path,
            passcode,
        )

        if action == "inspect":
            accounts = inspect_local_accounts(tdesk)
            emit(
                {
                    "ok": True,
                    "action": "inspect",
                    "accounts_count": len(accounts),
                    "accounts": accounts,
                }
            )
            return

        if action == "import":
            await import_selected_account(
                request,
                tdesk,
            )
            return

        raise ValueError(
            f"Неизвестное действие helper: {action}"
        )

    except Exception as error:
        emit(
            {
                "ok": False,
                "error_type": type(error).__name__,
                "error": str(error),
            }
        )
        raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
