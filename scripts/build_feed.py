#!/usr/bin/env python3
"""Build an RSS 2.0 feed for FS25 ModHub Crossplay mods and updates."""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

SOURCE_URL = os.getenv(
    "SOURCE_URL",
    "https://www.farming-simulator.com/mods.php?title=fs2025&filter=crossplay&page=0",
)
FEED_TITLE = os.getenv("FEED_TITLE", "FS25 ModHub Crossplay (Neu & Updates)")
FEED_LINK = os.getenv("FEED_LINK", SOURCE_URL)
FEED_DESCRIPTION = os.getenv(
    "FEED_DESCRIPTION",
    "Nur neue Mods und Updates (werktags 15-19 Uhr Europe/Berlin)",
)

STATE_PATH = Path(os.getenv("STATE_PATH", "data/state.json"))
FEED_PATH = Path(os.getenv("FEED_PATH", "docs/feed.xml"))

MAX_PAGES = int(os.getenv("MAX_PAGES", "8"))
REQUEST_DELAY_SEC = float(os.getenv("REQUEST_DELAY_SEC", "1.0"))
HTTP_RETRIES = int(os.getenv("HTTP_RETRIES", "3"))
HTTP_BACKOFF_BASE = float(os.getenv("HTTP_BACKOFF_BASE", "2.0"))
HTTP_TIMEOUT_SEC = float(os.getenv("HTTP_TIMEOUT_SEC", "25.0"))

INCLUDE_UPDATES = os.getenv("INCLUDE_UPDATES", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
IGNORE_TIME_WINDOW = os.getenv("IGNORE_TIME_WINDOW", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
SEED_FEED = os.getenv("SEED_FEED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
SEED_FEED_LIMIT = int(os.getenv("SEED_FEED_LIMIT", "20"))

BERLIN_TZ = ZoneInfo("Europe/Berlin")
DEFAULT_REFERER = "https://www.farming-simulator.com/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

AUTHOR_PATTERNS = [
    re.compile(r"(?:author|autor|creator|by)\s*[:\-]\s*([^\n<|]+)", re.I),
]


def is_within_berlin_window(now_utc: datetime | None = None) -> bool:
    """Return True on weekdays between 15:00 and 19:00 Europe/Berlin."""
    now_berlin = (now_utc or datetime.now(timezone.utc)).astimezone(BERLIN_TZ)
    weekday_ok = now_berlin.weekday() < 5  # 0=Mon .. 4=Fri
    minutes = now_berlin.hour * 60 + now_berlin.minute
    return weekday_ok and (15 * 60 <= minutes <= 19 * 60)


def build_page_url(base_url: str, page: int) -> str:
    parsed = urllib.parse.urlparse(base_url)
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query["page"] = str(page)
    new_query = urllib.parse.urlencode(query)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def fetch_html(url: str) -> tuple[str, str]:
    """Fetch HTML with browser headers, retries, backoff, and Retry-After handling."""
    last_error: Exception | None = None

    for attempt in range(1, HTTP_RETRIES + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
                "Referer": SOURCE_URL or DEFAULT_REFERER,
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-User": "?1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                status = getattr(resp, "status", resp.getcode())
                final_url = resp.geturl() or url
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                text = raw.decode(charset, errors="replace")
                print(
                    f"[fetch] url={url} status={status} bytes={len(raw)} "
                    f"attempt={attempt}/{HTTP_RETRIES}"
                )
                return text, final_url
        except urllib.error.HTTPError as exc:
            last_error = exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            print(
                f"[fetch-warn] url={url} http_status={exc.code} "
                f"retry_after={retry_after} attempt={attempt}/{HTTP_RETRIES}"
            )
            if exc.code == 403 and exc.headers:
                hdr_subset = {
                    k: v
                    for k, v in exc.headers.items()
                    if k.lower() in {"server", "cf-ray", "content-type", "retry-after"}
                }
                print(f"[fetch-403-headers] url={url} headers={hdr_subset}")
            if exc.code in {429, 502, 503, 504} and attempt < HTTP_RETRIES:
                sleep_sec = HTTP_BACKOFF_BASE * (2 ** (attempt - 1))
                if retry_after and retry_after.isdigit():
                    sleep_sec = max(sleep_sec, float(retry_after))
                time.sleep(min(sleep_sec, 60.0))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            print(
                f"[fetch-warn] url={url} error={exc} "
                f"attempt={attempt}/{HTTP_RETRIES}"
            )
            if attempt < HTTP_RETRIES:
                sleep_sec = HTTP_BACKOFF_BASE * (2 ** (attempt - 1))
                time.sleep(min(sleep_sec, 60.0))
                continue
            raise

    raise RuntimeError(f"Failed to fetch {url}: {last_error}")


def extract_mod_id(href: str) -> str | None:
    match = re.search(r"mod_id=(\d+)", href)
    return match.group(1) if match else None


def parse_items(html_text: str, page_url: str) -> list[dict[str, Any]]:
    """Parse ModHub items from HTML using BeautifulSoup with regex fallback."""
    soup = BeautifulSoup(html_text, "html.parser")
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    anchors = [
        a
        for a in soup.select("a[href]")
        if re.search(
            r"(?:mod(?:_detail)?\.php\?[^\"']*mod_id=\d+|mod_id=\d+)",
            (a.get("href") or ""),
        )
    ]
    for anchor in anchors:
        href = (anchor.get("href") or "").strip()
        mod_id = extract_mod_id(href)
        if not mod_id or mod_id in seen_ids:
            continue

        abs_link = urllib.parse.urljoin(page_url, href)
        container = anchor.find_parent(["div", "article", "li"]) or anchor
        container_text = " ".join(container.get_text(" ", strip=True).split())

        raw_title = " ".join(anchor.get_text(" ", strip=True).split())
        if not raw_title:
            img = anchor.find("img")
            raw_title = (img.get("alt") or "").strip() if img else f"Mod {mod_id}"

        upper_ctx = container_text.upper()
        is_update = "UPDATE" in upper_ctx or "UPDATED" in upper_ctx
        is_new = "NEW" in upper_ctx

        img = container.find("img")
        img_src = (img.get("src") or "").strip() if img else ""
        abs_img = urllib.parse.urljoin(page_url, img_src) if img_src else ""

        signature = f"{raw_title}|{'update' if is_update else 'new'}|{abs_img}"

        seen_ids.add(mod_id)
        items.append(
            {
                "id": mod_id,
                "title": raw_title,
                "link": abs_link,
                "image": abs_img,
                "author": "",
                "is_update": is_update,
                "is_new": is_new,
                "signature": signature,
                "context": container_text[:240],
            }
        )

    if items:
        return items

    # Fallback regex for mod.php / mod_detail.php links with mod_id
    for match in re.finditer(
        r'href=["\']([^"\']*mod(?:_detail)?\.php\?[^"\']*mod_id=\d+[^"\']*)["\']',
        html_text,
    ):
        href = html.unescape(match.group(1))
        mod_id = extract_mod_id(href)
        if not mod_id or mod_id in seen_ids:
            continue
        seen_ids.add(mod_id)
        items.append(
            {
                "id": mod_id,
                "title": f"Mod {mod_id}",
                "link": urllib.parse.urljoin(page_url, href),
                "image": "",
                "author": "",
                "is_update": False,
                "is_new": False,
                "signature": f"Mod {mod_id}|fallback",
                "context": "",
            }
        )

    return items


def extract_author_from_html(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")

    for label in soup.find_all(
        string=re.compile(r"^\s*(author|autor|creator|by)\s*:?\s*$", re.I)
    ):
        parent = label.parent
        if not parent:
            continue
        nxt = parent.find_next_sibling()
        if nxt:
            val = " ".join(nxt.get_text(" ", strip=True).split())
            if val and len(val) < 120:
                return val
        text = " ".join((parent.parent or parent).get_text(" ", strip=True).split())
        for pat in AUTHOR_PATTERNS:
            m = pat.search(text)
            if m:
                return m.group(1).strip()

    meta_author = soup.find("meta", attrs={"name": re.compile(r"author", re.I)})
    if meta_author and meta_author.get("content"):
        return str(meta_author["content"]).strip()

    plain = " ".join(soup.get_text(" ", strip=True).split())
    for pat in AUTHOR_PATTERNS:
        m = pat.search(plain)
        if m:
            candidate = m.group(1).strip()
            if candidate and len(candidate) < 120:
                return candidate

    return ""


def fetch_mod_author(mod_url: str, cache: dict[str, str]) -> str:
    if mod_url in cache:
        return cache[mod_url]
    try:
        html_text, _ = fetch_html(mod_url)
        author = extract_author_from_html(html_text)
    except Exception as exc:
        print(f"[author-warn] url={mod_url} error={exc}")
        author = ""
    cache[mod_url] = author
    return author


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[state-warn] Could not read {path}: {exc}")
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def render_rss(entries: list[dict[str, Any]], now_utc: datetime) -> str:
    pub_date_channel = format_datetime(now_utc)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">',
        "  <channel>",
        f"    <title>{html.escape(FEED_TITLE, quote=False)}</title>",
        f"    <link>{html.escape(FEED_LINK, quote=False)}</link>",
        f"    <description>{html.escape(FEED_DESCRIPTION, quote=False)}</description>",
        "    <language>de-de</language>",
        f"    <lastBuildDate>{pub_date_channel}</lastBuildDate>",
    ]

    for entry in entries:
        mod_id = entry["id"]
        kind = "Update" if entry.get("is_update") else "Neu"
        title = f"[{kind}] {entry['title']}"
        link = entry["link"]
        guid = f"{mod_id}:{entry.get('signature', title)}"
        author = (entry.get("author") or "").strip()
        img = entry.get("image", "")

        author_line = (
            f"<p><strong>Autor:</strong> {html.escape(author, quote=True)}</p>"
            if author
            else ""
        )
        desc_parts = [f"<p>{html.escape(entry['title'])}</p>", author_line]
        if img:
            desc_parts.append(
                f'<p><img src="{html.escape(img, quote=True)}" alt="{html.escape(entry["title"], quote=True)}" /></p>'
            )
        desc_parts.append(
            f'<p><a href="{html.escape(link, quote=True)}">ModHub-Details öffnen</a></p>'
        )
        description = "".join(desc_parts)

        lines.extend(
            [
                "    <item>",
                f"      <title>{html.escape(title, quote=False)}</title>",
                f"      <link>{html.escape(link, quote=False)}</link>",
                f'      <guid isPermaLink="false">{html.escape(guid, quote=False)}</guid>',
                f"      <pubDate>{pub_date_channel}</pubDate>",
            ]
        )
        if author:
            lines.append(
                f"      <dc:creator>{html.escape(author, quote=False)}</dc:creator>"
            )
        lines.extend(
            [
                f"      <description><![CDATA[{description}]]></description>",
                "    </item>",
            ]
        )

    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


def main() -> int:
    now_utc = datetime.now(timezone.utc)
    now_berlin = now_utc.astimezone(BERLIN_TZ)
    print(
        f"[start] utc={now_utc.isoformat()} berlin={now_berlin.isoformat()} "
        f"ignore_time_window={IGNORE_TIME_WINDOW} include_updates={INCLUDE_UPDATES} "
        f"seed_feed={SEED_FEED} max_pages={MAX_PAGES}"
    )

    if not IGNORE_TIME_WINDOW and not is_within_berlin_window(now_utc):
        print("[skip] Outside Europe/Berlin workweek window (15:00-19:00).")
        return 0

    state = load_state(STATE_PATH)
    is_initial_seed = len(state) == 0
    print(f"[state] loaded={len(state)} entries is_initial_seed={is_initial_seed}")

    scraped: list[dict[str, Any]] = []
    seen_run_ids: set[str] = set()
    skipped_known = 0
    skipped_updates_disabled = 0

    for page in range(MAX_PAGES):
        page_url = build_page_url(SOURCE_URL, page)
        try:
            html_text, final_url = fetch_html(page_url)
        except Exception as exc:
            print(f"[error] page={page} fetch failed: {exc}")
            if page == 0 and not scraped:
                return 1
            break

        page_items = parse_items(html_text, final_url)
        print(f"[parse] page={page} items={len(page_items)}")
        if not page_items:
            break

        new_on_page = 0
        for item in page_items:
            mod_id = item["id"]
            if mod_id in seen_run_ids:
                continue
            seen_run_ids.add(mod_id)
            scraped.append(item)

            prev = state.get(mod_id)
            if prev is None:
                new_on_page += 1
            elif prev.get("signature") != item["signature"]:
                if INCLUDE_UPDATES:
                    new_on_page += 1
                else:
                    skipped_updates_disabled += 1
            else:
                skipped_known += 1

        if not is_initial_seed and new_on_page == 0 and page >= 1:
            print(f"[early-stop] page={page} had 0 new/updated items.")
            break

        if page + 1 < MAX_PAGES and REQUEST_DELAY_SEC > 0:
            time.sleep(REQUEST_DELAY_SEC)

    print(
        f"[summary] scraped={len(scraped)} skipped_known={skipped_known} "
        f"skipped_updates_disabled={skipped_updates_disabled}"
    )

    if not scraped:
        print("[no-feed] No items parsed from source; leaving existing feed untouched.")
        return 0

    feed_candidates: list[dict[str, Any]] = []
    for item in scraped:
        mod_id = item["id"]
        prev = state.get(mod_id)
        if prev is None:
            feed_candidates.append(item)
        elif prev.get("signature") != item["signature"]:
            if INCLUDE_UPDATES:
                feed_candidates.append(item)

    entries_to_write = (
        scraped[:SEED_FEED_LIMIT]
        if (is_initial_seed and SEED_FEED)
        else feed_candidates
    )

    author_cache = {
        v.get("link", ""): v.get("author", "")
        for v in state.values()
        if isinstance(v, dict) and v.get("link") and v.get("author")
    }
    for entry in entries_to_write:
        prev = state.get(entry["id"])
        cached_author = prev.get("author", "") if isinstance(prev, dict) else ""
        if cached_author:
            entry["author"] = cached_author
        else:
            entry["author"] = fetch_mod_author(entry["link"], author_cache)
            if REQUEST_DELAY_SEC > 0:
                time.sleep(REQUEST_DELAY_SEC)

    for item in scraped:
        prev = state.get(item["id"])
        prev_author = prev.get("author", "") if isinstance(prev, dict) else ""
        state[item["id"]] = {
            "title": item["title"],
            "link": item["link"],
            "author": item.get("author") or prev_author,
            "signature": item["signature"],
            "last_seen_utc": now_utc.isoformat(),
        }
    save_state(STATE_PATH, state)
    print(f"[state] saved {len(state)} entries to {STATE_PATH}")

    if is_initial_seed and not SEED_FEED:
        print(
            "[no-feed] Initial seed completed without writing feed. "
            "Set SEED_FEED=true for a one-time initial feed."
        )
        return 0

    if not entries_to_write:
        print(
            "[no-feed] No new or updated items matched filter "
            f"(candidates={len(feed_candidates)}, include_updates={INCLUDE_UPDATES})."
        )
        return 0

    existing_items_xml: list[str] = []
    if FEED_PATH.exists() and not is_initial_seed:
        try:
            existing_xml = FEED_PATH.read_text(encoding="utf-8")
            existing_items_xml = re.findall(
                r"<item>.*?</item>", existing_xml, flags=re.DOTALL
            )
        except Exception as exc:
            print(f"[feed-warn] Could not read existing {FEED_PATH}: {exc}")

    xml_content = render_rss(entries_to_write, now_utc)
    if existing_items_xml:
        new_item_blocks = re.findall(
            r"<item>.*?</item>", xml_content, flags=re.DOTALL
        )
        merged_blocks = (new_item_blocks + existing_items_xml)[:100]
        header_match = re.match(
            r"^(.*?<language>.*?</language>\s*)", xml_content, flags=re.DOTALL
        )
        if header_match:
            header = header_match.group(1)
            merged_lines = [header]
            for block in merged_blocks:
                merged_lines.append("    " + block.strip())
            merged_lines.extend(["  </channel>", "</rss>", ""])
            xml_content = "\n".join(merged_lines)

    FEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    FEED_PATH.write_text(xml_content, encoding="utf-8")
    print(f"[feed] wrote {len(entries_to_write)} new entries to {FEED_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
