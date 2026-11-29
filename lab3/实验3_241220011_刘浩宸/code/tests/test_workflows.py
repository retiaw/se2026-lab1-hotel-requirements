"""Exercise transactions against a real SQLite file."""

from __future__ import annotations

from concurrent import futures
import datetime as dt
import pathlib
import sqlite3
import tempfile
import threading
import unittest

from boan import booking
from boan import catalog
from boan import db
from boan import operations


class WorkflowsTest(unittest.TestCase):
    """Exercise boundaries and verify the persisted effects of each command."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.time = dt.datetime(2026, 11, 29, 9, tzinfo=db.SHANGHAI)
        self.store = db.Store(
            pathlib.Path(temp.name) / "test.sqlite3", lambda: self.time
        )
        self.store.initialize()
        db.seed_demo(self.store)
        self.booking = booking.Booking(self.store)
        self.catalog = catalog.Catalog(self.store)
        self.ops = operations.Operations(self.store)
        self.identity = db.Identity(self.store)
        self.guest = self._actor("13800000001")
        self.other = self._actor("13800000002")
        self.desk = self._actor("13800000003")
        self.manager = self._actor("13800000004", verified=True)

    def _actor(self, phone: str, *, verified: bool = False) -> db.Actor:
        token = self.identity.login(phone, "Demo2026")
        if verified:
            return self.identity.verify(token, "Demo2026")
        return self.identity.authenticate(token)

    def _quote(
        self,
        start: str = "2026-12-02",
        end: str = "2026-12-04",
        room_type: str = "bay-king",
    ) -> dict:
        return self.booking.quote(room_type, start, end, 1, 1)

    def _book(
        self, actor: db.Actor, quote: dict, key: str, *, repeat: bool = False
    ) -> dict:
        return self.booking.create(
            actor,
            quote["room_type_id"],
            quote["check_in"],
            quote["check_out"],
            1,
            ["陈小明"],
            quote["token"],
            key,
            allow_repeat=repeat,
        )

    def _inventory(self, room_type: str = "bay-king") -> dict[str, int]:
        with self.store.read() as conn:
            return {
                row["day"]: row["occupied"]
                for row in conn.execute(
                    "SELECT day,occupied FROM inventory WHERE room_type_id=? "
                    "AND occupied>0",
                    (room_type,),
                )
            }

    def test_stale_price_and_exclusive_departure(self) -> None:
        old = self._quote()
        self.assertEqual(old["total"], 64000)
        self.catalog.set_day(
            self.manager, "bay-king", "2026-12-03", price=41000
        )
        with self.assertRaisesRegex(db.DomainError, "报价已变化"):
            self._book(self.guest, old, "same")
        self.assertFalse(self._inventory())
        current = self._quote()
        self.assertEqual(current["total"], 73000)
        order = self._book(self.guest, current, "same")
        self.assertEqual(order["status"], "pending")
        self.assertEqual(self._inventory(), {"2026-12-02": 1, "2026-12-03": 1})

    def test_replay_duplicate_intent_and_role_scope(self) -> None:
        quote = self._quote()
        first = self._book(self.guest, quote, "book-1")
        with self.assertRaisesRegex(db.DomainError, "相同订房意图"):
            self._book(self.guest, quote, "book-2")
        with self.assertRaisesRegex(db.DomainError, "不同的内容"):
            self._book(self.guest, quote, "book-1", repeat=True)
        with self.assertRaisesRegex(db.DomainError, "本人订单"):
            self.booking.detail(self.other, first["id"])
        cancelled = self.booking.cancel(self.guest, first["id"], 1, "cancel")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self._book(self.guest, quote, "book-1"), first)
        self.assertFalse(self._inventory())
        second = self._book(self.guest, quote, "book-2", repeat=True)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self._inventory(), {"2026-12-02": 1, "2026-12-03": 1})

    def test_two_customers_contend_for_the_last_room(self) -> None:
        for day in ("2026-12-02", "2026-12-03"):
            self.catalog.set_day(self.manager, "bay-king", day, capacity=1)
        quote = self._quote()
        gate = threading.Barrier(2, timeout=5)

        def reserve(actor: db.Actor) -> str:
            gate.wait()
            try:
                return self._book(actor, quote, "last-room")["status"]
            except catalog.Unavailable as exc:
                return str(exc)

        with futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, (self.guest, self.other)))
        self.assertEqual(results.count("pending"), 1)
        self.assertTrue(
            any(
                "库存不足" in result or "余量不足" in result
                for result in results
            )
        )
        self.assertEqual(self._inventory(), {"2026-12-02": 1, "2026-12-03": 1})

    def test_order_and_allocations_rollback_on_audit_failure(self) -> None:
        with self.store.write() as conn:
            conn.execute(
                "CREATE TRIGGER fail_create BEFORE INSERT ON audit_log"
                " WHEN NEW.action='create' BEGIN SELECT RAISE(ABORT,'audit "
                "failed'); END"
            )
        quote = self._quote()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "audit failed"):
            self._book(self.guest, quote, "rollback")
        self.assertFalse(self._inventory())
        with self.store.write() as conn:
            for table in (
                "orders",
                "allocations",
                "allocation_events",
                "order_versions",
                "booking_intents",
                "requests",
            ):
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                    0,
                )
            conn.execute("DROP TRIGGER fail_create")
        self.assertEqual(
            self._book(self.guest, quote, "rollback")["status"], "pending"
        )

    def test_exchange_keeps_old_order_until_all_new_nights_are_available(
        self,
    ) -> None:
        order_id = self._book(self.guest, self._quote(), "book")["id"]
        self.booking.pay(self.guest, order_id, 1, "pay")
        self.catalog.set_day(
            self.manager, "bay-king", "2026-12-03", stopped=True
        )
        preview = self.booking.change_quote(
            self.guest, order_id, "2026-12-03", "2026-12-05", 1, 1
        )
        self.catalog.set_day(self.manager, "bay-king", "2026-12-04", capacity=0)
        with self.assertRaisesRegex(db.DomainError, "2026-12-04"):
            self.booking.change(
                self.guest,
                order_id,
                2,
                "2026-12-03",
                "2026-12-05",
                1,
                ["陈小明"],
                preview["token"],
                "exchange",
            )
        self.assertEqual(self._inventory(), {"2026-12-02": 1, "2026-12-03": 1})
        self.assertEqual(
            self.booking.detail(self.guest, order_id)["version"], 2
        )
        self.catalog.set_day(self.manager, "bay-king", "2026-12-04", capacity=1)
        current = self.booking.change_quote(
            self.guest, order_id, "2026-12-03", "2026-12-05", 1, 1
        )
        changed = self.booking.change(
            self.guest,
            order_id,
            2,
            "2026-12-03",
            "2026-12-05",
            1,
            ["陈小明"],
            current["token"],
            "exchange",
        )
        self.assertEqual(changed["version"], 3)
        self.assertEqual(changed["total"], 68000)
        self.assertEqual(self._inventory(), {"2026-12-03": 1, "2026-12-04": 1})

    def test_deadline_is_exclusive_and_sweep_is_repeatable(self) -> None:
        order = self._book(self.guest, self._quote(), "book")
        self.time = dt.datetime.fromisoformat(order["pay_deadline"])
        with self.assertRaisesRegex(db.DomainError, "支付已超时"):
            self.booking.pay(self.guest, order["id"], 1, "pay")
        self.ops.run_due()
        self.ops.run_due()
        detail = self.booking.detail(self.guest, order["id"])
        self.assertEqual(
            (detail["status"], detail["version"]), ("cancelled", 2)
        )
        self.assertEqual(detail["payments"], [])
        self.assertFalse(self._inventory())

    def test_refund_retries_reuse_allocations_from_both_payments(self) -> None:
        order_id = self._book(self.guest, self._quote(), "book")["id"]
        paid = self.booking.pay(self.guest, order_id, 1, "pay")
        self.assertEqual(self.booking.pay(self.guest, order_id, 1, "pay"), paid)
        quote = self.booking.change_quote(
            self.guest,
            order_id,
            "2026-12-02",
            "2026-12-04",
            1,
            1,
            room_type_id="bay-twin",
        )
        changed = self.booking.change(
            self.guest,
            order_id,
            2,
            "2026-12-02",
            "2026-12-04",
            1,
            ["陈小明"],
            quote["token"],
            "exchange",
            room_type_id="bay-twin",
        )
        self.assertIn("additional_payment_id", changed)
        self.assertFalse(self._inventory())
        result = self.booking.cancel(self.guest, order_id, 3, "cancel")
        refund_id = result["refund"]["id"]
        self.assertEqual(result["refund"]["amount"], 72000)
        self.assertEqual(
            self.booking.cancel(self.guest, order_id, 3, "cancel"), result
        )
        failed = self.ops.retry_refund(
            self.manager, refund_id, simulate_failure=True
        )
        self.assertEqual(failed["status"], "processing")
        success = self.ops.retry_refund(self.manager, refund_id)
        self.assertEqual(success["status"], "refunded")
        self.assertEqual(
            self.ops.retry_refund(self.manager, refund_id), success
        )
        refunds = self.ops.list_refunds(self.guest, order_id)
        self.assertEqual(len(refunds), 1)
        self.assertEqual(
            sorted(item["amount"] for item in refunds[0]["allocations"]),
            [8000, 64000],
        )
        self.assertFalse(self._inventory("bay-twin"))

    def test_front_desk_room_conflict_and_early_checkout(self) -> None:
        order = self._book(self.guest, self._quote(), "one")
        second = self._book(self.other, self._quote(), "two")
        for actor, item in ((self.guest, order), (self.other, second)):
            self.booking.pay(actor, item["id"], 1, "pay")
        order_id = order["id"]
        self.time = dt.datetime(2026, 12, 2, 15, tzinfo=db.SHANGHAI)
        entered = self.ops.check_in(
            self.desk, order_id, 2, ["301"], ["陈小明"], key="arrive"
        )
        self.assertEqual(entered["status"], "staying")
        with self.assertRaisesRegex(db.DomainError, "房号"):
            self.ops.check_in(
                self.desk,
                second["id"],
                2,
                ["301"],
                ["陈小明"],
                key="arrive-second",
            )
        self.assertEqual(self._inventory(), {"2026-12-02": 2, "2026-12-03": 2})
        self.time = dt.datetime(2026, 12, 3, 10, tzinfo=db.SHANGHAI)
        preview = self.ops.checkout_preview(self.desk, order_id)
        self.assertEqual(preview["retained_fee"], 32000)
        self.assertEqual(preview["released_nights"], ["2026-12-03"])
        result = self.ops.checkout(
            self.desk,
            order_id,
            3,
            key="depart",
            confirmed=True,
            settlement_token=preview["settlement_token"],
        )
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["refund"]["amount"], 32000)
        self.assertEqual(self._inventory(), {"2026-12-02": 2, "2026-12-03": 1})
        self.assertEqual(
            self.ops.list_rooms(self.desk, "bay")[0]["status"], "dirty"
        )

    def test_checkout_rejects_preview_from_different_billing_window(
        self,
    ) -> None:
        order_id = self._book(self.guest, self._quote(), "book")["id"]
        self.booking.pay(self.guest, order_id, 1, "pay")
        self.time = dt.datetime(2026, 12, 2, 15, tzinfo=db.SHANGHAI)
        self.ops.check_in(
            self.desk, order_id, 2, ["301"], ["陈小明"], key="arrive"
        )
        self.time = dt.datetime(2026, 12, 3, 12, tzinfo=db.SHANGHAI)
        preview = self.ops.checkout_preview(self.desk, order_id)
        self.assertEqual(preview["refund_amount"], 32000)
        self.time += dt.timedelta(microseconds=1)
        with self.assertRaisesRegex(db.DomainError, "试算"):
            self.ops.checkout(
                self.desk,
                order_id,
                3,
                key="depart",
                confirmed=True,
                settlement_token=preview["settlement_token"],
            )
        self.assertEqual(
            self.booking.detail(self.guest, order_id)["status"], "staying"
        )
        current = self.ops.checkout_preview(self.desk, order_id)
        self.assertEqual(current["refund_amount"], 0)

    def test_hotel_freeze_blocks_payment_and_preserves_confirmed_order(
        self,
    ) -> None:
        quote = self._quote()
        pending = self._book(self.guest, quote, "pending")
        confirmed = self._book(self.other, quote, "confirmed")
        self.booking.pay(self.other, confirmed["id"], 1, "pay")
        freeze = self.ops.set_hotel_freeze(
            self.manager, "bay", True, "供水故障"
        )
        self.assertIn(pending["id"], freeze["affected"]["pending"])
        with self.assertRaisesRegex(db.DomainError, "付款已冻结"):
            self.booking.pay(self.guest, pending["id"], 1, "pay")
        self.time = dt.datetime.fromisoformat(confirmed["arrival_deadline"])
        self.ops.run_due()
        manager = self._actor("13800000004", verified=True)
        self.ops.set_hotel_freeze(manager, "bay", False, "供水恢复")
        self.ops.run_due()
        self.assertEqual(
            self.booking.detail(self.guest, pending["id"])["status"],
            "cancelled",
        )
        self.assertEqual(
            self.booking.detail(self.other, confirmed["id"])["status"],
            "confirmed",
        )
        self.assertEqual(self._inventory(), {"2026-12-02": 1, "2026-12-03": 1})
        result = self.ops.cancel_for_hotel(
            manager,
            confirmed["id"],
            2,
            "原入住日停业",
            "已联系顾客",
            key="hotel-refund",
        )
        self.assertEqual(result["refund"]["amount"], 64000)
        history = self.booking.detail(self.other, confirmed["id"])
        self.assertEqual(len(history["payments"]), 1)
        self.assertEqual(
            [item["status"] for item in history["versions"]],
            ["pending", "confirmed", "cancelled"],
        )
        self.assertFalse(self._inventory())

    def test_no_show_releases_unused_nights_and_preserves_first_fee(
        self,
    ) -> None:
        order = self._book(self.guest, self._quote(), "book")
        self.booking.pay(self.guest, order["id"], 1, "pay")
        self.time = dt.datetime.fromisoformat(order["arrival_deadline"])
        self.ops.run_due()
        changed = self.booking.detail(self.guest, order["id"])
        self.assertEqual(changed["status"], "no_show")
        self.assertEqual(changed["refunds"][0]["amount"], 32000)
        self.assertEqual(self._inventory(), {"2026-12-02": 1})

    def test_failed_passwords_are_committed_and_login_unlocks_at_boundary(
        self,
    ) -> None:
        for _ in range(5):
            with self.assertRaisesRegex(db.DomainError, "密码错误"):
                self.identity.login("13800000001", "Wrong2026")
        with self.assertRaisesRegex(db.DomainError, "账号已锁定"):
            self.identity.login("13800000001", "Demo2026")
        self.time += dt.timedelta(minutes=15)
        token = self.identity.login("13800000001", "Demo2026")
        self.assertEqual(self.identity.authenticate(token).id, "demo-guest")
        self.identity.logout(token)
        with self.assertRaisesRegex(db.DomainError, "会话无效"):
            self.identity.authenticate(token)
