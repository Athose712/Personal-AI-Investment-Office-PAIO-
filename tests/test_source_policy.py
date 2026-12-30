"""No account, provider, or optional data packages required."""
import os
import subprocess
import sys
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from quantpilot.research import investment_providers as providers, source_policy as policy
from quantpilot.research.cn_daily import check_bars


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    monkeypatch.setenv('QUANTPILOT_SOURCE_STATE', str(tmp_path))


def test_single_probe_and_aliases(monkeypatch):
    now = 1000000
    monkeypatch.setattr(policy.time, 'time', lambda: now)
    with policy.source_attempt('ths') as first:
        first.update(status=429, retry_after='60')
    assert first['cooldown_until'] == now + 300
    with pytest.raises(policy.CoolingDown):
        with policy.source_attempt('ths_annual'):
            pytest.fail()
    with policy.source_attempt('sina'):
        pass
    now += 301
    with policy.source_attempt('d.10jqka.com.cn') as probe:
        assert probe['probe']
        with pytest.raises(policy.CoolingDown):
            with policy.source_attempt('ths'):
                pytest.fail()
    with policy.source_attempt('ths') as healthy:
        assert not healthy
    assert policy.retry_after_seconds(formatdate(now + 620, usegmt=True), now) == 620
    for bad in ('-1', 'inf', 'NaN', 'a', None):
        assert policy.retry_after_seconds(bad, now) == 0


def test_shared_between_workers():
    with policy.source_attempt('sina_bars') as first:
        first.update(status=429, retry_after=620)
    code = """from quantpilot.research.source_policy import source_attempt, CoolingDown
try:
    with source_attempt('sina_kline'):
        raise AssertionError
except CoolingDown:
    pass
with source_attempt('ths'):
    pass"""
    subprocess.run([sys.executable, '-B', '-c', code], check=True, timeout=15,
                   env={'QUANTPILOT_SOURCE_STATE': os.environ['QUANTPILOT_SOURCE_STATE']})


def test_late_success_cannot_clear_concurrent_refusal():
    with policy.source_attempt('sina'):
        with policy.source_attempt('sina') as second:
            second.update(status=429, retry_after='600')
    with pytest.raises(policy.CoolingDown):
        with policy.source_attempt('sina'):
            pytest.fail()


def test_network_failures_rest_after_three_and_auth_is_not_outage():
    for _ in range(3):
        with policy.source_attempt('ths') as health:
            health['status'] = 401
        with pytest.raises(TimeoutError):
            with policy.source_attempt('sse'):
                raise TimeoutError()
    with pytest.raises(policy.CoolingDown):
        with policy.source_attempt('sse'):
            pytest.fail()
    with policy.source_attempt('ths'):
        pass


def test_pinned_requests_do_not_retry_before_deadline(monkeypatch):
    resolve = Mock(return_value=(SimpleNamespace(hostname='example.org', path='/', query=''), '1.1.1.1'))
    connection = Mock()
    connection.getresponse.return_value = SimpleNamespace(status=429, headers={'Retry-After':'600'})
    monkeypatch.setattr(providers, 'resolve_public', resolve)
    monkeypatch.setattr(providers, 'PinnedHTTPS', Mock(return_value=connection))
    for _ in range(2):
        with pytest.raises(providers.DataUnavailable) as error:
            providers.request_bytes('https://example.org/', host='example.org')
        assert error.value.code == 'RATE_LIMITED' and not error.value.retryable
    assert resolve.call_count == connection.request.call_count == 1


def test_registry_and_routes():
    catalog = policy.source_catalog()
    assert [row['source'] for row in catalog['bars'] if row['access']=='public'] == list(policy.DEFAULT_BARS)
    assert 'amount' not in policy.BARS['sina'][1]


def test_amount_checks_distinguish_missing_and_inconsistent():
    bar = dict(symbol='000001.SZ', trade_date='2025-02-10', open=10, high=11, low=9, close=10, volume=300)
    def check(**overrides):
        return check_bars([dict(bar, **overrides)], [bar['symbol']], {bar['trade_date']})
    assert check()['missing_amount']==1 and not check()['invalid_bars']
    assert check(amount=3000)['status']=='complete'
    for change in (dict(amount=300000),dict(volume=True),dict(high=float('inf')),dict(low='9')):
        assert check(**change)['status']=='partial' and check(**change)['invalid_bars']


def test_cooldown_not_billed(monkeypatch):
    monkeypatch.setenv('TUSHARE_TOKEN','offline')
    meter = Mock()
    monkeypatch.setattr(providers, 'api_request',meter)
    with policy.source_attempt('api.tushare.pro') as health:
        health['status'] = 429
    with pytest.raises(providers.DataUnavailable, match='未请求'):
        providers.tushare_query('daily_basic',('close',))
    meter.assert_not_called()


def test_shared_document_cooldown_stops_other_entry(monkeypatch):
    from urllib.parse import urlsplit
    from quantpilot.research import network
    parsed = urlsplit('https://www.cninfo.com.cn/a')
    connection = Mock()
    connection.getresponse.return_value = SimpleNamespace(status=429, headers={'Retry-After':'600'})
    monkeypatch.setattr(network,'PinnedHTTPS', Mock(return_value=connection))
    with pytest.raises(ValueError, match='HTTP 429'):
        network._fetch_text(parsed, '1.1.1.1', False)
    with pytest.raises(policy.CoolingDown):
        network._request_json(parsed, '1.1.1.1', None)
    assert connection.request.call_count == 1
