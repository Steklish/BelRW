"""Telegram HTML formatting helpers for BelRW bot."""

from __future__ import annotations

from html import escape
from typing import Iterable

from rw_client import SeatGroup, TrainInfo
from storage import MatchedTrain, Watch


def _seat_word(n: int) -> str:
    n_abs = abs(n) % 100
    if 11 <= n_abs <= 19:
        return "мест"
    last = n_abs % 10
    if last == 1:
        return "место"
    if 2 <= last <= 4:
        return "места"
    return "мест"


def format_seat_group(g: SeatGroup) -> str:
    price = f" ({g.price_label()})" if g.price_label() else ""
    if g.seats == -1:
        return f"• {escape(g.name)}: есть билеты{price}"
    bike = " 🚲" if g.has_bicycle_only else ""
    return f"• {escape(g.name)}: <b>{g.seats}</b> {_seat_word(g.seats)}{price}{bike}"


def format_train_line(train: TrainInfo) -> str:
    status = ""
    if train.disabled:
        status = " <i>(отправился)</i>"
    header = (
        f"🚆 <b>{escape(train.number)}</b>  "
        f"<code>{escape(train.dep_time)} → {escape(train.arr_time)}</code> "
        f"({escape(train.duration)}){status}"
    )
    if train.disabled:
        return header
    if not train.seat_groups:
        note = train.no_seats_text or "Мест нет"
        return f"{header}\n   └ ❌ {escape(note)}"
    parts = [format_seat_group(g) for g in train.seat_groups]
    return header + "\n   " + "\n   ".join(parts)


def format_schedule_preview(
    from_name: str,
    to_name: str,
    date_human: str,
    trains: list[TrainInfo],
    limit: int = 18,
) -> str:
    title = f"📅 <b>{escape(from_name)} → {escape(to_name)}</b> ({escape(date_human)})\n"
    if not trains:
        return (
            title
            + "\nПоездов на эту дату не найдено (возможно, продажа ещё не открыта или нет прямых рейсов)."
        )

    active_trains = [t for t in trains if not t.disabled]
    shown = active_trains[:limit] if active_trains else trains[:limit]

    lines = [title]
    for t in shown:
        lines.append(format_train_line(t))

    remaining = len(active_trains) - len(shown)
    if remaining > 0:
        lines.append(f"\n<i>…и ещё {remaining} поездов</i>")
    return "\n\n".join(lines)


def format_watch_summary(w: Watch) -> str:
    state_icon = "🟢 Активно" if w.active else "⏸ На паузе"
    train_filter = f"Поезд <b>{escape(w.train_number)}</b>" if w.train_number else "Любой поезд"
    time_filter = ""
    if w.time_from or w.time_to:
        t_from = w.time_from or "00:00"
        t_to = w.time_to or "23:59"
        time_filter = f"\n🕒 Время отправления: <code>{escape(t_from)}–{escape(t_to)}</code>"

    last_snap = w.last_state()
    if last_snap:
        total = sum(
            cnt for cars in last_snap.values() for cnt in cars.values() if cnt > 0
        )
        found_str = f"🎟 Сейчас найдено: <b>{len(last_snap)}</b> поезд(ов), мест: <b>{total}</b>"
    elif w.last_checked_at:
        found_str = "🔎 Пока подходящих мест нет"
    else:
        found_str = "⏳ Ожидает первой проверки"

    return (
        f"<b>#{w.id}</b> · {state_icon}\n"
        f"📍 <b>{escape(w.from_name)} → {escape(w.to_name)}</b>\n"
        f"📅 Дата: <b>{escape(w.date_human)}</b>\n"
        f"🚆 Фильтр: {train_filter}{time_filter}\n"
        f"💺 Вагон: <b>{escape(w.car_types_label)}</b> · от <b>{w.min_seats}</b> {_seat_word(w.min_seats)}\n"
        f"{found_str}"
    )


def format_alert_message(watch: Watch, matches: Iterable[MatchedTrain], header_prefix: str = "🎉 <b>Появились билеты БЖД!</b>") -> str:
    matches_list = list(matches)
    lines = [
        header_prefix,
        f"📍 <b>{escape(watch.from_name)} → {escape(watch.to_name)}</b> · <b>{escape(watch.date_human)}</b>",
        f"🔎 Отслеживание #{watch.id} (вагон: {escape(watch.car_types_label)}, от {watch.min_seats} {_seat_word(watch.min_seats)})",
        "",
    ]

    for m in matches_list[:10]:
        t = m.train
        lines.append(
            f"🚆 <b>{escape(t.number)}</b>  <code>{escape(t.dep_time)} → {escape(t.arr_time)}</code> ({escape(t.duration)})"
        )
        for g in m.matched_groups:
            lines.append("  " + format_seat_group(g))
        lines.append("")

    if len(matches_list) > 10:
        lines.append(f"<i>…и ещё {len(matches_list) - 10} подходящих поездов</i>")

    return "\n".join(lines).strip()
