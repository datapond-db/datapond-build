"""Dataset card rendering, HuggingFace upload, and exact-identity release verification.

The per-repo ``publish_to_hf.py`` scripts differ only in the card text. That
text lives in a ``card.yaml`` next to the build script::

    repo: Nason/dol-visas-database
    file: dol_visas.duckdb
    pretty_name: DOL H-1B LCA & PERM Labor Certification Database
    license: other            # plus license_name / license_link for public-domain sources
    tags: [immigration, h1b, perm]
    size_category: 1M<n<10M
    intro: |
      Every H-1B ... as a single queryable DuckDB database.
    quick_start_sql: |
      SELECT ... FROM visas.lca ...
    footer: |
      Build pipeline and documentation: https://github.com/...

Release model (since 0.1.5)
---------------------------

``publish_release`` publishes a dataset as an *exact-identity* release:

1. **Commit 1** uploads the database, the dictionary (when present) and a
   ``release-manifest.json`` (local SHA-256 + byte size of every data file,
   source identities, build provenance, schema counts, coverage, rights) in a
   single HF commit, so data and manifest can never be out of step.
2. **Commit 2** uploads the card (README.md) whose URLs are pinned to commit
   1's immutable revision. Two commits are used *because the card must embed
   the data revision*, which only exists once commit 1 returns; commit 2 sets
   ``parent_commit`` to commit 1 so nothing can interleave.
3. Every published file is then verified at the final revision through the
   Hub's repository object metadata (``HfApi.get_paths_info``): LFS files by
   their LFS ``sha256`` + size against the locally computed SHA-256; non-LFS
   files (README, manifest, small dictionaries) by their git blob OID, which
   is recomputed locally from the exact bytes (``sha1("blob <len>\\0" + bytes)``)
   + size. A missing path or any mismatch raises
   :class:`PublicationVerificationError`, so promotion cannot proceed.

The old size + ``_metadata``-count check (``verify_remote``) is kept only for
legacy callers: different content can share a byte size and aggregate counts,
so it must not gate promotion.

Tokens are taken from the argument or ``HF_TOKEN`` and are never printed.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import yaml
from huggingface_hub import CommitOperationAdd, HfApi, create_repo

from datapond_build.metadata import table_columns

MANIFEST_NAME = "release-manifest.json"
MANIFEST_VERSION = 1


class PublicationVerificationError(RuntimeError):
    """The published revision does not match the local artifacts exactly."""


@dataclass
class CardSpec:
    repo: str
    file: str
    pretty_name: str
    intro: str
    license: str = "other"
    tags: list[str] = field(default_factory=list)
    size_category: str = "10M<n<100M"
    quick_start_sql: str = ""
    alias: str = "db"
    footer: str = ""
    title: str | None = None
    table_columns: list[str] = field(default_factory=lambda: ["description", "row_count", "column_count"])
    # Hugging Face's card fields for licenses outside its list: ``license: other`` plus a
    # name and link (e.g. public-domain -> the source agency's terms page)
    license_name: str | None = None
    license_link: str | None = None
    # HF's dataset viewer cannot read a DuckDB file and renders a misleading
    # one-row JSON preview instead, so the card disables it by default. The
    # setting lives in the generated front matter, not in a one-time sweep, so
    # republishing can never resurrect the viewer.
    viewer: bool = False


def _license_extra(spec: CardSpec) -> str:
    out = ""
    if spec.license_name:
        out += f"license_name: {spec.license_name}\n"
    if spec.license_link:
        out += f"license_link: {spec.license_link}\n"
    return out


def load_card_spec(path: Path | str = "card.yaml") -> CardSpec:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return CardSpec(**data)


# ---------------------------------------------------------------------------
# hashing helpers


def sha256_file(path: Path | str, chunk: int = 1 << 20) -> str:
    """Streaming SHA-256 of ``path`` (hex)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def git_blob_sha1(path: Path | str, chunk: int = 1 << 20) -> str:
    """The git blob OID of ``path``'s exact bytes: sha1("blob <len>\\0" + bytes).

    This is what the Hub reports as ``blob_id`` for files stored in git
    (non-LFS), so comparing it verifies content identity, not just size.
    """
    size = Path(path).stat().st_size
    h = hashlib.sha1(f"blob {size}\0".encode())
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _git_blob_sha1_bytes(data: bytes) -> str:
    h = hashlib.sha1(f"blob {len(data)}\0".encode())
    h.update(data)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# card rendering


def render_card(spec: CardSpec, db_path: Path | str, *, changelog_path: Path | str | None = None,
                revision: str | None = None, dictionary_file: str | None = None,
                manifest_file: str | None = None) -> str:
    """Render the HF dataset card (YAML front matter + markdown) for ``db_path``.

    ``revision`` pins every URL in the card to an immutable commit
    (``/resolve/<revision>/...``). Publication always passes the data commit's
    OID; omitting it (``/resolve/main/``) is only for local ``--render-only``
    previews and must not be published.
    """
    con = duckdb.connect(str(db_path), read_only=True)
    have = table_columns(con, "_metadata")
    cols = [c for c in spec.table_columns if c in have]
    # Substantive tables only: _metadata/_columns-style technical relations
    # (any _-prefixed _metadata row) stay out of the card table and totals.
    substantive = r"table_name NOT LIKE '\_%' ESCAPE '\'"
    rows = con.execute(
        f"SELECT table_name, {', '.join(cols)} FROM _metadata WHERE {substantive} "
        "ORDER BY row_count DESC NULLS LAST"
    ).fetchall()
    total = con.execute(f"SELECT SUM(row_count) FROM _metadata WHERE {substantive}").fetchone()[0] or 0
    con.close()

    header = "| Table | " + " | ".join(c.replace("_", " ").title() for c in cols) + " |"
    sep = "|" + "---|" * (len(cols) + 1)
    body = []
    for r in rows:
        cells = []
        for c, v in zip(cols, r[1:]):
            cells.append(f"{v:,}" if isinstance(v, int) and c != "column_count" else ("" if v is None else str(v)))
        body.append(f"| `{r[0]}` | " + " | ".join(cells) + " |")
    ref = revision or "main"
    base = f"https://huggingface.co/datasets/{spec.repo}/resolve/{ref}"
    attach_url = f"{base}/{spec.file}"
    tags = "\n".join(f"  - {t}" for t in spec.tags)
    quick = spec.quick_start_sql.strip() or f"SELECT * FROM {spec.alias}._metadata;"
    card = f"""---
license: {spec.license}
{_license_extra(spec)}task_categories:
  - tabular-classification
  - tabular-regression
tags:
{tags}
pretty_name: {spec.pretty_name}
size_categories:
  - {spec.size_category}
{"" if spec.viewer else "viewer: false"}
---

# {spec.title or spec.pretty_name}

{spec.intro.strip()}
**{total:,} rows across {len(rows)} tables.**

{header}
{sep}
{chr(10).join(body)}

## Query it remotely

```sql
INSTALL httpfs; LOAD httpfs;
ATTACH '{attach_url}' AS {spec.alias} (READ_ONLY);

{quick}
```

Or with the datapond clients: Python `pip install datapond`, R `install.packages("datapond")`.
"""
    if revision:
        links = [f"[`{spec.file}`]({attach_url})"]
        if dictionary_file:
            links.append(f"[`{dictionary_file}`]({base}/{dictionary_file})")
        if manifest_file:
            links.append(f"[`{manifest_file}`]({base}/{manifest_file})")
        card += (f"\nThis card is pinned to release revision `{revision}`: "
                 + ", ".join(links) + ".\n")
    if spec.footer.strip():
        card += f"\n{spec.footer.strip()}\n"
    if changelog_path and Path(changelog_path).exists():
        card += "\n\n" + Path(changelog_path).read_text(encoding="utf-8")
    return card


# ---------------------------------------------------------------------------
# release manifest

# The construction-provenance fields a release manifest carries. Genuinely
# unknown historical fields stay None; publication never invents them.
BUILD_PROVENANCE_FIELDS = ("git_commit", "command", "environment", "built_at")


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _runtime_context(command: str | None = None) -> dict:
    """Git commit of the cwd, command line and environment of THIS process."""
    git_commit = None
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            git_commit = out.stdout.strip()
    except OSError:
        pass
    return {
        "git_commit": git_commit,
        "command": command or " ".join(sys.argv),
        "environment": (f"python {platform.python_version()}, duckdb {duckdb.__version__}, "
                        f"{platform.system()} {platform.machine()}"),
    }


def detect_build_provenance(command: str | None = None) -> dict:
    """Construction provenance of a build running in THIS process.

    Call this at *build* time and pass the result to
    :func:`build_release_manifest` / :func:`publish_release` as ``build=``
    (or persist it as a construction receipt next to the database).
    Publication never detects these fields itself: publishing an existing
    database is not construction, so without an explicit receipt the
    manifest's ``build`` fields stay ``None``. ``built_at`` is a UTC instant
    (``YYYY-MM-DDTHH:MM:SSZ``); derive calendar dates from it in UTC, or
    record an explicitly labeled local date separately — never backdate.
    """
    return {**_runtime_context(command), "built_at": _utc_now()}


def build_release_manifest(db_path: Path | str, spec: CardSpec, *, dataset_id: str | None = None,
                           dictionary_path: Path | str | None = None, sources: dict | None = None,
                           coverage: dict | None = None, build: dict | None = None) -> dict:
    """Assemble the release manifest for ``db_path`` (local hashes; no network).

    ``sources`` is a caller-provided dict of source identities (URLs, hashes,
    edition labels). ``coverage`` typically holds ``data_date_range``.

    ``build`` is the construction receipt: the provenance of the build that
    actually produced ``db_path`` (see :func:`detect_build_provenance`).
    Construction and publication are kept separate: the manifest's ``build``
    block holds only what the receipt states — fields the receipt omits stay
    ``None`` (never "now") — while the ``publication`` block records this
    publishing process (command, git commit, environment, ``published_at``).

    ``schema`` counts substantive tables only: ``_metadata``/``_columns``-style
    technical relations (any ``_``-prefixed ``_metadata`` row) are excluded
    from ``tables``, ``total_rows`` and ``table_rows`` and listed under
    ``technical_tables_excluded`` when present.
    """
    db_path = Path(db_path)
    con = duckdb.connect(str(db_path), read_only=True)
    substantive = r"table_name NOT LIKE '\_%' ESCAPE '\'"
    n_tables, total_rows = con.execute(
        f"SELECT COUNT(*), SUM(row_count) FROM _metadata WHERE {substantive}").fetchone()
    table_rows = dict(con.execute(
        f"SELECT table_name, row_count FROM _metadata WHERE {substantive} ORDER BY table_name").fetchall())
    technical = [r[0] for r in con.execute(
        r"SELECT table_name FROM _metadata WHERE table_name LIKE '\_%' ESCAPE '\' "
        "ORDER BY table_name").fetchall()]
    con.close()

    files = [{"name": spec.file, "role": "database",
              "sha256": sha256_file(db_path), "bytes": db_path.stat().st_size}]
    dictionary_file = None
    if dictionary_path is not None:
        dictionary_path = Path(dictionary_path)
        dictionary_file = dictionary_path.name
        files.append({"name": dictionary_file, "role": "dictionary",
                      "sha256": sha256_file(dictionary_path), "bytes": dictionary_path.stat().st_size})

    # Construction provenance comes ONLY from the provided receipt; a bare
    # publication of an existing database must not manufacture build fields.
    construction = {k: None for k in BUILD_PROVENANCE_FIELDS}
    if build:
        construction.update(build)
    schema = {"tables": n_tables, "total_rows": total_rows, "table_rows": table_rows}
    if technical:
        schema["technical_tables_excluded"] = technical
    return {
        "manifest_version": MANIFEST_VERSION,
        "dataset_id": dataset_id or spec.repo.split("/")[-1],
        "hf_repo": spec.repo,
        "attach_file": spec.file,
        "dictionary_file": dictionary_file,
        "files": files,
        "sources": sources or {},
        "build": construction,
        "publication": {**_runtime_context(), "published_at": _utc_now()},
        "schema": schema,
        "coverage": coverage or {},
        "rights": {"license": spec.license, "license_name": spec.license_name,
                   "license_link": spec.license_link},
    }


# ---------------------------------------------------------------------------
# exact-identity verification


def verify_revision(api: HfApi, repo: str, revision: str,
                    expected: dict[str, tuple[str, int, Path | bytes | None]]) -> dict[str, str]:
    """Verify every file in ``expected`` at ``revision`` through Hub object metadata.

    ``expected`` maps the path-in-repo to ``(local_sha256, local_bytes, source)``
    where ``source`` is the local Path or raw bytes (used to compute the git
    blob OID when the Hub stored the file in git rather than LFS).

    Verification method per file (returned as ``{path: method}``):

    - LFS files: the Hub's LFS object ``sha256`` + size against the local
      SHA-256 + size (``"lfs-sha256"``). The LFS OID *is* the content SHA-256,
      so a match is exact content identity.
    - non-LFS files: the Hub's git ``blob_id`` against the git blob SHA-1
      recomputed from the exact local bytes, plus size (``"git-blob-sha1"``).

    Raises :class:`PublicationVerificationError` on any missing path, missing
    hash, or mismatch — the caller must not promote the release.
    """
    paths = sorted(expected)
    info = {i.path: i for i in api.get_paths_info(repo, paths, revision=revision, repo_type="dataset")}
    methods: dict[str, str] = {}
    problems: list[str] = []
    for path in paths:
        local_sha, local_size, source = expected[path]
        remote = info.get(path)
        if remote is None:
            problems.append(f"{path}: missing at revision {revision}")
            continue
        if remote.size != local_size:
            problems.append(f"{path}: remote size {remote.size} != local {local_size}")
            continue
        lfs = getattr(remote, "lfs", None)
        if lfs is not None:
            if lfs.sha256 != local_sha:
                problems.append(f"{path}: remote LFS sha256 {lfs.sha256} != local {local_sha}")
                continue
            methods[path] = "lfs-sha256"
        else:
            if source is None:
                problems.append(f"{path}: stored non-LFS but no local bytes to compare git blob OID")
                continue
            local_blob = (_git_blob_sha1_bytes(source) if isinstance(source, bytes)
                          else git_blob_sha1(source))
            if getattr(remote, "blob_id", None) != local_blob:
                problems.append(f"{path}: remote git blob {getattr(remote, 'blob_id', None)} "
                                f"!= local {local_blob}")
                continue
            methods[path] = "git-blob-sha1"
    if problems:
        raise PublicationVerificationError(
            f"revision {revision} of {repo} failed exact-identity verification: " + "; ".join(problems))
    return methods


# ---------------------------------------------------------------------------
# release publication


@dataclass
class ReleaseResult:
    repo: str
    revision: str           # final verified revision (card commit)
    data_revision: str      # commit holding data + dictionary + manifest
    urls: dict[str, str]    # path-in-repo -> /resolve/<revision>/<path>
    manifest: dict
    manifest_path: Path | None
    verification: dict[str, str]   # path-in-repo -> method that verified it

    @property
    def attach_url(self) -> str:
        return self.urls[self.manifest["attach_file"]]


def publish_release(db_path: Path | str, spec: CardSpec, *, token: str | None = None,
                    dictionary_path: Path | str | None = None, dataset_id: str | None = None,
                    sources: dict | None = None, coverage: dict | None = None,
                    build: dict | None = None, changelog_path: Path | str | None = None,
                    manifest_out: Path | str | None = None) -> ReleaseResult:
    """Publish a coherent, exactly-verified release of ``db_path`` to ``spec.repo``.

    Commit 1: database + dictionary + release manifest (one HF commit, so the
    data and its manifest cannot diverge). Commit 2: README pinned to commit
    1's revision, with ``parent_commit`` set so no other commit interleaves.
    Two commits instead of one because the card must embed the immutable data
    revision, which exists only after commit 1.

    Every uploaded file is verified at the final revision by content identity
    (see :func:`verify_revision`); any failure raises
    :class:`PublicationVerificationError` before anything is returned, so a
    partial or divergent upload can never be promoted. The verified local
    manifest copy (``manifest_out``, default ``release-manifest.json`` next to
    the database) additionally records the verified revision and pinned URLs;
    the copy inside the repo necessarily predates its own commit and carries
    everything but that ``verified`` block.
    """
    db_path = Path(db_path)
    token = token or os.environ.get("HF_TOKEN")
    api = HfApi(token=token)
    create_repo(spec.repo, repo_type="dataset", exist_ok=True, token=token)

    manifest = build_release_manifest(db_path, spec, dataset_id=dataset_id,
                                      dictionary_path=dictionary_path, sources=sources,
                                      coverage=coverage, build=build)
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")

    ops = [CommitOperationAdd(path_in_repo=spec.file, path_or_fileobj=str(db_path))]
    if dictionary_path is not None:
        ops.append(CommitOperationAdd(path_in_repo=Path(dictionary_path).name,
                                      path_or_fileobj=str(dictionary_path)))
    ops.append(CommitOperationAdd(path_in_repo=MANIFEST_NAME, path_or_fileobj=manifest_bytes))
    size_gb = db_path.stat().st_size / 1024**3
    print(f"Publishing {db_path.name} ({size_gb:.2f} GB) + manifest to {spec.repo} ...")
    commit1 = api.create_commit(repo_id=spec.repo, repo_type="dataset", operations=ops,
                                commit_message=f"release {manifest['dataset_id']}: data + dictionary + manifest")
    data_revision = commit1.oid
    print(f"  data commit: {data_revision}")

    card_md = render_card(spec, db_path, changelog_path=changelog_path, revision=data_revision,
                          dictionary_file=manifest["dictionary_file"], manifest_file=MANIFEST_NAME)
    card_bytes = card_md.encode("utf-8")
    commit2 = api.create_commit(
        repo_id=spec.repo, repo_type="dataset", parent_commit=data_revision,
        operations=[CommitOperationAdd(path_in_repo="README.md", path_or_fileobj=card_bytes)],
        commit_message=f"card pinned to {data_revision}")
    revision = commit2.oid
    print(f"  card commit: {revision}")

    expected: dict[str, tuple[str, int, Path | bytes | None]] = {
        spec.file: (manifest["files"][0]["sha256"], manifest["files"][0]["bytes"], db_path),
    }
    if dictionary_path is not None:
        d = manifest["files"][1]
        expected[d["name"]] = (d["sha256"], d["bytes"], Path(dictionary_path))
    expected[MANIFEST_NAME] = (hashlib.sha256(manifest_bytes).hexdigest(), len(manifest_bytes), manifest_bytes)
    expected["README.md"] = (hashlib.sha256(card_bytes).hexdigest(), len(card_bytes), card_bytes)

    verification = verify_revision(api, spec.repo, revision, expected)

    base = f"https://huggingface.co/datasets/{spec.repo}/resolve/{revision}"
    urls = {path: f"{base}/{path}" for path in expected}
    manifest["verified"] = {
        "revision": revision,
        "data_revision": data_revision,
        "verified_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "methods": verification,
        "urls": urls,
    }
    manifest_path = Path(manifest_out) if manifest_out else db_path.parent / MANIFEST_NAME
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n",
                             encoding="utf-8")
    print(f"Verified release {revision} of {spec.repo} "
          f"({', '.join(f'{p} [{m}]' for p, m in sorted(verification.items()))})")
    print(f"  attach: {urls[spec.file]}")
    print(f"  manifest: {manifest_path}")
    return ReleaseResult(repo=spec.repo, revision=revision, data_revision=data_revision,
                         urls=urls, manifest=manifest, manifest_path=manifest_path,
                         verification=verification)


def update_card_only(db_path: Path | str, spec: CardSpec, *, token: str | None = None,
                     changelog_path: Path | str | None = None) -> str:
    """Re-publish only the card, pinned to the repo's current head revision.

    Used when the card text changes but the data release does not. Returns the
    commit OID of the card commit.
    """
    token = token or os.environ.get("HF_TOKEN")
    api = HfApi(token=token)
    head = api.dataset_info(spec.repo).sha
    card_md = render_card(spec, db_path, changelog_path=changelog_path, revision=head)
    commit = api.create_commit(
        repo_id=spec.repo, repo_type="dataset", parent_commit=head,
        operations=[CommitOperationAdd(path_in_repo="README.md",
                                       path_or_fileobj=card_md.encode("utf-8"))],
        commit_message=f"card pinned to {head}")
    print(f"Card updated: commit {commit.oid} (data pinned to {head})")
    return commit.oid


# ---------------------------------------------------------------------------
# legacy flow (deprecated): kept so existing callers keep working


def publish(db_path: Path | str, spec: CardSpec, *, card_md: str, token: str | None = None,
            card_only: bool = False) -> str:
    """Deprecated two-upload flow (card then data, separate commits, no identity
    verification). Use :func:`publish_release`. Returns the repo URL."""
    token = token or os.environ.get("HF_TOKEN")
    api = HfApi(token=token)
    create_repo(spec.repo, repo_type="dataset", exist_ok=True, token=token)
    api.upload_file(path_or_fileobj=card_md.encode("utf-8"), path_in_repo="README.md",
                    repo_id=spec.repo, repo_type="dataset")
    if card_only:
        print("--card-only: skipping .duckdb upload")
    else:
        size_gb = Path(db_path).stat().st_size / 1024**3
        print(f"Uploading {db_path} ({size_gb:.1f} GB) to {spec.repo}/{spec.file} ...")
        api.upload_file(path_or_fileobj=str(db_path), path_in_repo=spec.file,
                        repo_id=spec.repo, repo_type="dataset")
    url = f"https://huggingface.co/datasets/{spec.repo}"
    print(f"Uploaded to {url}")
    return url


def verify_remote(db_path: Path | str, spec: CardSpec, *, retries: int = 5, sleep_s: int = 60) -> bool:
    """Deprecated: size + aggregate ``_metadata`` counts only. Different content
    can share both, so this must not gate promotion; use :func:`verify_revision`
    (run automatically by :func:`publish_release`)."""
    local_size = Path(db_path).stat().st_size
    lc = duckdb.connect(str(db_path), read_only=True)
    l_meta, l_rows = lc.execute("SELECT COUNT(*), SUM(row_count) FROM _metadata").fetchone()
    lc.close()
    attach_url = f"https://huggingface.co/datasets/{spec.repo}/resolve/main/{spec.file}"
    for attempt in range(1, retries + 1):
        try:
            info = HfApi().get_paths_info(spec.repo, [spec.file], repo_type="dataset")
            remote_size = info[0].size if info else None
            con = duckdb.connect()
            con.execute("SET memory_limit='1GB'")
            con.execute("INSTALL httpfs; LOAD httpfs;")
            con.execute(f"ATTACH '{attach_url}' AS db (READ_ONLY)")
            r_meta, r_rows = con.execute("SELECT COUNT(*), SUM(row_count) FROM db._metadata").fetchone()
            con.close()
            ok = remote_size == local_size and r_meta == l_meta and r_rows == l_rows
            print(f"verify attempt {attempt}: size {remote_size} vs {local_size}; "
                  f"_metadata {r_meta} vs {l_meta}; rows {r_rows} vs {l_rows} -> {'OK' if ok else 'MISMATCH'}")
            if ok:
                return True
        except Exception as e:  # noqa: BLE001
            print(f"verify attempt {attempt}: {str(e)[:160]}")
        if attempt < retries:
            time.sleep(sleep_s)
    return False


# ---------------------------------------------------------------------------
# CLI


def _load_sources(path: Path | None) -> dict:
    if path is None:
        return {}
    text = Path(path).read_text(encoding="utf-8")
    data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: the source manifest must be a mapping")
    return data


def main(argv: list[str] | None = None) -> int:
    """``python -m datapond_build.publish --db x.duckdb [--card card.yaml] [--dictionary DICTIONARY.md]
    [--dataset-id id] [--source-manifest sources.json] [--data-date-range 2000..2026]
    [--manifest-out path] [--token ...] [--card-only] [--render-only]``

    Publishes a verified release (see :func:`publish_release`); exit 2 when
    verification fails. ``--verify`` is accepted for backward compatibility
    (verification always runs now).
    """
    import argparse

    ap = argparse.ArgumentParser(description="Publish a datapond database to Hugging Face")
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--card", default="card.yaml", type=Path)
    ap.add_argument("--changelog", default="CHANGELOG.md", type=Path)
    ap.add_argument("--dictionary", type=Path, help="DICTIONARY.md to publish in the data commit")
    ap.add_argument("--dataset-id", help="registry dataset id (default: the HF repo name)")
    ap.add_argument("--source-manifest", type=Path,
                    help="JSON/YAML mapping of source identities (urls, hashes, edition)")
    ap.add_argument("--build-receipt", type=Path,
                    help="JSON construction receipt (git_commit/command/environment/built_at of the "
                         "build that produced the database; see detect_build_provenance). Without "
                         "one, the manifest's build fields stay null: publishing an existing "
                         "database never manufactures construction provenance.")
    ap.add_argument("--data-date-range", help="coverage, e.g. 1990-01..2026-09")
    ap.add_argument("--manifest-out", type=Path,
                    help="where to write the verified local manifest copy")
    ap.add_argument("--token")
    ap.add_argument("--card-only", action="store_true",
                    help="update only the card, pinned to the repo's current revision")
    ap.add_argument("--verify", action="store_true",
                    help="(kept for compatibility; exact verification always runs)")
    ap.add_argument("--render-only", action="store_true", help="print the card and exit")
    a = ap.parse_args(argv)
    if not a.db.exists():
        print(f"Error: {a.db} not found")
        return 1
    spec = load_card_spec(a.card)
    if a.render_only:
        print(render_card(spec, a.db, changelog_path=a.changelog))
        return 0
    if a.card_only:
        update_card_only(a.db, spec, token=a.token, changelog_path=a.changelog)
        return 0
    try:
        sources = _load_sources(a.source_manifest)
        build = None
        if a.build_receipt:
            build = json.loads(Path(a.build_receipt).read_text(encoding="utf-8"))
            if not isinstance(build, dict):
                raise ValueError(f"{a.build_receipt}: the build receipt must be a JSON object")
        coverage = {"data_date_range": a.data_date_range} if a.data_date_range else None
        publish_release(a.db, spec, token=a.token, dictionary_path=a.dictionary,
                        dataset_id=a.dataset_id, sources=sources, coverage=coverage,
                        build=build, changelog_path=a.changelog, manifest_out=a.manifest_out)
    except PublicationVerificationError as e:
        print(f"VERIFICATION FAILED: {e}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
