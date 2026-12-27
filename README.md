# pagewatch

A small scheduled job that watches a handful of pages and publishes a daily digest of
what changed on them.

https://ahmed7ossam007.github.io/pagewatch/

## Why this exists

Following a few changelogs and blogs means opening the same four pages every morning to
work out what is actually new. Most of the time nothing has changed, and when something
has, it is buried in a wall of navigation and sidebars. This reduces that to one page: the
lines that appeared, the lines that disappeared, and nothing else.

It also has to be cheap and boring. It runs once a day on GitHub Actions, makes one request
per source, and commits a static page. There is no database, no server and no API key, so
there is nothing to keep alive.

## How it runs

`.github/workflows/daily-digest.yml` runs the script once a day (and on demand). The script
fetches each source, extracts the readable text, compares it with the snapshot from the
previous run, rewrites `index.html`, and the workflow commits `index.html` and
`snapshots.json` back to the repository. GitHub Pages serves the result.

```
watchlist.json ──▶ fetch ──▶ extract text ──▶ diff against snapshots.json ──▶ index.html
```

## Adding or removing a source

Edit `watchlist.json`:

```json
{
  "title": "Daily page digest",
  "sources": [
    { "name": "GitHub Changelog", "url": "https://github.blog/changelog/" }
  ]
}
```

The name becomes the file-safe key used in the snapshots, so renaming a source resets its
history.

## Running it yourself

```console
python pagewatch.py                # fetch, compare, write index.html
python pagewatch.py --dry-run      # compare without writing anything
python pagewatch.py --only Python  # one source
python pagewatch.py --json         # machine readable summary
```

Python 3.9 or newer, standard library only. Nothing to install.

## What it deliberately does

- **One request per source per day.** A watcher that polls is a watcher that gets blocked.
- **Respects `robots.txt`.** A disallowed page is reported as skipped, not fetched.
- **Two attempts with a growing pause, a 20-second timeout and a 2 MB cap.** A slow site
  delays the run by seconds rather than hanging it.
- **A failing source never fails the run.** It appears in the digest with the error, and the
  other sources still get compared. A daily job that dies silently is worse than a partial
  one.
- **Snapshots are written through a temporary file.** A crash mid-write cannot leave a
  truncated snapshot that makes the next run report every line as new.
- **Text, not markup.** Extraction drops scripts, styles and the document head, so a changed
  analytics tag is not reported as a change.

## Limits

- It compares text, not structure. A page that reorders its navigation without changing
  wording shows nothing.
- Pages that render their content with JavaScript will look empty. This reads HTML.
- No per-element tracking or notifications; the digest is a page you visit.

## Tests

```console
pytest
```

13 tests: text extraction, whitespace normalisation, the diff, slug generation, watchlist
parsing, HTML escaping in the output, first-run and changed-run behaviour, failure
isolation, and dry-run side effects.
