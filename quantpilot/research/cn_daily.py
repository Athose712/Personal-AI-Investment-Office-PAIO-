"""只在 CNEquity worker 中取公开、不复权日线，不写湖。"""
import time
from collections import Counter
from datetime import date
from hashlib import sha256
from math import isfinite


def _read(url, headers, receipts):
    import httpx

    body = bytearray()
    receipt = dict(url=url)
    receipts.append(receipt)
    with httpx.stream('GET', url, headers=headers, timeout=10, follow_redirects=False) as response:
        receipt['status'] = response.status_code
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=65536):
            if len(body) + len(chunk) > 3_000_000:
                raise ValueError('响应过大')
            body.extend(chunk)
    receipt['sha256'] = sha256(body).hexdigest()
    return bytes(body)


def _valid(row):
    op, hi, lo, close, volume, amount = (row[k] for k in ('open', 'high', 'low', 'close', 'volume', 'amount'))
    return (all(isfinite(x) and x > 0 for x in (op, hi, lo, close))
            and lo <= min(op, close) <= max(op, close) <= hi
            and type(volume) is int and 0 < volume < 2**63
            and (amount is None or isfinite(amount) and amount > 0 and lo * volume - 1 <= amount <= hi * volume + 1))


def check_bars(records, symbols, sessions, adjust='none'):
    seen = {symbol: set() for symbol in symbols}
    required = ['open', 'high', 'low', 'close', 'volume', 'amount']
    if adjust != 'none':
        required.extend(['adj_open', 'adj_high', 'adj_low', 'adj_close'])
    gaps = []
    for row in records:
        symbol, day = row['symbol'], row['trade_date']
        if symbol not in seen or day not in sessions or day in seen[symbol]:
            raise ValueError('日线包含未请求的股票、非交易日或重复记录')
        seen[symbol].add(day)
        fields = [name for name in required if row.get(name) is None]
        if fields:
            gaps.append(dict(symbol=symbol, trade_date=day, fields=fields))
    missing_days = {s: sorted(sessions - seen[s]) for s in symbols if sessions - seen[s]}
    status = 'partial' if missing_days or gaps else 'complete'
    return dict(status=status if records else 'no_results', missing_days=missing_days,
                missing_fields=gaps, missing_amount=sum('amount' in gap['fields'] for gap in gaps))


def _ths_year(symbol, year, receipts):
    # CNEquity 0.32.0 的 fetch_stock_bars 会跟随跳转，只复用其年文件格式与解析器。
    from cnequity.datasets.daily_bars import ths
    from cnequity.sources.ths import HEADERS, unwrap_jsonp

    url = ths._STOCK_KLINE_URL.format(code=symbol[:6], part=year)
    payload = unwrap_jsonp(_read(url, HEADERS, receipts).decode(errors='replace'))
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), str):
        raise ValueError('同花顺日线格式异常')
    return [row for row in ths._parse_stock_kline(payload, symbol) if row['trade_date'].year == year]


def public_bars(symbols, start, end):
    """输入由主进程限制代码、日期和数量。每个股日只采用一个来源。"""
    import httpx
    from cnequity.datasets.daily_bars import sina
    from cnequity.datasets.daily_bars.exchange_history import parse_sse_dayk
    from cnequity.datasets.trading_calendar.exchange_calendar import build_trading_calendar
    from cnequity.domain import market_time

    first, last = date.fromisoformat(start), date.fromisoformat(end)
    sessions = {d for d, opened in build_trading_calendar(first, last).iter_rows() if opened}
    now = market_time.shanghai_now()
    pending = {d for d in sessions if d > now.date() or not market_time.is_session_final(d, now)}
    records, errors, receipts = [], [], []
    next_ths = 0
    for symbol in symbols:
        missing = sessions - pending

        def fill(source, read):
            try:
                rows = read()
                counts = Counter(row['trade_date'] for row in rows)
                for row in rows:
                    day = row['trade_date']
                    if day not in missing:
                        continue
                    if counts[day] > 1 or row['symbol'] != symbol or not _valid(row):
                        errors.append(dict(symbol=symbol, source=source, trade_date=day.isoformat(),
                                           error='duplicate_day' if counts[day] > 1 else 'invalid_bar'))
                        continue
                    records.append(dict(row, source=source, trade_date=day.isoformat()))
                    missing.remove(day)
            except (httpx.HTTPError, OSError, ValueError, RuntimeError, ArithmeticError, TypeError, KeyError) as exc:
                error = f'HTTP {exc.response.status_code}' if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                errors.append(dict(symbol=symbol, source=source, error=error))

        if missing and symbol.endswith('.SH'):
            url = (f'https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{symbol[:6]}'
                   '?select=date,open,high,low,close,volume,amount&begin=0&end=-1&period=day')
            fill('sse', lambda: parse_sse_dayk(_read(url, {'Referer': 'https://www.sse.com.cn/'}, receipts),
                                                symbol, trade_dates=missing).to_dicts())
        for year in sorted({d.year for d in missing}):
            time.sleep(max(0, next_ths - time.monotonic()))
            next_ths = time.monotonic() + 1
            fill('ths', lambda: _ths_year(symbol, year, receipts))
        if missing:
            def record_request(request):
                receipts.append(dict(url=str(request.url)))

            with httpx.Client(timeout=10, follow_redirects=False, event_hooks={'request': [record_request]}) as client:
                fill('sina', lambda: sina.fetch_daily_bars_sina(
                    symbol, start=min(missing), end=max(missing), client=client).to_dicts())

    records.sort(key=lambda r: (symbols.index(r['symbol']), r['trade_date']))
    result = check_bars(records, symbols, {d.isoformat() for d in sessions})
    if pending:
        result.update(status='partial', unsettled_days=sorted(d.isoformat() for d in pending))
    present = {r['symbol'] for r in records}
    return dict(result, records=records, errors=errors, receipts=receipts, retrieved_at=market_time.shanghai_now().isoformat(),
                missing_symbols=[s for s in symbols if s not in present],
                units=dict(prices='CNY', volume='shares', amount='CNY'))
