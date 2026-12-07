"""Maintain hotel resources and calculate whole-stay booking quotes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import datetime
import sqlite3

from boan import db


_MAX_STAY = 365
_MAX_ROOMS = 10_000
_MAX_AMOUNT = 10_000_000_000


class Unavailable(db.DomainError):
    """A correctly formed quote could not be fulfilled."""


def parse_date(value: datetime.date | str) -> datetime.date:
    """Accept business dates and canonical YYYY-MM-DD text."""
    if isinstance(value, datetime.date) and not isinstance(
        value, datetime.datetime
    ):
        return value
    if isinstance(value, str):
        try:
            day = datetime.date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise db.DomainError("日期须采用 YYYY-MM-DD 格式")


def stay_dates(
    check_in: datetime.date | str, check_out: datetime.date | str
) -> tuple[str, ...]:
    """Collect the nights of the half-open stay interval in date order."""
    first = parse_date(check_in)
    count = (parse_date(check_out) - first).days
    if not 1 <= count <= _MAX_STAY:
        raise db.DomainError(f"入住区间须为 1 至 {_MAX_STAY} 晚")
    return tuple(
        (first + datetime.timedelta(days=index)).isoformat()
        for index in range(count)
    )


def _integer(value: int, label: str, minimum: int, maximum: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise db.DomainError(f"{label}须为 {minimum} 至 {maximum} 的整数")
    return value


def _text(value: str, label: str, maximum: int = 120) -> str:
    if not isinstance(value, str) or not value.strip():
        raise db.DomainError(f"{label}不能为空")
    value = value.strip()
    if len(value) > maximum:
        raise db.DomainError(f"{label}最多 {maximum} 个字符")
    return value


def _flag(value: bool, label: str) -> int:
    if not isinstance(value, bool):
        raise db.DomainError(f"{label}须为布尔值")
    return int(value)


def _time(value: str, label: str) -> str:
    try:
        clock = datetime.time.fromisoformat(value)
        if (
            clock.tzinfo is None
            and clock.isoformat(timespec="minutes") == value
        ):
            return value
    except (ValueError, TypeError):
        pass
    raise db.DomainError(f"{label}须采用 HH:MM 格式")


def _facilities(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, Iterable):
        raise db.DomainError("设施须以列表给出")
    normalized = (_text(value, "设施", 40) for value in values)
    result = tuple(dict.fromkeys(normalized))
    if any("," in value for value in result):
        raise db.DomainError("单个设施名称不能含逗号")
    return result


def _hotel(conn: sqlite3.Connection, hotel_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM hotels WHERE id = ?", (hotel_id,)
    ).fetchone()
    if row is None:
        raise db.DomainError("酒店不存在")
    return row


def load_room_type(conn: sqlite3.Connection, room_type_id: str) -> sqlite3.Row:
    """Read the room type together with the current hotel sales policy."""
    row = conn.execute(
        """
        SELECT t.*, h.name AS hotel_name, h.address, h.city, h.stars,
               h.facilities, h.status AS hotel_status, h.frozen,
               h.stopped AS hotel_stopped, h.version AS hotel_version,
               h.check_in_time, h.check_out_time, h.latest_arrival_time
        FROM room_types t JOIN hotels h ON h.id = t.hotel_id
        WHERE t.id = ?
        """,
        (room_type_id,),
    ).fetchone()
    if row is None:
        raise db.DomainError("房型不存在")
    return row


def _night(
    day: str,
    row: sqlite3.Row | None,
    room_type: sqlite3.Row,
    rooms: int,
    retained: int,
) -> dict:
    added = max(0, rooms - retained)
    if row is None:
        raise Unavailable(f"{day} 未开放库存")
    if added and (
        room_type["hotel_status"] != "approved"
        or room_type["frozen"]
        or room_type["hotel_stopped"]
        or room_type["stopped"]
        or row["stopped"]
    ):
        raise Unavailable(f"{day} 不接受新增预订")
    remaining = row["capacity"] - row["occupied"]
    if remaining < added:
        raise Unavailable(f"{day} 余量不足 {added} 间")
    price = row["price"]
    if price is None:
        price = room_type["base_price"]
    return {
        "day": day,
        "unit_price": price,
        "room_count": rooms,
        "subtotal": price * rooms,
        "available": remaining + retained,
        "version": row["version"],
    }


def _quote_token(result: dict) -> str:
    terms = (
        result["hotel_id"],
        result["room_type_id"],
        result["hotel_version"],
        result["room_type_version"],
        result["check_in"],
        result["check_out"],
        result["room_count"],
        result["guest_count"],
        [
            (night["day"], night["version"], night["unit_price"])
            for night in result["nights"]
        ],
    )
    return db.fingerprint(terms)


def quote(
    conn: sqlite3.Connection,
    room_type_id: str,
    check_in: datetime.date | str,
    check_out: datetime.date | str,
    rooms: int,
    guests: int,
    *,
    retained: Mapping[str, int] | None = None,
) -> dict:
    """Quote each night, checking fresh supply for its net increment.

    Args:
        conn: Open read or write transaction shared with the caller.
        room_type_id: Identifier for the requested room type.
        check_in: First night, as a date or an ISO business date.
        check_out: Exclusive end date.
        rooms: Whole rooms of this type to book.
        guests: Total occupants of the booking.
        retained: Existing same-type room counts by date during an exchange.

    Returns:
        Room type, policy times, itemized price, availability and quote token.

    Raises:
        Unavailable: One or more nights cannot supply the requested rooms.
        db.DomainError: Input does not identify a valid room type or stay.
    """
    nights = stay_dates(check_in, check_out)
    room_type = load_room_type(conn, room_type_id)
    _integer(rooms, "房间数", 1, _MAX_ROOMS)
    _integer(guests, "入住人数", 1, rooms * room_type["guest_capacity"])
    rows = {
        row["day"]: row
        for row in conn.execute(
            """
            SELECT * FROM inventory
            WHERE room_type_id = ? AND day BETWEEN ? AND ?
            """,
            (room_type_id, nights[0], nights[-1]),
        )
    }
    held = retained if retained is not None else {}
    lines = [
        _night(day, rows.get(day), room_type, rooms, held.get(day, 0))
        for day in nights
    ]
    result = {
        "hotel_id": room_type["hotel_id"],
        "hotel_name": room_type["hotel_name"],
        "room_type_id": room_type_id,
        "room_type_name": room_type["name"],
        "check_in": nights[0],
        "check_out": parse_date(check_out).isoformat(),
        "room_count": rooms,
        "guest_count": guests,
        "hotel_version": room_type["hotel_version"],
        "room_type_version": room_type["version"],
        "check_in_time": room_type["check_in_time"],
        "check_out_time": room_type["check_out_time"],
        "latest_arrival_time": room_type["latest_arrival_time"],
        "nights": lines,
        "total": sum(line["subtotal"] for line in lines),
        "available": min(line["available"] for line in lines),
    }
    result["token"] = _quote_token(result)
    return result


class Catalog:
    """Publish room search and authorized hotel maintenance operations."""

    def __init__(self, store: db.Store):
        self.store = store

    def quote(
        self,
        room_type_id: str,
        check_in: datetime.date | str,
        check_out: datetime.date | str,
        rooms: int,
        guests: int,
    ) -> dict:
        """Return a price preview with all nights eligible for sale."""
        with self.store.read() as conn:
            return quote(conn, room_type_id, check_in, check_out, rooms, guests)

    def search(
        self,
        city: str,
        check_in: datetime.date | str,
        check_out: datetime.date | str,
        rooms: int,
        guests: int,
        *,
        hotel_id: str | None = None,
        room_type_id: str | None = None,
        bed_type: str | None = None,
        min_total: int | None = None,
        max_total: int | None = None,
        stars: int | None = None,
        facilities: Iterable[str] = (),
        page: int = 1,
        page_size: int = 20,
        descending: bool = False,
    ) -> dict:
        """Return a page from all matching sellable room types."""
        city = _text(city, "城市")
        nights = stay_dates(check_in, check_out)
        _integer(rooms, "房间数", 1, _MAX_ROOMS)
        _integer(guests, "入住人数", 1, _MAX_ROOMS * 20)
        lower = 0 if min_total is None else min_total
        upper = _MAX_AMOUNT * _MAX_ROOMS * len(nights)
        if max_total is not None:
            upper = _integer(max_total, "最高总价", 0, upper)
        _integer(lower, "最低总价", 0, upper)
        _integer(page, "页码", 1, 1_000_000)
        _integer(page_size, "每页条数", 1, 100)
        _flag(descending, "价格降序")
        if stars is not None:
            _integer(stars, "星级", 1, 5)
        required = set(_facilities(facilities))
        with self.store.read() as conn:
            items = self._search_quotes(
                conn,
                city,
                check_in,
                check_out,
                rooms,
                guests,
                hotel_id,
                room_type_id,
                bed_type,
                stars,
                required,
            )
        items = [item for item in items if lower <= item["total"] <= upper]
        items.sort(
            key=lambda item: (
                -item["total"] if descending else item["total"],
                item["hotel_id"],
                item["room_type_id"],
            )
        )
        offset = (page - 1) * page_size
        return {
            "items": items[offset : offset + page_size],
            "total_results": len(items),
            "page": page,
            "page_size": page_size,
        }

    def _search_quotes(
        self,
        conn: sqlite3.Connection,
        city: str,
        check_in: datetime.date | str,
        check_out: datetime.date | str,
        rooms: int,
        guests: int,
        hotel_id: str | None,
        room_type_id: str | None,
        bed_type: str | None,
        stars: int | None,
        facilities: set[str],
    ) -> list[dict]:
        rows = conn.execute(
            """
            SELECT t.id, t.bed_type, h.address, h.stars, h.facilities
            FROM hotels h JOIN room_types t ON t.hotel_id = h.id
            WHERE h.city = ? COLLATE NOCASE AND h.status = 'approved'
              AND h.stopped = 0 AND h.frozen = 0 AND t.stopped = 0
              AND t.guest_capacity * ? >= ?
              AND (? IS NULL OR h.id = ?)
              AND (? IS NULL OR t.id = ?)
              AND (? IS NULL OR t.bed_type = ? COLLATE NOCASE)
              AND (? IS NULL OR h.stars = ?)
            """,
            (
                city,
                rooms,
                guests,
                hotel_id,
                hotel_id,
                room_type_id,
                room_type_id,
                bed_type,
                bed_type,
                stars,
                stars,
            ),
        )
        items = []
        for row in rows:
            offered = [name for name in row["facilities"].split(",") if name]
            if not facilities.issubset(offered):
                continue
            try:
                result = quote(
                    conn, row["id"], check_in, check_out, rooms, guests
                )
            except Unavailable:
                continue
            result.update(
                address=row["address"],
                stars=row["stars"],
                facilities=offered,
                bed_type=row["bed_type"],
            )
            items.append(result)
        return items

    def save_hotel(
        self,
        actor: db.Actor,
        hotel_id: str,
        *,
        name: str,
        city: str,
        address: str,
        stars: int = 3,
        facilities: Iterable[str] = (),
        check_in_time: str = "14:00",
        check_out_time: str = "12:00",
        latest_arrival_time: str = "00:00",
    ) -> dict:
        """Create a pending hotel or edit its profile within manager scope."""
        hotel_id = _text(hotel_id, "酒店编号")
        db.require(actor, "manager", hotel_id=hotel_id)
        fields = {
            "name": _text(name, "酒店名称"),
            "city": _text(city, "城市"),
            "address": _text(address, "酒店地址", 300),
            "stars": _integer(stars, "星级", 1, 5),
            "facilities": ",".join(_facilities(facilities)),
            "check_in_time": _time(check_in_time, "入住时间"),
            "check_out_time": _time(check_out_time, "退房时间"),
            "latest_arrival_time": _time(latest_arrival_time, "最晚到店时间"),
        }
        with self.store.write() as conn:
            conn.execute(
                """
                INSERT INTO hotels
                    (id, name, city, address, stars, facilities,
                     check_in_time, check_out_time, latest_arrival_time,
                     status, frozen, stopped, version)
                VALUES
                    (:id, :name, :city, :address, :stars, :facilities,
                     :check_in_time, :check_out_time, :latest_arrival_time,
                     'pending', 0, 0, 1)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name, city = excluded.city,
                    address = excluded.address, stars = excluded.stars,
                    facilities = excluded.facilities,
                    check_in_time = excluded.check_in_time,
                    check_out_time = excluded.check_out_time,
                    latest_arrival_time = excluded.latest_arrival_time,
                    version = hotels.version + 1
                """,
                {"id": hotel_id, **fields},
            )
            result = dict(_hotel(conn, hotel_id))
            db.audit(
                conn, actor, "hotel.save", hotel_id, fields, self.store.clock()
            )
        return result

    def submit_hotel(self, actor: db.Actor, hotel_id: str) -> dict:
        """Return a rejected or delisted hotel to pending review."""
        db.require(actor, "manager", hotel_id=hotel_id)
        with self.store.write() as conn:
            hotel = _hotel(conn, hotel_id)
            previous = hotel["status"]
            if previous == "pending":
                return dict(hotel)
            if previous not in ("rejected", "delisted"):
                raise db.DomainError("该审核状态不能重新提交")
            conn.execute(
                """
                UPDATE hotels SET status = 'pending', version = version + 1
                WHERE id = ?
                """,
                (hotel_id,),
            )
            db.audit(
                conn,
                actor,
                "hotel.submit",
                hotel_id,
                {"previous": previous},
                self.store.clock(),
            )
            return dict(_hotel(conn, hotel_id))

    def review_hotel(
        self, actor: db.Actor, hotel_id: str, status: str, reason: str
    ) -> dict:
        """Record an authorized approval, rejection or delisting."""
        db.require(actor, "platform")
        reason = _text(reason, "审核理由", 500)
        allowed = {
            "pending": ("approved", "rejected"),
            "approved": ("delisted",),
        }
        with self.store.write() as conn:
            now = self.store.clock()
            db.require_verified(actor, now)
            previous = _hotel(conn, hotel_id)["status"]
            if status not in allowed.get(previous, ()):
                raise db.DomainError("当前审核状态不允许该操作")
            conn.execute(
                """
                UPDATE hotels SET status = ?, version = version + 1
                WHERE id = ?
                """,
                (status, hotel_id),
            )
            db.audit(
                conn,
                actor,
                "hotel.review",
                hotel_id,
                {"previous": previous, "status": status, "reason": reason},
                now,
            )
            return dict(_hotel(conn, hotel_id))

    def save_room_type(
        self,
        actor: db.Actor,
        room_type_id: str,
        *,
        hotel_id: str,
        name: str,
        bed_type: str,
        guest_capacity: int,
        base_price: int,
    ) -> dict:
        """Create or update a room type in its original hotel."""
        db.require(actor, "manager", hotel_id=hotel_id)
        room_type_id = _text(room_type_id, "房型编号")
        name = _text(name, "房型名称")
        bed_type = _text(bed_type, "床型")
        _integer(guest_capacity, "每间人数", 1, 20)
        _integer(base_price, "基础房价（分）", 1, _MAX_AMOUNT)
        with self.store.write() as conn:
            now = self.store.clock()
            db.require_verified(actor, now)
            _hotel(conn, hotel_id)
            previous = conn.execute(
                "SELECT hotel_id FROM room_types WHERE id = ?", (room_type_id,)
            ).fetchone()
            if previous is not None and previous["hotel_id"] != hotel_id:
                raise db.DomainError("房型编号已被其他酒店使用")
            conn.execute(
                """
                INSERT INTO room_types
                    (id, hotel_id, name, bed_type, guest_capacity, base_price,
                     stopped, version)
                VALUES (?, ?, ?, ?, ?, ?, 0, 1)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name, bed_type = excluded.bed_type,
                    guest_capacity = excluded.guest_capacity,
                    base_price = excluded.base_price,
                    version = room_types.version + 1
                """,
                (
                    room_type_id,
                    hotel_id,
                    name,
                    bed_type,
                    guest_capacity,
                    base_price,
                ),
            )
            details = {
                "hotel_id": hotel_id,
                "guest_capacity": guest_capacity,
                "base_price": base_price,
            }
            db.audit(conn, actor, "room_type.save", room_type_id, details, now)
            return dict(load_room_type(conn, room_type_id))

    def set_day(
        self,
        actor: db.Actor,
        room_type_id: str,
        day: datetime.date | str,
        *,
        capacity: int | None = None,
        price: int | None = None,
        stopped: bool | None = None,
        use_base_price: bool = False,
    ) -> dict:
        """Set daily terms without deleting active allocations or capacity."""
        db.require(actor, "manager")
        day = parse_date(day).isoformat()
        _flag(use_base_price, "恢复基础价")
        if not use_base_price and all(
            value is None for value in (capacity, price, stopped)
        ):
            raise db.DomainError("请选择要修改的日历字段")
        if use_base_price and price is not None:
            raise db.DomainError("请选择日期价或恢复基础价")
        with self.store.write() as conn:
            now = self.store.clock()
            room_type = load_room_type(conn, room_type_id)
            db.require(actor, "manager", hotel_id=room_type["hotel_id"])
            db.require_verified(actor, now)
            current = self._inventory_day(conn, room_type_id, day)
            settings = self._day_settings(
                current, capacity, price, stopped, use_base_price
            )
            if current is not None and all(
                current[key] == value for key, value in settings.items()
            ):
                return self._calendar_entry(current, room_type["base_price"])
            conn.execute(
                """
                INSERT INTO inventory
                    (room_type_id, day, capacity, occupied, stopped, price,
                     version)
                VALUES
                    (:room_type_id, :day, :capacity, 0, :stopped, :price, 1)
                ON CONFLICT(room_type_id, day) DO UPDATE SET
                    capacity = excluded.capacity, stopped = excluded.stopped,
                    price = excluded.price, version = inventory.version + 1
                """,
                {"room_type_id": room_type_id, "day": day, **settings},
            )
            db.audit(
                conn,
                actor,
                "inventory.update",
                f"{room_type_id}/{day}",
                settings,
                now,
            )
            updated = self._inventory_day(conn, room_type_id, day)
            return self._calendar_entry(updated, room_type["base_price"])

    def _inventory_day(
        self, conn: sqlite3.Connection, room_type_id: str, day: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM inventory WHERE room_type_id = ? AND day = ?",
            (room_type_id, day),
        ).fetchone()

    def _day_settings(
        self,
        current: sqlite3.Row | None,
        capacity: int | None,
        price: int | None,
        stopped: bool | None,
        use_base_price: bool,
    ) -> dict:
        if current is None and capacity is None:
            raise db.DomainError("首次配置该日时须填写容量")
        original = (
            current
            if current is not None
            else {
                "occupied": 0,
                "stopped": 0,
                "price": None,
            }
        )
        if capacity is None:
            capacity = original["capacity"]
        _integer(capacity, "容量", 0, _MAX_ROOMS)
        if capacity < original["occupied"]:
            raise db.DomainError(
                f"容量不能低于已占用的 {original['occupied']} 间"
            )
        if price is not None:
            _integer(price, "当日房价（分）", 1, _MAX_AMOUNT)
        elif not use_base_price:
            price = original["price"]
        return {
            "capacity": capacity,
            "stopped": (
                original["stopped"]
                if stopped is None
                else _flag(stopped, "停售")
            ),
            "price": price,
        }

    def set_stop(
        self,
        actor: db.Actor,
        hotel_id: str,
        stopped: bool,
        *,
        room_type_id: str | None = None,
    ) -> dict:
        """Toggle ordinary stop-sale at the hotel or room-type level."""
        db.require(actor, "manager", hotel_id=hotel_id)
        flag = _flag(stopped, "停售")
        with self.store.write() as conn:
            now = self.store.clock()
            db.require_verified(actor, now)
            if room_type_id is None:
                result = self._stop_hotel(conn, hotel_id, flag)
                subject = hotel_id
            else:
                result = self._stop_room_type(
                    conn, hotel_id, room_type_id, flag
                )
                subject = room_type_id
            db.audit(
                conn,
                actor,
                "catalog.stop",
                subject,
                {
                    "stopped": stopped,
                    "level": ("hotel" if room_type_id is None else "room_type"),
                },
                now,
            )
        return result

    def _stop_hotel(
        self, conn: sqlite3.Connection, hotel_id: str, flag: int
    ) -> dict:
        current = _hotel(conn, hotel_id)
        if current["stopped"] != flag:
            conn.execute(
                """
                UPDATE hotels SET stopped = ?, version = version + 1
                WHERE id = ?
                """,
                (flag, hotel_id),
            )
        return dict(_hotel(conn, hotel_id))

    def _stop_room_type(
        self,
        conn: sqlite3.Connection,
        hotel_id: str,
        room_type_id: str,
        flag: int,
    ) -> dict:
        current = load_room_type(conn, room_type_id)
        if current["hotel_id"] != hotel_id:
            raise db.DomainError("房型不属于该酒店")
        if current["stopped"] != flag:
            conn.execute(
                """
                UPDATE room_types SET stopped = ?, version = version + 1
                WHERE id = ?
                """,
                (flag, room_type_id),
            )
        return dict(load_room_type(conn, room_type_id))

    def _calendar_entry(self, row: sqlite3.Row, base_price: int) -> dict:
        result = dict(row)
        result["remaining"] = row["capacity"] - row["occupied"]
        result["effective_price"] = (
            base_price if row["price"] is None else row["price"]
        )
        return result

    def calendar(
        self,
        actor: db.Actor,
        room_type_id: str,
        check_in: datetime.date | str,
        check_out: datetime.date | str,
    ) -> list[dict]:
        """Read configured inventory and effective prices in date order."""
        db.require(actor, "manager", "platform")
        dates = stay_dates(check_in, check_out)
        with self.store.read() as conn:
            room_type = load_room_type(conn, room_type_id)
            db.require(
                actor, "manager", "platform", hotel_id=room_type["hotel_id"]
            )
            rows = conn.execute(
                """
                SELECT * FROM inventory
                WHERE room_type_id = ? AND day BETWEEN ? AND ?
                ORDER BY day
                """,
                (room_type_id, dates[0], dates[-1]),
            )
            return [
                self._calendar_entry(row, room_type["base_price"])
                for row in rows
            ]

    def _room(self, conn: sqlite3.Connection, room_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM rooms WHERE id = ?", (room_id,)
        ).fetchone()
        if row is None:
            raise db.DomainError("客房不存在")
        return row

    def save_room(
        self, actor: db.Actor, room_id: str, room_type_id: str, number: str
    ) -> dict:
        """Register a physical room for manual assignment at check-in."""
        db.require(actor, "manager")
        room_id = _text(room_id, "客房编号")
        number = _text(number, "门牌号", 30)
        with self.store.write() as conn:
            room_type = load_room_type(conn, room_type_id)
            hotel_id = room_type["hotel_id"]
            db.require(actor, "manager", hotel_id=hotel_id)
            duplicate = conn.execute(
                """
                SELECT id FROM rooms WHERE hotel_id = ? AND number = ?
                """,
                (hotel_id, number),
            ).fetchone()
            if duplicate is not None and duplicate["id"] != room_id:
                raise db.DomainError("本店门牌号已登记")
            existing = conn.execute(
                "SELECT * FROM rooms WHERE id = ?", (room_id,)
            ).fetchone()
            if existing is not None:
                if (existing["hotel_id"], existing["room_type_id"]) != (
                    hotel_id,
                    room_type_id,
                ):
                    raise db.DomainError("客房不能更换酒店或房型")
                if existing["status"] == "occupied":
                    raise db.DomainError("已入住客房不能修改资料")
            conn.execute(
                """
                INSERT INTO rooms (id, hotel_id, room_type_id, number, status)
                VALUES (?, ?, ?, ?, 'ready')
                ON CONFLICT(id) DO UPDATE SET number = excluded.number
                """,
                (room_id, hotel_id, room_type_id, number),
            )
            db.audit(
                conn,
                actor,
                "room.save",
                room_id,
                {"number": number},
                self.store.clock(),
            )
            return dict(self._room(conn, room_id))

    def set_room_status(
        self, actor: db.Actor, room_id: str, status: str
    ) -> dict:
        """Record cleaning completion or maintenance for a vacant room."""
        db.require(actor, "manager")
        if status not in ("ready", "dirty", "maintenance"):
            raise db.DomainError("请选择可入住、待整备或维修")
        with self.store.write() as conn:
            current = self._room(conn, room_id)
            db.require(actor, "manager", hotel_id=current["hotel_id"])
            if current["status"] == "occupied":
                raise db.DomainError("已入住客房不能修改房态")
            if current["status"] == status:
                return dict(current)
            conn.execute(
                "UPDATE rooms SET status = ? WHERE id = ?", (status, room_id)
            )
            db.audit(
                conn,
                actor,
                "room.status",
                room_id,
                {"previous": current["status"], "status": status},
                self.store.clock(),
            )
            return dict(self._room(conn, room_id))

    def rooms(self, actor: db.Actor, hotel_id: str) -> list[dict]:
        """List physical rooms in their hotel, ordered by door number."""
        db.require(actor, "manager", "staff", "platform", hotel_id=hotel_id)
        with self.store.read() as conn:
            _hotel(conn, hotel_id)
            rows = conn.execute(
                """
                SELECT * FROM rooms WHERE hotel_id = ? ORDER BY number, id
                """,
                (hotel_id,),
            )
            return [dict(row) for row in rows]
