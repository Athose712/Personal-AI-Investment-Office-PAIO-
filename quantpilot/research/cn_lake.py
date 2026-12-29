"""Explicit imports into a separate QuantPilot-owned CNEquity catalog."""
from base64 import b64decode, b64encode
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import re
from uuid import uuid4

from .acquisition import cn_symbol, validate_range
from .cn_daily import check_bars
from .context import atomic_json, content_hash, sha, strict_json
from .evidence import MARKET_TZ, _verified_original, check_date, pdf_text, public_url, timestamp
from .financial_records import AMOUNT, PERIOD_CODES, end_date
from .source_policy import BARS, DAILY, PRICE

BALANCE = ('total_assets', 'total_liabilities', 'total_equity')
ITEMS = {**{k: 'balance' for k in BALANCE}, 'eps': 'indicator', 'revenue': 'income',
         'net_profit': 'income', 'net_profit_attributable': 'income', 'operating_cash_flow': 'cashflow'}
CODES = {'net_profit_attributable': 'net_profit', 'operating_cash_flow': 'net_cash_operate',
         'revenue': 'operate_income'}
LABELS = {'eps': '基本每股收益', 'operate_income': '营业收入',
          'net_profit': '(?:归母净利润|归属于(?:母公司|上市公司)股东的净利润)',
          'net_cash_operate': '经营活动产生的现金流量净额', 'total_assets': '资产总计',
          'total_liabilities': '负债合计', 'total_equity': '(?:股东|所有者)权益合计'}
MARKER = 'quantpilot-lake-v1'


def _eligible(item):
    return (not item.get('synthetic') and item.get('original_retention') != 'run_temporary'
            and item.get('time_eligibility', 'eligible') == 'eligible'
            and item.get('status', 'usable') == 'usable')


def _statement_fields(fact, ref):
    # Compare the same fields on read that we use to construct the lake row.
    key = fact['key']
    published = timestamp(ref['published_at'], '披露', date_only=True).astimezone(MARKET_TZ)
    return dict(symbol=cn_symbol(fact['entity'].removeprefix('CN_A:').split('.')[0]),
                statement_type=ITEMS[key], item_code=CODES.get(key, key), item_value=float(fact['value']),
                report_period=fact['period'].replace('H1', 'Q2').replace('FY', 'Q4'),
                announce_date=published.date().isoformat(), consolidation='consolidated')


def _annual_cell(body, locator, key, period, quoted):
    """Accept only the first numeric cell under a recognized current-year header."""
    page_no = re.fullmatch(r'PDF p\.([1-9]\d*)', locator)
    if not page_no or not period.endswith('FY') or key not in (*BALANCE, 'eps'):
        return None
    before, marker, rest = body.partition(f'[PDF page {page_no[1]}]\n')
    if not marker:
        return None
    page = rest.partition('[PDF page ')[0]
    year = int(period[:4])
    label = r'基本每股收益\s*（元/\s*股）' if key == 'eps' else LABELS[key]
    cells = list(re.finditer(r'(?m)^[ \t]*' + label + r'[ \t]+' + AMOUNT + r'(?=[ \t]+-?\d)', page))
    if len(cells) != 1 or ''.join(cells[0][0].split()) != quoted:
        return None
    prefix = page[:cells[0].start()]
    remaining = page[cells[0].end():].partition('\n')[0].split()
    if key == 'eps':
        header = f'{year}年{year-1}年本年比上年增减{year-2}年'
        section = ''.join(prefix.partition('主要会计数据和财务指标')[2].split())
        columns = re.search(header + r'(调整前调整后调整后调整前调整后)?营业收入（元）', section)
        # A blank current cell must not shift the prior year's EPS into its place.
        if not columns or len(remaining) != (5 if columns[1] else 3):
            return None
        growth = remaining.pop(len(remaining) // 2)
        if not re.fullmatch(AMOUNT + '%', growth):
            return None
    else:
        section = ''.join((before + prefix).rpartition('1、合并资产负债表')[2].split())
        if (len(remaining) != 1 or '母公司资产负债表' in section
                or section.removeprefix('编制单位：').count('单位：') != 1
                or not re.search(fr'{year}年12月31日.{{0,100}}单位：元项目期末余额期初余额', section)):
            return None
    if all(re.fullmatch(AMOUNT, number) for number in remaining):
        return cells[0]


def _statement(packet, directory):
    # One original per input lets every item refer back to the exact retained bytes.
    facts = packet['financial_records']
    if (not isinstance(facts, list) or not isinstance(packet['evidence'], list)
            or not 1 <= len(facts) <= len(ITEMS)
            or not all(isinstance(r, dict) and _eligible(r) for r in facts + packet['evidence'])):
        raise ValueError('财报事实或证据无效')
    evidence = {r['id']: r for r in packet['evidence']}
    if (len(evidence) != len(packet['evidence'])
            or {r['evidence_id'] for r in facts} != set(evidence)
            or len({r['source_sha256'] for r in evidence.values()}) != 1):
        raise ValueError('每批只接收一份原件及其逐项引用')
    now = datetime.now(MARKET_TZ)
    raw = None
    for item in evidence.values():
        item.setdefault('claim_type', 'fact')
        item.setdefault('period_start', None)
        if (Path(item['retrieval_path']).is_absolute()
                or (directory / item['retrieval_path']).resolve().parent.parts[-2:] == ('runtime', 'company-sources')
                or item['scope'] not in ('合并', '合并集团', '合并报表', 'group')
                or item['claim_type'] != 'fact' or not public_url(item['url'])
                or not item['url'].startswith('https://')
                or not all(isinstance(item[k], str) and item[k].strip()
                           for k in ('id', 'title', 'publisher', 'scope', 'quote', 'locator'))):
            raise ValueError('财报须有可留存的正式原件、出处、原文和位置')
        published = timestamp(item['published_at'], '披露', date_only=True)
        fetched = timestamp(item['retrieved_at'], '取得')
        available = timestamp(item.get('available_at') or item['published_at'], '可见', date_only=True)
        if not published <= available <= fetched <= now:
            raise ValueError('披露、可见或取得时间不一致')
        original, error = _verified_original(item, fetched, published, directory)
        if error:
            raise ValueError(error)
        proven = timestamp(item['version_proof']['available_at'], '版本', date_only=True)
        if proven > available:
            item['available_at'] = item['version_proof']['available_at']
        if raw is None:
            raw = original
            body = pdf_text(raw) if raw.startswith(b'%PDF-') else raw.decode('utf-8-sig')
            codes = set(re.findall(r'(?<![0-9])[0-9]{6}(?![0-9])', body))
            text = ''.join(body.split())
        if ''.join(item['quote'].split()) not in text:
            raise ValueError('财报引文未命中原件')
        item['retrieval_path'] = 'originals/' + item['source_sha256'] + '.raw'
        item['sha256'] = item['source_sha256']
    if len({(r['url'], r['published_at'], r['retrieved_at'], r['period_end']) for r in evidence.values()}) != 1:
        raise ValueError('同一份财报的来源、时点或期间不一致')
    rows = []
    for fact in facts:
        ref = evidence[fact['evidence_id']]
        key, period = fact['key'], fact['period']
        if not isinstance(fact['entity'], str):
            raise ValueError('证券代码无效')
        if not re.fullmatch(r'-?[0-9]{1,30}(?:[.][0-9]{1,30})?', str(fact['value'])):
            raise ValueError('财报金额格式异常')
        if key not in ITEMS or not re.fullmatch(r'20[0-9]{2}(Q1|H1|Q3|FY)', period):
            raise ValueError('不支持的财报科目或期间')
        fields = _statement_fields(fact, ref)
        symbol = fields['symbol']
        if (fact['entity'] not in (symbol[:6], symbol, 'CN_A:' + symbol) or symbol[:6] not in codes
                or fact['scope'] != 'group' or fact['currency'] != 'CNY'
                or '合并' not in text
                or fact.get('unit') != ('元/股' if key == 'eps' else '元')
                or (key == 'eps' and fact.get('share_basis') != 'basic')):
            raise ValueError('仅支持沪深合并报表原值、人民币元或基本每股收益')
        ending = end_date(period)
        start = period[:4] + '-01-01'
        periods = [period[:4] + '年' + name for name, tag in PERIOD_CODES.items() if tag == period[4:]]
        if (not any(name in text for name in periods) or ending != ref['period_end']
                or fact.get('period_end', ending) != ending or ending > fields['announce_date']
                or (key in BALANCE and fact['definition'] != 'stock')
                or (ref['period_start'] is not None and not start <= check_date(ref['period_start']) <= ending)
                or (key not in BALANCE and (fact['definition'] not in ('year_to_date', '合并年初至报告期末原表值')
                                            or ref['period_start'] != start or fact.get('period_start', start) != start))):
            raise ValueError('财报期间或累计口径不一致')
        if key not in BALANCE and period.endswith('Q3') and '年初至' not in text:
            raise ValueError('三季报须有年初至报告期末的累计口径')
        value = Decimal(str(fact['value']))
        quoted = ''.join(ref['quote'].split()).translate(str.maketrans('−－，', '--,'))
        match = re.fullmatch(LABELS[fields['item_code']] + r'(?:为|[:：])?' + AMOUNT + fact['unit'], quoted)
        if not match and raw.startswith(b'%PDF-'):
            match = _annual_cell(body, ref['locator'], key, period, quoted)
        if not match or Decimal(match[1].replace(',', '')) != value or value != Decimal(str(fields['item_value'])):
            raise ValueError('引文科目、数值、单位不一致或转换会丢失精度')
        rows.append(dict(fields, fetched_at=ref['retrieved_at'], available_at=ref.get('available_at') or ref['published_at'],
                         evidence=2, data_version='v2'))
    if len({r['item_code'] for r in rows}) != len(rows):
        raise ValueError('财报科目重复')
    if len({r['symbol'] for r in rows}) != 1:
        raise ValueError('同一原件不能混合多个证券')
    return rows, b64encode(raw).decode('ascii')


def prepare_import(packet, directory, lake):
    if lake.is_symlink():
        raise ValueError('请直接指定专用湖目录')
    request = dict(kind='ingest', root=str(lake.resolve()), packet=packet)
    if 'financial_records' in packet:
        if set(packet) != {'financial_records', 'evidence'}:
            raise ValueError('财报包只需 financial_records 和 evidence，请勿放入其他研究材料')
        rows, original = _statement(packet, directory)
        return dict(request, dataset='financial_statement_items', rows=rows, original=original)
    query = packet.get('query', {})
    if (not isinstance(query, dict) or not isinstance(packet.get('route'), list)
            or not isinstance(packet.get('records'), list) or packet.get('synthetic')
            or packet.get('original_retention') == 'run_temporary' or query.get('kind') != 'bars'
            or query.get('adjust') != 'none' or 'receipt' in packet
            or not packet.get('records') or packet.get('conflicts') or packet.get('invalid_bars')
            or packet.get('status') not in ('complete', 'partial')
            or packet.get('units') != dict(prices='CNY', volume='shares', amount='CNY')):
        raise ValueError('需无争议的 bars --public 原价结果，或带原件的 financial_records')
    symbols = query['symbols']
    if (not isinstance(symbols, list) or not 1 <= len(symbols) <= 20
            or any(not isinstance(s, str) or cn_symbol(s[:6]) != s for s in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ValueError('证券范围无效')
    validate_range(symbols[0][:6], query['start'], query['end'])
    return dict(request, dataset='daily_bars')


def _bars(packet, cfg, revision):
    from cnequity.domain.market_time import is_session_final
    from cnequity.query import load_with_receipt
    from cnequity.query.calendar import list_trading_dates

    query = packet['query']
    start, end, symbols = query['start'], query['end'], query['symbols']
    sessions = {d.isoformat() for d in list_trading_dates(cfg, date.fromisoformat(start), date.fromisoformat(end))}
    fetched = timestamp(packet['retrieved_at'], '行情取得').astimezone(MARKET_TZ)
    if fetched > datetime.now(MARKET_TZ):
        raise ValueError('行情取得时间在未来')
    records = packet['records']
    if check_bars(records, symbols, sessions)['invalid_bars']:
        raise ValueError('日线量价或成交额异常')
    current = {}
    if revision:
        old = load_with_receipt('daily_bars', config=cfg, revision=revision, start=start, end=end, symbols=symbols)
        prior_rows = old.frame.to_dicts()
        check_bar_inputs(prior_rows, cfg.data_root)
        current = {(r['symbol'], r['trade_date']): r for r in prior_rows}
    rows, preserved, conflicts = [], [], []
    for item in records:
        day = date.fromisoformat(check_date(item['trade_date']))
        symbol, source = item['symbol'], item['source']
        if (source not in BARS or symbol[-2:] not in BARS[source][0] or source not in packet['route']
                or ('amount' not in BARS[source][1] and item['amount'] is not None)
                or not is_session_final(day, fetched) or day > fetched.date()
                or any(k.startswith('adj_') for k in item)):
            raise ValueError('来源、收盘时点或原价口径不符')
        prior = current.get((symbol, day))
        if prior:
            # CNEquity can discard an older fill or break equal-time ties by source.
            stale_fill = (prior['amount'] is None and item['amount'] is not None and fetched <= prior['fetched_at'])
            if (stale_fill or any(prior[k] != item[k] for k in PRICE)
                    or None not in (prior['amount'], item['amount']) and prior['amount'] != item['amount']):
                conflicts.append(dict(symbol=symbol, trade_date=day.isoformat(),
                                      reason='older_or_simultaneous_fill' if stale_fill else 'conflicting_bar', versions=[
                    {k: prior[k] for k in (*DAILY, 'source')}, item]))
                continue
            if prior['amount'] is not None or item['amount'] is None:
                if prior['amount'] is not None and item['amount'] is None:
                    preserved.append(dict(symbol=symbol, trade_date=item['trade_date']))
                continue
        rows.append(dict(symbol=symbol, trade_date=day, source=source, fetched_at=fetched,
                         **{k: item[k] for k in DAILY}))
    return rows, preserved, conflicts


def _archived_input(root, key):
    packet = strict_json((root / 'inputs' / (key + '.json')).read_bytes(), reject_duplicates=True)
    if content_hash(packet) != key:
        raise ValueError('已存输入指纹不符')
    return packet


def check_bar_inputs(records, root):
    archived = {}
    for row in records:
        version = row.get('data_version') or ''
        if not re.fullmatch('qp_[a-f0-9]{64}', version):
            continue
        if version not in archived:
            packet = _archived_input(root, version[3:])
            archived[version] = {(r['symbol'], r['trade_date']): r for r in packet['records']}
        original = archived[version].get((row['symbol'], str(row['trade_date'])))
        if not original or any(original[k] != row[k] for k in (*DAILY, 'source')):
            raise ValueError('日线与归档输入不符')


def _archive(root, key, packet, original):
    folder = root / 'inputs'
    folder.mkdir(exist_ok=True)
    path = folder / (key + '.json')
    if path.exists():
        _archived_input(root, key)
    else:
        atomic_json(path, packet)
    if original:
        raw = b64decode(original, validate=True)
        digest = sha(raw)
        target = root / 'originals' / (digest + '.raw')
        target.parent.mkdir(exist_ok=True)
        if not target.exists():
            with target.open('xb') as stream:
                stream.write(raw)
        if sha(target.read_bytes()) != digest:
            raise ValueError('入库原件摘要不符')


def commit_import(request):
    import polars as pl
    from cnequity.config import Config
    from cnequity.domain.contracts import data_contract_fingerprint, dataset_contract
    from cnequity.domain.datasets import DATASETS
    from cnequity.query import catalog_read, dataset_state
    from cnequity.storage.lake_record import start_on_catalog
    from cnequity.storage.lake_write import DatasetPublish, LakeWrite
    from cnequity.storage.parquet import StagingWriter, compact_dataset
    from cnequity.storage.staged_rows import staged_rows_for

    root, ds, packet = Path(request['root']), request['dataset'], request['packet']
    marker = root / MARKER
    if (any((root / name).is_symlink() for name in (MARKER, 'meta', 'staging', 'lake', 'inputs', 'originals'))
            or root.exists() and any(root.iterdir()) and (not marker.is_file() or marker.read_bytes() != MARKER.encode())):
        raise ValueError('只能写入空目录或已初始化的 QuantPilot 专用湖')
    cfg = Config(data_root=root)
    key = content_hash(packet)
    previous = dataset_state(ds, config=cfg).revision_id
    response = dict(dataset=ds, input_sha256=key, revision_id=previous, written=False)
    if ds == 'daily_bars':
        rows, preserved, conflicts = _bars(packet, cfg, previous)
        response.update(preserved_amount=preserved, conflicts=conflicts)
        for row in rows:
            row['data_version'] = 'qp_' + key
    else:
        from cnequity.domain.pit import revision_id_for_row
        rows = request['rows']
        digest = packet['evidence'][0]['source_sha256']
        for row in rows:
            row['revision_id'] = revision_id_for_row(dict(row, source=digest))
            row['source'] = 'qp_' + key
            row['announce_date'] = date.fromisoformat(row['announce_date'])
            row['fetched_at'] = timestamp(row['fetched_at'], '取得').astimezone(timezone.utc)
            row['available_at'] = timestamp(row['available_at'], '可见', date_only=True).astimezone(timezone.utc)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not marker.exists():
        with marker.open('xb') as stream:
            stream.write(MARKER.encode())
    _archive(root, key, packet, request.get('original'))
    if response.get('conflicts'):
        return dict(response, status='review_required')
    if not rows:
        return dict(response, status='unchanged')
    cfg.meta_root.mkdir(parents=True, exist_ok=True)
    start_on_catalog(cfg)
    run = uuid4().hex
    catalog_read.close(cfg)
    staged = StagingWriter(cfg.staging_root).write_batch(ds, run, 'input', pl.DataFrame(rows, infer_schema_length=None))
    publish = DatasetPublish(dataset_contract(ds)['schema_version'], data_contract_fingerprint(ds),
                             metadata={'input_sha256': key})
    with LakeWrite(cfg, run) as txn:
        txn.expect(ds, previous)
        checkout = txn.checkout_staged(ds, [staged])
        compact_dataset(cfg.staging_root, cfg.curated_root, ds, run, partition_col=DATASETS[ds].partition_col,
                        base_root=checkout.root, out_root=checkout.layer_root, staged_rows=staged_rows_for(ds))
        changed = txn.publish({ds: publish}, message='QuantPilot ' + key)
    if ds in changed:
        response.update(revision_id=changed[ds].revision_id, written=True)
    return dict(response, status='committed' if response['written'] else 'unchanged')


def financial_checks(result, root):
    """Assess the selected vintage only. Never combine different statements to balance one."""
    from cnequity.quality.cross_checks import BALANCE_IDENTITY_TOLERANCE

    dataset_revision = result['receipt']['dependencies']['financial_statement_items']['revision_id']
    attached, evidence, facts = {}, {}, []
    sheets = defaultdict(dict)
    sheet_items = defaultdict(list)
    for status, group in [('usable', result['records']), ('conflict', result['version_conflicts'])]:
        for row in group:
            source = row['source']
            if row['item_code'] in BALANCE and row['statement_type'] == 'balance':
                scope = row['symbol'], row['report_period'], source, row['announce_date'], row.get('consolidation')
                sheets[scope][row['item_code']] = row['item_value'] if status == 'usable' else None
            if not re.fullmatch('qp_[a-f0-9]{64}', source or ''):
                continue
            key = source[3:]
            if key not in attached:
                packet = _archived_input(root, key)
                refs = {r['id']: r for r in packet['evidence']}
                digest = packet['evidence'][0]['source_sha256']
                if (not re.fullmatch('[a-f0-9]{64}', digest)
                        or sha((root / 'originals' / (digest + '.raw')).read_bytes()) != digest):
                    raise ValueError('财报原件摘要不符')
                attached[key] = packet['financial_records'], refs
            items, refs = attached[key]
            for item in items:
                ref = refs[item['evidence_id']]
                if any(row.get(k) != v for k, v in _statement_fields(item, ref).items()):
                    continue
                identity = key + '-' + ref['id']
                evidence[identity] = dict(ref, id=identity)
                facts.append(dict(item, evidence_id=identity, status=status, revision_id=row['revision_id'],
                                  dataset_revision_id=dataset_revision))
                row['evidence_id'] = identity
                if item['key'] in BALANCE:
                    sheet_items[scope].append(facts[-1])
                break
            else:
                raise ValueError('财报项目与存档不匹配')
    checks = []
    for scope, values in sheets.items():
        symbol, period, source, announcement, consolidation = scope
        missing = [name for name in BALANCE if values.get(name) is None]
        status = 'incomplete'
        if not missing and values['total_assets'] != 0:
            assets, debt, equity = (values[k] for k in BALANCE)
            status = 'passed' if abs(debt+equity-assets) <= abs(assets)*BALANCE_IDENTITY_TOLERANCE else 'conflict'
        if status != 'passed':
            for item in sheet_items[scope]:
                if item['status'] == 'usable':
                    item.update(status='conflict' if status == 'conflict' else 'context_only',
                                missing_reason='balance_' + status)
        checks.append(dict(symbol=symbol, report_period=period, source=source, announce_date=announcement,
                           consolidation=consolidation, status=status, missing=missing, values=values))
    result['balance_checks'] = checks
    if facts:
        result.update(evidence=list(evidence.values()), financial_records=facts)
