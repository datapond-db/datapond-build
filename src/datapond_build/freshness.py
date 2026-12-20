"""Reusable source manifest + freshness report.

A dataset's builder repo keeps a ``sources.json`` manifest describing every
source it consumes, with the identity recorded at the last release::

    {
      "dataset_id": "eoir",
      "sources": [
        {"name": "case data zip", "kind": "file",
         "url": "https://fileshare.eoir.justice.gov/EOIR%20Case%20Data.zip",
         "pinned": {"etag": "d2b2e0dcf6add1:0", "size": 4640147601,
                     "last_modified": "Mon, 02 Nov 2026 13:35:41 GMT"}},
        {"name": "FOIA library page", "kind": "page",
         "url": "https://www.justice.gov/eoir/foia-library-0"},
        {"name": "processed repo", "kind": "github",
         "repo": "deportationdata/ice", "pinned": {"commit": "906601f9..."},
         "data_paths": ["data/"]},
        {"name": "QCEW", "kind": "file", "url": "...", "hold": true}
      ]
    }

``check_freshness`` performs only bounded requests (HEAD for files, a GitHub
compare API call for repos, an optional ranged GET for pages) and classifies
each source as one of:

- ``unchanged``       data identity matches the pinned identity
- ``changed-payload`` data identity differs (file identity or data paths)
- ``new-edition``     the pinned file URL now 404s while the dataset page
                      moved on, or the caller marked a successor URL
- ``tooling-only``    repo moved but no data path changed
- ``page-changed``    a *page* check changed; never evidence of changed data
- ``hold``            the manifest says not to contact this source
- ``inaccessible``    the check could not be performed (with the error)
- ``unknown``         no comparable identity on either side

Page checks are reported separately from data checks: a web page timestamp is
never classified as a payload change. The dataset-level verdict is the most
urgent data-level status (new-edition > changed-payload > inaccessible >
unknown > tooling-only > unchanged), ignoring pages and holds.
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

import requests

from datapond_build.fetch import remote_identity

# most → least urgent for the dataset rollup (data checks only)
_URGENCY = ["new-edition", "changed-payload", "inaccessible", "unknown",
            "tooling-only", "unchanged"]

_DATA_KINDS = {"file", "github"}


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_file(item: dict) -> dict:
    url = item["url"]
    remote = remote_identity(url, headers=item.get("headers"))
    pinned = item.get("pinned") or {}
    if not remote:
        # Distinguish a dead pinned URL (404 → candidate new edition) from an
        # unreachable host.
        try:
            r = requests.head(url, timeout=30, allow_redirects=True,
                              headers=item.get("headers"))
            if r.status_code == 404 and pinned:
                return {"status": "new-edition",
                        "detail": "pinned URL now returns 404"}
            return {"status": "inaccessible",
                    "detail": f"HTTP {r.status_code}"}
        except requests.RequestException as e:
            return {"status": "inaccessible", "detail": str(e)[:200]}
    comparable = False
    for key in ("etag", "last_modified", "size", "sha256"):
        if pinned.get(key) is not None and remote.get(key) is not None:
            comparable = True
            if str(pinned[key]) != str(remote[key]):
                return {"status": "changed-payload", "remote": remote,
                        "detail": f"{key}: pinned {pinned[key]!r} != remote {remote[key]!r}"}
    if not comparable:
        return {"status": "unknown", "remote": remote,
                "detail": "no overlapping identity fields to compare"}
    return {"status": "unchanged", "remote": remote}


def _check_github(item: dict, token: str | None = None) -> dict:
    repo = item["repo"]
    pinned = (item.get("pinned") or {}).get("commit")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/commits/HEAD",
                         timeout=30, headers=headers)
        r.raise_for_status()
        head = r.json()["sha"]
    except (requests.RequestException, KeyError, ValueError) as e:
        return {"status": "inaccessible", "detail": str(e)[:200]}
    if not pinned:
        return {"status": "unknown", "remote": {"commit": head},
                "detail": "no pinned commit to compare"}
    if head == pinned:
        return {"status": "unchanged", "remote": {"commit": head}}
    # what changed between the pinned commit and HEAD?
    try:
        r = requests.get(
            f"https://api.github.com/repos/{repo}/compare/{pinned}...{head}",
            timeout=60, headers=headers)
        r.raise_for_status()
        files = [f["filename"] for f in r.json().get("files", [])]
        truncated = len(r.json().get("files", [])) >= 300
    except (requests.RequestException, KeyError, ValueError) as e:
        return {"status": "inaccessible", "remote": {"commit": head},
                "detail": f"compare failed: {str(e)[:160]}"}
    data_paths = item.get("data_paths") or []
    touched = [f for f in files
               if any(f == p or f.startswith(p.rstrip("/") + "/") or f.startswith(p)
                      for p in data_paths)]
    if touched:
        return {"status": "changed-payload", "remote": {"commit": head},
                "detail": f"data paths changed: {touched[:10]}"}
    if data_paths and not truncated:
        return {"status": "tooling-only", "remote": {"commit": head},
                "detail": f"{len(files)} files changed, none under data paths"}
    return {"status": "unknown", "remote": {"commit": head},
            "detail": "no data_paths given (or compare truncated); repo moved"}


def _check_page(item: dict) -> dict:
    url = item["url"]
    try:
        r = requests.get(url, timeout=30, headers={
            **(item.get("headers") or {}), "Range": "bytes=0-65535"})
        if r.status_code >= 400:
            return {"status": "inaccessible", "detail": f"HTTP {r.status_code}"}
    except requests.RequestException as e:
        return {"status": "inaccessible", "detail": str(e)[:200]}
    pinned = (item.get("pinned") or {})
    marker = pinned.get("contains")
    if marker is not None:
        found = marker in r.text
        return {"status": "unchanged" if found else "page-changed",
                "detail": f"marker {'found' if found else 'missing'}: {marker!r}"}
    return {"status": "unknown", "detail": "page reachable; no marker pinned"}


def check_source(item: dict, *, github_token: str | None = None) -> dict:
    kind = item.get("kind", "file")
    base = {"name": item.get("name"), "kind": kind,
            "is_data_check": kind in _DATA_KINDS, "checked_at": _now()}
    if item.get("hold"):
        return {**base, "status": "hold",
                "detail": "manifest hold: source not contacted"}
    if kind == "file":
        return {**base, **_check_file(item)}
    if kind == "github":
        return {**base, **_check_github(item, token=github_token)}
    if kind == "page":
        return {**base, **_check_page(item)}
    return {**base, "status": "unknown", "detail": f"unknown kind {kind!r}"}


def check_freshness(spec: dict, *, github_token: str | None = None) -> dict:
    """Check every source in ``spec`` and roll up a dataset verdict."""
    results = [check_source(s, github_token=github_token)
               for s in spec.get("sources", [])]
    data_statuses = {r["status"] for r in results
                     if r["is_data_check"] and r["status"] != "hold"}
    verdict = "unchanged"
    for status in _URGENCY:
        if status in data_statuses:
            verdict = status
            break
    if not data_statuses:
        verdict = "no-data-checks"
    return {
        "dataset_id": spec.get("dataset_id"),
        "checked_at": _now(),
        "verdict": verdict,
        "page_changes": [r["name"] for r in results
                         if r["status"] == "page-changed"],
        "holds": [r["name"] for r in results if r["status"] == "hold"],
        "sources": results,
    }


def render_markdown(report: dict) -> str:
    lines = [f"### {report['dataset_id']} — {report['verdict']} "
             f"(checked {report['checked_at']})", ""]
    for r in report["sources"]:
        scope = "data" if r["is_data_check"] else "page"
        detail = f" — {r['detail']}" if r.get("detail") else ""
        lines.append(f"- [{scope}] {r['name']}: **{r['status']}**{detail}")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """``python -m datapond_build.freshness --spec sources.json [--out report.json] [--md]``"""
    import argparse
    import os

    ap = argparse.ArgumentParser(description="Bounded source freshness report")
    ap.add_argument("--spec", required=True, type=Path,
                    help="sources manifest JSON (see module docstring)")
    ap.add_argument("--out", type=Path, help="write the JSON report here")
    ap.add_argument("--md", action="store_true", help="print a markdown summary")
    a = ap.parse_args(argv)
    spec = json.loads(a.spec.read_text(encoding="utf-8"))
    report = check_freshness(spec, github_token=os.environ.get("GITHUB_TOKEN"))
    if a.out:
        a.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(render_markdown(report) if a.md else json.dumps(report, indent=1))
    # exit 0 unchanged; 3 when anything needs attention (changed/new/inaccessible)
    return 0 if report["verdict"] in ("unchanged", "tooling-only",
                                      "no-data-checks") else 3


if __name__ == "__main__":
    raise SystemExit(main())
