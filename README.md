# Humble Bundle Downloader

[![PyPI](https://img.shields.io/pypi/v/humblebundle-downloader.svg)](https://pypi.python.org/pypi/humblebundle-downloader)
[![PyPI](https://img.shields.io/pypi/l/humblebundle-downloader.svg)](https://pypi.python.org/pypi/humblebundle-downloader)

**Download all of your content from your Humble Bundle Library!**

The first time this runs it may take a while because it will download everything.
After that it will only download the content that has been updated or is missing.

## Features

- supports Humble Bundle's current Next.js / Ory session library (`ory_session_*`) as well as the legacy `_simpleauth_sess` API
- support for Humble Trove _(`--trove` flag)_
- downloads new and updated content from your Humble Bundle Library on each run _(only check for updates if using `--update`)_
- optional flat 2-level `<bundle_lowercase_underscores>/<file>` layout that reuses matching existing bundle folders _(`--flat` flag)_
- skip files (and extracted archive directories) already present on disk and record them in `.cache.json` _(`--skip-existing` flag)_
- preview planned bundle folders, skipped files, and download totals without writing anything _(`--dry-run` flag)_
- cli command for easy use (downloading will also work on a headless system)
- works for SSO and 2FA accounts
- optional progress bar for each item downloaded _(`--progress` flag)_
- optional filter by file types using an include _or_ exclude list _(`--include/--exclude` flag)_
- optional filter by platform types like video, ebook, etc... _(`--platform` flag)_

## Install

### Using `uv` (recommended for local development / fork)

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e .
```

### Using `pip`

```bash
pip install .
```

### Using Docker

Remember to mount your download directory in the container using Docker's `-v` argument:

```bash
docker run ghcr.io/xtream1101/humblebundle-downloader -h
```

## Instructions

### 1. Getting cookies

Log in to `https://www.humblebundle.com/home/library` in your browser and open Developer Tools (`F12`).

- **Chrome / Brave / Edge:** Application -> Cookies -> `https://www.humblebundle.com`
- **Firefox:** Storage -> Cookies -> `https://www.humblebundle.com`

Depending on your account/session, Humble Bundle sets either:
- `ory_session_<id>` (current Ory Kratos auth), or
- `_simpleauth_sess` (legacy auth)

Save the cookie into a restricted local file (do not commit this file):

```bash
umask 077 && cat > cookies.txt
```

Paste one of the following formats, press `Enter`, then `Ctrl+D`:
- `ory_session_<id>=<VALUE>` (recommended for current Humble Bundle accounts)
- `_simpleauth_sess="<VALUE>"` or the bare quoted value `"<VALUE>"`
- Or a Netscape-format `cookies.txt` export from a browser extension (if formatting fails, normalize with `curl -b cookies.orig.txt --cookie-jar cookies.txt http://bogus`)

Alternatively, pass legacy `_simpleauth_sess` directly with `-s '"COOKIE_VALUE"'`.

### 2. Preview with `--dry-run`

Before downloading a large library, preview bundle matching and total download size:

```bash
hbd --cookie-file cookies.txt --library-path "/path/to/humblebundle" --flat --skip-existing --dry-run
```

### 3. Downloading your library

Default 3-level layout (`Library/Purchase Name/Item Name/file.ext`):

```bash
hbd --cookie-file cookies.txt --library-path "Downloaded Library" --progress
```

Flat 2-level layout (`Library/bundle_name_lowercase_underscores/file.ext`) reusing existing bundle folders and skipping files already on disk:

```bash
hbd --cookie-file cookies.txt --library-path "/path/to/humblebundle" --flat --skip-existing --progress
```

## Notes

- Inside your library folder, `.cache.json` tracks downloaded and skipped files so subsequent runs are fast and resumable.
- Use `--help` to see all available options.
- Find supported platforms for `--platform` under the **Platform** dropdown in your Humble Bundle Library.
- Download specific bundles with `-k` / `--keys` using either a v2 bundle UUID (from `/home/library/<uuid>`) or a legacy purchase key (`downloads?key=XXXX`).
