"""Feed solver witnesses to the Python functions in the selected source tree."""

import argparse
import datetime as dt
import json
import sys
from pathlib import Path


def replay(catalog, witness):
    case = witness["witness"]
    if witness["property"] == "stay_dates.duration":
        arrival = dt.date(2026, 1, 1)
        departure = arrival + dt.timedelta(days=case["count"])
        result = catalog.stay_dates(arrival, departure)
        return {"nights": len(result), "first": result[0], "last": result[-1]}
    if witness["property"] != "_night.capacity":
        raise ValueError(witness["property"])
    inventory = {
        "capacity": case["capacity"], "occupied": case["occupied"],
        "price": None, "stopped": 0, "version": 1,
    }
    room_type = {
        "hotel_status": "approved", "frozen": 0, "hotel_stopped": 0,
        "stopped": 0, "base_price": 32000,
    }
    return catalog._night("2026-01-01", inventory, room_type, case["rooms"], case["retained"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="path to boan/catalog.py")
    parser.add_argument("witnesses", type=Path, help="seeded.json from check.py")
    args = parser.parse_args()
    sys.path.insert(0, str(args.source.resolve().parents[1]))
    from boan import catalog, db

    assert Path(catalog.__file__).resolve() == args.source.resolve()
    observations = []
    for witness in json.loads(args.witnesses.read_text(encoding="utf-8"))["checks"]:
        if witness["result"] != "sat":
            continue
        result = {"property": witness["property"]}
        try:
            result["return"] = replay(catalog, witness)
        except db.DomainError as error:
            result["exception"] = type(error).__name__
            result["message"] = str(error)
        observations.append(result)
    print(json.dumps(observations, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
