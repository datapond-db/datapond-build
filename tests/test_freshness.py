"""Deterministic tests for the freshness report (all network mocked)."""
import json

import pytest

from datapond_build import freshness


class FakeResponse:
    def __init__(self, status_code=200, headers=None, payload=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise freshness.requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def file_item(**over):
    item = {"name": "zip", "kind": "file", "url": "https://example.gov/data.zip",
            "pinned": {"etag": "abc", "size": 100,
                       "last_modified": "Mon, 02 Nov 2026 13:35:41 GMT"}}
    item.update(over)
    return item


def test_file_unchanged(monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {
        "etag": "abc", "size": 100,
        "last_modified": "Mon, 02 Nov 2026 13:35:41 GMT"})
    r = freshness.check_source(file_item())
    assert r["status"] == "unchanged" and r["is_data_check"]


def test_file_changed_payload(monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {
        "etag": "zzz", "size": 100})
    r = freshness.check_source(file_item())
    assert r["status"] == "changed-payload"
    assert "etag" in r["detail"]


def test_file_pinned_404_is_new_edition(monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {})
    monkeypatch.setattr(freshness.requests, "head",
                        lambda *a, **k: FakeResponse(status_code=404))
    r = freshness.check_source(file_item())
    assert r["status"] == "new-edition"


def test_file_unreachable_is_inaccessible(monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {})

    def boom(*a, **k):
        raise freshness.requests.ConnectionError("dns")

    monkeypatch.setattr(freshness.requests, "head", boom)
    r = freshness.check_source(file_item())
    assert r["status"] == "inaccessible"


def test_file_no_overlap_is_unknown(monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {
        "size": 100})
    r = freshness.check_source(file_item(pinned={"sha256": "aa"}))
    assert r["status"] == "unknown"


def test_hold_never_contacts_source(monkeypatch):
    def boom(*a, **k):  # any network call fails the test
        raise AssertionError("hold must not contact the source")

    monkeypatch.setattr(freshness, "remote_identity", boom)
    monkeypatch.setattr(freshness.requests, "head", boom)
    monkeypatch.setattr(freshness.requests, "get", boom)
    r = freshness.check_source(file_item(hold=True))
    assert r["status"] == "hold"


def github_responses(head_sha, files):
    def fake_get(url, timeout=None, headers=None):
        if url.endswith("/commits/HEAD"):
            return FakeResponse(payload={"sha": head_sha})
        if "/compare/" in url:
            return FakeResponse(payload={"files": [{"filename": f} for f in files]})
        raise AssertionError(url)
    return fake_get


def test_github_tooling_only(monkeypatch):
    monkeypatch.setattr(freshness.requests, "get",
                        github_responses("b" * 40, [".github/workflows/x.yml", "renv.lock"]))
    r = freshness.check_source({"name": "repo", "kind": "github",
                                "repo": "o/r", "pinned": {"commit": "a" * 40},
                                "data_paths": ["data/"]})
    assert r["status"] == "tooling-only"


def test_github_data_changed(monkeypatch):
    monkeypatch.setattr(freshness.requests, "get",
                        github_responses("b" * 40, ["data/facilities.parquet"]))
    r = freshness.check_source({"name": "repo", "kind": "github",
                                "repo": "o/r", "pinned": {"commit": "a" * 40},
                                "data_paths": ["data/"]})
    assert r["status"] == "changed-payload"


def test_github_unchanged(monkeypatch):
    monkeypatch.setattr(freshness.requests, "get", github_responses("a" * 40, []))
    r = freshness.check_source({"name": "repo", "kind": "github",
                                "repo": "o/r", "pinned": {"commit": "a" * 40}})
    assert r["status"] == "unchanged"


def test_page_change_never_data(monkeypatch):
    monkeypatch.setattr(freshness.requests, "get",
                        lambda *a, **k: FakeResponse(text="November 2026 listing"))
    r = freshness.check_source({"name": "library page", "kind": "page",
                                "url": "https://example.gov/page",
                                "pinned": {"contains": "September 2026"}})
    assert r["status"] == "page-changed"
    assert r["is_data_check"] is False


def test_rollup_prefers_data_over_pages(monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {
        "etag": "abc", "size": 100,
        "last_modified": "Mon, 02 Nov 2026 13:35:41 GMT"})
    monkeypatch.setattr(freshness.requests, "get",
                        lambda *a, **k: FakeResponse(text="moved on"))
    spec = {"dataset_id": "x", "sources": [
        file_item(),
        {"name": "page", "kind": "page", "url": "https://example.gov/p",
         "pinned": {"contains": "old marker"}},
        {"name": "held", "kind": "file", "url": "https://bls.example/q", "hold": True},
    ]}
    report = freshness.check_freshness(spec)
    assert report["verdict"] == "unchanged"          # page change is not data change
    assert report["page_changes"] == ["page"]
    assert report["holds"] == ["held"]


def test_rollup_urgency(monkeypatch):
    monkeypatch.setattr(freshness, "check_source", lambda s, github_token=None: {
        "name": s["name"], "kind": "file", "is_data_check": True,
        "checked_at": "t", "status": s["status"]})
    spec = {"dataset_id": "x", "sources": [
        {"name": "a", "status": "unchanged"},
        {"name": "b", "status": "changed-payload"},
        {"name": "c", "status": "tooling-only"},
    ]}
    assert freshness.check_freshness(spec)["verdict"] == "changed-payload"


def test_markdown_and_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {
        "etag": "abc", "size": 100,
        "last_modified": "Mon, 02 Nov 2026 13:35:41 GMT"})
    spec = {"dataset_id": "x", "sources": [file_item()]}
    p = tmp_path / "sources.json"
    p.write_text(json.dumps(spec))
    out = tmp_path / "report.json"
    rc = freshness.main(["--spec", str(p), "--out", str(out), "--md"])
    assert rc == 0
    report = json.loads(out.read_text())
    assert report["verdict"] == "unchanged"
    md = capsys.readouterr().out
    assert "unchanged" in md and "x" in md


def test_cli_exit_3_on_change(tmp_path, monkeypatch):
    monkeypatch.setattr(freshness, "remote_identity", lambda url, headers=None: {
        "etag": "zzz", "size": 100})
    spec = {"dataset_id": "x", "sources": [file_item()]}
    p = tmp_path / "sources.json"
    p.write_text(json.dumps(spec))
    assert freshness.main(["--spec", str(p)]) == 3
