"""Fixed PDF parser worker. No model-supplied code or filenames are executed."""
import io
import resource
import sys


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    from pypdf import PdfReader
    raw = sys.stdin.buffer.read(20_000_001)
    if len(raw) > 20_000_000:
        raise ValueError("PDF too large")
    reader = PdfReader(io.BytesIO(raw))
    if len(reader.pages) > 500:
        raise ValueError("Too many PDF pages")
    parts = []
    size = 0
    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        if text.strip():
            text = f"[PDF page {i + 1}]\n" + text
            size += len(text.encode("utf-8"))
            if size > 2_000_000:
                raise ValueError("Extracted text too large")
            parts.append(text)
    if not parts:
        raise ValueError("No text; OCR required")
    sys.stdout.buffer.write("\n".join(parts).encode("utf-8"))


if __name__ == "__main__":
    main()
