#!/usr/bin/env python3
"""
Step 2 of 2: turn what wix_scraper.py cached into Hugo content.

  python wix_to_hugo.py

  scraped/pages/*.html  ->  site/content/posts/<slug>.md   (+++ TOML front matter)
  site/static/files/*   ->  site/content/files/<slug>.md   (one page per file, with the
                            extracted text of PDF/DOCX so that Pagefind can search inside)

Safe to re-run any time. Posts whose HTML is no longer on disk (it is git-ignored) are
simply left alone, so the existing .md files stay as they are.
"""
from __future__ import annotations

import argparse
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup
from markdownify import markdownify

from wix_scraper import load_config, slugify

CONTENT_SELECTORS = [("article", {}), ("div", {"data-hook": "post-content"}),
                     ("div", {"data-hook": "post-description"}), ("main", {})]
METADATA_HOOKS = re.compile(
    r"post-meta|post-header|reaction|like|comment|view-count|read-time|post-stats|"
    r"post-list-item-content__author|share", re.I)
METADATA_CLASSES = re.compile(r"post-meta|reaction|like|comment|view-count|read-time|post-stats|post-footer|share", re.I)
LIKE_STATUS_RE = re.compile(r"Příspěvek\s+(?:není|je)\s+označen\w*\s+jako\s+Líbí\s+se\s+mi", re.I)
META_ITEM_RE = re.compile(
    r"^\d{1,2}\.\s*\d{1,2}\.(\s*\d{4})?$|(min|minut)\w*\s*(read|čtení)|čtení\s*:?\s*\d+", re.I)
TITLE_DATE_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
MAX_DOC_TEXT = 400_000


# --------------------------------------------------------------------------- small helpers

def clean_text(text: str) -> str:
    return " ".join((text or "").split())


def toml_str(value: str) -> str:
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", value)
    return json.dumps(value, ensure_ascii=False)


def front_matter(fields: dict) -> str:
    lines = ["+++"]
    for key, value in fields.items():
        if isinstance(value, bool):
            lines.append(f"{key} = {'true' if value else 'false'}")
        elif isinstance(value, list):
            lines.append(f"{key} = [{', '.join(toml_str(v) for v in value)}]")
        elif key == "date":
            lines.append(f"{key} = {value}")  # TOML local date, unquoted
        else:
            lines.append(f"{key} = {toml_str(str(value))}")
    lines.append("+++")
    return "\n".join(lines) + "\n"


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------- dates

def date_from_title(title: str) -> str | None:
    m = TITLE_DATE_RE.search(title)
    if m:
        day, month, year = map(int, m.groups())
        try:
            return datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def date_from_page(soup: BeautifulSoup) -> str | None:
    """Fallbacks when the title has no date: og/article meta, JSON-LD, <time datetime>."""
    candidates = []
    meta = soup.find("meta", {"property": "article:published_time"})
    if meta and meta.get("content"):
        candidates.append(meta["content"])
    for script in soup.find_all("script", {"type": "application/ld+json"}):
        try:
            blob = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        for item in blob if isinstance(blob, list) else [blob]:
            if isinstance(item, dict) and item.get("datePublished"):
                candidates.append(str(item["datePublished"]))
    for t in soup.find_all("time", attrs={"datetime": True}):
        candidates.append(t["datetime"])
    for c in candidates:
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", c)
        if m:
            return "-".join(m.groups())
    return None


# --------------------------------------------------------------------------- DOM cleaning

def find_post_body(soup: BeautifulSoup):
    for name, attrs in CONTENT_SELECTORS:
        found = soup.find(name, attrs)
        if found:
            return found
    return None


def find_title(soup: BeautifulSoup, body, fallback: str) -> tuple[str, object]:
    h1 = (body.find("h1") if body else None) or soup.find(attrs={"data-hook": "post-title"}) or soup.find("h1")
    if h1 and clean_text(h1.get_text()):
        return clean_text(h1.get_text()), h1
    og = soup.find("meta", {"property": "og:title"})
    if og and og.get("content"):
        return clean_text(og["content"]), None
    if soup.title and soup.title.string:
        return clean_text(soup.title.string), None
    return fallback, None


def strip_footer_container(body):
    """The 'author / 0 / 0 / Příspěvek není označen jako Líbí se mi' row: find the status
    text, then climb to the largest ancestor that is still just that little row."""
    status = None
    for tag in body.find_all(True):
        if LIKE_STATUS_RE.search(tag.get_text()) and not any(
            LIKE_STATUS_RE.search(c.get_text()) for c in tag.find_all(True)
        ):
            status = tag
    if status is None:
        return
    node = status
    status_text = clean_text(status.get_text())
    while node.parent is not None and node.parent is not body:
        residual = re.sub(r"[\d\s]+", " ", clean_text(node.parent.get_text()).replace(status_text, "")).strip()
        if len(residual) > 50:  # more than "author name + counts": real content, stop climbing
            break
        node = node.parent
    node.decompose()


def rewrite_links(body, page_url: str, post_by_url: dict, file_by_url: dict):
    """Local files -> /files/<name>, other cached posts -> /posts/<slug>/,
    links to uncached Wix pages -> plain text, external links stay."""
    for a in body.find_all("a", href=True):
        href = urljoin(page_url, a["href"]).split("#")[0]
        if href in file_by_url:
            a["href"] = "/files/" + quote(file_by_url[href]["local"])
        elif href.rstrip("/").split("?")[0] in post_by_url:
            a["href"] = f"/posts/{post_by_url[href.rstrip('/').split('?')[0]]['slug']}/"
        elif page_url.split("/")[2] in href:
            a.unwrap()


def clean_body_dom(body, title_tag, page_url, post_by_url, file_by_url):
    for tag in body.find_all(["img", "figure", "picture", "svg", "video", "button", "time"]):
        tag.decompose()
    for pattern, attr in ((METADATA_HOOKS, "data-hook"), (METADATA_CLASSES, "class")):
        for tag in body.find_all(attrs={attr: pattern}):
            tag.decompose()
    for lst in body.find_all(["ul", "ol"]):
        items = [clean_text(li.get_text()) for li in lst.find_all("li")]
        if items and len(items) <= 3 and all(META_ITEM_RE.search(i) for i in items):
            lst.decompose()
    if title_tag is not None and body.find("h1"):
        body.find("h1").decompose()  # title lives in front matter, don't repeat it
    strip_footer_container(body)
    rewrite_links(body, page_url, post_by_url, file_by_url)
    return body


# --------------------------------------------------------------------------- markdown cleaning

# whole-line chrome only: never delete a content line just because it contains "5 min" or "před"
CHROME_LINE_RE = re.compile(
    r"^\s*(?:"
    r"\d+\s*(?:min|mins|minut\w*)(?:\s+(?:read|čtení))?"
    r"|minut\w*\s+čtení\s*:?\s*\d+"
    r"|před\s+\d+\s+\w+"
    r"|\d+\s+(?:days?|dny|dnů|dní)\s+ago"
    r"|\d+\s*(?:views|comments|likes|zobrazení|komentáře|komentářů|lajků|lajky)"
    r")\s*$",
    re.I,
)
STRUCTURAL_RE = re.compile(r"^(#{1,6}\s|[-+]\s|\*\s|>|\||```|\d+\.\s)")


def normalize_paragraphs(md: str) -> str:
    """Wix wraps each line in its own <p>/<span>; join soft line breaks inside a paragraph,
    keep headings / lists / quotes / tables as they are."""
    out = []
    for block in re.split(r"\n\s*\n", md):
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        if all(STRUCTURAL_RE.match(ln) for ln in lines):
            out.append("\n".join(lines))
        else:
            out.append(" ".join(lines))
    return "\n\n".join(out)


def clean_markdown(md: str) -> str:
    md = re.sub(r"!\[.*?\]\(.*?\)", "", md)
    md = re.sub(r"\[image:.*?\]", "", md, flags=re.I)
    md = "\n".join(ln for ln in md.split("\n") if not LIKE_STATUS_RE.search(ln) and not CHROME_LINE_RE.match(ln))
    md = normalize_paragraphs(md)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def html_to_markdown(html: str) -> str:
    return clean_markdown(markdownify(html, heading_style="ATX", bullets="-", strip=["img"]))


# --------------------------------------------------------------------------- posts

def convert_post(html_path: Path, url: str, entry: dict, post_by_url: dict, file_by_url: dict) -> dict | None:
    soup = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser")
    body = find_post_body(soup)
    if body is None:
        return None
    title, title_tag = find_title(soup, body, entry["slug"].replace("-", " ").title())
    date = date_from_title(title) or date_from_page(soup) or entry["first_seen"][:10]
    body = clean_body_dom(body, title_tag, url, post_by_url, file_by_url)
    return {"title": title, "date": date, "slug": entry["slug"], "wix_url": url,
            "content": html_to_markdown(str(body))}


def write_posts(state: dict, pages_root: Path, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    post_by_url = state["posts"]
    file_by_url = state["files"]
    info = {}  # slug -> {title, date}, for the file pages
    written, skipped, empty = 0, 0, []
    for url, entry in sorted(post_by_url.items()):
        html_path = pages_root / entry["html"]
        if not html_path.exists():
            skipped += 1
            continue
        post = convert_post(html_path, url, entry, post_by_url, file_by_url)
        if post is None:
            print(f"  ! no content block found in {html_path.name}")
            continue
        if len(post["content"]) < 20:
            empty.append(post["slug"])
        fm = front_matter({k: post[k] for k in ("title", "date", "slug", "wix_url")} | {"draft": False})
        (out_dir / f"{post['slug']}.md").write_text(fm + "\n" + post["content"] + "\n", encoding="utf-8")
        info[post["slug"]] = {"title": post["title"], "date": post["date"]}
        written += 1
    print(f"Posts: {written} written, {skipped} skipped (HTML not on disk, existing .md kept)")
    if empty:
        print(f"  ! {len(empty)} posts have (almost) no body text, check selectors: {', '.join(empty[:8])}")
    return info


# --------------------------------------------------------------------------- files

def extract_document_text(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            text = "\n\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)
        elif ext == ".docx":
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", "ignore")
            text = re.sub(r"<w:p[ >].*?</w:p>", lambda m: "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", m.group(0))) + "\n\n", xml, flags=re.S)
            text = re.sub(r"<[^>]+>", "", text)
        elif ext in (".txt", ".csv"):
            text = path.read_text(encoding="utf-8", errors="ignore")
        else:
            return ""
    except Exception as err:
        print(f"  ! could not read text from {path.name}: {err}")
        return ""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"(?<!\n)\n(?!\n)", " ", text)  # soft wraps -> spaces
    text = re.sub(r"([\\`*_{}\[\]<>#|~])", r"\\\1", text)  # keep it from being parsed as markdown
    text = re.sub(r"(?m)^(\s*)([-+]|\d+\.)(\s)", r"\1\\\2\3", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_DOC_TEXT]


def existing_body(md_path: Path) -> str | None:
    if not md_path.exists():
        return None
    parts = md_path.read_text(encoding="utf-8").split("+++", 2)
    return parts[2].strip() if len(parts) == 3 else None


def write_file_pages(state: dict, files_dir: Path, out_dir: Path, post_info: dict, extract_text: bool):
    out_dir.mkdir(parents=True, exist_ok=True)
    slug_taken, count = set(), 0
    slug_of_post = {u: p["slug"] for u, p in state["posts"].items()}
    for url, entry in sorted(state["files"].items(), key=lambda kv: kv[1]["local"]):
        path = files_dir / entry["local"]
        if not path.exists():
            continue
        base = slugify(Path(entry["local"]).stem)
        slug, n = base, 2
        while slug in slug_taken:
            slug, n = f"{base}-{n}", n + 1
        slug_taken.add(slug)

        posts = [slug_of_post[u] for u in entry["found_on"] if u in slug_of_post]
        dates = [post_info[s]["date"] for s in posts if s in post_info]
        date = min(dates) if dates else entry["first_seen"][:10]

        md_path = out_dir / f"{slug}.md"
        body = ""
        if extract_text:
            cached = existing_body(md_path)
            fresh = cached is not None and md_path.stat().st_mtime >= path.stat().st_mtime
            body = cached if fresh else extract_document_text(path)

        fm = front_matter({
            "title": entry["title"], "date": date, "draft": False, "slug": slug,
            "file": f"files/{entry['local']}", "ext": path.suffix.lstrip(".").lower(),
            "size": human_size(path.stat().st_size), "posts": sorted(set(posts)),
        })
        md_path.write_text(fm + "\n" + body + "\n", encoding="utf-8")
        count += 1
    print(f"Files: {count} pages written")


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.json")
    args = ap.parse_args()
    cfg = load_config(args.config)

    data_dir, hugo_dir = Path(cfg["dataDir"]), Path(cfg["hugoDir"])
    state_path = data_dir / "state.json"
    if not state_path.exists():
        raise SystemExit(f"{state_path} not found - run wix_scraper.py first.")
    state = json.loads(state_path.read_text(encoding="utf-8"))

    post_info = write_posts(state, data_dir, hugo_dir / "content" / "posts")
    write_file_pages(state, hugo_dir / "static" / "files", hugo_dir / "content" / "files",
                     post_info, str(cfg.get("extractDocumentText", True)).lower() == "true")
    print("Done. Preview: hugo server -s site   (search needs the pagefind step, see README)")


if __name__ == "__main__":
    main()
