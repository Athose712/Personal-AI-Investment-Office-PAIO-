import json
from urllib.parse import parse_qs, urlsplit

import pytest

from quantpilot.research import acquisition, industry_releases, estimate_history
from quantpilot.research import research_data as tools

CUTOFF = '2026-12-15T15:00:00+08:00'
NBS = 'https://www.stats.gov.cn/sj/zxfb/202601/t20260119_1962329.html'
SH = 'https://yjj.sh.gov.cn/zx-ylqx/20260109/2393569aacca402e857a325a5ffdba82.html'


@pytest.mark.parametrize('symbol, raw, shares, unit', [
    ('600519', '29174.00', 2917400, 'shares (source lots × 100)'),
    ('000001', '1.15', 115, 'shares (source lots × 100)'),
    ('688111', '6744359.00', 6744359, 'shares (source shares)'),
    ('689009', '101', 101, 'shares (source shares)'),
])
def test_tencent_daily_volume(monkeypatch, tmp_path, symbol, raw, shares, unit):
    day = '2026-12-21'
    code = ('sh' if symbol.startswith('6') else 'sz') + symbol
    rows = [[day, '209.24', '218.52', '219.88', '207.77', raw, {}, '1.45', '145655.20', '']]
    monkeypatch.setattr(acquisition, 'request_json', lambda *_: {'data': {code: {'qfqday': rows}}})
    result = acquisition.download_bars(symbol, day, day, 'qfq', ['qq.com'], tmp_path)
    assert result['latest_bar']['volume'] == shares and result['units']['volume'] == unit
    assert 'amount' not in result['latest_bar']
    assert json.loads((tmp_path / (result['snapshot_id'] + '.json')).read_text()) == [result['latest_bar']]


def test_snapshot_checks_metadata_even_with_valid_hash(tmp_path):
    from quantpilot.research.context import content_hash

    day = '2026-12-21'
    rows = [dict(symbol='688111', date=day, volume=6744359)]
    path = tmp_path / 'bars.json'
    path.write_text(json.dumps(rows))
    item = dict(snapshot=path, sha256=content_hash(rows), symbol='688111', adjust='none')
    with pytest.raises(ValueError, match='股票'):
        acquisition.read_bar_snapshot(dict(item, symbol='600519'))
    with pytest.raises(ValueError, match='日期'):
        acquisition.read_bar_snapshot(dict(item, requested_end='2026-12-20'))
    with pytest.raises(ValueError, match='校验失败'):
        acquisition.read_bar_snapshot(dict(item, requested_start='2026-12-20'), unadjusted=('688111', day, day))
    with pytest.raises(ValueError, match='单位'):
        acquisition.read_bar_snapshot(dict(item, units={'volume': 'shares (source lots × 100)'}))


@pytest.mark.parametrize('symbol, raw', [('688111', '1.5'), ('600519', '0.001'), ('600519', '1e308')])
def test_tencent_rejects_invalid_share_count(symbol, raw):
    day = '2026-12-21'
    with pytest.raises(ValueError):
        acquisition.parse_bars([[day, 10, 11, 12, 9, raw]], symbol, day, day)


def test_catalogue_reuses_directory_within_batch(monkeypatch, tmp_path):
    from quantpilot.research import network, source_cache

    requests = []

    def fetch(parsed, ip, form):
        requests.append(form)
        if not form:
            return dict(stockList=[dict(code='300308', orgId='org')])
        return dict(totalAnnouncement=0, announcements=[])

    monkeypatch.setattr(network, 'resolve_public', lambda url, domains: (urlsplit(url), 'unused'))
    monkeypatch.setattr(network, '_request_json', fetch)
    for _ in range(2):
        result = tools.search_filings(['300308'], '2025-01-01', CUTOFF, '报告', 2)
        assert result['status'] == 'catalogue_checked' and result['queries_used'] == 2
    assert requests.count(None) == 2 and len(requests) == 6
    with source_cache.source_cache_scope(tmp_path):
        tools.search_filings(['300308'], '2025-01-01', CUTOFF, '报告', 2)
    stats = json.loads((tmp_path / 'source_cache.json').read_text())
    assert stats['structured_public_document']['hits'] == 1


def test_catalogue_windows_pages_budget_and_versions(monkeypatch):
    calls = []

    def request(url, domains, form=None):
        if not form:
            return dict(stockList=[dict(code=s, orgId='org') for s in ('300308', '300502')])
        calls.append(form)
        symbol = form['stock'][:6]
        if symbol == '300502' or form['seDate'].startswith('2025'):
            return dict(announcements=[], totalAnnouncement=0)
        rows = [dict(secCode=symbol, announcementTime=1775001600000,
                     adjunctUrl=f'finalpage/2026-04-01/{i}.PDF', announcementTitle=title)
                for i, title in enumerate(('2025年年度报告', '2025年年度报告（更正后）', '2025年年度报告摘要'))]
        return dict(totalAnnouncement=21, announcements=rows[:1] if form['pageNum'] == '1' else rows)

    monkeypatch.setattr(acquisition, 'request_json', request)
    args = (['300308', '300502'], '2025-08-01', CUTOFF, '年度报告')
    with pytest.raises(ValueError):
        tools.search_filings(*args, 3)
    assert not calls
    result = tools.search_filings(*args, 4)
    assert result['status'] == 'partial' and result['pending'][0]['page'] == 2
    assert [q['seDate'] for q in calls] == ['2026-01-01~2026-12-15']*2 + ['2025-08-01~2025-12-31']*2
    result = tools.search_filings(*args, 5)
    assert calls[-1]['pageNum'] == '2' and result['queries_used'] == 5
    assert len(result['records']) == 3 and result['records'][1]['revision_hint']
    assert len(result['versions']['300308:2025年年度报告']) == 2
    assert not result['pending']
    assert result['status'] == 'partial' and result['calls'][0]['coverage_unknown']
    assert result['calls'][0]['received'] == 1 and result['calls'][-1]['received'] == 3


@pytest.mark.parametrize('rows', [[], [None], [{}], 'invalid', None])
def test_catalogue_bad_page_is_interrupted(monkeypatch, rows):
    def request(url, domains, form=None):
        if not form:
            return dict(stockList=[dict(code='300308', orgId='org')])
        return dict(totalAnnouncement=1, announcements=rows)

    monkeypatch.setattr(acquisition, 'request_json', request)
    result = tools.search_filings(['300308'], '2026-01-01', CUTOFF, '报告', 1)
    assert result['status'] == 'interrupted' and result['queries_used'] == 1
    assert 'error' in result['calls'][0]


@pytest.mark.parametrize('total, status', [(3, 'catalogue_checked'), (4, 'partial'), (2, 'partial'), (-1, 'partial')])
def test_catalogue_counts_raw_rows_before_filtering(monkeypatch, total, status):
    def request(url, domains, form=None):
        if not form:
            return dict(stockList=[dict(code='300308', orgId='org')])
        row = dict(secCode='300308', announcementTime=1775001600000,
                   adjunctUrl='finalpage/2026-04-01/1.PDF', announcementTitle='2025年年度报告')
        return dict(totalAnnouncement=total, announcements=[
            row, dict(row, secCode='300502'), dict(row, adjunctUrl='image.jpg')])

    monkeypatch.setattr(acquisition, 'request_json', request)
    result = tools.search_filings(['300308'], '2026-01-01', CUTOFF, '报告', 1)
    assert result['status'] == status and len(result['records']) == 1
    assert result['calls'][0]['total'] == total
    if status == 'partial':
        assert result['calls'][0]['coverage_unknown']
        # The watchlist also treats a numeric total <= limit as complete.
        direct = acquisition.find_filings('300308', '2026-01-01', '2026-12-15', '报告', ['cninfo.com.cn'])
        assert direct['total'] is None


@pytest.mark.parametrize('last_id, total', [(0, 21), (20, 22)])
def test_catalogue_page_overlap_or_total_change(monkeypatch, last_id, total):
    def request(url, domains, form=None):
        if not form:
            return dict(stockList=[dict(code='300308', orgId='org')])
        first = form['pageNum'] == '1'
        ids = range(20) if first else range(last_id, last_id + total - 20)
        rows = [dict(secCode='300308', announcementTime=1775001600000,
                     adjunctUrl=f'finalpage/2026-04-01/{i}.PDF', announcementTitle='公告') for i in ids]
        return dict(totalAnnouncement=21 if first else total, announcements=rows)

    monkeypatch.setattr(acquisition, 'request_json', request)
    result = tools.search_filings(['300308'], '2026-01-01', CUTOFF, '报告', 2)
    assert result['status'] == 'partial' and result['calls'][-1]['coverage_unknown']
    assert len(result['records']) == (20 if last_id == 0 else 22)


def test_interrupted_queries_count(monkeypatch):
    def failed(*args, **kwargs):
        raise ValueError('限流')
    monkeypatch.setattr(acquisition, 'request_json', failed)
    r = tools.search_filings(['300308', '300502'], '2026-01-01', CUTOFF, '报告', 5)
    assert r['queries_used'] == 1 and r['status'] == 'interrupted' and len(r['pending']) == 1


def test_tables_rolled_header_and_totals(tmp_path):
    source = tmp_path / 'annual.txt'
    source.write_text('''[PDF page 3]
单位：万元
营业收入 营业成本 毛利率 营业收入比上年
[PDF page 4]
年报
分产品
检测设
备 100 70 30% 1% 1% 1%
错误值 100 50 60%
分地区
华南 100 70 30%
前五名供应商合计采购金额（元）99
序号 供应商名称 采购额（元） 占年度采购总额比例
1 供应商 A 60 30%
[PDF page 5]
某公司2025年年度报告全文
5
2 供应商 B 40 20%
合计 -- 100 50%
序号 客户名称 销售额（万元） 占年度销售总额比例
1 客户 A 100 40%
合计 -- 100 40%''', encoding='utf-8')
    result = tools.extract_tables(source)
    assert [r['name'] for r in result['records']] == ['检测设备', '供应商 A', '供应商 B', '客户 A']
    assert result['records'][0]['unit'] == '万元' and result['records'][0]['gross_margin_pct'] == '30'
    assert result['records'][2]['page'] == 5 and result['records'][2]['header_page'] == 4
    assert len(result['issues']) == 2 and result['status'] == 'review_required'
    issue = result['issues'][-1]
    assert issue['detail_sum'] == issue['total'] == '100' and issue['page'] == 5
    assert issue['summary'] == dict(amount='99', page=4, quote='前五名供应商合计采购金额（元）99')
    with pytest.raises(ValueError):
        tools.extract_tables(source, 'wrong')


@pytest.mark.parametrize('boundary', [
    '', '单位：万元', '[PDF page 5]', '分产品',
    '营业收入 营业成本 毛利率 营业收入比上年',
])
def test_tables_incomplete_party_list(tmp_path, boundary):
    source = tmp_path / 'annual.txt'
    source.write_text('''[PDF page 3]
序号 供应商名称 采购额（元） 占年度采购总额比例
1 A 60 30%
[PDF page 4]
''' + boundary, encoding='utf-8')
    result = tools.extract_tables(source)
    assert result['status'] == 'review_required'
    assert [r['name'] for r in result['records']] == ['A']
    assert result['issues'] == [dict(page=4, section='供应商', reason='名单缺少合计')]


def test_tables_next_header_preserves_incomplete_list_and_valid_continuation(tmp_path):
    source = tmp_path / 'annual.txt'
    source.write_text('''[PDF page 3]
序号 客户名称 销售额（万元） 占年度销售总额比例
1 A 10 20%
序号 供应商名称 采购额（元） 占年度采购总额比例
1 B 60 30%
[PDF page 4]
某公司2025年年度报告全文
4
2 C 40 20%
合计 -- 100 50%''', encoding='utf-8')
    result = tools.extract_tables(source)
    assert result['status'] == 'review_required'
    assert result['issues'] == [dict(page=3, section='客户', reason='名单缺少合计')]
    assert [(r['name'], r['unit']) for r in result['records']] == [('A', '万元'), ('B', '元'), ('C', '元')]


def test_production_repeated_layout_and_time(monkeypatch):
    head = '<meta name="PubDate" content="2026/01/19 10:00"><meta name="ArticleTitle" content="2025年12月份规模以上工业增加值">'
    table = '''<table><tr><td>指标</td><td>12月</td><td>1—12月</td></tr>
    <tr><td>绝对量</td><td>同比增长（%）</td><td>绝对量</td><td>同比增长（%）</td></tr>
    <tr><td>工业机器人（套）</td><td>12</td><td>-3.1</td><td>120</td><td>1</td></tr></table>'''
    monkeypatch.setattr(industry_releases, 'request_bytes', lambda *a, **kw: (head + 2*table).encode())
    r = tools.industry_release(NBS, CUTOFF)
    assert len(r['records']) == 1 and r['records'][0]['ytd'] == '120' and '集成电路' in r['missing']
    with pytest.raises(ValueError, match='截止'):
        tools.industry_release(NBS, '2026-01-19T10:00:30+08:00')
    with pytest.raises(ValueError, match='仅支持'):
        tools.industry_release(NBS + '?a=1', CUTOFF)
    monkeypatch.setattr(industry_releases, 'request_bytes', lambda *a, **kw: (head + table + table.replace('120','121')).encode())
    with pytest.raises(ValueError, match='冲突'):
        tools.industry_release(NBS, CUTOFF)


def test_device_count(monkeypatch):
    body = '''通告2026-01-09来源：市药监局
    2025年12月，上海市药品监督管理局共批准首次注册医疗器械产品1项
    <table><tr><td>1</td><td>样本</td><td>甲</td><td>沪械注准20252140498</td></tr></table>'''
    monkeypatch.setattr(industry_releases, 'request_bytes', lambda *a, **kw: body.encode())
    r = tools.industry_release(SH, CUTOFF)
    assert r['records'][0]['registrant'] == '甲'
    body = body.replace('1项', '2项')
    with pytest.raises(ValueError, match='总数'):
        tools.industry_release(SH, CUTOFF)


def test_historical_eps_year_anchor_and_surprise(monkeypatch):
    def fetch(url, host):
        params = parse_qs(urlsplit(url).query)
        assert params['endTime'] == ['2026-02-28']
        page = int(params['pageNo'][0])
        def row(day, org, eps):
            return dict(stockCode='600519', infoCode=day+org, orgCode=org, publishDate=day + ' 00:00:00.000',
                        predictLastYearEps=eps, predictThisYearEps='100')
        rows = [row('2025-12-20','a','2'),row('2025-12-15','b','4')] if page == 1 else [row('2025-10-01','a','1')]
        return json.dumps(dict(pageNo=page, TotalPage=2, currentYear=2026, data=rows)).encode()
    monkeypatch.setattr(estimate_history, 'request_bytes', fetch)
    pages = [tools.get_estimate_history('600519', 2025, '2025-09-01', '2026-03-01T01:00:00+08:00', p) for p in (1, 2)]
    actual = dict(symbol='600519', year=2025, unit='CNY/share', eps='3.3', published_at='2026-03-01',
                  comparable=True, evidence_id='E1', data_cutoff=CUTOFF)
    r = tools.earnings_surprise(pages, actual)
    assert r['broker_count'] == 2 and r['sample_mean_eps'] == '3' and r['surprise_pct'] == '10.0'
    assert r['revisions'][0]['delta_eps'] == '1'
    for patch in [dict(comparable=False), dict(published_at='2026-02-28'), dict(year=2024),
                  dict(data_cutoff='2026-03-01T12:00:00+08:00')]:
        with pytest.raises(ValueError):
            tools.earnings_surprise(pages, actual | patch)
    with pytest.raises(ValueError):
        tools.earnings_surprise(pages[:1], actual)
    with pytest.raises(ValueError):
        tools.get_estimate_history('600519', 2023, '2025-09-01', '2026-03-01T01:00:00+08:00')


@pytest.mark.parametrize('total', [0, 1])
def test_estimate_history_empty_first_page(monkeypatch, total):
    raw = json.dumps(dict(pageNo=1, TotalPage=total, currentYear=2026, data=[])).encode()
    monkeypatch.setattr(estimate_history, 'request_bytes', lambda *a, **kw: raw)
    result = tools.get_estimate_history('600519', 2025, '2025-09-01', '2026-03-01T01:00:00+08:00')
    assert result['status'] == 'no_results' and result['records'] == [] and result['pages'] == total


@pytest.mark.parametrize('page, returned, total, has_row', [
    (1, True, 1, False), (1, 1.0, 1, True), (1, 1, True, False), (1, 2, 2, True),
    (1, 1, 0, True), (2, 2, 1, True), (2, 2, 1, False),
    (1, 1, 2, False), (2, 2, 2, False),
])
def test_estimate_history_rejects_inconsistent_pages(monkeypatch, page, returned, total, has_row):
    row = dict(stockCode='600519', infoCode='r', orgCode='a', publishDate='2025-12-20', predictLastYearEps='2')
    raw = json.dumps(dict(pageNo=returned, TotalPage=total, currentYear=2026, data=[row] if has_row else [])).encode()
    monkeypatch.setattr(estimate_history, 'request_bytes', lambda *a, **kw: raw)
    with pytest.raises(ValueError, match='页码'):
        tools.get_estimate_history('600519', 2025, '2025-09-01', '2026-03-01T01:00:00+08:00', page)
