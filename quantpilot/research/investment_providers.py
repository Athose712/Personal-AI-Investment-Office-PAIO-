"""Fixed upstream adapters for regulator aggregates and daily market data."""
import hashlib
import http.client
import json
import os
import re
import socket
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from threading import Lock
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .billing import api_request
from .source_policy import CoolingDown, record_response, source_attempt
from .financial_records import decimal_text, metric
from .network import PinnedHTTPS, resolve_public
from .evidence import valid_date


NFRA = 'https://www.nfra.gov.cn'
STATISTICS = '/cn/static/data/DocInfo'
INDEX_DOC = 'https://tushare.pro/document/2?doc_id=95'
VALUATION_DOC = 'https://tushare.pro/document/2?doc_id=32'
CHINA = ZoneInfo('Asia/Shanghai')
CSI_HOST = 'www.csindex.com.cn'
BAOSTOCK_HOST = 'public-api.baostock.com'
BAOSTOCK_QUOTE_DOC = 'https://baostock.com/mainContent?file=DailyUpdates.md'
BAOSTOCK_DIVIDEND_DOC = 'https://baostock.com/mainContent?file=factorInfo.md'
BAOSTOCK_DIVIDEND_DEFINITION = 'baostock_gross_cash_paid_exdate_12m'
_baostock_lock = Lock()


class DataUnavailable(ValueError):
    def __init__(self, code, message, *, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def output():
    return dict(sources={}, evidence={}, records=[], calculations=[], errors={}, time={})


def request_bytes(url, *, host, body=None, accept='application/json', limit=3_000_000, timeout=10, api=None):
    connection = None
    try:
        with source_attempt(host) as health:
            parsed, ip = resolve_public(url, (host,))
            connection = PinnedHTTPS(parsed.hostname, ip)
            connection.timeout = timeout
            path = parsed.path + ('?' + parsed.query if parsed.query else '')
            meter = api_request('行情 API', host, api) if api else nullcontext({})
            with meter as receipt:
                connection.request('POST' if body else 'GET', path, body=body,
                                   headers={'Accept': accept, 'User-Agent': 'QuantPilot-Research/2',
                                            'Content-Type': 'application/json'})
                reply = connection.getresponse()
                receipt['status'] = reply.status
                record_response(health, reply.status, getattr(reply, 'headers', {}))
            if reply.status in (401, 402, 403):
                raise DataUnavailable('AUTH_REQUIRED', f'{host} 返回 HTTP {reply.status}')
            if reply.status == 429:
                raise DataUnavailable('RATE_LIMITED', f'{host} 返回 HTTP 429')
            if reply.status != 200:
                raise DataUnavailable('SOURCE_UNAVAILABLE', f'{host} 返回 HTTP {reply.status}',
                                      retryable=reply.status >= 500)
            raw = reply.read(limit + 1)
            if len(raw) > limit:
                raise DataUnavailable('PARSE_ERROR', f'{host} 响应超过允许大小')
            return raw
    except CoolingDown as exc:
        raise DataUnavailable('RATE_LIMITED', f'{host} 在冷却期，本次未请求') from exc
    except (OSError, http.client.HTTPException) as exc:
        raise DataUnavailable('NETWORK_ERROR', f'{host} 网络请求失败（{type(exc).__name__}）', retryable=True) from None
    finally:
        if connection is not None:
            connection.close()


def regulator_json(path):
    data = json.loads(request_bytes(NFRA + STATISTICS + path, host='www.nfra.gov.cn'))
    if data['rptCode'] != 200 or not isinstance(data.get('data'), dict):
        raise DataUnavailable('SOURCE_UNAVAILABLE', '监管总局未返回可用统计记录')
    return data['data']


def regulator_rows(raw, source_id, as_of):
    try:
        import xlrd
    except ImportError:
        raise DataUnavailable('UNSUPPORTED_CAPABILITY', '需要 xlrd 读取监管总局 .xls 附件') from None
    try:
        book = xlrd.open_workbook(file_contents=raw, formatting_info=True)
    except (xlrd.XLRDError, UnicodeError, ValueError, IndexError) as exc:
        raise DataUnavailable('PARSE_ERROR', f'监管统计工作簿读取失败（{type(exc).__name__}）') from None
    if '商业银行季度' not in book.sheet_names():
        raise DataUnavailable('PARSE_ERROR', '缺少商业银行季度工作表')
    sheet = book.sheet_by_name('商业银行季度')
    if not 6 <= sheet.nrows <= 250 or not 2 <= sheet.ncols <= 30:
        raise DataUnavailable('PARSE_ERROR', '监管统计工作表布局未识别')
    year = re.fullmatch(r'(20\d{2})年商业银行主要监管指标情况表', str(sheet.cell_value(0, 0)).strip())
    header = {'一季度': 'Q1', '二季度': 'H1', '三季度': 'Q3', '四季度': 'FY'}
    names = {'净息差': 'industry_nim', '不良贷款率': 'industry_npl_ratio', '拨备覆盖率': 'industry_provision_coverage'}
    if not year or str(sheet.cell_value(3, 0)).strip() != '项目':
        raise DataUnavailable('PARSE_ERROR', '监管统计表头未识别')
    evidence, rows = {}, []
    for column in range(1, sheet.ncols):
        quarter = header.get(str(sheet.cell_value(3, column)).strip())
        if not quarter:
            continue
        for index in range(4, sheet.nrows):
            label = str(sheet.cell_value(index, 0)).strip()
            cell = sheet.cell(index, column)
            if label not in names or cell.ctype != xlrd.XL_CELL_NUMBER:
                continue
            cell_format = book.format_map[book.xf_list[cell.xf_index].format_key].format_str
            if '%' not in cell_format or decimal_text(cell.value) is None:
                continue
            locator = f'{sheet.name}!{xlrd.colname(column)}{index+1}'
            ref = f'{source_id}:{locator}'
            value = Decimal(str(cell.value)) * 100
            row = metric('CN:commercial_banks', names[label], value.normalize(), '%', year[1]+quarter,
                         'commercial_banks', ref, method='reported', original_value=str(cell.value),
                         measurement='regulatory_period')
            if row['period_end'] <= as_of:
                rows.append(row)
                evidence[ref] = dict(source_id=source_id, locator=locator, quote=f'{label}｜{value.normalize():f}%')
    return rows, evidence


def fetch_regulator(as_of):
    releases = []
    for page in (1, 2, 3):
        listing = regulator_json(f'/SelectDocByItemIdAndChild/data_itemId=954,pageIndex={page},pageSize=18.json')
        for row in listing['rows']:
            if (re.fullmatch(r'20\d{2}年商业银行主要监管指标情况表', row.get('docTitle') or '')
                    and valid_date(stamp := (row.get('publishDate') or '')[:10]) and stamp <= as_of):
                releases.append(row)
        if releases or not listing['rows']:
            break
    if not releases:
        raise DataUnavailable('NOT_FOUND', '监管总局统计栏目未找到截止日前可用的监管统计表')
    latest = max(releases, key=lambda row: row['publishDate'])
    doc_id = str(latest['docId'])
    if not re.fullmatch(r'\d{1,12}', doc_id):
        raise DataUnavailable('PARSE_ERROR', '监管总局记录编号无效')
    doc = regulator_json(f'/SelectByDocId/data_docId={doc_id}.json')
    disclosed = (doc.get('publishDate') or '')[:10]
    updated = (doc.get('docEditdate') or '')[:10] or disclosed
    if (not valid_date(updated) or updated > as_of or doc.get('docTitle') != latest['docTitle'] or not valid_date(disclosed) or disclosed > as_of
            or str(doc.get('docId')) != doc_id):
        raise DataUnavailable('STALE_DATA', '当前监管附件版本不在研究时点内')
    attachments = [(a.get('urlOtherName') or '') for a in doc.get('attachmentInfoVOList', [])]
    attachments = [a for a in attachments if re.fullmatch(r'/chinese/docfile/20\d{2}/[\w.-]+\.xls', a)]
    if len(attachments) != 1:
        raise DataUnavailable('UNSUPPORTED_CAPABILITY', '监管统计缺少唯一可识别的 .xls 附件')
    url = NFRA + attachments[0]
    raw = request_bytes(url, host='www.nfra.gov.cn', accept='application/vnd.ms-excel')
    digest = hashlib.sha256(raw).hexdigest()
    source_id = 'nfra-' + doc_id + '-' + digest[:12]
    rows, evidence = regulator_rows(raw, source_id, as_of)
    if not rows:
        raise DataUnavailable('PARSE_ERROR', '监管附件未解析到有效指标')
    return dict(sources={source_id: dict(title=doc['docTitle'], url=url, published_at=disclosed,
                       available_at=max(disclosed,updated), retrieved_at=datetime.now(CHINA).isoformat(),
                       kind='official_regulator', publisher='国家金融监督管理总局', document_sha256=digest)},
                evidence=evidence, records=rows, regulatory_as_of=max(r['period'] for r in rows)), raw


def tushare_query(api, fields, **params):
    token = os.environ.get('TUSHARE_TOKEN', '')
    if not token:
        raise DataUnavailable('AUTH_REQUIRED', '未配置 TUSHARE_TOKEN')
    body = json.dumps(dict(api_name=api, token=token, params=params, fields=','.join(fields))).encode()
    raw = request_bytes('https://api.tushare.pro/', host='api.tushare.pro', body=body, api=api)
    data = json.loads(raw)
    code = data.get('code')
    if code == 2002:
        raise DataUnavailable('AUTH_REQUIRED', f'Tushare {api} 未获授权')
    if code != 0:
        raise DataUnavailable('SOURCE_UNAVAILABLE', f'Tushare {api} 未返回成功状态')
    rows, keys = data['data']['items'], data['data']['fields']
    if set(keys) != set(fields) or any(len(row) != len(keys) for row in rows):
        raise DataUnavailable('PARSE_ERROR', f'Tushare {api} 字段不匹配')
    return [dict(zip(keys, row)) for row in rows]


def closed_session(calendar, as_of, now):
    """Calendar verification, including holidays and today's unfinished session."""
    limit = min(date.fromisoformat(as_of), now.date())
    if limit == now.date() and (now.hour, now.minute) < (15, 0):
        limit -= timedelta(days=1)
    valid_open = {d for d, flag in calendar if flag in (1, '1') and valid_date(d) and d <= limit.isoformat()}
    return sorted(valid_open)


def market_date(value):
    value = str(value)
    return value[:4] + '-' + value[4:6] + '-' + value[6:] if re.fullmatch(r'\d{8}', value) else ''


def _baostock_rows(reply, fields):
    def check_result():
        if reply.error_code != '0':
            code = str(reply.error_code)
            reason = code if re.fullmatch(r'\d{1,12}', code) else '未知状态'
            raise DataUnavailable('SOURCE_UNAVAILABLE', f'BaoStock 查询失败（{reason}）', retryable=True)

    check_result()
    if not set(fields) <= set(reply.fields) or len(reply.fields) != len(set(reply.fields)):
        raise DataUnavailable('PARSE_ERROR', 'BaoStock 数据字段不符')
    rows = []
    while reply.error_code == '0' and reply.next():
        row = reply.get_row_data()
        if len(row) != len(reply.fields) or len(rows) >= 6000:
            raise DataUnavailable('PARSE_ERROR', 'BaoStock 数据行格式或数量不符')
        rows.append(dict(zip(reply.fields, row)))
    check_result()
    return rows


@contextmanager
def _public_baostock():
    import baostock as bs

    # The SDK has one process-global connection. Keep a report's queries on one session.
    with _baostock_lock:
        old_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(10)
        try:
            with redirect_stdout(StringIO()):
                login = bs.login()
            if login.error_code != '0':
                raise DataUnavailable('NETWORK_ERROR', 'BaoStock 公共节点未连接', retryable=True)
            try:
                yield bs
            finally:
                with redirect_stdout(StringIO()):
                    bs.logout()
        except OSError:
            raise DataUnavailable('NETWORK_ERROR', 'BaoStock 公共节点通信失败', retryable=True) from None
        finally:
            socket.setdefaulttimeout(old_timeout)


def _csindex_prices(index, start_date, end_date):
    symbol = index.split('.')[0]
    if not re.fullmatch(r'\d{6}', symbol):
        raise DataUnavailable('UNSUPPORTED_CAPABILITY', '中证指数代码格式无效')
    params = urlencode(dict(indexCode=symbol, startDate=start_date, endDate=end_date))
    raw = request_bytes(f'https://{CSI_HOST}/csindex-home/perf/index-perf?{params}', host=CSI_HOST)
    try:
        data = json.loads(raw)['data']
        if not isinstance(data, list):
            raise TypeError('index data must be a list')
        return [dict(ts_code=index, trade_date=str(row['tradeDate']).replace('-', ''), close=row['close'])
                for row in data if str(row['indexCode'])==symbol]
    except (ValueError, KeyError, TypeError):
        raise DataUnavailable('PARSE_ERROR', '中证指数官网行情响应结构不符') from None


def public_market_feed(contract, profile, selected, *, now=None, include_valuations=True):
    if contract['market']['value'] != 'CN_A' or not profile['indices']:
        raise DataUnavailable('UNSUPPORTED_CAPABILITY', '当前行情接入仅支持 A 股银行行业及基准')
    with _public_baostock() as bs:
        def query(api, fields, **params):
            if api=='trade_cal':
                start = market_date(params['start_date'])
                end = market_date(params['end_date'])
                rows = _baostock_rows(bs.query_trade_dates(start_date=start,end_date=end),
                                      ('calendar_date','is_trading_day'))
                return [dict(cal_date=r['calendar_date'].replace('-',''),is_open=r['is_trading_day']) for r in rows]
            if api=='index_daily':
                return _csindex_prices(params['ts_code'],params['start_date'],params['end_date'])
            symbol, exchange = params['ts_code'].split('.')
            code = f'{exchange.lower()}.{symbol}'
            day = market_date(params['trade_date'])
            columns = ('date','code','close','peTTM','pbMRQ','tradestatus')
            reply = bs.query_history_k_data_plus(code,','.join(columns),start_date=day,end_date=day,
                                                 frequency='d',adjustflag='3')
            return [dict(ts_code=params['ts_code'],trade_date=r['date'].replace('-',''),close=r['close'],
                         pb=r['pbMRQ'],pe_ttm=r['peTTM'])
                    for r in _baostock_rows(reply,columns) if r['code']==code and r['tradestatus']=='1']

        def dividends(ts_code, day):
            symbol, exchange = ts_code.split('.')
            code = f'{exchange.lower()}.{symbol}'
            year = int(day[:4])
            fields = ('code','dividOperateDate','dividPayDate','dividCashPsBeforeTax')
            return [row for y in (year-1, year) for row in _baostock_rows(
                bs.query_dividend_data(code=code,year=str(y),yearType='operate'), fields) if row['code']==code]

        return market_feed(contract,profile,selected,now=now,query=query,
                           cash_dividends=dividends,include_valuations=include_valuations)


def _paid_cash_events(rows, end):
    day = date.fromisoformat(end)
    prior = day.replace(year=day.year-1,day=28 if (day.month,day.day)==(2,29) else day.day)
    start = prior.isoformat()
    events = {}
    for row in rows:
        ex, paid = row['dividOperateDate'], row['dividPayDate']
        if not valid_date(ex) or not start < ex <= end:
            continue
        value = decimal_text(row['dividCashPsBeforeTax'])
        if value is None or Decimal(value)<0:
            raise DataUnavailable('PARSE_ERROR', 'BaoStock 分红记录的税前派现金额无效')
        if Decimal(value)==0 or (valid_date(paid) and paid > end):
            continue
        if not valid_date(paid) or paid < ex:
            raise DataUnavailable('PARSE_ERROR', 'BaoStock 分红记录的派息日待核对')
        event = (paid, Decimal(value))
        if ex in events and events[ex]!=event:
            raise DataUnavailable('CONFLICTING_DATA', 'BaoStock 同一除息日的派现记录冲突')
        events[ex] = event
    if not events:
        raise DataUnavailable('NOT_FOUND', '未取得可核验的近十二个月已派现金分红记录')
    return start, events


def market_feed(contract, profile, selected, *, now=None, query=tushare_query,
                cash_dividends=None, include_valuations=True):
    if contract['market']['value'] != 'CN_A' or not profile['indices']:
        raise DataUnavailable('UNSUPPORTED_CAPABILITY', '当前行情接入仅支持 A 股银行行业及基准')
    now = (now or datetime.now(CHINA)).astimezone(CHINA)
    public = cash_dividends is not None
    calendar_source = 'BaoStock' if public else 'Tushare'
    as_of = contract['research_as_of']
    end = date.fromisoformat(as_of)
    start = min(date(end.year, 1, 1), end - timedelta(days=370)).isoformat()
    days = query('trade_cal', ('cal_date','is_open'), exchange='SSE',
                 start_date=start.replace('-',''), end_date=as_of.replace('-',''))
    # A stale/incomplete calendar cannot silently turn into the most recent trading day.
    calendar = [(market_date(r['cal_date']), r['is_open']) for r in days]
    if max((s for s, _ in calendar), default='') != as_of:
        raise DataUnavailable('STALE_DATA', f'{calendar_source} 交易日历未覆盖研究截止日')
    sessions = closed_session(calendar, as_of, now)
    if len(sessions) < 2:
        raise DataUnavailable('NOT_FOUND', '未取得可用历史收盘交易日')
    session = sessions[-1]
    result = output()
    result['time']['market_as_of'] = None
    result['time']['latest_closed_session'] = session

    def add(api, code, key, value, day, unit, *, allow_negative=False,
            quote=None, method='provider_daily_close', **details):
        value = decimal_text(value)
        if value is None or (not allow_negative and Decimal(value) < 0):
            return None
        index = api=='index_daily'
        public_defs = {
            'pb': 'baostock_pb_mrq', 'pe_ttm': 'baostock_pe_ttm',
            'cash_dividend_gross':'baostock_cash_per_share_before_tax',
            'dividend_yield_ttm':BAOSTOCK_DIVIDEND_DEFINITION,
        }
        definitions = {'index_close':'price_index_close','close':'unadjusted_close',
                       'pb':'tushare_daily_basic_pb','pe_ttm':'tushare_daily_basic_pe_ttm',
                       'dividend_yield_ttm':'tushare_paid_cash_dividend_ttm'}
        if public:
            provider = '中证指数有限公司' if index else 'BaoStock'
            prefix = 'csindex' if index else 'baostock'
            url = (f'https://{CSI_HOST}/zh-CN/indices/index-detail/{code.split(".")[0]}' if index
                   else BAOSTOCK_DIVIDEND_DOC if api=='dividend' else BAOSTOCK_QUOTE_DOC)
            definitions.update(public_defs)
            locator = {'index_daily':'index-perf','daily_basic':'query_history_k_data_plus',
                       'dividend':'query_dividend_data'}[api]
            if method=='calculated':
                locator = 'dividend_yield_calculation'
        else:
            provider, prefix = 'Tushare', 'tushare'
            url = INDEX_DOC if index else VALUATION_DOC
            locator = api
        source_id = f'{prefix}-{api}-{code}-{day}'
        if details.get('ex_date'):
            source_id += '-'+details['ex_date']
        result['sources'][source_id] = dict(title=f'{provider} · {code} · {day}',
            url=url,published_at=day,available_at=day,retrieved_at=now.isoformat(),
            kind='public_market' if public else 'licensed_market',publisher=provider)
        ref = f'{source_id}:{key}'
        result['evidence'][ref] = dict(source_id=source_id, locator=f'{locator}/{code}/{day}/{key}',
                                      quote=quote or f'{key} {value} {unit}')
        record = metric(code, key, value, unit, day, 'security', ref, definition=definitions[key],
                        method=method, currency='CNY' if unit in ('元','元/股') else None, **details)
        result['records'].append(record)
        return record

    session_set = set(sessions)
    series = {}
    for index in profile['indices']:
        try:
            prices = query('index_daily', ('ts_code','trade_date','close'), ts_code=index,
                           start_date=start.replace('-',''), end_date=session.replace('-',''))
            counts = {}
            for price in prices:
                day = market_date(price['trade_date'])
                val = decimal_text(price['close'])
                if price['ts_code'] == index and day in session_set and val is not None and Decimal(val) > 0:
                    counts.setdefault(day, set()).add(Decimal(val))
            lookup = {day: next(iter(values)) for day, values in counts.items() if len(values) == 1}
            if not lookup or (not public and session not in lookup):
                raise DataUnavailable('STALE_DATA', f'{profile["indices"][index]}的可用收盘未返回')
            series[index] = lookup
        except DataUnavailable as exc:
            result['errors']['market_overview'] = error(exc)
    common = set.intersection(*(set(points) for points in series.values())) if len(series)==len(profile['indices']) else set()
    if common:
        if public and (last_common := max(common)) < session:
            result['errors']['market_overview'] = error(DataUnavailable(
                'STALE_DATA', f'最新完结交易日为 {session}，中证指数最近共同可用收盘为 {last_common}'))
            session = last_common
        last_day = date.fromisoformat(session)
        endpoints = {
            '近30日': last_day-timedelta(days=30), '近90日': last_day-timedelta(days=90),
            '年初以来': date(last_day.year-1,12,31), '近365日': last_day-timedelta(days=365),
        }
        last = {key:add('index_daily', key, 'index_close', prices[session], session, '点') for key,prices in series.items()}
        for label, target in endpoints.items():
            start_day = max((d for d in sessions if d <= target.isoformat()), default='')
            if not start_day or start_day == session or start_day not in common:
                continue
            for index, prices in series.items():
                first = add('index_daily', index, 'index_close', prices[start_day], start_day, '点')
                value = (prices[session] / prices[start_day] - 1) * 100
                result['calculations'].append(dict(id=f'return-{index}-{label}-{session}',
                    formula_id='aligned_close_price_return', version=1, entity=index, window=label,
                    start=start_day, end=session, value=str(value.quantize(Decimal('0.01'))), unit='%',
                    metric_ids=[first['id'],last[index]['id']], evidence_ids=[first['evidence_id'],last[index]['evidence_id']]))
        result['time']['market_as_of'] = session
    elif 'market_overview' not in result['errors']:
        result['errors']['market_overview'] = error(DataUnavailable('NOT_FOUND','未取得行业指数和基准的共同收盘'))
    if include_valuations and 'valuation_dividend' in [d['id'] for d in contract['deliverables']]:
        result['time']['valuation_as_of'] = session
        for item in selected:
            entity = item['entity']
            if not re.fullmatch(r'CN_A:[036]\d{5}', entity):
                continue
            symbol = entity.split(':')[1]
            code = symbol + ('.SH' if symbol.startswith('6') else '.SZ')
            try:
                fields = ('ts_code','trade_date','close','pb','pe_ttm')
                if not public:
                    fields += ('dv_ttm',)
                basics = query('daily_basic',fields,ts_code=code,trade_date=session.replace('-',''))
                rows = [r for r in basics if r['ts_code']==code and market_date(r['trade_date'])==session]
                price = decimal_text(rows[0]['close']) if len(rows)==1 else None
                if price is None or Decimal(price)<=0:
                    raise DataUnavailable('NOT_FOUND', f'{code} 缺少同日有效收盘与估值，可能停牌')
                close = add('daily_basic',entity,'close',price,session,'元')
                add('daily_basic',entity,'pb',rows[0]['pb'],session,'倍')
                add('daily_basic',entity,'pe_ttm',rows[0]['pe_ttm'],session,'倍',allow_negative=True)
                if not public:
                    add('daily_basic',entity,'dividend_yield_ttm',rows[0]['dv_ttm'],session,'%')
                    continue
                start, events = _paid_cash_events(cash_dividends(code,session),session)
                inputs = [close]
                for ex,(paid,value) in sorted(events.items()):
                    inputs.append(add('dividend',entity,'cash_dividend_gross',value,paid,'元/股',
                                       quote=f'除息日 {ex} · 派息日 {paid} · 每股税前现金 {value} 元',
                                       ex_date=ex,method='reported'))
                rate = (sum(value for _,value in events.values()) / Decimal(price) * 100).quantize(Decimal('0.0001'))
                calculation_id = f'dividend-yield-{entity}-{session}'
                derived = add('daily_basic',entity,'dividend_yield_ttm',rate,session,'%',method='calculated',
                              quote=f'近十二个月已派税前现金分红 / 当日未复权收盘价 = {rate}%',
                              calculation_id=calculation_id)
                result['calculations'].append(dict(id=calculation_id,formula_id=BAOSTOCK_DIVIDEND_DEFINITION,
                    version=1,entity=entity,start=start,end=session,value=derived['value'],unit='%',
                    metric_ids=[r['id'] for r in inputs],evidence_ids=[r['evidence_id'] for r in inputs]))
            except DataUnavailable as exc:
                result['errors'][f'valuation_dividend:{entity}'] = error(exc)
    result['records'] = list({r['id']:r for r in result['records']}.values())
    return result


def error(exc):
    return dict(code=exc.code, reason=str(exc), retryable=exc.retryable)
