"""DOCX parsing and Chinese law article extraction utilities."""

import re
import subprocess
import zipfile
from io import BytesIO
from xml.etree import ElementTree as ET


def extract_paragraphs_from_docx(content: bytes) -> list:
    """Extract text paragraphs. Supports .docx (ZIP) and .doc (OLE) formats."""
    if content[:4] == b"PK\x03\x04":  # ZIP = DOCX
        with zipfile.ZipFile(BytesIO(content), "r") as z:
            with z.open("word/document.xml") as f:
                tree = ET.parse(f)
        W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        return [
            "".join(t.text for t in p.iter(f"{W}t") if t.text)
            for p in tree.iter(f"{W}p")
            if any(t.text for t in p.iter(f"{W}t"))
        ]

    # Old .doc format - try antiword or catdoc
    for tool in ["antiword", "catdoc"]:
        try:
            result = subprocess.run(
                [tool, "-"], input=content, capture_output=True, timeout=30
            )
            if result.returncode == 0:
                text = result.stdout.decode("utf-8", errors="replace")
                if text.strip():
                    return [line for line in text.split("\n") if line.strip()]
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue

    raise RuntimeError(
        "File is in old .doc format (not .docx) and no conversion tool found. "
        "Install antiword or catdoc: apt-get install antiword catdoc"
    )


_ARTICLE_NUM_RE = re.compile(
    r"^(第[一二三四五六七八九十百千万零\d]+条(?:之[一二三四五六七八九十百千万零\d]+)?)"
)


def is_article_line(line: str) -> bool:
    return bool(_ARTICLE_NUM_RE.match(line.strip()))


def extract_article_number(line: str) -> str:
    m = _ARTICLE_NUM_RE.match(line.strip())
    return m.group(1) if m else line[:20]


def split_into_articles(paragraphs: list) -> list:
    articles = []
    current_num = "题注/前言"
    current_lines = []
    for line in paragraphs:
        line_stripped = line.strip()
        if not line_stripped:
            continue
        if is_article_line(line_stripped):
            if current_lines:
                articles.append((current_num, "\n".join(current_lines)))
            current_num = extract_article_number(line_stripped)
            current_lines = [line_stripped]
        else:
            current_lines.append(line_stripped)
    if current_lines:
        articles.append((current_num, "\n".join(current_lines)))
    return articles


def _parse_article_key(text: str) -> tuple[int, int] | None:
    """Parse an article number/query into (base_num, zhi_num); zhi_num=0 if none."""
    from .chinese_numerals import chinese_to_int

    s = text.strip()
    if not s:
        return None
    m = re.fullmatch(
        r"(?:第)?([一二三四五六七八九十百千万零]+|\d+)(?:条)?(?:之([一二三四五六七八九十百千万零]+|\d+))?",
        s,
    )
    if not m:
        return None
    base_raw, zhi_raw = m.group(1), m.group(2)
    base_num = int(base_raw) if base_raw.isdigit() else chinese_to_int(base_raw)
    if base_num <= 0:
        return None
    zhi_num = 0
    if zhi_raw:
        zhi_num = int(zhi_raw) if zhi_raw.isdigit() else chinese_to_int(zhi_raw)
    return (base_num, zhi_num)


def match_article_query(query: str, article_number: str) -> bool:
    query = query.strip()
    article_number = article_number.strip()
    if not query or not article_number:
        return False
    if query == article_number:
        return True
    q_key = _parse_article_key(query)
    a_key = _parse_article_key(article_number)
    if q_key is not None and a_key is not None:
        return q_key == a_key
    return False
