#!/usr/bin/env python3
"""
Download/search policies from the State Council Policy Document Library (国务院政策文件库).

Source: https://sousuo.www.gov.cn/zcwjk/policyDocumentLibrary
API:    GET /search-gov/data

Usage:
  python gov_policy_library.py --search "营商环境" --size 20
  python gov_policy_library.py --search "营商环境" --range content --size 50
  python gov_policy_library.py --search "营商环境" --category 国务院文件 --size 100
  python gov_policy_library.py --info "https://www.gov.cn/gongbao/content/2024/content_12345.htm"
  python gov_policy_library.py --search "放管服" --year 2024 --size 50
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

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

ALLOWED_HOSTS = ("gov.cn",)
_CST = timezone(timedelta(hours=8))

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

BASE_URL = "https://sousuo.www.gov.cn"
SEARCH_API = "/search-gov/data"
HEADERS = create_crawler_headers()

# Category filter mapping (from the page UI)
CATEGORY_MAP = {
    "全部": "",
    "国务院文件": "gongwen",
    "国务院部门文件": "bumenfile",
    "解读": "otherfile",
}

SORT_MAP = {
    "score": "score",
    "time": "pubtime",
}

_cache = get_cache("gov-policy-lib")


# ---------------------------------------------------------------------------
# Search API
# ---------------------------------------------------------------------------


def search_policies(
    keyword: str,
    page: int = 0,
    size: int = 10,
    search_field: str = "title",
    sort: str = "score",
    topic: str = "zhengcelibrary",
    category: str = "",
    year: str = "",
    department: str = "",
    timeout: int = 30,
) -> dict:
    """Search the State Council Policy Document Library.

    Args:
        keyword: Search query
        page: Page number (0-based)
        size: Results per page (default 10)
        search_field: 'title' or 'content'
        sort: 'score' or 'pubtime'
        topic: Search topic (default 'zhengcelibrary')
        category: Document category filter
        year: Filter by publication year (e.g., '2024')
        department: Filter by department name
    """
    resolved_sort = SORT_MAP.get(sort, sort)
    cache_key = _cache._key(
        "search",
        keyword,
        str(page),
        str(size),
        search_field,
        resolved_sort,
        topic,
        category,
        year,
        department,
    )
    cached = _cache.get(cache_key, max_age=1800)
    if cached:
        return cached

    params = {
        "t": topic,
        "q": keyword,
        "searchfield": search_field,
        "sort": resolved_sort,
        "sortType": 1,
        "p": page,
        "n": size,
        "type": "gwyzcwjk",
    }
    if category:
        params["childtype"] = category
    if year:
        params["pubtimeyear"] = year
    if department:
        params["bmfl"] = department

    resp = http_request(
        "GET",
        f"{BASE_URL}{SEARCH_API}",
        params=params,
        headers=HEADERS,
        timeout=timeout,
    )
    data = resp.json()
    if isinstance(data, dict) and data.get("code") == 200:
        _cache.set(cache_key, data)
    return data


def _format_pubtime(value) -> str:
    """Format pubtime which may be a date string or 10/13-digit epoch timestamp."""
    if value is None or value == "":
        return ""
    text = clean_text(value)
    if re.fullmatch(r"\d{13}", text):
        try:
            dt = datetime.fromtimestamp(int(text) / 1000.0, tz=_CST)
            return dt.strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return text
    if re.fullmatch(r"\d{10}", text):
        try:
            dt = datetime.fromtimestamp(int(text), tz=_CST)
            return dt.strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return text
    return text


def parse_search_results(data: dict) -> list[dict]:
    """Extract search results from API response."""
    results = []
    if not isinstance(data, dict) or data.get("code") != 200:
        return results

    search_vo = data.get("searchVO") or {}
    cat_map = search_vo.get("catMap") or {}

    for cat_name, cat_data in cat_map.items():
        if not isinstance(cat_data, dict):
            continue
        items = cat_data.get("listVO") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = clean_text(item.get("title", ""))
            if not title:
                continue
            raw_url = item.get("url") or item.get("piclinksurl") or ""
            pub_time = clean_text(item.get("pubtimeStr", "")) or _format_pubtime(
                item.get("pubtime", "")
            )
            department = clean_text(
                item.get("puborg") or item.get("fwdw") or item.get("source") or ""
            )
            results.append(
                {
                    "source": "gov_policy_library",
                    "category": cat_name,
                    "title": title,
                    "url": raw_url,
                    "code": item.get("code", ""),
                    "pcode": item.get("pcode", ""),
                    "pub_time": pub_time,
                    "summary": clean_text(item.get("summary", "")),
                    "content": clean_text(item.get("content", "")),
                    "department": department,
                }
            )

    return results


def get_facet_info(data: dict) -> dict:
    """Extract facet/filter information from search response."""
    search_vo = data.get("searchVO", {})
    extend = search_vo.get("extendresult", {})
    return {
        "group_map": extend.get("groupMap", {}),
        "facet_map": extend.get("facetMap", {}),
        "total_count": search_vo.get("totalCount", 0),
    }


# ---------------------------------------------------------------------------
# Detail page parsing (for --info flag)
# ---------------------------------------------------------------------------


def fetch_detail_page(url: str, timeout: int = 30) -> dict:
    """Fetch and parse a policy detail page."""
    url = validate_source_url(url, ALLOWED_HOSTS)
    if BeautifulSoup is None:
        raise RuntimeError("beautifulsoup4 is required: pip install beautifulsoup4")

    cache_key = _cache._key("detail", url)
    cached = _cache.get(cache_key, max_age=86400)
    if cached:
        return cached

    resp = http_request("GET", url, headers=HEADERS, timeout=timeout)
    resp.encoding = "utf-8"

    result = {
        "url": url,
        "title": "",
        "content_text": "",
        "publish_date": "",
        "source": "",
    }

    soup = BeautifulSoup(resp.text, "html.parser")

    # Try common title selectors
    title_node = (
        soup.select_one("h1")
        or soup.select_one(".article-title")
        or soup.select_one(".title")
        or soup.select_one("h2")
    )
    if title_node:
        result["title"] = clean_text(title_node.get_text(" ", strip=True))

    # Try content selectors
    content_node = (
        soup.select_one(".article-content")
        or soup.select_one(".content")
        or soup.select_one("#content")
        or soup.select_one(".pages_content")
    )
    if content_node:
        for tag in content_node.select("script, style"):
            tag.decompose()
        result["content_text"] = clean_multiline_text(content_node.get_text("\n", strip=True))

    # Try date
    date_node = soup.select_one(".date, .time, .pub-date, .publish-time")
    if date_node:
        result["publish_date"] = clean_text(date_node.get_text(" ", strip=True))

    # Try source
    source_node = soup.select_one(".source, .origin")
    if source_node:
        result["source"] = clean_text(source_node.get_text(" ", strip=True))

    if result["title"] or result["content_text"]:
        _cache.set(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Search and collect
# ---------------------------------------------------------------------------


def _extract_total_count(data: dict) -> int:
    search_vo = (data or {}).get("searchVO") or {}
    top_total = int(search_vo.get("totalCount") or 0)
    if top_total > 0:
        return top_total
    cat_map = search_vo.get("catMap") or {}
    return sum(
        int(cat_data.get("totalCount") or 0)
        for cat_data in cat_map.values()
        if isinstance(cat_data, dict)
    )


def search_collect(
    keyword: str,
    max_items: int = 20,
    search_field: str = "title",
    sort: str = "score",
    topic: str = "zhengcelibrary",
    category: str = "",
    year: str = "",
    department: str = "",
    timeout: int = 30,
) -> list[dict]:
    """Search and collect results across paginated results."""
    if max_items <= 0:
        return []
    records = []
    seen_keys: set[str] = set()
    page = 0
    page_size = min(max_items, 50)  # Fetch up to 50 per page

    while len(records) < max_items:
        data = search_policies(
            keyword,
            page=page,
            size=page_size,
            search_field=search_field,
            sort=sort,
            topic=topic,
            category=category,
            year=year,
            department=department,
            timeout=timeout,
        )
        items = parse_search_results(data)
        if not items:
            break

        added_this_page = 0
        for item in items:
            if len(records) >= max_items:
                break
            dedup_key = item.get("url") or f"{item.get('category')}:{item.get('title')}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            records.append(item)
            added_this_page += 1

        if added_this_page == 0:
            break

        search_vo = (data or {}).get("searchVO") or {}
        total_pages = int(search_vo.get("totalpage") or 0)
        total = _extract_total_count(data)
        if total_pages > 0 and page + 1 >= total_pages:
            break
        if total > 0 and len(records) >= total:
            break
        if total == 0 and total_pages == 0 and len(items) < page_size:
            break
        page += 1

    return records


# ---------------------------------------------------------------------------
# Output / report
# ---------------------------------------------------------------------------


def save_results(records: list[dict], output_dir: Path, keyword: str = "") -> Path:
    """Save search results to output directory."""
    output_root = ensure_dir(
        output_dir / sanitize_filename(f"gov_policy_{keyword or 'all'}", "gov_policy")
    )
    write_jsonl(output_root / "metadata.jsonl", records)
    write_csv(output_root / "metadata.csv", records)

    # Generate stats
    dept_counts = {}
    cat_counts = {}
    year_counts = {}
    for row in records:
        dept = row.get("department", "") or "未知"
        dept_counts[dept] = dept_counts.get(dept, 0) + 1
        cat = row.get("category", "") or "未知"
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        pub_time = _format_pubtime(row.get("pub_time", ""))
        year_match = re.search(r"\b((?:19|20)\d{2})\b", pub_time)
        if year_match:
            y = year_match.group(1)
            year_counts[y] = year_counts.get(y, 0) + 1

    stats = {
        "source": "gov_policy_library",
        "keyword": keyword,
        "record_count": len(records),
        "department_distribution": dict(
            sorted(dept_counts.items(), key=lambda x: -x[1])
        ),
        "category_distribution": dict(sorted(cat_counts.items(), key=lambda x: -x[1])),
        "year_distribution": dict(sorted(year_counts.items())),
    }
    write_json(output_root / "stats_report.json", stats)

    md = render_markdown_report(
        f"国务院政策文件库统计报告 - {keyword or '全部'}",
        [
            ("概览", {"keyword": keyword, "record_count": len(records)}),
            ("发文机关分布", stats["department_distribution"]),
            ("分类分布", stats["category_distribution"]),
            ("发布年份分布", stats["year_distribution"]),
        ],
    )
    write_text(output_root / "stats_report.md", md)
    write_json(
        output_root / "summary.json",
        {"source": "gov_policy_library", "count": len(records)},
    )
    return output_root


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="国务院政策文件库搜索/下载工具",
        epilog=(
            "Examples:\n"
            "  python gov_policy_library.py --search '营商环境'\n"
            "  python gov_policy_library.py --search '放管服' --range content --size 50\n"
            "  python gov_policy_library.py --search '国务院' --category 国务院文件 --size 100\n"
            "  python gov_policy_library.py --info 'https://www.gov.cn/gongbao/content/xxx.htm'\n"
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
    parser.add_argument("--info", metavar="URL", help="Fetch detail page")
    parser.add_argument("--size", type=int, default=20, help="Max items (default: 20)")
    parser.add_argument(
        "--sort",
        choices=["score", "time"],
        default="score",
        help="Sort by score or time (default: score)",
    )
    parser.add_argument(
        "--category",
        choices=["全部", "国务院文件", "国务院部门文件", "解读"],
        default="",
        help="Filter by document category",
    )
    parser.add_argument("--year", help="Filter by publication year (e.g., 2024)")
    parser.add_argument("--department", help="Filter by department name")
    parser.add_argument(
        "--output",
        "-o",
        default="./gov_policy_output",
        help="Output directory (default: ./gov_policy_output)",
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
        if BeautifulSoup is None:
            print("Error: pip install beautifulsoup4", file=sys.stderr)
            return 1
        limiter, forced = init_limiter(args.rate_limit)
        limiter.init_for_task(estimated_requests=1, forced_mode=forced)
        try:
            detail = fetch_detail_page(args.info, timeout=args.timeout)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        print(json.dumps(detail, ensure_ascii=False, indent=2))
        limiter.print_summary()
        return 0

    if not args.search:
        parser.print_help()
        return 1

    output_dir = Path(args.output).expanduser().resolve()
    logger = setup_logger(output_dir, name="gov_policy_library")

    limiter, forced = init_limiter(args.rate_limit)
    limiter.init_for_task(
        estimated_requests=max(1, args.size // 50 + 1), forced_mode=forced
    )

    search_field = "content" if args.range == "content" else "title"
    cat_key = CATEGORY_MAP.get(args.category, "")
    sort_key = SORT_MAP.get(args.sort, "score")

    logger.info(
        "Start: keyword=%s, field=%s, category=%s, size=%d",
        args.search,
        search_field,
        args.category,
        args.size,
    )

    try:
        records = search_collect(
            keyword=args.search,
            max_items=args.size,
            search_field=search_field,
            sort=sort_key,
            category=cat_key,
            year=args.year or "",
            department=args.department or "",
            timeout=args.timeout,
        )
    except Exception as e:
        logger.error("Search failed: %s", e)
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if not records:
        print("No results found.")
        return 0

    # Print summary
    print(f"Found {len(records)} results:")
    for i, rec in enumerate(records, 1):
        print(f"  {i}. {rec['title']}")
        if rec.get("pcode"):
            print(f"     文号: {rec['pcode']}")
        if rec.get("department"):
            print(f"     发文机关: {rec['department']}")
        if rec.get("pub_time"):
            print(f"     时间: {rec['pub_time']}")
        if rec.get("url"):
            print(f"     链接: {rec['url']}")
        print()

    # Save
    saved_root = save_results(records, output_dir, keyword=args.search)
    print(f"Results saved to: {saved_root}")
    limiter.print_summary()
    logger.info("Done: %d records", len(records))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
