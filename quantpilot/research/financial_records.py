"""Deterministic extraction from frozen passages and point-in-time metric validation."""
import hashlib
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from .evidence import public_url, valid_date


AMOUNT = r'(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)'
NUMBER = r'(-?\d+(?:\.\d+)?)'
LABELS = {
    'revenue': '营业收入', 'net_profit_attributable': '归母净利润',
    'nim': '净息差', 'net_interest_spread': '净利息差', 'npl_ratio': '不良贷款率',
    'provision_coverage': '拨备覆盖率', 'loan_balance': '期末贷款余额',
    'deposit_balance': '期末存款余额', 'deposit_average': '存款平均余额',
    'roe': '净资产收益率', 'cet1_ratio': '核心一级资本充足率',
    'loan_growth': '贷款余额增速', 'manufacturing_loan_growth': '制造业贷款增速',
    'inclusive_loan_growth': '普惠贷款增速', 'tech_loan_growth': '科技创新贷款增速',
    'retail_npl_ratio': '个人贷款不良率', 'revenue_growth': '营业收入同比',
    'profit_growth': '归母净利润同比',
    'industry_nim': '行业净息差', 'industry_npl_ratio': '行业不良贷款率',
    'industry_provision_coverage': '行业拨备覆盖率', 'industry_aggregate': '行业总体指标',
    'close': '收盘价', 'pb': '市净率', 'pe_ttm': '市盈率（TTM）',
    'dividend_yield_ttm': '已派现股息率（TTM）', 'index_close': '指数收盘点位',
}
SCOPES = {'group': '合并集团', 'legal_entity': '法人或本公司', 'reported': '披露范围待确认',
          'commercial_banks': '商业银行总体', 'security': '证券市场', 'continuing_operations': '持续经营业务'}
PERIOD_CODES = {'年度': 'FY', '半年度': 'H1', '中期': 'H1',
                '第一季度': 'Q1', '第二季度': 'H1', '第三季度': 'Q3'}
PERIOD_END = {'FY': '12-31', 'Q1': '03-31', 'H1': '06-30', 'Q3': '09-30'}


def report_period(value):
    match = re.fullmatch(r'(20\d{2})年(.+)', value or '')
    return match[1] + PERIOD_CODES[match[2]] if match and match[2] in PERIOD_CODES else None


def end_date(period):
    return period if valid_date(period) else period[:4] + '-' + PERIOD_END[period[4:]]


def decimal_text(value):
    try:
        number = Decimal(str(value).replace(',', ''))
    except InvalidOperation:
        return None
    return format(number, 'f') if number.is_finite() and number.adjusted() < 30 else None


def metric(entity, key, value, unit, period, scope, evidence, *, definition=None, **fields):
    value = decimal_text(value)
    if value is None:
        return None
    identity = '|'.join([entity, key, period, scope, str(definition or key), evidence, value])
    return dict(id='m-' + hashlib.sha256(identity.encode()).hexdigest()[:16], entity=entity, key=key,
                value=value, unit=unit, period=period, period_end=end_date(period), scope=scope,
                definition=definition or key, evidence_id=evidence, **fields)


def eligible(record, sources, evidence, as_of):
    if not record or record['evidence_id'] not in evidence:
        return False
    reference = evidence[record['evidence_id']]
    source = sources.get(reference['source_id'], {})
    published, available = source.get('published_at'), source.get('available_at') or source.get('published_at')
    return bool(reference.get('locator') and public_url(source.get('url'))
                and valid_date(published) and valid_date(available)
                and record['period_end'] <= as_of and published <= as_of and available <= as_of)


def issuer_registry(sources):
    by_name = {}
    for source in sources.values():
        if source.get('issuer') and source.get('symbol'):
            symbol = source['symbol']
            market = 'HK' if symbol.endswith('.HK') else 'CN_A'
            by_name[source['issuer']] = f'{market}:{symbol}'
    return by_name


def extract_filing_rows(source, passage, *, banking):
    """Read explicit numeric disclosures. Ambiguous perimeters remain outside peer coverage."""
    period = report_period(source.get('period'))
    if source.get('kind') != 'filing' or not period or not source.get('entity'):
        return []
    original = passage['quote']
    compact = re.sub(r'\s+', '', original)
    prefix = passage['context'].split(original, 1)[0]
    around = passage['context']
    scope = ('group' if re.search('本集团|集团客户|合并利润表', compact)
             else 'legal_entity' if '本公司' in compact else 'reported')
    rows = []

    def add(key, value, unit='%', *, target=period, perimeter=scope, definition=None, factor=1):
        raw = decimal_text(value)
        if raw is None:
            return
        val = str(Decimal(raw) * Decimal(str(factor))) if factor != 1 else raw
        rows.append(metric(source['entity'], key, val, unit, target, perimeter, passage['id'],
                           definition=definition, original_value=raw,
                           measurement='stock' if key.endswith('balance') or key in ('npl_ratio','provision_coverage','cet1_ratio') else
                           'annual' if target.endswith('FY') else 'year_to_date',
                           period_start=None if key.endswith('balance') or key in ('npl_ratio','provision_coverage','cet1_ratio')
                           else target[:4]+'-01-01',
                           currency='CNY' if unit == '亿元' else None, method='reported'))

    for key, label in [('revenue', '营业收入'), ('net_profit_attributable', '归属于(?:本行|上市公司|母公司)股东(?:的)?净利润')]:
        # A complete clause must identify a whole-company perimeter or the filing's main financial section.
        match = re.search(r'(?:^|[，。；]|实现|本公司|本集团)' + label + r'(?:为)?' + AMOUNT + '亿元', compact)
        if match and not re.search('持续经营业务|零售金融业务|预计|假设|上年营业收入', compact):
            add(key, match[1], '亿元')
    if not banking:
        return rows
    group = 'group' if '本集团' in re.sub(r'\s+', '', prefix) else scope
    for label, key in [('净利息收益率','nim'), ('净息差','nim'), ('净利息差','net_interest_spread'),
                       ('净利差','net_interest_spread'), ('不良贷款率','npl_ratio'), ('拨备覆盖率','provision_coverage')]:
        # Annual summary tables either show three values or insert the disclosed change before the third.
        annual_layout = (period.endswith('FY') and (
            bool(re.search(r'(?:财务|盈利能力|资产质量)\s*(?:比率|指标)|本年末比\s*上年末增减', prefix))
            or bool(re.search(r'(?<!\d)' + str(int(period[:4])-1) + r'\s*年', prefix))))
        row = re.search(r'(?:^|\n)\s*'+label+r'\s*(?:[（(]\d+[）)]\s*)?'+NUMBER+r'\s+'+NUMBER+
                        r'\s+(?:(?:下降|上升|增加|减少)\s*[\d.]+\s*(?:个\s*百\s*分\s*点|BP)\s+)?'+NUMBER+
                        r'(?=\s*(?:\n|$))', original)
        if annual_layout and row:
            for age, value in enumerate(row.groups()):
                add(key, value, target=f'{int(period[:4])-age}FY', perimeter=group)
        else:
            literal = re.search(r'(?:^|[，。；]|本公司|本集团)' + label + r'(?:为)?' + NUMBER + '%', compact)
            if literal and not re.search('个人不良贷款|公司类不良贷款', compact):
                add(key, literal[1])
    for key, label in [('deposit_balance','(?:客户存款总额|各项存款余额|存款总额)'),
                       ('loan_balance','(?:贷款和垫款总额|贷款总额|各项贷款余额|集团客户贷款及垫款总额)')]:
        match = re.search(label + r'(?:达到|为)?' + AMOUNT + r'(万亿元|亿元)', compact)
        if match and re.search('期末|年末|季度末|各项|集团客户', compact):
            add(key, match[1], '亿元', factor=10000 if match[2] == '万亿元' else 1)
    average = re.fullmatch(r'存款\s+'+AMOUNT+r'\s+[\d,]+\s+[\d.]+\s+[\d,]+\s+[\d,]+\s+[\d.]+', original)
    if average and '生息资产' in around and '计息' in around:
        add('deposit_average', average[1], '亿元', perimeter='reported', factor='0.01')
    loan = re.search(r'贷款及垫款总额达到'+AMOUNT+r'万亿元，增长'+NUMBER+
                     r'%；.{0,50}制造业、普惠、科技创新领域的贷款分别增长'+NUMBER+'%、'+NUMBER+'%和'+NUMBER+'%', compact)
    if loan:
        for key, value in zip(('loan_growth','manufacturing_loan_growth','inclusive_loan_growth','tech_loan_growth'), loan.groups()[1:]):
            add(key, value)
    for key, pattern in [
        ('retail_npl_ratio', r'个人不良贷款[^。；]{0,60}，不良贷款率'+NUMBER+'%'),
        ('revenue_growth', r'实现营业收入'+AMOUNT+r'亿元，较上年同期增长'+NUMBER+'%'),
        ('profit_growth', r'实现归属于上市公司股东净利润'+AMOUNT+r'亿元，较上年同期增长'+NUMBER+'%'),
    ]:
        if match := re.search(pattern, compact):
            add(key, match.groups()[-1])
    if period.endswith('FY') and '人民币百万元' in re.sub(r'\s+', '', prefix) and '经营业绩' in prefix:
        if match := re.match(r'营业收入\s+'+AMOUNT+r'\s+', original):
            add('revenue', match[1], '亿元', factor='0.01')
    return rows


def consolidate(rows, sources, evidence, as_of):
    groups = defaultdict(list)
    for row in rows:
        if eligible(row, sources, evidence, as_of):
            key = tuple(row[k] for k in ('entity','key','period','scope','definition','unit'))
            groups[key].append(row)
    verified, conflicts = [], []
    for key, records in groups.items():
        explicit = [r for r in records if sources[evidence[r['evidence_id']]['source_id']].get('correction')]
        if explicit:
            latest = max(sources[evidence[r['evidence_id']]['source_id']]['published_at'] for r in explicit)
            records = [r for r in explicit if sources[evidence[r['evidence_id']]['source_id']]['published_at'] == latest]
        if len({Decimal(r['value']) for r in records}) != 1:
            conflicts.append(dict(zip(('entity','key','period','scope','definition','unit'), key),
                                  metric_ids=[r['id'] for r in records]))
            continue
        verified.append(records[0])
    return verified, conflicts


def difference(current, prior, *, formula, unit):
    if not current or not prior or current['unit'] != '%' or prior['unit'] != '%':
        return None
    scale = 100 if unit == 'BP' else 1
    result = (Decimal(current['value']) - Decimal(prior['value'])) * scale
    return dict(id=f"calc-{current['id']}-{prior['id']}", formula_id=formula, version=1,
                value=format(result.normalize(), 'f'), unit=unit,
                metric_ids=[current['id'], prior['id']],
                evidence_ids=list(dict.fromkeys([current['evidence_id'], prior['evidence_id']])))


def calculations(rows):
    by_key = {(r['entity'], r['period'], r['key'], r['scope'], r['definition']): r for r in rows}
    out = []
    for (entity, period, key, scope, definition), row in by_key.items():
        if key in ('nim','net_interest_spread') and period.endswith('FY'):
            prior = by_key.get((entity, f'{int(period[:4])-1}FY', key, scope, definition))
            out.append(difference(row, prior, formula='annual_percent_change_in_bp', unit='BP'))
        elif key in ('manufacturing_loan_growth','inclusive_loan_growth','tech_loan_growth','revenue_growth'):
            base = 'profit_growth' if key == 'revenue_growth' else 'loan_growth'
            prior = by_key.get((entity, period, base, scope, base))
            out.append(difference(row, prior, formula='same_period_growth_difference', unit='pp'))
    return [row for row in out if row]
