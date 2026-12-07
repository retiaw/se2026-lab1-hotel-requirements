"""Check whether the baseline review's negative-remaining example can persist."""
import datetime as dt
import json
from pathlib import Path
import sqlite3
import tempfile

from boan import catalog, db


def main():
    day = "2026-12-02"
    with tempfile.TemporaryDirectory() as directory:
        clock = dt.datetime(2026, 11, 29, 9, tzinfo=db.SHANGHAI)
        store = db.Store(Path(directory) / "stock.db", lambda: clock)
        store.initialize()
        db.seed_demo(store)
        update = "UPDATE inventory SET capacity=4,occupied=? WHERE room_type_id=? AND day=?"
        try:
            with store.write() as conn:
                conn.execute(update, (5, "bay-king", day))
        except sqlite3.IntegrityError as error:
            rejected = str(error)
        else:
            raise AssertionError("database admitted over-capacity inventory")
        with store.write() as conn:
            assert conn.execute(update, (4, "bay-king", day)).rowcount == 1
            actual = catalog.quote(conn, "bay-king", day, "2026-12-03", 1, 1, retained={day: 2})
        print(json.dumps({"capacity4_occupied5": rejected,
                          "capacity4_occupied4_retained2_requested1": actual["nights"][0]},
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
