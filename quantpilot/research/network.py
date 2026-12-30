"""Public HTTPS document fetch with DNS pinning and no redirects."""
import hashlib
import http.client
import ipaddress
import json
import socket
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

from .evidence import MAX_BYTES, html_text, pdf_text
from .billing import ProviderUnavailable, api_request
from .context import atomic_json, research_event, strict_json
from .source_cache import cached
from .source_policy import record_response, source_attempt


FILING_DOMAINS = ('cninfo.com.cn', 'hkexnews.hk')
_discovered = ContextVar('public_source_discovery', default=None)


@contextmanager
def public_search_scope(folder, enabled):
    path = folder / 'discovered_urls.json'
    if enabled and path.is_symlink():
        raise ValueError('检索记录路径无效')
    urls = set(json.loads(path.read_text(encoding='utf-8'))) if enabled and path.is_file() else set()
    token = _discovered.set((path, urls) if enabled else None)
    try:
        yield
    finally:
        _discovered.reset(token)


def search_web(query, allowed_domains, api_key):
    if not isinstance(query, str) or not query.strip():
        raise ValueError("网络查询不能为空")
    if not allowed_domains or not api_key:
        raise ValueError("网络检索需要许可域名和 DEEPSEEK_API_KEY")
    discovery = _discovered.get()
    scoped_query = query if discovery else query + " " + " OR ".join("site:" + d for d in allowed_domains)
    if len(scoped_query) > 128:
        raise ValueError("加上许可域名后的查询超过 128 字符，请缩短关键词或减少域名")
    body = json.dumps({"query": scoped_query, "count": 5, "need_content": False}).encode()
    connection = http.client.HTTPSConnection("api.deepseek.com", timeout=20)
    try:
        research_event('search', {'query': scoped_query})
        with api_request('搜索', 'api.deepseek.com') as receipt:
            connection.request("POST", "/v1/tools/search", body=body, headers={
                "Authorization": "Bearer " + api_key, "Content-Type": "application/json"})
            response = connection.getresponse()
            receipt['status'] = response.status
            raw = response.read(500_001)
            if response.status in (401,402):
                raise ProviderUnavailable(response.status)
            if response.status != 200 or len(raw) > 500_000:
                raise ValueError(f"网络检索失败 HTTP {response.status} 或响应超限")
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get('results'), list):
                receipt['has_results'] = bool(data['results'])
        results = []
        for item in data.get("results", [])[:5]:
            try:
                url = urlsplit(item.get("url", ""))
                port = url.port
            except (ValueError, TypeError):
                continue
            host = url.hostname or ""
            if (url.scheme == "https" and host and port in (None, 443) and not url.username and not url.password
                    and (discovery or any(host == d or host.endswith("." + d) for d in allowed_domains))):
                results.append({"url": url._replace(fragment='').geturl(), "title": str(item.get("title", ""))[:500],
                                "snippet": str(item.get("summary") or item.get("snippet", ""))[:800],
                                "published_at_hint": item.get("date")})
        if discovery:
            path, urls = discovery
            urls.update(row['url'] for row in results)
            atomic_json(path, sorted(urls))
        research_event('matches', {'count': len(results)})
        return {"results": results, "warning": "搜索结果是线索。优先打开公司、交易所、监管机构或行业协会的原文，读取正文后才能引用。"}
    finally:
        connection.close()


def check_source_attempts(evidence, attempts):
    """A public research worker may surface an honest gap after attempting acquisition."""
    if _discovered.get() is None or evidence:
        return
    acquisitions = [item for item in attempts if item.get('tool') in ('search_web','search_sources','find_filings','fetch_source')]
    if not acquisitions:
        raise ValueError('本地还没有可引用的原文。先联网检索或直查公告，再决定能否回答。')
    hits = any(isinstance(item.get('result'),dict) and item['result'].get('results') for item in acquisitions)
    fetches = [item for item in acquisitions if item['tool']=='fetch_source']
    if hits and not fetches:
        raise ValueError('已经找到链接，请打开相关原文并读取正文。')
    if any(isinstance(item.get('result'),dict) and item['result'].get('document_id') for item in fetches):
        raise ValueError('正文已取得，请先检索、读取相关片段。')
    if not fetches and len(acquisitions) < 2:
        raise ValueError('首次检索没有取得原文，请换关键词或改查公告后再说明缺口。')


def resolve_public(url, allowed_domains):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username
            or parsed.password or not any(host == d or host.endswith("." + d) for d in allowed_domains)):
        raise ValueError("只允许抓取显式许可域名的公开 HTTPS 页面")
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = [row[4][0] for row in addresses]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise ValueError("拒绝私网、回环或保留地址")
    return parsed, ips[0]


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip):
        super().__init__(host, timeout=20, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        # Pin the checked IP while preserving hostname validation and SNI.
        sock = socket.create_connection((self.ip, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def fetch_text(url, allowed_domains, *, require_pdf=False):
    discovery = _discovered.get()
    if discovery and url in discovery[1]:
        allowed_domains = [*allowed_domains, urlsplit(url).hostname]
    parsed, ip = resolve_public(url, allowed_domains)
    key = (parsed.geturl(),require_pdf)
    return cached('public_document',key,300,lambda: _fetch_text(parsed,ip,require_pdf))


def _fetch_text(parsed, ip, require_pdf):
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    connection = PinnedHTTPS(parsed.hostname, ip)
    try:
        with source_attempt(parsed.hostname) as health:
            connection.request("GET", path, headers={"User-Agent": "QuantPilot-Research/0.1", "Accept": "text/html,text/plain,application/pdf"})
            response = connection.getresponse()
            record_response(health, response.status, getattr(response, 'headers', {}))
        if response.status != 200:
            raise ValueError(f"资料抓取返回 HTTP {response.status}；不自动跟随跳转")
        content_type = response.getheader("Content-Type", "").lower()
        is_pdf = "application/pdf" in content_type
        if require_pdf and not is_pdf:
            raise ValueError("论文全文下载仅接受 PDF；摘要页请寻找 PDF 地址或手动导入全文")
        if not is_pdf and not any(t in content_type for t in ("text/html", "text/plain")):
            raise ValueError("仅支持 HTML/TXT/PDF")
        limit = MAX_BYTES * 10 if is_pdf else MAX_BYTES
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("资料下载超过大小限制")
        if is_pdf:
            key = ('pdf_text_v1',hashlib.sha256(raw).hexdigest())
            return cached('pdf_parse',key,86400,lambda: pdf_text(raw))
        charset = response.headers.get_content_charset() or "utf-8"
        try:
            text = raw.decode(charset)
        except (UnicodeError, LookupError) as exc:
            raise ValueError("网页编码无法解析，请导入 UTF-8 文本") from exc
        return html_text(text) if "text/html" in content_type else text
    finally:
        connection.close()


def validate_content(text):
    """Conservative acquisition gate; this does not verify factual correctness."""
    if (len(text.strip()) < 200 or '{{' in text or
            any(marker in text.lower() for marker in ('access denied', '页面不存在', '访问验证', '验证码', '暂无数据'))):
        raise ValueError('未取得有效正文：空模板、错误页或内容过短；请用 find_filings 获取 PDF，或更换静态文件 URL')
    return text


def request_json(url, allowed_domains, form=None):
    parsed, ip = resolve_public(url, allowed_domains)
    key = (parsed.geturl(),tuple(sorted(form.items())) if form is not None else None)
    return cached('structured_public_document',key,180,lambda: _request_json(parsed,ip,form))


def _request_json(parsed, ip, form):
    from urllib.parse import urlencode
    connection = PinnedHTTPS(parsed.hostname, ip)
    try:
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        with source_attempt(parsed.hostname) as health:
            connection.request('POST' if form is not None else 'GET', path,
                               body=urlencode(form).encode() if form is not None else None,
                               headers={'User-Agent': 'Mozilla/5.0 QuantPilot/0.1',
                                        'Content-Type': 'application/x-www-form-urlencoded',
                                        'Referer': 'https://' + parsed.hostname + '/'})
            response = connection.getresponse()
            record_response(health, response.status, getattr(response, 'headers', {}))
        raw = response.read(MAX_BYTES + 1)
        if response.status != 200 or len(raw) > MAX_BYTES:
            raise ValueError(f'结构化资料请求失败 HTTP {response.status} 或超过 2 MB；不自动跳转')
        return strict_json(raw)
    finally:
        connection.close()
