"""JSON file persistence and watch-matching logic for BelRW bot."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from rw_client import CAR_TYPE_NAMES, SeatGroup, TrainInfo, build_route_url


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class UserSettings:
    user_id: int
    chat_id: int
    check_interval_sec: int = 120
    notify_on_increase: bool = False
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class Watch:
    id: int
    user_id: int
    chat_id: int
    from_name: str
    from_exp: str
    from_esr: str
    to_name: str
    to_exp: str
    to_esr: str
    travel_date: str                 # YYYY-MM-DD
    train_number: Optional[str]      # e.g. "725Ф" or None
    time_from: Optional[str]         # e.g. "08:00" or None
    time_to: Optional[str]           # e.g. "18:00" or None
    car_types: str                   # comma-separated e.g. "3,4" or ""
    min_seats: int
    active: bool
    last_state_map: dict[str, dict[str, int]] = field(default_factory=dict)
    last_checked_at: Optional[str] = None
    last_notified_at: Optional[str] = None
    created_at: str = field(default_factory=utc_now_iso)

    @property
    def car_types_set(self) -> set[str]:
        if not self.car_types:
            return set()
        return {c.strip() for c in self.car_types.split(",") if c.strip()}

    @property
    def car_types_label(self) -> str:
        cts = sorted(self.car_types_set)
        if not cts:
            return "Любой"
        return ", ".join(CAR_TYPE_NAMES.get(c, c) for c in cts)

    @property
    def route_url(self) -> str:
        return build_route_url(
            self.from_name,
            self.from_exp,
            self.from_esr,
            self.to_name,
            self.to_exp,
            self.to_esr,
            self.travel_date,
        )

    @property
    def date_human(self) -> str:
        try:
            dt = datetime.strptime(self.travel_date, "%Y-%m-%d")
            return dt.strftime("%d.%m.%Y")
        except ValueError:
            return self.travel_date

    def last_state(self) -> dict[str, dict[str, int]]:
        return dict(self.last_state_map) if isinstance(self.last_state_map, dict) else {}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Watch:
        return cls(
            id=int(raw["id"]),
            user_id=int(raw["user_id"]),
            chat_id=int(raw["chat_id"]),
            from_name=str(raw["from_name"]),
            from_exp=str(raw["from_exp"]),
            from_esr=str(raw.get("from_esr") or ""),
            to_name=str(raw["to_name"]),
            to_exp=str(raw["to_exp"]),
            to_esr=str(raw.get("to_esr") or ""),
            travel_date=str(raw["travel_date"]),
            train_number=raw.get("train_number") or None,
            time_from=raw.get("time_from") or None,
            time_to=raw.get("time_to") or None,
            car_types=str(raw.get("car_types") or ""),
            min_seats=int(raw.get("min_seats") or 1),
            active=bool(raw.get("active", True)),
            last_state_map=dict(raw.get("last_state_map") or {}),
            last_checked_at=raw.get("last_checked_at") or None,
            last_notified_at=raw.get("last_notified_at") or None,
            created_at=str(raw.get("created_at") or utc_now_iso()),
        )


@dataclass
class MatchedTrain:
    train: TrainInfo
    matched_groups: list[SeatGroup]

    @property
    def total_seats(self) -> int:
        if any(g.seats == -1 for g in self.matched_groups):
            return -1
        return sum(g.seats for g in self.matched_groups if g.seats > 0)


def _time_in_range(dep_time: str, time_from: Optional[str], time_to: Optional[str]) -> bool:
    if not dep_time or len(dep_time) < 5:
        return True
    dep = dep_time[:5]
    if time_from and dep < time_from:
        return False
    if time_to and dep > time_to:
        return False
    return True


def match_trains(watch: Watch, trains: list[TrainInfo]) -> list[MatchedTrain]:
    """Filter trains according to watch criteria."""
    allowed_types = watch.car_types_set
    results: list[MatchedTrain] = []

    for train in trains:
        if train.disabled:
            continue

        if watch.train_number:
            if train.number.strip().upper() != watch.train_number.strip().upper():
                continue

        if not _time_in_range(train.dep_time, watch.time_from, watch.time_to):
            continue

        groups = train.seats_for_types(allowed_types if allowed_types else None)

        # Exclude unnumbered commuter trains unless explicitly requested by train_number or car_type "0"
        if not allowed_types and not watch.train_number:
            groups = [g for g in groups if g.car_type != "0"]

        if not groups:
            continue

        has_unnumbered = any(g.seats == -1 for g in groups)
        total_numbered = sum(g.seats for g in groups if g.seats > 0)
        if not has_unnumbered and total_numbered < watch.min_seats:
            continue

        results.append(MatchedTrain(train=train, matched_groups=groups))

    return results


def build_state_snapshot(matches: list[MatchedTrain]) -> dict[str, dict[str, int]]:
    snap: dict[str, dict[str, int]] = {}
    for m in matches:
        snap[m.train.number] = {g.car_type: g.seats for g in m.matched_groups}
    return snap


def should_notify(
    prev_state: dict[str, dict[str, int]],
    new_state: dict[str, dict[str, int]],
    notify_on_increase: bool = False,
) -> bool:
    """Return True if user should receive an alert for the transition prev_state -> new_state."""
    if not new_state:
        return False
    if not prev_state:
        return True

    for train_num, car_map in new_state.items():
        if train_num not in prev_state:
            return True
        prev_cars = prev_state[train_num]
        for ct, count in car_map.items():
            if ct not in prev_cars:
                return True
            if notify_on_increase and count > prev_cars[ct]:
                return True
    return False


class Storage:
    """Thread-safe atomic JSON file storage for watches and user settings."""

    def __init__(self, file_path: Path) -> None:
        self._file_path = file_path
        self._file_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "next_watch_id": 1,
            "users": {},
            "watches": [],
        }
        self._load()

    @property
    def file_path(self) -> Path:
        return self._file_path

    def _load(self) -> None:
        with self._lock:
            if not self._file_path.is_file():
                self._save()
                return
            try:
                raw = json.loads(self._file_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data["next_watch_id"] = int(raw.get("next_watch_id", 1))
                    self._data["users"] = dict(raw.get("users") or {})
                    self._data["watches"] = list(raw.get("watches") or [])
                    max_id = max((int(w.get("id", 0)) for w in self._data["watches"]), default=0)
                    if self._data["next_watch_id"] <= max_id:
                        self._data["next_watch_id"] = max_id + 1
            except (ValueError, OSError):
                # Keep empty defaults if file is corrupted; avoid crashing startup
                self._save()

    def _save(self) -> None:
        tmp_path = self._file_path.with_suffix(self._file_path.suffix + ".tmp")
        payload = json.dumps(self._data, ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self._file_path)

    def upsert_user(self, user_id: int, chat_id: int, default_interval_sec: int = 120) -> UserSettings:
        key = str(user_id)
        with self._lock:
            raw = self._data["users"].get(key)
            if raw is None:
                user = UserSettings(
                    user_id=user_id,
                    chat_id=chat_id,
                    check_interval_sec=default_interval_sec,
                    notify_on_increase=False,
                    created_at=utc_now_iso(),
                )
                self._data["users"][key] = asdict(user)
                self._save()
                return user
            if int(raw.get("chat_id", 0)) != chat_id:
                raw["chat_id"] = chat_id
                self._save()
            return UserSettings(
                user_id=int(raw["user_id"]),
                chat_id=int(raw["chat_id"]),
                check_interval_sec=int(raw.get("check_interval_sec", default_interval_sec)),
                notify_on_increase=bool(raw.get("notify_on_increase", False)),
                created_at=str(raw.get("created_at", utc_now_iso())),
            )

    def get_user(self, user_id: int, default_interval_sec: int = 120) -> UserSettings:
        key = str(user_id)
        with self._lock:
            raw = self._data["users"].get(key)
            if raw is None:
                return UserSettings(user_id=user_id, chat_id=user_id, check_interval_sec=default_interval_sec)
            return UserSettings(
                user_id=int(raw["user_id"]),
                chat_id=int(raw["chat_id"]),
                check_interval_sec=int(raw.get("check_interval_sec", default_interval_sec)),
                notify_on_increase=bool(raw.get("notify_on_increase", False)),
                created_at=str(raw.get("created_at", utc_now_iso())),
            )

    def set_user_interval(self, user_id: int, interval_sec: int) -> None:
        key = str(user_id)
        with self._lock:
            if key not in self._data["users"]:
                self.upsert_user(user_id, user_id, interval_sec)
            self._data["users"][key]["check_interval_sec"] = int(interval_sec)
            self._save()

    def toggle_notify_on_increase(self, user_id: int) -> bool:
        key = str(user_id)
        with self._lock:
            if key not in self._data["users"]:
                self.upsert_user(user_id, user_id)
            cur = bool(self._data["users"][key].get("notify_on_increase", False))
            self._data["users"][key]["notify_on_increase"] = not cur
            self._save()
            return not cur

    def create_watch(
        self,
        *,
        user_id: int,
        chat_id: int,
        from_name: str,
        from_exp: str,
        from_esr: str,
        to_name: str,
        to_exp: str,
        to_esr: str,
        travel_date: str,
        train_number: Optional[str] = None,
        time_from: Optional[str] = None,
        time_to: Optional[str] = None,
        car_types: str = "",
        min_seats: int = 1,
        initial_state: Optional[dict[str, dict[str, int]]] = None,
    ) -> Watch:
        now = utc_now_iso()
        with self._lock:
            wid = int(self._data["next_watch_id"])
            self._data["next_watch_id"] = wid + 1
            w = Watch(
                id=wid,
                user_id=user_id,
                chat_id=chat_id,
                from_name=from_name,
                from_exp=from_exp,
                from_esr=from_esr,
                to_name=to_name,
                to_exp=to_exp,
                to_esr=to_esr,
                travel_date=travel_date,
                train_number=train_number,
                time_from=time_from,
                time_to=time_to,
                car_types=car_types,
                min_seats=min_seats,
                active=True,
                last_state_map=dict(initial_state) if initial_state is not None else {},
                last_checked_at=now if initial_state is not None else None,
                last_notified_at=None,
                created_at=now,
            )
            self._data["watches"].append(w.to_dict())
            self._save()
            return w

    def list_user_watches(self, user_id: int) -> list[Watch]:
        with self._lock:
            items = [
                Watch.from_dict(r)
                for r in self._data["watches"]
                if int(r["user_id"]) == user_id
            ]
        items.sort(key=lambda w: (not w.active, w.travel_date, -w.id))
        return items

    def list_active_watches(self) -> list[Watch]:
        with self._lock:
            items = [
                Watch.from_dict(r)
                for r in self._data["watches"]
                if bool(r.get("active", True))
            ]
        items.sort(key=lambda w: w.id)
        return items

    def get_watch(self, watch_id: int, user_id: Optional[int] = None) -> Optional[Watch]:
        with self._lock:
            for r in self._data["watches"]:
                if int(r["id"]) == watch_id and (user_id is None or int(r["user_id"]) == user_id):
                    return Watch.from_dict(r)
        return None

    def update_watch(
        self,
        watch_id: int,
        *,
        user_id: Optional[int] = None,
        travel_date: Any = ...,
        train_number: Any = ...,
        time_from: Any = ...,
        time_to: Any = ...,
        car_types: Any = ...,
        min_seats: Any = ...,
        reset_state: bool = True,
    ) -> Optional[Watch]:
        with self._lock:
            for r in self._data["watches"]:
                if int(r["id"]) == watch_id and (user_id is None or int(r["user_id"]) == user_id):
                    if travel_date is not ...:
                        r["travel_date"] = travel_date
                    if train_number is not ...:
                        r["train_number"] = train_number
                    if time_from is not ...:
                        r["time_from"] = time_from
                    if time_to is not ...:
                        r["time_to"] = time_to
                    if car_types is not ...:
                        r["car_types"] = car_types
                    if min_seats is not ...:
                        r["min_seats"] = int(min_seats)
                    if reset_state:
                        r["last_state_map"] = {}
                        r["last_checked_at"] = None
                    self._save()
                    return Watch.from_dict(r)
        return None

    def set_watch_active(self, watch_id: int, active: bool, user_id: Optional[int] = None) -> bool:
        with self._lock:
            for r in self._data["watches"]:
                if int(r["id"]) == watch_id and (user_id is None or int(r["user_id"]) == user_id):
                    r["active"] = bool(active)
                    self._save()
                    return True
        return False

    def delete_watch(self, watch_id: int, user_id: Optional[int] = None) -> bool:
        with self._lock:
            before = len(self._data["watches"])
            self._data["watches"] = [
                r
                for r in self._data["watches"]
                if not (int(r["id"]) == watch_id and (user_id is None or int(r["user_id"]) == user_id))
            ]
            if len(self._data["watches"]) != before:
                self._save()
                return True
        return False

    def update_watch_check(
        self,
        watch_id: int,
        state: dict[str, dict[str, int]],
        notified: bool = False,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            for r in self._data["watches"]:
                if int(r["id"]) == watch_id:
                    r["last_state_map"] = dict(state)
                    r["last_checked_at"] = now
                    if notified:
                        r["last_notified_at"] = now
                    self._save()
                    return
