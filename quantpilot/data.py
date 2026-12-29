"""AKShare data ingestion and deterministic demo data."""
from __future__ import annotations
import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
import numpy as np
import pandas as pd

COLS = {"日期": "date", "股票代码": "symbol", "开盘": "open", "收盘": "close", "最高": "high", "最低": "low", "成交量": "volume", "成交额": "amount"}
NUMERIC = ["open", "high", "low", "close", "volume", "amount"]


def clean_bars(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    if not set(COLS).difference({"股票代码"}).issubset(df.columns):
        raise ValueError(f"{symbol}: missing AKShare columns {set(COLS).difference(df.columns)}")
    out = df.rename(columns=COLS).copy()
    out["symbol"] = symbol
    out = out[["date", "symbol", *NUMERIC]]
    out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.normalize()
    for c in NUMERIC:
        out[c] = pd.to_numeric(out[c], errors="coerce")
    out = out.dropna(subset=["date", "open", "close", "high", "low", "volume"])
    out = out.loc[(out[["open", "high", "low", "close"]] > 0).all(axis=1) & (out.volume >= 0)]
    return out.sort_values("date").drop_duplicates(["date", "symbol"], keep="last").reset_index(drop=True)


def load_symbols(path: str) -> list[str]:
    df = pd.read_csv(path, dtype={"symbol": str})
    return df.symbol.str.zfill(6).drop_duplicates().tolist()


def download(outdir: str, universe: str, start: str, end: str, adjust: str, pause: float, retries: int) -> None:
    import akshare as ak  # only online path needs AKShare
    p = Path(outdir); p.mkdir(parents=True, exist_ok=True)
    failed = []
    symbols = load_symbols(universe)
    for symbol in symbols:
        dest = p / f"{symbol}.parquet"
        if dest.exists():
            print(f"skip cached: {symbol}"); continue
        for attempt in range(retries):
            try:
                raw = ak.stock_zh_a_hist(symbol=symbol, period="daily", start_date=start, end_date=end, adjust=adjust)
                if raw.empty: raise ValueError("empty API response")
                clean = clean_bars(raw, symbol)
                if clean.empty: raise ValueError("no usable rows")
                clean.to_parquet(dest, index=False)
                print(f"saved {symbol}: {len(clean)} bars")
                break
            except Exception as exc:
                if attempt + 1 == retries:
                    print(f"FAILED {symbol}: {exc}"); failed.append({"symbol":symbol,"error":str(exc)})
                else: time.sleep(min(2 ** attempt, 8))
            finally: time.sleep(pause)
    meta = {"downloaded_at_utc":datetime.now(timezone.utc).isoformat(),"source":"AKShare stock_zh_a_hist","adjust":adjust,"start":start,"end":end,"universe_file":universe,"failed":failed,"warning":"qfq/hfq history is not guaranteed point-in-time; raw prices omit corporate-action adjustment"}
    (p / "provenance.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"done; failed {len(failed)} / {len(symbols)}")
    if failed: raise SystemExit("Some tickers failed; retry after checking the API and cache")


def demo(outdir: str, n: int = 30, seed: int = 42) -> None:
    """Generate deterministic, synthetic panel. NEVER treat synthetic results as market evidence."""
    p = Path(outdir); p.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2020-01-02", "2026-10-30")
    for i in range(n):
        symbol = f"{i + 1:06d}"
        market = rng.normal(0, 0.011, len(dates))
        innovations = rng.normal(0, .016, len(dates))
        returns = market * .3 + innovations
        close = 10 * np.exp(np.cumsum(returns)) * (1 + i/20)
        open_ = close * np.exp(rng.normal(0, .003, len(dates)))
        high = np.maximum(open_, close) * (1 + rng.uniform(.001,.015,len(dates)))
        low = np.minimum(open_, close) * (1 - rng.uniform(.001,.015,len(dates)))
        volume = rng.lognormal(13, .35, len(dates))
        df = pd.DataFrame({"date":dates,"symbol":symbol,"open":open_,"high":high,"low":low,"close":close,"volume":volume,"amount":volume * close})
        df.to_parquet(p / f"{symbol}.parquet", index=False)
    (p / "provenance.json").write_text(json.dumps({"source":"synthetic","seed":seed,"warning":"NOT real A-share data"}, indent=2))
    print(f"Generated {n} synthetic symbols and {len(dates)} trading days at {p}")


def main() -> None:
    ap=argparse.ArgumentParser()
    sub=ap.add_subparsers(dest="mode", required=True)
    d=sub.add_parser("download"); d.add_argument("--outdir", default="data/raw/akshare");d.add_argument("--universe",default="configs/universe.csv");d.add_argument("--start",default="20200101");d.add_argument("--end",default="20261030");d.add_argument("--adjust",choices=["qfq","hfq","none"],default="qfq");d.add_argument("--pause",type=float,default=1.0);d.add_argument("--retries",type=int,default=3)
    s=sub.add_parser("demo");s.add_argument("--outdir",default="data/raw/demo");s.add_argument("--symbols",type=int,default=30)
    a=ap.parse_args()
    if a.mode=="demo": demo(a.outdir,a.symbols)
    else: download(a.outdir,a.universe,a.start,a.end,"" if a.adjust=="none" else a.adjust,a.pause,a.retries)
if __name__=="__main__": main()
