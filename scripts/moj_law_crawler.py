#!/usr/bin/env python3
"""
Download/search administrative regulations from the Ministry of Justice (司法部行政法规库).

Source: https://xzfg.moj.gov.cn/search2.html

This is a server-side rendered HTML site. Search is done via URL parameters.

Usage:
  python moj_law_crawler.py --search "营商环境" --size 20
  python moj_law_crawler.py --search "行政复议" --range content --size 50
  python moj_law_crawler.py --search "行政处罚" --status effective --size 100
  python moj_law_crawler.py --info "https://xzfg.moj.gov.cn/detail?xxx"
"""

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin

from common import (
    _CacheManager,
    clean_multiline_text,
    clean_text,
    create_crawler_headers,
    ensure_dir,
    get_cache,
    http_request,
    init_limiter,
    render_markdown_report,
    sanitize_filename,
    setup_logger,
    validate_source_url,
    write_csv,
    write_json,
    write_jsonl,
    write_text,
)

ALLOWED_HOSTS = ("moj.gov.cn",)

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

BASE_URL = "https://xzfg.moj.gov.cn"
SEARCH_URL = f"{BASE_URL}/search2.html"
HEADERS = create_crawler_headers()

STATUS_MAP = {
    "all": "",
    "effective": "1",
    "invalid": "2",
}

RANGE_MAP = {
    "title": "1",
    "content": "2",
}

_cache = get_cache("moj-law-db")


# ---------------------------------------------------------------------------
# Search page parsing
# ---------------------------------------------------------------------------


def fetch_search_page(
    keyword: str,
    page: int = 1,
    page_size: int = 10,
    search_range: str = "title",
    status: str = "all",
    timeout: int = 30,
):
    """Fetch search results page from the MoJ law database."""
    cache_key = _cache._key(
        "search", keyword, str(page), str(page_size), search_range, status
    )
    cached = _cache.get(cache_key, max_age=1800)
    if cached:
        return cached

    params = {
        "SearchWord": keyword,
        "pageIndex": page,
        "pageSize": page_size,
        "searchField": RANGE_MAP.get(search_range, "1"),
    }
    if status and status != "all":
        params["effect"] = STATUS_MAP.get(status, "")

    resp = http_request(
        "GET", SEARCH_URL, params=params, headers=HEADERS, timeout=timeout
    )
    resp.encoding = "utf-8"
    _cache.set(cache_key, resp.text)
    return resp.text


def parse_search_results(html: str) -> tuple[list[dict], int]:
    """Parse search results HTML into structured records.

    Returns:
        (list of records, total page count)
    """
    records = []
    total_pages = 0

    if BeautifulSoup is None:
        return records, total_pages

    soup = BeautifulSoup(html, "html.parser")

    # Get total page count
    page_count_input = soup.select_one("#page-count")
    if page_count_input:
        try:
            total_pages = int(page_count_input.get("value", 0))
        except (ValueError, TypeError):
            total_pages = 0

    # Find result items
    # The page uses <li> elements with class not easily identifiable
    # Look for the result list container
    result_items = soup.select(
        ".searching-results-list .list-item, "
        ".list-item, "
        "ul > li.list-item, "
        "div.list-item"
    )

    # Fallback: find items by looking for a pattern of links
    if not result_items:
        # Try to find the main result area
        main_area = soup.select_one(
            ".searching-results-list, .results-list, main, .main-content, .content"
        )
        if main_area:
            result_items = main_area.find_all("div", class_=re.compile(r"item", re.I))
            if not result_items:
                result_items = main_area.find_all("li")

    for item in result_items:
        text = item.get_text("\n", strip=True)
        if not text or len(text) < 10:
            continue

        # Find title link
        link = item.find("a") if item.find("a") else None
        title = clean_text(link.get_text(" ", strip=True)) if link else ""
        detail_url = ""
        if link and link.get("href"):
            detail_url = urljoin(BASE_URL, link["href"])

        if not title:
            # Try to extract title from first strong/b element
            strong = item.find(["strong", "b"])
            if strong:
                title = clean_text(strong.get_text(" ", strip=True))
            else:
                lines = [l.strip() for l in text.split("\n") if l.strip()]
                title = lines[0] if lines else ""

        if not title:
            continue

        # Parse dates and metadata
        pub_date = ""
        eff_date = ""
        status_text = ""

        pub_match = re.search(r"(\d{4}-\d{2}-\d{2})\s*(?:公布|发布)", text)
        eff_match = re.search(r"(\d{4}-\d{2}-\d{2})\s*施行", text)
        if pub_match:
            pub_date = pub_match.group(1)
        if eff_match:
            eff_date = eff_match.group(1)
        if not pub_date and not eff_date:
            date_matches = re.findall(r"(\d{4}-\d{2}-\d{2})", text)
            if date_matches:
                pub_date = date_matches[0]
                if len(date_matches) > 1:
                    eff_date = date_matches[1]

        # Extract validity status from dedicated status element first, then non-title lines
        status_node = item.select_one(".status, .effect, .sxx, .tag, span[class*='status']")
        status_scope = (
            clean_text(status_node.get_text(" ", strip=True))
            if status_node
            else "\n".join(
                l.strip() for l in text.split("\n") if l.strip() and l.strip() != title
            )
        )
        for candidate_label, normalized in (
            ("已废止", "已废止"),
            ("已失效", "已废止"),
            ("失效", "已废止"),
            ("尚未生效", "尚未生效"),
            ("已修改", "已修改"),
            ("现行有效", "现行有效"),
        ):
            if candidate_label in status_scope:
                status_text = normalized
                break

        records.append(
            {
                "source": "moj_law",
                "title": title,
                "detail_url": detail_url,
                "publish_date": pub_date,
                "effective_date": eff_date,
                "status": status_text,
                "raw_text_snippet": text[:200],
            }
        )

    return records, total_pages


# ---------------------------------------------------------------------------
# Detail page parsing
# ---------------------------------------------------------------------------


def fetch_detail(detail_url: str, timeout: int = 30) -> dict:
    """Fetch and parse a regulation detail page."""
    detail_url = validate_source_url(detail_url, ALLOWED_HOSTS)
    if BeautifulSoup is None:
        raise RuntimeError("beautifulsoup4 is required: pip install beautifulsoup4")

    cache_key = _cache._key("detail", detail_url)
    cached = _cache.get(cache_key, max_age=86400)
    if cached:
        return cached

    resp = http_request("GET", detail_url, headers=HEADERS, timeout=timeout)
    resp.encoding = "utf-8"

    result = {
        "url": detail_url,
        "title": "",
        "content_text": "",
        "full_html": resp.text,
    }

    soup = BeautifulSoup(resp.text, "html.parser")
    title_node = (
        soup.select_one("h1")
        or soup.select_one(".article-title")
        or soup.select_one(".title")
        or soup.select_one("h2")
    )
    if title_node:
        result["title"] = clean_text(title_node.get_text(" ", strip=True))

    content_node = (
        soup.select_one(".article-content")
        or soup.select_one(".content")
        or soup.select_one("#content")
        or soup.select_one(".pages_content")
        or soup.select_one("main")
    )
    if content_node:
        for tag in content_node.select("script, style"):
            tag.decompose()
        result["content_text"] = clean_multiline_text(content_node.get_text("\n", strip=True))

    if result["title"] or result["content_text"]:
        _cache.set(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Search and collect
# ---------------------------------------------------------------------------


def search_collect(
    keyword: str,
    max_items: int = 20,
    search_range: str = "title",
    status: str = "all",
    timeout: int = 30,
) -> list[dict]:
    """Search and collect results across paginated pages."""
    records = []
    page = 1
    page_size = min(max_items, 10)
    total_pages = 1

    while len(records) < max_items and page <= total_pages:
        html = fetch_search_page(
            keyword,
            page=page,
            page_size=page_size,
            search_range=search_range,
            status=status,
            timeout=timeout,
        )
        items, total_pages = parse_search_results(html)

        if not items:
            break

        for item in items:
            if len(records) >= max_items:
                break
            records.append(item)

        page += 1

    return records


# ---------------------------------------------------------------------------
# Output / report
# ---------------------------------------------------------------------------


def save_results(records: list[dict], output_dir: Path, keyword: str = "") -> Path:
    """Save search results to output directory."""
    output_root = ensure_dir(
        output_dir / sanitize_filename(f"moj_law_{keyword or 'all'}", "moj_law")
    )
    write_jsonl(output_root / "metadata.jsonl", records)
    write_csv(output_root / "metadata.csv", records)

    status_counts = {}
    for row in records:
        s = row.get("status", "") or "未知"
        status_counts[s] = status_counts.get(s, 0) + 1

    stats = {
        "source": "moj_law",
        "keyword": keyword,
        "record_count": len(records),
        "status_distribution": dict(sorted(status_counts.items(), key=lambda x: -x[1])),
    }
    write_json(output_root / "stats_report.json", stats)

    md = render_markdown_report(
        f"司法部行政法规库统计报告 - {keyword or '全部'}",
        [
            ("概览", {"keyword": keyword, "record_count": len(records)}),
            ("时效性分布", stats["status_distribution"]),
        ],
    )
    write_text(output_root / "stats_report.md", md)
    write_json(
        output_root / "summary.json", {"source": "moj_law", "count": len(records)}
    )
    return output_root


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="司法部行政法规库搜索/下载工具",
        epilog=(
            "Examples:\n"
            "  python moj_law_crawler.py --search '营商环境'\n"
            "  python moj_law_crawler.py --search '行政复议' --range content\n"
            "  python moj_law_crawler.py --search '行政处罚' --status effective --size 50\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--search", metavar="KEYWORD", help="Search keyword")
    parser.add_argument(
        "--range",
        choices=["title", "content"],
        default="title",
        help="Search range: title (default) or content",
    )
    parser.add_argument(
        "--status",
        choices=["all", "effective", "invalid"],
        default="all",
        help="Filter by effectiveness status",
    )
    parser.add_argument("--size", type=int, default=20, help="Max items (default: 20)")
    parser.add_argument("--info", metavar="URL", help="Fetch detail page")
    parser.add_argument(
        "--output",
        "-o",
        default="./moj_law_output",
        help="Output directory (default: ./moj_law_output)",
    )
    parser.add_argument(
        "--rate-limit", choices=["auto", "off", "fixed", "adaptive"], default="auto"
    )
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--cache-stats", action="store_true")
    parser.add_argument("--cache-clear", action="store_true")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.size <= 0:
        parser.error("--size must be a positive integer")
    if args.timeout <= 0:
        parser.error("--timeout must be a positive integer")

    if BeautifulSoup is None:
        print("Error: pip install beautifulsoup4", file=sys.stderr)
        return 1

    if args.no_cache:
        _cache.enabled = False
    if args.cache_stats:
        stats = _cache.stats()
        print(f"Cache: {stats['entries']} entries, {stats['size_kb']} KB")
        print(f"Location: {_cache.dir}")
        return 0
    if args.cache_clear:
        _cache.clear()
        print("Cache cleared.")
        return 0

    if args.info:
        limiter, forced = init_limiter(args.rate_limit)
        limiter.init_for_task(estimated_requests=1, forced_mode=forced)
        try:
            detail = fetch_detail(args.info, timeout=args.timeout)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        # Omit bulky raw HTML from CLI stdout output
        display = {k: v for k, v in detail.items() if k != "full_html"}
        print(json.dumps(display, ensure_ascii=False, indent=2))
        limiter.print_summary()
        return 0

    if not args.search:
        parser.print_help()
        return 1

    output_dir = Path(args.output).expanduser().resolve()
    logger = setup_logger(output_dir, name="moj_law_crawler")

    limiter, forced = init_limiter(args.rate_limit)
    limiter.init_for_task(
        estimated_requests=max(1, args.size // 10 + 1), forced_mode=forced
    )

    logger.info(
        "Start: keyword=%s, range=%s, status=%s, size=%d",
        args.search,
        args.range,
        args.status,
        args.size,
    )

    try:
        records = search_collect(
            keyword=args.search,
            max_items=args.size,
            search_range=args.range,
            status=args.status,
            timeout=args.timeout,
        )
    except Exception as e:
        logger.error("Search failed: %s", e)
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if not records:
        print("No results found.")
        return 0

    print(f"Found {len(records)} results:")
    for i, rec in enumerate(records, 1):
        print(f"  {i}. {rec['title']}")
        if rec.get("publish_date"):
            print(f"     公布日期: {rec['publish_date']}")
        if rec.get("effective_date"):
            print(f"     施行日期: {rec['effective_date']}")
        if rec.get("status"):
            print(f"     状态: {rec['status']}")
        if rec.get("detail_url"):
            print(f"     链接: {rec['detail_url']}")
        print()

    saved_root = save_results(records, output_dir, keyword=args.search)
    print(f"Results saved to: {saved_root}")
    limiter.print_summary()
    logger.info("Done: %d records", len(records))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
