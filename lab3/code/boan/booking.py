"""Order commands and transaction-local room-type allocations."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3

from boan import catalog
from boan import db
from boan import ledger


_CUSTOMER = "customer"
_POLICY = {
    "free_cancel_hours": 24,
    "late_cancellation": "first_night",
    "no_show": "first_night",
    "early_checkout": "used_nights",
}


def _order(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM orders WHERE id=?", (order_id,)
    ).fetchone()
    if row is None:
        raise db.DomainError("未找到订单")
    return row


def _visible(actor: db.Actor, order: sqlite3.Row) -> None:
    db.require(
        actor,
        "customer",
        "staff",
        "manager",
        "platform",
        hotel_id=order["hotel_id"],
    )
    if actor.role == _CUSTOMER and order["customer_id"] != actor.id:
        raise db.DomainError("顾客只可查看和操作本人订单")


def _view(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["guests"] = json.loads(result["guests"])
    return result


def _latest(conn: sqlite3.Connection, order_id: str) -> dict:
    row = conn.execute(
        "SELECT snapshot FROM order_versions WHERE order_id=?"
        " ORDER BY version DESC LIMIT 1",
        (order_id,),
    ).fetchone()
    return json.loads(row["snapshot"]) if row else {}


def snapshot(
    conn: sqlite3.Connection,
    order_id: str,
    now: dt.datetime,
    nights: list[dict] | None = None,
    *,
    quotation: dict | None = None,
) -> dict:
    """Append the current order version with its immutable prices and policy."""
    row = _order(conn, order_id)
    prior = _latest(conn, order_id)
    result = _view(row)
    names = (
        "hotel_name",
        "room_type_name",
        "check_in_time",
        "check_out_time",
        "latest_arrival_time",
    )
    values = quotation if quotation is not None else prior
    result.update({name: values[name] for name in names})
    result["policy"] = dict(_POLICY)
    if nights is None:
        result["nights"] = prior["nights"]
    else:
        result["nights"] = [
            {
                key: entry[key]
                for key in (
                    "day",
                    "unit_price",
                    "room_count",
                    "subtotal",
                    "version",
                )
            }
            for entry in nights
        ]
    conn.execute(
        "INSERT INTO order_versions(order_id,version,snapshot,created_at) "
        "VALUES (?,?,?,?)",
        (order_id, row["version"], db.as_json(result), db.timestamp(now)),
    )
    return result


def _record_allocation(
    conn: sqlite3.Connection,
    order_id: str,
    room_type: str,
    day: str,
    delta: int,
    moment: dt.datetime,
) -> None:
    conn.execute(
        "INSERT INTO allocation_events(order_id,room_type_id,day,delta,"
        "created_at)"
        " VALUES (?,?,?,?,?)",
        (order_id, room_type, day, delta, db.timestamp(moment)),
    )


def _take(
    conn: sqlite3.Connection,
    order_id: str,
    room_type: str,
    day: str,
    count: int,
    moment: dt.datetime,
) -> None:
    update = conn.execute(
        "UPDATE inventory SET occupied=occupied+?"
        " WHERE room_type_id=? AND day=? AND capacity-occupied>=?",
        (count, room_type, day, count),
    )
    if update.rowcount != 1:
        raise db.DomainError(f"{day} 库存不足")
    conn.execute(
        "INSERT INTO allocations(order_id,room_type_id,day,quantity) VALUES (?,"
        "?,?,?)"
        " ON CONFLICT(order_id,room_type_id,day) DO UPDATE"
        " SET quantity=allocations.quantity+excluded.quantity",
        (order_id, room_type, day, count),
    )
    _record_allocation(conn, order_id, room_type, day, count, moment)


def _give_back(
    conn: sqlite3.Connection, row: sqlite3.Row, moment: dt.datetime
) -> None:
    conn.execute(
        "UPDATE inventory SET occupied=occupied-? WHERE room_type_id=? AND "
        "day=?",
        (row["quantity"], row["room_type_id"], row["day"]),
    )
    conn.execute(
        "DELETE FROM allocations WHERE order_id=? AND room_type_id=? AND day=?",
        (row["order_id"], row["room_type_id"], row["day"]),
    )
    _record_allocation(
        conn,
        row["order_id"],
        row["room_type_id"],
        row["day"],
        -row["quantity"],
        moment,
    )


def release(
    conn: sqlite3.Connection,
    order_id: str,
    from_day: str | None = None,
    *,
    moment: dt.datetime | None = None,
) -> None:
    """Release every still-held night on or after the supplied business date."""
    removal_time = moment if moment is not None else db.now()
    rows = conn.execute(
        "SELECT * FROM allocations WHERE order_id=? AND day>=? ORDER BY day",
        (order_id, from_day or ""),
    ).fetchall()
    for row in rows:
        _give_back(conn, row, removal_time)


def expire_pending(
    conn: sqlite3.Connection, now: dt.datetime, *, hotel_id: str | None = None
) -> list[str]:
    """Cancel due unpaid orders and return the affected IDs."""
    rows = conn.execute(
        "SELECT o.id,h.frozen FROM orders AS o JOIN hotels AS h ON "
        "h.id=o.hotel_id"
        " WHERE o.status='pending' AND (o.pay_deadline<=? OR h.frozen=1)"
        " AND (? IS NULL OR o.hotel_id=?) ORDER BY o.id",
        (db.timestamp(now), hotel_id, hotel_id),
    ).fetchall()
    expired = []
    for row in rows:
        order_id = row["id"]
        conn.execute(
            "UPDATE orders SET status='cancelled',version=version+1 WHERE id=?",
            (order_id,),
        )
        release(conn, order_id, moment=now)
        snapshot(conn, order_id, now)
        reason = "hotel_freeze" if row["frozen"] else "payment_deadline"
        db.audit(
            conn, None, "expire_payment", order_id, {"reason": reason}, now
        )
        expired.append(order_id)
    return expired


def _clock_on(day: str, value: str) -> dt.datetime:
    return dt.datetime.combine(
        dt.date.fromisoformat(day), dt.time.fromisoformat(value), db.SHANGHAI
    )


def _times(quotation: dict) -> tuple[dt.datetime, dt.datetime, dt.datetime]:
    start = _clock_on(quotation["check_in"], quotation["check_in_time"])
    arrival = _clock_on(quotation["check_in"], quotation["latest_arrival_time"])
    if arrival <= start:
        arrival += dt.timedelta(days=1)
    departure = _clock_on(quotation["check_out"], quotation["check_out_time"])
    if start >= departure or arrival >= departure:
        raise db.DomainError("到店时间须早于离店时间")
    return start, arrival, departure


def _validate_guests(guests: list[str]) -> list[str]:
    if (
        not isinstance(guests, list)
        or not guests
        or any(
            not isinstance(name, str) or not 1 <= len(name.strip()) <= 60
            for name in guests
        )
    ):
        raise db.DomainError(
            "请填写每位入住人的姓名，每个姓名为 1 至 60 个字符"
        )
    return [name.strip() for name in guests]


def _check_token(quotation: dict, token: str) -> None:
    if quotation["token"] != token:
        raise db.DomainError(
            f"报价已变化，当前总价为 {quotation['total']} 分。请重新查询并确认"
        )


def _check_version(row: sqlite3.Row, version: int, *states: str) -> None:
    if row["version"] != version:
        raise db.DomainError(f"订单版本已变化，当前版本为 {row['version']}")
    if row["status"] not in states:
        raise db.DomainError(f"当前订单状态 {row['status']} 不支持此操作")


def _before_check_in(
    conn: sqlite3.Connection, row: sqlite3.Row, moment: dt.datetime
) -> None:
    check_in_time = _latest(conn, row["id"])["check_in_time"]
    if _clock_on(row["check_in"], check_in_time) <= moment:
        raise db.DomainError("已到约定入住时刻，请联系酒店前台")


def _frozen(conn: sqlite3.Connection, hotel_id: str) -> bool:
    return bool(
        conn.execute(
            "SELECT frozen FROM hotels WHERE id=?", (hotel_id,)
        ).fetchone()[0]
    )


def _payment(
    conn: sqlite3.Connection, order_id: str, amount: int, moment: dt.datetime
) -> str:
    payment_id = db.new_id()
    conn.execute(
        "INSERT INTO payments(id,order_id,amount,created_at) VALUES (?,?,?,?)",
        (payment_id, order_id, amount, db.timestamp(moment)),
    )
    return payment_id


def _settle_change(
    conn: sqlite3.Connection, order_id: str, total: int, moment: dt.datetime
) -> dict:
    paid = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM payments WHERE order_id=?",
        (order_id,),
    ).fetchone()[0]
    reserved_or_refunded = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM refunds WHERE order_id=?",
        (order_id,),
    ).fetchone()[0]
    net = paid - reserved_or_refunded
    if net < total:
        return {
            "additional_payment_id": _payment(
                conn, order_id, total - net, moment
            )
        }
    return {
        "refund": ledger.request_refund(
            conn, order_id, total, moment, reason="change"
        )
    }


def _check_intent(
    conn: sqlite3.Connection,
    actor: db.Actor,
    quote: dict,
    moment: dt.datetime,
    allow_repeat: bool,
) -> str:
    fingerprint = db.fingerprint(
        [
            actor.id,
            quote["hotel_id"],
            quote["room_type_id"],
            quote["check_in"],
            quote["check_out"],
            quote["room_count"],
        ]
    )
    prior = conn.execute(
        "SELECT order_id,created_at FROM booking_intents WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    if prior and not allow_repeat:
        elapsed = moment - dt.datetime.fromisoformat(prior["created_at"])
        if elapsed < dt.timedelta(seconds=60):
            raise db.DomainError(
                f"60 秒内已有相同订房意图（{prior['order_id']}），请确认是否另订一单"
            )
    return fingerprint


def _change_quote(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    check_in: str,
    check_out: str,
    rooms: int,
    guests: int,
    room_type_id: str | None,
) -> tuple[dict, list[sqlite3.Row]]:
    if rooms != row["rooms"]:
        raise db.DomainError("改单须保留原间数，需要增加间数时请另下单")
    room_type_id = room_type_id or row["room_type_id"]
    room_type = conn.execute(
        "SELECT hotel_id FROM room_types WHERE id=?", (room_type_id,)
    ).fetchone()
    if room_type is None or room_type["hotel_id"] != row["hotel_id"]:
        raise db.DomainError("请在原酒店选择有效房型")
    old = conn.execute(
        "SELECT * FROM allocations WHERE order_id=? ORDER BY day", (row["id"],)
    ).fetchall()
    retained = {
        item["day"]: item["quantity"]
        for item in old
        if item["room_type_id"] == room_type_id
    }
    quote = catalog.quote(
        conn,
        room_type_id,
        check_in,
        check_out,
        rooms,
        guests,
        retained=retained,
    )
    previous_rates = {
        night["day"]: night for night in _latest(conn, row["id"])["nights"]
    }
    for night in quote["nights"]:
        if night["day"] in retained:
            previous = previous_rates[night["day"]]
            night["unit_price"] = previous["unit_price"]
            night["subtotal"] = previous["unit_price"] * night["room_count"]
    quote["total"] = sum(night["subtotal"] for night in quote["nights"])
    stable_amounts = [
        (night["day"], night["unit_price"]) for night in quote["nights"]
    ]
    quote["token"] = db.fingerprint(
        [quote["token"], row["version"], stable_amounts]
    )
    return quote, old


class Booking:
    """Coordinate order state, versions, inventory and payment."""

    def __init__(self, store: db.Store) -> None:
        self.store = store

    def quote(
        self,
        room_type_id: str,
        check_in: str,
        check_out: str,
        rooms: int,
        guests: int,
    ) -> dict:
        """Quote all chargeable nights for a new booking."""
        with self.store.read() as conn:
            return catalog.quote(
                conn, room_type_id, check_in, check_out, rooms, guests
            )

    def create(
        self,
        actor: db.Actor,
        room_type_id: str,
        check_in: str,
        check_out: str,
        rooms: int,
        guests: list[str],
        quote_token: str,
        key: str,
        *,
        allow_repeat: bool = False,
    ) -> dict:
        """Verify a quote and hold every night in a pending order."""
        db.require(actor, _CUSTOMER)
        names = _validate_guests(guests)
        payload = [
            room_type_id,
            check_in,
            check_out,
            rooms,
            names,
            quote_token,
            allow_repeat,
        ]
        with self.store.write() as conn:
            prior = db.replay(conn, actor, "create", key, payload)
            if prior is not None:
                return prior
            moment = self.store.clock()
            quote = catalog.quote(
                conn, room_type_id, check_in, check_out, rooms, len(names)
            )
            _check_token(quote, quote_token)
            _, arrival, departure = _times(quote)
            if (
                check_in < moment.astimezone(db.SHANGHAI).date().isoformat()
                or arrival <= moment
            ):
                raise db.DomainError("入住日期已过，或已达到最晚到店时刻")
            intent = _check_intent(conn, actor, quote, moment, allow_repeat)
            order_id = db.new_id()
            deadline = min(moment + dt.timedelta(minutes=15), arrival)
            fee = quote["nights"][0]["subtotal"]
            conn.execute(
                "INSERT INTO orders(id,customer_id,hotel_id,room_type_id,"
                "check_in,check_out,rooms,guests,status,version,created_at,"
                "pay_deadline,arrival_deadline,departure_at,total,"
                "cancellation_fee,no_show_fee,early_checkout_fee)"
                " VALUES (?,?,?,?,?,?,?,?,'pending',1,?,?,?,?,?,?,?,0)",
                (
                    order_id,
                    actor.id,
                    quote["hotel_id"],
                    room_type_id,
                    check_in,
                    check_out,
                    rooms,
                    db.as_json(names),
                    db.timestamp(moment),
                    db.timestamp(deadline),
                    db.timestamp(arrival),
                    db.timestamp(departure),
                    quote["total"],
                    fee,
                    fee,
                ),
            )
            for night in quote["nights"]:
                _take(conn, order_id, room_type_id, night["day"], rooms, moment)
            conn.execute(
                "INSERT INTO booking_intents(fingerprint,order_id,created_at) "
                "VALUES (?,?,?)"
                " ON CONFLICT(fingerprint) DO UPDATE"
                " SET order_id=excluded.order_id,"
                "created_at=excluded.created_at",
                (intent, order_id, db.timestamp(moment)),
            )
            result = snapshot(
                conn, order_id, moment, quote["nights"], quotation=quote
            )
            db.audit(
                conn,
                actor,
                "create",
                order_id,
                {"version": 1, "total": quote["total"]},
                moment,
            )
            db.record_request(
                conn, actor, "create", key, payload, result, moment
            )
            return result

    def pay(
        self, actor: db.Actor, order_id: str, version: int, key: str
    ) -> dict:
        """Capture simulated payment and confirm the existing allocation."""
        db.require(actor, _CUSTOMER)
        payload = [order_id, version]
        with self.store.write() as conn:
            prior = db.replay(conn, actor, "pay", key, payload)
            if prior is not None:
                return prior
            moment = self.store.clock()
            row = _order(conn, order_id)
            _visible(actor, row)
            _check_version(row, version, "pending")
            if row["pay_deadline"] <= db.timestamp(moment):
                raise db.DomainError("支付已超时")
            if _frozen(conn, row["hotel_id"]):
                raise db.DomainError("酒店临时停业，此订单付款已冻结")
            payment_id = _payment(conn, order_id, row["total"], moment)
            conn.execute(
                "UPDATE orders SET status='confirmed',version=version+1 WHERE "
                "id=?",
                (order_id,),
            )
            result = snapshot(conn, order_id, moment)
            result["payment_id"] = payment_id
            db.audit(
                conn,
                actor,
                "pay",
                order_id,
                {"payment_id": payment_id, "amount": row["total"]},
                moment,
            )
            db.record_request(conn, actor, "pay", key, payload, result, moment)
            return result

    def change_quote(
        self,
        actor: db.Actor,
        order_id: str,
        check_in: str,
        check_out: str,
        rooms: int,
        guests: int,
        *,
        room_type_id: str | None = None,
    ) -> dict:
        """Requote the order and credit overlapping nights."""
        db.require(actor, _CUSTOMER)
        with self.store.read() as conn:
            row = _order(conn, order_id)
            _visible(actor, row)
            _check_version(row, row["version"], "confirmed")
            _before_check_in(conn, row, self.store.clock())
            if _frozen(conn, row["hotel_id"]):
                raise db.DomainError("酒店临时停业，暂无法自助改单")
            quote, _ = _change_quote(
                conn, row, check_in, check_out, rooms, guests, room_type_id
            )
            return quote

    def change(
        self,
        actor: db.Actor,
        order_id: str,
        version: int,
        check_in: str,
        check_out: str,
        rooms: int,
        guests: list[str],
        quote_token: str,
        key: str,
        *,
        room_type_id: str | None = None,
    ) -> dict:
        """Acquire new nights, settle the difference and release old nights."""
        db.require(actor, _CUSTOMER)
        names = _validate_guests(guests)
        payload = [
            order_id,
            version,
            check_in,
            check_out,
            rooms,
            names,
            quote_token,
            room_type_id,
        ]
        with self.store.write() as conn:
            prior = db.replay(conn, actor, "change", key, payload)
            if prior is not None:
                return prior
            moment = self.store.clock()
            row = _order(conn, order_id)
            _visible(actor, row)
            _check_version(row, version, "confirmed")
            _before_check_in(conn, row, moment)
            if _frozen(conn, row["hotel_id"]):
                raise db.DomainError("酒店临时停业，暂无法自助改单")
            quote, current = _change_quote(
                conn, row, check_in, check_out, rooms, len(names), room_type_id
            )
            _check_token(quote, quote_token)
            start, arrival, departure = _times(quote)
            if start <= moment:
                raise db.DomainError("改签后入住时刻须晚于当前时刻")
            target = quote["room_type_id"]
            wanted = {night["day"] for night in quote["nights"]}
            existing = {(item["room_type_id"], item["day"]) for item in current}
            for day in sorted(wanted):
                if (target, day) not in existing:
                    _take(conn, order_id, target, day, rooms, moment)
            settlement = _settle_change(conn, order_id, quote["total"], moment)
            for item in current:
                if item["room_type_id"] != target or item["day"] not in wanted:
                    _give_back(conn, item, moment)
            fee = quote["nights"][0]["subtotal"]
            conn.execute(
                "UPDATE orders SET version=version+1,room_type_id=?,check_in=?,"
                "check_out=?,guests=?,arrival_deadline=?,departure_at=?,"
                "total=?,cancellation_fee=?,no_show_fee=? WHERE id=?",
                (
                    target,
                    check_in,
                    check_out,
                    db.as_json(names),
                    db.timestamp(arrival),
                    db.timestamp(departure),
                    quote["total"],
                    fee,
                    fee,
                    order_id,
                ),
            )
            result = snapshot(
                conn, order_id, moment, quote["nights"], quotation=quote
            )
            result.update(settlement)
            db.audit(
                conn,
                actor,
                "change",
                order_id,
                {"version": version + 1, "total": quote["total"]},
                moment,
            )
            db.record_request(
                conn, actor, "change", key, payload, result, moment
            )
            return result

    def correct_guests(
        self,
        actor: db.Actor,
        order_id: str,
        version: int,
        guests: list[str],
        key: str,
    ) -> dict:
        """Correct guest names while preserving the quote and occupancy."""
        db.require(actor, _CUSTOMER)
        names = _validate_guests(guests)
        payload = [order_id, version, names]
        with self.store.write() as conn:
            prior = db.replay(conn, actor, "correct_guests", key, payload)
            if prior is not None:
                return prior
            moment = self.store.clock()
            row = _order(conn, order_id)
            _visible(actor, row)
            _check_version(row, version, "confirmed")
            _before_check_in(conn, row, moment)
            if len(names) != len(json.loads(row["guests"])):
                raise db.DomainError(
                    "入住人更正须保留原人数，如需变更人数请办理改单"
                )
            conn.execute(
                "UPDATE orders SET guests=?,version=version+1 WHERE id=?",
                (db.as_json(names), order_id),
            )
            result = snapshot(conn, order_id, moment)
            db.audit(
                conn,
                actor,
                "correct_guests",
                order_id,
                {"version": version + 1},
                moment,
            )
            db.record_request(
                conn, actor, "correct_guests", key, payload, result, moment
            )
            return result

    def cancel(
        self, actor: db.Actor, order_id: str, version: int, key: str
    ) -> dict:
        """Cancel an order and freeze the refundable amount."""
        db.require(actor, _CUSTOMER)
        payload = [order_id, version]
        with self.store.write() as conn:
            prior = db.replay(conn, actor, "cancel", key, payload)
            if prior is not None:
                return prior
            moment = self.store.clock()
            row = _order(conn, order_id)
            _visible(actor, row)
            _check_version(row, version, "pending", "confirmed")
            fee = 0
            if row["status"] == "confirmed":
                _before_check_in(conn, row, moment)
                first_time = _clock_on(
                    row["check_in"], _latest(conn, order_id)["check_in_time"]
                )
                if first_time - moment < dt.timedelta(
                    hours=_POLICY["free_cancel_hours"]
                ):
                    fee = row["cancellation_fee"]
            conn.execute(
                "UPDATE orders SET status='cancelled',version=version+1 WHERE "
                "id=?",
                (order_id,),
            )
            release(conn, order_id, moment=moment)
            refund = ledger.request_refund(
                conn, order_id, fee, moment, reason="customer_cancel"
            )
            result = snapshot(conn, order_id, moment)
            result["refund"] = refund
            db.audit(
                conn,
                actor,
                "cancel",
                order_id,
                {"version": version + 1, "retained_fee": fee},
                moment,
            )
            db.record_request(
                conn, actor, "cancel", key, payload, result, moment
            )
            return result

    def list_orders(self, actor: db.Actor) -> list[dict]:
        """List orders visible to the current account."""
        db.require(actor, "customer", "staff", "manager", "platform")
        with self.store.read() as conn:
            if actor.role == _CUSTOMER:
                rows = conn.execute(
                    "SELECT * FROM orders WHERE customer_id=? ORDER BY "
                    "created_at DESC,id",
                    (actor.id,),
                )
            elif actor.role in ("staff", "manager"):
                rows = conn.execute(
                    "SELECT * FROM orders WHERE hotel_id=? ORDER BY created_at "
                    "DESC,id",
                    (actor.hotel_id,),
                )
            else:
                rows = conn.execute(
                    "SELECT * FROM orders ORDER BY created_at DESC,id"
                )
            return [_view(row) for row in rows]

    def detail(self, actor: db.Actor, order_id: str) -> dict:
        """Read the order and its history, holdings and transactions."""
        with self.store.read() as conn:
            row = _order(conn, order_id)
            _visible(actor, row)
            result = _view(row)
            result["versions"] = [
                json.loads(item["snapshot"])
                for item in conn.execute(
                    "SELECT snapshot FROM order_versions WHERE order_id=?"
                    " ORDER BY version",
                    (order_id,),
                )
            ]
            result["allocations"] = [
                dict(item)
                for item in conn.execute(
                    "SELECT * FROM allocations WHERE order_id=? ORDER BY day",
                    (order_id,),
                )
            ]
            result["payments"] = [
                dict(item)
                for item in conn.execute(
                    "SELECT * FROM payments WHERE order_id=? ORDER BY "
                    "created_at,id",
                    (order_id,),
                )
            ]
            result["refunds"] = [
                dict(item)
                for item in conn.execute(
                    "SELECT * FROM refunds WHERE order_id=?"
                    " ORDER BY created_at,id",
                    (order_id,),
                )
            ]
            return result
