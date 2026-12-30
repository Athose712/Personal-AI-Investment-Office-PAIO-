import json
from datetime import date, datetime, timezone

import pytest

from quantpilot.research.cn_data import lake_data

SYMBOL = '600519.SH'
DAYS = [date(2026, 12, day) for day in (21, 22)]


def test_no_implicit_lake(tmp_path):
    missing = tmp_path / 'missing'
    for root in [None, '', str(missing)]:
        with pytest.raises(ValueError, match='目录'):
            lake_data('bars', [SYMBOL], root, '2026-12-21', '2026-12-22')
    assert not missing.exists()


@pytest.fixture
def lake(tmp_path):
    pytest.importorskip('cnequity')
    import polars as pl

    def publish(dataset, rows):
        folder = tmp_path / ('derived' if dataset == 'adj_factors' else 'curated') / dataset
        folder.mkdir(parents=True)
        frame = pl.DataFrame([dict(dict(symbol=SYMBOL, source='fixture', data_version='v1',
                                        fetched_at=datetime(2026, 12, 23, tzinfo=timezone.utc)), **row)
                              for row in rows])
        frame.write_parquet(folder / 'part.parquet')

    return publish


def bar(day, **changes):
    return dict(dict(trade_date=day, open=10., high=11., low=9., close=10.,
                     volume=10000, amount=100000.), **changes)


def test_daily_coverage_and_amount(lake, tmp_path):
    lake('daily_bars', [bar(DAYS[0], amount=None), bar(DAYS[1], volume=1000000)])
    output = lake_data('bars', [SYMBOL, '000001.SZ'], str(tmp_path), '2026-12-20', '2026-12-23')
    assert output['status'] == 'partial' and output['missing_symbols'] == ['000001.SZ']
    assert output['missing_days'] == {SYMBOL: ['2026-12-23'],
                                      '000001.SZ': ['2026-12-21', '2026-12-22', '2026-12-23']}
    assert output['missing_amount'] == 1
    assert output['missing_fields'] == [dict(symbol=SYMBOL, trade_date='2026-12-21', fields=['amount'])]
    assert output['findings'][0]['check'] == 'daily_bars_implied_price'
    assert output['receipt']['provenance']['returned_row_sources'] == {'fixture': 2}
    json.dumps(output, allow_nan=False)


@pytest.mark.parametrize('adjust,prices', [('none', [10, 10]), ('qfq', [5, 10]), ('hfq', [10, 20])])
def test_daily_adjustment(lake, tmp_path, adjust, prices):
    lake('daily_bars', [bar(day) for day in DAYS])
    lake('adj_factors', [dict(trade_date=day, adjust_type='hfq', factor=value)
                         for day, value in zip(DAYS, (1., 2.))])
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    output = lake_data('bars', [SYMBOL], str(tmp_path), '2026-12-21', '2026-12-22', adjust)
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    assert output['status'] == 'complete' and output['receipt']['request']['strict_adj']
    assert [r['close'] for r in output['records']] == [10, 10]
    assert [r.get('adj_close', r['close']) for r in output['records']] == prices
    json.dumps(output, allow_nan=False)


def test_missing_factor_never_falls_back_to_raw_prices(lake, tmp_path):
    from cnequity.query.reader import ReaderError

    lake('daily_bars', [bar(day) for day in DAYS])
    lake('adj_factors', [dict(trade_date=DAYS[0], adjust_type='hfq', factor=1.)])
    with pytest.raises(ReaderError, match='adj_factors'):
        lake_data('bars', [SYMBOL], str(tmp_path), '2026-12-21', '2026-12-22', 'qfq')


def test_strict_financials(lake, tmp_path):
    def revenue(symbol, value, announced, observed):
        return dict(symbol=symbol, report_period='2025Q3', statement_type='income', item_code='revenue',
                    item_value=value, announce_date=date.fromisoformat(announced),
                    fetched_at=datetime.fromisoformat(observed + 'T02:00:00Z'))

    lake('financial_statement_items', [revenue(SYMBOL, 100., '2025-10-30', '2025-10-30'),
                                       revenue(SYMBOL, 120., '2026-01-15', '2026-01-15'),
                                       revenue('000001.SZ', 120., '2025-10-30', '2026-01-15')])
    early = lake_data('financials', [SYMBOL, '000001.SZ'], str(tmp_path), as_of='2025-12-31')
    assert early['status'] == 'partial' and early['missing_symbols'] == ['000001.SZ']
    assert early['receipt']['pit']['mode'] == 'strict'
    assert [r['item_value'] for r in early['records']] == [100.]
    json.dumps(early, allow_nan=False)
    late = lake_data('financials', [SYMBOL], str(tmp_path), as_of='2026-01-31')
    assert late['status'] == 'complete' and late['records'][0]['item_value'] == 120.
    empty = lake_data('financials', ['000001.SZ'], str(tmp_path), as_of='2025-12-31')
    assert empty['status'] == 'no_results' and not empty['records']


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('change', [
    {}, {'source': 'other'}, {'fetched_at': datetime(2026, 1, 15, tzinfo=timezone.utc)},
    {'revision_id': 'same-id'},
])
def test_financial_conflict_before_canonical_merge(lake, tmp_path, reverse, change):
    original = dict(report_period='2025Q3', statement_type='income', item_code='revenue',
                    announce_date=date(2025, 10, 30), item_value=100.,
                    revision_id='same-id', fetched_at=datetime(2025, 10, 31, tzinfo=timezone.utc))
    rows = [original, dict(dict(original, item_value=120., revision_id='changed'), **change),
            dict(original, item_code='net_profit', item_value=15.),
            dict(original, item_value=140., announce_date=date(2026, 2, 10),
                 fetched_at=datetime(2026, 2, 10, tzinfo=timezone.utc))]
    lake('financial_statement_items', rows[::-1] if reverse else rows)
    result = lake_data('financials', [SYMBOL], str(tmp_path), as_of='2026-01-31')
    assert result['status'] == 'review_required'
    assert [(r['item_code'], r['item_value']) for r in result['records']] == [('net_profit', 15.)]
    assert [r['item_value'] for r in result['version_conflicts']] == [100., 120.]
    assert all(r['pit_is_exact'] and r['revision_id'] for r in result['version_conflicts'])
    assert result['receipt']['pit']['mode'] == 'strict'
    json.dumps(result, allow_nan=False)
    corrected = lake_data('financials', [SYMBOL], str(tmp_path), as_of='2026-02-28')
    assert corrected['status'] == 'complete' and not corrected['version_conflicts']
    assert {r['item_value'] for r in corrected['records']} == {15., 140.}


def test_financial_conflict_excludes_late_and_inexact_rows(lake, tmp_path):
    first = dict(report_period='2025Q3', statement_type='income', item_code='revenue',
                 announce_date=date(2025, 10, 30), item_value=100.,
                 fetched_at=datetime(2025, 10, 31, tzinfo=timezone.utc))
    midnight = datetime(2025, 12, 31, 16, tzinfo=timezone.utc)
    rows = [first, first, dict(first, source='vendor_backfill', item_value=101.),
            dict(first, symbol='000001.SZ', item_value=200.)]
    for i, key in enumerate(('observed_at', 'fetched_at', 'available_at', 'source_published_at')):
        rows.append(dict(first, item_value=120. + i, **{key: midnight}))
    lake('financial_statement_items', rows)
    early = lake_data('financials', [SYMBOL], str(tmp_path), as_of='2025-12-31')
    assert early['status'] == 'complete' and not early['version_conflicts']
    assert [r['item_value'] for r in early['records']] == [100.]
    late = lake_data('financials', [SYMBOL], str(tmp_path), as_of='2026-01-01')
    assert late['status'] == 'review_required' and not late['records']
    assert late['missing_symbols'] == [SYMBOL]
    assert [r['item_value'] for r in late['version_conflicts']] == [100., 120., 121., 122., 123.]


def test_financial_review_refuses_changed_legacy_lake(lake, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from cnequity import query

    item = dict(report_period='2025Q3', statement_type='income', item_code='revenue',
                announce_date=date(2025, 10, 30), item_value=100.)
    lake('financial_statement_items', [item])
    monkeypatch.setattr(query, 'dataset_state', lambda *args, **kw: SimpleNamespace(
        revision_id=None, updated_at='2026-12-24T00:00:00Z'))
    with pytest.raises(ValueError, match='数据版本发生变化'):
        lake_data('financials', [SYMBOL], str(tmp_path), as_of='2026-12-25')


def test_quotes_retry_only_stale_rows_and_reject_wrong_volume(monkeypatch, tmp_path):
    monkeypatch.setenv('QUANTPILOT_SOURCE_STATE', str(tmp_path))
    realtime = pytest.importorskip('cnequity.realtime')
    from equitylake_core.realtime import RealtimeReceipt, Session
    from types import SimpleNamespace
    from quantpilot.research.cn_data import quotes
    import polars as pl

    symbols = [SYMBOL, '000001.SZ', '688111.SH']
    stamp = datetime(2026, 12, 21, 6, tzinfo=timezone.utc)
    calls = []

    def fake(self, pending, source):
        calls.append((pending, source))
        rows = [dict(symbol=s, last=99. if source == 'auto' else 88., low=80., high=100.,
                     session_date=DAYS[0], quote_time=stamp, source='sina' if source == 'auto' else 'tencent',
                     is_stale=source == 'auto' and s != SYMBOL, amount=90000.,
                     volume=100000 if s == '688111.SH' and source == 'tencent' else 1000) for s in pending]
        receipt = RealtimeReceipt('quote', Session(DAYS[0], 'continuous'), stamp, (), {}, {})
        return SimpleNamespace(frame=pl.DataFrame(rows), receipt=receipt)
    monkeypatch.setattr(realtime.Client, 'quote_with_receipt', fake)
    result = quotes(symbols)
    assert calls == [(symbols, 'auto'), (symbols[1:], 'tencent')]
    assert [r['last'] for r in result['records']] == [99., 88.]
    assert result['status'] == 'partial' and result['missing_symbols'] == ['688111.SH']


@pytest.mark.parametrize('hour, minute, source_hour, state', [
    (10, 0, 15, 'continuous'), (11, 45, 9, 'break'), (16, 0, 9, 'closed'),
])
def test_invalid_session_stamp(hour, minute, source_hour, state):
    pytest.importorskip('cnequity')
    from equitylake_core.realtime import RealtimeReceipt, Session
    from cnequity.domain.market_time import SHANGHAI_TZ
    from quantpilot.research.cn_data import _quote_issue

    asked = datetime(2026, 12, 21, hour, minute, tzinfo=SHANGHAI_TZ)
    receipt = RealtimeReceipt('quote', Session(DAYS[0], state), asked, (), {}, {})
    row = dict(is_stale=False, last=10, low=9, high=11, volume=100, amount=1000, source='sina',
               session_date=DAYS[0], quote_time=asked.replace(hour=source_hour, minute=0))
    assert _quote_issue(row, receipt)
    assert not _quote_issue(dict(row, quote_time=asked), receipt)


@pytest.mark.parametrize('bad', [dict(close=100.), dict(volume=-1), dict(amount=-1.)])
def test_lake_rejects_invalid_daily_values(lake, tmp_path, bad):
    lake('daily_bars', [bar(DAYS[0], **bad)])
    with pytest.raises(ValueError, match='numeric market-data invariants'):
        lake_data('bars', [SYMBOL], str(tmp_path), '2026-12-21', '2026-12-21')


def test_unversioned_parquet_is_not_a_frozen_snapshot(lake, tmp_path):
    from cnequity.query.receipt import ReadReceiptError

    lake('daily_bars', [bar(d) for d in DAYS])
    args = ('bars', [SYMBOL], str(tmp_path), '2026-12-21', '2026-12-22')
    assert not lake_data(*args)['receipt']['replayable']
    with pytest.raises(ValueError, match='依赖'):
        lake_data(*args, revision_map={})
    with pytest.raises(ReadReceiptError, match='revision'):
        lake_data(*args, require_replayable=True)


def test_abort_before_publish_keeps_old_revision(lake, tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    from cnequity.storage.lake_write import LakeWrite
    from equitylake_core import catalog
    from quantpilot.research.cn_data import _local_extensions
    from quantpilot.research.cn_lake import commit_import, prepare_import

    if not (Path(sys.prefix) / 'extensions/ducklake.duckdb_extension').is_file():
        pytest.skip('needs local DuckLake extensions')
    monkeypatch.setattr(catalog, 'ensure_extensions', _local_extensions)
    root = tmp_path / 'lake'
    first, last = (day.isoformat() for day in DAYS)

    def write(day):
        packet = dict(query=dict(kind='bars', symbols=[SYMBOL], start=first, end=last, adjust='none'),
                      status='partial', units=dict(prices='CNY', volume='shares', amount='CNY'), route=['ths'],
                      retrieved_at='2026-12-23T10:00:00+08:00', records=[bar(day, symbol=SYMBOL, source='ths')])
        return commit_import(prepare_import(packet, tmp_path, root))

    def abort(*args, **kwargs):
        raise RuntimeError('interrupted')

    args = ('bars', [SYMBOL], str(root), first, last)
    assert write(first)['written']
    before = lake_data(*args)
    with monkeypatch.context() as patch:
        patch.setattr(LakeWrite, 'publish', abort)
        with pytest.raises(RuntimeError, match='interrupted'):
            write(last)
    assert lake_data(*args) == before
    assert write(last)['written']
    assert lake_data(*args)['amount_ready']
