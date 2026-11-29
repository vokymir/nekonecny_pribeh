#!/usr/bin/env python3
"""
Step 1 of 2: crawl a Wix site.

  python wix_scraper.py                 # auto: incremental if a previous run exists, else full
  python wix_scraper.py --full          # re-crawl every post
  python wix_scraper.py --incremental   # only posts newer than what is already cached
  python wix_scraper.py --force-files   # also re-download files that already exist

What it keeps:
  scraped/pages/<slug>.html   rendered post HTML (scripts/styles removed), input for wix_to_hugo.py
  scraped/state.json          the "cache": which posts / files are already known
  site/static/files/*         PDFs, Word files... linked from any page

Incremental mode: the blog feed is newest-first. While scrolling / clicking "load more",
the crawler stops as soon as the last `stopAfterKnown` posts it has loaded are all already
in state.json, so it never walks the whole history again.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import unicodedata
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from playwright.async_api import Page, async_playwright

DEFAULTS = {
    "site": "",
    "blockPrimaryFolder": "",
    "mode": "auto",  # auto | full | incremental
    "stopAfterKnown": 5,
    "wait": 3,
    "initialWait": 12,
    "headless": False,
    "forceDownloadAgain": False,
    "dataDir": "scraped",
    "hugoDir": "site",
    "fileExtensions": [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                       ".odt", ".ods", ".rtf", ".txt", ".csv", ".zip"],
}

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico", ".avif")
CONTENT_TYPE_EXT = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/zip": ".zip",
    "text/plain": ".txt",
    "text/csv": ".csv",
}
POST_SELECTOR = 'article, [data-hook="post-title"], [data-hook="post-description"], h1'
FEED_SELECTOR = 'a[href*="/post/"], [data-hook="post-title"], a[href*="/category/"], a[href*="/blog/"]'
LOAD_MORE_SELECTORS = [
    'button[data-hook="load-more-button"]',
    '[data-hook="load-more"]',
    ".load-more-btn",
    'button:has-text("Načíst další")',
    'button:has-text("Zobrazit další")',
    'button:has-text("Load More")',
    'button:has-text("Další")',
]


# --------------------------------------------------------------------------- config / helpers

def as_bool(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def load_config(path: str = "config.json") -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Configuration file '{path}' not found.")
    cfg = {**DEFAULTS, **json.loads(p.read_text(encoding="utf-8"))}
    for key in ("headless", "forceDownloadAgain"):
        cfg[key] = as_bool(cfg[key])
    cfg["wait"] = float(cfg["wait"])
    cfg["initialWait"] = float(cfg["initialWait"])
    cfg["stopAfterKnown"] = int(cfg["stopAfterKnown"])
    if not urlparse(cfg["site"]).hostname:
        raise ValueError("config.json: 'site' is missing or not a valid URL.")
    return cfg


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_url(url: str) -> str:
    """Drop fragment, query and trailing slash so one page has exactly one key."""
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}{p.path.rstrip('/')}"


def is_post_url(url: str) -> bool:
    return "/post/" in urlparse(url).path


def is_crawlable_url(url: str, hostname: str) -> bool:
    """URL belongs to the site and is an HTML page (not a file / API endpoint)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or hostname.replace("www.", "") not in p.netloc:
        return False
    path = p.path.lower()
    if "/_files/" in path or "/_api/" in path or "/files/" in path:
        return False
    return not path.endswith(IMAGE_EXTS + (".pdf", ".doc", ".docx", ".zip", ".rar", ".mp3", ".mp4"))


def is_file_url(url: str, exts: tuple) -> bool:
    p = urlparse(url)
    path = unquote(p.path).lower()
    if path.endswith(IMAGE_EXTS):
        return False
    dn = parse_qs(p.query).get("dn", [""])[0].lower()  # Wix puts the original name in ?dn=
    if path.endswith(exts) or dn.endswith(exts):
        return True
    host = p.netloc.lower()
    # extension-less Wix storage URLs: decided after download from the Content-Type
    return "filesusr.com" in host or "usrfiles.com" in host or "/_files/" in path


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", unquote(text)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower() or "item"


def safe_filename(name: str) -> str:
    name = re.sub(r"[^\w.\-]+", "_", name.strip(), flags=re.UNICODE).strip("._")
    return name or "file"


# --------------------------------------------------------------------------- state ("the cache")

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = {"posts": {}, "files": {}, "last_run": None}
        if path.exists():
            self.data.update(json.loads(path.read_text(encoding="utf-8")))

    @property
    def posts(self) -> dict:
        return self.data["posts"]

    @property
    def files(self) -> dict:
        return self.data["files"]

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def slug_for_post(self, url: str) -> str:
        if url in self.posts:
            return self.posts[url]["slug"]
        base = slugify(urlparse(url).path.rsplit("/", 1)[-1])
        taken = {p["slug"] for p in self.posts.values()}
        slug, n = base, 2
        while slug in taken:
            slug, n = f"{base}-{n}", n + 1
        return slug

    def unique_file_name(self, name: str, url: str) -> str:
        """Same name is fine for the same URL; a different URL with the same name gets -2, -3..."""
        owners = {f["local"]: u for u, f in self.files.items()}
        stem, suffix = Path(name).stem, Path(name).suffix
        candidate, n = name, 2
        while candidate in owners and owners[candidate] != url:
            candidate, n = f"{stem}-{n}{suffix}", n + 1
        return candidate


# --------------------------------------------------------------------------- browser helpers

async def open_page(page: Page, url: str, cfg: dict, wait_for: str | None = None):
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    if wait_for:
        try:
            await page.wait_for_selector(wait_for, timeout=int(cfg["initialWait"] * 1000))
        except Exception:
            pass
    else:
        await page.wait_for_timeout(int(cfg["initialWait"] * 1000))
    await asyncio.sleep(cfg["wait"])


async def scroll_to_bottom(page: Page):
    """Incremental scroll so lazy-loaded content renders."""
    for _ in range(3):
        height = await page.evaluate("document.body.scrollHeight")
        for y in range(0, height, 300):
            await page.evaluate(f"window.scrollTo(0, {y})")
            await asyncio.sleep(0.05)
        await asyncio.sleep(1.0)


async def collect_links(page: Page) -> list[dict]:
    return await page.eval_on_selector_all(
        "a[href]",
        "ns => ns.map(n => ({href: n.href, text: (n.innerText || n.getAttribute('aria-label') || '').trim()}))",
    )


def ordered_post_links(links: list[dict], hostname: str) -> list[str]:
    """Post URLs in DOM order (feed is newest-first), de-duplicated."""
    seen, out = set(), []
    for item in links:
        url = norm_url(item["href"])
        if is_post_url(url) and is_crawlable_url(url, hostname) and url not in seen:
            seen.add(url)
            out.append(url)
    return out


async def expand_feed(page: Page, hostname: str, known: set[str], stop_after: int):
    """Scroll / click 'load more' until the whole feed is loaded, or (incremental) until the
    tail of the loaded feed consists of `stop_after` already-known posts."""
    try:
        await page.wait_for_selector(FEED_SELECTOR, timeout=15000)
    except Exception:
        pass

    last_count, stuck = 0, 0
    for attempt in range(1000):
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(2.5)

        clicked = False
        for selector in LOAD_MORE_SELECTORS:
            try:
                button = await page.query_selector(selector)
                if button and await button.is_visible():
                    await button.click()
                    print(f"  clicked 'load more' (attempt {attempt + 1})")
                    await asyncio.sleep(3.0)
                    clicked = True
                    break
            except Exception:
                continue

        posts = ordered_post_links(await collect_links(page), hostname)
        if len(posts) > last_count:
            print(f"  {len(posts)} post links loaded so far")
            last_count, stuck = len(posts), 0
        else:
            stuck += 1

        if known and stop_after > 0:
            tail = 0
            for url in reversed(posts):
                if url not in known:
                    break
                tail += 1
            if tail >= stop_after:
                print(f"  last {tail} loaded posts are already cached -> not going deeper into history")
                break

        if not clicked and stuck >= 3:
            print(f"  feed fully expanded ({len(posts)} posts)")
            break


STRIP_FOR_CACHE_JS = """() => {
    // make every href absolute so links can be matched against state.json later
    document.querySelectorAll('a[href]').forEach(a => a.setAttribute('href', a.href));
    document.querySelectorAll(
        'script:not([type="application/ld+json"]), style, link, svg, noscript, iframe, img, picture, video, #WIX_ADS'
    ).forEach(n => n.remove());
}"""


# --------------------------------------------------------------------------- files

def pick_file_name(url: str, content_type: str, exts: tuple) -> str | None:
    p = urlparse(url)
    dn = parse_qs(p.query).get("dn", [""])[0]
    name = safe_filename(unquote(dn) or unquote(p.path.rsplit("/", 1)[-1]))
    suffix = Path(name).suffix.lower()
    if suffix not in exts:
        guessed = CONTENT_TYPE_EXT.get(content_type)
        if not guessed or guessed not in exts:
            return None
        name = f"{Path(name).stem}{guessed}"
    return name


def pick_file_title(url: str, name: str, link_text: str) -> str:
    dn = parse_qs(urlparse(url).query).get("dn", [""])[0]
    if dn:
        return Path(unquote(dn)).stem
    stem = Path(name).stem
    looks_hashed = re.fullmatch(r"[0-9a-f]{4,8}_[0-9a-f]{16,}(~mv2)?", stem, flags=re.I)
    if link_text and 2 < len(link_text) <= 120 and (looks_hashed or not stem):
        return link_text
    return stem if not looks_hashed else (link_text or stem)


async def download_files(context, links: list[dict], found_on: str, cfg: dict, state: State, files_dir: Path):
    exts = tuple(cfg["fileExtensions"])
    files_dir.mkdir(parents=True, exist_ok=True)
    done = set()
    for item in links:
        url = (item["href"] or "").split("#")[0]
        if not url.startswith("http") or url in done or not is_file_url(url, exts):
            continue
        done.add(url)

        entry = state.files.get(url)
        if entry and (files_dir / entry["local"]).exists() and not cfg["forceDownloadAgain"]:
            if found_on not in entry["found_on"]:
                entry["found_on"].append(found_on)
            continue

        try:
            print(f"  downloading file: {url}")
            resp = await context.request.get(url, timeout=60000)
            if resp.status != 200:
                print(f"    skipped (HTTP {resp.status})")
                continue
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype.startswith(("text/html", "image/", "video/", "audio/")):
                continue
            name = pick_file_name(url, ctype, exts)
            if not name:
                continue
            body = await resp.body()
            name = state.unique_file_name(name, url)
            (files_dir / name).write_bytes(body)
            state.files[url] = {
                "local": name,
                "title": pick_file_title(url, name, item.get("text", "")),
                "size": len(body),
                "first_seen": entry["first_seen"] if entry else now_iso(),
                "found_on": [found_on] if not entry else sorted(set(entry["found_on"] + [found_on])),
            }
            state.save()
        except Exception as err:
            print(f"    failed: {err}")


# --------------------------------------------------------------------------- crawl

async def scrape_post(page, context, url, cfg, state, hostname, pages_dir, files_dir) -> list[dict]:
    await open_page(page, url, cfg, wait_for=POST_SELECTOR)
    await scroll_to_bottom(page)
    links = await collect_links(page)

    await download_files(context, links, url, cfg, state, files_dir)
    await page.evaluate(STRIP_FOR_CACHE_JS)
    html = await page.evaluate("document.documentElement.outerHTML")

    slug = state.slug_for_post(url)
    pages_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / f"{slug}.html").write_text("<!DOCTYPE html>\n" + html, encoding="utf-8")

    old = state.posts.get(url, {})
    state.posts[url] = {
        "slug": slug,
        "html": f"pages/{slug}.html",
        "first_seen": old.get("first_seen", now_iso()),
        "last_scraped": now_iso(),
    }
    state.save()
    print(f"  saved post -> {slug}")
    return links


async def scrape_listing(page, context, url, cfg, state, hostname, files_dir, known) -> list[dict]:
    await open_page(page, url, cfg)
    await expand_feed(page, hostname, known, cfg["stopAfterKnown"])
    await scroll_to_bottom(page)
    links = await collect_links(page)
    await download_files(context, links, url, cfg, state, files_dir)
    return links


async def crawl(cfg: dict, mode: str, force_files: bool):
    site = norm_url(cfg["site"])
    hostname = urlparse(site).hostname
    data_dir, hugo_dir = Path(cfg["dataDir"]), Path(cfg["hugoDir"])
    pages_dir, files_dir = data_dir / "pages", hugo_dir / "static" / "files"
    if force_files:
        cfg["forceDownloadAgain"] = True

    state = State(data_dir / "state.json")
    if mode == "auto":
        mode = "incremental" if state.posts else "full"
    incremental = mode == "incremental"
    known = set(state.posts) if incremental else set()
    print(f"Mode: {mode}  (cached posts: {len(state.posts)}, cached files: {len(state.files)})")

    posts_before, files_before = set(state.posts), set(state.files)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=cfg["headless"],
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080"],
        )
        context = await browser.new_context(viewport={"width": 1920, "height": 1080})
        page = await context.new_page()

        queue, queued = deque([site]), {site}
        while queue:
            url = queue.popleft()
            try:
                if is_post_url(url):
                    print(f"\n--- post: {url}")
                    links = await scrape_post(page, context, url, cfg, state, hostname, pages_dir, files_dir)
                else:
                    print(f"\n--- page: {url}")
                    links = await scrape_listing(page, context, url, cfg, state, hostname, files_dir, known)
            except Exception as err:
                print(f"  ERROR on {url}: {err}  (will be retried next run)")
                continue

            for item in links:
                nxt = norm_url(item["href"]) if item["href"] else ""
                if not nxt or nxt in queued or not is_crawlable_url(nxt, hostname):
                    continue
                if is_post_url(nxt) and incremental and nxt in state.posts:
                    continue  # already cached
                queued.add(nxt)
                queue.append(nxt)

        await browser.close()

    state.data["last_run"] = now_iso()
    state.save()
    print(f"\nDone. New posts: {len(set(state.posts) - posts_before)}, "
          f"new files: {len(set(state.files) - files_before)}. Next: python wix_to_hugo.py")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.json")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--full", action="store_true", help="re-crawl everything")
    group.add_argument("--incremental", action="store_true", help="only crawl what is new")
    ap.add_argument("--force-files", action="store_true", help="re-download files that already exist")
    args = ap.parse_args()

    cfg = load_config(args.config)
    mode = "full" if args.full else "incremental" if args.incremental else cfg["mode"]
    try:
        asyncio.run(crawl(cfg, mode, args.force_files))
    except KeyboardInterrupt:
        print("\nInterrupted - progress so far is saved in state.json.")
        sys.exit(130)


if __name__ == "__main__":
    main()
