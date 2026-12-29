"""CLI estimates from API receipts. Monetary values are integers in units of 10^-8 CNY."""
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from .context import atomic_json


class ProviderUnavailable(RuntimeError):
    """Account-wide failure; never a document or company research verdict."""
    def __init__(self,status):
        self.status=int(status)
        reason={401:'认证失败',402:'余额不足'}.get(self.status,'服务不可用')
        super().__init__(f'LLM 账户不可用 HTTP {self.status}（{reason}）；恢复账户后显式续跑，禁止逐任务重试')


_active = ContextVar('api_billing', default=None)
_BEIJING = ZoneInfo('Asia/Shanghai')
_PRICE_DATE = '2026-11-30'
# https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ checked 2026-11-30.
# Off-peak units per token, in cache hit, cache miss and output order.
_FLASH = (2, 100, 400)
_RATES = {'deepseek-flash': _FLASH, 'deepseek-v4-flash': _FLASH,
          'deepseek-v4-flash-vision-exp': _FLASH, 'deepseek-v4-pro': (15, 450, 1350)}
# State Council 2026 public holiday schedule, 国办发明电〔2025〕7号.
_HOLIDAYS_2026 = ((101, 103), (215, 223), (404, 406), (501, 505), (619, 621),
                  (925, 927), (1001, 1007))


def token_count(value):
    return type(value) is int and 0 <= value < 10**12


def model_estimate(host, model, usage, timestamp):
    if host != 'api.deepseek.com' or model not in _RATES or not isinstance(usage, dict):
        return None
    prompt, output = usage.get('prompt_tokens'), usage.get('completion_tokens')
    if not token_count(prompt) or not token_count(output):
        return None
    details = usage.get('prompt_tokens_details')
    hits = usage.get('prompt_cache_hit_tokens', details.get('cached_tokens') if isinstance(details, dict) else None)
    misses = usage.get('prompt_cache_miss_tokens')
    if hits is None and token_count(misses):
        hits = prompt - misses
    if ((hits is not None and (not token_count(hits) or hits > prompt))
            or (misses is not None and (not token_count(misses) or hits + misses != prompt))):
        return None
    hit_rate, miss_rate, out_rate = _RATES[model]
    if hits is None:
        low = prompt * hit_rate + output * out_rate
        high = prompt * miss_rate + output * out_rate
    else:
        low = high = hits * hit_rate + (prompt - hits) * miss_rate + output * out_rate
    stamp = datetime.fromtimestamp(timestamp, _BEIJING)
    if stamp.weekday() < 5 and (9 <= stamp.hour < 12 or 14 <= stamp.hour < 18):
        if stamp.year != 2026:
            return low, high * 2  # Holiday schedule for this year has not been verified.
        day = stamp.month * 100 + stamp.day
        if not any(start <= day <= end for start, end in _HOLIDAYS_2026):
            return low * 2, high * 2
    return low, high


def amount(bounds):
    if bounds is None:
        return '待核账'
    def yuan(units):
        return '¥' + (format(Decimal(units).scaleb(-8).normalize(), 'f') if units else '0.00')
    low, high = bounds
    return yuan(low) if low == high else f'{yuan(low)}–{yuan(high)}'


def total(receipts):
    known = [r['estimate'] for r in receipts if r.get('estimate') is not None]
    pending = len(receipts) - len(known)
    subtotal = amount((sum(lo for lo, _ in known), sum(hi for _, hi in known)))
    if pending:
        return (subtotal + '，另有 ' if known else '') + f'{pending} 笔待核账'
    return subtotal


def run_cost(project, *, extra_projects=()):
    records = []
    for root in (project,*extra_projects):
        folder = root / 'api-usage'
        for entry in [] if folder.is_symlink() else folder.glob('*.json'):
            if entry.name.startswith('._') or entry.is_symlink():
                continue
            try:
                record = json.loads(entry.read_text(encoding='utf-8'))
                bounds = record.get('estimate')
                if not (isinstance(bounds, list) and len(bounds)==2
                        and all(type(n) is int for n in bounds) and 0 <= bounds[0] <= bounds[1]):
                    bounds = None
                records.append({**record, 'estimate':bounds})
            except (OSError, ValueError, TypeError, AttributeError):
                records.append({'estimate':None})
    return dict(receipts=len(records), unpriced=sum(r['estimate'] is None for r in records),
                estimate=total(records) if records else '无记录', currency='CNY',
                basis='API 回执估算，实际费用以服务商账单为准')


class BillingSession:
    def __init__(self, display):
        self.display = display
        self.project = None
        self.receipts = []

    def finish_turn(self, start):
        if len(self.receipts) > start:
            self.display('本轮 API 费用估算 ' + total(self.receipts[start:]))

    def summary(self, project):
        self.display('API 费用估算 · 本次启动累计 ' + total(self.receipts))
        self.display(f'模型按缓存命中输入、未命中输入和输出 token 计价。独立联网搜索按有效请求计价。'
                     f'单价核对于 {_PRICE_DATE}，实际扣费以服务商账单为准。')
        if project is None:
            return
        folder = project / 'api-usage'
        if folder.is_symlink():
            raise ValueError('费用记录路径无效。')
        records = []
        for entry in folder.glob('*.json'):
            if entry.name.startswith('._'):  # AppleDouble metadata on external volumes
                continue
            if entry.is_symlink():
                raise ValueError('费用记录路径无效。')
            try:
                bounds = json.loads(entry.read_text(encoding='utf-8'))['estimate']
                if not (isinstance(bounds, list) and len(bounds) == 2
                        and all(type(n) is int for n in bounds) and 0 <= bounds[0] <= bounds[1]):
                    bounds = None
            except (ValueError, KeyError, TypeError):
                bounds = None
            records.append({'estimate': bounds})
        if records:
            self.display('项目已记录 ' + total(records) + '（仅含启用费用记录后的请求）')
        else:
            self.display('这个项目暂无 API 费用记录。')


@contextmanager
def observe_billing(display):
    session = BillingSession(display)
    token = _active.set(session)
    try:
        yield session
    finally:
        _active.reset(token)


@contextmanager
def api_request(kind, host, model=''):
    """Record once per HTTP attempt, including calls whose model output cannot be used."""
    session = _active.get()
    reply = {}
    if session is None:
        yield reply
        return
    receipt = dict(kind=kind, host=host, model=model, started=time.time(), price_date=_PRICE_DATE, estimate=None)
    folder = session.project / 'api-usage'
    if folder.is_symlink():
        raise ValueError('费用记录路径无效。')
    folder.mkdir(exist_ok=True)
    path = folder / (uuid4().hex + '.json')
    atomic_json(path, receipt)  # An interrupted or killed request remains pending reconciliation.
    try:
        yield reply
    finally:
        status = reply.get('status')
        if host == 'api.deepseek.com' and status in (401, 402):
            receipt['estimate'] = (0, 0)
        elif kind == '搜索':
            if 'has_results' in reply or (status is not None and status != 200):
                fee = 500000 if reply.get('has_results') else 0
                receipt['estimate'] = (fee, fee)
                receipt['has_results'] = reply.get('has_results')
        elif status == 200:
            usage = reply.get('usage')
            timestamp = reply.get('created')
            if type(timestamp) is not int or not 0 < timestamp < 32503680000:
                timestamp = receipt['started']
            receipt['pricing_time'] = timestamp
            receipt['estimate'] = model_estimate(host, model, usage, timestamp)
            if isinstance(usage, dict):
                # Keep only the billable counts, never any model text or arbitrary response fields.
                details = usage.get('prompt_tokens_details')
                if isinstance(details, dict) and token_count(details.get('cached_tokens')):
                    receipt['prompt_cache_hit_tokens'] = details['cached_tokens']
                for key in ('prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'):
                    if token_count(usage.get(key)):
                        receipt[key] = usage[key]
                for key in ('prompt_tokens', 'completion_tokens'):
                    value = usage.get(key)
                    if token_count(value):
                        receipt[key] = value
        receipt['status'] = status
        session.receipts.append(receipt)
        try:
            atomic_json(path, receipt)
        except OSError:
            session.display('本次金额已计入本次启动累计。项目费用明细保存失败，请核对服务商账单。')


@contextmanager
def bill_to_project(project):
    session = _active.get()
    previous = session.project if session else None
    if session:
        session.project = project
    try:
        yield
    finally:
        if session:
            session.project = previous
