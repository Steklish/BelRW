"""Telegram bot for monitoring Belarusian Railway (pass.rw.by) tickets.

Designed to run smoothly on Android via Termux (pure-Python dependencies only).
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import shlex
import warnings
from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import Any, Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from config import Config, load_config
from formatting import (
    format_alert_message,
    format_schedule_preview,
    format_watch_summary,
)
from rw_client import (
    CAR_TYPE_NAMES,
    POPULAR_STATIONS,
    RwClient,
    Station,
    TrainInfo,
    build_route_url,
)
from storage import (
    Storage,
    Watch,
    build_state_snapshot,
    match_trains,
    should_notify,
)

warnings.filterwarnings("ignore", category=PTBUserWarning)

logger = logging.getLogger("belrw")

# Minsk timezone is fixed UTC+3 (no DST)
MINSK_TZ = timezone(timedelta(hours=3))

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

# Conversation states
(
    ST_FROM,
    ST_TO,
    ST_DATE,
    ST_TRAIN,
    ST_TIME_RANGE,
    ST_CAR_TYPES,
    ST_MIN_SEATS,
) = range(7)

SELECTABLE_CAR_TYPES = ["2", "3", "4", "6", "1"]  # Сидячий, Плацкарт, Купе, СВ, Общий
INTERVAL_CHOICES = [60, 120, 300, 600, 900]       # 1, 2, 5, 10, 15 min

CAR_TYPE_ALIASES: dict[str, str] = {
    "1": "1",
    "общий": "1",
    "общ": "1",
    "общие": "1",
    "2": "2",
    "сидячий": "2",
    "сидячие": "2",
    "сид": "2",
    "3": "3",
    "плацкарт": "3",
    "плацкартный": "3",
    "плац": "3",
    "пл": "3",
    "4": "4",
    "купе": "4",
    "купейный": "4",
    "5": "5",
    "мягкий": "5",
    "6": "6",
    "св": "6",
    "люкс": "6",
    "0": "0",
    "электричка": "0",
    "без_нумерации": "0",
}

ANY_WORDS = {"любой", "любые", "любое", "все", "all", "any", "-"}


def minsk_today() -> date:
    return datetime.now(MINSK_TZ).date()


def parse_user_date(text: str) -> Optional[date]:
    text = text.strip().lower()
    today = minsk_today()
    if text in ("сегодня", "today"):
        return today
    if text in ("завтра", "tomorrow"):
        return today + timedelta(days=1)
    if text in ("послезавтра",):
        return today + timedelta(days=2)

    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", text)
    if m:
        d_val, m_val = int(m.group(1)), int(m.group(2))
        y_raw = m.group(3)
        if y_raw:
            y_val = int(y_raw)
            if y_val < 100:
                y_val += 2000
        else:
            y_val = today.year
            try:
                candidate = date(y_val, m_val, d_val)
                if candidate < today:
                    y_val += 1
            except ValueError:
                return None
        try:
            return date(y_val, m_val, d_val)
        except ValueError:
            return None

    return None


def parse_time_range(text: str) -> Optional[tuple[str, str]]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})\s*", text)
    if not m:
        return None
    h1, m1, h2, m2 = map(int, m.groups())
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        return None
    t1 = f"{h1:02d}:{m1:02d}"
    t2 = f"{h2:02d}:{m2:02d}"
    if t1 > t2:
        return None
    return t1, t2


def parse_car_type_tokens(tokens: list[str]) -> tuple[set[str], list[str]]:
    """Parse car type names/codes from tokens. Returns (codes, unknown_tokens)."""
    codes: set[str] = set()
    unknown: list[str] = []
    for raw in tokens:
        for part in raw.split(","):
            t = part.strip().lower()
            if not t:
                continue
            if t in ANY_WORDS:
                return set(), []
            if t in CAR_TYPE_ALIASES:
                codes.add(CAR_TYPE_ALIASES[t])
            else:
                unknown.append(part)
    return codes, unknown


def split_command_args(raw_text: str) -> list[str]:
    """Split command arguments preserving quoted multi-word station names."""
    parts = raw_text.strip().split(None, 1)
    if len(parts) < 2:
        return []
    body = parts[1].strip()
    if not body:
        return []
    try:
        return shlex.split(body)
    except ValueError:
        return body.split()


def parse_watch_options(tokens: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Parse optional filters after '<from> <to> <date>'.

    Supports in any order:
      - car types: плацкарт, купе, сидячий, св, общий (or comma-separated)
      - time range: 14:00-20:00 (or время=14:00-20:00)
      - train number: 725Ф, 003Б, поезд=725Ф
      - min seats: 2, 2+, места=2, от=2
    """
    opts: dict[str, Any] = {
        "train_number": None,
        "time_from": None,
        "time_to": None,
        "car_types": set(),
        "min_seats": 1,
    }
    errors: list[str] = []

    for tok in tokens:
        clean = tok.strip()
        low = clean.lower()
        if not clean:
            continue

        # key=value style
        if "=" in clean:
            k, v = clean.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in ("поезд", "train", "№"):
                opts["train_number"] = None if v.lower() in ANY_WORDS else v.upper()
                continue
            if k in ("время", "time"):
                if v.lower() in ANY_WORDS:
                    opts["time_from"] = opts["time_to"] = None
                else:
                    tr = parse_time_range(v)
                    if tr:
                        opts["time_from"], opts["time_to"] = tr
                    else:
                        errors.append(f"неверное время: {v}")
                continue
            if k in ("места", "мест", "от", "seats", "min"):
                m = re.fullmatch(r"(\d+)\+?", v)
                if m and 1 <= int(m.group(1)) <= 20:
                    opts["min_seats"] = int(m.group(1))
                else:
                    errors.append(f"неверное кол-во мест: {v}")
                continue
            if k in ("вагон", "вагоны", "тип", "car"):
                cts, unk = parse_car_type_tokens([v])
                if unk:
                    errors.append(f"неизвестный тип вагона: {', '.join(unk)}")
                else:
                    opts["car_types"].update(cts)
                continue

        # Time range HH:MM-HH:MM
        tr = parse_time_range(clean)
        if tr:
            opts["time_from"], opts["time_to"] = tr
            continue

        # Seat count like "2" or "2+"
        m_seats = re.fullmatch(r"(\d{1,2})\+?", clean)
        if m_seats and 1 <= int(m_seats.group(1)) <= 20:
            opts["min_seats"] = int(m_seats.group(1))
            continue

        # Comma-separated or single car types
        if "," in clean or low in CAR_TYPE_ALIASES:
            cts, unk = parse_car_type_tokens([clean])
            if not unk:
                opts["car_types"].update(cts)
                continue

        if low in ANY_WORDS:
            continue

        # Train number (e.g. 725Ф, 003Б, 657, 701B)
        if re.fullmatch(r"[0-9]{2,4}[А-ЯA-ZЁ]?", clean.upper()):
            opts["train_number"] = clean.upper()
            continue

        errors.append(f"неизвестный параметр: {clean}")

    return opts, errors


def fmt_interval(sec: int) -> str:
    if sec < 60:
        return f"{sec} сек"
    mins = sec // 60
    return f"{mins} мин"


def _is_allowed(update: Update, config: Config) -> bool:
    if not config.allowed_user_ids:
        return True
    user = update.effective_user
    return bool(user and user.id in config.allowed_user_ids)


async def _reject_unauthorized(update: Update) -> None:
    msg = "⛔ Доступ к этому боту ограничен владельцем."
    if update.callback_query:
        await update.callback_query.answer(msg, show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(msg)


async def _safe_edit_or_reply(
    update: Update,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    if update.effective_message:
        await update.effective_message.reply_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Новое отслеживание", callback_data="menu:new")],
            [InlineKeyboardButton("🔍 Проверить расписание", callback_data="menu:quick")],
            [
                InlineKeyboardButton("📋 Мои отслеживания", callback_data="menu:list"),
                InlineKeyboardButton("⚙️ Настройки", callback_data="menu:settings"),
            ],
            [InlineKeyboardButton("📖 Команды в чате", callback_data="menu:help")],
        ]
    )


def popular_stations_keyboard(prefix: str, exclude_exp: Optional[str] = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    buf: list[InlineKeyboardButton] = []
    for idx, st in enumerate(POPULAR_STATIONS):
        if exclude_exp and st["exp"] == exclude_exp:
            continue
        buf.append(InlineKeyboardButton(st["value"], callback_data=f"{prefix}:pop:{idx}"))
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(rows)


def date_picker_keyboard() -> InlineKeyboardMarkup:
    today = minsk_today()
    labels = ["Сегодня", "Завтра", "Послезавтра"]
    rows: list[list[InlineKeyboardButton]] = []
    buf: list[InlineKeyboardButton] = []
    for offset in range(6):
        d = today + timedelta(days=offset)
        wd = WEEKDAYS_RU[d.weekday()]
        if offset < len(labels):
            title = f"{labels[offset]} ({d.strftime('%d.%m')})"
        else:
            title = f"{wd} {d.strftime('%d.%m')}"
        buf.append(InlineKeyboardButton(title, callback_data=f"wdate:{d.isoformat()}"))
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(rows)


def car_types_keyboard(selected: set[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    buf: list[InlineKeyboardButton] = []
    for ct in SELECTABLE_CAR_TYPES:
        name = CAR_TYPE_NAMES[ct]
        mark = "✅ " if ct in selected else ""
        buf.append(InlineKeyboardButton(f"{mark}{name}", callback_data=f"wcar:toggle:{ct}"))
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)

    next_label = "Готово ➡️" if selected else "Любой тип ➡️"
    rows.append([InlineKeyboardButton(next_label, callback_data="wcar:done")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(rows)


def min_seats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("1 место", callback_data="wseats:1"),
                InlineKeyboardButton("2 места", callback_data="wseats:2"),
            ],
            [
                InlineKeyboardButton("3 места", callback_data="wseats:3"),
                InlineKeyboardButton("4 места", callback_data="wseats:4"),
            ],
            [InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")],
        ]
    )


def watch_detail_keyboard(w: Watch) -> InlineKeyboardMarkup:
    toggle_btn = (
        InlineKeyboardButton("⏸ Пауза", callback_data=f"watch:pause:{w.id}")
        if w.active
        else InlineKeyboardButton("▶️ Возобновить", callback_data=f"watch:resume:{w.id}")
    )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 Проверить сейчас", callback_data=f"watch:check:{w.id}")],
            [InlineKeyboardButton("🎫 Открыть на pass.rw.by", url=w.route_url)],
            [toggle_btn, InlineKeyboardButton("🗑 Удалить", callback_data=f"watch:del:{w.id}")],
            [InlineKeyboardButton("⬅️ Мои отслеживания", callback_data="menu:list")],
        ]
    )


def alert_keyboard(w: Watch) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎫 Купить на pass.rw.by", url=w.route_url)],
            [
                InlineKeyboardButton("🔄 Проверить ещё", callback_data=f"watch:check:{w.id}"),
                InlineKeyboardButton("⏸ Пауза", callback_data=f"watch:pause:{w.id}"),
                InlineKeyboardButton("🗑 Удалить", callback_data=f"watch:del:{w.id}"),
            ],
        ]
    )


def _get_services(context: ContextTypes.DEFAULT_TYPE) -> tuple[Config, Storage, RwClient]:
    bd = context.application.bot_data
    return bd["config"], bd["storage"], bd["rw"]


# ---------------------------------------------------------------------------
# Menu, Help & Basic Commands
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    config, storage, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return ConversationHandler.END

    user = update.effective_user
    chat = update.effective_chat
    if user and chat:
        storage.upsert_user(user.id, chat.id, config.default_interval_sec)

    active_count = len([w for w in storage.list_user_watches(user.id) if w.active]) if user else 0
    text = (
        "🚆 <b>Мониторинг билетов БЖД (pass.rw.by)</b>\n\n"
        "Я автоматически проверяю наличие билетов и сразу присылаю уведомление, "
        "как только появятся нужные места.\n\n"
        f"Активных отслеживаний: <b>{active_count}</b>\n"
        "Можно управлять кнопками ниже или командами прямо в чате (/help)."
    )
    if update.callback_query:
        await update.callback_query.answer()
    await _safe_edit_or_reply(update, text, reply_markup=main_menu_keyboard())
    return ConversationHandler.END


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, _, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return
    if update.callback_query:
        await update.callback_query.answer()

    text = (
        "📖 <b>Команды для настройки отслеживания в чате</b>\n\n"
        "<b>1. Создать отслеживание одной командой:</b>\n"
        "<code>/watch Откуда Куда Дата [фильтры...]</code>\n"
        "Примеры:\n"
        "• <code>/watch Минск Брест 25.12</code>\n"
        "• <code>/watch Минск Брест завтра плацкарт купе 2</code>\n"
        "• <code>/watch Минск Брест 25.12 725Ф сидячий 1</code>\n"
        "• <code>/watch Минск Гродно 26.12 14:00-21:00 плацкарт 2</code>\n"
        "<i>Типы вагонов: сидячий, плацкарт, купе, св, общий</i>\n\n"
        "<b>2. Изменить существующее отслеживание:</b>\n"
        "• <code>/edit 1 вагоны плацкарт купе</code> (или <code>любой</code>)\n"
        "• <code>/edit 1 места 2</code>\n"
        "• <code>/edit 1 поезд 725Ф</code> (или <code>любой</code>)\n"
        "• <code>/edit 1 время 14:00-20:00</code> (или <code>любое</code>)\n"
        "• <code>/edit 1 дата 27.12</code>\n\n"
        "<b>3. Быстрая проверка и управление:</b>\n"
        "• <code>/check Минск Брест 25.12</code> — расписание прямо сейчас\n"
        "• <code>/list</code> — все отслеживания и их номера (#ID)\n"
        "• <code>/pause 1</code> · <code>/resume 1</code> · <code>/delete 1</code>\n"
        "• <code>/interval 2</code> — интервал проверки в минутах\n"
        "• <code>/new</code> — пошаговый мастер с кнопками"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")]])
    await _safe_edit_or_reply(update, text, reply_markup=kb)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("wiz", None)
    if update.callback_query:
        await update.callback_query.answer("Отменено")
    await _safe_edit_or_reply(
        update,
        "Действие отменено. Выберите пункт меню:",
        reply_markup=main_menu_keyboard(),
    )
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Direct Message Commands (/watch, /edit, /pause, /resume, /delete, /interval)
# ---------------------------------------------------------------------------

async def _resolve_station(rw: RwClient, query: str) -> Optional[Station]:
    q_low = query.strip().lower()
    for pop in POPULAR_STATIONS:
        if pop["value"].lower() == q_low:
            return Station(value=pop["value"], label=pop["label"], exp=pop["exp"], esr=pop["esr"])
    found = await rw.search_stations(query, limit=3)
    return found[0] if found else None


async def cmd_watch_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Create a watch via direct chat command: /watch Откуда Куда Дата [фильтры]."""
    config, storage, rw = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return

    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    assert msg is not None and user is not None and chat is not None
    settings = storage.upsert_user(user.id, chat.id, config.default_interval_sec)

    args = split_command_args(msg.text or "")
    if len(args) < 3:
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("➕ Открыть мастер с кнопками", callback_data="menu:new")]]
        )
        await msg.reply_text(
            "Использование:\n"
            "<code>/watch Откуда Куда Дата [поезд] [время] [типы вагонов] [мест]</code>\n\n"
            "Примеры:\n"
            "• <code>/watch Минск Брест 25.12 плацкарт 2</code>\n"
            "• <code>/watch Минск Брест завтра 725Ф сидячий</code>\n"
            "• <code>/watch Минск Гродно 26.12 14:00-20:00 купе плацкарт 1</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    from_q, to_q, date_q = args[0], args[1], args[2]
    chosen_date = parse_user_date(date_q)
    if chosen_date is None:
        await msg.reply_text(
            f"❌ Не понял дату <code>{escape(date_q)}</code>. Используйте формат <code>25.12</code>, <code>25.12.2026</code> или <code>завтра</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    if chosen_date < minsk_today():
        await msg.reply_text("❌ Эта дата уже в прошлом. Укажите сегодняшнюю или будущую дату.")
        return

    opts, errors = parse_watch_options(args[3:])
    if errors:
        await msg.reply_text(
            "❌ Ошибка в параметрах:\n• " + "\n• ".join(escape(e) for e in errors)
            + "\n\nСмотрите примеры в /help",
            parse_mode=ParseMode.HTML,
        )
        return

    status_msg = await msg.reply_text("⏳ Ищу станции и проверяю pass.rw.by...")
    try:
        frm = await _resolve_station(rw, from_q)
        to = await _resolve_station(rw, to_q)
    except Exception as exc:
        await status_msg.edit_text(f"⚠️ Ошибка связи с pass.rw.by: <code>{escape(str(exc))}</code>", parse_mode=ParseMode.HTML)
        return

    if not frm:
        await status_msg.edit_text(f"❌ Станция отправления «{escape(from_q)}» не найдена.", parse_mode=ParseMode.HTML)
        return
    if not to:
        await status_msg.edit_text(f"❌ Станция назначения «{escape(to_q)}» не найдена.", parse_mode=ParseMode.HTML)
        return

    date_iso = chosen_date.isoformat()
    try:
        trains = await rw.fetch_route(frm.value, frm.exp, frm.esr, to.value, to.exp, to.esr, date_iso)
    except Exception:
        trains = []

    car_types_str = ",".join(sorted(opts["car_types"]))
    watch = storage.create_watch(
        user_id=user.id,
        chat_id=chat.id,
        from_name=frm.value,
        from_exp=frm.exp,
        from_esr=frm.esr,
        to_name=to.value,
        to_exp=to.exp,
        to_esr=to.esr,
        travel_date=date_iso,
        train_number=opts["train_number"],
        time_from=opts["time_from"],
        time_to=opts["time_to"],
        car_types=car_types_str,
        min_seats=opts["min_seats"],
    )

    matches = match_trains(watch, trains)
    snap = build_state_snapshot(matches)
    storage.update_watch_check(watch.id, snap, notified=bool(matches))
    watch = storage.get_watch(watch.id) or watch

    interval_txt = fmt_interval(settings.check_interval_sec)
    if matches:
        body = format_alert_message(
            watch,
            matches,
            header_prefix="✅ <b>Отслеживание создано — билеты уже есть!</b>",
        )
        text = f"{body}\n\n⏱ Проверяю каждые <b>{interval_txt}</b>."
    else:
        text = (
            f"✅ <b>Отслеживание создано и сохранено в файл!</b>\n\n"
            f"{format_watch_summary(watch)}\n\n"
            f"⏱ Проверяю каждые <b>{interval_txt}</b>. Как только появятся билеты — сразу сообщу."
        )

    await status_msg.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=watch_detail_keyboard(watch),
        disable_web_page_preview=True,
    )


async def cmd_edit_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Modify an existing watch via chat command: /edit <id> <field> <value...>."""
    config, storage, rw = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return

    msg = update.effective_message
    user = update.effective_user
    assert msg is not None and user is not None

    args = split_command_args(msg.text or "")
    if len(args) < 3 or not args[0].lstrip("#").isdigit():
        await msg.reply_text(
            "Использование: <code>/edit ID параметр значение</code>\n\n"
            "Примеры:\n"
            "• <code>/edit 1 вагоны плацкарт купе</code> (или <code>любой</code>)\n"
            "• <code>/edit 1 места 2</code>\n"
            "• <code>/edit 1 поезд 725Ф</code> (или <code>любой</code>)\n"
            "• <code>/edit 1 время 14:00-20:00</code> (или <code>любое</code>)\n"
            "• <code>/edit 1 дата 27.12</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    watch_id = int(args[0].lstrip("#"))
    w = storage.get_watch(watch_id, user_id=user.id)
    if not w:
        await msg.reply_text(f"❌ Отслеживание #{watch_id} не найдено. Список: /list")
        return

    field = args[1].strip().lower()
    val_tokens = args[2:]
    val_joined = " ".join(val_tokens).strip()

    updated: Optional[Watch] = None
    if field in ("вагон", "вагоны", "тип", "типы", "car", "cars"):
        cts, unk = parse_car_type_tokens(val_tokens)
        if unk:
            await msg.reply_text(
                f"❌ Неизвестный тип вагона: <code>{escape(', '.join(unk))}</code>\n"
                "Доступно: <code>сидячий</code>, <code>плацкарт</code>, <code>купе</code>, <code>св</code>, <code>общий</code>, <code>любой</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        updated = storage.update_watch(watch_id, user_id=user.id, car_types=",".join(sorted(cts)))

    elif field in ("места", "мест", "от", "seats", "min"):
        m = re.fullmatch(r"(\d+)\+?", val_joined)
        if not m or not (1 <= int(m.group(1)) <= 20):
            await msg.reply_text("❌ Укажите число мест от 1 до 20 (например: <code>/edit 1 места 2</code>).", parse_mode=ParseMode.HTML)
            return
        updated = storage.update_watch(watch_id, user_id=user.id, min_seats=int(m.group(1)))

    elif field in ("поезд", "train", "номер"):
        if val_joined.lower() in ANY_WORDS:
            updated = storage.update_watch(watch_id, user_id=user.id, train_number=None)
        elif re.fullmatch(r"[0-9]{1,4}[А-ЯA-ZЁ]?", val_joined.upper()):
            updated = storage.update_watch(watch_id, user_id=user.id, train_number=val_joined.upper())
        else:
            await msg.reply_text("❌ Неверный номер поезда (пример: <code>725Ф</code> или <code>любой</code>).", parse_mode=ParseMode.HTML)
            return

    elif field in ("время", "time"):
        if val_joined.lower() in ANY_WORDS:
            updated = storage.update_watch(watch_id, user_id=user.id, time_from=None, time_to=None)
        else:
            tr = parse_time_range(val_joined)
            if not tr:
                await msg.reply_text("❌ Укажите интервал как <code>14:00-20:00</code> или <code>любое</code>.", parse_mode=ParseMode.HTML)
                return
            updated = storage.update_watch(watch_id, user_id=user.id, time_from=tr[0], time_to=tr[1])

    elif field in ("дата", "date"):
        d = parse_user_date(val_joined)
        if not d or d < minsk_today():
            await msg.reply_text("❌ Укажите корректную сегодняшнюю или будущую дату (например <code>27.12</code>).", parse_mode=ParseMode.HTML)
            return
        updated = storage.update_watch(watch_id, user_id=user.id, travel_date=d.isoformat())

    else:
        await msg.reply_text(
            f"❌ Неизвестный параметр <code>{escape(field)}</code>.\n"
            "Доступно: <code>вагоны</code>, <code>места</code>, <code>поезд</code>, <code>время</code>, <code>дата</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    assert updated is not None
    # Re-check immediately with updated filters
    try:
        trains = await rw.fetch_route(
            updated.from_name, updated.from_exp, updated.from_esr,
            updated.to_name, updated.to_exp, updated.to_esr,
            updated.travel_date,
        )
        matches = match_trains(updated, trains)
        storage.update_watch_check(updated.id, build_state_snapshot(matches), notified=False)
        updated = storage.get_watch(updated.id, user_id=user.id) or updated
    except Exception:
        matches = []

    text = f"✅ <b>Отслеживание #{updated.id} обновлено!</b>\n\n{format_watch_summary(updated)}"
    if matches:
        text += "\n\n🎟 По новым фильтрам билеты уже найдены!"
    await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=watch_detail_keyboard(updated),
        disable_web_page_preview=True,
    )


async def cmd_watch_toggle_or_del(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> None:
    config, storage, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return

    msg = update.effective_message
    user = update.effective_user
    assert msg is not None and user is not None

    args = split_command_args(msg.text or "")
    if not args or not args[0].lstrip("#").isdigit():
        await msg.reply_text(f"Укажите номер отслеживания, например: <code>/{action} 1</code>\nСписок: /list", parse_mode=ParseMode.HTML)
        return

    wid = int(args[0].lstrip("#"))
    if action == "delete":
        ok = storage.delete_watch(wid, user_id=user.id)
        await msg.reply_text(f"🗑 Отслеживание #{wid} удалено." if ok else f"❌ Отслеживание #{wid} не найдено.")
    elif action == "pause":
        ok = storage.set_watch_active(wid, False, user_id=user.id)
        await msg.reply_text(f"⏸ Отслеживание #{wid} поставлено на паузу." if ok else f"❌ Отслеживание #{wid} не найдено.")
    elif action == "resume":
        ok = storage.set_watch_active(wid, True, user_id=user.id)
        await msg.reply_text(f"▶️ Отслеживание #{wid} возобновлено." if ok else f"❌ Отслеживание #{wid} не найдено.")


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_watch_toggle_or_del(update, context, "pause")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_watch_toggle_or_del(update, context, "resume")


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_watch_toggle_or_del(update, context, "delete")


async def cmd_interval(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, storage, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return

    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    assert msg is not None and user is not None and chat is not None
    storage.upsert_user(user.id, chat.id, config.default_interval_sec)

    args = split_command_args(msg.text or "")
    min_min = max(1, config.min_interval_sec // 60)
    if not args or not args[0].isdigit():
        await msg.reply_text(
            f"Укажите интервал проверки в минутах (от {min_min} до 60), например: <code>/interval 2</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    mins = int(args[0])
    if mins < min_min or mins > 60:
        await msg.reply_text(f"❌ Допустимый интервал: от {min_min} до 60 минут.")
        return

    storage.set_user_interval(user.id, mins * 60)
    await msg.reply_text(f"✅ Интервал проверки установлен: <b>{mins} мин</b>.", parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------------------
# Wizard: New Watch & Quick Schedule Check
# ---------------------------------------------------------------------------

async def start_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str) -> int:
    config, storage, rw = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return ConversationHandler.END

    user = update.effective_user
    chat = update.effective_chat
    if user and chat:
        storage.upsert_user(user.id, chat.id, config.default_interval_sec)

    # Support direct inline arguments for /check Откуда Куда Дата
    if mode == "quick" and update.effective_message and not update.callback_query:
        args = split_command_args(update.effective_message.text or "")
        if len(args) >= 3:
            chosen = parse_user_date(args[2])
            if not chosen:
                await update.effective_message.reply_text(
                    f"❌ Не понял дату <code>{escape(args[2])}</code>. Пример: <code>/check Минск Брест 25.12</code>",
                    parse_mode=ParseMode.HTML,
                )
                return ConversationHandler.END
            try:
                frm = await _resolve_station(rw, args[0])
                to = await _resolve_station(rw, args[1])
            except Exception as exc:
                await update.effective_message.reply_text(
                    f"⚠️ Ошибка связи с pass.rw.by: <code>{escape(str(exc))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return ConversationHandler.END
            if not frm or not to:
                await update.effective_message.reply_text("❌ Не удалось найти одну из станций.")
                return ConversationHandler.END
            context.user_data["wiz"] = {"mode": "quick", "car_types": set(), "from": frm, "to": to}
            return await _after_date_selected(update, context, chosen)

    context.user_data["wiz"] = {"mode": mode, "car_types": set()}
    if update.callback_query:
        await update.callback_query.answer()

    title = "➕ <b>Новое отслеживание</b>" if mode == "watch" else "🔍 <b>Проверка расписания</b>"
    await _safe_edit_or_reply(
        update,
        f"{title}\n\n<b>Шаг 1/3 · Откуда едем?</b>\n"
        "Выберите город кнопкой ниже или введите название станции текстом (например: <i>Минск</i>, <i>Орша</i>):",
        reply_markup=popular_stations_keyboard("wfrom"),
    )
    return ST_FROM


async def cmd_new_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await start_wizard(update, context, mode="watch")


async def cmd_quick_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await start_wizard(update, context, mode="quick")


async def _handle_station_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step_key: str,
    prefix: str,
    next_prompt_cb,
) -> int:
    _, _, rw = _get_services(context)
    query = (update.effective_message.text or "").strip() if update.effective_message else ""
    if len(query) < 2:
        await update.effective_message.reply_text("Введите минимум 2 буквы названия станции.")
        return ST_FROM if step_key == "from" else ST_TO

    try:
        stations = await rw.search_stations(query, limit=7)
    except Exception as exc:
        logger.exception("Autocomplete failed for %r", query)
        await update.effective_message.reply_text(
            f"⚠️ Не удалось связаться с pass.rw.by: <code>{escape(str(exc))}</code>\nПопробуйте ещё раз.",
            parse_mode=ParseMode.HTML,
        )
        return ST_FROM if step_key == "from" else ST_TO

    if not stations:
        await update.effective_message.reply_text(
            f"Станция «{escape(query)}» не найдена. Попробуйте написать по-другому (например, по-русски).",
            parse_mode=ParseMode.HTML,
        )
        return ST_FROM if step_key == "from" else ST_TO

    wiz = context.user_data.setdefault("wiz", {"mode": "watch", "car_types": set()})
    wiz[f"search_{step_key}"] = stations

    if len(stations) == 1:
        wiz[step_key] = stations[0]
        return await next_prompt_cb(update, context)

    rows = [
        [InlineKeyboardButton(st.label[:60], callback_data=f"{prefix}:res:{i}")]
        for i, st in enumerate(stations)
    ]
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")])
    await update.effective_message.reply_text(
        "Уточните станцию из списка (или введите другой запрос):",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return ST_FROM if step_key == "from" else ST_TO


async def _ask_to_station(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    wiz = context.user_data["wiz"]
    frm: Station = wiz["from"]
    title = "➕ <b>Новое отслеживание</b>" if wiz.get("mode") == "watch" else "🔍 <b>Проверка расписания</b>"
    await _safe_edit_or_reply(
        update,
        f"{title}\n"
        f"Откуда: <b>{escape(frm.value)}</b>\n\n"
        "<b>Шаг 2/3 · Куда едем?</b>\n"
        "Выберите город кнопкой или введите название станции текстом:",
        reply_markup=popular_stations_keyboard("wto", exclude_exp=frm.exp),
    )
    return ST_TO


async def _ask_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    wiz = context.user_data["wiz"]
    frm: Station = wiz["from"]
    to: Station = wiz["to"]
    title = "➕ <b>Новое отслеживание</b>" if wiz.get("mode") == "watch" else "🔍 <b>Проверка расписания</b>"
    await _safe_edit_or_reply(
        update,
        f"{title}\n"
        f"Маршрут: <b>{escape(frm.value)} → {escape(to.value)}</b>\n\n"
        "<b>Шаг 3/3 · Выберите дату поездки</b>\n"
        "Нажмите кнопку или введите дату текстом (например <code>25.12</code> или <code>25.12.2026</code>):",
        reply_markup=date_picker_keyboard(),
    )
    return ST_DATE


async def wiz_from_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    wiz = context.user_data.setdefault("wiz", {"mode": "watch", "car_types": set()})
    parts = q.data.split(":")
    if parts[1] == "pop":
        raw = POPULAR_STATIONS[int(parts[2])]
        wiz["from"] = Station(value=raw["value"], label=raw["label"], exp=raw["exp"], esr=raw["esr"])
    elif parts[1] == "res":
        stations: list[Station] = wiz.get("search_from") or []
        idx = int(parts[2])
        if idx >= len(stations):
            return ST_FROM
        wiz["from"] = stations[idx]
    return await _ask_to_station(update, context)


async def wiz_from_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_station_text(update, context, "from", "wfrom", _ask_to_station)


async def wiz_to_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    wiz = context.user_data.setdefault("wiz", {"mode": "watch", "car_types": set()})
    parts = q.data.split(":")
    if parts[1] == "pop":
        raw = POPULAR_STATIONS[int(parts[2])]
        wiz["to"] = Station(value=raw["value"], label=raw["label"], exp=raw["exp"], esr=raw["esr"])
    elif parts[1] == "res":
        stations: list[Station] = wiz.get("search_to") or []
        idx = int(parts[2])
        if idx >= len(stations):
            return ST_TO
        wiz["to"] = stations[idx]
    return await _ask_date(update, context)


async def wiz_to_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _handle_station_text(update, context, "to", "wto", _ask_date)


async def _after_date_selected(update: Update, context: ContextTypes.DEFAULT_TYPE, chosen: date) -> int:
    _, _, rw = _get_services(context)
    wiz = context.user_data["wiz"]
    frm: Station = wiz["from"]
    to: Station = wiz["to"]
    date_iso = chosen.isoformat()
    date_human = chosen.strftime("%d.%m.%Y")
    wiz["date_iso"] = date_iso
    wiz["date_human"] = date_human

    await _safe_edit_or_reply(
        update,
        f"⏳ Загружаю расписание <b>{escape(frm.value)} → {escape(to.value)}</b> на <b>{date_human}</b>...",
    )

    try:
        trains = await rw.fetch_route(
            frm.value, frm.exp, frm.esr,
            to.value, to.exp, to.esr,
            date_iso,
        )
    except Exception as exc:
        logger.exception("Route fetch failed")
        await _safe_edit_or_reply(
            update,
            f"⚠️ Ошибка при загрузке расписания с pass.rw.by:\n<code>{escape(str(exc))}</code>",
            reply_markup=main_menu_keyboard(),
        )
        return ConversationHandler.END

    wiz["trains"] = trains
    route_url = build_route_url(frm.value, frm.exp, frm.esr, to.value, to.exp, to.esr, date_iso)

    if wiz.get("mode") == "quick":
        preview = format_schedule_preview(frm.value, to.value, date_human, trains)
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔔 Отслеживать этот маршрут", callback_data="wtrain:promote")],
                [InlineKeyboardButton("🎫 Открыть на pass.rw.by", url=route_url)],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")],
            ]
        )
        await _safe_edit_or_reply(update, preview, reply_markup=kb)
        return ST_TRAIN

    return await _show_train_selector(update, context)


async def _show_train_selector(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    wiz = context.user_data["wiz"]
    frm: Station = wiz["from"]
    to: Station = wiz["to"]
    date_human: str = wiz["date_human"]
    trains: list[TrainInfo] = wiz.get("trains") or []

    active_trains = [t for t in trains if not t.disabled]
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🚆 Любой поезд", callback_data="wtrain:any")],
        [InlineKeyboardButton("🕒 Фильтр по времени отправления", callback_data="wtrain:timerange")],
    ]

    for idx, t in enumerate(active_trains[:12]):
        if t.seat_groups:
            total = t.total_numbered_seats
            badge = f"{total} мест" if total > 0 else "есть билеты"
        else:
            badge = "❌ нет мест"
        btn_text = f"{t.number} · {t.dep_time}→{t.arr_time} · {badge}"
        rows.append([InlineKeyboardButton(btn_text[:60], callback_data=f"wtrain:pick:{idx}")])

    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")])

    note = ""
    if not active_trains:
        note = "\n<i>Поездов с открытой продажей сейчас нет — выберите «Любой поезд» или введите номер поезда вручную (например 725Ф).</i>\n"

    await _safe_edit_or_reply(
        update,
        f"📍 <b>{escape(frm.value)} → {escape(to.value)}</b> · <b>{date_human}</b>\n\n"
        "<b>Какой поезд отслеживать?</b>\n"
        "Выберите «Любой поезд», конкретный поезд из списка ниже или введите номер поезда текстом:"
        f"{note}",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return ST_TRAIN


async def wiz_date_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    iso_str = q.data.split(":", 1)[1]
    chosen = date.fromisoformat(iso_str)
    return await _after_date_selected(update, context, chosen)


async def wiz_date_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip() if update.effective_message else ""
    chosen = parse_user_date(text)
    if chosen is None:
        await update.effective_message.reply_text(
            "Не понял дату. Введите в формате <code>25.12</code> или <code>25.12.2026</code> (либо нажмите кнопку выше).",
            parse_mode=ParseMode.HTML,
        )
        return ST_DATE
    if chosen < minsk_today():
        await update.effective_message.reply_text("Эта дата уже в прошлом. Выберите сегодняшнюю или будущую дату.")
        return ST_DATE
    return await _after_date_selected(update, context, chosen)


async def _ask_car_types(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    wiz = context.user_data["wiz"]
    selected: set[str] = wiz.setdefault("car_types", set())
    train_desc = f"Поезд <b>{escape(wiz['train_number'])}</b>" if wiz.get("train_number") else "Любой поезд"
    if wiz.get("time_from") or wiz.get("time_to"):
        train_desc += f" ({wiz.get('time_from', '00:00')}–{wiz.get('time_to', '23:59')})"

    await _safe_edit_or_reply(
        update,
        f"📍 <b>{escape(wiz['from'].value)} → {escape(wiz['to'].value)}</b> · <b>{wiz['date_human']}</b>\n"
        f"🚆 {train_desc}\n\n"
        "<b>Какие типы вагонов подходят?</b>\n"
        "Можно отметить несколько (или сразу нажать «Любой тип ➡️»):",
        reply_markup=car_types_keyboard(selected),
    )
    return ST_CAR_TYPES


async def wiz_train_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    wiz = context.user_data.get("wiz")
    if not wiz:
        return await cmd_start(update, context)

    parts = q.data.split(":")
    action = parts[1]

    if action == "promote":
        wiz["mode"] = "watch"
        return await _show_train_selector(update, context)

    if action == "any":
        wiz["train_number"] = None
        wiz["time_from"] = None
        wiz["time_to"] = None
        return await _ask_car_types(update, context)

    if action == "timerange":
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🌅 Утро (05:00–12:00)", callback_data="wtime:05:00:12:00")],
                [InlineKeyboardButton("☀️ День (12:00–18:00)", callback_data="wtime:12:00:18:00")],
                [InlineKeyboardButton("🌆 Вечер (18:00–23:59)", callback_data="wtime:18:00:23:59")],
                [InlineKeyboardButton("🌙 Ночь (00:00–06:00)", callback_data="wtime:00:00:06:00")],
                [InlineKeyboardButton("❌ Отмена", callback_data="wiz:cancel")],
            ]
        )
        await _safe_edit_or_reply(
            update,
            "🕒 <b>Выберите интервал времени отправления</b>\n"
            "Или введите свой интервал текстом, например: <code>14:00-20:30</code>",
            reply_markup=kb,
        )
        return ST_TIME_RANGE

    if action == "pick":
        idx = int(parts[2])
        active_trains = [t for t in (wiz.get("trains") or []) if not t.disabled]
        if idx < len(active_trains):
            wiz["train_number"] = active_trains[idx].number
            wiz["time_from"] = None
            wiz["time_to"] = None
            return await _ask_car_types(update, context)

    return ST_TRAIN


async def wiz_train_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip().upper() if update.effective_message else ""
    if not re.fullmatch(r"[0-9]{1,4}[А-ЯA-ZЁ]?", text):
        await update.effective_message.reply_text(
            "Введите номер поезда (например <code>725Ф</code> или <code>003Б</code>) или выберите кнопку выше.",
            parse_mode=ParseMode.HTML,
        )
        return ST_TRAIN
    wiz = context.user_data["wiz"]
    wiz["train_number"] = text
    wiz["time_from"] = None
    wiz["time_to"] = None
    return await _ask_car_types(update, context)


async def wiz_time_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    m = re.fullmatch(r"wtime:(\d{2}:\d{2}):(\d{2}:\d{2})", q.data)
    if not m:
        return ST_TIME_RANGE
    wiz = context.user_data["wiz"]
    wiz["train_number"] = None
    wiz["time_from"] = m.group(1)
    wiz["time_to"] = m.group(2)
    return await _ask_car_types(update, context)


async def wiz_time_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip() if update.effective_message else ""
    parsed = parse_time_range(text)
    if not parsed:
        await update.effective_message.reply_text(
            "Неверный формат. Введите интервал как <code>14:00-20:30</code>.",
            parse_mode=ParseMode.HTML,
        )
        return ST_TIME_RANGE
    wiz = context.user_data["wiz"]
    wiz["train_number"] = None
    wiz["time_from"], wiz["time_to"] = parsed
    return await _ask_car_types(update, context)


async def wiz_car_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    wiz = context.user_data["wiz"]
    selected: set[str] = wiz.setdefault("car_types", set())
    parts = q.data.split(":")
    if parts[1] == "toggle":
        ct = parts[2]
        if ct in selected:
            selected.remove(ct)
        else:
            selected.add(ct)
        await q.edit_message_reply_markup(reply_markup=car_types_keyboard(selected))
        return ST_CAR_TYPES

    if parts[1] == "done":
        await _safe_edit_or_reply(
            update,
            "<b>Сколько мест нужно минимум?</b>\n"
            "Выберите кнопкой или введите число (от 1 до 20):",
            reply_markup=min_seats_keyboard(),
        )
        return ST_MIN_SEATS

    return ST_CAR_TYPES


async def _finalize_watch(update: Update, context: ContextTypes.DEFAULT_TYPE, min_seats: int) -> int:
    config, storage, rw = _get_services(context)
    wiz = context.user_data.pop("wiz", None)
    if not wiz:
        return await cmd_start(update, context)

    user = update.effective_user
    chat = update.effective_chat
    assert user is not None and chat is not None
    settings = storage.upsert_user(user.id, chat.id, config.default_interval_sec)

    frm: Station = wiz["from"]
    to: Station = wiz["to"]
    date_iso: str = wiz["date_iso"]
    car_types_str = ",".join(sorted(wiz.get("car_types") or set()))

    trains: list[TrainInfo] = wiz.get("trains") or []
    if not trains:
        try:
            trains = await rw.fetch_route(
                frm.value, frm.exp, frm.esr,
                to.value, to.exp, to.esr,
                date_iso,
            )
        except Exception:
            trains = []

    watch = storage.create_watch(
        user_id=user.id,
        chat_id=chat.id,
        from_name=frm.value,
        from_exp=frm.exp,
        from_esr=frm.esr,
        to_name=to.value,
        to_exp=to.exp,
        to_esr=to.esr,
        travel_date=date_iso,
        train_number=wiz.get("train_number"),
        time_from=wiz.get("time_from"),
        time_to=wiz.get("time_to"),
        car_types=car_types_str,
        min_seats=min_seats,
    )

    matches = match_trains(watch, trains)
    snap = build_state_snapshot(matches)
    storage.update_watch_check(watch.id, snap, notified=bool(matches))
    watch = storage.get_watch(watch.id) or watch

    summary = format_watch_summary(watch)
    interval_txt = fmt_interval(settings.check_interval_sec)

    if matches:
        alert_body = format_alert_message(
            watch,
            matches,
            header_prefix="✅ <b>Отслеживание создано — билеты уже есть прямо сейчас!</b>",
        )
        text = f"{alert_body}\n\n⏱ Буду проверять каждые <b>{interval_txt}</b> и сообщу о новых вариантах."
    else:
        text = (
            f"✅ <b>Отслеживание создано!</b>\n\n"
            f"{summary}\n\n"
            f"⏱ Проверяю каждые <b>{interval_txt}</b>. Как только появятся подходящие билеты — сразу пришлю уведомление!"
        )

    await _safe_edit_or_reply(update, text, reply_markup=watch_detail_keyboard(watch))
    return ConversationHandler.END


async def wiz_seats_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    assert q is not None
    await q.answer()
    n = int(q.data.split(":")[1])
    return await _finalize_watch(update, context, n)


async def wiz_seats_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.effective_message.text or "").strip() if update.effective_message else ""
    if not text.isdigit() or not (1 <= int(text) <= 20):
        await update.effective_message.reply_text("Введите целое число от 1 до 20.")
        return ST_MIN_SEATS
    return await _finalize_watch(update, context, int(text))


# ---------------------------------------------------------------------------
# Watch List & Management
# ---------------------------------------------------------------------------

async def show_watch_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, storage, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return
    if update.callback_query:
        await update.callback_query.answer()

    user = update.effective_user
    assert user is not None
    watches = storage.list_user_watches(user.id)

    if not watches:
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("➕ Создать отслеживание", callback_data="menu:new")],
                [InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")],
            ]
        )
        await _safe_edit_or_reply(
            update,
            "📋 <b>Мои отслеживания</b>\n\nУ вас пока нет отслеживаний.\n"
            "Создайте кнопкой ниже или командой <code>/watch Минск Брест 25.12 плацкарт 1</code>.",
            reply_markup=kb,
        )
        return

    rows: list[list[InlineKeyboardButton]] = []
    lines = [
        "📋 <b>Мои отслеживания</b>",
        "Нажмите для управления или измените командой <code>/edit ID параметр значение</code>:",
    ]
    for w in watches:
        icon = "🟢" if w.active else "⏸"
        tr = f" · №{w.train_number}" if w.train_number else ""
        label = f"{icon} #{w.id} {w.from_name}→{w.to_name} ({w.date_human[:5]}){tr}"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"watch:open:{w.id}")])

    rows.append([InlineKeyboardButton("➕ Новое отслеживание", callback_data="menu:new")])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")])

    await _safe_edit_or_reply(update, "\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


async def watch_action_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, storage, rw = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return

    q = update.callback_query
    assert q is not None
    user = update.effective_user
    assert user is not None

    _, action, raw_id = q.data.split(":")
    watch_id = int(raw_id)
    w = storage.get_watch(watch_id, user_id=user.id)

    if w is None:
        await q.answer("Отслеживание не найдено или уже удалено.", show_alert=True)
        await show_watch_list(update, context)
        return

    if action == "open":
        await q.answer()
        await _safe_edit_or_reply(update, format_watch_summary(w), reply_markup=watch_detail_keyboard(w))
        return

    if action == "pause":
        storage.set_watch_active(watch_id, False, user_id=user.id)
        await q.answer("Поставлено на паузу")
        w = storage.get_watch(watch_id, user_id=user.id)
        if w:
            await _safe_edit_or_reply(update, format_watch_summary(w), reply_markup=watch_detail_keyboard(w))
        return

    if action == "resume":
        storage.set_watch_active(watch_id, True, user_id=user.id)
        await q.answer("Возобновлено")
        w = storage.get_watch(watch_id, user_id=user.id)
        if w:
            await _safe_edit_or_reply(update, format_watch_summary(w), reply_markup=watch_detail_keyboard(w))
        return

    if action == "del":
        storage.delete_watch(watch_id, user_id=user.id)
        await q.answer("Удалено")
        await show_watch_list(update, context)
        return

    if action == "check":
        await q.answer("Проверяю pass.rw.by...")
        try:
            trains = await rw.fetch_route(
                w.from_name, w.from_exp, w.from_esr,
                w.to_name, w.to_exp, w.to_esr,
                w.travel_date,
            )
        except Exception as exc:
            await _safe_edit_or_reply(
                update,
                f"⚠️ Ошибка при проверке #{w.id}:\n<code>{escape(str(exc))}</code>",
                reply_markup=watch_detail_keyboard(w),
            )
            return

        matches = match_trains(w, trains)
        snap = build_state_snapshot(matches)
        storage.update_watch_check(w.id, snap, notified=False)
        w = storage.get_watch(w.id, user_id=user.id) or w

        now_minsk = datetime.now(MINSK_TZ).strftime("%H:%M:%S")
        if matches:
            text = format_alert_message(
                w,
                matches,
                header_prefix=f"🔎 <b>Проверка в {now_minsk} — билеты есть!</b>",
            )
        else:
            text = (
                f"{format_watch_summary(w)}\n\n"
                f"🕒 Проверено в <code>{now_minsk}</code>: подходящих билетов пока нет."
            )
        await _safe_edit_or_reply(update, text, reply_markup=watch_detail_keyboard(w))
        return


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

async def show_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, storage, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return
    if update.callback_query:
        await update.callback_query.answer()

    user = update.effective_user
    chat = update.effective_chat
    assert user is not None and chat is not None
    st = storage.upsert_user(user.id, chat.id, config.default_interval_sec)

    inc_label = "✅ Да" if st.notify_on_increase else "❌ Нет"
    text = (
        "⚙️ <b>Настройки</b>\n\n"
        f"⏱ Интервал проверки: <b>{fmt_interval(st.check_interval_sec)}</b>\n"
        f"📈 Уведомлять при росте числа мест: <b>{inc_label}</b>\n"
        f"💾 Файл отслеживаний: <code>{escape(storage.file_path.name)}</code>\n"
        f"🆔 Ваш Telegram ID: <code>{user.id}</code>"
    )

    interval_row: list[InlineKeyboardButton] = []
    rows: list[list[InlineKeyboardButton]] = []
    for sec in INTERVAL_CHOICES:
        if sec < config.min_interval_sec:
            continue
        mark = "• " if sec == st.check_interval_sec else ""
        interval_row.append(InlineKeyboardButton(f"{mark}{fmt_interval(sec)}", callback_data=f"set:int:{sec}"))
        if len(interval_row) == 3:
            rows.append(interval_row)
            interval_row = []
    if interval_row:
        rows.append(interval_row)

    rows.append([
        InlineKeyboardButton(
            f"Рост числа мест: {inc_label}",
            callback_data="set:inc",
        )
    ])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="menu:home")])

    await _safe_edit_or_reply(update, text, reply_markup=InlineKeyboardMarkup(rows))


async def settings_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config, storage, _ = _get_services(context)
    if not _is_allowed(update, config):
        await _reject_unauthorized(update)
        return

    q = update.callback_query
    assert q is not None
    user = update.effective_user
    assert user is not None

    parts = q.data.split(":")
    if parts[1] == "int":
        sec = max(config.min_interval_sec, int(parts[2]))
        storage.set_user_interval(user.id, sec)
        await q.answer(f"Интервал: {fmt_interval(sec)}")
    elif parts[1] == "inc":
        enabled = storage.toggle_notify_on_increase(user.id)
        await q.answer("Включено" if enabled else "Выключено")

    await show_settings(update, context)


# ---------------------------------------------------------------------------
# Background Monitoring Loop
# ---------------------------------------------------------------------------

def _is_watch_due(watch: Watch, interval_sec: int, now_utc: datetime) -> bool:
    if not watch.last_checked_at:
        return True
    try:
        last_dt = datetime.strptime(watch.last_checked_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (now_utc - last_dt).total_seconds() >= interval_sec


async def monitor_loop(app: Application) -> None:
    config: Config = app.bot_data["config"]
    storage: Storage = app.bot_data["storage"]
    rw: RwClient = app.bot_data["rw"]

    logger.info("Background ticket monitor started (file: %s).", storage.file_path)
    await asyncio.sleep(3)

    while True:
        try:
            active_watches = storage.list_active_watches()
            today = minsk_today()
            now_utc = datetime.now(timezone.utc)

            grouped_due: dict[tuple[str, str, str, str, str, str, str], list[Watch]] = {}

            for w in active_watches:
                try:
                    travel_d = date.fromisoformat(w.travel_date)
                except ValueError:
                    travel_d = today
                if travel_d < today:
                    storage.set_watch_active(w.id, False)
                    try:
                        await app.bot.send_message(
                            chat_id=w.chat_id,
                            text=(
                                f"⌛ Отслеживание <b>#{w.id}</b> "
                                f"({escape(w.from_name)} → {escape(w.to_name)}, {w.date_human}) "
                                "автоматически остановлено — дата поездки прошла."
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                    except TelegramError:
                        pass
                    continue

                user_cfg = storage.get_user(w.user_id, config.default_interval_sec)
                if _is_watch_due(w, user_cfg.check_interval_sec, now_utc):
                    key = (
                        w.from_name, w.from_exp, w.from_esr,
                        w.to_name, w.to_exp, w.to_esr,
                        w.travel_date,
                    )
                    grouped_due.setdefault(key, []).append(w)

            for key, watches in grouped_due.items():
                from_name, from_exp, from_esr, to_name, to_exp, to_esr, travel_date = key
                try:
                    trains = await rw.fetch_route(
                        from_name, from_exp, from_esr,
                        to_name, to_exp, to_esr,
                        travel_date,
                    )
                except Exception as exc:
                    logger.warning("Monitor fetch failed for %s->%s (%s): %s", from_name, to_name, travel_date, exc)
                    continue

                for w in watches:
                    try:
                        user_cfg = storage.get_user(w.user_id, config.default_interval_sec)
                        prev_state = w.last_state()
                        matches = match_trains(w, trains)
                        new_state = build_state_snapshot(matches)

                        notify = should_notify(
                            prev_state,
                            new_state,
                            notify_on_increase=user_cfg.notify_on_increase,
                        )
                        if notify:
                            msg_text = format_alert_message(w, matches)
                            try:
                                await app.bot.send_message(
                                    chat_id=w.chat_id,
                                    text=msg_text,
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=alert_keyboard(w),
                                    disable_web_page_preview=True,
                                )
                                storage.update_watch_check(w.id, new_state, notified=True)
                                logger.info("Alert sent for watch #%d (%s->%s %s)", w.id, w.from_name, w.to_name, w.travel_date)
                            except Forbidden:
                                logger.warning("User %d blocked bot; pausing watch #%d", w.user_id, w.id)
                                storage.set_watch_active(w.id, False)
                            except TelegramError as tg_err:
                                logger.warning("Failed sending alert for watch #%d: %s", w.id, tg_err)
                        else:
                            storage.update_watch_check(w.id, new_state, notified=False)
                    except Exception:
                        logger.exception("Error processing watch #%d", w.id)

                await asyncio.sleep(random.uniform(0.4, 1.1))

        except asyncio.CancelledError:
            logger.info("Background ticket monitor stopped.")
            raise
        except Exception:
            logger.exception("Unexpected error in monitor loop")

        await asyncio.sleep(15)


# ---------------------------------------------------------------------------
# Lifecycle & Application Assembly
# ---------------------------------------------------------------------------

async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Главное меню"),
            BotCommand("watch", "Отслеживать: /watch Откуда Куда Дата [фильтры]"),
            BotCommand("edit", "Изменить отслеживание: /edit ID параметр значение"),
            BotCommand("new", "Новое отслеживание (кнопками)"),
            BotCommand("check", "Проверить расписание сейчас"),
            BotCommand("list", "Мои отслеживания"),
            BotCommand("pause", "Пауза: /pause ID"),
            BotCommand("resume", "Возобновить: /resume ID"),
            BotCommand("delete", "Удалить: /delete ID"),
            BotCommand("interval", "Интервал проверки: /interval минуты"),
            BotCommand("settings", "Настройки"),
            BotCommand("help", "Справка по командам"),
            BotCommand("cancel", "Отменить действие"),
        ]
    )
    app.bot_data["monitor_task"] = asyncio.create_task(monitor_loop(app))
    me = await app.bot.get_me()
    logger.info("Bot started as @%s (id=%s)", me.username, me.id)


async def post_shutdown(app: Application) -> None:
    task: Optional[asyncio.Task[Any]] = app.bot_data.get("monitor_task")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    rw: Optional[RwClient] = app.bot_data.get("rw")
    if rw is not None:
        await rw.close()
    logger.info("Bot shut down cleanly.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception while handling update %s", update, exc_info=context.error)


def build_application(config: Config) -> Application:
    storage = Storage(config.watches_file)
    rw = RwClient(timeout=config.request_timeout_sec)

    app = (
        ApplicationBuilder()
        .token(config.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.bot_data["config"] = config
    app.bot_data["storage"] = storage
    app.bot_data["rw"] = rw

    wiz_conv = ConversationHandler(
        entry_points=[
            CommandHandler("new", cmd_new_watch),
            CommandHandler("check", cmd_quick_check),
            CallbackQueryHandler(cmd_new_watch, pattern=r"^menu:new$"),
            CallbackQueryHandler(cmd_quick_check, pattern=r"^menu:quick$"),
        ],
        states={
            ST_FROM: [
                CallbackQueryHandler(wiz_from_cb, pattern=r"^wfrom:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_from_text),
            ],
            ST_TO: [
                CallbackQueryHandler(wiz_to_cb, pattern=r"^wto:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_to_text),
            ],
            ST_DATE: [
                CallbackQueryHandler(wiz_date_cb, pattern=r"^wdate:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_date_text),
            ],
            ST_TRAIN: [
                CallbackQueryHandler(wiz_train_cb, pattern=r"^wtrain:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_train_text),
            ],
            ST_TIME_RANGE: [
                CallbackQueryHandler(wiz_time_cb, pattern=r"^wtime:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_time_text),
            ],
            ST_CAR_TYPES: [
                CallbackQueryHandler(wiz_car_cb, pattern=r"^wcar:"),
            ],
            ST_MIN_SEATS: [
                CallbackQueryHandler(wiz_seats_cb, pattern=r"^wseats:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, wiz_seats_text),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            CommandHandler("start", cmd_start),
            CallbackQueryHandler(cmd_cancel, pattern=r"^wiz:cancel$"),
            CallbackQueryHandler(cmd_start, pattern=r"^menu:home$"),
        ],
        allow_reentry=True,
    )

    app.add_handler(wiz_conv)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler(["watch", "add"], cmd_watch_text))
    app.add_handler(CommandHandler("edit", cmd_edit_watch))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler(["delete", "del"], cmd_delete))
    app.add_handler(CommandHandler("interval", cmd_interval))
    app.add_handler(CommandHandler("list", show_watch_list))
    app.add_handler(CommandHandler("settings", show_settings))
    app.add_handler(CommandHandler("cancel", cmd_cancel))

    app.add_handler(CallbackQueryHandler(cmd_start, pattern=r"^menu:home$"))
    app.add_handler(CallbackQueryHandler(show_watch_list, pattern=r"^menu:list$"))
    app.add_handler(CallbackQueryHandler(show_settings, pattern=r"^menu:settings$"))
    app.add_handler(CallbackQueryHandler(cmd_help, pattern=r"^menu:help$"))
    app.add_handler(CallbackQueryHandler(watch_action_cb, pattern=r"^watch:"))
    app.add_handler(CallbackQueryHandler(settings_cb, pattern=r"^set:"))

    app.add_error_handler(on_error)
    return app


def main() -> None:
    config = load_config(interactive=True)
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    app = build_application(config)
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
