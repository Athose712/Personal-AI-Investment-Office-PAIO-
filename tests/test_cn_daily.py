"""Offline tests for the optional CNEquity worker."""
import json
from datetime import datetime

import pytest

pytest.importorskip('cnequity')
import httpx
from cnequity.domain import market_time
from quantpilot.research.cn_daily import public_bars


SH, SZ = '688111.SH', '000001.SZ'
FIRST, LAST = '2025-02-10', '2025-02-11'
SSE, THS, SINA = 'yunhq.sse.com.cn', 'd.10jqka.com.cn', 'money.finance.sina.com.cn'


@pytest.fixture
def replies(monkeypatch):
    requests, answers = [], {}

    def send(self, request):
        requests.append(request.url)
        return answers[request.url.host]

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', send)
    return requests, answers


def test_only_missing_symbol_days_are_filled(replies):
    calls, answers = replies
    answers[SSE] = httpx.Response(200, json=dict(code='688111', total=1, begin=0, end=1,
        kline=[[20250210, 10, 11, 9, 10, 101, 1010]]))
    answers[THS] = httpx.Response(200, text='cb({"data":"20250210,10,11,9,10,200,2000;20250211,10,11,9,10,300,3000"})')
    result = public_bars([SH, SZ], FIRST, LAST)
    assert [x.host for x in calls] == [SSE, THS, THS]
    assert [item['url'] for item in result['receipts']] == list(map(str, calls))
    assert all(len(item['sha256']) == 64 for item in result['receipts'])
    assert calls[0].port == 32042 and calls[0].params['period'] == 'day'
    assert result['status'] == 'complete' and result['missing_amount'] == 0
    assert [(r['source'], r['volume']) for r in result['records']] == [
        ('sse', 101), ('ths', 300), ('ths', 200), ('ths', 300)]
    json.dumps(result, allow_nan=False)


def test_untrusted_data_falls_back_without_inventing_amount(replies):
    calls, answers = replies
    answers[SSE] = httpx.Response(302, headers={'Location': 'https://example.com/'})
    answers[THS] = httpx.Response(200, text='cb({"data":"20250210,10,8,9,10,200,2000"})')
    answers[SINA] = httpx.Response(200, json=[dict(day=FIRST, open=10, high=11, low=9, close=10, volume=321)])
    result = public_bars([SH], FIRST, LAST)
    assert [x.host for x in calls] == [SSE, THS, SINA]
    assert result['receipts'][-1]['url'] == str(calls[-1])
    assert result['status'] == 'partial' and result['missing_days'] == {SH: [LAST]}
    assert result['records'][0]['source'] == 'sina' and result['records'][0]['amount'] is None
    assert result['missing_amount'] == 1 and result['errors']


@pytest.mark.parametrize('bad_body', [b'cb(null)', b'x' * 3_000_001], ids=['malformed', 'oversize'])
def test_empty_or_failed_providers_do_not_succeed(replies, bad_body):
    calls, answers = replies
    answers[THS] = httpx.Response(200, content=bad_body)
    answers[SINA] = httpx.Response(200, json=[])
    result = public_bars([SZ], FIRST, LAST)
    assert [x.host for x in calls] == [THS, SINA]
    assert result['status'] == 'no_results' and not result['records']
    assert result['missing_days'] == {SZ: [FIRST, LAST]} and result['errors']


def test_conflicting_ths_rows_do_not_replace_other_days(replies):
    _, answers = replies
    answers[THS] = httpx.Response(200, text='cb({"data":"20250210,10,11,9,10,200,2000;'
        '20250210,10,11,9,10,300,3000;20250211,10,11,9,10,400,4000"})')
    answers[SINA] = httpx.Response(200, json=[])
    result = public_bars([SZ], FIRST, LAST)
    assert result['missing_days'] == {SZ: [FIRST]} and result['errors']
    assert [(r['trade_date'], r['volume']) for r in result['records']] == [(LAST, 400)]


def test_calendar_skips_holiday_and_unsettled_session(monkeypatch, replies):
    calls, _ = replies
    now = datetime(2025, 2, 10, 14, tzinfo=market_time.SHANGHAI_TZ)
    monkeypatch.setattr(market_time, 'shanghai_now', lambda anchor=None: now)
    assert public_bars([SH], '2025-01-29', '2025-01-29')['status'] == 'no_results'
    result = public_bars([SH], FIRST, FIRST)
    assert result['status'] == 'partial' and result['missing_days'] == {SH: [FIRST]}
    assert not calls and not result['records']


@pytest.fixture(autouse=True)
def shared_state(monkeypatch, tmp_path):
    monkeypatch.setenv('QUANTPILOT_SOURCE_STATE', str(tmp_path))


def test_limit_next_symbol_and_reuse_independent_source(replies):
    calls, answers = replies
    answers[THS] = httpx.Response(429, headers={'Retry-After': '60'})
    answers[SINA] = httpx.Response(200, json=[])
    result = public_bars([SZ, '300750.SZ'], FIRST, FIRST)
    assert [u.host for u in calls] == [THS, SINA, SINA]
    assert result['attempts'][2]['skipped'] == 'cooldown'
    assert result['queries'] == 3 and result['errors'][0]['error']=='HTTP 429'


def test_permissions_budget_and_auth(replies):
    calls, answers = replies
    for kwargs in [dict(sources=[]),dict(max_queries=0),dict(sources=['sse'])]:
        out = public_bars([SZ], FIRST, FIRST, **kwargs)
        assert not calls and out['queries']==0 and out['missing_days']=={SZ:[FIRST]}
    answers[THS] = httpx.Response(401)
    out = public_bars([SZ, '300750.SZ'], FIRST, FIRST, sources=['ths'])
    assert [u.host for u in calls]==[THS]
    assert out['attempts'][1]['skipped']=='auth_required'
    out = public_bars([SZ], FIRST, FIRST, max_queries=1)
    assert out['queries']==1 and out['attempts'][-1]['skipped']=='budget_exhausted'


@pytest.mark.parametrize('case', ['last','missing','timeout','empty'])
@pytest.mark.parametrize('complete', [False,True])
@pytest.mark.parametrize('purpose', ['price','amount'])
def test_two_source_policy(monkeypatch,case,complete,purpose):
    from datetime import date
    from quantpilot.research import cn_daily

    def fetch(source,symbol,days,receipts):
        def row(day,amount):
            return dict(symbol=symbol,trade_date=date.fromisoformat(day),open=10.,high=11.,low=9.,
                        close=10.,volume=200,amount=amount)
        if source=='baostock':
            return [row(d,2000 if complete else None) for d in [FIRST,LAST]]
        if case=='timeout':
            raise TimeoutError()
        if case=='empty':
            return []
        return [row(FIRST,None if case=='missing' else 2000)] + ([] if case=='last' else [row(LAST,2000)])
    monkeypatch.setattr(cn_daily,'_fetch',fetch)
    out=public_bars([SZ],FIRST,LAST,purpose=purpose,sources=['ths','baostock'],max_queries=2)
    assert out['price_ready'] and len(out['records'])==2
    expected=complete and (purpose=='amount' or case!='missing')
    assert out['amount_ready'] is expected
    assert out['queries']==(1 if case=='missing' and purpose=='price' else 2)
    assert out['status']==('complete' if expected else 'partial')


def test_amount_upgrade_checks_raw_prices(monkeypatch, replies):
    from quantpilot.research import cn_daily
    from contextlib import nullcontext
    from unittest.mock import Mock
    from quantpilot.research import investment_providers
    calls, answers=replies
    answers[THS]=httpx.Response(200,text='cb({"data":"20250210,10,11,9,10,200,0"})')
    client=Mock()
    monkeypatch.setattr(investment_providers,'_public_baostock',lambda:nullcontext(client))
    reply=client.query_history_k_data_plus.return_value
    reply.error_code='0'
    reply.fields='date,code,open,high,low,close,volume,amount,adjustflag,tradestatus'.split(',')
    for close in ('10','11'):
        reply.next.side_effect=[True,False]
        reply.get_row_data.return_value=[FIRST,'sz.000001','10','11','9',close,'200','2000','3','1']
        result=cn_daily.public_bars([SZ],FIRST,FIRST,purpose='amount',sources=['ths','baostock'])
        assert result['queries']==2 and result['attempts'][0]['missing_amount']==[FIRST]
        if close=='10':
            assert result['amount_ready'] and result['records'][0]['source']=='baostock'
        else:
            assert result['status']=='review_required' and not result['amount_ready']
            assert [r['close'] for r in result['conflicts'][0]['versions']]==[10,11]
            assert result['records'][0]['amount'] is None
            assert result['records'][0]['status'] == 'review_required'
            assert not result['records'][0]['amount_ready'] and not result['records'][0]['price_ready']
    assert [u.host for u in calls]==[THS,THS]


def test_amount_capable_first_with_one_query(replies):
    calls, answers = replies
    answers[THS] = httpx.Response(200, text='cb({"data":"20250210,10,11,9,10,200,2000"})')
    result = public_bars([SZ], FIRST, FIRST, purpose='amount', sources=['sina', 'ths'], max_queries=1)
    assert [u.host for u in calls] == [THS] and result['amount_ready']


def test_failed_probe_reopens_circuit(monkeypatch):
    import time
    from quantpilot.research.source_policy import source_attempt
    now = 1000000
    monkeypatch.setattr(time, 'time', lambda: now)
    with source_attempt('sina') as first:
        first['status'] = 429
    now += 301

    def fail(self, request):
        raise httpx.ReadTimeout('offline')
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', fail)
    result = public_bars([SZ, '300750.SZ'], FIRST, FIRST, sources=['sina'])
    assert result['attempts'][0]['probe'] and result['attempts'][1]['skipped']=='cooldown'
    assert result['queries']==1


def test_bao_diagnostics_do_not_pollute_json(monkeypatch, capsys, replies):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from quantpilot.research import investment_providers
    def broken(*args, **kwargs):
        print('SDK error')
        raise OSError()
    monkeypatch.setattr(investment_providers, '_public_baostock',
                        lambda: nullcontext(SimpleNamespace(query_history_k_data_plus=broken)))
    calls, answers = replies
    answers[THS] = httpx.Response(200,text='cb({"data":"20250210,10,11,9,10,200,2000"})')
    result = public_bars([SZ], FIRST, FIRST, sources=['baostock','ths'])
    assert result['amount_ready'] and [u.host for u in calls]==[THS]
    assert capsys.readouterr().out == ''


def test_per_symbol_cap_preserves_unchecked_gaps(replies):
    calls, answers = replies
    answers[SSE] = httpx.Response(500)
    answers[THS] = httpx.Response(200,text='cb({"data":""})')
    result = public_bars([SH], FIRST, LAST, purpose='price')
    assert [u.host for u in calls] == [SSE, THS]
    assert result['attempts'][-1]['skipped']=='symbol_budget_exhausted'
    assert result['missing_days']=={SH:[FIRST,LAST]} and not result['price_ready']
