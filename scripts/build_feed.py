#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import html as html_lib
import json
import os
import random
import re
import sys
import time as pytime
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, time, timezone
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from bs4 import BeautifulSoup  # type: ignore
except ImportError:
    BeautifulSoup = None  # type: ignore

SOURCE_URL = os.environ.get(
    "SOURCE_URL",
    "https://www.farming-simulator.com/mods.php?title=fs2025&filter=crossplay&page=0",
)
FEED_TITLE = os.environ.get("FEED_TITLE", "FS25 ModHub Crossplay (Neu & Updates)")
FEED_LINK = os.environ.get("FEED_LINK", SOURCE_URL)
FEED_DESCRIPTION = os.environ.get(
    "FEED_DESCRIPTION",
    "Nur neue Mods und Updates (werktags 15-19 Uhr Europe/Berlin)",
)

STATE_PATH = Path("data/state.json")
FEED_PATH = Path("docs/feed.xml")
MAX_FEED_ITEMS = 120
MAX_STATE_ENTRIES = 3000

BERLIN_TZ = ZoneInfo("Europe/Berlin")
WINDOW_START = time(15, 0)
WINDOW_END = time(19, 0)

INCLUDE_UPDATES = os.environ.get("INCLUDE_UPDATES", "true").lower() in {"1", "true", "yes"}
MAX_PAGES = int(os.environ.get("MAX_PAGES", "8"))
REQUEST_DELAY_SEC = float(os.environ.get("REQUEST_DELAY_SEC", "1.0"))

RETRYABLE_STATUS_CODES = {429, 502, 503}
HTTP_RETRIES = int(os.environ.get("HTTP_RETRIES", "3"))
HTTP_BACKOFF_BASE = float(os.environ.get("HTTP_BACKOFF_BASE", "2.0"))
HTTP_TIMEOUT_SEC = float(os.environ.get("HTTP_TIMEOUT_SEC", "25.0"))


@dataclass
class ModItem:
    mod_id: str
    title: str
    link: str
    author: str
    category: str
    kind: str  # "NEW" | "UPDATE" | "NORMAL"
    version_hint: str

    @property
    def fingerprint(self) -> str:
        raw = f"{self.kind}|{self.title}|{self.author}|{self.version_hint}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def is_within_berlin_window(now_utc: datetime) -> bool:
    local_now = now_utc.astimezone(BERLIN_TZ)
    if local_now.weekday() >= 5:
        return False
    return WINDOW_START <= local_now.time() <= WINDOW_END


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
        return max(0.0, min(seconds, 120.0))
    except ValueError:
        return None


def _is_timeout_error(err: BaseException) -> bool:
    if isinstance(err, TimeoutError):
        return True
    if isinstance(err, urllib.error.URLError) and isinstance(err.reason, TimeoutError):
        return True
    return "timed out" in str(err).lower()


def fetch_html(url: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; FS25ModFeedBot/1.0; +https://github.com)",
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    }

    for attempt in range(HTTP_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")

        except urllib.error.HTTPError as err:
            retryable = err.code in RETRYABLE_STATUS_CODES
            if not retryable or attempt >= HTTP_RETRIES:
                raise
            retry_after = _parse_retry_after(err.headers.get("Retry-After") if err.headers else None)
            delay = retry_after if retry_after is not None else (HTTP_BACKOFF_BASE * (2**attempt))
            delay += random.uniform(0.0, 0.5)
            print(
                f"HTTP {err.code} bei {url} (Versuch {attempt + 1}/{HTTP_RETRIES + 1}) "
                f"-> warte {delay:.1f}s.",
                file=sys.stderr,
            )
            pytime.sleep(delay)

        except (urllib.error.URLError, TimeoutError) as err:
            if not _is_timeout_error(err) or attempt >= HTTP_RETRIES:
                raise
            delay = HTTP_BACKOFF_BASE * (2**attempt) + random.uniform(0.0, 0.5)
            print(
                f"Timeout bei {url} (Versuch {attempt + 1}/{HTTP_RETRIES + 1}) "
                f"-> warte {delay:.1f}s.",
                file=sys.stderr,
            )
            pytime.sleep(delay)

    raise RuntimeError(f"Konnte {url} nach {HTTP_RETRIES + 1} Versuchen nicht laden.")


def clean_text(raw: str) -> str:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()


def extract_mod_id(link: str) -> str:
    parsed = urllib.parse.urlparse(link)
    qs = urllib.parse.parse_qs(parsed.query)
    if "mod_id" in qs and qs["mod_id"]:
        return qs["mod_id"][0].strip()
    return hashlib.sha256(link.encode("utf-8")).hexdigest()[:16]


def detect_kind_and_clean_title(raw_title: str, context_text: str) -> tuple[str, str]:
    title = clean_text(raw_title)
    ctx_upper = context_text.upper()

    is_update = bool(re.search(r"\b(UPDATE!?|AKTUALISIERT)\b", f"{title} {ctx_upper}"))
    is_new = bool(re.search(r"\b(NEW!?|NEU!?)\b", f"{title} {ctx_upper}"))

    title = re.sub(
        r"^(?:NEW!|UPDATE!|NEU!|AKTUALISIERT)\s*[:\-–—]?\s*",
        "",
        title,
        flags=re.I,
    ).strip()

    if is_update:
        return "UPDATE", title
    if is_new:
        return "NEW", title
    return "NORMAL", title


def parse_items(html: str, base_url: str) -> list[ModItem]:
    items: list[ModItem] = []
    seen_mods: set[str] = set()

    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "html.parser")
        anchors = soup.select('a[href*="mod_detail.php"]')
        for a in anchors:
            href = (a.get("href") or "").strip()
            if not href:
                continue
            link = urllib.parse.urljoin(base_url, href)
            mod_id = extract_mod_id(link)
            if mod_id in seen_mods:
                continue

            card = a.find_parent(["div", "article", "li"]) or a
            card_text = clean_text(card.get_text(" ", strip=True))

            heading = card.find(["h1", "h2", "h3", "h4"])
            raw_title = (
                heading.get_text(" ", strip=True)
                if heading
                else a.get("title") or a.get_text(" ", strip=True)
            )
            kind, title = detect_kind_and_clean_title(raw_title, card_text)
            if not title or len(title) < 2:
                continue

            author_match = re.search(
                r"(?:By|Von|Author)[:\s]+([A-Za-z0-9_\-\. ]{2,40})", card_text
            )
            author = author_match.group(1).strip() if author_match else ""

            ver_match = re.search(
                r"\b(?:v|Version\s*)?(\d+\.\d+(?:\.\d+)*)\b", card_text, re.I
            )
            version_hint = ver_match.group(1) if ver_match else ""

            cat_match = re.search(
                r"(?:Category|Kategorie)[:\s]+([A-Za-zÄÖÜäöüß /&-]{2,40})", card_text
            )
            category = cat_match.group(1).strip() if cat_match else ""

            seen_mods.add(mod_id)
            items.append(
                ModItem(
                    mod_id=mod_id,
                    title=title,
                    link=link,
                    author=author,
                    category=category,
                    kind=kind,
                    version_hint=version_hint,
                )
            )
        return items

    for match in re.finditer(r'href=["\']([^"\']*mod_detail\.php[^"\']*)["\']', html, re.I):
        link = urllib.parse.urljoin(base_url, match.group(1).strip())
        mod_id = extract_mod_id(link)
        if mod_id in seen_mods:
            continue
        snippet = html[max(0, match.start() - 200) : match.end() + 400]
        kind, title = detect_kind_and_clean_title(link, clean_text(snippet))
        seen_mods.add(mod_id)
        items.append(
            ModItem(
                mod_id=mod_id,
                title=title or f"Mod {mod_id}",
                link=link,
                author="",
                category="",
                kind=kind,
                version_hint="",
            )
        )
    return items


def build_page_url(base_url: str, page: int) -> str:
    parsed = urllib.parse.urlparse(base_url)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k != "page"
    ]
    query.append(("page", str(page)))
    new_query = urllib.parse.urlencode(query)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def fetch_all_pages(base_url: str, mods_state: dict, is_initial_seed: bool) -> list[ModItem]:
    all_items: list[ModItem] = []
    seen_ids: set[str] = set()

    for page in range(MAX_PAGES):
        url = build_page_url(base_url, page)
        html = fetch_html(url)
        page_items = parse_items(html, url)

        if not page_items:
            print(f"Seite {page}: leer -> Pagination beendet.")
            break

        fresh_on_page = 0
        known_with_change_on_page = 0

        for mod in page_items:
            if mod.mod_id in seen_ids:
                continue
            seen_ids.add(mod.mod_id)
            all_items.append(mod)

            entry = mods_state.get(mod.mod_id)
            if entry is None:
                fresh_on_page += 1
            else:
                seen_fps = set(entry.get("seen_fingerprints") or [])
                if mod.kind == "UPDATE" and mod.fingerprint not in seen_fps:
                    known_with_change_on_page += 1

        print(
            f"Seite {page}: {len(page_items)} Mods "
            f"(neu: {fresh_on_page}, neue Updates: {known_with_change_on_page})"
        )

        if not is_initial_seed and fresh_on_page == 0 and known_with_change_on_page == 0:
            print(f"Seite {page} enthält keine neuen Mods/Updates mehr -> Pagination beendet.")
            break

        if page + 1 < MAX_PAGES and REQUEST_DELAY_SEC > 0:
            pytime.sleep(REQUEST_DELAY_SEC)

    return all_items


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"mods": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    mods = data.get("mods")
    return {"mods": mods if isinstance(mods, dict) else {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = list(state["mods"].items())
    if len(entries) > MAX_STATE_ENTRIES:
        entries = entries[-MAX_STATE_ENTRIES:]
    payload = {"mods": dict(entries)}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def parse_existing_items(feed_path: Path) -> list[dict[str, str]]:
    if not feed_path.exists():
        return []
    try:
        tree = ET.parse(feed_path)
    except ET.ParseError:
        return []

    existing: list[dict[str, str]] = []
    for elem in tree.findall("./channel/item"):
        existing.append(
            {
                "guid": (elem.findtext("guid") or "").strip(),
                "title": (elem.findtext("title") or "").strip(),
                "link": (elem.findtext("link") or "").strip(),
                "pubDate": (elem.findtext("pubDate") or "").strip(),
                "description": (elem.findtext("description") or "").strip(),
            }
        )
    return existing


def build_rss(items: list[dict[str, str]], build_date: str) -> str:
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = FEED_TITLE
    ET.SubElement(channel, "link").text = FEED_LINK
    ET.SubElement(channel, "description").text = FEED_DESCRIPTION
    ET.SubElement(channel, "lastBuildDate").text = build_date

    for item in items[:MAX_FEED_ITEMS]:
        el = ET.SubElement(channel, "item")
        ET.SubElement(el, "title").text = item["title"]
        ET.SubElement(el, "link").text = item["link"]
        ET.SubElement(el, "guid", isPermaLink="false").text = item["guid"]
        ET.SubElement(el, "pubDate").text = item["pubDate"]
        ET.SubElement(el, "description").text = item["description"]

    ET.indent(rss, space="  ")
    xml_body = ET.tostring(rss, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}\n'


def _safe_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return urllib.parse.urlunparse(parsed)
    return ""


def format_description_html(mod: ModItem) -> str:
    kind_label = {
        "NEW": "Neu veröffentlicht",
        "UPDATE": "Aktualisiert",
        "NORMAL": "Eintrag",
    }.get(mod.kind, mod.kind)

    rows: list[str] = [f"<li><strong>Mod-ID:</strong> {html_lib.escape(mod.mod_id)}</li>"]
    if mod.author:
        rows.append(f"<li><strong>Autor:</strong> {html_lib.escape(mod.author)}</li>")
    if mod.category:
        rows.append(f"<li><strong>Kategorie:</strong> {html_lib.escape(mod.category)}</li>")
    if mod.version_hint:
        rows.append(f"<li><strong>Version:</strong> {html_lib.escape(mod.version_hint)}</li>")

    parts: list[str] = [
        f"<p><strong>Typ:</strong> {html_lib.escape(kind_label)}</p>",
        "<ul>" + "".join(rows) + "</ul>",
    ]

    safe_link = _safe_http_url(mod.link)
    if safe_link:
        escaped_href = html_lib.escape(safe_link, quote=True)
        parts.append(f'<p><a href="{escaped_href}">Mod im ModHub öffnen</a></p>')

    return "".join(parts)


def format_feed_item(mod: ModItem, pub_date: str, guid: str) -> dict[str, str]:
    prefix = "[NEU] " if mod.kind == "NEW" else "[UPDATE] " if mod.kind == "UPDATE" else ""
    return {
        "guid": guid,
        "title": f"{prefix}{mod.title}".strip(),
        "link": mod.link,
        "pubDate": pub_date,
        "description": format_description_html(mod),
    }


def main() -> int:
    now_dt = datetime.now(timezone.utc)
    ignore_window = os.environ.get("IGNORE_TIME_WINDOW", "").lower() in {"1", "true", "yes"}

    if not ignore_window and not is_within_berlin_window(now_dt):
        local_str = now_dt.astimezone(BERLIN_TZ).strftime("%Y-%m-%d %H:%M %Z")
        print(
            f"Außerhalb des Zeitfensters (Mo-Fr 15:00-19:00 Europe/Berlin, aktuell {local_str}). Überspringe."
        )
        return 0

    now_rfc = format_datetime(now_dt)
    now_iso = now_dt.isoformat()

    state = load_state(STATE_PATH)
    mods_state: dict = state["mods"]
    is_initial_seed = len(mods_state) == 0

    scraped = fetch_all_pages(SOURCE_URL, mods_state, is_initial_seed)

    new_feed_items: list[dict[str, str]] = []
    new_count = 0
    update_count = 0

    for mod in scraped:
        entry = mods_state.get(mod.mod_id)
        fp = mod.fingerprint

        if entry is None:
            mods_state[mod.mod_id] = {
                "first_seen": now_iso,
                "last_seen": now_iso,
                "last_kind": mod.kind,
                "last_fingerprint": fp,
                "seen_fingerprints": [fp],
                "title": mod.title,
                "link": mod.link,
            }
            if not is_initial_seed:
                guid = f"fs25:{mod.mod_id}:new"
                new_feed_items.append(format_feed_item(mod, now_rfc, guid))
                new_count += 1
            continue

        entry["last_seen"] = now_iso
        entry["title"] = mod.title
        entry["link"] = mod.link

        seen_fps: list[str] = entry.get("seen_fingerprints") or []
        is_known_fp = fp in seen_fps

        if mod.kind == "UPDATE" and not is_known_fp:
            seen_fps.append(fp)
            entry["seen_fingerprints"] = seen_fps[-20:]
            entry["last_kind"] = "UPDATE"
            entry["last_fingerprint"] = fp
            if INCLUDE_UPDATES and not is_initial_seed:
                guid = f"fs25:{mod.mod_id}:update:{fp}"
                new_feed_items.append(format_feed_item(mod, now_rfc, guid))
                update_count += 1
        else:
            entry["last_kind"] = mod.kind
            if not is_known_fp:
                seen_fps.append(fp)
                entry["seen_fingerprints"] = seen_fps[-20:]
                entry["last_fingerprint"] = fp

    if is_initial_seed:
        save_state(STATE_PATH, state)
        print(
            f"Initial-Seed angelegt: {len(mods_state)} Mods in state.json gespeichert (Feed bleibt ruhig)."
        )
        return 0

    if not new_feed_items:
        save_state(STATE_PATH, state)
        print("Keine neuen Mods oder Updates gefunden.")
        return 0

    existing_items = parse_existing_items(FEED_PATH)
    merged_items = new_feed_items + existing_items

    save_state(STATE_PATH, state)
    FEED_PATH.parent.mkdir(parents=True, exist_ok=True)
    FEED_PATH.write_text(build_rss(merged_items, now_rfc), encoding="utf-8")

    print(f"Feed aktualisiert: {new_count} NEW, {update_count} UPDATE.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
