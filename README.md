# wix2hugo

Scrape a Wix blog → Hugo markdown (TOML front matter) → plain Hugo site with
[Pagefind](https://pagefind.app) search → GitHub Pages. Runs locally or entirely on GitHub Actions.

```
wix_scraper.py   →  scraped/state.json + scraped/pages/*.html + site/static/files/*
wix_to_hugo.py   →  site/content/posts/*.md + site/content/files/*.md
pages.yml        →  hugo build + pagefind → branch "pages"
```

## Branch strategy

Three branches, each with exactly one job. Code, scraped data and the built website never mix.

| Branch | Contains | Written by | Notes |
|---|---|---|---|
| `main` | code: `wix_scraper.py`, `wix_to_hugo.py`, `config.json`, `site/layouts`, `site/hugo.toml`, `site/static/style.css`, `.github/workflows/` | you | the only branch you edit by hand |
| `data` | generated data: `scraped/state.json`, `site/content/posts/`, `site/content/files/`, `site/static/files/` | `scrape.yml` (or you, once, for the initial import) | created automatically; never merged into `main` |
| `pages` | the finished website (Hugo + Pagefind output) | `pages.yml` | one commit, force-pushed each build; GitHub Pages serves it |

```
 main (code) ──────────────┐
                           ├──► pages.yml: merge → hugo → pagefind ──► pages (website)
 data (scraped content) ───┘                     ▲
        ▲                                        │ triggers after every scrape
        └──── scrape.yml: pull data → scrape → convert → push ◄── cron / manual button
```

- `main` stays small and clean: no PDFs, no hundreds of generated `.md` files.
- `data` is the cache for incremental scraping and the permanent store of all posts and files, so your PC is no longer the only copy.
- `data` and `main` never share a history. `.gitignore` on `main` keeps generated files out (see setup).
- `pages.yml` and `scrape.yml` merge `data` over `main` in the workspace with `rsync`, excluding `_index.md` so section titles come from `main`.

## What the scripts do

**Incremental scraping.** The blog feed is newest-first. While scrolling / clicking "load more", the scraper
stops as soon as the last `stopAfterKnown` (default 5) loaded posts are all already in `scraped/state.json`.
Posts already in `state.json` are not fetched again. Edited *old* posts are not noticed: run a `full` scrape now
and then. Failed pages are not recorded, so the next run retries them.

**Files.** Every PDF/DOC/XLS/ZIP/… linked from any page is downloaded to `site/static/files/` and published with the
site. Each file gets its own page in `site/content/files/` with a download button, whatever its type.
For PDF / DOCX / TXT the text is extracted into that page, so Pagefind can search *inside* documents (Pagefind
only indexes HTML). Scanned PDFs, corrupt files and archives still get a page and a download button; they are just
found by title only.

**Raw HTML** (`scraped/pages/`) is git-ignored and only needed for the conversion step. Posts whose HTML is missing
are skipped by the converter and their existing `.md` stays untouched.

## Setup

### 1. Repository (`main`)

Add this to `.gitignore` so generated data stays out of `main`:

```
site/content/posts/*.md
site/content/files/*.md
!site/content/posts/_index.md
!site/content/files/_index.md
site/static/files/*
!site/static/files/.gitkeep
scraped/state.json
scraped/pages/
```

If you committed any of it earlier: `git rm -r --cached site/content/posts site/content/files site/static/files scraped/state.json`.

Put the workflows in `.github/workflows/`: `scrape.yml` and `pages.yml`.
Edit `config.json` (`site`, `blockPrimaryFolder`). If the Wix site is large, keep `headless: false`:
on the runner it runs under a virtual display, same as on your PC.

### 2. First data import (once)

Do the first full scrape on your PC (a full run can take hours, and a runner job is capped at 6 h), then push the
result to the `data` branch. From the project folder, in fish:

```fish
set URL (git remote get-url origin)
set D (mktemp -d)
cp -r scraped site $D/
cd $D
find site -name _index.md -delete
find site -name .gitkeep -delete
rm -rf site/layouts site/hugo.toml site/static/style.css scraped/pages
git init -b data
git add -A
git commit -m "initial data"
git remote add origin $URL
git push origin data
```

(bash: `URL=$(git remote get-url origin); D=$(mktemp -d)`, the rest is identical.)

### 3. GitHub Pages

**Settings → Pages → Build and deployment → Source: Deploy from a branch → `pages` / `(root)`.**
The `pages` branch appears after the first successful run of `pages.yml`.
Custom domain: set `BASE_URL` in `pages.yml`.

### 4. First run

**Actions → Scrape Wix → Run workflow → `incremental`.** When it finishes, `pages.yml` starts by itself
and publishes the site.

## Workflows

**`scrape.yml`**: cron (weekly by default) or manual with a mode: `auto` / `incremental` / `full`.
Pulls `data` → scrapes (Chromium under `xvfb`) → converts → commits to `data` only if something changed.
No `data` branch yet → it creates one and does a full scrape.

**`pages.yml`**: runs on pushes to `main` that touch `site/**`, after every `scrape.yml` run, and manually.
Merges `data` into the workspace → Hugo → Pagefind → force-push to `pages`.

Typical life:

- New posts appear on Wix → wait for the weekly cron, or run *Scrape Wix* manually → site updates by itself.
- Changing layout / title / CSS → edit on `main`, push → site rebuilds with the current data.

## Using it locally

```bash
pip install -r requirements.txt
playwright install chromium

python wix_scraper.py                # auto: full the first time, incremental afterwards
python wix_scraper.py --full         # re-crawl every post
python wix_scraper.py --incremental  # only what is new
python wix_scraper.py --force-files  # also re-download files that already exist
python wix_to_hugo.py                # cache → Hugo content (safe to re-run)
```

Preview (search only works on a build that went through Pagefind):

```bash
hugo --source site
npx -y pagefind@1.3.0 --site site/public
python -m http.server -d site/public 8000      # http://localhost:8000
```

Pull the current data from the runner into your working copy (e.g. before a local `--full` run):

```bash
git clone --branch data --single-branch --depth 1 <repo-url> /tmp/wix-data
rsync -a --exclude .git /tmp/wix-data/ ./
```

Do not run scrapes locally and on the runner at the same time: whoever pushes to `data` last wins.
If you scrape locally, push the result to `data` the same way as in the initial import (or just let the runner
do it).

## Customising

- Site title / description: `site/hugo.toml`. UI strings are Czech, in `site/layouts/`.
- Show dates in lists: `showDates = true` in `site/hugo.toml`.
- Always-light theme: delete the `@media (prefers-color-scheme: dark)` block in `site/static/style.css`.
- Post body extraction picks the first of `article`, `[data-hook=post-content]`,
  `[data-hook=post-description]`, `main` (`CONTENT_SELECTORS` in `wix_to_hugo.py`). The converter warns about
  posts that come out empty.
- Images are intentionally dropped; posts are text + files only.

## Limits and gotchas

- GitHub rejects single files over 100 MB; a Pages site is limited to about 1 GB.
- Scheduled workflows are paused after 60 days without repository activity; the manual button always works.
- A runner job is capped at 6 hours (`scrape.yml` uses 350 minutes). Large first scrapes belong on your PC.
- Wix may treat a GitHub datacenter IP differently from your home connection. If runner scrapes come back
  empty, check the log of the *Scrape* step.
- If the repo is public, the `data` branch is public too (the same content is published on the site anyway).
