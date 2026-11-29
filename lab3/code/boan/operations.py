"""泊岸的前台履约、退款台账与运营查询。"""

from __future__ import annotations

import collections
import datetime
import json
import sqlite3
from collections.abc import Sequence

from boan import booking
from boan import db
from boan import ledger

_ROOM_STATES = ("ready", "dirty", "maintenance")


def _local(value: datetime.datetime | str) -> datetime.datetime:
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value)
    if value.tzinfo is None:
        return value.replace(tzinfo=db.SHANGHAI)
    return value.astimezone(db.SHANGHAI)


def _find_order(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    order = conn.execute(
        "SELECT * FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise db.DomainError("订单不存在")
    return order


def _order_for_staff(
    conn: sqlite3.Connection, actor: db.Actor, order_id: str
) -> sqlite3.Row:
    order = _find_order(conn, order_id)
    db.require(actor, "staff", hotel_id=order["hotel_id"])
    return order


def _check_version(order: sqlite3.Row, version: int, status: str) -> None:
    if order["version"] != version:
        raise db.DomainError("订单版本已变化，请刷新后重试")
    if order["status"] != status:
        raise db.DomainError("订单履约状态不允许当前操作")


def _state_result(order: sqlite3.Row, status: str, **details: object) -> dict:
    return {
        "order_id": order["id"],
        "status": status,
        "version": order["version"] + 1,
        **details,
    }


def _order_snapshot(conn: sqlite3.Connection, order: sqlite3.Row) -> dict:
    version = conn.execute(
        """
        SELECT snapshot FROM order_versions WHERE order_id = ? AND version = ?
        """,
        (order["id"], order["version"]),
    ).fetchone()
    if version is None:
        raise db.DomainError("缺少当前订单的价格与政策快照")
    return json.loads(version["snapshot"])


class Operations:
    """Runs front-desk changes, refunds and read models on the local store."""

    def __init__(self, store: db.Store) -> None:
        self.store = store

    def _now(self, now: datetime.datetime | None) -> datetime.datetime:
        return _local(self.store.clock() if now is None else now)

    def extend_arrival(
        self,
        actor: db.Actor,
        order_id: str,
        version: int,
        latest_arrival_at: datetime.datetime,
        contact_record: str,
        *,
        key: str,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Records a confirmed extension without changing booked nights."""
        latest = _local(latest_arrival_at)
        contact_record = _required_text(contact_record, "联系记录")
        payload = {
            "order_id": order_id,
            "version": version,
            "arrival_deadline": db.timestamp(latest),
            "contact_record": contact_record,
        }
        action = "extend_arrival"
        with self.store.write() as conn:
            current = self._now(now)
            order = _order_for_staff(conn, actor, order_id)
            replayed = db.replay(conn, actor, action, key, payload)
            if replayed is not None:
                return replayed
            _check_version(order, version, "confirmed")
            previous = _local(order["arrival_deadline"])
            if current >= previous:
                raise db.DomainError("已达到原最晚到店时间")
            if not previous < latest < _local(order["departure_at"]):
                raise db.DomainError("新截止须介于原截止与原定离店时间之间")
            result = _state_result(
                order, "confirmed", arrival_deadline=payload["arrival_deadline"]
            )
            conn.execute(
                """
                UPDATE orders SET arrival_deadline = ?, version = ? WHERE id = ?
                """,
                (payload["arrival_deadline"], result["version"], order_id),
            )
            conn.execute(
                """
                INSERT INTO arrival_arrangements
                    (order_id, version, latest_arrival_at, operator_id,
                     contact_record, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    result["version"],
                    payload["arrival_deadline"],
                    actor.id,
                    contact_record,
                    db.timestamp(current),
                ),
            )
            self._finish_order(
                conn, actor, action, key, payload, result, current
            )
        return result

    def check_in(
        self,
        actor: db.Actor,
        order_id: str,
        version: int,
        room_numbers: Sequence[str],
        verified_guests: Sequence[str],
        *,
        key: str,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Checks in the entire order using rooms selected by the front desk."""
        room_numbers = sorted(number.strip() for number in room_numbers)
        guest_names = sorted(name.strip() for name in verified_guests)
        payload = {
            "order_id": order_id,
            "version": version,
            "room_numbers": room_numbers,
            "verified_guests": guest_names,
        }
        action = "check_in"
        with self.store.write() as conn:
            current = self._now(now)
            order = _order_for_staff(conn, actor, order_id)
            replayed = db.replay(conn, actor, action, key, payload)
            if replayed is not None:
                return replayed
            _check_version(order, version, "confirmed")
            snapshot = _order_snapshot(conn, order)
            earliest = _local(
                datetime.datetime.combine(
                    datetime.date.fromisoformat(order["check_in"]),
                    datetime.time.fromisoformat(snapshot["check_in_time"]),
                )
            )
            if current < earliest:
                raise db.DomainError("未到约定入住时间")
            if current >= _local(order["arrival_deadline"]):
                raise db.DomainError("已达到最晚到店时间")
            hotel = conn.execute(
                "SELECT frozen FROM hotels WHERE id = ?", (order["hotel_id"],)
            ).fetchone()
            if hotel["frozen"]:
                raise db.DomainError("酒店临时停业，请先处理履约异常")
            if collections.Counter(guest_names) != collections.Counter(
                json.loads(order["guests"])
            ):
                raise db.DomainError("已核验的入住人须与订单名单一致")
            if len(room_numbers) != order["rooms"] or len(
                set(room_numbers)
            ) != len(room_numbers):
                raise db.DomainError("须提交与订单间数一致的不同房号")
            rooms = [
                self._ready_room(conn, order, number) for number in room_numbers
            ]
            for room in rooms:
                conn.execute(
                    """
                    INSERT INTO stay_records
                        (id, order_id, room_id, checked_in_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (db.new_id(), order_id, room["id"], db.timestamp(current)),
                )
                conn.execute(
                    "UPDATE rooms SET status = 'occupied' WHERE id = ?",
                    (room["id"],),
                )
            result = _state_result(
                order, "staying", room_numbers=room_numbers, verified=True
            )
            self._set_status(conn, order_id, result)
            self._finish_order(
                conn, actor, action, key, payload, result, current
            )
        return result

    @staticmethod
    def _ready_room(
        conn: sqlite3.Connection, order: sqlite3.Row, number: str
    ) -> sqlite3.Row:
        room = conn.execute(
            """
            SELECT * FROM rooms
            WHERE hotel_id = ? AND number = ? AND room_type_id = ?
            """,
            (order["hotel_id"], number, order["room_type_id"]),
        ).fetchone()
        if room is None or room["status"] != "ready":
            raise db.DomainError(f"房号 {number} 当前不可分配给该订单")
        active = conn.execute(
            """
            SELECT 1 FROM stay_records
            WHERE room_id = ? AND checked_out_at IS NULL
            """,
            (room["id"],),
        ).fetchone()
        if active is not None:
            raise db.DomainError(f"房号 {number} 已有在住登记")
        return room

    def checkout_preview(
        self,
        actor: db.Actor,
        order_id: str,
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Returns the nights and money used for checkout confirmation."""
        current = self._now(now)
        with self.store.read() as conn:
            order = _order_for_staff(conn, actor, order_id)
            _check_version(order, order["version"], "staying")
            return self._settlement(conn, order, current)

    def checkout(
        self,
        actor: db.Actor,
        order_id: str,
        version: int,
        *,
        key: str,
        confirmed: bool,
        settlement_token: str,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Requotes the checkout under lock and closes every active room."""
        action = "checkout"
        payload = {
            "order_id": order_id,
            "version": version,
            "confirmed": confirmed,
            "settlement_token": settlement_token,
        }
        with self.store.write() as conn:
            current = self._now(now)
            order = _order_for_staff(conn, actor, order_id)
            replayed = db.replay(conn, actor, action, key, payload)
            if replayed is not None:
                return replayed
            _check_version(order, version, "staying")
            if not confirmed:
                raise db.DomainError("请先核对费用并确认退房结算")
            settlement = self._settlement(conn, order, current)
            if settlement["settlement_token"] != settlement_token:
                raise db.DomainError("退房结算已变化，请重新试算并确认")
            if settlement["released_nights"]:
                booking.release(
                    conn,
                    order_id,
                    settlement["released_nights"][0],
                    moment=current,
                )
            conn.execute(
                """
                UPDATE rooms SET status = 'dirty'
                WHERE id IN (
                    SELECT room_id FROM stay_records
                    WHERE order_id = ? AND checked_out_at IS NULL
                )
                """,
                (order_id,),
            )
            conn.execute(
                """
                UPDATE stay_records SET checked_out_at = ?
                WHERE order_id = ? AND checked_out_at IS NULL
                """,
                (db.timestamp(current), order_id),
            )
            refund = ledger.request_refund(
                conn,
                order_id,
                settlement["retained_fee"],
                current,
                reason=action,
            )
            result = _state_result(
                order, "done", settlement=settlement, refund=refund
            )
            self._set_status(conn, order_id, result)
            self._finish_order(
                conn, actor, action, key, payload, result, current
            )
        return result

    @staticmethod
    def _settlement(
        conn: sqlite3.Connection, order: sqlite3.Row, now: datetime.datetime
    ) -> dict:
        started = conn.execute(
            """
            SELECT MIN(checked_in_at) AS started FROM stay_records
            WHERE order_id = ? AND checked_out_at IS NULL
            """,
            (order["id"],),
        ).fetchone()["started"]
        if started is None or now < _local(started):
            raise db.DomainError("缺少有效在住登记或退房早于入住")
        late = now.time() > _local(order["departure_at"]).time()
        cutoff = (now.date() + datetime.timedelta(days=int(late))).isoformat()
        arrived_on = _local(started).date().isoformat()
        nights = _order_snapshot(conn, order)["nights"]
        charged = [night for night in nights if night["day"] < cutoff]
        released = sorted(
            night["day"] for night in nights if night["day"] >= cutoff
        )
        retained_fee = min(
            order["total"],
            max(
                order["early_checkout_fee"],
                sum(night["subtotal"] for night in charged),
            ),
        )
        balances = ledger.payment_balances(conn, order["id"])
        available = sum(
            line["amount"] - line["refunded"] - line["frozen"]
            for line in balances
        )
        result = {
            "order_id": order["id"],
            "version": order["version"],
            "retained_fee": retained_fee,
            "refund_amount": max(0, available - retained_fee),
            "used_nights": [
                night["day"] for night in charged if night["day"] >= arrived_on
            ],
            "prior_reserved_nights": [
                night["day"] for night in charged if night["day"] < arrived_on
            ],
            "released_nights": released,
        }
        result["settlement_token"] = db.fingerprint(result)
        return result

    @staticmethod
    def _set_status(
        conn: sqlite3.Connection, order_id: str, result: dict
    ) -> None:
        conn.execute(
            "UPDATE orders SET status = ?, version = ? WHERE id = ?",
            (result["status"], result["version"], order_id),
        )

    @staticmethod
    def _finish_order(
        conn: sqlite3.Connection,
        actor: db.Actor,
        action: str,
        key: str,
        payload: dict,
        result: dict,
        now: datetime.datetime,
    ) -> None:
        order_id = result["order_id"]
        booking.snapshot(conn, order_id, now)
        db.audit(conn, actor, action, order_id, result, now)
        db.record_request(conn, actor, action, key, payload, result, now)

    def set_hotel_freeze(
        self,
        actor: db.Actor,
        hotel_id: str,
        frozen: bool,
        reason: str,
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Sets a whole-hotel closure and records affected active bookings."""
        db.require(actor, "manager", "platform", hotel_id=hotel_id)
        cause = _required_text(reason, "停业或复业原因")
        with self.store.write() as conn:
            current = self._now(now)
            db.require_verified(actor, current)
            hotel = conn.execute(
                "SELECT frozen, version FROM hotels WHERE id = ?", (hotel_id,)
            ).fetchone()
            if hotel is None:
                raise db.DomainError("酒店不存在")
            rows = conn.execute(
                """
                SELECT id, status FROM orders
                WHERE hotel_id = ?
                  AND status IN ('pending', 'confirmed', 'staying')
                ORDER BY created_at, id
                """,
                (hotel_id,),
            )
            affected = {"pending": [], "confirmed": [], "staying": []}
            for row in rows:
                affected[row["status"]].append(row["id"])
            result = {
                "hotel_id": hotel_id,
                "frozen": frozen,
                "previously_frozen": bool(hotel["frozen"]),
                "affected": affected,
                "reason": cause,
                "version": hotel["version"]
                + int(bool(hotel["frozen"]) != frozen),
            }
            if bool(hotel["frozen"]) == frozen:
                return result
            if not frozen:
                # Close the old pending orders before payment opens again.
                booking.expire_pending(conn, current, hotel_id=hotel_id)
            conn.execute(
                "UPDATE hotels SET frozen = ?, version = ? WHERE id = ?",
                (int(frozen), result["version"], hotel_id),
            )
            db.audit(conn, actor, "hotel_freeze", hotel_id, result, current)
        return result

    def cancel_for_hotel(
        self,
        actor: db.Actor,
        order_id: str,
        version: int,
        reason: str,
        evidence: str,
        *,
        key: str,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Cancels an unfulfilled booking at the hotel's request."""
        action = "cancel_for_hotel"
        cause = _required_text(reason, "无法履约原因")
        evidence = _required_text(evidence, "沟通结果或紧急处置依据")
        payload = {
            "order_id": order_id,
            "version": version,
            "reason": cause,
            "evidence": evidence,
        }
        with self.store.write() as conn:
            current = self._now(now)
            order = _find_order(conn, order_id)
            db.require(actor, "manager", "platform", hotel_id=order["hotel_id"])
            replayed = db.replay(conn, actor, action, key, payload)
            if replayed is not None:
                return replayed
            db.require_verified(actor, current)
            _check_version(order, version, "confirmed")
            booking.release(conn, order_id, moment=current)
            refund = ledger.request_refund(
                conn, order_id, 0, current, reason=action
            )
            result = _state_result(
                order,
                "cancelled",
                reason=cause,
                evidence=evidence,
                refund=refund,
            )
            self._set_status(conn, order_id, result)
            self._finish_order(
                conn, actor, action, key, payload, result, current
            )
        return result

    def run_due(self, *, now: datetime.datetime | None = None) -> dict:
        """Applies pending payment expiries and confirmed no-shows."""
        with self.store.write() as conn:
            current = self._now(now)
            expired = booking.expire_pending(conn, current)
            # If closure covered the arrival deadline, keep the order for
            # hotel-side resolution even after the hotel reopens.
            orders = conn.execute(
                """
                SELECT o.* FROM orders o JOIN hotels h ON o.hotel_id = h.id
                WHERE o.status = 'confirmed' AND o.arrival_deadline <= ?
                  AND h.frozen = 0
                  AND COALESCE((
                      SELECT json_extract(a.details, '$.frozen')
                      FROM audit_log a
                      WHERE a.subject = o.hotel_id AND a.action = 'hotel_freeze'
                        AND (
                            a.created_at < o.arrival_deadline OR
                            (a.created_at = o.arrival_deadline AND
                             json_extract(a.details, '$.frozen') = 1)
                        )
                      ORDER BY a.created_at DESC, a.id DESC
                      LIMIT 1
                  ), 0) = 0
                ORDER BY o.arrival_deadline, o.id
                """,
                (db.timestamp(current),),
            ).fetchall()
            no_shows = []
            for order in orders:
                order_id = order["id"]
                later_nights = datetime.date.fromisoformat(order["check_in"])
                later_nights += datetime.timedelta(days=1)
                booking.release(
                    conn, order_id, later_nights.isoformat(), moment=current
                )
                refund = ledger.request_refund(
                    conn,
                    order_id,
                    order["no_show_fee"],
                    current,
                    reason="no_show",
                )
                result = _state_result(order, "no_show", refund=refund)
                self._set_status(conn, order_id, result)
                booking.snapshot(conn, order_id, current)
                db.audit(conn, None, "no_show", order_id, result, current)
                no_shows.append(order_id)
        return {"expired": expired, "no_shows": no_shows}

    def list_rooms(self, actor: db.Actor, hotel_id: str) -> list[dict]:
        """Lists physical rooms for authorized staff and managers."""
        db.require(actor, "staff", "manager", "platform", hotel_id=hotel_id)
        with self.store.read() as conn:
            rows = conn.execute(
                "SELECT * FROM rooms WHERE hotel_id = ? ORDER BY number",
                (hotel_id,),
            )
            return [dict(row) for row in rows]

    def mark_room(
        self,
        actor: db.Actor,
        hotel_id: str,
        number: str,
        status: str,
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Updates a vacant room after cleaning or maintenance."""
        current = self._now(now)
        db.require(actor, "manager", hotel_id=hotel_id)
        if status not in _ROOM_STATES:
            raise db.DomainError("房态须为可入住、待整备或维护")
        with self.store.write() as conn:
            room = conn.execute(
                "SELECT * FROM rooms WHERE hotel_id = ? AND number = ?",
                (hotel_id, number),
            ).fetchone()
            if room is None:
                raise db.DomainError("找不到本店房号")
            active = conn.execute(
                """
                SELECT 1 FROM stay_records
                WHERE room_id = ? AND checked_out_at IS NULL
                """,
                (room["id"],),
            ).fetchone()
            if room["status"] == "occupied" or active is not None:
                raise db.DomainError("在住房间必须完成退房后才能调整房态")
            conn.execute(
                "UPDATE rooms SET status = ? WHERE id = ?", (status, room["id"])
            )
            db.audit(
                conn,
                actor,
                "mark_room",
                room["id"],
                {
                    "before": room["status"],
                    "after": status,
                    "hotel_id": hotel_id,
                },
                current,
            )
            return {**dict(room), "status": status}

    def list_refunds(self, actor: db.Actor, order_id: str) -> list[dict]:
        """Returns order refunds with their allocations to original payments."""
        with self.store.read() as conn:
            order = _find_order(conn, order_id)
            if actor.role == "customer":
                if order["customer_id"] != actor.id:
                    raise db.DomainError("只能访问本人订单退款")
            else:
                db.require(
                    actor,
                    "staff",
                    "manager",
                    "platform",
                    hotel_id=order["hotel_id"],
                )
            rows = conn.execute(
                """
                SELECT * FROM refunds WHERE order_id = ? ORDER BY created_at, id
                """,
                (order_id,),
            )
            return [self._refund_details(conn, row) for row in rows]

    @staticmethod
    def _refund_details(conn: sqlite3.Connection, refund: sqlite3.Row) -> dict:
        allocations = conn.execute(
            """
            SELECT payment_id, amount FROM refund_allocations
            WHERE refund_id = ? ORDER BY payment_id
            """,
            (refund["id"],),
        )
        return {
            **dict(refund),
            "allocations": [dict(row) for row in allocations],
        }

    def retry_refund(
        self,
        actor: db.Actor,
        refund_id: str,
        *,
        simulate_failure: bool = False,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Attempts an existing refund without creating another allocation."""
        current = self._now(now)
        with self.store.write() as conn:
            refund = conn.execute(
                "SELECT * FROM refunds WHERE id = ?", (refund_id,)
            ).fetchone()
            if refund is None:
                raise db.DomainError("退款事项不存在")
            order = _find_order(conn, refund["order_id"])
            db.require(actor, "manager", "platform", hotel_id=order["hotel_id"])
            if refund["status"] == "refunded":
                return self._refund_details(conn, refund)
            status = "processing" if simulate_failure else "refunded"
            row = conn.execute(
                """
                UPDATE refunds
                SET status = ?, updated_at = ?, attempts = attempts + 1
                WHERE id = ? RETURNING *
                """,
                (status, db.timestamp(current), refund_id),
            ).fetchone()
            result = self._refund_details(conn, row)
            db.audit(
                conn,
                actor,
                "retry_refund",
                refund_id,
                {
                    "amount": refund["amount"],
                    "attempts": result["attempts"],
                    "before": refund["status"],
                    "after": status,
                    "hotel_id": order["hotel_id"],
                    "result": (
                        "simulated_failure" if simulate_failure else "success"
                    ),
                },
                current,
            )
            return result

    def audit_entries(
        self, actor: db.Actor, *, hotel_id: str | None = None, limit: int = 30
    ) -> list[dict]:
        """Reads the actor's allowed slice of the append-only audit history."""
        db.require(actor, "staff", "manager", "platform", hotel_id=hotel_id)
        if limit < 1 or limit > 500:
            raise db.DomainError("日志查询数量须在 1 至 500 之间")
        if actor.role == "manager":
            hotel_id = hotel_id or actor.hotel_id
        staff_id = actor.id if actor.role == "staff" else None
        with self.store.read() as conn:
            rows = conn.execute(
                """
                SELECT a.* FROM audit_log a
                WHERE (:staff IS NULL OR a.actor_id = :staff)
                  AND (:hotel IS NULL OR
                    json_extract(a.details, '$.hotel_id') = :hotel OR
                    a.subject = :hotel OR
                    a.subject IN (
                        SELECT id FROM orders WHERE hotel_id = :hotel
                        UNION ALL SELECT id FROM rooms WHERE hotel_id = :hotel
                        UNION ALL
                        SELECT id FROM room_types WHERE hotel_id = :hotel
                        UNION ALL
                        SELECT id FROM complaints WHERE hotel_id = :hotel
                    ))
                ORDER BY a.created_at DESC, a.id DESC
                LIMIT :limit
                """,
                {"staff": staff_id, "hotel": hotel_id, "limit": limit},
            )
            return [dict(row) for row in rows]

    def summary(
        self,
        actor: db.Actor,
        hotel_id: str,
        start: datetime.date,
        end: datetime.date,
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Summarizes created orders and cash flows over a date range."""
        db.require(actor, "manager", "platform", hotel_id=hotel_id)
        if start >= end:
            raise db.DomainError("统计结束日期须晚于起始日期")
        current = self._now(now)
        begin = _local(datetime.datetime.combine(start, datetime.time.min))
        finish = _local(datetime.datetime.combine(end, datetime.time.min))
        params = {
            "hotel": hotel_id,
            "start": db.timestamp(begin),
            "end": db.timestamp(finish),
            "now": db.timestamp(current),
        }
        with self.store.read() as conn:
            row = conn.execute(
                """
                WITH created AS (
                    SELECT id FROM orders
                    WHERE hotel_id = :hotel AND created_at >= :start
                      AND created_at < :end AND created_at <= :now
                ), cancelled AS (
                    SELECT DISTINCT v.order_id
                    FROM order_versions v JOIN created c ON c.id = v.order_id
                    WHERE v.created_at <= :now
                      AND json_extract(v.snapshot, '$.status') = 'cancelled'
                ), no_show AS (
                    SELECT DISTINCT v.order_id
                    FROM order_versions v JOIN orders o ON o.id = v.order_id
                    WHERE o.hotel_id = :hotel AND v.created_at >= :start
                      AND v.created_at < :end AND v.created_at <= :now
                      AND json_extract(v.snapshot, '$.status') = 'no_show'
                ), revenue AS (
                    SELECT p.amount FROM payments p
                    JOIN orders o ON p.order_id = o.id
                    WHERE o.hotel_id = :hotel AND p.created_at >= :start
                      AND p.created_at < :end AND p.created_at <= :now
                ), returned AS (
                    SELECT r.amount FROM refunds r
                    JOIN orders o ON r.order_id = o.id
                    WHERE o.hotel_id = :hotel AND r.status = 'refunded'
                      AND r.updated_at >= :start AND r.updated_at < :end
                      AND r.updated_at <= :now
                )
                SELECT
                    (SELECT COUNT(*) FROM created) AS orders,
                    (SELECT COUNT(*) FROM cancelled) AS cancelled,
                    (SELECT COUNT(*) FROM no_show) AS no_show,
                    (SELECT COALESCE(SUM(amount), 0) FROM revenue) AS paid,
                    (SELECT COALESCE(SUM(amount), 0) FROM returned) AS refunded
                """,
                params,
            ).fetchone()
        count = row["orders"]
        return {
            "hotel_id": hotel_id,
            "start": start.isoformat(),
            "end_exclusive": end.isoformat(),
            "as_of": params["now"],
            **dict(row),
            "cancel_rate": row["cancelled"] / count if count else 0.0,
            "has_order_sample": count > 0,
            "net_paid": row["paid"] - row["refunded"],
        }

    def create_complaint(
        self,
        actor: db.Actor,
        order_id: str,
        text: str,
        evidence: str = "",
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Registers a complaint against an existing order."""
        db.require(actor, "customer", "platform")
        body = _required_text(text, "投诉内容")
        current = self._now(now)
        with self.store.write() as conn:
            order = _find_order(conn, order_id)
            if actor.role == "customer" and order["customer_id"] != actor.id:
                raise db.DomainError("只能对本人订单发起投诉")
            complaint_id = db.new_id()
            row = conn.execute(
                """
                INSERT INTO complaints
                    (id, customer_id, hotel_id, order_id,
                     text, evidence, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'registered', ?) RETURNING *
                """,
                (
                    complaint_id,
                    order["customer_id"],
                    order["hotel_id"],
                    order_id,
                    body,
                    evidence.strip(),
                    db.timestamp(current),
                ),
            ).fetchone()
            db.audit(
                conn,
                actor,
                "create_complaint",
                complaint_id,
                {"status": "registered", "hotel_id": order["hotel_id"]},
                current,
            )
            return dict(row)

    def append_complaint(
        self,
        actor: db.Actor,
        complaint_id: str,
        text: str,
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Adds a note without rewriting the original evidence or conclusion."""
        note = _required_text(text, "补充材料")
        current = self._now(now)
        with self.store.write() as conn:
            complaint = _find_complaint(conn, complaint_id)
            db.require(
                actor, "manager", "platform", hotel_id=complaint["hotel_id"]
            )
            row = conn.execute(
                """
                INSERT INTO complaint_notes
                    (id, complaint_id, actor_id, text, created_at)
                VALUES (?, ?, ?, ?, ?) RETURNING *
                """,
                (
                    db.new_id(),
                    complaint_id,
                    actor.id,
                    note,
                    db.timestamp(current),
                ),
            ).fetchone()
            db.audit(
                conn,
                actor,
                "append_complaint",
                complaint_id,
                {"note_id": row["id"]},
                current,
            )
            return dict(row)

    def update_complaint(
        self,
        actor: db.Actor,
        complaint_id: str,
        status: str,
        conclusion: str = "",
        *,
        now: datetime.datetime | None = None,
    ) -> dict:
        """Moves a registered complaint through platform handling to closure."""
        db.require(actor, "platform")
        current = self._now(now)
        with self.store.write() as conn:
            complaint = _find_complaint(conn, complaint_id)
            transition = (complaint["status"], status)
            if transition == ("registered", "processing"):
                conclusion, closed_at, closed_by = "", None, None
            elif transition == ("processing", "closed"):
                conclusion = _required_text(conclusion, "处理结论")
                closed_at, closed_by = db.timestamp(current), actor.id
            else:
                raise db.DomainError("投诉须依次经过登记、处理中和已处理")
            row = conn.execute(
                """
                UPDATE complaints
                SET status = ?, conclusion = ?, closed_at = ?, closed_by = ?
                WHERE id = ? RETURNING *
                """,
                (status, conclusion, closed_at, closed_by, complaint_id),
            ).fetchone()
            db.audit(
                conn,
                actor,
                "update_complaint",
                complaint_id,
                {"before": complaint["status"], "after": status},
                current,
            )
            return dict(row)

    def list_complaints(
        self, actor: db.Actor, *, hotel_id: str | None = None
    ) -> list[dict]:
        """Returns complaints in the viewer's scope and their appended notes."""
        db.require(actor, "customer", "manager", "platform", hotel_id=hotel_id)
        customer_id = actor.id if actor.role == "customer" else None
        if actor.role == "manager":
            hotel_id = hotel_id or actor.hotel_id
        with self.store.read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM complaints
                WHERE (? IS NULL OR customer_id = ?)
                  AND (? IS NULL OR hotel_id = ?)
                ORDER BY created_at, id
                """,
                (customer_id, customer_id, hotel_id, hotel_id),
            ).fetchall()
            return [
                {**dict(row), "notes": _complaint_notes(conn, row["id"])}
                for row in rows
            ]


def _required_text(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise db.DomainError(f"{label}不能为空")
    return value


def _find_complaint(conn: sqlite3.Connection, complaint_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM complaints WHERE id = ?", (complaint_id,)
    ).fetchone()
    if row is None:
        raise db.DomainError("投诉事项不存在")
    return row


def _complaint_notes(conn: sqlite3.Connection, complaint_id: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM complaint_notes
        WHERE complaint_id = ? ORDER BY created_at, id
        """,
        (complaint_id,),
    )
    return [dict(row) for row in rows]
