"""单晚报价的输入来自房型配置和当日库存。金额单位为分。"""

import pytest

from boan import catalog


DAY = "2026-12-02"
ROOM_TYPE = {
    "hotel_status": "approved",
    "frozen": 0,
    "hotel_stopped": 0,
    "stopped": 0,
    "base_price": 32000,
}
DAY_ROW = {"capacity": 3, "occupied": 0, "stopped": 0, "price": None, "version": 7}


@pytest.mark.parametrize(
    "updates, rooms, retained, price, subtotal, available",
    [
        pytest.param({}, 1, 0, 32000, 32000, 3, id="base-price"),
        pytest.param({"price": 37550}, 2, 0, 37550, 75100, 3, id="daily-price"),
        pytest.param({"occupied": 2}, 1, 0, 32000, 32000, 1, id="last-room"),
        pytest.param({"occupied": 2}, 2, 1, 32000, 64000, 2, id="add-one-to-held"),
        pytest.param({"occupied": 1}, 2, 1, 32000, 64000, 3, id="held-plus-spare"),
        pytest.param(
            {"occupied": 3, "stopped": 1}, 1, 1, 32000, 32000, 1,
            id="keep-held-on-stopped-sold-out-day",
        ),
        pytest.param(
            {"occupied": 3}, 1, 2, 32000, 32000, 2, id="reduce-held-on-sold-out-day",
        ),
    ],
)
def test_exact_quote(updates, rooms, retained, price, subtotal, available):
    actual = catalog._night(DAY, {**DAY_ROW, **updates}, ROOM_TYPE, rooms, retained)
    assert actual == {
        "day": DAY, "unit_price": price, "room_count": rooms,
        "subtotal": subtotal, "available": available, "version": 7,
    }


@pytest.mark.parametrize(
    "room_updates, day_updates, rooms, retained, reason",
    [
        pytest.param({}, None, 1, 0, "未开放库存", id="no-calendar-row"),
        pytest.param({"hotel_status": "pending"}, {}, 1, 0, "不接受新增预订", id="unapproved"),
        pytest.param({"frozen": 1}, {}, 1, 0, "不接受新增预订", id="frozen"),
        pytest.param({"hotel_stopped": 1}, {}, 1, 0, "不接受新增预订", id="hotel-stopped"),
        pytest.param({"stopped": 1}, {}, 1, 0, "不接受新增预订", id="room-type-stopped"),
        pytest.param({}, {"stopped": 1}, 1, 0, "不接受新增预订", id="day-stopped"),
        pytest.param({}, {"occupied": 2}, 2, 0, "余量不足 2 间", id="too-few-rooms"),
        pytest.param({}, {"occupied": 3}, 2, 1, "余量不足 1 间", id="not-enough-to-extend"),
    ],
)
def test_rejection(room_updates, day_updates, rooms, retained, reason):
    row = None if day_updates is None else {**DAY_ROW, **day_updates}
    with pytest.raises(catalog.Unavailable) as error:
        catalog._night(DAY, row, {**ROOM_TYPE, **room_updates}, rooms, retained)
    assert str(error.value) == f"{DAY} {reason}"
