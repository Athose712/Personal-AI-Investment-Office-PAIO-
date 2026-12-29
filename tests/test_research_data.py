import json
import runpy
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from quantpilot.research import research_data as data

CUTOFF = '2026-12-15T07:00:00Z'
SYMBOL = '600519'


def serve(monkeypatch, rows, pages=2):
    calls = []
    raw = json.dumps(dict(success=True, result=dict(data=rows, pages=pages))).encode()

    def fetch(url, *, host):
        assert host == urlsplit(url).hostname == 'datacenter-web.eastmoney.com'
        calls.append(parse_qs(urlsplit(url).query))
        return raw

    monkeypatch.setattr(data, 'request_bytes', fetch)
    return calls, data.sha(raw)


@pytest.mark.parametrize('statement,metric', [('balance', 'INVENTORY'), ('cashflow', 'NETCASH_OPERATE'),
                                               ('income', 'PARENT_NETPROFIT')])
def test_statements(monkeypatch, statement, metric):
    row = dict.fromkeys(data.STATEMENTS[statement])
    row.update(SECURITY_CODE=SYMBOL, NOTICE_DATE='2026-12-14 00:00:00', REPORT_DATE='2026-09-30')
    row[metric] = '-123456789.012345678'
    calls, digest = serve(monkeypatch, [row])
    r = data.get_financial_history(SYMBOL, statement, CUTOFF, 2)
    assert r['measurement'] == ('stock' if statement == 'balance' else 'year_to_date')
    assert r['through'] == '2026-12-14' and r['page'] == r['pages'] == 2
    assert r['status'] == 'context_only' and r['source_sha256'] == digest
    assert r['records'][0]['values'][metric] == row[metric]
    assert None in r['records'][0]['values'].values()
    assert len(calls) == 1 and calls[0]['pageNumber'] == ['2']
    assert calls[0]['filter'] == ['(SECURITY_CODE="600519")(NOTICE_DATE<=\'2026-12-14\')']


@pytest.mark.parametrize('symbols,cutoff,budget', [
    ([], CUTOFF, 3), (SYMBOL, CUTOFF, 3), ([SYMBOL, 'bad'], CUTOFF, 6),
    ([SYMBOL], '2026-12-15', 3), ([SYMBOL, '000001'], CUTOFF, 5),
    ([SYMBOL], CUTOFF, 101), ([SYMBOL], CUTOFF, 3.0), ([SYMBOL], CUTOFF, '3'),
])
def test_batch_validates_before_fetch(monkeypatch, symbols, cutoff, budget):
    calls, _ = serve(monkeypatch, [])
    with pytest.raises(ValueError):
        data.get_financial_batch(symbols, cutoff, budget)
    assert not calls


def financial_page(symbol, statement, page, pages):
    rows = []
    for i in range(20 if page < pages else 1):
        year = 2025 - (page - 1) * 20 - i
        row = dict.fromkeys(data.STATEMENTS[statement], 1)
        row.update(SECURITY_CODE=symbol, REPORT_DATE=f'{year}-12-31', NOTICE_DATE=f'{year+1}-04-30')
        rows.append(row)
    return json.dumps(dict(success=True, result=dict(data=rows, pages=pages))).encode()


@pytest.mark.parametrize('budget', [6, 7, 10, 100])
def test_batch_rounds_and_cutoff(monkeypatch, budget):
    symbols = [SYMBOL, '000001']
    pages = {'income': 3, 'balance': 2, 'cashflow': 1}
    expected = [dict(symbol=symbol, statement=statement, page=page)
                for page in range(1, 4) for symbol in symbols
                for statement, count in pages.items() if page <= count]
    urls = []

    def fetch(url, *, host):
        query = parse_qs(urlsplit(url).query)
        symbol = query['filter'][0].split('"')[1]
        statement = query['reportName'][0].removeprefix('RPT_DMSK_FN_').lower()
        page = int(query['pageNumber'][0])
        urls.append(url)
        return financial_page(symbol, statement, page, pages[statement])

    monkeypatch.setattr(data, 'request_bytes', fetch)
    batch = data.get_financial_batch(symbols + [SYMBOL], CUTOFF, budget)
    assert batch['data_cutoff'] == CUTOFF
    assert batch['status'] == ('complete' if budget >= len(expected) else 'partial')
    assert batch['queries_used'] == len(urls) == len(batch['results']) == min(budget, len(expected))
    assert batch['calls'] == expected[:budget]
    # Only the next known page for each unfinished statement belongs in the queue.
    assert batch['pending'] == [q for q in expected[budget:] if dict(q, page=q['page']-1) in batch['calls']]
    for result, call, url in zip(batch['results'], batch['calls'], urls):
        assert all(result[key] == value for key, value in call.items())
        assert result['data_cutoff'] == CUTOFF and result['through'] == '2026-12-14'
        assert result['time_eligibility'] == 'unverified' and result['status'] == 'context_only'
        assert result['source_url'] == url and result['source_sha256'] and result['retrieved_at']
        assert result['records'] and result['unit'] == 'CNY'


@pytest.mark.parametrize('error', ['unavailable', 'after_cutoff', 'repeated_page'])
def test_batch_stops_at_first_failure(monkeypatch, error):
    calls = []

    def fetch(url, *, host):
        query = parse_qs(urlsplit(url).query)
        statement = query['reportName'][0].split('_')[-1].lower()
        calls.append(dict(symbol=SYMBOL, statement=statement, page=int(query['pageNumber'][0])))
        if len(calls) == 2:
            if error == 'unavailable':
                raise data.DataUnavailable('RATE_LIMITED', 'HTTP 429', retryable=True)
            if error == 'after_cutoff':
                return financial_page(SYMBOL, statement, 1, 2).replace(b'2026-04-30', b'2026-12-15')
        return financial_page(SYMBOL, statement, 1, 2)

    monkeypatch.setattr(data, 'request_bytes', fetch)
    batch = data.get_financial_batch([SYMBOL], CUTOFF, 10)
    expected = [dict(symbol=SYMBOL, statement=s, page=p)
                for p in (1, 2) for s in ('income', 'balance', 'cashflow')]
    count = 4 if error == 'repeated_page' else 2
    assert batch['status'] == 'interrupted' and batch['queries_used'] == count
    assert calls == expected[:count] and len(batch['results']) == count - 1
    assert batch['calls'][-1]['error']
    assert batch['calls'] == [*calls[:-1], dict(calls[-1], error=batch['calls'][-1]['error'])]
    assert batch['pending'] == (expected[4:] if count == 4 else expected[2:4])


@pytest.mark.parametrize('problem', ['short', 'conflict', 'total_changed', 'truncated'])
def test_batch_inconsistent_response(monkeypatch, problem):
    def fetch(url, *, host):
        query = parse_qs(urlsplit(url).query)
        statement = query['reportName'][0].split('_')[-1].lower()
        page = int(query['pageNumber'][0])
        if problem == 'truncated':
            return b'{"code":9201}'
        response = json.loads(financial_page(SYMBOL, statement, page, 2))
        rows = response['result']['data']
        if problem == 'short':
            rows.pop()
        if problem == 'conflict':
            rows[1] = dict(rows[0], TOTAL_OPERATE_INCOME=2)
        if problem == 'total_changed' and page == 2:
            return financial_page(SYMBOL, statement, page, 3)
        return json.dumps(response).encode()

    monkeypatch.setattr(data, 'request_bytes', fetch)
    batch = data.get_financial_batch([SYMBOL], CUTOFF, 6)
    assert batch['status'] == 'interrupted'
    assert batch['queries_used'] == (4 if problem == 'total_changed' else 1)
    assert len(batch['results']) == batch['queries_used'] - 1


def test_batch_cli_no_results(monkeypatch, capsys):
    from quantpilot.research import investment_providers

    monkeypatch.setattr(investment_providers, 'request_bytes', lambda *a, **kw: b'{"code":9201,"result":null}')
    monkeypatch.setattr(sys, 'argv', ['research_data', 'financials-batch', SYMBOL, '000001',
                                      '--cutoff', CUTOFF, '--max-queries', '6'])
    monkeypatch.delitem(sys.modules, data.__name__)
    runpy.run_module(data.__name__, run_name='__main__')
    batch = json.loads(capsys.readouterr().out)
    assert batch['status'] == 'complete' and batch['pending'] == []
    assert batch['queries_used'] == len(batch['results']) == 6
    assert all(r['status'] == 'no_results' and not r['records'] for r in batch['results'])


def test_survey_cutoff_is_notice_not_meeting(monkeypatch):
    row = dict(SECURITY_CODE=SYMBOL, RECEIVE_START_DATE='2026-12-01', NOTICE_DATE='2026-12-15')
    serve(monkeypatch, [row])
    with pytest.raises(ValueError, match='截止'):
        data.search_investor_relations(SYMBOL, CUTOFF)
    result = data.search_investor_relations(SYMBOL, '2026-12-15T23:59:59.999999+08:00')
    assert result['records'][0]['published_at'] == '2026-12-15'
    assert result['records'][0]['start'] == '2026-12-01'


@pytest.mark.parametrize('page,pages,has_row', [(1, 2, False), (2, 2, False),
                                                (2, 1, True), (1, 0, True)])
def test_survey_rejects_contradictory_pages(monkeypatch, page, pages, has_row):
    row = dict(SECURITY_CODE=SYMBOL, RECEIVE_START_DATE='2026-12-01', NOTICE_DATE='2026-12-14')
    serve(monkeypatch, [row] if has_row else [], pages)
    with pytest.raises(ValueError, match='分页'):
        data.search_investor_relations(SYMBOL, CUTOFF, page)


def test_industry_observation_is_not_release(monkeypatch):
    row = dict(INDICATOR_ID='EMI00352262', INDICATOR_NAME='物流景气指数',
               REPORT_DATE='2026-11-01', INDICATOR_VALUE=50.9)
    calls, _ = serve(monkeypatch, [row])
    result = data.get_industry_time_series('logistics', CUTOFF)
    assert result['records'] == [dict(observed_on='2026-11-01', name='物流景气指数', value='50.9')]
    assert 'REPORT_DATE' in calls[0]['filter'][0]
    assert result['time_eligibility'] == 'unverified'
    with pytest.raises(ValueError, match='主体'):
        data.get_industry_time_series('energy', CUTOFF)


def test_latest_eps_excludes_actuals(monkeypatch):
    row = dict(SECURITY_CODE=SYMBOL, YEAR1=2025, YEAR_MARK1='A', EPS1=99,
               YEAR2=2026, YEAR_MARK2='E', EPS2=-2.5, YEAR3=2027, YEAR_MARK3='E', EPS3=0,
               YEAR4=2028, YEAR_MARK4='E', EPS4=None)
    serve(monkeypatch, [row], 1)
    result = data.get_consensus_estimates(SYMBOL)
    assert result['data_cutoff'] is None and result['status'] == 'context_only'
    assert result['records'] == [dict(year=2026, eps='-2.5'), dict(year=2027, eps='0'),
                                 dict(year=2028, eps=None)]
    for bad in [dict(EPS2='NaN'), dict(YEAR_MARK2=None), dict(YEAR2=2025), dict(SECURITY_CODE='000001')]:
        serve(monkeypatch, [row | bad], 1)
        with pytest.raises(ValueError):
            data.get_consensus_estimates(SYMBOL)


def test_invalid_requests_never_connect(monkeypatch):
    calls, _ = serve(monkeypatch, [])
    for fn, args in [(data.get_financial_history, (SYMBOL, 'income', None)),
                     (data.search_investor_relations, (SYMBOL, '2026-12-15')),
                     (data.get_industry_time_series, ('other', CUTOFF)),
                     (data.get_consensus_estimates, ('600519")',)),
                     (data.search_investor_relations, (SYMBOL, CUTOFF, 0)),
                     (data.search_documents, (['https://example.org/report'], ['客户']))]:
        with pytest.raises(ValueError):
            fn(*args)
    assert not calls


def test_no_results_distinct_from_failure(monkeypatch):
    monkeypatch.setattr(data, 'request_bytes', lambda *a, **kw: b'{"code":9201,"result":null}')
    assert data.get_consensus_estimates(SYMBOL)['status'] == 'no_results'
    monkeypatch.setattr(data, 'request_bytes', lambda *a, **kw: b'{"success":false}')
    with pytest.raises(data.DataUnavailable):
        data.get_consensus_estimates(SYMBOL)


def test_cross_file_search_deduplicates_and_preserves_gaps(tmp_path):
    paths = [tmp_path / name for name in ['one', 'two', 'three', 'missing']]
    for p, text in zip(paths, ['客户A', '客户A', '无披露']):
        p.write_text(text, encoding='utf-8')
    result = data.search_documents(paths, ['客户'])
    first, second = result['documents']
    assert first['duplicates'] == [str(paths[1])] and first['matches'][0]['excerpt'] == '客户A'
    assert second['matches'] == [] and result['unreadable'][0]['source'] == str(paths[3])


@pytest.mark.parametrize('kind, kwargs', [
    ('quotes', dict(symbols=['../600519'])),
    ('quotes', dict(symbols=['600519'], as_of='2025-01-01')),
    ('bars', dict(symbols=['600519'], public='false', start='2025-02-01', end='2025-02-02')),
    ('quotes', dict(symbols=['600519'], lake='.')),
    ('bars', dict(symbols=['600519'], start='2025-02-01', end='2025-01-01', public=True)),
    ('bars', dict(symbols=['600519'], start='2025-01-01', end='2025-01-02', public=True, adjust='qfq')),
    ('financials', dict(symbols=['600519'], as_of='2025-12-31')),
    ('financials', dict(symbols=['600519'], lake='.', as_of='2025-12-31T10:00:00+08:00')),
])
def test_cn_data_rejects_ambiguous_inputs(kind, kwargs):
    with pytest.raises(ValueError):
        data.cn_data(kind, **kwargs)


def test_cn_data_isolates_environment_and_normalizes_codes(monkeypatch, tmp_path):
    monkeypatch.setenv('QUANTPILOT_CNE_PYTHON', sys.executable)
    monkeypatch.setenv('TUSHARE_TOKEN', 'excluded')
    monkeypatch.setenv('HTTPS_PROXY', 'excluded')

    def run(command, **opts):
        assert 'TUSHARE_TOKEN' not in opts['env'] and 'HTTPS_PROXY' not in opts['env']
        assert json.loads(opts['input'])['symbols'] == ['600519.SH', '000001.SZ']
        return data.subprocess.CompletedProcess(command, 0, '{"status":"no_results"}')
    monkeypatch.setattr(data.subprocess, 'run', run)
    result = data.cn_data('financials', ['600519', '000001', '600519'], lake=tmp_path, as_of='2025-12-31')
    assert result['status'] == 'no_results'


def test_only_public_bars_accept_routing_options():
    for kwargs in (dict(sources=['ths','ths']), dict(sources=['unknown']), dict(max_queries=True),
                   dict(max_queries=-1), dict(purpose='future')):
        with pytest.raises(ValueError):
            data.cn_data('bars',['000001'],public=True,start='2025-02-10',end='2025-02-10',**kwargs)
    with pytest.raises(ValueError):
        data.cn_data('quotes',['000001'],sources=['sina'])


def test_public_worker_receives_only_requested_route(monkeypatch, tmp_path):
    monkeypatch.setenv('QUANTPILOT_CNE_PYTHON',sys.executable)
    monkeypatch.setenv('QUANTPILOT_SOURCE_STATE',str(tmp_path))
    monkeypatch.setenv('TUSHARE_TOKEN','not-for-this-worker')
    def run(command, **opts):
        assert opts['env']['QUANTPILOT_SOURCE_STATE']==str(tmp_path)
        assert 'TUSHARE_TOKEN' not in opts['env']
        query=json.loads(opts['input'])
        assert query['purpose']=='amount' and query['sources']==['ths','baostock'] and query['max_queries']==0
        return data.subprocess.CompletedProcess(command,0,'{"queries":0}')
    monkeypatch.setattr(data.subprocess, 'run', run)
    assert data.cn_data('bars',['000001'],public=True,start='2025-02-10',end='2025-02-10',
                        sources=['ths','baostock'],purpose='amount',max_queries=0)['queries']==0


def test_disclosed_period_gaps_across_statements_and_quarters(monkeypatch):
    def fetch(url, *, host):
        kind = parse_qs(urlsplit(url).query)['reportName'][0].split('_')[-1].lower()
        periods = ['2025-09-30','2026-03-31','2026-09-30']
        if kind != 'balance':
            periods.append('2026-06-30')
        rows = [dict(dict.fromkeys(data.STATEMENTS[kind], 1), SECURITY_CODE=SYMBOL,
                     REPORT_DATE=day, NOTICE_DATE='2026-10-30') for day in periods]
        return json.dumps(dict(success=True, result=dict(data=rows, pages=1))).encode()

    monkeypatch.setattr(data, 'request_bytes', fetch)
    batch = data.get_financial_batch([SYMBOL], CUTOFF, 3)
    assert batch['status'] == 'partial' and batch['coverage']['pagination'] == 'complete'
    assert batch['queries_used'] == 3 and batch['pending'] == []
    gaps = batch['coverage']['gaps']
    assert [(g['statement'], g['period_end'], g['basis']) for g in gaps] == [
        ('income','2025-12-31','quarter_gap'), ('balance','2025-12-31','quarter_gap'),
        ('balance','2026-06-30','other_statement'), ('cashflow','2025-12-31','quarter_gap')]
    assert all(g['version_status']=='not_checked' and not g['verified_items'] for g in gaps)
    one = data.get_financial_history(SYMBOL, 'balance', CUTOFF)
    assert one['status'] == 'partial' and len(one['coverage']['gaps']) == 2


def test_history_no_false_gap_when_more_pages_or_failed(monkeypatch):
    monkeypatch.setattr(data, 'request_bytes', lambda url, host: financial_page(
        SYMBOL, parse_qs(urlsplit(url).query)['reportName'][0].split('_')[-1].lower(), 1, 2))
    target = '2026-03-31'
    page = data.get_financial_history(SYMBOL, 'balance', CUTOFF, period_end=target)
    batch = data.get_financial_batch([SYMBOL], CUTOFF, 3, period_end=target)
    for result in (page,batch):
        assert result['coverage']['pagination'] == 'partial' and not result['coverage']['gaps']
    for bad in ['2025-05-01','2026-12-31']:
        with pytest.raises(ValueError, match='季度末'):
            data.get_financial_batch([SYMBOL], CUTOFF, 3, period_end=bad)


def test_missing_version_no_latest_substitution(monkeypatch, tmp_path):
    serve(monkeypatch, [], pages=0)
    calls = []

    def lookup(kind, codes, **options):
        calls.append((kind,codes,options))
        return dict(financial_records=[],evidence=[])

    monkeypatch.setattr(data,'cn_data',lookup)
    page = data.get_financial_history(SYMBOL,'balance',CUTOFF, period_end='2025-12-31',lake=tmp_path)
    assert calls == [('financials',[SYMBOL],dict(lake=tmp_path,as_of='2026-12-14',require_replayable=True))]
    assert page['status']=='partial' and not page['records']
    gap, = page['coverage']['gaps']
    assert gap['version_status']=='no_verified_version'
    assert gap['missing_fields']==list(data.STATEMENTS['balance'])
