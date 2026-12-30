"""只在 CNEquity worker 中取公开、不复权日线，不写湖。"""
import json
import time
from collections import Counter
from datetime import date
from hashlib import sha256

from .source_policy import BARS, DAILY, DEFAULT_BARS, PRICE, CoolingDown, record_response, source_attempt, validate_route


def _read(url, headers, receipts):
    import httpx

    body = bytearray()
    receipt = dict(url=url)
    receipts.append(receipt)
    with httpx.stream('GET', url, headers=headers, timeout=10, follow_redirects=False) as response:
        record_response(receipt, response.status_code, response.headers)
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=65536):
            if len(body) + len(chunk) > 3_000_000:
                raise ValueError('响应过大')
            body.extend(chunk)
    receipt['sha256'] = sha256(body).hexdigest()
    return bytes(body)


def _valid(row):
    op, hi, lo, close, volume, amount = (row.get(k) for k in DAILY)
    return (all(type(x) in (float, int) and 0 < x < float('inf') for x in (op, hi, lo, close))
            and lo <= min(op, close) <= max(op, close) <= hi
            and type(volume) is int and 0 < volume < 2**63
            and (amount is None or type(amount) in (float, int) and 0 < amount < float('inf')
                 and lo * volume - 1 <= amount <= hi * volume + 1))


def check_bars(records, symbols, sessions, adjust='none'):
    seen = {symbol: set() for symbol in symbols}
    required = list(DAILY)
    if adjust != 'none':
        required.extend(['adj_open', 'adj_high', 'adj_low', 'adj_close'])
    gaps, invalid = [], []
    for row in records:
        symbol, day = row['symbol'], row['trade_date']
        if symbol not in seen or day not in sessions or day in seen[symbol]:
            raise ValueError('日线包含未请求的股票、非交易日或重复记录')
        seen[symbol].add(day)
        fields = [name for name in required if row.get(name) is None]
        if fields:
            gaps.append(dict(symbol=symbol, trade_date=day, fields=fields))
        if not _valid(row):
            invalid.append(dict(symbol=symbol, trade_date=day, reason='invalid_price_volume_or_amount'))
    missing_days = {s: sorted(sessions - seen[s]) for s in symbols if sessions - seen[s]}
    status = 'partial' if missing_days or gaps or invalid else 'complete'
    return dict(status=status if records else 'no_results', missing_days=missing_days,
                missing_fields=gaps, invalid_bars=invalid, missing_amount=sum('amount' in gap['fields'] for gap in gaps))


def _ths_year(symbol, year, receipts):
    # CNEquity 0.32.0 的 fetch_stock_bars 会跟随跳转，只复用其年文件格式与解析器。
    from cnequity.datasets.daily_bars import ths
    from cnequity.sources.ths import HEADERS, unwrap_jsonp

    url = ths._STOCK_KLINE_URL.format(code=symbol[:6], part=year)
    payload = unwrap_jsonp(_read(url, HEADERS, receipts).decode(errors='replace'))
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), str):
        raise ValueError('同花顺日线格式异常')
    return [row for row in ths._parse_stock_kline(payload, symbol) if row['trade_date'].year == year]


def _bao_history(symbol, days, receipts):
    from contextlib import redirect_stdout
    from io import StringIO
    from .investment_providers import _public_baostock, _baostock_rows

    fields = ('date', 'code', 'open', 'high', 'low', 'close', 'volume', 'amount', 'adjustflag', 'tradestatus')
    code = symbol[-2:].lower() + '.' + symbol[:6]
    query = dict(start_date=min(days).isoformat(), end_date=max(days).isoformat(), frequency='d', adjustflag='3')
    receipt = dict(method='query_history_k_data_plus', code=code, **query)
    receipts.append(receipt)
    # The SDK prints connection failures. The worker stdout must remain a single JSON value.
    with redirect_stdout(StringIO()), _public_baostock() as client:
        rows = _baostock_rows(client.query_history_k_data_plus(code, ','.join(fields), **query), fields)
    receipt['sha256'] = sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
    bars = []
    for r in rows:
        if r['code'] != code or r['adjustflag'] != '3' or r['tradestatus'] not in ('0', '1'):
            raise ValueError('BaoStock 代码、复权或交易状态异常')
        if r['tradestatus'] == '0':
            receipt.setdefault('suspended', []).append(r['date'])
            continue
        bars.append(dict(symbol=symbol, trade_date=date.fromisoformat(r['date']), volume=int(r['volume']),
                         amount=float(r['amount']) if r['amount'] else None,
                         **{k: float(r[k]) for k in ('open', 'high', 'low', 'close')}))
    return bars


def _fetch(source, symbol, days, receipts):
    if source == 'ths':
        return _ths_year(symbol, min(days).year, receipts)
    if source == 'sse':
        from cnequity.datasets.daily_bars.exchange_history import parse_sse_dayk
        url = (f'https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{symbol[:6]}'
               '?select=date,open,high,low,close,volume,amount&begin=0&end=-1&period=day')
        body = _read(url, {'Referer': 'https://www.sse.com.cn/'}, receipts)
        return parse_sse_dayk(body, symbol, trade_dates=days).to_dicts()
    if source == 'baostock':
        return _bao_history(symbol, days, receipts)
    if source != 'sina':
        raise ValueError('未登记的日线渠道')
    import httpx
    from cnequity.datasets.daily_bars import sina

    def record(request):
        receipts.append(dict(url=str(request.url)))

    def response(reply):
        record_response(receipts[-1], reply.status_code, reply.headers)

    with httpx.Client(timeout=10, follow_redirects=False,
                      event_hooks={'request': [record], 'response': [response]}) as client:
        return sina.fetch_daily_bars_sina(symbol, start=min(days), end=max(days), client=client).to_dicts()


def _merge(rows, symbol, source, days, chosen, errors, conflicts, attempt):
    """DSA daily_validator adapted to individual sessions. Rejection isn't a source outage."""
    counts = Counter(r.get('trade_date') for r in rows)
    for row in rows:
        day = row.get('trade_date')
        if day not in days:
            continue
        key = dict(symbol=symbol, trade_date=day.isoformat(), source=source)
        if counts[day] != 1 or row.get('symbol') != symbol or not _valid(row):
            errors.append(dict(key, error='duplicate_day' if counts[day] > 1 else 'invalid_bar'))
            continue
        current = dict(row, **key)
        current.setdefault('amount', None)
        prior = chosen.get(day)
        if prior:
            # Only upgrade a price-only row if the entire raw bar agrees.
            if any(prior[k] != current[k] for k in PRICE):
                conflicts.append(dict(symbol=symbol, trade_date=key['trade_date'], versions=[prior, current]))
                continue
            if current['amount'] is None:
                continue
            attempt.setdefault('replaced', []).append(prior)
        chosen[day] = current


def _query(source, symbol, group, receipts, attempt, health, blocked):
    import httpx
    from equitylake_core.source import FetchError

    before = len(receipts)
    try:
        return _fetch(source, symbol, group, receipts)
    except (httpx.TransportError, FetchError) as exc:
        health['failed'] = not getattr(exc, 'status', None)
        raise
    except ValueError as exc:
        health['failed'] = getattr(exc, 'code', None) in ('NETWORK_ERROR', 'SOURCE_UNAVAILABLE')
        raise
    finally:
        for receipt in receipts[before:]:
            receipt.update(source=source, symbol=symbol, query=attempt['query'])
            if 'status' in receipt:
                health.update({k: receipt[k] for k in ('status', 'auth', 'retry_after') if k in receipt})
                if receipt['status'] in (401, 402) or receipt.get('auth'):
                    blocked.add(source)


def _groups(symbol, route, purpose, sessions, chosen):
    # Recompute gaps after each source. The caller updates chosen between yields.
    for source in route:
        markets, fields, scope = BARS[source]
        if symbol[-2:] not in markets:
            continue
        days = sessions - chosen.keys()
        if purpose == 'amount' and 'amount' in fields:
            days.update(d for d, r in chosen.items() if r['amount'] is None)
        if not days:
            continue
        groups = ([{d for d in days if d.year == y} for y in sorted({d.year for d in days})]
                  if scope == 'year' else [days])
        for group in groups:
            yield source, group


def public_bars(symbols, start, end, *, purpose='default', sources=None, max_queries=None):
    """One source per stock-day. Only use sources included in the request."""
    import httpx
    from cnequity.datasets.trading_calendar.exchange_calendar import build_trading_calendar
    from cnequity.domain import market_time

    validate_route(purpose, sources, max_queries)
    route = DEFAULT_BARS if sources is None else sources
    if purpose == 'amount':
        # Retain the caller's order within each group. Price-only sources are a last resort.
        route = sorted(route, key=lambda name: 'amount' not in BARS[name][1])
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    sessions = {d for d, opened in build_trading_calendar(first, last).iter_rows() if opened}
    now = market_time.shanghai_now()
    pending = {d for d in sessions if d > now.date() or not market_time.is_session_final(d, now)}
    records, errors, receipts, attempts, conflicts = [], [], [], [], []
    next_ths = 0
    blocked = set()
    queries = 0
    for symbol in symbols:
        chosen = {}
        initial_count = queries
        if sessions - pending and not any(symbol[-2:] in BARS[source][0] for source in route):
            attempts.append(dict(symbol=symbol, skipped='no_eligible_source'))
        for source, group in _groups(symbol, route, purpose, sessions - pending, chosen):
            attempt = dict(source=source, symbol=symbol, start=min(group).isoformat(),
                           end=max(group).isoformat(), requested_days=len(group))
            attempts.append(attempt)
            if source in blocked:
                attempt['skipped'] = 'auth_required'
                continue
            if max_queries is not None and queries >= max_queries:
                attempt['skipped'] = 'budget_exhausted'
                continue
            if purpose != 'default' and queries - initial_count >= 2:
                attempt['skipped'] = 'symbol_budget_exhausted'
                continue
            health = {}
            try:
                with source_attempt(source) as health:
                    queries += 1
                    attempt.update(query=queries, requested_at=market_time.shanghai_now().isoformat())
                    if source == 'ths':
                        time.sleep(max(0, next_ths - time.monotonic()))
                        next_ths = time.monotonic() + 1
                    rows = _query(source, symbol, group, receipts, attempt, health, blocked)
                _merge(rows, symbol, source, group, chosen, errors, conflicts, attempt)
                attempt['accepted'] = sum(d in chosen and chosen[d]['source'] == source for d in group)
                attempt['missing_amount'] = [d.isoformat() for d in sorted(group)
                                             if d in chosen and chosen[d]['amount'] is None]
                if not rows:
                    attempt['error'] = 'empty'
            except CoolingDown as exc:
                attempt.update(skipped='cooldown', until=exc.until)
            except (httpx.HTTPError, OSError, ValueError, RuntimeError, ArithmeticError, TypeError, KeyError) as exc:
                code = health.get('status')
                reason = f'HTTP {code}' if code and code >= 300 else getattr(exc, 'code', type(exc).__name__)
                attempt['error'] = reason
                errors.append(dict(symbol=symbol, source=source, error=reason))
            finally:
                attempt.update({k: health[k] for k in ('probe', 'cooldown_until') if k in health})
        records.extend(chosen[day] for day in sorted(chosen))

    result = check_bars(records, symbols, {d.isoformat() for d in sessions})
    if pending:
        result.update(status='partial', unsettled_days=sorted(d.isoformat() for d in pending))
    if conflicts:
        result['status'] = 'review_required'
        # Some screening clients pass only records, dropping the batch-level veto.
        records = [dict(r, status='review_required', price_ready=False, amount_ready=False) for r in records]
    present = {r['symbol'] for r in records}
    price_ready = bool(records) and not result['missing_days'] and not conflicts
    return dict(result, records=records, errors=errors, receipts=receipts, retrieved_at=market_time.shanghai_now().isoformat(),
                missing_symbols=[s for s in symbols if s not in present], conflicts=conflicts, attempts=attempts,
                queries=queries, max_queries=max_queries, purpose=purpose, route=list(route), price_ready=price_ready,
                amount_ready=price_ready and not result['missing_amount'], units=dict(prices='CNY', volume='shares', amount='CNY'))
