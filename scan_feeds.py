#!/usr/bin/env python3
"""Scan RSS feeds and surface potentially interesting new papers by keyword score."""

from __future__ import annotations

import argparse
import calendar
import hashlib
import html
import json
import re
import sys
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

try:
    import feedparser
except ImportError as exc:  # pragma: no cover - runtime dependency guard
    raise SystemExit("Missing dependency: feedparser. Install with `pip install feedparser`.") from exc

try:
    import yaml
except ImportError as exc:  # pragma: no cover - runtime dependency guard
    raise SystemExit("Missing dependency: pyyaml. Install with `pip install pyyaml`.") from exc


DEFAULT_CONFIG: dict[str, Any] = {
    "feeds": [],
    "feed_labels": {},
    "keywords": {},
    "exclude_keywords": [],
    "threshold": 2,
    "max_items_per_feed": 40,
    "state_file": "state.json",
    "output_file": "today_hits.md",
    "html_output_file": "today_hits.html",
    "open_html_after_scan": True,
    "enable_title_translation": True,
    "translation_source_lang": "auto",
    "translation_target_lang": "zh-CN",
    "translation_timeout_sec": 8,
    "translation_cache_file": "title_translation_cache.json",
    "library_file": "library_index.json",
    "max_translation_cache_items": 20000,
    "max_state_items": 5000,
    "arxiv_use_api_full_scan": True,
    "arxiv_max_items": 200,
    "arxiv_api_batch_size": 200,
}


@dataclass
class ScanEntry:
    article_id: str
    title: str
    title_zh: str
    link: str
    feed_url: str
    published: datetime | None
    score: int
    matched_keywords: list[str]
    status: str
    is_new: bool


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scan RSS feeds with weighted keywords.")
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to YAML config file. Default: config.yaml",
    )
    return parser.parse_args()


def resolve_config_path(raw_path: str) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate

    cwd_candidate = (Path.cwd() / candidate).resolve()
    if cwd_candidate.exists():
        return cwd_candidate

    script_candidate = (Path(__file__).resolve().parent / candidate).resolve()
    return script_candidate


def resolve_path_from_base(raw_path: str, base_dir: Path) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    return (base_dir / candidate).resolve()


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"Config file not found: {path}")

    with path.open("r", encoding="utf-8-sig") as handle:
        loaded = yaml.safe_load(handle) or {}

    if not isinstance(loaded, dict):
        raise SystemExit("Config file must be a YAML object.")

    config = dict(DEFAULT_CONFIG)
    config.update(loaded)

    feeds = config.get("feeds", [])
    if not isinstance(feeds, list) or not feeds:
        raise SystemExit("Config `feeds` must be a non-empty list of RSS URLs.")

    config["feeds"] = [str(item).strip() for item in feeds if str(item).strip()]
    if not config["feeds"]:
        raise SystemExit("Config `feeds` cannot be empty after cleanup.")

    config["feed_labels"] = normalize_feed_labels(config.get("feed_labels", {}))
    config["keywords"] = normalize_keywords(config.get("keywords", {}))
    config["exclude_keywords"] = normalize_keyword_list(config.get("exclude_keywords", []))
    config["threshold"] = int(config.get("threshold", 2))
    config["max_items_per_feed"] = max(1, int(config.get("max_items_per_feed", 40)))
    config["max_state_items"] = max(100, int(config.get("max_state_items", 5000)))
    config["translation_timeout_sec"] = max(2, int(config.get("translation_timeout_sec", 8)))
    config["max_translation_cache_items"] = max(1000, int(config.get("max_translation_cache_items", 20000)))
    config["arxiv_max_items"] = max(1, int(config.get("arxiv_max_items", 200)))
    config["arxiv_api_batch_size"] = max(1, int(config.get("arxiv_api_batch_size", 200)))
    config["translation_source_lang"] = str(config.get("translation_source_lang", "auto")).strip() or "auto"
    config["translation_target_lang"] = str(config.get("translation_target_lang", "zh-CN")).strip() or "zh-CN"
    config["enable_title_translation"] = normalize_bool(
        config.get("enable_title_translation", True),
        "enable_title_translation",
    )
    config["open_html_after_scan"] = normalize_bool(
        config.get("open_html_after_scan", True),
        "open_html_after_scan",
    )
    config["arxiv_use_api_full_scan"] = normalize_bool(
        config.get("arxiv_use_api_full_scan", True),
        "arxiv_use_api_full_scan",
    )

    return config


def normalize_keywords(raw: Any) -> dict[str, int]:
    if isinstance(raw, dict):
        output: dict[str, int] = {}
        for key, value in raw.items():
            keyword = str(key).strip().lower()
            if not keyword:
                continue
            try:
                weight = int(value)
            except (TypeError, ValueError):
                weight = 1
            output[keyword] = max(weight, 1)
        return output

    if isinstance(raw, list):
        return {str(item).strip().lower(): 1 for item in raw if str(item).strip()}

    raise SystemExit("Config `keywords` must be a mapping or a list.")


def normalize_keyword_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise SystemExit("Config `exclude_keywords` must be a list.")
    return [str(item).strip().lower() for item in raw if str(item).strip()]


def normalize_feed_labels(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SystemExit("Config `feed_labels` must be a mapping.")
    labels: dict[str, str] = {}
    for key, value in raw.items():
        url = str(key).strip()
        label = str(value).strip()
        if url and label:
            labels[url] = label
    return labels


def normalize_bool(raw: Any, key_name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("1", "true", "yes", "y", "on"):
            return True
        if lowered in ("0", "false", "no", "n", "off"):
            return False
    raise SystemExit(f"Config `{key_name}` must be a boolean.")


def load_translation_cache(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    cache: dict[str, str] = {}
    for key, value in data.items():
        key_str = str(key).strip()
        value_str = str(value).strip()
        if key_str:
            cache[key_str] = value_str
    return cache


def load_library(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"updated_at": "", "articles": {}}
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {"updated_at": "", "articles": {}}
    if not isinstance(data, dict):
        return {"updated_at": "", "articles": {}}
    articles = data.get("articles", {})
    if not isinstance(articles, dict):
        articles = {}
    return {
        "updated_at": str(data.get("updated_at", "")),
        "articles": articles,
    }


def save_library(path: Path, library: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8-sig") as handle:
        json.dump(library, handle, ensure_ascii=False, indent=2)


def update_library_index(
    library: dict[str, Any],
    fetched_entries: list[ScanEntry],
    feed_title_map: dict[str, str],
    generated_at: str,
) -> dict[str, Any]:
    articles = library.get("articles")
    if not isinstance(articles, dict):
        articles = {}
        library["articles"] = articles

    for item in fetched_entries:
        existing_raw = articles.get(item.article_id)
        existing = existing_raw if isinstance(existing_raw, dict) else {}
        seen_count = int(existing.get("seen_count", 0)) + 1
        hit_count = int(existing.get("hit_count", 0))
        if item.status == "命中":
            hit_count += 1

        first_seen = str(existing.get("first_seen", generated_at)) or generated_at
        feed_title = feed_title_map.get(item.feed_url, item.feed_url)
        published = item.published.isoformat() if item.published else ""
        articles[item.article_id] = {
            "title": item.title,
            "title_zh": item.title_zh,
            "link": item.link,
            "feed_url": item.feed_url,
            "feed_title": feed_title,
            "published_utc": published,
            "first_seen": first_seen,
            "last_seen": generated_at,
            "seen_count": seen_count,
            "hit_count": hit_count,
            "latest_score": item.score,
            "latest_status": item.status,
            "latest_keywords": item.matched_keywords,
        }

    library["updated_at"] = generated_at
    return library


def build_library_groups(library: dict[str, Any]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    articles = library.get("articles", {})
    if not isinstance(articles, dict):
        return []

    for value in articles.values():
        if not isinstance(value, dict):
            continue
        feed_url = str(value.get("feed_url", "")).strip()
        if not feed_url:
            continue
        feed_title = str(value.get("feed_title", feed_url)).strip() or feed_url
        group = groups.setdefault(
            feed_url,
            {
                "feed_url": feed_url,
                "feed_title": feed_title,
                "article_total": 0,
                "hit_total": 0,
                "last_seen": "",
            },
        )
        group["article_total"] += 1
        if int(value.get("hit_count", 0)) > 0:
            group["hit_total"] += 1
        last_seen = str(value.get("last_seen", ""))
        if last_seen and last_seen > str(group["last_seen"]):
            group["last_seen"] = last_seen

    output = list(groups.values())
    output.sort(key=lambda x: (-int(x["article_total"]), x["feed_title"].lower()))
    return output


def save_translation_cache(path: Path, cache: dict[str, str], max_items: int) -> None:
    if len(cache) > max_items:
        trimmed_keys = list(cache.keys())[-max_items:]
        cache = {key: cache[key] for key in trimmed_keys}
    with path.open("w", encoding="utf-8-sig") as handle:
        json.dump(cache, handle, ensure_ascii=False, indent=2)


def translate_title(
    title: str,
    cache: dict[str, str],
    enabled: bool,
    source_lang: str,
    target_lang: str,
    timeout_sec: int,
) -> str:
    normalized = title.strip()
    if not normalized:
        return ""

    if normalized in cache:
        cached = cache[normalized]
        if "[ASAP]" in normalized:
            cached = cached.replace("[尽快]", "[ASAP]").replace("【尽快】", "[ASAP]")
            cache[normalized] = cached
        return cached

    if not enabled:
        cache[normalized] = normalized
        return normalized

    translated = normalized
    query = urlencode(
        {
            "client": "gtx",
            "sl": source_lang,
            "tl": target_lang,
            "dt": "t",
            "q": normalized,
        }
    )
    url = f"https://translate.googleapis.com/translate_a/single?{query}"
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urlopen(request, timeout=timeout_sec) as response:
            payload = response.read().decode("utf-8")
        parsed = json.loads(payload)
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], list):
            segments: list[str] = []
            for item in parsed[0]:
                if isinstance(item, list) and item and isinstance(item[0], str):
                    segments.append(item[0])
            candidate = "".join(segments).strip()
            if candidate:
                translated = candidate
    except Exception:
        translated = normalized

    if "[ASAP]" in normalized:
        translated = translated.replace("[尽快]", "[ASAP]").replace("【尽快】", "[ASAP]")

    cache[normalized] = translated
    return translated


def load_state(path: Path) -> tuple[list[str], set[str]]:
    if not path.exists():
        return [], set()

    with path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)

    seen_list = data.get("seen_ids", [])
    if not isinstance(seen_list, list):
        return [], set()

    normalized = [str(item) for item in seen_list if str(item)]
    return normalized, set(normalized)


def save_state(path: Path, seen_list: list[str]) -> None:
    payload = {
        "updated_at": now_local_iso(),
        "seen_ids": seen_list,
    }
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=True, indent=2)


def now_local_iso() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def parse_entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed:
            return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
    return None


def build_article_id(title: str, link: str, published: datetime | None) -> str:
    basis = "|".join([title.strip(), link.strip(), published.isoformat() if published else ""])
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]


def score_title(title: str, keyword_weights: dict[str, int], excluded: list[str]) -> tuple[int, list[str], bool]:
    title_lower = title.lower()

    for blocked in excluded:
        if blocked in title_lower:
            return 0, [], True

    score = 0
    matched: list[str] = []
    for keyword, weight in keyword_weights.items():
        if keyword in title_lower:
            score += weight
            matched.append(keyword)

    matched.sort()
    return score, matched, False


def status_priority(status: str) -> int:
    order = {
        "命中": 0,
        "未命中": 1,
        "排除词过滤": 2,
    }
    return order.get(status, 9)


def sort_key(entry: ScanEntry) -> tuple[int, int, float, str]:
    published_ts = entry.published.timestamp() if entry.published else 0.0
    return (
        status_priority(entry.status),
        -entry.score,
        -published_ts,
        entry.title.lower(),
    )


def fetched_sort_key(entry: ScanEntry) -> tuple[int, float, int, int, str]:
    published_ts = entry.published.timestamp() if entry.published else 0.0
    return (
        0 if entry.is_new else 1,
        -published_ts,
        status_priority(entry.status),
        -entry.score,
        entry.title.lower(),
    )


def freshness_label(entry: ScanEntry) -> str:
    return "新发现" if entry.is_new else "已记录"


def combined_status(entry: ScanEntry) -> str:
    return f"{freshness_label(entry)}-{entry.status}"


def normalize_display_text(text: str) -> str:
    # Normalize a few symbols for more consistent browser/markdown rendering.
    return text.replace("\u2212", "-").replace("\xa0", " ")


def escape_markdown_text(text: str) -> str:
    normalized = normalize_display_text(text)
    # Escape markdown special chars so titles like `${e}^{+}{e}^{−}$` render literally.
    return re.sub(r"([\\`*_{}\[\]()$])", r"\\\1", normalized)


def extract_arxiv_category(feed_url: str) -> str | None:
    parsed = urlparse(feed_url)
    if parsed.netloc.lower() != "rss.arxiv.org":
        return None
    path_parts = [part for part in parsed.path.split("/") if part]
    if len(path_parts) >= 2 and path_parts[0].lower() == "rss":
        return path_parts[1].strip()
    query = parse_qs(parsed.query)
    category = (query.get("category") or [""])[0].strip()
    return category or None


def fetch_arxiv_entries_via_api(
    feed_url: str,
    category: str,
    target_items: int,
    batch_size: int,
) -> tuple[list[dict[str, Any]], int, bool, str]:
    endpoint = "https://export.arxiv.org/api/query"
    effective_target = max(1, target_items)
    effective_batch = max(1, min(batch_size, 1000))
    collected: list[dict[str, Any]] = []
    total_available = 0
    feed_title = f"arXiv {category}"
    start = 0

    while len(collected) < effective_target:
        page_size = min(effective_batch, effective_target - len(collected))
        query = urlencode(
            {
                "search_query": f"cat:{category}",
                "start": start,
                "max_results": page_size,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }
        )
        api_url = f"{endpoint}?{query}"
        parsed = feedparser.parse(api_url)
        if getattr(parsed, "bozo", False):
            print(f"[warn] arXiv API parser reported issues for: {api_url}", file=sys.stderr)

        if start == 0:
            title_candidate = str(getattr(parsed, "feed", {}).get("title", "")).strip()
            if title_candidate:
                feed_title = title_candidate
            total_raw = getattr(parsed, "feed", {}).get("opensearch_totalresults", 0)
            try:
                total_available = int(str(total_raw).strip())
            except (TypeError, ValueError):
                total_available = 0

        entries = list(parsed.entries)
        if not entries:
            break

        for entry in entries:
            title = str(entry.get("title", "")).strip()
            link = str(entry.get("link", "")).strip() or str(entry.get("id", "")).strip()
            published = parse_entry_datetime(entry)
            if not title:
                continue
            collected.append(
                {
                    "title": title,
                    "link": link,
                    "published": published,
                    "feed_url": feed_url,
                }
            )
            if len(collected) >= effective_target:
                break

        if len(entries) < page_size:
            break
        start += len(entries)

    if total_available <= 0:
        total_available = len(collected)

    local_limit_hit = total_available > len(collected)
    return collected, total_available, local_limit_hit, feed_title


def fetch_feed_entries(
    feed_url: str,
    max_items: int,
    arxiv_use_api_full_scan: bool,
    arxiv_max_items: int,
    arxiv_api_batch_size: int,
) -> tuple[list[dict[str, Any]], int, bool, str]:
    arxiv_category = extract_arxiv_category(feed_url)
    if arxiv_use_api_full_scan and arxiv_category:
        target_items = max(max_items, arxiv_max_items)
        return fetch_arxiv_entries_via_api(
            feed_url=feed_url,
            category=arxiv_category,
            target_items=target_items,
            batch_size=arxiv_api_batch_size,
        )

    parsed = feedparser.parse(feed_url)
    if getattr(parsed, "bozo", False):
        print(f"[warn] Feed parser reported issues for: {feed_url}", file=sys.stderr)

    feed_title = str(getattr(parsed, "feed", {}).get("title", "")).strip()
    if not feed_title:
        feed_title = feed_url

    total_returned = len(parsed.entries)
    local_limit_hit = total_returned > max_items
    output: list[dict[str, Any]] = []
    for entry in parsed.entries[:max_items]:
        title = str(entry.get("title", "")).strip()
        link = str(entry.get("link", "")).strip()
        published = parse_entry_datetime(entry)

        if not title:
            continue

        output.append({
            "title": title,
            "link": link,
            "published": published,
            "feed_url": feed_url,
        })

    return output, total_returned, local_limit_hit, feed_title


def render_feed_stats_markdown(feed_stats: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    lines.append("## Feed 返回统计")
    lines.append("")
    if not feed_stats:
        lines.append("无 Feed 统计。")
        lines.append("")
        return lines
    for idx, stat in enumerate(feed_stats, start=1):
        feed_title = escape_markdown_text(str(stat.get("feed_title", stat["feed_url"])))
        feed_url = escape_markdown_text(str(stat["feed_url"]))
        lines.append(f"{idx}. {feed_title}")
        lines.append(f"   - Feed URL: {feed_url}")
        lines.append(f"   - RSS 返回条目: {stat['rss_returned']}")
        lines.append(f"   - 本地纳入扫描: {stat['used_entries']}")
        lines.append(f"   - 命中条目(全部): {stat['hits_all']}")
        lines.append(f"   - 命中条目(新发现): {stat['hits_new']}")
        lines.append(f"   - 达到本地上限(max_items_per_feed): {'是' if stat['local_limit_hit'] else '否'}")
        lines.append("")
    lines.append("说明: RSS 通常是滚动窗口，只提供最近一部分文章，不是期刊全部历史文章。")
    lines.append("")
    return lines


def render_library_markdown(library_groups: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    lines.append("## 累计库视图（按期刊）")
    lines.append("")
    if not library_groups:
        lines.append("累计库为空。")
        lines.append("")
        return lines
    for idx, group in enumerate(library_groups, start=1):
        feed_title = escape_markdown_text(str(group["feed_title"]))
        last_seen = escape_markdown_text(str(group["last_seen"] or "unknown"))
        lines.append(f"{idx}. {feed_title}")
        lines.append(f"   - 累计文章数: {group['article_total']}")
        lines.append(f"   - 累计命中文章数: {group['hit_total']}")
        lines.append(f"   - 最近抓取时间: {last_seen}")
        lines.append("")
    lines.append("说明: 累计库是本地历史视图，会随你每日扫描持续增长。")
    lines.append("")
    return lines


def build_feed_groups(
    fetched_entries: list[ScanEntry],
    feed_stats: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    groups_by_url: dict[str, dict[str, Any]] = {}
    ordered_urls: list[str] = []

    for stat in feed_stats:
        feed_url = stat["feed_url"]
        if feed_url in groups_by_url:
            continue
        groups_by_url[feed_url] = {
            "feed_url": feed_url,
            "feed_title": str(stat.get("feed_title", feed_url)),
            "entries": [],
        }
        ordered_urls.append(feed_url)

    for item in fetched_entries:
        if item.feed_url not in groups_by_url:
            groups_by_url[item.feed_url] = {
                "feed_url": item.feed_url,
                "feed_title": item.feed_url,
                "entries": [],
            }
            ordered_urls.append(item.feed_url)
        groups_by_url[item.feed_url]["entries"].append(item)

    output: list[dict[str, Any]] = []
    for feed_url in ordered_urls:
        group = groups_by_url[feed_url]
        entries = group["entries"]
        entries.sort(key=fetched_sort_key)
        output.append(
            {
                "feed_url": feed_url,
                "feed_title": group["feed_title"],
                "entries": entries,
                "total": len(entries),
                "new_count": sum(1 for item in entries if item.is_new),
                "hit_count": sum(1 for item in entries if item.status == "命中"),
            }
        )

    return output


def render_report(
    path: Path,
    generated_at: str,
    feeds_count: int,
    fetched: int,
    hits: list[ScanEntry],
    fetched_entries: list[ScanEntry],
    feed_stats: list[dict[str, Any]],
    library_groups: list[dict[str, Any]],
) -> None:
    new_count = sum(1 for item in fetched_entries if item.is_new)
    seen_count = fetched - new_count
    hit_new_count = sum(1 for item in hits if item.is_new)
    unmatched_count = sum(1 for item in fetched_entries if item.status == "未命中")
    blocked_count = sum(1 for item in fetched_entries if item.status == "排除词过滤")
    feed_groups = build_feed_groups(fetched_entries, feed_stats)
    feed_title_map = {str(stat["feed_url"]): str(stat.get("feed_title", stat["feed_url"])) for stat in feed_stats}

    lines: list[str] = []
    lines.append("# 每日文献扫描报告")
    lines.append("")
    lines.append(f"生成时间: {generated_at}")
    lines.append(f"扫描期刊源数量: {feeds_count}")
    lines.append(f"本次抓取文章: {fetched}")
    lines.append(f"新发现文章: {new_count}")
    lines.append(f"已记录文章: {seen_count}")
    lines.append(f"命中条目(全部): {len(hits)}")
    lines.append(f"命中条目(新发现): {hit_new_count}")
    lines.append(f"未命中条目: {unmatched_count}")
    lines.append(f"排除词过滤条目: {blocked_count}")
    lines.append("")
    lines.extend(render_feed_stats_markdown(feed_stats))
    lines.extend(render_library_markdown(library_groups))

    if not hits:
        lines.append("本次扫描未发现匹配文章。")
    else:
        lines.append("## 命中文章")
        lines.append("")
        for idx, item in enumerate(hits, start=1):
            link = item.link if item.link else item.feed_url
            published = escape_markdown_text(item.published.isoformat() if item.published else "unknown")
            feed_title = escape_markdown_text(feed_title_map.get(item.feed_url, item.feed_url))
            title = escape_markdown_text(item.title)
            title_zh = escape_markdown_text(item.title_zh)
            keyword_text = escape_markdown_text(", ".join(item.matched_keywords))
            lines.append(f"{idx}. [{title}](<{link}>)")
            lines.append(f"   - 中文标题: {title_zh}")
            lines.append(f"   - 记录状态: {freshness_label(item)}")
            lines.append(f"   - 匹配状态: {item.status}")
            lines.append(f"   - 匹配分数: {item.score}")
            lines.append(f"   - 命中关键词: {keyword_text}")
            lines.append(f"   - 发布时间(UTC): {published}")
            lines.append(f"   - 期刊: {feed_title}")
            lines.append("")

    lines.append("## 本次抓取到的文章（按期刊分类）")
    lines.append("")
    if not fetched_entries:
        lines.append("本次抓取为空，请检查网络或 Feed 源。")
    else:
        for group_idx, group in enumerate(feed_groups, start=1):
            group_title = escape_markdown_text(str(group["feed_title"]))
            group_url = escape_markdown_text(str(group["feed_url"]))
            lines.append(f"### {group_idx}. {group_title}")
            lines.append(f"- Feed URL: {group_url}")
            lines.append(
                f"- 本次抓取: {group['total']} | 新发现: {group['new_count']} | 命中: {group['hit_count']}"
            )
            lines.append("")
            for idx, item in enumerate(group["entries"], start=1):
                link = item.link if item.link else item.feed_url
                published = escape_markdown_text(item.published.isoformat() if item.published else "unknown")
                keywords = escape_markdown_text(", ".join(item.matched_keywords)) if item.matched_keywords else "-"
                title = escape_markdown_text(item.title)
                title_zh = escape_markdown_text(item.title_zh)
                feed_url = escape_markdown_text(item.feed_url)
                lines.append(f"{idx}. [{title}](<{link}>)")
                lines.append(f"   - 中文标题: {title_zh}")
                lines.append(f"   - 状态: {combined_status(item)}")
                lines.append(f"   - 匹配分数: {item.score}")
                lines.append(f"   - 命中关键词: {keywords}")
                lines.append(f"   - 发布时间(UTC): {published}")
                lines.append(f"   - 来源Feed: {feed_url}")
                lines.append("")
            lines.append("")

    with path.open("w", encoding="utf-8-sig") as handle:
        handle.write("\n".join(lines).rstrip() + "\n")


def render_html_report(
    path: Path,
    generated_at: str,
    feeds_count: int,
    fetched: int,
    hits: list[ScanEntry],
    fetched_entries: list[ScanEntry],
    feed_stats: list[dict[str, Any]],
    library_groups: list[dict[str, Any]],
) -> None:
    new_count = sum(1 for item in fetched_entries if item.is_new)
    seen_count = fetched - new_count
    hit_new_count = sum(1 for item in hits if item.is_new)
    unmatched_count = sum(1 for item in fetched_entries if item.status == "未命中")
    blocked_count = sum(1 for item in fetched_entries if item.status == "排除词过滤")
    feed_groups = build_feed_groups(fetched_entries, feed_stats)
    feed_title_map = {str(stat["feed_url"]): str(stat.get("feed_title", stat["feed_url"])) for stat in feed_stats}

    hit_rows: list[str] = []
    if not hits:
        hit_rows.append("<p class='empty'>本次扫描未发现匹配文章。</p>")
    else:
        hit_rows.append("<ol class='hit-list'>")
        for item in hits:
            link = item.link if item.link else item.feed_url
            published = normalize_display_text(item.published.isoformat() if item.published else "unknown")
            keywords = normalize_display_text(", ".join(item.matched_keywords))
            feed_title = normalize_display_text(feed_title_map.get(item.feed_url, item.feed_url))
            title = normalize_display_text(item.title)
            title_zh = normalize_display_text(item.title_zh)
            hit_rows.append(
                "<li class='hit-item'>"
                f"<a href='{html.escape(link, quote=True)}' target='_blank' rel='noopener noreferrer'>{html.escape(title)}</a>"
                f"<div class='title-zh'>{html.escape(title_zh)}</div>"
                "<div class='meta'>"
                f"<span>记录状态: {html.escape(freshness_label(item))}</span>"
                f"<span>匹配状态: {html.escape(item.status)}</span>"
                f"<span>分数: {item.score}</span>"
                f"<span>关键词: {html.escape(keywords)}</span>"
                f"<span>发布时间(UTC): {html.escape(published)}</span>"
                f"<span>期刊: {html.escape(feed_title)}</span>"
                "</div>"
                "</li>"
            )
        hit_rows.append("</ol>")

    all_rows: list[str] = []
    if not fetched_entries:
        all_rows.append("<p class='empty'>本次抓取为空，请检查网络或 Feed 源。</p>")
    else:
        for idx, group in enumerate(feed_groups, start=1):
            group_rows: list[str] = []
            group_rows.append("<div class='table-wrap'><table class='all-table'>")
            group_rows.append(
                "<thead><tr>"
                "<th>#</th>"
                "<th>标题</th>"
                "<th>中文标题</th>"
                "<th>记录状态</th>"
                "<th>匹配状态</th>"
                "<th>分数</th>"
                "<th>关键词</th>"
                "<th>发布时间(UTC)</th>"
                "</tr></thead><tbody>"
            )
            for item_idx, item in enumerate(group["entries"], start=1):
                link = item.link if item.link else item.feed_url
                published = normalize_display_text(item.published.isoformat() if item.published else "unknown")
                keywords = normalize_display_text(", ".join(item.matched_keywords)) if item.matched_keywords else "-"
                title = normalize_display_text(item.title)
                title_zh = normalize_display_text(item.title_zh)
                match_status_class = {
                    "命中": "badge-hit",
                    "未命中": "badge-miss",
                    "排除词过滤": "badge-block",
                }.get(item.status, "badge-miss")
                record_status_class = "badge-new" if item.is_new else "badge-seen"
                group_rows.append(
                    "<tr>"
                    f"<td>{item_idx}</td>"
                    f"<td><a href='{html.escape(link, quote=True)}' target='_blank' rel='noopener noreferrer'>{html.escape(title)}</a></td>"
                    f"<td>{html.escape(title_zh)}</td>"
                    f"<td><span class='badge {record_status_class}'>{html.escape(freshness_label(item))}</span></td>"
                    f"<td><span class='badge {match_status_class}'>{html.escape(item.status)}</span></td>"
                    f"<td>{item.score}</td>"
                    f"<td>{html.escape(keywords)}</td>"
                    f"<td>{html.escape(published)}</td>"
                    "</tr>"
                )
            group_rows.append("</tbody></table></div>")

            summary = (
                f"{idx}. {normalize_display_text(str(group['feed_title']))} "
                f"(本次抓取: {group['total']} | 新发现: {group['new_count']} | 命中: {group['hit_count']})"
            )
            open_attr = " open" if idx == 1 else ""
            all_rows.append(
                f"<details class='journal-accordion'{open_attr}>"
                f"<summary class='journal-button'>{html.escape(summary)}</summary>"
                f"<div class='journal-meta'>Feed URL: {html.escape(group['feed_url'])}</div>"
                f"{''.join(group_rows)}"
                "</details>"
            )

    feed_stat_rows: list[str] = []
    if not feed_stats:
        feed_stat_rows.append("<p class='empty'>无 Feed 统计。</p>")
    else:
        feed_stat_rows.append("<ul class='feed-stat-list'>")
        for stat in feed_stats:
            feed_title = normalize_display_text(str(stat.get("feed_title", stat["feed_url"])))
            feed_url = normalize_display_text(str(stat["feed_url"]))
            feed_stat_rows.append(
                "<li>"
                f"<div class='feed-url'>{html.escape(feed_title)}</div>"
                f"<div class='meta'>Feed URL: {html.escape(feed_url)}</div>"
                f"<div class='meta'>RSS 返回条目: {stat['rss_returned']} | 本地纳入扫描: {stat['used_entries']} | "
                f"命中(全部): {stat['hits_all']} | 命中(新发现): {stat['hits_new']} | "
                f"达到本地上限: {'是' if stat['local_limit_hit'] else '否'}</div>"
                "</li>"
            )
        feed_stat_rows.append("</ul>")
    feed_stat_rows.append(
        "<p class='note'>说明: RSS 通常是滚动窗口，只提供最近一部分文章，不是期刊全部历史文章。</p>"
    )

    library_rows: list[str] = []
    if not library_groups:
        library_rows.append("<p class='empty'>累计库为空。</p>")
    else:
        library_rows.append("<div class='table-wrap'><table class='all-table'>")
        library_rows.append(
            "<thead><tr>"
            "<th>#</th>"
            "<th>期刊</th>"
            "<th>累计文章数</th>"
            "<th>累计命中数</th>"
            "<th>最近抓取时间</th>"
            "</tr></thead><tbody>"
        )
        for idx, group in enumerate(library_groups, start=1):
            feed_title = normalize_display_text(str(group["feed_title"]))
            last_seen = normalize_display_text(str(group["last_seen"] or "unknown"))
            library_rows.append(
                "<tr>"
                f"<td>{idx}</td>"
                f"<td>{html.escape(feed_title)}</td>"
                f"<td>{group['article_total']}</td>"
                f"<td>{group['hit_total']}</td>"
                f"<td>{html.escape(last_seen)}</td>"
                "</tr>"
            )
        library_rows.append("</tbody></table></div>")
    library_rows.append("<p class='note'>说明: 累计库是本地历史视图，会随你每日扫描持续增长。</p>")

    content = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>每日文献扫描报告</title>
  <style>
    :root {{
      --bg: #eef3ff;
      --card: #ffffff;
      --text: #14213d;
      --muted: #4f5d75;
      --accent: #0b57d0;
      --accent-2: #00838f;
      --border: #d6deff;
      --soft: #f7f9ff;
    }}
    body {{
      margin: 0;
      background:
        radial-gradient(1200px 420px at 10% -5%, #dff4ff 0%, rgba(223, 244, 255, 0) 60%),
        radial-gradient(1000px 380px at 90% -10%, #efe9ff 0%, rgba(239, 233, 255, 0) 58%),
        linear-gradient(180deg, #f4f7ff 0%, var(--bg) 100%);
      color: var(--text);
      font-family: "Source Han Sans SC", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", sans-serif;
      line-height: 1.55;
    }}
    .container {{
      max-width: 1180px;
      margin: 22px auto;
      padding: 18px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 22px;
      box-shadow: 0 14px 28px rgba(20, 33, 61, 0.08);
    }}
    h1 {{
      margin: 0 0 12px;
      font-size: 30px;
      letter-spacing: 0.2px;
    }}
    .summary {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
      gap: 12px;
      margin: 16px 0 24px;
    }}
    .summary-item {{
      background: linear-gradient(180deg, #f9fbff 0%, #f2f6ff 100%);
      border: 1px solid #dfe6ff;
      border-left: 4px solid #8fb3ff;
      border-radius: 10px;
      padding: 10px 12px 10px 10px;
      color: var(--muted);
      font-size: 14px;
    }}
    .section-accordion {{
      border: 1px solid var(--border);
      border-radius: 12px;
      background: var(--soft);
      margin: 14px 0;
      overflow: hidden;
    }}
    .section-button {{
      cursor: pointer;
      list-style: none;
      padding: 12px 14px;
      background: linear-gradient(90deg, #dde9ff 0%, #e9f4ff 100%);
      color: #12315f;
      font-weight: 700;
      user-select: none;
      border-bottom: 1px solid #d7e3ff;
    }}
    .section-button::-webkit-details-marker {{
      display: none;
    }}
    .section-accordion[open] .section-button {{
      background: linear-gradient(90deg, #c9dbff 0%, #def2ff 100%);
    }}
    .section-content {{
      padding: 14px;
    }}
    .hit-list {{
      padding-left: 22px;
      margin: 0;
    }}
    .hit-item {{
      margin-bottom: 16px;
    }}
    .hit-item a {{
      color: var(--accent);
      text-decoration: none;
      font-weight: 600;
    }}
    .hit-item a:hover {{
      text-decoration: underline;
    }}
    .meta {{
      margin-top: 6px;
      color: var(--muted);
      display: grid;
      gap: 2px;
      font-size: 13px;
    }}
    .title-zh {{
      margin-top: 4px;
      color: #0b7285;
      font-size: 14px;
    }}
    .empty {{
      color: var(--muted);
      margin: 0;
    }}
    .table-wrap {{
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 12px;
      margin-top: 8px;
      background: #ffffff;
    }}
    .journal-accordion {{
      border: 1px solid var(--border);
      border-radius: 12px;
      background: #f7f9ff;
      margin-bottom: 12px;
      overflow: hidden;
    }}
    .journal-button {{
      cursor: pointer;
      list-style: none;
      padding: 11px 13px;
      background: linear-gradient(90deg, #d8f1ff 0%, #e7ecff 100%);
      color: #0f3b66;
      font-weight: 700;
      user-select: none;
      border-bottom: 1px solid #d7e3ff;
    }}
    .journal-button::-webkit-details-marker {{
      display: none;
    }}
    .journal-accordion[open] .journal-button {{
      background: linear-gradient(90deg, #c8e9ff 0%, #dae5ff 100%);
    }}
    .journal-meta {{
      padding: 8px 12px 0;
      color: #475569;
      font-size: 12px;
      word-break: break-all;
    }}
    .all-table {{
      width: 100%;
      border-collapse: collapse;
      background: #ffffff;
      font-size: 13px;
    }}
    .all-table th,
    .all-table td {{
      border-bottom: 1px solid #e8edff;
      text-align: left;
      padding: 10px 11px;
      vertical-align: top;
    }}
    .all-table thead th {{
      background: #eef3ff;
      color: #2f3b52;
      position: sticky;
      top: 0;
      z-index: 1;
    }}
    .all-table tbody tr:nth-child(even) {{
      background: #fafcff;
    }}
    .all-table tbody tr:hover {{
      background: #f2f7ff;
    }}
    .all-table td a {{
      color: var(--accent);
      text-decoration: none;
      font-weight: 600;
    }}
    .all-table td a:hover {{
      text-decoration: underline;
    }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
    }}
    .badge-hit {{
      color: #0f5132;
      background: #d6f5e7;
    }}
    .badge-new {{
      color: #0f4d92;
      background: #dceeff;
    }}
    .badge-seen {{
      color: #3f4d63;
      background: #e8edf5;
    }}
    .badge-miss {{
      color: #3f4d63;
      background: #e8edf5;
    }}
    .badge-block {{
      color: #7c2d12;
      background: #ffe6d1;
    }}
    .feed-stat-list {{
      margin: 0 0 12px;
      padding-left: 20px;
    }}
    .feed-stat-list li {{
      margin-bottom: 10px;
    }}
    .feed-url {{
      color: #1b2a41;
      font-weight: 600;
      word-break: break-all;
    }}
    .note {{
      color: #475569;
      font-size: 13px;
      margin: 0;
    }}
  </style>
</head>
<body>
  <main class="container">
    <section class="card">
      <h1>每日文献扫描报告</h1>
      <div class="summary">
        <div class="summary-item">生成时间: {html.escape(generated_at)}</div>
        <div class="summary-item">扫描期刊源数量: {feeds_count}</div>
        <div class="summary-item">本次抓取文章: {fetched}</div>
        <div class="summary-item">新发现文章: {new_count}</div>
        <div class="summary-item">已记录文章: {seen_count}</div>
        <div class="summary-item">命中条目(全部): {len(hits)}</div>
        <div class="summary-item">命中条目(新发现): {hit_new_count}</div>
        <div class="summary-item">未命中条目: {unmatched_count}</div>
        <div class="summary-item">排除词过滤条目: {blocked_count}</div>
      </div>
      <details class="section-accordion">
        <summary class="section-button">Feed 返回统计</summary>
        <div class="section-content">
          {''.join(feed_stat_rows)}
        </div>
      </details>
      <details class="section-accordion">
        <summary class="section-button">累计库视图（按期刊）</summary>
        <div class="section-content">
          {''.join(library_rows)}
        </div>
      </details>
      <details class="section-accordion">
        <summary class="section-button">命中文章</summary>
        <div class="section-content">
          {''.join(hit_rows)}
        </div>
      </details>
      <details class="section-accordion">
        <summary class="section-button">本次抓取到的文章（按期刊）</summary>
        <div class="section-content">
          {''.join(all_rows)}
        </div>
      </details>
    </section>
  </main>
</body>
</html>
"""
    with path.open("w", encoding="utf-8-sig") as handle:
        handle.write(content)


def open_html_report(path: Path) -> None:
    try:
        webbrowser.open(path.resolve().as_uri(), new=2)
    except Exception as exc:  # pragma: no cover - best effort only
        print(f"[warn] Failed to open HTML report automatically: {exc}", file=sys.stderr)


def main() -> int:
    args = parse_args()
    config_path = resolve_config_path(args.config)
    config = load_config(config_path)
    config_dir = config_path.resolve().parent

    state_path = resolve_path_from_base(str(config["state_file"]), config_dir)
    output_path = resolve_path_from_base(str(config["output_file"]), config_dir)
    html_output_path = resolve_path_from_base(str(config["html_output_file"]), config_dir)
    translation_cache_path = resolve_path_from_base(str(config["translation_cache_file"]), config_dir)
    library_path = resolve_path_from_base(str(config["library_file"]), config_dir)

    seen_list, seen_set = load_state(state_path)
    translation_cache = load_translation_cache(translation_cache_path)
    library = load_library(library_path)

    fetched_entries_count = 0
    hits: list[ScanEntry] = []
    fetched_entries: list[ScanEntry] = []
    feed_stats: list[dict[str, Any]] = []
    feed_title_map: dict[str, str] = {}
    feed_labels: dict[str, str] = config.get("feed_labels", {})

    for feed_url in config["feeds"]:
        entries, rss_returned, local_limit_hit, feed_title = fetch_feed_entries(
            feed_url,
            max_items=config["max_items_per_feed"],
            arxiv_use_api_full_scan=config["arxiv_use_api_full_scan"],
            arxiv_max_items=config["arxiv_max_items"],
            arxiv_api_batch_size=config["arxiv_api_batch_size"],
        )
        feed_title = feed_labels.get(feed_url, feed_title)
        feed_title_map[feed_url] = feed_title
        feed_hits_all = 0
        feed_hits_new = 0
        for entry in entries:
            fetched_entries_count += 1
            article_id = build_article_id(
                title=entry["title"],
                link=entry["link"],
                published=entry["published"],
            )
            is_new = article_id not in seen_set
            if is_new:
                seen_set.add(article_id)
                seen_list.append(article_id)

            score, matched_keywords, blocked = score_title(
                title=entry["title"],
                keyword_weights=config["keywords"],
                excluded=config["exclude_keywords"],
            )
            if blocked:
                status = "排除词过滤"
            elif score >= config["threshold"]:
                status = "命中"
            else:
                status = "未命中"

            translated_title = translate_title(
                title=entry["title"],
                cache=translation_cache,
                enabled=config["enable_title_translation"],
                source_lang=config["translation_source_lang"],
                target_lang=config["translation_target_lang"],
                timeout_sec=config["translation_timeout_sec"],
            )

            scan_entry = ScanEntry(
                article_id=article_id,
                title=entry["title"],
                title_zh=translated_title,
                link=entry["link"],
                feed_url=entry["feed_url"],
                published=entry["published"],
                score=score,
                matched_keywords=matched_keywords,
                status=status,
                is_new=is_new,
            )
            fetched_entries.append(scan_entry)
            if status == "命中":
                feed_hits_all += 1
                if is_new:
                    feed_hits_new += 1
                hits.append(scan_entry)

        feed_stats.append(
            {
                "feed_url": feed_url,
                "feed_title": feed_title,
                "rss_returned": rss_returned,
                "used_entries": len(entries),
                "hits_all": feed_hits_all,
                "hits_new": feed_hits_new,
                "local_limit_hit": local_limit_hit,
            }
        )

    hits.sort(key=sort_key)
    fetched_entries.sort(key=fetched_sort_key)

    max_state_items = config["max_state_items"]
    if len(seen_list) > max_state_items:
        seen_list = seen_list[-max_state_items:]

    save_state(state_path, seen_list)
    save_translation_cache(
        path=translation_cache_path,
        cache=translation_cache,
        max_items=config["max_translation_cache_items"],
    )
    generated_at = now_local_iso()
    library = update_library_index(
        library=library,
        fetched_entries=fetched_entries,
        feed_title_map=feed_title_map,
        generated_at=generated_at,
    )
    save_library(library_path, library)
    library_groups = build_library_groups(library)
    render_report(
        path=output_path,
        generated_at=generated_at,
        feeds_count=len(config["feeds"]),
        fetched=fetched_entries_count,
        hits=hits,
        fetched_entries=fetched_entries,
        feed_stats=feed_stats,
        library_groups=library_groups,
    )
    render_html_report(
        path=html_output_path,
        generated_at=generated_at,
        feeds_count=len(config["feeds"]),
        fetched=fetched_entries_count,
        hits=hits,
        fetched_entries=fetched_entries,
        feed_stats=feed_stats,
        library_groups=library_groups,
    )

    if config["open_html_after_scan"]:
        open_html_report(html_output_path)

    new_discovered = sum(1 for item in fetched_entries if item.is_new)
    print(
        f"Scan complete: feeds={len(config['feeds'])}, fetched={fetched_entries_count}, "
        f"new_discovered={new_discovered}, hits_all={len(hits)}"
    )
    print(f"Config: {config_path.resolve()}")
    print(f"Markdown report: {output_path}")
    print(f"HTML report: {html_output_path}")
    print(f"State: {state_path}")
    print(f"Title translation cache: {translation_cache_path}")
    print(f"Library index: {library_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
