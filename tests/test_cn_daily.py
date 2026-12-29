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
