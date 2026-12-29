"""Frozen raw quotes, causal corporate-action price index and dated execution assumptions."""
import json
import re
import socket
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import numpy as np
import pandas as pd

from .context import atomic_json, digest as sha
from .evidence import check_date, today

PRICES=('open','high','low','close')
ADJUST='causal_price_index'
POLICY='baostock_causal_open_v1'
RULE_SOURCES=[
    'https://www.baostock.com/helpdocs/pdf/BaoStock复权因子简介.pdf',
    'https://www.szse.cn/aboutus/trends/news/t20200821_580924.html',
    'https://www.szse.cn/www/investor/knowledge/stock/deal/t20210127_584469.html',
    'https://investor.szse.cn/lawrules/rule/trade/t20260424_620190.html',
    'https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20260424_10816474.shtml',
]
WARNINGS=[
    '供应商历史快照非PIT认证；固定股票池选择偏差保留。',
    '研究价格为从首日原价起算的涨跌幅复权指数，不是实际股息/配股现金流或账户财富；不宣称真实投资收益。',
    '涨跌停价按日期规则、历史ST和除权参考前收推导，非交易所逐笔成交记录；超出规则边界拒绝通过。',
    '上市不足30自然日不买；ST不新买；开盘涨停不买，跌停不卖，停牌不成交。买入失败保留该权重现金；到期卖出受阻则顺延，期末未平仓按末日收盘价估值。',
    '开盘非涨跌停成交仍是研究假设，不含盘口队列、成交容量、佣金最低额及整手约束。',
]


def price_limits(symbol, day, preclose, is_st):
    """Ordinary mature A shares only; exceptional/no-limit sessions fail panel validation."""
    if not re.fullmatch(r'(?:60|68|00|30)\d{4}',symbol):raise ValueError('不支持的证券板块')
    check_date(day)
    if day<'2020-01-01' or is_st not in (0,1) or not np.isfinite(float(preclose)) or float(preclose)<=0:
        raise ValueError('涨跌停参考数据非法或早于规则覆盖期')
    rate=Decimal('.10')
    if symbol.startswith('68') or symbol.startswith('30') and day>='2020-08-24':rate=Decimal('.20')
    elif is_st and day<'2026-07-06':rate=Decimal('.05')
    reference=Decimal(str(preclose));tick=Decimal('.01')
    return tuple(float((reference*(1+sign*rate)).quantize(tick,rounding=ROUND_HALF_UP)) for sign in (1,-1))


def normalize_symbol(symbol, raw, adjusted, factors, basic, calendar):
    code=('sh.' if symbol.startswith('6') else 'sz.')+symbol
    if len(basic)!=1 or basic[0]['code']!=code or basic[0]['type']!='1':raise ValueError('证券身份不匹配')
    ipo=check_date(basic[0]['ipoDate'])
    frame=pd.DataFrame(raw);remote=pd.DataFrame(adjusted);events=pd.DataFrame(factors)
    for data,flag in ((frame,'3'),(remote,'2')):
        if data.empty or set(data.code)!={code} or set(data.adjustflag)!={flag}:raise ValueError('证券或复权口径不匹配')
        if data.date.duplicated().any() or set(data.date)!=set(calendar):raise ValueError('行情日期与交易日历不完整对齐')
    if events.empty or set(events.code)!={code} or events.dividOperateDate.duplicated().any():raise ValueError('复权因子缺失或重复')
    frame=frame.sort_values('date').reset_index(drop=True)
    remote=remote.set_index('date').loc[frame.date]
    events=events.sort_values('dividOperateDate')
    # A source-confirmed full-day suspension has no executed volume; preserve this normalization explicitly.
    frame['suspended_volume_normalized']=(frame.volume=='')&(frame.tradestatus=='0')
    frame.loc[frame.suspended_volume_normalized,'volume']='0'
    for col in (*PRICES,'preclose','volume','tradestatus','isST'):
        frame[col]=pd.to_numeric(frame[col],errors='raise')
        if not np.isfinite(frame[col]).all():raise ValueError('原始字段非有限：'+col)
    if not frame.tradestatus.isin([0,1]).all() or not frame.isST.isin([0,1]).all():raise ValueError('历史交易/ST状态缺失')
    if (frame[list(PRICES)+['preclose']]<=0).any().any() or (frame.volume<0).any():raise ValueError('原始价格/成交量非法')
    if ((frame.tradestatus==1)&(frame.volume<=0)).any():raise ValueError('交易状态与零成交量冲突')
    if ((frame.tradestatus==0)&(frame.volume!=0)).any():raise ValueError('停牌状态与成交量冲突')
    if (frame.high<frame[['open','low','close']].max(axis=1)).any() or (frame.low>frame[['open','high','close']].min(axis=1)).any():raise ValueError('原始OHLC非法')
    frame['date']=pd.to_datetime(frame.date);events['dividOperateDate']=pd.to_datetime(events.dividOperateDate)
    events['foreAdjustFactor']=pd.to_numeric(events.foreAdjustFactor,errors='raise')
    if not np.isfinite(events.foreAdjustFactor).all() or (events.foreAdjustFactor<=0).any():raise ValueError('复权因子非法')
    frame=pd.merge_asof(frame,events[['dividOperateDate','foreAdjustFactor']],left_on='date',right_on='dividOperateDate',direction='backward')
    if frame.foreAdjustFactor.isna().any():raise ValueError('缺少区间开始前已生效的复权因子')
    # Historical vendor back factors contain discontinuities; build a causal index from ex-right references.
    change=(frame.close.shift(1)/frame.preclose).fillna(1)
    # Factors are published to six decimals: compare ratios using their actual rounding interval.
    lo=(frame.foreAdjustFactor-.0000005)/(frame.foreAdjustFactor.shift(1)+.0000005)
    hi=(frame.foreAdjustFactor+.0000005)/(frame.foreAdjustFactor.shift(1)-.0000005)
    if ((change.iloc[1:]<lo.iloc[1:]-1e-8)|(change.iloc[1:]>hi.iloc[1:]+1e-8)).any():
        raise ValueError('前复权事件与除权参考前收不一致')
    frame['adjust_factor']=change.cumprod()
    for col in PRICES:
        frame['raw_'+col]=frame[col]
        observed=pd.to_numeric(remote[col],errors='raise').to_numpy()
        expected=frame[col]*frame.foreAdjustFactor
        tolerance=frame[col]*.0000005+.0001
        if not np.isfinite(observed).all() or (abs(expected-observed)>tolerance).any():
            raise ValueError('原价×有效因子与供应商前复权价格不一致：'+col)
        frame[col]=frame[col]*frame.adjust_factor
    frame['symbol']=symbol;frame['is_st']=frame.pop('isST').astype(bool)
    frame['is_new']=(frame.date-pd.Timestamp(ipo)).dt.days<30
    if (frame.date<pd.Timestamp(ipo)).any():raise ValueError('行情早于上市日期')
    bounds=[price_limits(symbol,str(r.date.date()),r.preclose,int(r.is_st)) for r in frame.itertuples()]
    frame['limit_up'],frame['limit_down']=zip(*bounds)
    outside=(frame.raw_high>frame.limit_up+.011)|(frame.raw_low<frame.limit_down-.011)
    if outside.any():raise ValueError('行情超出支持的涨跌停规则，须核验特殊交易日：'+','.join(frame.loc[outside,'date'].dt.strftime('%Y-%m-%d')[:8]))
    frame['signal_eligible']=~frame.is_st&~frame.is_new
    frame['open_buy_allowed']=(frame.tradestatus==1)&frame.signal_eligible&(frame.raw_open<frame.limit_up-.00001)
    frame['open_sell_allowed']=(frame.tradestatus==1)&(frame.raw_open>frame.limit_down+.00001)
    frame['price_mode']=ADJUST;frame['execution_policy']=POLICY
    return frame.drop(columns=['code','adjustflag']).rename(columns={'dividOperateDate':'factor_effective_date'})


def build_bundle(symbols,start,end,outdir):
    """Fixed-provider acquisition; no model URLs or credentials, immutable cached responses."""
    import baostock as bs
    if not 1<=len(symbols)<=40 or len(set(symbols))!=len(symbols):raise ValueError('数据池须为1–40只且不重复')
    for symbol in symbols:
        if not re.fullmatch(r'(?:60|68|00|30)\d{4}',symbol):raise ValueError('证券代码非法')
    if not '2020-01-01'<=check_date(start)<check_date(end)<=today():raise ValueError('数据区间非法')
    out=Path(outdir);out.mkdir(parents=True,exist_ok=True)
    snapshots=out/'sources';snapshots.mkdir(exist_ok=True)
    sources={};issues=[];frames=[]
    def fetch(name,params,query):
        path=snapshots/(name+'.json')
        if path.exists():
            cached=json.loads(path.read_text())
            if cached['request']!=params:raise ValueError('缓存查询条件不一致')
        else:
            rs=query();rows=[]
            while rs.error_code=='0' and rs.next():
                row=rs.get_row_data()
                if len(row)!=len(rs.fields) or len(rows)>=6000:raise ValueError('数据响应字段或行数越界')
                rows.append(dict(zip(rs.fields,row)))
            if rs.error_code!='0':raise RuntimeError('BaoStock query failed: '+rs.error_code)
            cached={'request':params,'retrieved_at':today(),'rows':rows}
            atomic_json(path,cached)
        sources[str(path.relative_to(out))]=sha(path)
        return cached['rows']
    previous_timeout=socket.getdefaulttimeout();socket.setdefaulttimeout(30)
    try:
        login=bs.login()
        if login.error_code!='0':raise RuntimeError('BaoStock public login failed: '+login.error_code)
        days=fetch('calendar',dict(start=start,end=end),lambda:bs.query_trade_dates(start_date=start,end_date=end))
        calendar=[r['calendar_date'] for r in days if r['is_trading_day']=='1']
        if not calendar or calendar!=sorted(set(calendar)):raise ValueError('交易日历非法')
        for symbol in symbols:
            code=('sh.' if symbol.startswith('6') else 'sz.')+symbol
            try:
                basic=fetch(symbol+'_basic',dict(code=code),lambda:bs.query_stock_basic(code=code))
                factors=fetch(symbol+'_factors',dict(code=code,start='1990-01-01',end=end),lambda:bs.query_adjust_factor(code,start_date='1990-01-01',end_date=end))
                panels=[]
                for flag in ('3','2'):
                    fields='date,code,open,high,low,close,preclose,volume,adjustflag,tradestatus,isST'
                    panels.append(fetch(symbol+'_'+flag,dict(code=code,start=start,end=end,fields=fields,adjustflag=flag),
                        lambda:bs.query_history_k_data_plus(code,fields,start_date=start,end_date=end,frequency='d',adjustflag=flag)))
                frames.append(normalize_symbol(symbol,*panels,factors,basic,calendar))
            except (ValueError,RuntimeError,KeyError,TypeError,OSError) as exc:issues.append(dict(symbol=symbol,reason=str(exc)))
            atomic_json(out/'progress.json',{'completed_symbols':len(frames),'issues':issues,'requested_symbols':symbols})
        metadata={'status':'blocked' if issues else 'ready','provider':'BaoStock 0.9.4 public-api.baostock.com:10030',
            'adjust':ADJUST,'execution_policy':POLICY,'symbols':symbols,'start':start,'end':end,'calendar':calendar,
            'source_hashes':sources,'issues':issues,'warnings':WARNINGS,'rule_sources':RULE_SOURCES}
        if not issues:
            bars=pd.concat(frames,ignore_index=True).sort_values(['symbol','date'])
            path=out/'bars.parquet';bars.to_parquet(path,index=False)
            metadata['sha256']=sha(path)
            metadata['validation']={'rows':len(bars),'sessions_per_symbol':len(calendar),
                'suspended_sessions':int((bars.tradestatus==0).sum()),'st_sessions':int(bars.is_st.sum()),
                'suspended_volume_normalized':int(bars.suspended_volume_normalized.sum()),
                'checks':['交易日历逐股完整覆盖','前复权OHLC与原价×因子交叉核验','事件因子与除权前收逐日核验（因子六位精度）',
                          '仅已生效事件、历史ST/停牌、OHLC、按日期涨跌停边界核验']}
        atomic_json(out/'bars.metadata.json',metadata)
        return metadata
    finally:
        try:bs.logout()
        finally:socket.setdefaulttimeout(previous_timeout)


def load_bundle(path):
    path=Path(path);metadata=json.loads(path.with_suffix('.metadata.json').read_text())
    if metadata['status']!='ready' or metadata['adjust']!=ADJUST or metadata['execution_policy']!=POLICY or sha(path)!=metadata['sha256']:
        raise ValueError('复权数据包尚未核验或快照被修改')
    root=path.parent.resolve()
    for name,expected in metadata['source_hashes'].items():
        source=(root/name).resolve()
        if not source.is_relative_to(root) or sha(source)!=expected:raise ValueError('数据来源快照不匹配')
    frame=pd.read_parquet(path)
    required={*PRICES,*('raw_'+k for k in PRICES),'date','symbol','volume','tradestatus','is_st','is_new','adjust_factor',
              'limit_up','limit_down','signal_eligible','open_buy_allowed','open_sell_allowed','price_mode','execution_policy'}
    if not required<=set(frame) or set(frame.price_mode)!={ADJUST} or set(frame.execution_policy)!={POLICY}:raise ValueError('复权/执行字段不完整')
    for col in ('signal_eligible','open_buy_allowed','open_sell_allowed','is_st','is_new'):
        if not pd.api.types.is_bool_dtype(frame[col]) or frame[col].isna().any():raise ValueError('交易状态不是已知布尔值')
    if set(frame.symbol)!=set(metadata['symbols']):raise ValueError('数据包股票池不一致')
    if not metadata['source_hashes']:raise ValueError('数据包缺少来源快照')
    for col in PRICES:
        if not np.isfinite(frame[col]).all() or (frame[col]<=0).any() or not np.allclose(frame[col],frame['raw_'+col]*frame.adjust_factor,rtol=1e-12,atol=1e-12):
            raise ValueError('数据包复权价格与原价因子不一致')
    for _,part in frame.groupby('symbol'):
        if list(part.date.dt.strftime('%Y-%m-%d'))!=metadata['calendar']:raise ValueError('数据包交易日历不一致')
    return frame,metadata


def copy_bundle_provenance(source, destination):
    """Carry verified raw-source snapshots to a derived, already quality-checked panel."""
    import shutil
    source=Path(source);destination=Path(destination)
    _,metadata=load_bundle(source)
    hashes={}
    for name,expected in metadata['source_hashes'].items():
        relative=Path('provenance')/name
        target=destination.parent/relative;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source.parent/name,target);hashes[str(relative)]=expected
    frame=pd.read_parquet(destination)
    metadata=dict(metadata,sha256=sha(destination),source_hashes=hashes,
        symbols=sorted(frame.symbol.unique()),calendar=sorted(pd.to_datetime(frame.date).dt.strftime('%Y-%m-%d').unique()))
    atomic_json(destination.with_suffix('.metadata.json'),metadata)
    load_bundle(destination)
    return [destination.with_suffix('.metadata.json'),*(destination.parent/name for name in hashes)]
