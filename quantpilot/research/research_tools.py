"""Read-only filing discovery and passage lookup for research agents."""
import argparse
import re
from datetime import datetime
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from .acquisition import find_filings
from .evidence import MARKET_TZ, timestamp, MAX_BYTES, html_text, pdf_text
from .investment_providers import request_bytes
from .context import json_text, sha


def filings(symbol, start, cutoff, keyword):
    end = timestamp(cutoff, '研究截止').astimezone(MARKET_TZ)
    result = find_filings(symbol, start, end.date().isoformat(), keyword, ('cninfo.com.cn',))
    rows = [r for r in result['results']
            if timestamp(r['announced_at'] or r['published_at'], '公告时间', date_only=True) <= end]
    return dict(symbol=symbol, keyword=keyword, start=start, data_cutoff=cutoff,
                retrieved_at=datetime.now(MARKET_TZ).isoformat(), results=rows,
                excluded_by_time=len(result['results']) - len(rows), limit=result['limit'],
                catalogue_total=result['total'])


def _matches(pages, terms):
    patterns = [(term, re.compile(r'\s*'.join(re.escape(c) for c in term if not c.isspace()), re.I))
                for term in terms]
    for page, text in pages:
        for term, pattern in patterns:
            for match in pattern.finditer(text):
                yield dict(term=term, page=int(page) if page else None, offset=match.start(),
                           excerpt=text[max(0, match.start() - 100):match.end() + 140])


def locate(source, terms, expected=None):
    if not terms or not all(t.strip() for t in terms):
        raise ValueError('请指定非空的原文检索词')
    limit = MAX_BYTES * 10
    if '://' in source:
        url = urlsplit(source)
        if (url.scheme != 'https' or url.netloc != 'static.cninfo.com.cn' or url.query or url.fragment
                or not re.fullmatch(r'/finalpage/[0-9-]+/[0-9]+\.pdf', url.path, re.I)):
            raise ValueError('远程原文只接受巨潮定日公告 PDF')
        raw = request_bytes(source, host=url.hostname, accept='application/pdf', limit=limit, timeout=25)
        if not raw.startswith(b'%PDF-'):
            raise ValueError('巨潮未返回 PDF 原文')
    else:
        path = Path(source)
        if not path.is_file() or path.stat().st_size > limit:
            raise ValueError('需要不超过 20 MB 的本地原件')
        raw = path.read_bytes()
    digest = sha(raw)
    if expected is not None and digest != expected:
        raise ValueError('原件指纹不符')
    is_pdf = raw.startswith(b'%PDF-')
    if is_pdf:
        body = pdf_text(raw)
    else:
        body = raw.decode('utf-8-sig')
        if re.search(r'<(?:html|!doctype|body|p|div|table)\b', body, re.I):
            body = html_text(body)
    if not body.strip():
        raise ValueError('原件无可提取正文')
    if is_pdf:
        parts = re.split(r'(?m)^\[PDF page (\d+)\]\n', body)
        pages = zip(parts[1::2], parts[2::2])
    else:
        pages = [(None, body)]
    hits = list(islice(_matches(pages, terms), 21))
    return dict(source=source, source_sha256=digest, read_at=datetime.now(MARKET_TZ).isoformat(),
                terms=terms, matches=hits[:20], truncated=len(hits) > 20)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    find = commands.add_parser('filings', help='查询巨潮公告目录，截止时间须带时区')
    for name in ('symbol', 'start', 'cutoff', 'keyword'):
        find.add_argument(name)
    read = commands.add_parser('locate', help='定位已取得的原件或巨潮定日 PDF')
    read.add_argument('source')
    read.add_argument('terms', nargs='+')
    read.add_argument('--sha256', dest='expected')
    find.set_defaults(action=filings)
    read.set_defaults(action=locate)
    args = vars(parser.parse_args())
    action = args.pop('action')
    try:
        print(json_text(action(**args)), end='')
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.error(str(error))
