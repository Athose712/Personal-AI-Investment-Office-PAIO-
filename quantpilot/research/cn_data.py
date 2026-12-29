"""CNEquity 独立环境中的只读查询。"""
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .cn_daily import check_bars


def lake_data(kind, symbols, root, start=None, end=None, adjust='none', as_of=None):
    """完整性按请求的公司和交易日判断，财报仅判断是否有严格时点可见的记录。"""
    if not root or not Path(root).expanduser().is_dir():
        raise ValueError('请指定已有的 CNEquity 本地数据目录')
    if kind == 'bars' and start and end and start <= end and adjust in ('none', 'qfq', 'hfq'):
        dataset = 'daily_bars'
        options = dict(start=start, end=end, adjust=None if adjust == 'none' else adjust, strict_adj=True)
    elif kind == 'financials' and as_of and adjust == 'none':
        dataset = 'financial_statement_items'
        options = dict(as_of=as_of, pit_mode='strict')
    else:
        raise ValueError('日线需起止日期和有效复权方式，财报需截止日期')

    from cnequity.config import Config
    from cnequity.query import load_with_receipt

    config = Config(data_root=Path(root).expanduser().resolve())
    read = load_with_receipt(dataset, config=config, symbols=symbols, **options)
    records = json.loads(read.frame.write_json())
    present = {row['symbol'] for row in records}
    if not present.issubset(symbols):
        raise ValueError('数据湖返回了未请求的股票')
    missing = [s for s in symbols if s not in present]
    result = dict(records=records, receipt=read.receipt, missing_symbols=missing)
    if kind == 'financials':
        if any(row.get('pit_is_exact') is not True for row in records):
            raise ValueError('严格时点查询返回了无法验证的财报')
        return dict(result, status='no_results' if not records else 'partial' if missing else 'complete')

    from cnequity.quality.unit_checks import _implied_price_findings_from_frame
    from cnequity.query.calendar import list_trading_dates

    first, last = date.fromisoformat(start), date.fromisoformat(end)
    sessions = {day.isoformat() for day in list_trading_dates(config, first, last)}
    result.update(check_bars(records, symbols, sessions, adjust))
    result['findings'] = _implied_price_findings_from_frame(config, read.frame, first, last)
    if result['findings'] and records:
        result['status'] = 'partial'
    return result


def _quote_issue(row, receipt):
    from cnequity.domain.market_time import SHANGHAI_TZ, A_SHARE_CLOSE_AT
    from equitylake_core.realtime import Limits

    session = receipt.session
    if row['is_stale'] is not False or row['session_date'] != session.date or not row['quote_time']:
        return '报价过期或无来源时间'
    stamp = row['quote_time'].astimezone(SHANGHAI_TZ)
    asked = receipt.asked_at.astimezone(SHANGHAI_TZ)
    if stamp.date() != session.date or stamp > max(asked, row.get('fetched_at') or asked):
        return '报价日期不符'
    # CNEquity checks age only in continuous trading. During breaks use the last auction or close.
    if session.state == 'break':
        anchor = time(11, 30) if asked.time() >= time(11, 30) else time(9, 25)
    elif not session.live:
        anchor = A_SHARE_CLOSE_AT
    else:
        anchor = asked.time()
    if stamp < datetime.combine(session.date, anchor, SHANGHAI_TZ) - timedelta(seconds=Limits().stale_after):
        return '未更新到最近交易时段'
    if not all(row.get(k) and row[k] > 0 for k in ('last', 'low', 'high', 'volume', 'amount')):
        return '价格或量额缺失，可能停牌'
    low, high, volume = row['low'], row['high'], row['volume']
    if not low <= row['last'] <= high:
        return '最新价越界'
    # Tencent rounds volume to lots. Reject inconsistent quantities instead of guessing the unit.
    slack = 100 if row['source'] == 'tencent' else 0
    if not low * (volume - slack) - 1 <= row['amount'] <= high * (volume + slack) + 1:
        return '量额与价格区间不符'


def quotes(symbols):
    from dataclasses import asdict
    from cnequity.realtime import Client
    from equitylake_core.realtime import RealtimeUnavailable

    rows, rejected, receipts = {}, [], []
    with Client(config=False, sources=('sina', 'tencent')) as client:
        pending = symbols
        # The upstream router retries missing symbols, but accepts stale or incomplete rows.
        for source in ('auto', 'tencent'):
            try:
                result = client.quote_with_receipt(pending, source=source)
            except RealtimeUnavailable as exc:
                receipts.append(dict(attempts=[asdict(a) for a in exc.attempts]))
                break
            receipts.append(asdict(result.receipt))
            retry = []
            for row in result.frame.to_dicts():
                symbol = row['symbol']
                if symbol not in pending or symbol in rows:
                    raise ValueError('实时行情证券代码异常')
                reason = _quote_issue(row, result.receipt)
                if reason:
                    rejected.append(dict(symbol=symbol, source=row['source'], reason=reason))
                    if row['source'] == 'sina':
                        retry.append(symbol)
                else:
                    rows[symbol] = row
            if not retry:
                break
            pending = retry
    missing = [s for s in symbols if s not in rows]
    return dict(status='no_results' if not rows else 'partial' if missing else 'complete',
                records=[rows[s] for s in symbols if s in rows], missing_symbols=missing,
                rejected=rejected, receipts=receipts)


def _local_extensions(connection, **_):
    # The catalog's default installer would contact DuckDB on a missing local extension.
    from equitylake_core.extensions import CATALOG_EXTENSIONS
    connection.execute('SET autoinstall_known_extensions = false')
    for name in CATALOG_EXTENSIONS:
        path = Path(sys.prefix) / 'extensions' / (name + '.duckdb_extension')
        connection.execute("LOAD '" + str(path).replace("'", "''") + "'")


if __name__ == '__main__':
    import cnequity

    if cnequity.__version__ != '0.32.0':
        sys.exit('请使用已核验的 CNEquity 0.32.0')
    request = json.load(sys.stdin)
    if request['kind'] == 'quotes':
        result = quotes(request['symbols'])
    elif request['kind'] == 'bars' and not request['root']:
        from .cn_daily import public_bars
        result = public_bars(request['symbols'], request['start'], request['end'])
    else:
        from equitylake_core import catalog
        catalog.ensure_extensions = _local_extensions
        result = lake_data(**request)
    result['provider'] = 'CNEquity ' + cnequity.__version__
    result['query'] = {k: v for k, v in request.items() if k != 'root' and v is not None}
    print(json.dumps(result, default=lambda value: value.isoformat(), ensure_ascii=False, allow_nan=False))
