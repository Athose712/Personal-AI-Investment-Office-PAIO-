"""Extract comparable annual figures from frozen Chinese company filings."""
import re
from decimal import Decimal


AMOUNT = r'-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
YEAR = r'20\d{2}'
UNITS = {'元': 1, '千元': 1000, '万元': 10000, '百万元': 1000000, '亿元': 100000000}
TOTAL = {
    '营业收入': '营业收入', '营业收入合计': '营业收入',
    '归属于上市公司股东的净利润': '归母净利润', '归属于母公司股东的净利润': '归母净利润',
    '经营活动产生的现金流量净额': '经营活动现金流量净额',
    '经营活动现金流量净额': '经营活动现金流量净额',
}
QUARTER_HEADER = re.compile(r'分季度|第一季度|第二季度|第三季度|第四季度|调整前|调整后')
PERIOD_COLUMNS = re.compile(rf'({YEAR})\s*年\s+({YEAR})\s*年(?:\s|$)')
MONEY_UNIT = re.compile(r'单位\s*[：:]\s*(亿元|百万元|万元|千元|元)(?:\s*币种\s*[：:]\s*([^\s]+))?')
TOTAL_LABELS = '|'.join(r'\s*'.join(label) for label in TOTAL)
GROUP_ROW = re.compile(
    rf"^\s*({TOTAL_LABELS})\s*(?:[（(]\s*(亿元|百万元|万元|千元|元)\s*[）)])?\s+"
    rf"({AMOUNT})\s+(?:(?:{AMOUNT})%\s+)?({AMOUNT})(?![\d.,%])", re.M)
SEGMENT_HEADER = re.compile(
    r'(?:(分产品|分行业|分地区|分销售模式|分业务)\s+)?营业收入\s+营业成本\s+毛利率\s*'
    r'([（(]%[）)])?\s*营业收入\s*比')
SEGMENT_SECTION = re.compile(r'分地区|分销售模式|分产品|分行业|分业务|产销量情况|\[PDF page')
SEGMENT_ROW = re.compile(
    rf'^\s*([\u4e00-\u9fffA-Za-z0-9/（）()、及与· -]{{1,48}}?)\s+({AMOUNT})\s+({AMOUNT})\s+({AMOUNT}%?)\s+'
    rf'({AMOUNT}%?)\s+{AMOUNT}%?\s+((?:{AMOUNT})%|(?:增加|减少)\s*{AMOUNT}\s*个百分点)\s*$', re.M)


def annual_rows(source, passage):
    period = source.get('period') or ''
    if (not period.endswith('年年度') or source.get('kind') != 'filing'
            or not re.fullmatch(r'\d{6}',source.get('symbol') or '')):
        return []
    quote, context = passage['quote'], passage['context']
    prefix, _, _ = context.partition(quote)
    # Quote values must occur in the submitted passage. Context supplies the table headers.
    result = []
    year = int(period[:4])

    def number(raw):
        return Decimal(raw.replace(',',''))

    def add(name, scope, value, unit, row, year=year, dimension=None):
        result.append(dict(subject=source['issuer'], name=name, scope=scope,
            value=format(value.normalize(),'f'), unit=unit, currency='人民币' if unit=='亿元' else None,
            period=f'{year}年年度', source_id=source['id'], passage_id=passage['id'],
            status='literal', method='filing_table', row_quote=row.strip(), dimension=dimension))

    for row in GROUP_ROW.finditer(quote):
        lead = (prefix + quote[:row.start()])[-1300:]
        headers = list(PERIOD_COLUMNS.finditer(lead))
        if not headers or tuple(map(int,headers[-1].groups())) != (year,year-1):
            continue
        header = headers[-1]
        if QUARTER_HEADER.search(lead[header.end():]):
            continue
        scopes = list(re.finditer(r'主要会计数据|合并利润表|营业收入(?:构成|整体情况)|合并现金流量表|主要财务指标',lead[:header.start()]))
        # Cautions in a prior table cannot provide new columns for a subsequent table.
        if not scopes or scopes[-1][0]=='主要财务指标':
            continue
        units = list(MONEY_UNIT.finditer(lead))
        if units and units[-1][2] and not units[-1][2].startswith('人民币'):
            continue
        unit = row[2] or (units[-1][1] if units else '')
        if not unit:
            continue
        scope = '公司披露口径' if scopes[-1][0].startswith('营业收入') else '合并'
        factor = Decimal(UNITS[unit]) / UNITS['亿元']
        for index, raw in enumerate(row.groups()[2:]):
            add(TOTAL[re.sub(r'\s+','',row[1])],scope,number(raw)*factor,'亿元',row[0],year-index)
    for row in SEGMENT_ROW.finditer(quote):
        lead = (prefix+quote[:row.start()])[-1950:]
        headers = list(SEGMENT_HEADER.finditer(lead))
        if not headers:
            continue
        header = headers[-1]
        tail = lead[header.end():]
        sections = list(SEGMENT_SECTION.finditer(tail))
        if any(match[0] in ('产销量情况','[PDF page') for match in sections):
            continue
        dimension = sections[-1][0] if sections else header[1]
        if dimension in ('分地区','分销售模式'):
            continue
        units = list(MONEY_UNIT.finditer(lead[:header.start()]))
        if not units or units[-1][2] and not units[-1][2].startswith('人民币'):
            continue
        label,revenue,cost,margin,growth,change = row.groups()
        if not header[2] and not (margin.endswith('%') and growth.endswith('%')):
            continue
        growth = growth.removesuffix('%')
        revenue,cost,margin = map(number,(revenue,cost,margin.removesuffix('%')))
        if revenue <= 0 or abs((revenue-cost)*100/revenue-margin)>Decimal('0.02'):
            continue
        if label == '合计':
            continue
        # These exact aliases have the same literal business meaning.
        scope = re.sub(r'^锂(?:离子)?电池隔离?膜$', '锂电池隔膜', label.strip())
        amount = revenue * UNITS[units[-1][1]] / UNITS['亿元']
        delta = number(re.search(AMOUNT,change)[0]) * (-1 if change.startswith('减少') else 1)
        for name,value,unit in [('营业收入',amount,'亿元'),('毛利率',margin,'%'),
                                ('营业收入同比',number(growth),'%'),('毛利率同比变化',delta,'个百分点')]:
            add(name,scope,value,unit,row[0],dimension=dimension)
    return result
