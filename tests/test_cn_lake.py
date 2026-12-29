"""Offline, synthetic inputs in disposable lakes only."""
import json
import os
from pathlib import Path

import pytest

from quantpilot.research.context import sha
from quantpilot.research.research_data import cn_data, ingest_lake

SYMBOL = '600519.SH'
START, END = '2025-12-22', '2025-12-24'


@pytest.fixture
def lake(tmp_path):
    worker = Path(os.environ.get('QUANTPILOT_CNE_PYTHON',
                                 '~/.local/share/quantpilot/cnequity-0.32.0/bin/python')).expanduser()
    if not worker.is_file() or not (worker.parent.parent / 'extensions/ducklake.duckdb_extension').is_file():
        pytest.skip("requires optional CNEquity worker")
    return tmp_path / 'lake'


def save(path, packet):
    path.write_text(json.dumps(packet), encoding='utf-8')
    return path


def prices(*days, amount=1000, close=10):
    return dict(query=dict(kind='bars', symbols=[SYMBOL], adjust='none', start=START, end=END),
                route=['ths'], status='partial', retrieved_at='2025-12-25T10:00:00+08:00',
                units=dict(prices='CNY', volume='shares', amount='CNY'),
                records=[dict(symbol=SYMBOL, trade_date=d, source='ths', open=10, high=11, low=9,
                              close=close, volume=100, amount=amount) for d in days])


def statement(tmp_path, published='2025-10-30', fetched='2025-10-31', **values):
    labels = dict(eps='基本每股收益', total_assets='资产总计', total_equity='所有者权益合计',
                  total_liabilities='负债合计', revenue='营业收入')
    quotes = {k: f'{labels[k]} {v} 元' + ('/股' if k == 'eps' else '') for k, v in values.items()}
    raw = ('600519 2025年第三季度报告 合并 年初至报告期末\n' + '\n'.join(quotes.values())).encode()
    (tmp_path / 'sample.txt').write_bytes(raw)
    digest = sha(raw)
    url = 'https://example.org/' + digest
    evidence, facts = [], []
    for k, v in values.items():
        evidence.append(dict(id=k, title='测试财报', publisher='测试', url=url, scope='合并', locator='p1',
                             quote=quotes[k], source_sha256=digest, retrieval_path='sample.txt',
                             published_at=published, retrieved_at=fetched+'T10:00:00+08:00',
                             period_start='2025-01-01', period_end='2025-09-30',
                             version_proof=dict(kind='archived_version', sha256=digest,
                                                available_at=published, source=url)))
        facts.append(dict(entity='CN_A:' + SYMBOL, key=k, unit='元/股' if k == 'eps' else '元',
                          currency='CNY', scope='group', definition='stock' if k.startswith('total') else 'year_to_date',
                          period='2025Q3', value=v, share_basis='basic', evidence_id=k))
    return dict(financial_records=facts, evidence=evidence)


def test_sparse_increment_and_replay(lake, tmp_path):
    def write(packet):
        return ingest_lake(save(tmp_path / 'prices.json', packet), lake)

    def read(**kwargs):
        return cn_data('bars', ['600519'], lake=lake, start=START, end=END, require_replayable=True, **kwargs)

    first = write(prices(START, END))
    assert first['written']
    old = read()
    assert old['missing_days'] == {SYMBOL: ['2025-12-23']}
    path = save(tmp_path / 'snapshot.json', old)
    assert write(prices(START, END))['status'] == 'unchanged'
    low = write(prices(START, amount=None))
    assert low['preserved_amount'] and low['revision_id'] == first['revision_id']
    conflict = write(prices(START, '2025-12-23', close=11))
    assert conflict['status'] == 'review_required' and not conflict['written']
    assert read() == old
    assert write(prices('2025-12-23', amount=None))['written']
    sparse = read()
    assert sparse['price_ready'] and not sparse['amount_ready']
    fill = prices('2025-12-23')
    assert write(fill)['status'] == 'review_required'
    fill['retrieved_at'] = '2025-12-25T11:00:00+08:00'
    assert write(fill)['written']
    assert read()['amount_ready']
    assert read(replay=path) == old
    (lake / 'inputs' / (first['input_sha256'] + '.json')).write_text('{}')
    with pytest.raises(ValueError, match='指纹'):
        read(replay=path)
    old['records'][0]['close'] = 8
    with pytest.raises(ValueError, match='快照'):
        read(replay=save(path, old))


def test_statement_versions(lake, tmp_path):
    def write(**kwargs):
        return ingest_lake(save(tmp_path / 'facts.json', statement(tmp_path, **kwargs)), lake)

    def read(as_of='2026-01-31', **kwargs):
        return cn_data('financials', ['600519'], lake=lake, as_of=as_of, **kwargs)

    assert write(eps='1.00', revenue='20')['written']
    old = read()
    assert old['status'] == 'complete' and len(old['financial_records']) == 2
    assert write(eps='1.00', revenue='20')['status'] == 'unchanged'
    assert write(eps='1.00', revenue='20', fetched='2025-11-01')['status'] == 'unchanged'
    assert write(eps='1.20')['written']
    conflict = read()
    assert conflict['status'] == 'review_required'
    assert [r['item_code'] for r in conflict['records']] == ['operate_income']
    assert sorted((r['value'], r['status']) for r in conflict['financial_records']) == [
        ('1.00', 'conflict'), ('1.20', 'conflict'), ('20', 'usable')]
    assert write(eps='1.40', published='2026-02-02', fetched='2026-02-03')['written']
    assert read()['status'] == 'review_required'
    corrected = read('2026-02-10')
    assert corrected['status'] == 'complete'
    assert read('2025-10-30')['status'] == 'no_results'
    if Path('quantpilot/research/security_research.py').is_file():
        assert valuation(old)['pe'] == '3E+1'
        assert valuation(conflict) is None
        assert valuation(corrected)['inputs']['earnings']['value'] == '1.40'
    assert read(replay=save(tmp_path / 'snapshot.json', old)) == old
    (lake / old['evidence'][0]['retrieval_path']).write_bytes(b'bad')
    with pytest.raises(ValueError, match='摘要'):
        read()


@pytest.mark.parametrize('equity,check,status', [(40,'passed','complete'), (50,'conflict','review_required'),
                                                (None,'incomplete','partial')])
def test_balance(lake, tmp_path, equity, check, status):
    values = dict(total_assets=100, total_liabilities=60)
    if equity:
        values['total_equity'] = equity
    ingest_lake(save(tmp_path / 'sheet.json', statement(tmp_path, **values)), lake)
    result = cn_data('financials', ['600519'], lake=lake, as_of='2026-01-31')
    assert result['balance_checks'][0]['status'] == check
    assert result['status'] == status
    assert all((r['status'] == 'usable') == (check == 'passed') for r in result['financial_records'])


def valuation(result):
    from datetime import datetime
    from quantpilot.research.financial_data_hub import filing_records
    from quantpilot.research.security_research import build_investment_universe

    cutoff = datetime.fromisoformat(result['query']['as_of'] + 'T23:59:59+08:00')
    evidence = {r['id']: r for r in result['evidence']}
    evidence['price'] = dict(id='price', claim_type='fact')
    facts = result['financial_records']
    rows = filing_records(facts, result['evidence'], cutoff)
    eps = next(r for r in facts if r['key'] == 'eps')
    revision = result['receipt']['dependencies']['financial_statement_items']['revision_id']
    assert all(r['revision_id'] and r['dataset_revision_id'] == revision for r in rows)
    price = dict(evidence_id='price', value='30', currency='CNY', share_basis='basic', date='2026-01-30')
    earnings = dict(evidence_id=eps['evidence_id'], value=eps['value'], period='2025Q3',
                    currency='CNY', share_basis='basic')
    item = dict(as_of=cutoff.isoformat(),
                instrument=dict(type='equity', code='600519', market='SH', name='模拟',
                                listing_status='active', evidence_ids=[eps['evidence_id']]),
                valuation=dict(method='reported_earnings_pe', price=price, earnings=earnings),
                risk_evidence_ids=[eps['evidence_id']], risks=['模拟'],
                exposure=dict(status='verified', evidence_ids=[eps['evidence_id']]),
                fundamental_evidence_ids=[eps['evidence_id']])
    result = build_investment_universe([item], {}, {}, list(evidence.values()), cutoff.isoformat(),
                                       direct=True, financial_records=rows)
    return result['records'][0]['valuation']


def test_reject_unproven_or_temporary_facts(tmp_path):
    folder = tmp_path / 'lake'
    for change, ref in [
        ({}, dict(original_retention='run_temporary')), ({}, dict(synthetic=True)),
        ({}, dict(retrieval_path='../sample.txt')), ({}, dict(version_proof={})),
        ({}, dict(period_end='2025-06-30')), ({}, dict(scope='母公司')),
        (dict(status='conflict'), {}), (dict(time_eligibility='unverified'), {}),
        (dict(key='revenue', unit='元'), {}), (dict(value=2), {}),
        (dict(entity='600518'), {}), (dict(currency='USD'), {}), (dict(share_basis='diluted'), {})
    ]:
        packet = statement(tmp_path, eps='1.00')
        packet['financial_records'][0].update(change)
        packet['evidence'][0].update(ref)
        with pytest.raises(ValueError):
            ingest_lake(save(tmp_path / 'input.json', packet), folder)
    assert not folder.exists()


def test_refuse_foreign_lake_and_bad_rows(tmp_path, lake):
    source = save(tmp_path / 'prices.json', prices(START))
    with pytest.raises(ValueError, match='专用湖'):
        ingest_lake(source, tmp_path)
    for packet in (prices(START, START), prices(START, amount=100000), prices(START, close=15),
                   prices(START) | dict(retrieved_at='2025-12-22T10:00:00+08:00')):
        with pytest.raises(ValueError):
            ingest_lake(save(source, packet), lake)
    assert not (lake / 'inputs').exists()


def test_annual_pdf_requires_current_column_exact_page_and_unit():
    from quantpilot.research.cn_lake import _annual_cell

    eps = ('[PDF page 7]\n主要会计数据和财务指标\n2025 年 2024 年 本年比上年增减 2023 年\n'
           '营业收入（元） 100 80 25% 60\n基本每股收益（元/\n股） 9.61 4.00 140% 2.00\n稀释每股收益（元/股） 9.57 3.89')
    quote = '基本每股收益（元/股）9.61'
    assert _annual_cell(eps, 'PDF p.7', 'eps', '2025FY', quote)[1] == '9.61'
    adjusted = eps.replace('营业收入', '调整前 调整后 调整后 调整前 调整后 营业收入')
    adjusted = adjusted.replace('9.61 4.00 140% 2.00', '9.61 4.00 2.86 236.01% 0.97 0.69')
    assert _annual_cell(adjusted, 'PDF p.7', 'eps', '2025FY', quote)
    assert not _annual_cell(adjusted.replace('9.61 ', ''), 'PDF p.7', 'eps', '2025FY', quote.replace('9.61', '4.00'))
    for bad in ('9.6', '4.00', '9.57'):
        assert not _annual_cell(eps, 'PDF p.7', 'eps', '2025FY', quote.replace('9.61', bad))
    for change in ('2024 年 2025 年', '2025 年 2023 年'):
        assert not _annual_cell(eps.replace('2025 年 2024 年', change), 'PDF p.7', 'eps', '2025FY', quote)
    assert not _annual_cell(eps, 'PDF p.8', 'eps', '2025FY', quote)
    assert not _annual_cell(eps, 'PDF p.7', 'eps', '2024FY', quote)
    sheet = ('[PDF page 9]\n1、合并资产负债表\n编制单位：样本公司\n2025年12月31日\n单位：元\n项目 期末余额 期初余额\n'
             '[PDF page 10]\n流动负债合计 50 45\n负债合计 1,000 900\n2、母公司资产负债表\n'
             '[PDF page 11]\n负债合计 800 790')
    args = ('PDF p.10', 'total_liabilities', '2025FY', '负债合计1,000')
    assert _annual_cell(sheet, *args)[1] == '1,000'
    for a, b in [('单位：元', '单位：万元'), ('期末余额 期初余额', '期初余额 期末余额'), ('合并', '母公司')]:
        assert not _annual_cell(sheet.replace(a, b), *args)
    assert not _annual_cell(sheet, 'PDF p.11', 'total_liabilities', '2025FY', '负债合计800')
