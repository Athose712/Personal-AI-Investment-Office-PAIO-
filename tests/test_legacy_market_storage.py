import json
import sys
from unittest.mock import Mock

import pandas as pd
import pytest

from quantpilot.data import clean_bars, download


def bars(*days):
    return pd.DataFrame([dict(日期=f"2026-12-{day}", 开盘=10, 最高=11, 最低=9, 收盘=10,
                              成交量=1000, 成交额=10000) for day in days])


def test_duplicate_bars_are_order_independent():
    df = bars(21, 21)
    assert len(clean_bars(df, "600519")) == 1
    df.loc[1, "收盘"] = 11
    for rows in (df, df.iloc[::-1]):
        with pytest.raises(ValueError, match="600519"):
            clean_bars(rows, "600519")
    with pytest.raises(ValueError, match="600519"):
        clean_bars(df.assign(股票代码="000001"), "600519")


def test_failed_import_keeps_previous_snapshot(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    ingest = pytest.importorskip("quantpilot.storage").ingest
    db = str(tmp_path / "market.duckdb")
    frame = clean_bars(bars(21), "600519")
    frame.to_parquet(tmp_path / "a.parquet")
    ingest(tmp_path, db)
    frame.assign(close=11).to_parquet(tmp_path / "a.parquet")
    ingest(tmp_path, db)
    frame.to_parquet(tmp_path / "b.parquet")
    with pytest.raises(duckdb.ConstraintException):
        ingest(tmp_path, db)
    for path in tmp_path.glob("[ab].parquet"):
        frame.iloc[:0].to_parquet(path)
    with pytest.raises(ValueError, match="Empty"):
        ingest(tmp_path, db)
    with duckdb.connect(db, read_only=True) as con:
        assert con.execute("SELECT symbol, close FROM bars").fetchall() == [("600519", 11)]


def test_download_binds_cache_to_request_and_data(tmp_path, monkeypatch):
    api = Mock()
    monkeypatch.setitem(sys.modules, "akshare", api)
    universe = tmp_path / "symbols.csv"
    universe.write_text("symbol\n600519\n")
    path = tmp_path / "600519.parquet"
    clean_bars(bars(21), "600519").to_parquet(path)

    def fetch(end="20261222", adjust="qfq"):
        download(str(tmp_path), str(universe), "20261221", end, adjust, 0, 1)

    api.stock_zh_a_hist.return_value = bars(21, 22)
    fetch()
    fetch()
    assert api.stock_zh_a_hist.call_count == 1
    api.stock_zh_a_hist.return_value = bars(21, 22, 23)
    fetch("20261223")
    fetch("20261223", "hfq")
    assert api.stock_zh_a_hist.call_count == 3
    assert len(pd.read_parquet(path)) == 3
    duckdb = pytest.importorskip("duckdb")
    ingest = pytest.importorskip("quantpilot.storage").ingest
    db = str(tmp_path / "market.duckdb")
    clean_bars(bars(21), "000001").to_parquet(tmp_path / "000001.parquet")
    ingest(tmp_path, db)
    clean_bars(bars(21), "600519").to_parquet(path)
    with pytest.raises(ValueError):
        ingest(tmp_path, db)
    fetch("20261223", "hfq")
    assert api.stock_zh_a_hist.call_count == 4
    before = path.read_bytes()
    api.stock_zh_a_hist.side_effect = OSError("offline")
    with pytest.raises(SystemExit):
        fetch("20261224", "hfq")
    assert path.read_bytes() == before
    assert json.loads((tmp_path / "provenance.json").read_text())["failed"]
    with pytest.raises(ValueError):
        ingest(tmp_path, db)
    with duckdb.connect(db, read_only=True) as con:
        assert con.execute("SELECT count(*) FROM bars").fetchone() == (3,)


def test_unobserved_end_date_cannot_be_reused_as_complete(tmp_path, monkeypatch):
    api = Mock()
    monkeypatch.setitem(sys.modules, "akshare", api)
    universe = tmp_path / "u.csv"
    universe.write_text("symbol\n600519\n")
    api.stock_zh_a_hist.side_effect = [bars(21), bars(21, 22)]
    for _ in range(2):
        download(tmp_path, universe, "20261221", "20261222", "", 0, 1)
    assert api.stock_zh_a_hist.call_count == 2
    assert len(pd.read_parquet(tmp_path / "600519.parquet")) == 2
