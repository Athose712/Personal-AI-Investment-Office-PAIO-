"""Bounded official filing discovery and Tencent daily bars, using pinned HTTPS."""
import math
import re
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, DecimalException
from urllib.parse import urlencode, urljoin, urlsplit

from .network import request_json
from .evidence import check_date, html_text
from .context import atomic_json, content_hash, read_json, research_event


def is_full_report(title):
    if not isinstance(title,str) or '关于' in title:return False
    title=re.sub(r'\s+','',title)
    return bool(re.search(r'(?:半年度|年度)报告(?:全文)?(?:[（(](?:全文|修订版|修订稿|修订后|更新版|更新稿|更新后|更正后)[）)])?$',title))


def validate_symbol(symbol):
    if not isinstance(symbol, str) or not re.fullmatch(r'(?:60|68|00|30)\d{4}', symbol):
        raise ValueError('仅支持沪深 A 股六位代码（60/68/00/30 开头）')


def cn_symbol(code):
    validate_symbol(code)
    return code + ('.SH' if code.startswith('6') else '.SZ')


def validate_range(symbol, start, end):
    validate_symbol(symbol)
    check_date(start)
    check_date(end)
    if not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 366:
        raise ValueError('日期区间须递增且不超过 366 天')


def find_filings(symbol, start, end, keyword, domains, *, page=1):
    validate_range(symbol, start, end)
    if type(page) is not int or not 1 <= page <= 1000:
        raise ValueError('公告页码须为 1 至 1000')
    if not isinstance(keyword, str) or not 1 <= len(keyword) <= 40:
        raise ValueError('公告关键词须为 1–40 字符，例如 2025年年度报告')
    base = 'https://www.cninfo.com.cn'
    stocks = request_json(base + '/new/data/szse_stock.json', domains)
    org = next((s['orgId'] for s in stocks['stockList'] if s['code'] == symbol), None)
    if not org:
        raise ValueError('巨潮股票目录未找到该代码；请核对代码或改用官方静态文件')
    limit = 20
    payload = {'pageNum': str(page), 'pageSize': str(limit), 'column': 'szse', 'tabName': 'fulltext',
               'plate': '', 'stock': symbol + ',' + org, 'searchkey': keyword,
               'category': '', 'seDate': start + '~' + end, 'sortName': 'time',
               'sortType': 'desc', 'isHLtitle': 'false'}
    data = request_json(base + '/new/hisAnnouncement/query', domains, payload)
    if not isinstance(data, dict) or 'announcements' not in data:
        raise ValueError('巨潮公告目录响应异常')
    total, rows = data.get('totalAnnouncement'), data['announcements']
    if rows is None and type(total) is int and total == 0:
        rows = []
    if (not isinstance(rows, list) or len(rows) > limit
            or any(not isinstance(item, dict) or not item.get('secCode') for item in rows)):
        raise ValueError('巨潮公告列表或记录异常')
    # Compare raw rows before filtering by symbol, date and document type.
    expected = None
    if type(total) is int and total >= 0:
        expected = min(limit, max(0, total - (page - 1) * limit))
        if expected and not rows:
            raise ValueError('巨潮公告总数与返回空页不一致')
    results = []
    for item in rows:
        if item.get('secCode') != symbol:
            continue
        announced = datetime.fromtimestamp(item['announcementTime'] / 1000, timezone(timedelta(hours=8)))
        published = announced.date().isoformat()
        # The catalogue also encodes date-only notices as local midnight.
        precise = any((announced.hour, announced.minute, announced.second, announced.microsecond))
        url = urljoin('https://static.cninfo.com.cn/', item.get('adjunctUrl', ''))
        parsed = urlsplit(url)
        if (start <= published <= end and parsed.scheme == 'https' and
                parsed.hostname == 'static.cninfo.com.cn' and parsed.path.lower().endswith('.pdf')):
            title=html_text(item['announcementTitle'])
            results.append({'symbol': symbol, 'title': title, 'issuer':str(item.get('secName') or ''),
                            'document_type':'periodic_report_full' if is_full_report(title) else 'other_announcement',
                            'published_at': published, 'announced_at': announced.isoformat() if precise else None,
                            'publication_time_precision': 'timestamp' if precise else 'date',
                            'url': url, 'status': 'pdf_discovered_not_read'})
    research_event('filings', dict(symbol=symbol, keyword=keyword, count=len(results)))
    response = {'results': results, 'total': total, 'limit': limit,
                'next': '选择全文而非摘要，fetch_source(kind=filing)，再 search_evidence/read_evidence；日期来自公告元数据，正文仍须核验'}
    if len(rows) != expected:
        # Legacy callers use total to judge coverage. Keep the reported value for pagination only.
        response.update(total=None, reported_total=total, received=len(rows))
    return response


def read_recent_filing(symbol, keyword, query, store, as_of):
    """Discover a report in the official catalogue and read matching passages with provenance."""
    from .network import fetch_text, validate_content

    domains = ('cninfo.com.cn',)
    start = (date.fromisoformat(as_of) - timedelta(days=365)).isoformat()
    rows = find_filings(symbol, start, as_of, keyword, domains)['results']
    if re.fullmatch(r'(?:(?:19|20)\d\d年?)?年度报告', keyword):
        rows = [r for r in rows if '半年度' not in r['title']]
    ranked = sorted(rows, key=lambda r: (r['document_type']=='periodic_report_full', r['published_at']), reverse=True)
    errors = []
    for row in ranked[:3]:
        try:
            body = validate_content(fetch_text(row['url'], domains, require_pdf=True))
            title = f"{row.get('issuer', '')}（{symbol}）{row['title']}"
            identity = store.add(title, body, row['url'], 'filing', row['published_at'])
            hits = store.search(query, as_of, 'filing', document_id=identity)
            refs = [h['id'] for h in hits[:2]] or [identity + ':0']
            return [store.read(ref, as_of) for ref in refs]
        except (OSError, ValueError) as exc:
            errors.append(str(exc)[:140])
    raise ValueError('没有读到匹配的公告正文，请换报告关键词或改用公开搜索。' + ' '.join(errors))


# Tencent daily bars report shares for STAR securities and lots elsewhere.
TENCENT_SHARE_PREFIXES = ('688', '689')
LOT_VOLUME = 'shares (source lots × 100)'


def parse_bars(rows, symbol, start, end):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 640:
        raise ValueError('行情为空或超过 640 行')
    factor = 1 if symbol.startswith(TENCENT_SHARE_PREFIXES) else 100
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            raise ValueError('行情字段不足')
        day = check_date(row[0])
        if not start <= day <= end:
            continue
        if day in seen:
            raise ValueError('行情包含重复日期')
        seen.add(day)
        op, close, high, low = map(float, row[1:5])
        try:
            volume = Decimal(str(row[5])) * factor
        except DecimalException as exc:
            raise ValueError('腾讯日线成交量无效') from exc
        if (not all(math.isfinite(v) for v in (op, close, high, low, volume)) or
                min(op, close, high, low) <= 0 or volume < 0 or volume != volume.to_integral_value() or
                high < max(op, close, low) or low > min(op, close, high)):
            raise ValueError('行情 OHLCV 数值或价格关系无效')
        result.append(dict(date=day, symbol=symbol, open=op, close=close, high=high,
                           low=low, volume=float(volume)))
    if not result:
        raise ValueError('请求区间内无行情；可能停牌或数据源缺失')
    return sorted(result, key=lambda row: row['date'])


def download_bars(symbol, start, end, adjust, domains, outdir):
    validate_range(symbol, start, end)
    if adjust not in ('none', 'qfq', 'hfq'):
        raise ValueError('adjust 必须为 none/qfq/hfq')
    code = ('sh' if symbol.startswith('6') else 'sz') + symbol
    mode = '' if adjust == 'none' else adjust
    url = 'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?' + urlencode(
        {'param': f'{code},day,{start},{end},640,{mode}'})
    data = request_json(url, domains)
    series = data['data'][code]
    key = mode + 'day'
    # Do not silently substitute unadjusted prices for an adjusted request.
    bars = parse_bars(series.get(key), symbol, start, end)
    identity = content_hash(bars)
    outdir.mkdir(parents=True, exist_ok=True)
    atomic_json(outdir / (identity + '.json'), bars)
    result = {'symbol': symbol, 'source_url': url, 'source': 'Tencent newfqkline',
              'adjust': adjust, 'requested_start': start, 'requested_end': end,
              'first_date': bars[0]['date'], 'latest_date': bars[-1]['date'], 'rows': len(bars),
              'units': {'prices': 'CNY', 'volume': 'shares (source shares)' if symbol.startswith(TENCENT_SHARE_PREFIXES)
                        else LOT_VOLUME},
              'sha256': identity, 'snapshot_id': identity, 'snapshot': str((outdir / (identity + '.json')).resolve()),
              'latest_bar': bars[-1], 'status': 'downloaded',
              'warning': '不保证覆盖所有交易日；最新日期可能滞后。未提供成交额，不估算。复权历史不是 point-in-time 数据。'}
    atomic_json(outdir / (identity + '.metadata.json'), result)
    return result


def read_bar_snapshot(item, *, unadjusted=None):
    """旧登记可能只有摘要和复权方式。新回测还须匹配请求的股票和时间窗。"""
    import pandas as pd

    rows = read_json(item['snapshot'])
    if not isinstance(rows, list) or not rows or content_hash(rows) != item['sha256']:
        raise ValueError('行情快照校验失败')
    start, end = item.get('requested_start'), item.get('requested_end')
    if unadjusted is not None:
        symbol, first, last = unadjusted
        if (item['symbol'] != symbol or item['adjust'] != 'none'
                or start not in (None, first) or end not in (None, last)):
            raise ValueError('缓存快照校验失败')
        start, end = first, last
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError('行情快照格式错误')
    symbol = item.get('symbol', rows[0].get('symbol'))
    validate_symbol(symbol)
    for row in rows:
        if row.get('symbol') != symbol:
            raise ValueError('行情快照股票与登记不一致')
        day = check_date(row.get('date'))
        if (start and day < start) or (end and day > end):
            raise ValueError('行情快照超出请求日期')
    if symbol.startswith(TENCENT_SHARE_PREFIXES) and item.get('units', {}).get('volume') == LOT_VOLUME:
        raise ValueError('科创板旧快照成交量单位错误，请重新下载')
    return pd.DataFrame(rows)


def register_snapshots(snapshot_ids, registry, destination, train_end, valid_end, as_of, horizons):
    """Freeze only agent-downloaded, hash-checked snapshots; never accept model paths."""
    import pandas as pd
    from ..experiments import ExperimentLab
    if (not isinstance(snapshot_ids, list) or not 1 <= len(snapshot_ids) <= 20 or
            any(not isinstance(i, str) or i not in registry for i in snapshot_ids) or
            len(set(snapshot_ids)) != len(snapshot_ids)):
        raise ValueError('请选择 1–20 个 download_bars 返回的不同 snapshot_id')
    items = [registry[i] for i in snapshot_ids]
    if len({item['adjust'] for item in items}) != 1:
        raise ValueError('快照复权方式不一致')
    bars = pd.concat([read_bar_snapshot(item) for item in items], ignore_index=True)
    if bars.duplicated(['symbol', 'date']).any():
        raise ValueError('快照包含重叠日期；请选择不重叠的区间')
    bars['amount'] = float('nan')  # Source does not supply verified amount; never synthesize it.
    bars['date'] = pd.to_datetime(bars['date'])
    path = destination / 'registered_bars.parquet'
    bars.to_parquet(path, index=False)
    lab = ExperimentLab(path, destination / 'experiments', train_end, valid_end, as_of, horizons)
    atomic_json(destination / 'registered_sources.json', items)
    return lab
