import datetime as dt

import pytest

from boan import catalog, db


@pytest.mark.parametrize("count", [0, 1, 364, 365, 366])
def test_stay_bounds(count):
    first = dt.date(2024, 2, 28)
    departure = first + dt.timedelta(days=count)
    if count in (0, 366):
        with pytest.raises(db.DomainError, match="1 至 365 晚"):
            catalog.stay_dates(first, departure)
        return
    nights = catalog.stay_dates(first, departure)
    assert len(nights) == count
    assert nights[0] == first.isoformat()
    assert nights[-1] == (departure - dt.timedelta(days=1)).isoformat()
    assert departure.isoformat() not in nights
    if count > 1:
        assert nights[1] == "2024-02-29"
