import json
from pathlib import Path

import pytest

import pagewatch


def test_extract_text_drops_scripts_and_styles():
    document = """
    <html><head><title>x</title><style>body{color:red}</style></head>
    <body><script>var secret = 1;</script><p>Real text</p><p>More text</p></body></html>
    """
    text = pagewatch.extract_text(document)
    assert "Real text" in text
    assert "More text" in text
    assert "secret" not in text
    assert "color:red" not in text


def test_extract_text_collapses_whitespace_and_duplicate_lines():
    text = pagewatch.extract_text("<p>a   b</p><p>a   b</p><p>c</p>")
    assert text.splitlines() == ["a b", "c"]


def test_compare_reports_changed_lines_in_order():
    pairs = pagewatch.compare("one\ntwo\nthree", "one\nthree\nfour")
    assert pairs == [("-", "two"), ("+", "four")]


def test_compare_is_empty_when_nothing_changed():
    assert pagewatch.compare("same\ntext", "same\ntext") == []


def test_slug_is_stable_and_safe():
    assert pagewatch.Source("Python Insider", "https://example.com").slug == "python-insider"
    assert pagewatch.Source("C++ / Rust!", "https://example.com").slug == "c-rust"


def test_load_watchlist_reads_title_and_sources(tmp_path):
    config = tmp_path / "watchlist.json"
    config.write_text(json.dumps({"title": "T", "sources": [{"name": "A", "url": "https://a.test"}]}))
    title, sources = pagewatch.load_watchlist(config)
    assert title == "T"
    assert sources[0].url == "https://a.test"


def test_load_watchlist_rejects_empty_list(tmp_path):
    config = tmp_path / "watchlist.json"
    config.write_text(json.dumps({"sources": []}))
    with pytest.raises(ValueError):
        pagewatch.load_watchlist(config)


def test_render_escapes_source_names():
    result = pagewatch.Result(source=pagewatch.Source("<script>", "https://example.com"))
    page = pagewatch.render("Digest", [result])
    assert "&lt;script&gt;" in page
    assert "<script>" not in page


def test_render_includes_each_state():
    results = [
        pagewatch.Result(source=pagewatch.Source("A", "https://a.test"), status="changed", changes=[("+", "new line")]),
        pagewatch.Result(source=pagewatch.Source("B", "https://b.test"), status="error", detail="timed out"),
    ]
    page = pagewatch.render("Digest", results)
    assert "changed" in page
    assert "error" in page
    assert "new line" in page
    assert "timed out" in page


def test_run_marks_a_first_snapshot_as_new(tmp_path, monkeypatch):
    monkeypatch.setattr(pagewatch, "robots_allows", lambda url, cache: True)
    monkeypatch.setattr(pagewatch, "fetch", lambda url: "<p>hello</p>")
    results = pagewatch.run([pagewatch.Source("A", "https://a.test")], tmp_path / "snapshots.json", False)
    assert results[0].status == "new"
    saved = json.loads((tmp_path / "snapshots.json").read_text())
    assert saved["a"] == "hello"


def test_run_detects_a_change_on_the_second_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(pagewatch, "robots_allows", lambda url, cache: True)
    monkeypatch.setattr(pagewatch, "fetch", lambda url: "<p>hello</p>")
    state = tmp_path / "snapshots.json"
    pagewatch.run([pagewatch.Source("A", "https://a.test")], state, False)

    monkeypatch.setattr(pagewatch, "fetch", lambda url: "<p>hello</p><p>world</p>")
    results = pagewatch.run([pagewatch.Source("A", "https://a.test")], state, False)
    assert results[0].status == "changed"
    assert results[0].changes == [("+", "world")]


def test_run_records_failures_without_stopping(tmp_path, monkeypatch):
    monkeypatch.setattr(pagewatch, "robots_allows", lambda url, cache: True)

    def explode(url):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(pagewatch, "fetch", explode)
    results = pagewatch.run([pagewatch.Source("A", "https://a.test"), pagewatch.Source("B", "https://b.test")], tmp_path / "s.json", False)
    assert [item.status for item in results] == ["error", "error"]
    assert "connection reset" in results[0].detail


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(pagewatch, "robots_allows", lambda url, cache: True)
    monkeypatch.setattr(pagewatch, "fetch", lambda url: "<p>hello</p>")
    pagewatch.run([pagewatch.Source("A", "https://a.test")], tmp_path / "snapshots.json", True)
    assert not (tmp_path / "snapshots.json").exists()
