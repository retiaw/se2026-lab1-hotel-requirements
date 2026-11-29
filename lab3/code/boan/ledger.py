"""Per-payment refund balances and reservations for order settlements."""

from __future__ import annotations

import datetime
import sqlite3

from boan import db


def payment_balances(
    conn: sqlite3.Connection, order_id: str
) -> list[sqlite3.Row]:
    """Reads original payments and both kinds of allocated refund balance."""
    return conn.execute(
        """
        SELECT p.id, p.amount,
               COALESCE(SUM(CASE WHEN r.status = 'refunded' THEN a.amount END),
                        0) AS refunded,
               COALESCE(SUM(
                   CASE WHEN r.status = 'processing' THEN a.amount END
               ), 0) AS frozen
        FROM payments p
        LEFT JOIN refund_allocations a ON a.payment_id = p.id
        LEFT JOIN refunds r ON r.id = a.refund_id
        WHERE p.order_id = ?
        GROUP BY p.id, p.amount
        ORDER BY p.created_at, p.id
        """,
        (order_id,),
    ).fetchall()


def request_refund(
    conn: sqlite3.Connection,
    order_id: str,
    retained_fee: int,
    now: datetime.datetime,
    *,
    reason: str = "settlement",
) -> dict | None:
    """Freezes any newly refundable amount in the caller's write transaction."""
    if retained_fee < 0:
        raise db.DomainError("最终留存费用不能为负")
    balances = payment_balances(conn, order_id)
    available = [
        line["amount"] - line["refunded"] - line["frozen"] for line in balances
    ]
    if any(balance < 0 for balance in available):
        raise db.DomainError("原支付退款额度不一致")
    amount = max(0, sum(available) - retained_fee)
    if amount == 0:
        return None
    refund_id = db.new_id()
    stamp = db.timestamp(now)
    conn.execute(
        """
        INSERT INTO refunds
            (id, order_id, amount, status, attempts,
             created_at, updated_at, reason)
        VALUES (?, ?, ?, 'processing', 0, ?, ?, ?)
        """,
        (refund_id, order_id, amount, stamp, stamp, reason),
    )
    remaining = amount
    for line, balance in zip(balances, available):
        allocation = min(remaining, balance)
        if allocation:
            conn.execute(
                """
                INSERT INTO refund_allocations (refund_id, payment_id, amount)
                VALUES (?, ?, ?)
                """,
                (refund_id, line["id"], allocation),
            )
            remaining -= allocation
        if remaining == 0:
            break
    return {
        "id": refund_id,
        "order_id": order_id,
        "amount": amount,
        "status": "processing",
        "reason": reason,
    }
