"""Watch a list of pages and publish a daily digest of what changed.

Designed to be run by a scheduler: it reads watchlist.json, fetches each source
politely, compares the readable text against the snapshot from the previous run,
and writes one self-contained HTML page. A source that fails is reported in the
digest and does not stop the others, because the most annoying failure mode of a
daily job is silence.

    python pagewatch.py                 # fetch, compare, write index.html
    python pagewatch.py --dry-run       # show what would change, write nothing
    python pagewatch.py --only "Python"
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

USER_AGENT = "pagewatch/1.0 (one request per source per day)"
TIMEOUT_SECONDS = 20
MAX_BYTES = 2 * 1024 * 1024
MAX_LINES_SHOWN = 40
SKIP_TAGS = {"script", "style", "noscript", "svg", "head", "template", "iframe"}


class TextExtractor(HTMLParser):
    """Collects visible text, ignoring script, style and the document head."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._depth += 1
        elif tag in {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "section", "article"}:
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS and self._depth:
            self._depth -= 1
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section", "article"}:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self._depth:
            self.chunks.append(data)


def extract_text(document: str) -> str:
    """Turn an HTML document into stable, line-per-idea text."""
    parser = TextExtractor()
    parser.feed(document)
    raw = "".join(parser.chunks)
    lines = []
    for line in raw.splitlines():
        cleaned = re.sub(r"[ \t\u00a0]+", " ", line).strip()
        if cleaned and (not lines or lines[-1] != cleaned):
            lines.append(cleaned)
    return "\n".join(lines)


@dataclass
class Source:
    name: str
    url: str
    slug: str = ""

    def __post_init__(self) -> None:
        if not self.slug:
            self.slug = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-") or "source"


@dataclass
class Result:
    source: Source
    status: str = "unchanged"
    detail: str = ""
    changes: list[tuple[str, str]] = field(default_factory=list)
    word_count: int = 0

    @property
    def added(self) -> list[str]:
        return [line for kind, line in self.changes if kind == "+"]

    @property
    def removed(self) -> list[str]:
        return [line for kind, line in self.changes if kind == "-"]


def load_watchlist(path: Path) -> tuple[str, list[Source]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    title = payload.get("title") or "Daily page digest"
    sources = [Source(item["name"], item["url"]) for item in payload.get("sources", [])]
    if not sources:
        raise ValueError(f"{path.name} has no sources")
    return title, sources


def robots_allows(url: str, cache: dict[str, RobotFileParser]) -> bool:
    parts = urlparse(url)
    root = f"{parts.scheme}://{parts.netloc}"
    parser = cache.get(root)
    if parser is None:
        parser = RobotFileParser()
        parser.set_url(urljoin(root, "/robots.txt"))
        try:
            parser.read()
        except (urllib.error.URLError, OSError):
            return True  # no robots.txt reachable: treat as allowed
        cache[root] = parser
    try:
        return parser.can_fetch(USER_AGENT, url)
    except Exception:
        return True


def fetch(url: str, attempts: int = 2) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                body = response.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise ValueError("page is larger than the 2 MB limit")
                charset = response.headers.get_content_charset() or "utf-8"
                return body.decode(charset, errors="replace")
        except (urllib.error.URLError, OSError, ValueError) as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(str(last_error) if last_error else "request failed")


def compare(previous: str, current: str) -> list[tuple[str, str]]:
    """Return the changed lines in document order, as ("+" | "-", line) pairs.

    Keeping the order matters: a digest that lists every addition and only then
    every removal is much harder to follow than one that follows the page.
    """
    pairs: list[tuple[str, str]] = []
    for line in difflib.unified_diff(previous.splitlines(), current.splitlines(), lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            text = line[1:].strip()
            if text:
                pairs.append(("+", text))
        elif line.startswith("-") and not line.startswith("---"):
            text = line[1:].strip()
            if text:
                pairs.append(("-", text))
    return pairs


def load_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def save_state(path: Path, snapshots: dict[str, str]) -> None:
    """Write through a temporary file so a crash cannot leave a half file."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(snapshots, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def run(sources: list[Source], state: Path, dry_run: bool) -> list[Result]:
    snapshots = load_state(state)
    cache: dict[str, RobotFileParser] = {}
    results = []

    for source in sources:
        result = Result(source=source)
        try:
            if not robots_allows(source.url, cache):
                result.status = "skipped"
                result.detail = "robots.txt asks crawlers to stay away"
                results.append(result)
                continue

            text = extract_text(fetch(source.url))
            result.word_count = len(text.split())
            previous = snapshots.get(source.slug, "")

            if not previous:
                result.status = "new"
                result.detail = "first snapshot"
            else:
                result.changes = compare(previous, text)
                if result.changes:
                    result.status = "changed"
                else:
                    result.status = "unchanged"

            snapshots[source.slug] = text
        except Exception as error:  # a broken source must not stop the run
            result.status = "error"
            result.detail = str(error)[:200]
        results.append(result)

    if not dry_run:
        save_state(state, snapshots)
    return results


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title}</title>
<meta name="description" content="What changed on the pages I follow, checked once a day." />
<style>
:root {{
  --bg:#0b0e13; --panel:#11161d; --line:rgba(255,255,255,.09); --text:#e8edf4;
  --muted:#93a0b1; --accent:#5eead4; --warn:#fcd34d; --bad:#fca5a5; --good:#86efac;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --font:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
  color-scheme:dark;
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font-family:var(--font); line-height:1.6; -webkit-font-smoothing:antialiased; }}
body::before {{ content:""; position:fixed; inset:0; pointer-events:none;
  background:radial-gradient(48rem 26rem at 15% -10%, rgba(94,234,212,.09), transparent 60%); }}
.wrap {{ width:min(100% - 2.5rem, 820px); margin:0 auto; position:relative; }}
header {{ padding:clamp(2.5rem,8vh,4.5rem) 0 1.5rem; }}
h1 {{ font-size:clamp(1.9rem,5vw,2.7rem); letter-spacing:-.03em; margin:0 0 .5rem; line-height:1.05; }}
.stamp {{ font-family:var(--mono); font-size:.8rem; color:var(--muted); }}
.summary {{ display:flex; flex-wrap:wrap; gap:.4rem .9rem; margin:1.2rem 0 0; font-family:var(--mono); font-size:.76rem; color:var(--muted); }}
.summary span {{ padding:.2rem .6rem; border:1px solid var(--line); border-radius:999px; }}
.source {{ border-top:1px solid var(--line); padding:1.5rem 0; }}
.source-head {{ display:flex; flex-wrap:wrap; align-items:baseline; gap:.6rem .9rem; }}
.source h2 {{ font-size:1.05rem; margin:0; letter-spacing:-.01em; }}
.source a {{ color:var(--muted); font-size:.8rem; text-decoration:none; font-family:var(--mono); }}
.source a:hover {{ color:var(--accent); }}
.state {{ font-family:var(--mono); font-size:.68rem; text-transform:uppercase; letter-spacing:.1em; padding:.15rem .5rem; border-radius:6px; border:1px solid var(--line); }}
.changed {{ color:var(--good); border-color:rgba(134,239,172,.35); }}
.unchanged {{ color:var(--muted); }}
.new {{ color:var(--accent); border-color:rgba(94,234,212,.35); }}
.error {{ color:var(--bad); border-color:rgba(252,165,165,.35); }}
.skipped {{ color:var(--warn); border-color:rgba(252,211,77,.35); }}
.note {{ color:var(--muted); font-size:.85rem; margin:.6rem 0 0; }}
.changes {{ margin:.8rem 0 0; padding:0; list-style:none; font-size:.88rem; }}
.changes li {{ padding:.28rem 0 .28rem 1.1rem; position:relative; color:var(--text); }}
.changes li::before {{ position:absolute; left:0; font-family:var(--mono); }}
.changes .add::before {{ content:"+"; color:var(--good); }}
.changes .del::before {{ content:"-"; color:var(--bad); }}
.changes .del {{ color:var(--muted); text-decoration:line-through; text-decoration-color:rgba(147,160,177,.5); }}
.more {{ color:var(--muted); font-size:.8rem; margin:.5rem 0 0; }}
footer {{ border-top:1px solid var(--line); margin-top:2rem; padding:1.5rem 0 2.5rem; font-size:.8rem; color:var(--muted); }}
footer code {{ font-family:var(--mono); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{title}</h1>
    <p class="stamp">checked {stamp}</p>
    <div class="summary">{summary}</div>
  </header>
  <main>
{sections}
  </main>
  <footer>
    One request per source per day. Snapshots live in <code>snapshots.json</code>; this page is rebuilt by the scheduled workflow.
  </footer>
</div>
</body>
</html>
"""


def render(title: str, results: list[Result]) -> str:
    changed = sum(1 for item in results if item.status == "changed")
    failed = sum(1 for item in results if item.status == "error")
    summary = (
        f"<span>{len(results)} sources</span>"
        f"<span>{changed} changed</span>"
        f"<span>{failed} failed</span>"
    )
    sections = []
    for item in results:
        rows = []
        for kind, line in item.changes[:MAX_LINES_SHOWN]:
            css = "add" if kind == "+" else "del"
            rows.append(f'<li class="{css}">{html.escape(line)}</li>')
        extra = len(item.changes) - len(rows)
        more = f'<p class="more">and {extra} more lines</p>' if extra > 0 else ""
        note = f'<p class="note">{html.escape(item.detail)}</p>' if item.detail else ""
        listing = ('<ul class="changes">' + "".join(rows) + "</ul>") if rows else ""
        sections.append(
            f'  <section class="source">\n'
            f'    <div class="source-head">\n'
            f'      <h2>{html.escape(item.source.name)}</h2>\n'
            f'      <span class="state {item.status}">{item.status}</span>\n'
            f'      <a href="{html.escape(item.source.url)}">{html.escape(urlparse(item.source.url).netloc)}</a>\n'
            f'    </div>\n'
            f'    {note}\n'
            f'    {listing}\n'
            f'    {more}\n'
            f'  </section>'
        )
    return PAGE.format(
        title=html.escape(title),
        stamp=datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC"),
        summary=summary,
        sections="\n".join(sections),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="pagewatch", description="Publish a daily digest of what changed on a list of pages.")
    parser.add_argument("--config", default="watchlist.json", help="path to the watchlist (default: watchlist.json)")
    parser.add_argument("--state", default="snapshots.json", help="snapshot file (default: snapshots.json)")
    parser.add_argument("--out", default="index.html", help="digest file to write (default: index.html)")
    parser.add_argument("--only", help="limit the run to sources whose name contains this text")
    parser.add_argument("--dry-run", action="store_true", help="compare without writing anything")
    parser.add_argument("--json", action="store_true", help="print a machine readable summary")
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    try:
        title, sources = load_watchlist(config_path)
    except (OSError, ValueError, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.only:
        wanted = args.only.lower()
        sources = [source for source in sources if wanted in source.name.lower()]
        if not sources:
            print(f"error: no source matches {args.only!r}", file=sys.stderr)
            return 2

    results = run(sources, Path(args.state), args.dry_run)
    page = render(title, results)
    if not args.dry_run:
        Path(args.out).write_text(page, encoding="utf-8")

    if args.json:
        print(json.dumps([
            {"name": item.source.name, "url": item.source.url, "status": item.status,
             "added": len(item.added), "removed": len(item.removed), "detail": item.detail}
            for item in results
        ], indent=2))
    else:
        for item in results:
            marker = {"changed": "+", "new": "*", "unchanged": "=", "error": "!", "skipped": "-"}.get(item.status, "?")
            print(f"{marker} {item.source.name}: {item.status}"
                  + (f" (+{len(item.added)} -{len(item.removed)})" if item.status == "changed" else "")
                  + (f" - {item.detail}" if item.detail else ""))
        if not args.dry_run:
            print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
