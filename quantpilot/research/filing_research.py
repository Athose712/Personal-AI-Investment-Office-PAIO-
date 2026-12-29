"""Bounded CNINFO catalogue batches and literal table rows from local annual reports."""
import re
from collections import defaultdict, deque
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .acquisition import find_filings, validate_symbol
from .evidence import MARKET_TZ, timestamp, MAX_BYTES, check_date, pdf_text
from .industry_financials import AMOUNT, MONEY_UNIT, SEGMENT_HEADER
from .context import sha
from .source_cache import source_cache_scope

REVISION = re.compile(r'修订|更新|更正|补充|勘误')
PERIOD = re.compile(r'20[0-9]{2}年(?:半年度|年度|第[一三]季度)报告')


@source_cache_scope()
def search_filings(symbols, start, cutoff, keyword, max_queries, page=1):
    check_date(start)
    end = timestamp(cutoff, '研究截止').astimezone(MARKET_TZ)
    first = date.fromisoformat(start)
    if (not isinstance(symbols, (list, tuple)) or not symbols or first > end.date()
            or type(max_queries) is not int or not 1 <= max_queries <= 100
            or type(page) is not int or not 1 <= page <= 1000
            or not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 40):
        raise ValueError('请核对公司、日期区间、关键词、页码和查询余量（1 至 100）')
    for symbol in symbols:
        validate_symbol(symbol)
    symbols = list(dict.fromkeys(symbols))
    needed = len(symbols) * (end.year - first.year + 1)
    if needed > max_queries or (page != 1 and needed != 1):
        raise ValueError('每家公司每年最少一页，预算不足请缩小范围；续页须指定单公司单年度')
    queue = deque(dict(symbol=s, start=max(first, date(y, 1, 1)).isoformat(),
                       end=min(end.date(), date(y, 12, 31)).isoformat(), page=page, keyword=keyword)
                  for y in range(end.year, first.year - 1, -1) for s in symbols)
    calls, seen, records, totals = [], set(), [], {}
    versions = defaultdict(list)
    while queue and len(calls) < max_queries:
        query = queue.popleft()
        symbol, current = query['symbol'], query['page']
        calls.append(query)
        try:
            response = find_filings(symbol, query['start'], query['end'], keyword, ('cninfo.com.cn',), page=current)
        except (ValueError, OSError, KeyError, TypeError, OverflowError) as exc:
            query['error'] = str(exc)[:180]
            break
        total = response.get('reported_total', response['total'])
        query.update(total=total, excluded_by_time=0)
        if 'reported_total' in response:
            query.update(coverage_unknown=True, received=response['received'])
        if total != totals.setdefault((symbol, query['start']), total):
            query['coverage_unknown'] = True
        if type(total) is not int or total < 0:
            query['coverage_unknown'] = True
        elif total > current * response['limit']:
            queue.append(dict(symbol=symbol, start=query['start'], end=query['end'], page=current+1, keyword=keyword))
        for row in response['results']:
            if timestamp(row['announced_at'] or row['published_at'], '公告时间', date_only=True) > end:
                query['excluded_by_time'] += 1
                continue
            key = (symbol, row['url'])
            if key in seen:
                query['coverage_unknown'] = True
                continue
            seen.add(key)
            title = re.sub(r'\s+', '', row['title'])
            hint = bool(REVISION.search(title))
            period = PERIOD.search(title)
            if period and (hint or title.endswith(('报告', '报告全文', '报告摘要'))):
                family = symbol + ':' + period[0] + ('摘要' if '摘要' in title else '')
                versions[family].append(row['url'])
            records.append(dict(row, revision_hint=hint))
    published = {r['url']: r['announced_at'] or r['published_at'] for r in records}
    versions = {k: sorted(urls, key=published.get) for k, urls in versions.items()}
    partial = queue or any(q.get('coverage_unknown') for q in calls) or page > 1
    status = 'partial' if partial else 'catalogue_checked'
    return dict(status='interrupted' if 'error' in calls[-1] else status, calls=calls, records=records,
                data_cutoff=cutoff, retrieved_at=datetime.now(MARKET_TZ).isoformat(),
                pending=list(queue), queries_used=len(calls), versions=versions)


PARTY_HEADER = re.compile(r'序号(客户|供应商)名称(销售|采购)金?额[（(](亿元|万元|千元|元)[）)]占年度\2总额比例')
PARTY_ROW = re.compile(rf'([1-5]|合计)\s+(.{{1,100}}?)\s+({AMOUNT})\s+({AMOUNT})%')
SEGMENT = re.compile(rf'(.{{1,80}}?)\s+({AMOUNT})\s+({AMOUNT})\s+({AMOUNT})(%?)(?:\s+.*)?')


def _decimal(value):
    return Decimal(value.replace(',', ''))


def extract_tables(source, expected=None):
    path = Path(source)
    if not path.is_file() or path.stat().st_size > MAX_BYTES * 10:
        raise ValueError('请提供 20 MB 以内的本地原件')
    raw = path.read_bytes()
    digest = sha(raw)
    if expected is not None and digest != expected:
        raise ValueError('原件指纹不符')
    body = pdf_text(raw) if raw.startswith(b'%PDF-') else raw.decode('utf-8-sig')
    records, issues = [], []
    page = header_page = header = unit = section = pending = None
    sums = {}

    def check_party_total():
        # A recognized total or a row error already closes the list.
        if section in ('客户', '供应商'):
            issues.append(dict(page=page, section=section, reason='名单缺少合计'))

    for line in body.splitlines():
        line = line.strip().replace('％', '%').replace('−', '-')
        if not line:
            continue
        if marker := re.fullmatch(r'\[PDF page (\d+)\]', line):
            next_page = int(marker[1])
            adjacent = header_page == next_page - 1
            if not adjacent or section not in ('客户', '供应商'):
                check_party_total()
                if not adjacent or section:
                    header = unit = None
                section = pending = None
            page = next_page
            continue
        compact = re.sub(r'\s+', '', line)
        if section in ('客户', '供应商') and page != header_page and (
                re.fullmatch(r'-?[0-9]{1,3}-?', compact) or compact.endswith(('年度报告全文', '年度报告'))):
            continue
        if money := MONEY_UNIT.search(line):
            check_party_total()
            unit = money[1] if not money[2] or money[2].startswith('人民币') else None
            section = header = pending = None
            continue
        if match := PARTY_HEADER.fullmatch(compact):
            check_party_total()
            section, unit = match[1], match[3]
            header_page, header, pending = page, line, None
            amounts = []
            continue
        if match := SEGMENT_HEADER.search(line):
            check_party_total()
            header_page, header, pending = page, line, None
            section = match[1]
            implicit_pct = bool(match[2])
            continue
        if compact in ('分产品', '分行业', '分业务', '分地区', '分销售模式'):
            check_party_total()
            section = compact if header and '毛利率' in header else None
            pending = None
            continue
        if summary := re.fullmatch(rf'前五名(客户|供应商)合计(?:销售|采购)金额[（(]元[）)]({AMOUNT})', compact):
            sums[summary[1]] = dict(amount=summary[2].replace(',', ''), page=page, quote=line)
        if not header or not unit:
            continue
        base = dict(page=page, header_page=header_page, header=header, unit=unit, section=section, quote=line)
        if section in ('客户', '供应商'):
            row = PARTY_ROW.fullmatch(line)
            if not row:
                issues.append(dict(base, reason='名单行未识别'))
                section = header = None
                continue
            rank, label, amount, pct = row.groups()
            if rank == '合计':
                total, subtotal = _decimal(amount), sum(amounts)
                reported = sums.get(section) if unit == '元' else None
                if not amounts or subtotal != total or (reported and _decimal(reported['amount']) != total):
                    issues.append(dict(base, reason='明细、合计或摘要金额冲突',
                                       detail_sum=str(subtotal), total=str(total), summary=reported))
                section = header = None
                continue
            if int(rank) != len(amounts) + 1 or not 0 <= _decimal(pct) <= 100:
                issues.append(dict(base, reason='名次或占比异常'))
                section = header = None
                continue
            amounts.append(_decimal(amount))
            records.append(dict(base, rank=int(rank), name=label, amount=amount.replace(',', ''), share_pct=pct))
        elif section in ('分行业', '分产品', '分业务'):
            row = SEGMENT.fullmatch(line)
            if not row:
                if not pending and len(line) <= 24:
                    pending = line
                else:
                    section = pending = None
                continue
            label, revenue, cost, margin, pct = row.groups()
            if pending:
                label = pending + label
                base['quote'] = pending + '\n' + line
                pending = None
            sales = _decimal(revenue)
            if (not (pct or implicit_pct) or sales <= 0 or
                    abs((sales - _decimal(cost)) * 100 / sales - _decimal(margin)) > Decimal('0.02')):
                issues.append(dict(base, reason='毛利率口径或复算不符'))
                continue
            if label != '合计':
                records.append(dict(base, name=label, revenue=revenue.replace(',', ''),
                                    cost=cost.replace(',', ''), gross_margin_pct=margin))
    check_party_total()
    return dict(source=str(path), source_sha256=digest, records=records, issues=issues,
                status='review_required' if issues else 'extracted' if records else 'no_matching_table')
