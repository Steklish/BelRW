"""Configuration loader with interactive first-run setup for BelRW bot."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")


def _is_placeholder(val: str) -> bool:
    up = val.strip().upper()
    return (not up) or up.startswith("YOUR_") or up in ("CHANGEME", "TOKEN", "NONE", "NULL")


def _read_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def _load_dotenv(env_path: Path) -> None:
    """Minimal .env parser (no extra dependency needed for Termux)."""
    for key, value in _read_env_file(env_path).items():
        if key not in os.environ or not os.environ[key].strip():
            os.environ[key] = value


def _upsert_env_values(env_path: Path, updates: dict[str, str]) -> None:
    """Write or update specific keys in .env while preserving comments and other keys."""
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    else:
        example = BASE_DIR / "env.example"
        if example.is_file():
            lines = example.read_text(encoding="utf-8").splitlines()
        else:
            lines = []

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _parse_user_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    if _is_placeholder(raw):
        return ids
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if not chunk.isdigit():
            raise ValueError(f"Некорректный Telegram User ID: {chunk!r} (ожидается число)")
        ids.add(int(chunk))
    return ids


def _prompt_missing_credentials(bot_token: str, raw_user_ids: str) -> tuple[str, str]:
    """Interactively ask user for missing BOT_TOKEN / USER_ID and save them to .env."""
    updates: dict[str, str] = {}

    if _is_placeholder(bot_token):
        print("\n🔑 BOT_TOKEN не задан в .env")
        print("Получить токен можно у @BotFather в Telegram.")
        while True:
            entered = input("Введите BOT_TOKEN: ").strip()
            if TOKEN_RE.match(entered):
                bot_token = entered
                updates["BOT_TOKEN"] = bot_token
                break
            print("❌ Неверный формат токена (пример: 123456789:AAH...). Попробуйте ещё раз.")

    if _is_placeholder(raw_user_ids):
        print("\n👤 USER_ID не задан в .env")
        print("Узнать свой Telegram ID можно у бота @userinfobot (можно ввести несколько через запятую).")
        while True:
            entered = input("Введите ваш Telegram USER_ID: ").strip()
            try:
                parsed = _parse_user_ids(entered)
                if parsed:
                    raw_user_ids = ",".join(str(x) for x in sorted(parsed))
                    updates["USER_ID"] = raw_user_ids
                    break
            except ValueError as exc:
                print(f"❌ {exc}")
                continue
            print("❌ Введите числовой Telegram ID (например: 1911742158).")

    if updates:
        _upsert_env_values(ENV_PATH, updates)
        for k, v in updates.items():
            os.environ[k] = v
        print(f"✅ Настройки сохранены в {ENV_PATH}\n")

    return bot_token, raw_user_ids


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_user_ids: frozenset[int]
    default_interval_sec: int
    min_interval_sec: int
    request_timeout_sec: float
    watches_file: Path
    log_level: str


def load_config(interactive: bool = True) -> Config:
    _load_dotenv(ENV_PATH)

    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    raw_user_ids = (
        os.environ.get("USER_ID", "").strip()
        or os.environ.get("ALLOWED_USER_IDS", "").strip()
    )

    if _is_placeholder(bot_token) or _is_placeholder(raw_user_ids):
        if interactive and sys.stdin and sys.stdin.isatty():
            bot_token, raw_user_ids = _prompt_missing_credentials(bot_token, raw_user_ids)
        else:
            missing = []
            if _is_placeholder(bot_token):
                missing.append("BOT_TOKEN")
            if _is_placeholder(raw_user_ids):
                missing.append("USER_ID")
            raise RuntimeError(
                f"Не заданы обязательные параметры: {', '.join(missing)}. "
                f"Заполните файл .env (см. env.example) или запустите бота интерактивно."
            )

    allowed = _parse_user_ids(raw_user_ids)

    default_interval = max(30, int(os.environ.get("DEFAULT_INTERVAL_SEC", "120")))
    min_interval = max(30, int(os.environ.get("MIN_INTERVAL_SEC", "60")))
    timeout = float(os.environ.get("REQUEST_TIMEOUT_SEC", "20"))

    wf_env = os.environ.get("WATCHES_FILE", "").strip()
    if wf_env:
        wf_path = Path(wf_env)
        watches_file = wf_path if wf_path.is_absolute() else (BASE_DIR / wf_path)
    else:
        watches_file = BASE_DIR / "data" / "watches.json"
    watches_file.parent.mkdir(parents=True, exist_ok=True)

    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()

    return Config(
        bot_token=bot_token,
        allowed_user_ids=frozenset(allowed),
        default_interval_sec=default_interval,
        min_interval_sec=min_interval,
        request_timeout_sec=timeout,
        watches_file=watches_file,
        log_level=log_level,
    )
