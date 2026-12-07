"""在正常开放、有余房的日历上生成日期价，从公开报价接口核对金额。"""

import datetime as dt
import json
from pathlib import Path
import subprocess
import sys

from hypothesis import given, seed, settings, strategies as st
import pytest

from boan import catalog, db


DAY = "2026-12-02"
DEPARTURE = "2026-12-03"


@pytest.fixture(scope="module")
def hotel(tmp_path_factory):
    instant = dt.datetime(2026, 11, 29, 9, tzinfo=db.SHANGHAI)
    store = db.Store(tmp_path_factory.mktemp("price-fuzz") / "prices.sqlite3", lambda: instant)
    store.initialize()
    db.seed_demo(store)
    identity = db.Identity(store)
    manager = identity.verify(identity.login("13800000004", "Demo2026"), "Demo2026")
    return catalog.Catalog(store), manager


def set_terms(hotel, rooms, spare, daily_price):
    service, manager = hotel
    service.set_day(
        manager, "bay-king", DAY, capacity=rooms + spare,
        price=daily_price, use_base_price=daily_price is None,
    )


def check_amount(quote, rooms, spare, daily_price):
    expected_price = 32000 if daily_price is None else daily_price
    assert quote["available"] == rooms + spare
    assert len(quote["nights"]) == 1
    night, = quote["nights"]
    assert (night["unit_price"], night["room_count"]) == (expected_price, rooms)
    assert night["subtotal"] == quote["total"] == expected_price * rooms


@seed(241220011)
@settings(max_examples=200, database=None, deadline=None)
@given(
    rooms=st.integers(min_value=1, max_value=3),
    spare=st.integers(min_value=1, max_value=3),
    daily_price=st.one_of(st.none(), st.integers(min_value=10000, max_value=50000)),
)
def test_generated_quotes(hotel, rooms, spare, daily_price):
    set_terms(hotel, rooms, spare, daily_price)
    service, _ = hotel
    quote = service.quote("bay-king", DAY, DEPARTURE, rooms, rooms)
    check_amount(quote, rooms, spare, daily_price)


def test_replay(hotel):
    arguments = json.loads(Path(__file__).with_name("minimal_input.json").read_text())
    set_terms(hotel, **arguments)
    service, _ = hotel
    rooms = str(arguments["rooms"])
    result = subprocess.run(
        [sys.executable, "-m", "boan", "--db", str(service.store.path),
         "quote", "bay-king", "--check-in", DAY, "--check-out", DEPARTURE,
         "--rooms", rooms, "--guests", rooms],
        capture_output=True, text=True, check=False,
    )
    print("报价进程退出码", result.returncode)
    assert result.returncode == 0, result.stderr
    quote = json.loads(result.stdout)
    check_amount(quote, **arguments)
    print("单价、总额、可订量", quote["nights"][0]["unit_price"], quote["total"], quote["available"])
