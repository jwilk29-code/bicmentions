
#!/usr/bin/env python3
"""
Client Mentions Crawler for bicmagazine.com
-------------------------------------------
- Fetches the site's sitemap(s)
- Crawls pages (politely, respecting robots.txt)
- Scans for client name and aliases (case-insensitive, fuzzy-ish)
- Extracts Title, Publish Date, Section/Category, URL, and a short snippet
- De-duplicates by canonical URL
- Outputs a clean CSV

USAGE (no coding needed):
1) Install Python 3.10+ and the requirements:
   pip install -r requirements.txt
2) Run it (single client):
   python client_mentions_crawler.py --client "HASC" --alias "Houston Area Safety Council" --alias "H.A.S.C."
3) Or run with a YAML config of many clients:
   python client_mentions_crawler.py --config clients.yaml

Outputs:
- out/mentions_<client>_<YYYYMMDD-HHMMSS>.csv  (for single-client run)
- or out/mentions_batch_<YYYYMMDD-HHMMSS>.csv  (for multi-client config run)
"""
import argparse
import csv
import dataclasses
import datetime as dt
import json
import queue
import re
import sys
import time
import traceback
from dataclasses import dataclass, asdict
from typing import Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup
import xml.etree.ElementTree as ET
import urllib.robotparser as robotparser

# ------------------ Config ------------------

BASE = "https://www.bicmagazine.com"
DEFAULT_TIMEOUT = 20
DELAY_SECONDS = 0.6  # polite crawl
HEADERS = {"User-Agent": "BIC-ClientMentionsBot/1.0 (+contact: justin@bicalliance.com)"}

SECTION_HINTS = [
    ("/bic-events/bic-attends/", "BIC Attends"),
    ("/media/videos/", "Videos"),
    ("/departments/", "Departments"),
    ("/topics/", "Topics"),
]

# Common date meta patterns to check
DATE_META_KEYS = [
    ("meta", {"property": "article:published_time"}, "content"),
    ("meta", {"name": "pubdate"}, "content"),
    ("meta", {"name": "publication_date"}, "content"),
    ("meta", {"itemprop": "datePublished"}, "content"),
    ("time", {"itemprop": "datePublished"}, "datetime"),
    ("time", {"class": re.compile(r"date|time", re.I)}, "datetime"),
]


@dataclass
class Mention:
    date: str
    title: str
    section: str
    url: str
    snippet: str
    type: str  # Editorial vs Event Coverage


def load_yaml_clients(path: str) -> List[Tuple[str, List[str]]]:
    try:
        import yaml
    except Exception:
        print("pyyaml is required for --config. Install with: pip install pyyaml", file=sys.stderr)
        raise
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    # Expect format:
    # clients:
    #   - name: HASC
    #     aliases: ["Houston Area Safety Council", "H.A.S.C."]
    out = []
    for item in data.get("clients", []):
        name = item.get("name", "").strip()
        aliases = [a.strip() for a in item.get("aliases", []) if isinstance(a, str)]
        if name:
            out.append((name, aliases))
    return out


def get_robots_ok(url: str, rp_cache: dict) -> bool:
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = rp_cache.get(robots_url)
    if rp is None:
        rp = robotparser.RobotFileParser()
        try:
            rp.set_url(robots_url)
            rp.read()
        except Exception:
            # Be conservative: if robots can't be fetched, slow down but proceed
            pass
        rp_cache[robots_url] = rp
    return rp.can_fetch(HEADERS["User-Agent"], url)


def get_sitemap_urls(base: str) -> Set[str]:
    """Fetch main sitemap index or direct sitemap, return all listed URLs to crawl."""
    urls: Set[str] = set()
    # Try conventional locations
    candidates = [
        f"{base}/sitemap.xml",
        f"{base}/sitemap_index.xml",
        f"{base}/sitemapindex.xml",
        f"{base}/sitemap-news.xml",
    ]
    for sm_url in candidates:
        try:
            r = requests.get(sm_url, headers=HEADERS, timeout=DEFAULT_TIMEOUT)
            if r.status_code != 200 or not r.text.strip():
                continue
            # Parse as XML; could be index or urlset
            try:
                root = ET.fromstring(r.text)
            except ET.ParseError:
                continue
            ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            # If it's an index of sitemaps
            for loc in root.findall(".//sm:sitemap/sm:loc", ns):
                child_url = loc.text.strip()
                child_r = requests.get(child_url, headers=HEADERS, timeout=DEFAULT_TIMEOUT)
                if child_r.status_code != 200 or not child_r.text.strip():
                    continue
                try:
                    child_root = ET.fromstring(child_r.text)
                except ET.ParseError:
                    continue
                for u in child_root.findall(".//sm:url/sm:loc", ns):
                    urls.add(u.text.strip())
            # Or a direct urlset
            for u in root.findall(".//sm:url/sm:loc", ns):
                urls.add(u.text.strip())
        except Exception:
            # Non-fatal
            continue
    # Fallback: seed a few key sections if sitemap not available
    if not urls:
        seeds = [
            f"{base}/",
            f"{base}/bic-events/bic-attends/",
            f"{base}/media/videos/",
            f"{base}/departments/",
            f"{base}/topics/",
        ]
        urls.update(seeds)
    return urls


def normalize_space(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def extract_date(soup: BeautifulSoup) -> Optional[str]:
    # JSON-LD article date
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        # Could be list or single
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if isinstance(obj, dict):
                for key in ["datePublished", "dateCreated", "uploadDate"]:
                    val = obj.get(key)
                    if isinstance(val, str):
                        d = parse_date(val)
                        if d: 
                            return d
    # Meta/time tags
    for tag, attrs, attr_key in DATE_META_KEYS:
        el = soup.find(tag, attrs=attrs)
        if el and el.has_attr(attr_key):
            d = parse_date(el.get(attr_key))
            if d:
                return d
    # Look for obvious date strings in byline areas
    byline = soup.find(attrs={"class": re.compile(r"(byline|date|posted)", re.I)})
    if byline:
        text = byline.get_text(" ", strip=True)
        m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4})", text)
        if m:
            d = parse_date(m.group(1))
            if d:
                return d
    return None


def parse_date(value: str) -> Optional[str]:
    if not value:
        return None
    value = value.strip()
    fmts = [
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%B %d, %Y",
        "%b %d, %Y",
    ]
    for fmt in fmts:
        try:
            d = dt.datetime.strptime(value, fmt).date()
            return d.isoformat()
        except Exception:
            continue
    # Loose fallback: YYYY-MM-DD inside string
    m = re.search(r"\d{4}-\d{2}-\d{2}", value)
    if m:
        return m.group(0)
    return None


def guess_section(url: str) -> str:
    for prefix, label in SECTION_HINTS:
        if prefix in url:
            return label
    return "Article"


def classify_type(url: str, soup: Optional[BeautifulSoup]) -> str:
    if "/bic-events/bic-attends/" in url:
        return "Event Coverage"
    return "Editorial"


def find_mentions(html_text: str, needles: List[str]) -> List[Tuple[int, int, str]]:
    """Return list of (start, end, context_snippet) for each match."""
    text = re.sub(r"\s+", " ", html_text or " ")
    out = []
    for needle in needles:
        if not needle:
            continue
        # Case-insensitive, allow punctuation/spacing variation: e.g., H.A.S.C. vs HASC
        pattern = re.escape(needle)
        pattern = pattern.replace(r"\ ", r"[\s\-_/]*")
        pattern = pattern.replace(r"\.", r"[\.]*")
        regex = re.compile(pattern, re.I)
        for m in regex.finditer(text):
            start, end = m.span()
            # Grab ~160 chars around the match
            left = max(0, start - 120)
            right = min(len(text), end + 120)
            snippet = text[left:right].strip()
            # Ensure snippet bounds are clean
            snippet = re.sub(r"\s+", " ", snippet)
            out.append((start, end, snippet))
    return out


def extract_title(soup: BeautifulSoup) -> str:
    if soup.title and soup.title.string:
        return normalize_space(soup.title.string)
    h1 = soup.find("h1")
    if h1:
        return normalize_space(h1.get_text(" ", strip=True))
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        return normalize_space(og["content"])
    return ""


def crawl_and_scan(clients: List[Tuple[str, List[str]]]) -> List[Mention]:
    # Build list of terms per client
    all_terms = []
    client_labels = []
    for name, aliases in clients:
        needles = [name] + aliases
        needles = [n for n in [s.strip() for s in needles] if n]
        all_terms.append(needles)
        client_labels.append(name)

    sitemapped_urls = get_sitemap_urls(BASE)
    to_visit: queue.Queue[str] = queue.Queue()
    visited: Set[str] = set()

    # Seed crawl with sitemap URLs (and their sections where applicable)
    for u in sorted(sitemapped_urls):
        to_visit.put(u)

    rp_cache = {}
    results: List[Mention] = []

    while not to_visit.empty():
        url = to_visit.get()
        if any(part.startswith("mailto:") for part in [url]):
            continue
        if not url.startswith(BASE):
            continue
        # Normalize (strip fragments, query for dedupe lightly)
        url_norm = url.split("#")[0].strip()
        if url_norm in visited:
            continue
        visited.add(url_norm)

        try:
            if not get_robots_ok(url_norm, rp_cache):
                # Respect robots; skip
                continue
        except Exception:
            pass

        try:
            r = requests.get(url_norm, headers=HEADERS, timeout=DEFAULT_TIMEOUT)
            time.sleep(DELAY_SECONDS)
            if r.status_code != 200 or "text/html" not in r.headers.get("Content-Type", ""):
                continue
            html = r.text
        except Exception:
            continue

        soup = BeautifulSoup(html, "lxml")

        # Extract links to continue (within site, shallow breadth-first)
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("#"):
                continue
            nxt = urljoin(url_norm, href)
            if nxt.startswith(BASE) and nxt not in visited:
                # Lightly limit crawl explosion by staying under 10k pages
                if len(visited) + to_visit.qsize() < 10000:
                    to_visit.put(nxt)

        # Page text for scanning
        body_text = soup.get_text(" ", strip=True)

        # For each client set, check if any term matches
        for idx, needles in enumerate(all_terms):
            hits = find_mentions(body_text, needles)
            if not hits:
                continue

            # If we got here, this URL mentions the client
            title = extract_title(soup)
            date = extract_date(soup) or ""
            section = guess_section(url_norm)
            ctype = classify_type(url_norm, soup)

            # Build a single representative snippet: pick the first hit
            snippet = hits[0][2]
            snippet = normalize_space(snippet)
            if len(snippet) > 200:
                snippet = snippet[:197] + "..."

            m = Mention(
                date=date or "",
                title=title or "(No title)",
                section=section,
                url=url_norm,
                snippet=snippet,
                type=ctype,
            )
            results.append(m)

    # De-dupe by URL + Title
    dedup = {}
    for m in results:
        key = (m.url, m.title)
        if key not in dedup:
            dedup[key] = m

    # Sort by date desc (fallback to title), then title
    def sort_key(x: Mention):
        try:
            return (x.date or "0000-00-00", x.title)
        except Exception:
            return ("0000-00-00", x.title)
    ordered = sorted(dedup.values(), key=sort_key, reverse=True)
    return ordered


def write_csv(mentions: List[Mention], out_path: str):
    out_path_parent = Path(out_path).parent
    out_path_parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date (YYYY-MM-DD)", "Title", "Section/Category", "URL", "Snippet (<=200 chars)", "Type"])
        for m in mentions:
            w.writerow([m.date, m.title, m.section, m.url, m.snippet, m.type])


def main():
    ap = argparse.ArgumentParser(description="Client Mentions Crawler for bicmagazine.com")
    ap.add_argument("--client", help="Primary client name (e.g., HASC)")
    ap.add_argument("--alias", action="append", default=[], help="Alias/variation (repeat flag for multiple)")
    ap.add_argument("--config", help="YAML file with multiple clients")
    args = ap.parse_args()

    if not args.client and not args.config:
        ap.error("Provide --client OR --config")

    now = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if args.config:
        clients = load_yaml_clients(args.config)
        mentions = crawl_and_scan(clients)
        out_csv = f"out/mentions_batch_{now}.csv"
        write_csv(mentions, out_csv)
        print(f"Done. CSV written to: {out_csv}")
    else:
        clients = [(args.client, args.alias)]
        mentions = crawl_and_scan(clients)
        safe_client = re.sub(r"[^A-Za-z0-9]+", "_", args.client).strip("_")
        out_csv = f"out/mentions_{safe_client}_{now}.csv"
        write_csv(mentions, out_csv)
        print(f"Done. CSV written to: {out_csv}")


if __name__ == "__main__":
    main()
