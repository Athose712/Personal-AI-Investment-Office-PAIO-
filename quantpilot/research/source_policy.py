"""QuantPilot public data capabilities and shared source health.

Retry-After parsing and refusal/probe semantics adapted from equitylake-core
0.4.1 http_policy.py (Apache-2.0). Local SQLite leases replace its hooks and
lock hierarchy. See THIRD_PARTY_NOTICES.txt.
"""
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path


# A supported field can still be absent in an individual response.
PRICE = ('open', 'high', 'low', 'close', 'volume')
DAILY = PRICE + ('amount',)
BARS = {
    'sse': (('SH',), DAILY, 'symbol'),
    'ths': (('SH', 'SZ'), DAILY, 'year'),
    'sina': (('SH', 'SZ'), PRICE, 'symbol'),
    'baostock': (('SH', 'SZ'), DAILY, 'symbol'),
}
DEFAULT_BARS = ('sse', 'ths', 'sina')
QUOTES = ('sina', 'tencent')
ALIASES = {'ths_annual': 'ths', 'd.10jqka.com.cn': 'ths',
           'sina_kline': 'sina', 'sina_bars': 'sina', 'money.finance.sina.com.cn': 'sina',
           'hq.sinajs.cn': 'sina', 'yunhq.sse.com.cn': 'sse', 'qt.gtimg.cn': 'tencent',
           'datacenter-web.eastmoney.com': 'eastmoney', 'www.cninfo.com.cn': 'cninfo'}


def source_catalog():
    """Local capabilities only. Credentials and data reuse rights are never implied."""
    bars = [dict(source=name, markets=markets, fields=fields, frequency='daily', adjust='none',
                 unit=unit, access='public' if name in DEFAULT_BARS else 'explicit',
                 paid=False) for name, (markets, fields, unit) in BARS.items()]
    quotes = [dict(source=name, markets=('SH', 'SZ'), frequency='current',
                   fields=('last', 'high', 'low', 'volume', 'amount', 'quote_time'),
                   access='public', paid=False) for name in QUOTES]
    disclosures = [
        dict(source='cninfo', commands=['filings'], frequency='disclosure', access='public'),
        dict(source='eastmoney', commands=['financials', 'financials-batch', 'surveys', 'industry',
                                           'latest-consensus', 'estimates'], frequency='report', access='public'),
        dict(source='stats.gov.cn', commands=['industry-release'], frequency='monthly', access='public'),
        dict(source='yjj.sh.gov.cn', commands=['industry-release'], frequency='notice', access='public')]
    return dict(bars=bars, quotes=quotes, disclosures=disclosures, local=['adjusted_bars', 'financials-pit'],
                reuse_rights='unverified', units=dict(price='CNY', volume='shares', amount='CNY'))


def validate_route(purpose, sources, max_queries):
    if purpose not in ('price', 'amount', 'default'):
        raise ValueError('日线用途须为 price、amount 或 default')
    if sources is not None and (not isinstance(sources, (list, tuple))
                                or not all(isinstance(k, str) and k in BARS for k in sources)
                                or len(set(sources)) != len(sources)):
        raise ValueError('日线来源无效或重复')
    if max_queries is not None and (type(max_queries) is not int or not 0 <= max_queries <= 100):
        raise ValueError('公开日线查询预算须为 0 至 100')


def retry_after_seconds(value, now):
    try:
        delay = float(value)
    except (ValueError, TypeError):
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            delay = deadline.timestamp() - now
        except (ValueError, TypeError, OverflowError):
            return 0.0
    return max(0.0, delay) if math.isfinite(delay) else 0.0


def record_response(health, status, headers):
    health['status'] = status
    if status >= 400:
        health.update(retry_after=headers.get('Retry-After', '')[:128], auth=bool(headers.get('WWW-Authenticate')))


class CoolingDown(ValueError):
    def __init__(self, until):
        self.until = until
        super().__init__('数据源冷却中，本次未请求')


def _database():
    folder = Path(os.environ.get('QUANTPILOT_SOURCE_STATE') or Path.home()/'.local/state/quantpilot')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return sqlite3.connect(folder/'source_health.sqlite3', timeout=3)


@contextmanager
def source_attempt(name):
    """One probe after cooldown. No database lock is held across network I/O."""
    family = ALIASES.get(name, name)
    outcome = {}
    with closing(_database()) as db:
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS health '
                       '(family TEXT PRIMARY KEY, until REAL, failures INTEGER, updated REAL, probe REAL)')
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            until, lease = db.execute('SELECT until, probe FROM health WHERE family=?',
                                      (family,)).fetchone() or (0, 0)
            if max(until, lease) > now:
                raise CoolingDown(max(until, lease))
            # A crashed worker cannot hold the probe forever.
            if until:
                db.execute('UPDATE health SET probe=? WHERE family=?', (now + 120, family))
                outcome['probe'] = True
        try:
            yield outcome
        except OSError:
            outcome['failed'] = True
            raise
        finally:
            with db:
                db.execute('BEGIN IMMEDIATE')
                finished = time.time()
                deadline, failures, updated, probe = db.execute(
                    'SELECT until, failures, updated, probe FROM health WHERE family=?',
                    (family,)).fetchone() or (0, 0, 0, 0)
                status = outcome.get('status', 0)
                if status in (429, 412, 456) or (status == 403 and not outcome.get('auth')):
                    delay = max(300, retry_after_seconds(outcome.get('retry_after', ''), finished))
                    deadline = max(deadline, finished + delay)
                    failures = 0
                elif deadline > now or (probe and probe != now + 120):
                    # A concurrent refusal or a newer probe takes precedence.
                    deadline = None
                elif status >= 500 or outcome.get('failed'):
                    failures = 1 + (failures if finished - updated < 60 else 0)
                    deadline = finished + 60 if until or failures >= 3 else 0
                else:
                    deadline, failures = 0, 0
                if deadline is not None and (deadline or failures or updated):
                    if deadline:
                        outcome['cooldown_until'] = deadline
                    db.execute('INSERT OR REPLACE INTO health VALUES (?,?,?,?,0)',
                               (family, deadline, failures, finished))
