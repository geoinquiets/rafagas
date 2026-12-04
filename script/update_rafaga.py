# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "python-frontmatter>=0.4.5",
#     "PyYAML>=5.4",
#     "requests>=2.32",
#     "feedparser>=6.0",
#     "deepl>=1.0",
#     "deep-translator>=1.11",
#     "beautifulsoup4>=4.12",
# ]
# ///
"""Fetch Raf's Mastodon feed, translate new entries, and scaffold a new post.

All options can be set via CLI flags or environment variables:

    uv run script/update_rafaga.py --help

    uv run script/update_rafaga.py \\
        --rss-url https://mastodon.social/@Raf.rss \\
        --deepl-api-key YOUR_KEY \\
        --date 2026-02-14
"""

import argparse
import logging
import os
import re
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

import deepl
import feedparser
import frontmatter
import requests
import yaml
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# URL normalization for fuzzy deduplication
# ---------------------------------------------------------------------------

_TRACKING_PARAMS = frozenset(
    "utm_source utm_medium utm_campaign utm_term utm_content "
    "fbclid gclid ref source".split()
)

_INDEX_SUFFIXES = ("/index.html", "/index.htm", "/index.php")

# Minimum similarity ratio (0–1) to treat two normalized URLs as duplicates.
_FUZZY_THRESHOLD = 0.92


def _normalize_url(url: str) -> str:
    """Return a canonical form of *url* for deduplication comparisons.

    Strips: scheme differences (http→https), www. prefix, index.* path suffixes,
    trailing path slash, tracking query params, and URL fragments.
    """
    try:
        p = urlparse(url)
        scheme = "https"
        netloc = p.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = p.path
        for suffix in _INDEX_SUFFIXES:
            if path.endswith(suffix):
                path = path[: -len(suffix)]
                break
        path = path.rstrip("/") or "/"
        kept = [(k, v) for k, v in parse_qsl(p.query) if k.lower() not in _TRACKING_PARAMS]
        query = urlencode(sorted(kept))
        return urlunparse((scheme, netloc, path, p.params, query, ""))
    except Exception:
        return url.lower().rstrip("/")


def _entry_urls(entry: object) -> set[str]:
    """Normalized URLs that identify a post/pending entry.

    ``src`` is the URL exactly as it appeared in the toot. It is the stable
    identity: ``link`` may later be edited (redirects resolved, parameters
    removed, link-checker fixes). Entries without ``src`` (older posts) are
    matched by ``link`` only.
    """
    if not isinstance(entry, dict):
        return set()
    return {
        _normalize_url(entry[k])
        for k in ("src", "link")
        if isinstance(entry.get(k), str) and entry[k]
    }


def _is_fuzzy_duplicate(url: str, candidates: set[str]) -> str | None:
    """Return the matching candidate if *url* is similar enough to any of them.

    Compares only against candidates sharing the same netloc to avoid
    false positives across different domains.
    """
    p = urlparse(url)
    same_host = {c for c in candidates if urlparse(c).netloc == p.netloc}
    for candidate in same_host:
        ratio = SequenceMatcher(None, url, candidate).ratio()
        if ratio >= _FUZZY_THRESHOLD:
            return candidate
    return None


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MASTODON_FEED_URL = os.environ.get(
    "RAF_RSS_URL", "https://mastodon.social/@Raf.rss"
)
DEEPL_API_KEY = os.environ.get("DEEPL_API_KEY", "")

POSTS_DIR = Path("_posts")
PENDING_FILE = Path("pending_rafagas.yaml")

REQUEST_TIMEOUT = 10  # seconds
USER_AGENT = "Mozilla/5.0 (compatible; RafagasBot/1.0)"

# Only deduplicate against posts published within this window.
PUBLISHED_LINKS_LOOKBACK_DAYS = 180

# ---------------------------------------------------------------------------
# Step 1 – Gather existing data
# ---------------------------------------------------------------------------


def gather_existing_data():
    """Scan all posts to collect published links, max rid, and empty-post dates.

    Only links from posts within PUBLISHED_LINKS_LOOKBACK_DAYS are collected
    for deduplication; older posts are ignored so long-ago URLs can recur.
    """
    published_links: set[str] = set()
    max_rid = 0
    empty_post_dates: set[date] = set()
    lookback_cutoff = date.today() - timedelta(days=PUBLISHED_LINKS_LOOKBACK_DAYS)

    for md in POSTS_DIR.glob("**/*.md"):
        if "template" in str(md):
            continue
        try:
            with md.open() as f:
                post = frontmatter.load(f)
        except Exception as exc:
            logging.warning("Could not parse %s: %s", md, exc)
            continue

        rid = post.get("rid")
        if isinstance(rid, int) and rid > max_rid:
            max_rid = rid

        layout = post.get("layout")
        rafagas = post.get("rafagas")
        post_date = post.get("date")

        # Track dates of empty rafaga posts for date-aware idempotency.
        if layout == "rafaga" and isinstance(rafagas, list) and len(rafagas) == 0:
            if isinstance(post_date, date):
                empty_post_dates.add(post_date)

        # Skip link collection for posts outside the lookback window.
        if not isinstance(post_date, date) or post_date < lookback_cutoff:
            continue

        if isinstance(rafagas, list):
            for r in rafagas:
                published_links |= _entry_urls(r)

    return published_links, max_rid, empty_post_dates


# ---------------------------------------------------------------------------
# Step 2 – Fetch and parse the Mastodon feed
# ---------------------------------------------------------------------------


def _parse_toot(html_content: str) -> tuple[str, list[str]]:
    """Return (plain_text_description, [external_urls]) from a toot's HTML."""
    soup = BeautifulSoup(html_content, "html.parser")

    # Collect external URLs before mutating the tree.
    urls: list[str] = []
    for a_tag in soup.find_all("a"):
        href = a_tag.get("href", "")
        if not href:
            continue
        classes = a_tag.get("class", [])
        # Skip mentions and hashtags
        if "mention" in classes or "hashtag" in classes:
            continue
        parsed = urlparse(href)
        if "mastodon" in parsed.netloc.lower():
            continue
        urls.append(href)

    # Remove all <a> tags to get a clean text description.
    for a_tag in soup.find_all("a"):
        a_tag.decompose()

    # Replace <br> with spaces.
    for br in soup.find_all("br"):
        br.replace_with(" ")

    text = soup.get_text(separator=" ").strip()
    text = " ".join(text.split())  # normalise whitespace
    return text, urls


def fetch_mastodon_feed(feed_url: str) -> list[dict]:
    """Fetch the RSS feed and return a list of {desc_ca, link, published} dicts."""
    feed = feedparser.parse(feed_url)
    if feed.bozo and not feed.entries:
        logging.error("Feed parsing error: %s", feed.bozo_exception)
        return []

    cutoff = date.today() - timedelta(weeks=3)
    entries: list[dict] = []
    for item in feed.entries:
        published = item.get("published_parsed") or item.get("updated_parsed")
        entry_date = None
        if published:
            entry_date = date(*published[:3])
            if entry_date < cutoff:
                logging.info("  Skipping old entry (%s): %s", entry_date, item.get("link", ""))
                continue
        html = item.get("summary", "") or item.get("description", "")
        if not html:
            continue
        text, urls = _parse_toot(html)
        for url in urls:
            entries.append({
                "desc_ca": text,
                "link": url,
                "published": entry_date.isoformat() if entry_date else "",
            })

    return entries


# ---------------------------------------------------------------------------
# Step 3 – Filter already-published links
# ---------------------------------------------------------------------------


def _load_pending_entries() -> list[dict]:
    """Load entries from the pending file, reconstructing ``_original`` from comments."""
    if not PENDING_FILE.exists():
        return []
    try:
        text = PENDING_FILE.read_text()
    except Exception as exc:
        logging.warning("Could not read %s: %s", PENDING_FILE, exc)
        return []

    entries: list[dict] = []
    comment_buf: list[str] = []

    for line in text.splitlines():
        stripped = line.strip()
        # Accumulate comment lines that sit above an entry.
        if stripped.startswith("#"):
            # Strip the leading "# " to recover the original text.
            comment_buf.append(stripped.lstrip("# "))
            continue
        # A new list item starts a new entry.
        if stripped.startswith("- "):
            # Parse the whole remaining YAML to get structured data, but we
            # only need to detect boundaries here.  Use yaml.safe_load instead.
            pass

    # Simpler approach: parse YAML for structure, then re-scan for comments.
    try:
        data = yaml.safe_load(text)
    except Exception as exc:
        logging.warning("Could not parse %s: %s", PENDING_FILE, exc)
        return []

    if not isinstance(data, list):
        return []

    # Walk through lines to pair comment blocks with list items.
    entries = []
    comment_buf = []
    item_index = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and item_index < len(data):
            item = dict(data[item_index])
            if comment_buf:
                # Skip header comments (lines mentioning "Pending" / "Updated" / "Copy")
                original_lines = [
                    c for c in comment_buf
                    if not any(kw in c for kw in ("Pending rafagas", "Updated:", "Copy entries"))
                ]
                if original_lines:
                    item["_original"] = "\n".join(original_lines)
            entries.append(item)
            comment_buf = []
            item_index += 1
        elif stripped.startswith("#"):
            comment_buf.append(stripped.lstrip("# "))

    return entries


def _load_pending_links() -> set[str]:
    """Return normalized URLs already present in the pending translations file."""
    entries = _load_pending_entries()
    return set().union(*map(_entry_urls, entries))


def filter_published(
    entries: list[dict], published_links: set[str]
) -> list[dict]:
    pending_links = _load_pending_links()
    filtered: list[dict] = []
    for e in entries:
        link = e["link"]
        norm = _normalize_url(link)
        if norm in published_links:
            logging.info("  Skipping published link: %s", link)
            continue
        if match := _is_fuzzy_duplicate(norm, published_links):
            logging.info("  Skipping fuzzy-published link: %s (~= %s)", link, match)
            continue
        if norm in pending_links:
            logging.info("  Skipping already-pending link: %s", link)
            continue
        if match := _is_fuzzy_duplicate(norm, pending_links):
            logging.info("  Skipping fuzzy-pending link: %s (~= %s)", link, match)
            continue
        filtered.append(e)
    return filtered


# ---------------------------------------------------------------------------
# Step 4 – Translate descriptions & detect website language
# ---------------------------------------------------------------------------


def _detect_website_language(url: str) -> str | None:
    """Return an uppercase ISO 639-1 code if the site is *not* English."""
    try:
        resp = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=True,
        )
        resp.raise_for_status()
        # Only inspect the first chunk – no need to parse the whole page.
        soup = BeautifulSoup(resp.text[:20_000], "html.parser")
        html_tag = soup.find("html")
        if html_tag:
            lang_attr = (html_tag.get("lang") or "").strip().lower()
            if lang_attr:
                lang_code = lang_attr.split("-")[0]
                if lang_code and lang_code != "en":
                    return lang_code.upper()
    except Exception:
        pass
    return None


def _translate_deepl(text: str, api_key: str) -> str:
    """Translate using DeepL API."""
    client = deepl.DeepLClient(api_key)
    try:
        result = client.translate_text(text, source_lang="CA", target_lang="EN-US")
        return result.text
    except deepl.DeepLException:
        # Fallback: let DeepL auto-detect the source language
        result = client.translate_text(text, target_lang="EN-US")
        return result.text


def _translate_google(text: str) -> str:
    """Translate using Google Translate via deep-translator (no key needed)."""
    from deep_translator import GoogleTranslator

    return GoogleTranslator(source="ca", target="en").translate(text)


def _translate(text: str, deepl_key: str = "") -> str:
    """Translate text, using DeepL if a key is provided, otherwise Google Translate."""
    if deepl_key:
        return _translate_deepl(text, deepl_key)
    return _translate_google(text)


def translate_and_enrich(entries: list[dict], deepl_key: str = "") -> list[dict]:
    """Translate descriptions to English and detect website languages."""
    for entry in entries:
        # -- Translation --
        if entry["desc_ca"]:
            try:
                entry["desc_en"] = _translate(entry["desc_ca"], deepl_key)
            except Exception as exc:
                logging.warning("Translation failed: %s", exc)
                entry["desc_en"] = entry["desc_ca"]
        else:
            entry["desc_en"] = ""

        # -- Language detection --
        logging.info("  Detecting language for %s", entry["link"])
        lang = _detect_website_language(entry["link"])
        if lang:
            entry["lang"] = lang

    return entries


# ---------------------------------------------------------------------------
# Step 5 – Create the new post scaffold (idempotent)
# ---------------------------------------------------------------------------


def create_post_scaffold(
    max_rid: int, empty_post_dates: set[date], post_date: date | None = None
) -> Path | None:
    """Create a blank post file unless one already exists for this date."""
    today = post_date or date.today()
    if today in empty_post_dates:
        logging.info(
            "An empty post for %s already exists – skipping scaffold creation",
            today.isoformat(),
        )
        return None

    next_rid = max_rid + 1
    year_dir = POSTS_DIR / str(today.year)
    year_dir.mkdir(parents=True, exist_ok=True)

    filename = f"{today.isoformat()}-{next_rid}.md"
    filepath = year_dir / filename

    content = (
        "---\n"
        f"date: {today.isoformat()}\n"
        "layout: rafaga\n"
        f"rid: {next_rid}\n"
        "rafagas: []\n"
        "---\n"
    )
    filepath.write_text(content)
    logging.info("Created post scaffold: %s", filepath)
    return filepath


# ---------------------------------------------------------------------------
# Step 6 – Write the pending translations file
# ---------------------------------------------------------------------------


def _render_entry(r: dict) -> str:
    """Render one pending entry as a YAML list item, with an optional comment."""
    lines: list[str] = []
    original = r.get("_original")
    if original:
        for cline in original.splitlines():
            lines.append(f"# {cline}")

    # Let PyYAML handle quoting and line-wrapping for the entry fields.
    data = {k: v for k, v in r.items() if k != "_original"}
    entry_yaml = yaml.dump(
        [data],
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=120,
    ).strip()
    lines.append(entry_yaml)
    return "\n".join(lines)


def write_pending_file(entries: list[dict]) -> None:
    """Append translated entries to the pending YAML file for human review.

    New entries are reversed before appending so the file stays oldest-first
    (the feed delivers entries newest-first).
    """
    today = date.today().isoformat()

    # Load existing pending entries (with comments preserved as _original).
    existing: list[dict] = []
    if PENDING_FILE.exists():
        existing = _load_pending_entries()

    new_entries: list[dict] = []
    for entry in entries:
        original = entry.get("desc_ca", "")
        if entry.get("published"):
            original = f"[{entry['published']}] {original}"
        r: dict = {
            "_original": original,
            "desc": entry.get("desc_en", ""),
            "keyw": "",
            "link": entry["link"],
            "src": entry["link"],
        }
        if "lang" in entry:
            r["lang"] = entry["lang"]
        new_entries.append(r)

    # Feed is newest-first; reverse so appended entries are oldest-first.
    existing = existing + new_entries[::-1]

    header = (
        f"# Pending rafagas from Mastodon feed\n"
        f"# Updated: {today}\n"
        f"# Copy entries into the post file and fill in the 'keyw' field\n\n\n"
    )

    body = "\n".join(_render_entry(r) for r in existing)
    PENDING_FILE.write_text(header + body + "\n")
    logging.info(
        "Appended %d new entries to %s (total: %d)",
        len(entries),
        PENDING_FILE,
        len(existing),
    )


# ---------------------------------------------------------------------------
# Step 6b – Attach entries straight to the post (used by the "new post" PR flow)
# ---------------------------------------------------------------------------


def find_post(post_date: date) -> Path | None:
    """Return the latest rafaga post file dated *post_date* (empty or not)."""
    found: list[Path] = []
    for md in sorted((POSTS_DIR / str(post_date.year)).glob(f"{post_date.isoformat()}-*.md")):
        try:
            post = frontmatter.load(md.open())
        except Exception as exc:
            logging.warning("Could not parse %s: %s", md, exc)
            continue
        if post.get("layout") == "rafaga":
            found.append(md)
    return found[-1] if found else None


def post_links(post_path: Path) -> set[str]:
    """Normalized links already present in *post_path*."""
    rafagas = frontmatter.load(post_path.open()).get("rafagas")
    if not isinstance(rafagas, list):
        return set()
    return set().union(*map(_entry_urls, rafagas))


_EMPTY_LIST_RE = re.compile(r"^rafagas:[ \t]*\[\][ \t]*$", re.M)
_ITEM_RE = re.compile(r"^([ \t]*)- desc:", re.M)
_FM_END_RE = re.compile(r"^---[ \t]*$", re.M)


def _insert_after_list(front: str, block: str) -> str:
    """Insert *block* right after the last item of the ``rafagas:`` list."""
    lines = front.split("\n")
    start = next((i for i, l in enumerate(lines) if re.match(r"rafagas:", l)), None)
    if start is None:
        raise SystemExit("error: post has no `rafagas:` key")
    last = start
    for i in range(start + 1, len(lines)):
        l = lines[i]
        if l.strip() == "":
            continue
        if l[0] in " \t-#":
            last = i
        else:
            break
    lines[last + 1 : last + 1] = ["", *block.split("\n")]
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def write_entries_to_post(post_path: Path, entries: list[dict]) -> None:
    """Append translated entries to the ``rafagas`` list of *post_path*.

    Existing entries and the rest of the file are left byte-for-byte intact, so
    the function is safe to run again on a post that was already completed or
    edited by hand. Entries are written oldest-first (the feed delivers
    newest-first); ``keyw`` is left empty for the reviewer.
    """
    items = []
    for entry in entries[::-1]:
        r: dict = {
            "desc": entry.get("desc_en", ""),
            "keyw": "",
            "link": entry["link"],
            "src": entry["link"],
        }
        if "lang" in entry:
            r["lang"] = entry["lang"]
        items.append(r)
    if not items:
        return

    text = post_path.read_text()
    ends = list(_FM_END_RE.finditer(text))
    if len(ends) < 2 or ends[0].start() != 0:
        raise SystemExit(f"error: {post_path} has no frontmatter block")
    fm_end = ends[1].start()
    front = text[:fm_end]

    first_item = _ITEM_RE.search(front)
    indent = first_item.group(1) if first_item else ""
    dumped = yaml.dump(
        items,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=120,
    )
    block = "\n".join((indent + l) if l else l for l in dumped.rstrip("\n").split("\n"))
    block = block.replace("\n" + indent + "- ", "\n\n" + indent + "- ")

    if _EMPTY_LIST_RE.search(front):
        front = _EMPTY_LIST_RE.sub(lambda _: "rafagas:\n\n" + block + "\n", front, count=1)
    else:
        front = _insert_after_list(front, block)
    post_path.write_text(front + text[fm_end:])
    logging.info("Attached %d entries to %s", len(items), post_path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch Raf's Mastodon feed, translate entries, and scaffold a new post."
    )
    parser.add_argument(
        "--date",
        default=os.environ.get("POST_DATE"),
        help="Date for the new post (YYYY-MM-DD, env: POST_DATE). Defaults to today.",
    )
    parser.add_argument(
        "--deepl-api-key",
        default=DEEPL_API_KEY,
        help="DeepL API key (env: DEEPL_API_KEY). If omitted, falls back to Google Translate.",
    )
    parser.add_argument(
        "--rss-url",
        default=MASTODON_FEED_URL,
        help="RSS feed URL to fetch entries from (env: RAF_RSS_URL). "
        "Defaults to https://mastodon.social/@Raf.rss",
    )
    parser.add_argument(
        "--to-post",
        action="store_true",
        default=os.environ.get("TO_POST", "").lower() in ("1", "true", "yes"),
        help="Attach the new entries to the new post instead of "
        "pending_rafagas.yaml (env: TO_POST).",
    )
    args = parser.parse_args()

    # Resolve --date: parse string values from CLI or env, leave None as-is.
    if isinstance(args.date, str):
        try:
            args.date = date.fromisoformat(args.date)
        except ValueError:
            parser.error(f"invalid date: '{args.date}' (expected YYYY-MM-DD)")

    deepl_key = args.deepl_api_key
    feed_url = args.rss_url

    logging.basicConfig(
        level=logging.INFO,
        format=" %(asctime)s - %(levelname)-8s %(message)s",
        datefmt="%I:%M:%S %p",
    )

    if deepl_key:
        logging.info("Using DeepL for translations")
    else:
        logging.info(
            "DEEPL_API_KEY not set – falling back to Google Translate "
            "(set the key for higher-quality translations)"
        )

    # Step 1
    logging.info("Gathering existing post data …")
    published_links, max_rid, empty_post_dates = gather_existing_data()
    logging.info(
        "Found %d published links, max rid = %d, empty scaffolds on = %s",
        len(published_links),
        max_rid,
        ", ".join(d.isoformat() for d in sorted(empty_post_dates)) or "none",
    )

    # Step 2
    logging.info("Fetching Mastodon feed from %s …", feed_url)
    feed_entries = fetch_mastodon_feed(feed_url)
    logging.info("Found %d entries in feed", len(feed_entries))

    # Step 3
    target_post: Path | None = None
    if args.to_post:
        # Idempotent: complete the existing post for this date, if any, and
        # never re-add a link it already holds (even beyond the lookback window).
        target_post = find_post(args.date or date.today())
        if target_post:
            logging.info("Completing existing post %s", target_post)
            published_links |= post_links(target_post)
    new_entries = filter_published(feed_entries, published_links)
    logging.info("Found %d new (unpublished) entries", len(new_entries))

    if not new_entries:
        logging.info("Nothing new to process – done.")
        return

    # Step 4
    logging.info("Translating descriptions and detecting languages …")
    translated = translate_and_enrich(new_entries, deepl_key=deepl_key)

    # Step 5
    if args.to_post:
        if target_post is None:
            target_post = create_post_scaffold(max_rid, empty_post_dates, post_date=args.date)
        write_entries_to_post(target_post, translated)
    else:
        create_post_scaffold(max_rid, empty_post_dates, post_date=args.date)
        # Step 6
        write_pending_file(translated)

    logging.info("Done!")


if __name__ == "__main__":
    main()
