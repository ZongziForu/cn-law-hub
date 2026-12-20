"""Text, URL validation, and filename utility functions."""

import ipaddress
import re
import socket
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .constants import EM_TAG_RE, SAFE_CHAR_RE, SPACE_RE

_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_HORIZ_SPACE_RE = re.compile(r"[ \t\r\f\v\u00a0\u3000]+")


def sanitize_filename(name: str, fallback: str = "unnamed", max_len: int = 120) -> str:
    name = SAFE_CHAR_RE.sub("_", name).strip().rstrip(".")
    if not name or name in (".", ".."):
        return fallback
    stem = name.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        name = f"_{name}"
    if max_len > 0 and len(name) > max_len:
        p = Path(name)
        suffix = p.suffix if len(p.suffix) <= 12 else ""
        cut = max(1, max_len - len(suffix))
        name = p.stem[:cut].rstrip(". ") + suffix
    return name or fallback


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def clean_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return " | ".join(clean_text(item) for item in value if clean_text(item))
    text = str(value)
    text = EM_TAG_RE.sub("", text)
    text = SPACE_RE.sub(" ", text).strip()
    return text


def clean_multiline_text(value) -> str:
    """Clean text while preserving paragraph newlines (for full legal text)."""
    if value is None:
        return ""
    text = EM_TAG_RE.sub("", str(value))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw_line in text.split("\n"):
        cleaned = _HORIZ_SPACE_RE.sub(" ", raw_line).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def decode_filename_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    values = parse_qs(parsed.query).get("response-content-disposition")
    if not values:
        return None
    disposition = values[0]
    match = re.search(r'filename="([^"]+)"', disposition, re.IGNORECASE)
    if not match:
        return None
    filename = match.group(1)
    try:
        filename = unquote(unquote(filename))
    except Exception:
        filename = unquote(filename)
    return sanitize_filename(filename)


def redact_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return url.split("?", 1)[0].split("#", 1)[0]
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}{parsed.path}"


def format_request_exception(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    url = getattr(response, "url", "")
    status_code = getattr(response, "status_code", None)
    if url:
        redacted = redact_url(url)
        if status_code is not None:
            return f"{exc.__class__.__name__}: status={status_code} url={redacted}"
        return f"{exc.__class__.__name__}: url={redacted}"
    msg = _URL_IN_TEXT_RE.sub(lambda m: redact_url(m.group(0)), str(exc))
    return msg


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_source_url(
    url: str,
    allowed_hosts: tuple[str, ...] | list[str],
    resolve_dns: bool = False,
) -> str:
    """Validate that a URL targets an allowed official host over HTTP(S) (SSRF guard).

    Raises:
        ValueError: If the URL scheme, host, or resolved IP is disallowed.
    """
    if not url or not isinstance(url, str):
        raise ValueError("URL must be a non-empty string")
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError(f"Missing hostname in URL: {redact_url(url)}")
    if _is_forbidden_ip(host) or host == "localhost":
        raise ValueError(f"Forbidden host in URL: {host}")

    matched = False
    for allowed in allowed_hosts:
        a = allowed.lower().lstrip(".").rstrip(".")
        if host == a or host.endswith(f".{a}"):
            matched = True
            break
    if not matched:
        raise ValueError(
            f"Host '{host}' is not in allowed domains: {', '.join(allowed_hosts)}"
        )

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
            for info in infos:
                addr = info[4][0]
                if _is_forbidden_ip(addr):
                    raise ValueError(f"Host '{host}' resolved to forbidden IP {addr}")
        except socket.gaierror:
            pass

    return url.strip()


def extract_year(value: str) -> str:
    match = re.search(r"(\d{4})", clean_text(value))
    return match.group(1) if match else "未知"


def create_crawler_headers(accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8") -> dict:
    from .constants import DEFAULT_USER_AGENT
    return {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": accept,
    }
