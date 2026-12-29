"""Dated broker EPS observations. The vendor catalogue is not a point-in-time archive."""
import json
import re
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from .acquisition import validate_symbol
from .evidence import MARKET_TZ, timestamp, check_date
from .investment_providers import request_bytes
from .context import sha

HOST = 'reportapi.eastmoney.com'
FIELDS = {-1: 'predictLastYearEps', 0: 'predictThisYearEps',
          1: 'predictNextYearEps', 2: 'predictNextTwoYearEps'}


def _eps(value):
    if not re.fullmatch(r'-?[0-9]{1,12}(?:\.[0-9]{1,16})?', str(value)):
        raise ValueError('EPS 必须是有限十进制数')
    return Decimal(str(value))


def _by_broker(records):
    groups = defaultdict(dict)
    seen = {}
    for row in records:
        org, report, day = row['broker_id'], row['report_id'], row['published_at']
        check_date(day)
        if not all(isinstance(s, str) and s.strip() for s in (org, report)):
            raise ValueError('缺少机构或研报编号')
        if report in seen:
            if seen[report] != row:
                raise ValueError('同一研报存在冲突记录')
            continue
        seen[report] = row
        if row['eps'] is None:
            continue
        _eps(row['eps'])
        if day in groups[org]:
            raise ValueError('同机构同日多份预测，须先核对版本')
        groups[org][day] = row
    return [[days[day] for day in sorted(days)] for days in groups.values()]


def _revisions(groups):
    return [dict(broker_id=a['broker_id'], previous=a['report_id'], current=b['report_id'],
                 delta_eps=str(_eps(b['eps']) - _eps(a['eps'])))
            for group in groups for a, b in zip(group, group[1:])]


def get_estimate_history(symbol, year, start, cutoff, page=1):
    validate_symbol(symbol)
    check_date(start)
    end = timestamp(cutoff, '研究截止').astimezone(MARKET_TZ)
    through = end.date() if end.time() == time.max else end.date() - timedelta(days=1)
    if (type(year) is not int or not 2000 <= year < 2100 or start > through.isoformat()
            or type(page) is not int or not 1 <= page <= 1000):
        raise ValueError('请核对预测年度、日期区间或页码')
    params = dict(industryCode='*', industry='*', rating='*', ratingChange='*', beginTime=start,
                  endTime=through.isoformat(), pageNo=page, pageSize=50, qType=0, code=symbol)
    url = f'https://{HOST}/report/list?' + urlencode(params)
    raw = request_bytes(url, host=HOST)
    data = json.loads(raw, parse_float=Decimal)
    if (not isinstance(data, dict) or type(data.get('currentYear')) is not int
            or type(data.get('TotalPage')) is not int or data['TotalPage'] < 0
            or type(data.get('pageNo')) is not int or data['pageNo'] != page
            or not isinstance(data.get('data'), list) or len(data['data']) > 50
            or (data['data'] and page > data['TotalPage'])
            or (not data['data'] and (page != 1 or data['TotalPage'] > 1))):
        raise ValueError('研报目录结构或页码异常')
    field = FIELDS.get(year - data['currentYear'])
    if not field:
        raise ValueError('预测年度不在当前目录字段窗口内，请核对历史研报原件')
    records = []
    for row in data['data']:
        if not isinstance(row, dict) or row.get('stockCode') != symbol or field not in row:
            raise ValueError('研报主体或预测字段异常')
        day = str(row.get('publishDate'))[:10]
        check_date(day)
        if not start <= day <= through.isoformat():
            raise ValueError('研报不在请求时间范围')
        value = row[field]
        records.append(dict(published_at=day, report_id=row.get('infoCode'), title=row.get('title'),
                            broker_id=row.get('orgCode'), broker=row.get('orgName'),
                            eps=None if value in ('', None) else str(_eps(value))))
    revisions = _revisions(_by_broker(records))
    status = 'context_only' if any(r['eps'] is not None for r in records) else 'no_estimates'
    return dict(symbol=symbol, year=year, start=start, through=through.isoformat(), data_cutoff=cutoff,
                vendor_year=data['currentYear'], field=field, page=page, pages=data['TotalPage'],
                source_url=url, source_sha256=sha(raw), retrieved_at=datetime.now(MARKET_TZ).isoformat(),
                records=records, revisions=revisions, unit='CNY/share', time_eligibility='unverified',
                status=status if records else 'no_results')


def earnings_surprise(pages, actual):
    """Compare a defined pre-release broker sample with independently verified annual EPS."""
    if not isinstance(pages, list) or not pages or not isinstance(actual, dict):
        raise ValueError('需要预测页与实际业绩')
    first = pages[0]
    keys = ('symbol', 'year', 'start', 'through', 'unit', 'vendor_year', 'field', 'pages')
    if (not all(isinstance(p, dict) and all(p[k] == first[k] for k in keys)
                and type(p['page']) is int and isinstance(p['records'], list) and 1 <= len(p['records']) <= 50
                and re.fullmatch('[0-9a-f]{64}', p['source_sha256']) for p in pages)
            or len(pages) != first['pages'] or sorted(p['page'] for p in pages) != list(range(1, len(pages)+1))):
        raise ValueError('须提供同口径的完整预测分页')
    check_date(actual['published_at'])
    check_date(first['through'])
    check_date(first['start'])
    validate_symbol(first['symbol'])
    if (any(actual[k] != first[k] for k in ('symbol', 'year', 'unit')) or first['unit'] != 'CNY/share'
            or not first['field'] or first['field'] != FIELDS.get(first['year'] - first['vendor_year'])
            or actual.get('comparable') is not True or not isinstance(actual.get('evidence_id'), str)
            or not actual['evidence_id'].strip() or actual['published_at'] < f"{first['year']}-12-31"
            or timestamp(actual['published_at'], '业绩', date_only=True) > timestamp(actual['data_cutoff'], '研究截止')
            or first['through'] >= actual['published_at']):
        raise ValueError('须核对同年每股口径、实际业绩出处和首次公开前的预测窗口')
    rows = [r for p in pages for r in p['records']]
    if any(not first['start'] <= r['published_at'] <= first['through'] for r in rows):
        raise ValueError('预测不在事前窗口内')
    groups = _by_broker(rows)
    latest = [g[-1] for g in groups]
    if not latest:
        raise ValueError('没有可用的事前预测')
    mean = sum(_eps(r['eps']) for r in latest) / len(latest)
    delta = _eps(actual['eps']) - mean
    return dict(actual=actual, broker_count=len(latest), sample_mean_eps=str(mean), delta_eps=str(delta),
                surprise_pct=str(delta * 100 / mean) if mean > 0 else None,
                report_ids=[r['report_id'] for r in latest], revisions=_revisions(groups),
                source_hashes=[p['source_sha256'] for p in pages], start=first['start'],
                through=first['through'], status='context_only')
