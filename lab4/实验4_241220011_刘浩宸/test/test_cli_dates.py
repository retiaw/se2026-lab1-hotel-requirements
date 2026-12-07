"""Check date validation through the public command-line entry point."""
import json

import pytest

from boan import cli


@pytest.mark.parametrize(
    ("arrival", "departure", "expected"),
    [
        ("2026-12-07", "2026-12-08", 0),
        ("2028-02-29", "2028-03-01", 0),
        ("20261207", "2026-12-08", 2),
        ("2026-W50-1", "2026-12-08", 2),
        ("2026-12-07", "20261208", 2),
        ("2026-02-29", "2026-03-01", 2),
    ],
)
def test_search_dates(tmp_path, capsys, arrival, departure, expected):
    database = ["--db", str(tmp_path / "catalog.sqlite3")]
    assert cli.main([*database, "init"]) == 0
    capsys.readouterr()
    status = cli.main(
        [*database, "search", "南京", "--check-in", arrival, "--check-out", departure]
    )
    out, err = capsys.readouterr()
    assert status == expected
    if expected == 0:
        assert json.loads(out)["items"] == []
    else:
        assert "日期须使用 YYYY-MM-DD" in err
