"""查询公告、产业数据、行情、本地财报版本与研究原件。"""
import argparse
import json
import os
import re
import subprocess
from collections import deque
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from .acquisition import cn_symbol, validate_range, validate_symbol
from .source_policy import BARS, source_catalog, validate_route
from .evidence import MARKET_TZ, check_date, timestamp, today, valid_date
from .estimate_history import earnings_surprise, get_estimate_history
from .filing_research import extract_tables, search_filings
from .financial_records import PERIOD_END, end_date
from .industry_releases import industry_release
from .investment_providers import DataUnavailable, request_bytes
from .context import content_hash, json_text, sha, strict_json
from .research_tools import locate

HOST = 'datacenter-web.eastmoney.com'
PAGE_SIZE = 20
STATEMENTS = {
    'income': ('TOTAL_OPERATE_INCOME', 'OPERATE_COST', 'SALE_EXPENSE', 'MANAGE_EXPENSE',
               'FINANCE_EXPENSE', 'OPERATE_PROFIT', 'PARENT_NETPROFIT', 'DEDUCT_PARENT_NETPROFIT'),
    'balance': ('TOTAL_ASSETS', 'TOTAL_LIABILITIES', 'MONETARYFUNDS', 'ACCOUNTS_RECE',
                'ACCOUNTS_PAYABLE', 'INVENTORY', 'TOTAL_EQUITY'),
    'cashflow': ('NETCASH_OPERATE', 'NETCASH_INVEST', 'NETCASH_FINANCE', 'SALES_SERVICES',
                 'CONSTRUCT_LONG_ASSET'),
}
INDICES = {'logistics': 'EMI00352262', 'energy': 'EMI00662539', 'commodity': 'EMI00662535',
           'agriculture': 'EMI00662543', 'construction': 'EMI00662541',
           'electronics': 'EMI00055551', 'bdti': 'EMI00107668', 'bsi': 'EMI00107667'}


def _number(value):
    if value is None:
        return None
    if type(value) not in (int, Decimal, str) or not re.fullmatch(r'-?[0-9]{1,30}(?:\.[0-9]{1,30})?', str(value)):
        raise ValueError('数据源数值格式异常')
    return str(value)


def _day(value):
    if not isinstance(value, str) or not valid_date(value.removesuffix(' 00:00:00')):
        raise ValueError('数据源日期格式异常')
    return value[:10]


def _query(report, key, subject, *, cutoff=None, date_field='NOTICE_DATE', page=1, extra=''):
    if type(page) is not int or not 1 <= page <= 1000:
        raise ValueError('页码须为 1 至 1000')
    if key == 'SECURITY_CODE':
        validate_symbol(subject)
    params = dict(reportName=report, columns='ALL', source='WEB', client='WEB',
                  pageNumber=page, pageSize=PAGE_SIZE, filter=f'({key}="{subject}")' + extra)
    if report != 'RPT_WEB_RESPREDICT':
        end = timestamp(cutoff, '研究截止').astimezone(MARKET_TZ)
        # The provider supplies dates without a reliable intraday publication time.
        through = end.date() if end.time() == time.max else end.date() - timedelta(days=1)
        params['filter'] += f"({date_field}<='{through}')"
        params.update(sortColumns=date_field, sortTypes='-1')
    else:
        params['columns'] = 'WEB_RESPREDICT'
    url = f'https://{HOST}/api/data/v1/get?' + urlencode(params)
    raw = request_bytes(url, host=HOST)
    snapshot = dict(source_url=url, source_sha256=sha(raw), retrieved_at=datetime.now(MARKET_TZ).isoformat(),
                    data_cutoff=cutoff, status='context_only', time_eligibility='unverified',
                    page=page, records=[])
    if cutoff is not None:
        snapshot['through'] = through.isoformat()
    data = json.loads(raw, parse_float=Decimal)
    if not isinstance(data, dict):
        raise ValueError('数据源响应格式异常')
    if data.get('code') == 9201 and 'result' in data and data['result'] is None:
        if page != 1:
            raise ValueError('数据源续页为空，分页异常')
        return dict(snapshot, status='no_results', pages=0), []
    result = data.get('result')
    if data.get('success') is not True or not isinstance(result, dict):
        raise DataUnavailable('SOURCE_UNAVAILABLE', '东方财富未返回有效数据')
    rows, pages = result.get('data'), result.get('pages')
    if (not isinstance(rows, list) or len(rows) > PAGE_SIZE or type(pages) is not int or pages < 0
            or (rows and page > pages) or (not rows and (page != 1 or pages > 1))
            or any(not isinstance(r, dict) or r.get(key) != subject for r in rows)):
        raise ValueError('数据源返回的主体或分页异常')
    if cutoff is not None and any(_day(r.get(date_field)) > snapshot['through'] for r in rows):
        raise ValueError('数据源返回了截止之后的记录')
    if not rows:
        snapshot['status'] = 'no_results'
    return dict(snapshot, pages=pages), rows


def _financial_page(symbol, statement, cutoff, page):
    if statement not in STATEMENTS:
        raise ValueError('请选择 income、balance 或 cashflow')
    result, rows = _query('RPT_DMSK_FN_' + statement.upper(), 'SECURITY_CODE', symbol,
                          cutoff=cutoff, page=page)
    for row in rows:
        period, notice = _day(row.get('REPORT_DATE')), _day(row.get('NOTICE_DATE'))
        if period > notice or not all(field in row for field in STATEMENTS[statement]):
            raise ValueError('报告期或财报字段异常')
        values = {field: _number(row[field]) for field in STATEMENTS[statement]}
        result['records'].append(dict(period_end=period, published_at=notice, values=values))
    return dict(result, symbol=symbol, statement=statement, unit='CNY',
                measurement='stock' if statement == 'balance' else 'year_to_date')


def _history_options(period_end, lake, cutoff):
    if period_end is not None and (check_date(period_end)[5:] not in PERIOD_END.values()
                                   or period_end > timestamp(cutoff, '研究截止').astimezone(MARKET_TZ).date().isoformat()):
        raise ValueError('报告期须为研究截止前的季度末')
    if lake is not None and not Path(lake).is_dir():
        raise ValueError('请指定已存在的本地 CNEquity 数据湖')


def _verified_history(symbols, through, lake):
    """Only QP facts tied to a retained original and a replayable strict read."""
    fields = dict(total_assets='TOTAL_ASSETS', total_liabilities='TOTAL_LIABILITIES',
                  total_equity='TOTAL_EQUITY', net_profit='PARENT_NETPROFIT',
                  net_profit_attributable='PARENT_NETPROFIT', operating_cash_flow='NETCASH_OPERATE')
    by_period = {}
    for start in range(0, len(symbols), 20):
        read = cn_data('financials', symbols[start:start+20], lake=lake, as_of=through, require_replayable=True)
        refs = {r['id']: r for r in read.get('evidence', [])}
        for fact in read.get('financial_records', []):
            field = fields.get(fact['key'])
            ref = refs.get(fact['evidence_id'])
            if (not field or not ref or fact['status'] != 'usable' or fact['unit'] != '元'
                    or fact['currency'] != 'CNY' or fact['scope'] != 'group'
                    or not fact.get('revision_id') or not fact.get('dataset_revision_id')
                    or timestamp(ref['retrieved_at'], '取得').astimezone(MARKET_TZ).date().isoformat() > through):
                continue
            key = fact['entity'].removeprefix('CN_A:')[:6], end_date(fact['period'])
            by_period.setdefault(key, {})[field] = dict(
                value=fact['value'], unit='CNY', revision_id=fact['revision_id'],
                dataset_revision_id=fact['dataset_revision_id'], evidence_id=ref['id'], locator=ref['locator'],
                url=ref['url'], source_sha256=ref['source_sha256'], retrieved_at=ref['retrieved_at'],
                published_at=ref['published_at'])
    return by_period


def _period_holes(days):
    # Flag one skipped quarter between neighbouring disclosures, not annual-only history.
    ends = ('03-31', '06-30', '09-30', '12-31')
    quarters = {int(d[:4])*4 + ends.index(d[5:]) for d in days if d[5:] in ends}
    for q in quarters:
        if q+2 in quarters and q+1 not in quarters:
            year, index = divmod(q+1, 4)
            yield f'{year:04}-{ends[index]}'


def _history_coverage(results, pagination, period_end, lake):
    coverage = dict(pagination=pagination, requested_period=period_end, gaps=[],
                    time_eligibility='unverified', source=HOST,
                    note='分页结束不证明历史版本齐全。缺期不代表未披露，须按披露目录、原件和截止时已取得的版本补核。')
    if pagination != 'complete':
        return coverage
    periods, union = {}, {}
    for page in results:
        symbol = page['symbol']
        days = {r['period_end'] for r in page['records']}
        periods.setdefault((symbol, page['statement']), set()).update(days)
        union.setdefault(symbol, set()).update(days)
    for (symbol, statement), days in periods.items():
        first = min(days, default='')
        expected = {d for d in union[symbol] if d >= first}
        expected.update(d for d in _period_holes(union[symbol]) if d >= first)
        if period_end:
            expected.add(period_end)
        for day in sorted(expected - days):
            coverage['gaps'].append(dict(symbol=symbol, statement=statement, period_end=day,
                                         basis='requested' if day == period_end else
                                         'other_statement' if day in union[symbol] else 'quarter_gap'))
    symbols = sorted({r['symbol'] for r in coverage['gaps']})
    local = _verified_history(symbols, results[0]['through'], lake) if lake is not None and symbols else {}
    for gap in coverage['gaps']:
        items = local.get((gap['symbol'], gap['period_end']), {})
        required = STATEMENTS[gap['statement']]
        gap['verified_items'] = {k: items[k] for k in required if k in items}
        gap['missing_fields'] = [k for k in required if k not in items]
        gap['version_status'] = ('not_checked' if lake is None else 'no_verified_version' if not gap['verified_items']
                                 else 'partial' if gap['missing_fields'] else 'verified')
    return coverage


def get_financial_history(symbol, statement, cutoff, page=1, *, period_end=None, lake=None):
    _history_options(period_end, lake, cutoff)
    result = _financial_page(symbol, statement, cutoff, page)
    pagination = 'complete' if page == 1 and result['pages'] <= 1 else 'partial'
    result['coverage'] = _history_coverage([result], pagination, period_end, lake)
    if result['coverage']['gaps']:
        result['status'] = 'partial'
    return result


def get_financial_batch(symbols, cutoff, max_queries, *, period_end=None, lake=None):
    """Fetch each company's three first pages before spending budget on older records."""
    timestamp(cutoff, '研究截止')
    _history_options(period_end, lake, cutoff)
    if not isinstance(symbols, (list, tuple)) or not symbols:
        raise ValueError('请提供公司代码列表')
    for symbol in symbols:
        validate_symbol(symbol)
    unique = dict.fromkeys(symbols)
    if type(max_queries) is not int or not len(unique) * len(STATEMENTS) <= max_queries <= 100:
        raise ValueError('每家公司三表至少各查一页，查询预算最多 100 次')
    queue = deque(dict(symbol=s, statement=t, page=1) for s in unique for t in STATEMENTS)
    calls, results = [], []
    totals, seen = {}, set()
    while queue and len(calls) < max_queries:
        query = queue.popleft()
        calls.append(query)
        key = query['symbol'], query['statement']
        page = query['page']
        try:
            result = _financial_page(**query, cutoff=cutoff)
            pages, rows = result['pages'], result['records']
            if (pages != totals.setdefault(key, pages) or pages > 1000
                    or (page < pages and len(rows) < PAGE_SIZE)):
                raise ValueError('财报总页数异常或非末页缺行')
            for row in rows:
                identity = (*key, row['period_end'], row['published_at'])
                if identity in seen:
                    raise ValueError('同报告期、同公告日有多条记录，请核对分页和版本')
                seen.add(identity)
        except DataUnavailable as exc:
            query['error'] = exc.code
            break
        except (ValueError, OSError, KeyError, TypeError, OverflowError) as exc:
            query['error'] = str(exc)[:180]
            break
        results.append(result)
        if page < pages:
            queue.append(dict(query, page=page + 1))
    pagination = 'interrupted' if 'error' in calls[-1] else 'partial' if queue else 'complete'
    coverage = _history_coverage(results, pagination, period_end, lake)
    return dict(status='partial' if coverage['gaps'] else pagination, coverage=coverage, data_cutoff=cutoff,
                queries_used=len(calls), calls=calls, pending=list(queue), results=results)


def search_investor_relations(symbol, cutoff, page=1):
    result, rows = _query('RPT_ORG_SURVEYNEW', 'SECURITY_CODE', symbol, cutoff=cutoff, page=page,
                          extra='(NUMBERNEW="1")(IS_SOURCE="1")')
    for row in rows:
        start, notice = _day(row.get('RECEIVE_START_DATE')), _day(row.get('NOTICE_DATE'))
        if start > notice:
            raise ValueError('调研开始日迟于公告日')
        result['records'].append(dict(start=start, published_at=notice, method=row.get('RECEIVE_WAY_EXPLAIN'),
                                      audience=row.get('RECEIVE_OBJECT')))
    return dict(result, symbol=symbol, kind='survey_leads')


def get_industry_time_series(indicator, cutoff, page=1):
    if indicator not in INDICES:
        raise ValueError('未登记的行业指标')
    result, rows = _query('RPT_INDUSTRY_INDEX', 'INDICATOR_ID', INDICES[indicator],
                          cutoff=cutoff, date_field='REPORT_DATE', page=page)
    for row in rows:
        if 'INDICATOR_VALUE' not in row or not row.get('INDICATOR_NAME'):
            raise ValueError('行业指标字段异常')
        result['records'].append(dict(observed_on=_day(row['REPORT_DATE']), name=row['INDICATOR_NAME'],
                                      value=_number(row['INDICATOR_VALUE'])))
    return dict(result, indicator=indicator, indicator_id=INDICES[indicator], unit='index')


def get_consensus_estimates(symbol):
    """Current vendor snapshot only. Never backdate this feed or infer per-year sample sizes."""
    result, rows = _query('RPT_WEB_RESPREDICT', 'SECURITY_CODE', symbol)
    if rows:
        if len(rows) != 1 or result['pages'] != 1:
            raise ValueError('盈利预测主体不唯一')
        row = rows[0]
        years = set()
        for i in range(1, 5):
            year, mark = row.get(f'YEAR{i}'), row.get(f'YEAR_MARK{i}')
            if (type(year) is not int or not 1900 <= year < 2100 or year in years
                    or mark not in ('A', 'E') or f'EPS{i}' not in row):
                raise ValueError('盈利预测年份或实际/预测标记异常')
            years.add(year)
            if mark == 'E':
                result['records'].append(dict(year=year, eps=_number(row[f'EPS{i}'])))
        if not any(r['eps'] is not None for r in result['records']):
            result['status'] = 'no_estimates'
    return dict(result, symbol=symbol, kind='latest_vendor_forecast', unit='CNY/share')


def search_documents(paths, terms):
    paths = [str(p) for p in paths]
    if not 1 <= len(paths) <= 12 or any('://' in p for p in paths):
        raise ValueError('请提供 1 至 12 份本地原件')
    if not 1 <= len(terms) <= 20 or any(not t.strip() or len(t) > 100 for t in terms):
        raise ValueError('请提供 1 至 20 个非空检索词，每词最多 100 字')
    documents = {}
    unreadable = []
    for path in paths:
        try:
            result = locate(path, terms)
        except (ValueError, OSError) as exc:
            unreadable.append(dict(source=path, error=str(exc)))
            continue
        digest = result['source_sha256']
        if digest in documents:
            documents[digest].setdefault('duplicates', []).append(path)
        else:
            documents[digest] = result
    return dict(documents=list(documents.values()), unreadable=unreadable)


def cn_data(kind, symbols, *, lake=None, start=None, end=None, adjust='none', as_of=None, public=False,
            purpose='default', sources=None, max_queries=None, replay=None, require_replayable=False):
    """Run the optional CNEquity reader outside QuantPilot's incompatible DuckDB environment."""
    if kind not in ('bars', 'financials', 'quotes') or not isinstance(symbols, (list, tuple)) or not symbols:
        raise ValueError('需要查询类型与股票代码列表')
    if (type(public) is not bool or kind != 'financials' and as_of is not None
            or kind != 'bars' and (public or start is not None or end is not None or adjust != 'none')):
        raise ValueError('日期、复权或公开查询参数与查询类型不符')
    validate_route(purpose, sources, max_queries)
    if not public and (sources is not None or purpose != 'default' or max_queries is not None):
        raise ValueError('仅公开日线支持用途、来源和查询预算')
    codes = list(dict.fromkeys(cn_symbol(symbol) for symbol in symbols))
    if len(codes) > 20:
        raise ValueError('单次最多查询 20 只股票')
    if kind == 'bars':
        validate_range(symbols[0], start, end)
        if end > today() or adjust not in ('none', 'qfq', 'hfq'):
            raise ValueError('截止日不能在未来，复权仅支持 none/qfq/hfq')
        if public and adjust != 'none':
            raise ValueError('公开日线仅提供原价，复权请指定本地湖')
    elif kind == 'financials' and check_date(as_of) > today():
        raise ValueError('财报截止日不能在未来')
    if kind == 'quotes' or (kind == 'bars' and public):
        if lake is not None or replay is not None or require_replayable:
            raise ValueError('公开行情不能同时指定本地湖')
        root = None
    else:
        if public or not lake or not Path(lake).is_dir():
            raise ValueError('请指定已存在的本地 CNEquity 数据湖')
        root = str(Path(lake).resolve())
    payload = dict(kind=kind, symbols=codes, root=root)
    if kind == 'bars':
        payload.update(start=start, end=end, adjust=adjust)
        if public:
            payload.update(purpose=purpose, sources=sources, max_queries=max_queries)
    if kind == 'financials':
        payload.update(as_of=as_of)
    if replay is not None:
        prior = _input_json(replay)
        receipt = prior.get('receipt', {})
        expected = prior.pop('snapshot_sha256', None)
        if (not isinstance(receipt, dict) or receipt.get('replayable') is not True
                or not isinstance(receipt.get('dependencies'), dict) or content_hash(prior) != expected):
            raise ValueError('原查询未锁定版本或快照校验失败')
        payload['revision_map'] = {name: item.get('revision_id') if isinstance(item, dict) else None
                                   for name, item in receipt['dependencies'].items()}
    if replay is not None or require_replayable:
        payload['require_replayable'] = True
    result = _cn_worker(payload)
    if root is not None:
        result['snapshot_sha256'] = content_hash(result)
        if replay is not None and result['snapshot_sha256'] != expected:
            raise ValueError('指定版本与冻结查询、数据或核验结果不一致')
    return result


def _input_json(path):
    with Path(path).open('rb') as f:
        raw = f.read(20_000_001)
    if len(raw) > 20_000_000:
        raise ValueError('输入超过 20 MB，请分批处理')
    packet = strict_json(raw, reject_duplicates=True)
    if not isinstance(packet, dict):
        raise ValueError('输入须为单个查询结果或财报证据包')
    return packet


def ingest_lake(source, lake):
    from .cn_lake import prepare_import

    packet = _input_json(source)
    request = prepare_import(packet, Path(source).parent, Path(lake))
    return _cn_worker(request)


def _cn_worker(payload):
    python = Path(os.environ.get('QUANTPILOT_CNE_PYTHON',
                                 '~/.local/share/quantpilot/cnequity-0.32.0/bin/python')).expanduser().absolute()
    if not python.is_file():
        raise ValueError('请配置 CNEquity 0.32.0 独立环境 QUANTPILOT_CNE_PYTHON')
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'TMPDIR', 'SYSTEMROOT') if k in os.environ}
    if payload['root'] is None:
        env.update({k: os.environ[k] for k in ('HTTPS_PROXY', 'https_proxy', 'QUANTPILOT_SOURCE_STATE') if k in os.environ})
    try:
        proc = subprocess.run([str(python), '-E', '-s', '-B', '-m', 'quantpilot.research.cn_data'],
                              cwd=Path(__file__).resolve().parents[2], env=env, input=json.dumps(payload),
                              text=True, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        if payload['kind'] == 'ingest':
            raise ValueError('入库超时，提交状态未知，请先读回核对再重试') from exc
        raise ValueError('CNEquity 查询超过 120 秒，未采用任何结果') from exc
    if proc.returncode:
        raise ValueError((proc.stderr.strip().splitlines() or ['CNEquity 查询失败'])[-1][:300])
    return strict_json(proc.stdout, reject_duplicates=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    commands.add_parser('sources', help='离线查看行情、披露来源和访问方式').set_defaults(action=source_catalog)
    ingest = commands.add_parser('lake-ingest', help='将获准留存的公开日线或带原件的财报事实增量写入专用湖')
    ingest.add_argument('source', type=Path)
    ingest.add_argument('--lake', required=True, type=Path)
    ingest.set_defaults(action=ingest_lake)
    for name, kind, help_text in [('quotes', 'quotes', '查询新浪、腾讯当前报价'),
                                   ('bars', 'bars', '公开原价日线或本地复权日线'),
                                   ('financials-pit', 'financials', '按上海日期查本地严格财报版本')]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument('symbols', nargs='+')
        command.set_defaults(action=cn_data, kind=kind)
        if kind != 'quotes':
            command.add_argument('--replay', type=Path, help='按已保存的本地查询 JSON 重放并比对内容')
            command.add_argument('--require-replayable', action='store_true', help='拒绝没有提交版本的数据')
        if kind == 'bars':
            command.add_argument('--start', required=True)
            command.add_argument('--end', required=True)
            command.add_argument('--adjust', choices=('none', 'qfq', 'hfq'), default='none')
            command.add_argument('--purpose', choices=['default', 'price', 'amount'], default='default',
                                 help='公开日线用途，amount 按成交额补缺')
            command.add_argument('--sources', nargs='+', choices=list(BARS), help='仅允许所列来源，按列出顺序尝试，amount 优先能提供成交额的来源')
            command.add_argument('--max-queries', type=int, help='本次公开日线允许的提供方查询总数')
            source = command.add_mutually_exclusive_group(required=True)
            source.add_argument('--public', action='store_true')
            source.add_argument('--lake')
        elif kind == 'financials':
            command.add_argument('--lake', required=True)
            command.add_argument('--as-of', required=True, help='上海日终 YYYY-MM-DD')
    for name, action in [('financials', get_financial_history), ('surveys', search_investor_relations),
                         ('industry', get_industry_time_series), ('latest-consensus', get_consensus_estimates)]:
        command = commands.add_parser(name)
        if name == 'industry':
            command.add_argument('indicator', choices=INDICES)
        else:
            command.add_argument('symbol')
        if name == 'financials':
            command.add_argument('statement', choices=STATEMENTS)
            financial = command
        if name != 'latest-consensus':
            command.add_argument('cutoff', help='带时区的研究截止时间')
            command.add_argument('--page', type=int, default=1)
        command.set_defaults(action=action)
    batch = commands.add_parser('financials-batch', help='按预算批量查询多家公司财务三表')
    batch.add_argument('symbols', nargs='+')
    batch.add_argument('--cutoff', required=True, help='带时区的研究截止时间')
    batch.add_argument('--max-queries', required=True, type=int, help='每家至少 3 次，合计最多 100 次')
    for command in (financial, batch):
        command.add_argument('--period-end', help='指定要核对的季度末 YYYY-MM-DD')
        command.add_argument('--lake', help='只读核查缺期的严格本地版本，聚合页仍只作线索')
    batch.set_defaults(action=get_financial_batch)
    search = commands.add_parser('documents')
    search.add_argument('paths', nargs='+')
    search.add_argument('--terms', nargs='+', required=True)
    search.set_defaults(action=search_documents)
    filings = commands.add_parser('filings', help='按公司和年度分页检索巨潮公告')
    filings.add_argument('symbols', nargs='+')
    filings.add_argument('--start', required=True)
    filings.add_argument('--cutoff', required=True)
    filings.add_argument('--keyword', required=True)
    filings.add_argument('--max-queries', required=True, type=int)
    filings.add_argument('--page', type=int, default=1)
    filings.set_defaults(action=search_filings)
    tables = commands.add_parser('tables', help='从本地年报提取业务、客户和供应商表')
    tables.add_argument('source')
    tables.add_argument('--sha256', dest='expected')
    tables.set_defaults(action=extract_tables)
    release = commands.add_parser('industry-release', help='读取统计局或上海药监局产业通告')
    release.add_argument('url')
    release.add_argument('cutoff')
    release.set_defaults(action=industry_release)
    history = commands.add_parser('estimates', help='按目标年度查研报 EPS 和页内修正')
    history.add_argument('symbol')
    history.add_argument('year', type=int)
    history.add_argument('start')
    history.add_argument('cutoff')
    history.add_argument('--page', type=int, default=1)
    history.set_defaults(action=get_estimate_history)
    surprise = commands.add_parser('surprise', help='本地核对实际业绩与事前预测样本')
    surprise.add_argument('actual', type=Path)
    surprise.add_argument('pages', nargs='+', type=Path)
    surprise.set_defaults(action=earnings_surprise)
    args = vars(parser.parse_args())
    action = args.pop('action')
    try:
        if action is earnings_surprise:
            args['actual'] = strict_json(args['actual'].read_bytes(), reject_duplicates=True)
            args['pages'] = [strict_json(p.read_bytes(), reject_duplicates=True) for p in args['pages']]
        print(json_text(action(**args)), end='')
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.error(str(error))
