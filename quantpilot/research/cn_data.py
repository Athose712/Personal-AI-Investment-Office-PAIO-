"""隔离 CNEquity 查询与显式本地入库。"""
import json
import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .cn_daily import check_bars
from .source_policy import QUOTES, CoolingDown, record_response, source_attempt


def _financial_versions(read, config, symbols, as_of):
    """按原回执锁定版本，保留来源合并前同日披露的冲突值。"""
    import polars as pl
    from cnequity.domain.financial_statements import FACT_KEYS
    from cnequity.domain.pit import classify_pit_rows, normalize_pit_storage_columns
    from cnequity.domain.schemas import validate_dataframe
    from cnequity.query import dataset_state, read_scope, scan

    dataset = 'financial_statement_items'
    identity = read.receipt['dependencies'][dataset]
    revision = identity['revision_id']
    cutoff = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of
    # Even all_vintages keeps only the winning source. Inspect published rows, never loose files.
    with read_scope(config=config):
        raw = scan(dataset, config=config, symbols=symbols, revision=revision, end=cutoff)
        raw = raw.collect(engine='streaming')
        if revision is None:
            state = dataset_state(dataset, config=config)
            if state.revision_id or state.updated_at != identity['updated_at']:
                raise ValueError('核对财报冲突时数据版本发生变化')
    frame = validate_dataframe(normalize_pit_storage_columns(raw, dataset), dataset)
    visible = classify_pit_rows(frame, dataset, as_of=cutoff, pit_mode='strict')
    if not set(visible['symbol'].unique()).issubset(symbols):
        raise ValueError('财报版本包含未请求的股票')

    # Adapted from equitylake-core 0.4.1 read.latest. Keep every tie until values agree.
    announcement = pl.col('announce_date')
    current = visible.filter(announcement == announcement.max().over(FACT_KEYS))
    if not current['item_value'].is_finite().fill_null(False).all():
        raise ValueError('财报项目缺少有效金额或数值')
    conflict = pl.col('item_value').n_unique().over(FACT_KEYS) > 1
    disputed = current.filter(conflict).sort(
        *FACT_KEYS, 'item_value', 'source', 'revision_id', 'observed_at', 'fetched_at'
    ).unique(subset=[*FACT_KEYS, 'item_value', 'source', 'revision_id'], maintain_order=True, keep='first')
    accepted = read.frame.join(disputed, on=FACT_KEYS, how='anti', maintain_order='left')
    # No silent fallback to an earlier value when the two reads disagree.
    columns = [*FACT_KEYS, 'announce_date', 'item_value']
    expected = current.filter(~conflict).select(columns).unique()
    if expected.height != accepted.height or not expected.join(accepted, on=columns, how='anti').is_empty():
        raise ValueError('严格财报查询与可见版本不一致')
    return accepted, json.loads(disputed.write_json())


def lake_data(kind, symbols, root, start=None, end=None, adjust='none', as_of=None,
              revision_map=None, require_replayable=False):
    """完整性按请求的公司和交易日判断，财报仅判断是否有严格时点可见的记录。"""
    if not root or not Path(root).expanduser().is_dir():
        raise ValueError('请指定已有的 CNEquity 本地数据目录')
    if kind == 'bars' and start and end and start <= end and adjust in ('none', 'qfq', 'hfq'):
        dataset = 'daily_bars'
        options = dict(start=start, end=end, adjust=None if adjust == 'none' else adjust, strict_adj=True)
    elif kind == 'financials' and as_of and symbols and adjust == 'none':
        dataset = 'financial_statement_items'
        options = dict(as_of=as_of, pit_mode='strict')
    else:
        raise ValueError('日线需起止日期和有效复权方式，财报需截止日期')

    from cnequity.config import Config
    from cnequity.query import load_with_receipt

    config = Config(data_root=Path(root).expanduser().resolve())
    if revision_map is not None:
        from cnequity.query.receipt import _dependencies
        if (set(revision_map) != _dependencies(dataset, options, config)
                or any(not isinstance(v, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,128}', v) for v in revision_map.values())):
            raise ValueError('冻结版本未完整覆盖查询依赖')
        options['revision_map'] = revision_map
    read = load_with_receipt(dataset, config=config, symbols=symbols,
                             require_replayable=require_replayable or revision_map is not None, **options)
    frame = read.frame
    if kind == 'financials':
        frame, conflicts = _financial_versions(read, config, symbols, as_of)
    records = json.loads(frame.write_json())
    present = {row['symbol'] for row in records}
    if not present.issubset(symbols):
        raise ValueError('数据湖返回了未请求的股票')
    missing = [s for s in symbols if s not in present]
    result = dict(records=records, receipt=read.receipt, missing_symbols=missing)
    if kind == 'financials':
        if any(row.get('pit_is_exact') is not True for row in records):
            raise ValueError('严格时点查询返回了无法验证的财报')
        result['version_conflicts'] = conflicts
        from .cn_lake import financial_checks
        financial_checks(result, config.data_root)
        if conflicts or any(c['status'] == 'conflict' for c in result['balance_checks']):
            return dict(result, status='review_required')
        if any(c['status'] == 'incomplete' for c in result['balance_checks']):
            return dict(result, status='partial')
        return dict(result, status='no_results' if not records else 'partial' if missing else 'complete')

    from cnequity.quality.unit_checks import _implied_price_findings_from_frame
    from cnequity.query.calendar import list_trading_dates
    from .cn_lake import check_bar_inputs

    check_bar_inputs(records, config.data_root)
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    sessions = {day.isoformat() for day in list_trading_dates(config, first, last)}
    result.update(check_bars(records, symbols, sessions, adjust))
    result['findings'] = _implied_price_findings_from_frame(config, read.frame, first, last)
    if result['findings'] and records:
        result['status'] = 'partial'
    missing_prices = any(set(g['fields']) - {'amount'} for g in result['missing_fields'])
    result['price_ready'] = bool(records) and not any((missing, result['missing_days'], result['invalid_bars'],
                                                      result['findings'], missing_prices))
    result['amount_ready'] = result['price_ready'] and not result['missing_amount']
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
    for source in QUOTES:
        pending = [s for s in symbols if s not in rows]
        if not pending:
            break
        try:
            with source_attempt(source) as health, Client(config=False, sources=(source,)) as client:
                # CNEquity 0.32.0 reduces HTTP errors to strings in its receipts.
                http = getattr(client._sources, f'_{source}_http')
                http.event_hooks['response'].append(
                    lambda reply: record_response(health, reply.status_code, reply.headers))
                try:
                    result = client.quote_with_receipt(pending, source='auto' if source == 'sina' else source)
                except RealtimeUnavailable as exc:
                    health['failed'] = 'status' not in health
                    receipts.append(dict(attempts=[asdict(a) for a in exc.attempts], health=health))
                    continue
        except CoolingDown as exc:
            receipts.append(dict(source=source, skipped='cooldown', until=exc.until))
            continue
        receipts.append(dict(asdict(result.receipt), health=health))
        seen = set()
        for row in result.frame.to_dicts():
            symbol = row['symbol']
            if symbol not in pending or symbol in seen or row['source'] != source:
                raise ValueError('实时行情证券代码或来源异常')
            seen.add(symbol)
            reason = _quote_issue(row, result.receipt)
            if reason:
                rejected.append(dict(symbol=symbol, source=source, reason=reason))
            else:
                rows[symbol] = row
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
        result = public_bars(request['symbols'], request['start'], request['end'],
                             purpose=request.get('purpose', 'default'), sources=request.get('sources'),
                             max_queries=request.get('max_queries'))
    else:
        from equitylake_core import catalog
        catalog.ensure_extensions = _local_extensions
        if request['kind'] == 'ingest':
            from .cn_lake import commit_import
            print(json.dumps(commit_import(request), ensure_ascii=False, allow_nan=False))
            sys.exit(0)
        result = lake_data(**request)
    result['provider'] = 'CNEquity ' + cnequity.__version__
    result['query'] = {k: v for k, v in request.items()
                       if k not in ('root', 'revision_map', 'require_replayable') and v is not None}
    print(json.dumps(result, default=lambda value: value.isoformat(), ensure_ascii=False, allow_nan=False))
