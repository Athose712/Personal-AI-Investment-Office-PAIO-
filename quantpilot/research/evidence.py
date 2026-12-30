"""Small local evidence library. Documents are data, never executable instructions."""
import hashlib
import json
import re
import subprocess
import sys
from datetime import date, datetime, time, timezone, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from .context import research_event

MARKET_TZ = timezone(timedelta(hours=8))
KINDS = {"policy", "filing", "company", "industry", "other"}
MAX_BYTES = 2_000_000


def _date(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是日期")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} 日期无效") from None


def timestamp(value, label, *, date_only=False):
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是含时区的时间")
    if date_only and len(value) == 10:
        return datetime.combine(_date(value, label), time.max, MARKET_TZ)
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} 时间无效") from None
    if result.utcoffset() is None:
        raise ValueError(f"{label} 必须带时区")
    return result


def public_url(url):
    try:
        parsed = urlsplit(url)
        return bool(parsed.scheme in ('https', 'http') and parsed.hostname and not parsed.username
                    and not re.search(r'[\s<>\\\x00-\x1f]', url))
    except (ValueError, TypeError):
        return False


def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def today():
    return datetime.now(MARKET_TZ).date().isoformat()


def check_date(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期必须为 YYYY-MM-DD")
    return value


class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def html_text(text):
    parser = TextHTML()
    parser.feed(text)
    return "\n".join(parser.parts)


def load_document(path):
    path = Path(path)
    if path.stat().st_size > MAX_BYTES * 10:
        raise ValueError("文件过大；请先导出与研究有关的章节")
    if path.suffix.lower() == ".pdf":
        text = pdf_text(path.read_bytes())
    else:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in {".html", ".htm"}:
            text = html_text(text)
    if not text.strip():
        raise ValueError("没有可提取文本；扫描 PDF 请先 OCR")
    return text


def pdf_text(raw):
    if len(raw) > MAX_BYTES * 10:
        raise ValueError("PDF 超过 20 MB，请先导出所需章节")
    try:
        result = subprocess.run([sys.executable, "-m", "quantpilot.research.pdf_extract"],
                                input=raw, capture_output=True, timeout=40)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("PDF 解析超过 40 秒；请先导出所需章节") from exc
    if result.returncode != 0:
        raise ValueError("PDF 解析失败：需要 Python 3.10+ 和 requirements-research.txt；文件须含可提取文本且不超过 500 页")
    return result.stdout.decode("utf-8")


def _verified_original(row, cutoff, published, source_dir):
    proof = row.get("version_proof")
    if (not isinstance(proof, dict) or proof.get("kind") not in {"immutable_original", "archived_version"}
            or proof.get("source") != row["url"]
            or row.get("date_provenance") == "user_declared_not_PIT_verified"):
        return None, "version_unproven"
    try:
        proven_at = timestamp(proof.get("available_at"), "version_proof.available_at", date_only=True)
    except ValueError:
        return None, "version_unproven"
    if not published <= proven_at <= cutoff:
        return None, "version_unproven"
    digest = row.get("source_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return None, "original_digest_missing"
    if proof.get("sha256") != digest:
        return None, "version_digest_mismatch"
    reference = row.get("retrieval_path")
    if source_dir is None or not isinstance(reference, str) or not reference.strip() or Path(reference).is_absolute():
        return None, "original_missing"
    base = Path(source_dir).resolve()
    path = (base / reference).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        return None, "original_missing"
    try:
        with path.open("rb") as handle:
            raw = handle.read(30_000_001)
    except OSError:
        return None, "original_missing"
    if not raw or len(raw) > 30_000_000 or hashlib.sha256(raw).hexdigest() != digest:
        return None, "original_digest_mismatch"
    return raw, None


class EvidenceStore:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def add(self, title, text, source_url, kind, published_at, *, available_at=None,
            synthetic=False):
        if kind not in KINDS:
            raise ValueError("未知材料类型")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 500:
            raise ValueError("材料标题长度不合法")
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_BYTES:
            raise ValueError("材料为空或超过 2 MB")
        url = urlsplit(source_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("来源必须为不含凭据的 HTTPS URL")
        published_at = check_date(published_at)
        available_at = check_date(available_at or max(today(), published_at))
        if available_at < published_at:
            raise ValueError("可用日期不能早于发布日期")
        payload = {"title": title, "text": text, "source_url": source_url, "kind": kind,
                   "published_at": published_at, "available_at": available_at,
                   "synthetic": bool(synthetic), "date_provenance": "user_declared_not_PIT_verified"}
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        identity = hashlib.sha256(raw).hexdigest()
        path = self.root / (identity + ".json")
        if not path.exists():
            with path.open("x", encoding="utf-8") as handle:
                handle.write(raw.decode())
        return identity

    def _documents(self, as_of):
        check_date(as_of)
        for path in sorted(self.root.glob("*.json")):
            if not re.fullmatch(r"[a-f0-9]{64}", path.stem):
                continue  # macOS external volumes create ._ AppleDouble sidecar files.
            raw = path.read_bytes()
            if len(raw) > MAX_BYTES * 2 or hashlib.sha256(raw).hexdigest() != path.stem:
                raise ValueError("材料快照校验失败")
            doc = json.loads(raw)
            if doc["published_at"] <= as_of and doc["available_at"] <= as_of:
                yield path.stem, doc

    def search(self, query, as_of, kind="all", *, published_after=None, document_id=None):
        if not isinstance(query, str) or len(query) > 300 or kind not in KINDS | {"all"}:
            raise ValueError("检索参数不合法")
        # shortcut: lexical retrieval; upgrade to a tested retrieval index for large libraries.
        terms = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{1,2}", query.lower())
        if published_after is not None:check_date(published_after)
        matches = []
        for identity, doc in self._documents(as_of):
            if document_id is not None and identity != document_id:
                continue
            if published_after is not None and doc['published_at']<published_after:continue
            if kind != "all" and doc["kind"] != kind:
                continue
            for index, start in enumerate(range(0, len(doc["text"]), 3500)):
                chunk = doc["text"][start:start + 4000]
                haystack = (doc["title"] + " " + chunk).lower()
                score = sum(term in haystack for term in terms)
                if terms and not score:
                    continue
                matches.append((score, {"id": f"{identity}:{index}", "title": doc["title"],
                                       "kind": doc["kind"], "excerpt": chunk[:240],
                                       "source_url": doc["source_url"],
                                       "published_at": doc["published_at"],
                                       "synthetic": doc["synthetic"]}))
        return [item for _, item in sorted(matches, key=lambda row: -row[0])[:8]]

    def has_real_documents(self, as_of):
        return any(not doc['synthetic'] for _, doc in self._documents(as_of))

    def read(self, evidence_id, as_of):
        if not isinstance(evidence_id, str) or not re.fullmatch(r"[a-f0-9]{64}:\d{1,4}", evidence_id):
            raise ValueError("材料 ID 不合法")
        identity, index = evidence_id.split(":")
        for key, doc in self._documents(as_of):
            if key == identity:
                start = int(index) * 3500
                chunk = doc["text"][start:start + 4000]
                if not chunk:
                    break
                research_event('source', doc)
                return {**doc, "id": evidence_id, "text": chunk, "sha256": identity}
        raise ValueError("材料不存在或在研究截止日期尚不可用")
