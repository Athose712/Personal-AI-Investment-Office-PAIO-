"""Read one dated official industrial production or Shanghai device registration release."""
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .investment_providers import request_bytes
from .context import sha
from .evidence import MARKET_TZ, timestamp

PRODUCTS = {'集成电路': '亿块', '工业机器人': '套', '服务机器人': '套',
            '新能源汽车': '万辆', '太阳能电池（光伏电池）': '万千瓦'}


def _rows(doc):
    for index, tr in enumerate(doc.select('tr'), 1):
        yield index, [re.sub(r'\s+', '', cell.get_text()) for cell in tr.find_all(['td', 'th'])]


def _production(doc):
    title, date = doc.select_one('meta[name="ArticleTitle"]'), doc.select_one('meta[name="PubDate"]')
    match = re.match(r'^(20[0-9]{2})年([1-9]|1[012])月份?规模以上工业增加值', title.get('content', '') if title else '')
    if not match or not date:
        raise ValueError('需要统计局单月规模以上工业增加值原文')
    published = datetime.strptime(date.get('content', '').strip(), '%Y/%m/%d %H:%M').replace(tzinfo=MARKET_TZ)
    records = []
    seen = {}
    month = int(match[2])
    labels = {f'{name}（{unit}）': name for name, unit in PRODUCTS.items()}
    for table in doc.select('table'):
        rows = list(_rows(table))
        if len(rows) < 3 or rows[0][1] != ['指标', f'{month}月', f'1—{month}月']:
            continue
        if rows[1][1] != ['绝对量', '同比增长（%）'] * 2:
            raise ValueError('产量表列顺序不符')
        for index, cells in rows[2:]:
            name = labels.get(cells[0].removeprefix('其中：')) if cells else None
            if not name:
                continue
            if len(cells) != 5 or not all(re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', v) for v in cells[1:]):
                raise ValueError('产量表列数或数值异常')
            if name in seen:
                if seen[name] != cells[1:]:
                    raise ValueError('同一产品重复表格数值冲突')
                continue
            seen[name] = cells[1:]
            records.append(dict(product=name, unit=PRODUCTS[name], monthly=cells[1], monthly_yoy_pct=cells[2],
                                ytd=cells[3], ytd_yoy_pct=cells[4], table_row=index))
    if not records:
        raise ValueError('未识别产量表')
    return dict(scope='全国规模以上工业', period=f'{match[1]}-{int(match[2]):02}',
                missing=sorted(set(PRODUCTS) - {r['product'] for r in records}),
                published_at=published.isoformat(), records=records), published + timedelta(minutes=1)


def _devices(doc):
    body = re.sub(r'\s+', '', doc.get_text())
    notice = re.search(r'通告(20[0-9]{2}-[0-9]{2}-[0-9]{2})来源', body)
    count = re.search(r'(20[0-9]{2})年([1-9]|1[012])月，上海市药品监督管理局共批准首次注册医疗器械产品([0-9]+)项', body)
    if not notice or not count:
        raise ValueError('需要上海市药监局首次注册月度通告及目录')
    records = []
    for index, cells in _rows(doc):
        if len(cells) == 4 and cells[0].isdigit() and re.fullmatch(r'沪械注准[0-9]{11}', cells[3]):
            if int(cells[0]) != len(records) + 1 or not cells[1] or not cells[2]:
                raise ValueError('注册目录缺行或缺少产品、注册人')
            records.append(dict(product=cells[1], registrant=cells[2], certificate=cells[3], table_row=index))
    if not records or len({r['certificate'] for r in records}) != len(records) or len(records) != int(count[3]):
        raise ValueError('注册证重复或目录与通告总数不符')
    return dict(scope='上海市药监局首次注册', period=f'{count[1]}-{int(count[2]):02}',
                published_at=notice[1], records=records), timestamp(notice[1], '公告日期', date_only=True)


def industry_release(url, cutoff):
    end = timestamp(cutoff, '研究截止')
    if re.fullmatch(r'https://www\.stats\.gov\.cn/sj/(?:zxfb|zxfbhjd)/[0-9]{6}/t[0-9]{8}_[0-9]+\.html', url):
        parse = _production
    elif re.fullmatch(r'https://yjj\.sh\.gov\.cn/zx-ylqx/[0-9]{8}/[0-9a-f]{32}\.html', url):
        parse = _devices
    else:
        raise ValueError('仅支持统计局月报或上海市药监局医疗器械定日原文')
    raw = request_bytes(url, host=urlsplit(url).hostname, accept='text/html', timeout=25)
    result, available = parse(BeautifulSoup(raw.decode('utf-8-sig'), 'html.parser'))
    if available > end or result['period'] > available.strftime('%Y-%m'):
        raise ValueError('公告或统计期间超出截止范围')
    retrieved = datetime.now(MARKET_TZ)
    return dict(result, source_url=url, source_sha256=sha(raw), retrieved_at=retrieved.isoformat(),
                data_cutoff=cutoff, time_eligibility='unverified' if retrieved > end else 'eligible')
