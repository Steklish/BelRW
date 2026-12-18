"""Async client and HTML parser for pass.rw.by (Belarusian Railway)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://pass.rw.by"
AUTOCOMPLETE_URL = f"{BASE_URL}/ru/ajax/autocomplete/search/"
ROUTE_URL = f"{BASE_URL}/ru/route/"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
    "Referer": f"{BASE_URL}/ru/",
}

CAR_TYPE_NAMES: dict[str, str] = {
    "1": "Общий",
    "2": "Сидячий",
    "3": "Плацкартный",
    "4": "Купейный",
    "5": "Мягкий",
    "6": "СВ",
    "0": "Без нумерации",
}

POPULAR_STATIONS: list[dict[str, str]] = [
    {"value": "Минск", "label": "г. Минск, Беларусь", "exp": "2100000", "esr": "140210"},
    {"value": "Брест", "label": "г. Брест, Беларусь", "exp": "2100200", "esr": "130007"},
    {"value": "Гродно", "label": "ст. Гродно, Беларусь", "exp": "2100070", "esr": "135208"},
    {"value": "Гомель", "label": "г. Гомель, Беларусь", "exp": "2100100", "esr": "150000"},
    {"value": "Витебск", "label": "ст. Витебск, Беларусь", "exp": "2100050", "esr": "160002"},
    {"value": "Могилёв", "label": "г. Могилёв, Беларусь", "exp": "2100150", "esr": "156609"},
    {"value": "Барановичи", "label": "г. Барановичи", "exp": "2100005", "esr": "138901"},
    {"value": "Пинск", "label": "ст. Пинск", "exp": "2100180", "esr": "133202"},
]


@dataclass(frozen=True)
class Station:
    value: str
    label: str
    exp: str
    esr: str


@dataclass(frozen=True)
class SeatGroup:
    car_type: str       # "1".."6", or "0" for unnumbered commuter tickets
    name: str           # e.g. "Плацкартный"
    seats: int          # total seats in this car type (or -1 for unnumbered commuter)
    min_price_byn: Optional[float]
    max_price_byn: Optional[float]
    has_bicycle_only: bool = False

    def price_label(self) -> str:
        if self.min_price_byn is None:
            return ""
        lo = f"{self.min_price_byn:.2f}".replace(".", ",")
        if self.max_price_byn is not None and abs(self.max_price_byn - self.min_price_byn) >= 0.01:
            hi = f"{self.max_price_byn:.2f}".replace(".", ",")
            return f"{lo}–{hi} BYN"
        return f"{lo} BYN"


@dataclass
class TrainInfo:
    number: str
    route: str
    dep_time: str
    arr_time: str
    duration: str
    dep_station: str
    arr_station: str
    disabled: bool
    is_regional_unnumbered: bool
    seat_groups: list[SeatGroup] = field(default_factory=list)
    train_url: Optional[str] = None
    no_seats_text: str = ""

    @property
    def total_numbered_seats(self) -> int:
        return sum(g.seats for g in self.seat_groups if g.seats > 0)

    def seats_for_types(self, allowed_car_types: Optional[set[str]]) -> list[SeatGroup]:
        """Return matching SeatGroups (if allowed_car_types is empty/None, return all)."""
        if not allowed_car_types:
            return [g for g in self.seat_groups if g.seats != 0]
        return [g for g in self.seat_groups if g.car_type in allowed_car_types and g.seats != 0]


def build_route_url(
    from_name: str,
    from_exp: str,
    from_esr: str,
    to_name: str,
    to_exp: str,
    to_esr: str,
    date_str: str,
) -> str:
    params = {
        "from": from_name,
        "from_exp": from_exp,
        "from_esr": from_esr,
        "to": to_name,
        "to_exp": to_exp,
        "to_esr": to_esr,
        "date": date_str,
    }
    return f"{ROUTE_URL}?{urlencode(params)}"


def _parse_price(raw: str | None) -> Optional[float]:
    if not raw:
        return None
    cleaned = raw.replace("\xa0", "").replace(" ", "").replace(",", ".")
    m = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def parse_route_html(html: str) -> list[TrainInfo]:
    """Parse pass.rw.by /ru/route/ HTML into structured TrainInfo list."""
    soup = BeautifulSoup(html, "html.parser")
    wraps = soup.select(".sch-table__row-wrap.js-row")
    trains: list[TrainInfo] = []

    for wrap in wraps:
        classes = set(wrap.get("class") or [])
        disabled = "disabled" in classes
        is_unnumbered = "car_type_0" in classes or "regional_economy" in classes

        num_el = wrap.select_one(".train-number")
        route_el = wrap.select_one(".train-route")
        dep_el = wrap.select_one(".sch-table__time.train-from-time")
        arr_el = wrap.select_one(".sch-table__time.train-to-time")
        dur_el = wrap.select_one(".sch-table__duration")
        dep_st_el = wrap.select_one(".sch-table__station.train-from-name")
        arr_st_el = wrap.select_one(".sch-table__station.train-to-name")
        route_link = wrap.select_one("a.sch-table__route")

        number = num_el.get_text(strip=True) if num_el else ""
        if not number:
            continue

        route = route_el.get_text(" ", strip=True).replace("\xa0", " ") if route_el else ""
        dep_time = dep_el.get_text(strip=True) if dep_el else ""
        arr_time = arr_el.get_text(strip=True) if arr_el else ""
        duration = dur_el.get_text(" ", strip=True) if dur_el else ""
        dep_station = dep_st_el.get_text(" ", strip=True) if dep_st_el else ""
        arr_station = arr_st_el.get_text(" ", strip=True) if arr_st_el else ""

        href = route_link.get("href") if route_link else None
        train_url = (BASE_URL + href) if (href and href.startswith("/")) else href

        # Aggregate ticket rows by car_type
        grouped: dict[str, dict] = {}
        last_name = ""
        items = wrap.select(".sch-table__t-item.has-quant")
        for it in items:
            t_name_el = it.select_one(".sch-table__t-name")
            t_quant_el = it.select_one("a.sch-table__t-quant") or it.select_one(".sch-table__t-quant")
            price_el = it.select_one(".js-price") or it.select_one(".ticket-cost")

            raw_name = t_name_el.get_text(strip=True) if t_name_el else ""
            if raw_name:
                last_name = raw_name

            car_type = ""
            if t_quant_el and t_quant_el.get("data-car-type"):
                car_type = str(t_quant_el.get("data-car-type")).strip()

            quant_text = ""
            if t_quant_el:
                span = t_quant_el.find("span")
                quant_text = span.get_text(strip=True) if span else t_quant_el.get_text(strip=True)
            m_q = re.search(r"\d+", quant_text)
            if not m_q:
                continue
            seats = int(m_q.group(0))
            if seats <= 0:
                continue

            if not car_type:
                # Fallback by Russian name
                lowered = last_name.lower()
                for k, v in CAR_TYPE_NAMES.items():
                    if v.lower() == lowered:
                        car_type = k
                        break
                if not car_type:
                    car_type = "other"

            display_name = CAR_TYPE_NAMES.get(car_type) or last_name or f"Тип {car_type}"

            raw_price = None
            if price_el:
                raw_price = price_el.get("data-cost-byn") or price_el.get_text(strip=True)
            price = _parse_price(raw_price)

            has_bicycle = bool(it.select_one(".svg-tag-bicycle--quantity"))

            bucket = grouped.setdefault(
                car_type,
                {
                    "name": display_name,
                    "seats": 0,
                    "prices": [],
                    "all_bicycle": True,
                },
            )
            bucket["seats"] += seats
            if price is not None:
                bucket["prices"].append(price)
            if not has_bicycle:
                bucket["all_bicycle"] = False

        seat_groups: list[SeatGroup] = []
        for ct, info in grouped.items():
            prices = info["prices"]
            seat_groups.append(
                SeatGroup(
                    car_type=ct,
                    name=info["name"],
                    seats=info["seats"],
                    min_price_byn=min(prices) if prices else None,
                    max_price_byn=max(prices) if prices else None,
                    has_bicycle_only=info["all_bicycle"],
                )
            )

        # Handle unnumbered commuter/regional trains ("Купить билет" without seat counts)
        no_seats_text = ""
        if not seat_groups:
            cell4 = wrap.select_one(".sch-table__cell.cell-4")
            cell4_text = " ".join(cell4.get_text(" ", strip=True).split()) if cell4 else ""
            if is_unnumbered and "w_places" in classes and not disabled:
                price_el = wrap.select_one(".cell-4 .js-price") or wrap.select_one(".cell-4 .ticket-cost")
                p = _parse_price(
                    (price_el.get("data-cost-byn") or price_el.get_text(strip=True)) if price_el else cell4_text
                )
                seat_groups.append(
                    SeatGroup(
                        car_type="0",
                        name="Без нумерации (электричка)",
                        seats=-1,
                        min_price_byn=p,
                        max_price_byn=p,
                    )
                )
            else:
                no_seats_text = cell4_text

        trains.append(
            TrainInfo(
                number=number,
                route=route,
                dep_time=dep_time,
                arr_time=arr_time,
                duration=duration,
                dep_station=dep_station,
                arr_station=arr_station,
                disabled=disabled,
                is_regional_unnumbered=is_unnumbered,
                seat_groups=seat_groups,
                train_url=train_url,
                no_seats_text=no_seats_text,
            )
        )

    return trains


class RwClient:
    """Persistent async HTTP client for pass.rw.by."""

    def __init__(self, timeout: float = 20.0) -> None:
        self._timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            async with self._lock:
                if self._client is None or self._client.is_closed:
                    self._client = httpx.AsyncClient(
                        headers=DEFAULT_HEADERS,
                        timeout=httpx.Timeout(self._timeout),
                        follow_redirects=True,
                        http2=False,
                    )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _get_with_retry(self, url: str, params: dict | None = None, attempts: int = 3) -> httpx.Response:
        client = await self._ensure_client()
        last_err: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                return resp
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_err = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status and 400 <= status < 500 and status != 429:
                    raise
                if attempt < attempts:
                    delay = 1.5 * attempt
                    logger.warning("pass.rw.by request failed (attempt %d/%d): %s", attempt, attempts, exc)
                    await asyncio.sleep(delay)
        assert last_err is not None
        raise last_err

    async def search_stations(self, query: str, limit: int = 8) -> list[Station]:
        query = query.strip()
        if not query:
            return []
        resp = await self._get_with_retry(AUTOCOMPLETE_URL, params={"term": query})
        data = resp.json()
        stations: list[Station] = []
        seen_exp: set[str] = set()
        for item in data:
            exp = str(item.get("exp") or "").strip()
            esr = str(item.get("ecp") or item.get("esr") or "").strip()
            value = str(item.get("value") or "").strip()
            label = str(item.get("label") or value).strip()
            if not exp or not value or exp in seen_exp:
                continue
            seen_exp.add(exp)
            stations.append(Station(value=value, label=label, exp=exp, esr=esr))
            if len(stations) >= limit:
                break
        return stations

    async def fetch_route(
        self,
        from_name: str,
        from_exp: str,
        from_esr: str,
        to_name: str,
        to_exp: str,
        to_esr: str,
        date_str: str,
    ) -> list[TrainInfo]:
        params = {
            "from": from_name,
            "from_exp": from_exp,
            "from_esr": from_esr,
            "to": to_name,
            "to_exp": to_exp,
            "to_esr": to_esr,
            "date": date_str,
        }
        resp = await self._get_with_retry(ROUTE_URL, params=params)
        return parse_route_html(resp.text)
