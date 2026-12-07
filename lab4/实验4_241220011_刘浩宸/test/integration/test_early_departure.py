"""一次跨月订单的库存、入住和退款共同使用一个 SQLite 文件。"""

import datetime as dt

from boan import booking, catalog, db, ledger, operations


NIGHTS = ["2026-11-30", "2026-12-01", "2026-12-02"]
DEPARTURE = "2026-12-03"


def test_cross_month_early_departure(tmp_path):
    now = dt.datetime(2026, 11, 29, 9, tzinfo=db.SHANGHAI)
    store = db.Store(tmp_path / "hotel.sqlite3", lambda: now)
    store.initialize()
    db.seed_demo(store)
    catalog_service = catalog.Catalog(store)
    orders = booking.Booking(store)
    front_desk = operations.Operations(store)
    identity = db.Identity(store)

    def actor(phone):
        return identity.authenticate(identity.login(phone, "Demo2026"))

    def occupied():
        with store.read() as conn:
            rows = conn.execute(
                "SELECT day, occupied FROM inventory WHERE room_type_id='bay-king' "
                "AND day BETWEEN ? AND ? ORDER BY day", (NIGHTS[0], DEPARTURE)
            )
            return {row["day"]: row["occupied"] for row in rows}

    def balances(order_id):
        with store.read() as conn:
            return [
                (row["amount"], row["frozen"], row["refunded"])
                for row in ledger.payment_balances(conn, order_id)
            ]

    guest = actor("13800000001")
    quote = catalog_service.quote("bay-king", NIGHTS[0], DEPARTURE, 1, 1)
    assert [(n["day"], n["subtotal"]) for n in quote["nights"]] == [
        (day, 32000) for day in NIGHTS
    ]
    assert quote["total"] == 96000
    order = orders.create(
        guest, "bay-king", NIGHTS[0], DEPARTURE, 1, ["周禾"], quote["token"], "book"
    )
    order_id = order["id"]
    assert order["status"] == "pending"
    assert occupied() == dict(zip([*NIGHTS, DEPARTURE], [1, 1, 1, 0]))
    paid = orders.pay(guest, order_id, order["version"], "pay")
    assert paid["status"] == "confirmed"
    assert balances(order_id) == [(96000, 0, 0)]
    print("预订及支付", quote["total"], occupied(), balances(order_id))

    now = dt.datetime(2026, 11, 30, 15, tzinfo=db.SHANGHAI)
    desk = actor("13800000003")
    stay = front_desk.check_in(
        desk, order_id, paid["version"], ["301"], ["周禾"], key="arrive"
    )
    assert stay["status"] == "staying"

    now = dt.datetime(2026, 12, 1, 10, tzinfo=db.SHANGHAI)
    desk = actor("13800000003")
    preview = front_desk.checkout_preview(desk, order_id)
    assert preview["used_nights"] == NIGHTS[:1]
    assert preview["released_nights"] == NIGHTS[1:]
    assert (preview["retained_fee"], preview["refund_amount"]) == (32000, 64000)
    done = front_desk.checkout(
        desk, order_id, stay["version"], key="leave", confirmed=True,
        settlement_token=preview["settlement_token"],
    )
    assert done["status"] == "done"
    assert done["refund"]["amount"] == 64000
    assert occupied() == dict(zip([*NIGHTS, DEPARTURE], [1, 0, 0, 0]))
    rooms = {r["number"]: r["status"] for r in front_desk.list_rooms(desk, "bay")}
    assert rooms["301"] == "dirty"
    assert balances(order_id) == [(96000, 64000, 0)]
    print("提前退房", preview["used_nights"], preview["released_nights"], rooms["301"], balances(order_id))

    refund_id = done["refund"]["id"]
    manager = actor("13800000004")
    settled = front_desk.retry_refund(manager, refund_id)
    assert (settled["status"], settled["attempts"]) == ("refunded", 1)
    assert front_desk.retry_refund(manager, refund_id) == settled
    assert balances(order_id) == [(96000, 0, 64000)]
    print("原付款、冻结、已退", balances(order_id), "退款尝试次数", settled["attempts"])
