# wix2hugo

Scrape a Wix blog → Hugo markdown (TOML front matter) → plain Hugo site with
[Pagefind](https://pagefind.app) search → GitHub Pages.

```
wix_scraper.py   →  scraped/state.json + scraped/pages/*.html + site/static/files/*
wix_to_hugo.py   →  site/content/posts/*.md + site/content/files/*.md
GitHub Action    →  hugo build + pagefind → branch "pages"
```

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
```

Edit `config.json` (`site`, `blockPrimaryFolder`). The old keys (`wait`, `recursive`, …) still work or are ignored.

## Usage

```bash
python wix_scraper.py                # auto: full the first time, incremental afterwards
python wix_scraper.py --full         # re-crawl everything (re-scrapes all posts)
python wix_scraper.py --incremental  # only what is new
python wix_scraper.py --force-files  # also re-download files that already exist
python wix_to_hugo.py                # cache -> Hugo content (safe to re-run)
```

**Incremental mode.** The blog feed is newest-first. While scrolling / clicking "load more", the
scraper stops as soon as the last `stopAfterKnown` (default 5) loaded posts are all already in
`scraped/state.json`, so it never walks the whole history. Posts already in `state.json` are not
re-fetched. Edited *old* posts are therefore not noticed: use `--full` now and then.
Failed pages are not recorded, so the next run retries them.

**The cache** is `scraped/state.json` (commit it). The raw HTML in `scraped/pages/` is git-ignored;
posts whose HTML is missing are skipped by the converter and their existing `.md` stays untouched.

**Files.** Every PDF/DOC/XLS/… linked from any page is downloaded to `site/static/files/`
and gets its own page in `site/content/files/`. For PDF / DOCX / TXT the text is extracted into that
page, so Pagefind can search *inside* documents (Pagefind itself only indexes HTML).
Scanned PDFs without a text layer are findable by title only.

## Preview locally

```bash
hugo --source site
npx -y pagefind@1.3.0 --site site/public
python -m http.server -d site/public 8000      # http://localhost:8000
```
(`hugo server` works for layouts, but search only works on a build that went through pagefind.)

## GitHub Pages

1. Push the repo to GitHub (branch `main`).
2. **Settings → Pages → Build and deployment → Source: Deploy from a branch → `pages` / `(root)`.**
   (The branch is created by the first workflow run; run the workflow once, then pick it.)
3. Every push touching `site/**` runs `.github/workflows/pages.yml`: Hugo → Pagefind → force-push to `pages`.
4. Custom domain? Set `BASE_URL` in the workflow.

Typical update: `python wix_scraper.py && python wix_to_hugo.py && git add -A && git commit -m "update" && git push`

## Customising

- Site title / description: `site/hugo.toml`. UI strings are Czech, in `site/layouts/`.
- Show dates in lists: `showDates = true` in `site/hugo.toml`.
- Post body extraction picks the first of `article`, `[data-hook=post-content]`,
  `[data-hook=post-description]`, `main` (`CONTENT_SELECTORS` in `wix_to_hugo.py`). The converter warns about
  posts that come out empty.
- Images are intentionally dropped (as in your previous converter); posts are text + files only.
