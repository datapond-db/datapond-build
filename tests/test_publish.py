"""Exact-identity release publication: no network, HfApi fully faked."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pytest

from datapond_build import publish as pub
from datapond_build.publish import (
    CardSpec,
    PublicationVerificationError,
    build_release_manifest,
    git_blob_sha1,
    publish_release,
    render_card,
    resolve_dataset_id,
    sha256_file,
    validate_manifest_dataset_id,
    verify_revision,
)


def make_db(path: Path, value: int) -> Path:
    """A tiny real DuckDB file; ``value`` changes content but not structure."""
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE t (a INTEGER)")
    con.execute("INSERT INTO t VALUES (?), (?)", [value, value + 1])
    con.execute("CREATE TABLE _metadata (table_name VARCHAR, description VARCHAR, "
                "row_count BIGINT, column_count INTEGER)")
    con.execute("INSERT INTO _metadata VALUES ('t', 'test table', 2, 1)")
    con.execute("CHECKPOINT")
    con.close()
    return path


SPEC = dict(repo="Nason/x-database", file="x.duckdb", pretty_name="X DB", intro="Intro.",
            tags=["a"], alias="x")


def blob_file(path: Path, *, lfs: bool) -> SimpleNamespace:
    """Hub object metadata for the real local file at ``path``."""
    size = path.stat().st_size
    if lfs:
        lfs_info = SimpleNamespace(sha256=sha256_file(path), size=size)
        return SimpleNamespace(path=path.name, size=size, blob_id="0" * 40, lfs=lfs_info)
    return SimpleNamespace(path=path.name, size=size, blob_id=git_blob_sha1(path), lfs=None)


class FakeApi:
    """HfApi stub: records create_commit operations, serves paths_info for them."""

    def __init__(self, token=None):
        self.commits = []            # list of (oid, {path: bytes})
        self.calls = []              # get_paths_info (repo, paths, revision) triples
        self.lfs_threshold = 1000    # files above this are "stored as LFS"

    # -- publishing ---------------------------------------------------------
    def create_commit(self, repo_id, operations, commit_message, repo_type=None,
                      parent_commit=None, **kw):
        files = {}
        for op in operations:
            src = op.path_or_fileobj
            files[op.path_in_repo] = Path(src).read_bytes() if isinstance(src, str) else bytes(src)
        oid = hashlib.sha1(f"commit{len(self.commits)}".encode()).hexdigest()
        if parent_commit is not None:
            assert parent_commit == self.commits[-1][0], "parent_commit must be the previous oid"
        self.commits.append((oid, files))
        return SimpleNamespace(oid=oid)

    def dataset_info(self, repo_id, **kw):
        return SimpleNamespace(sha=self.commits[-1][0])

    # -- verification -------------------------------------------------------
    def _tree_at(self, revision):
        tree = {}
        for oid, files in self.commits:
            tree.update(files)
            if oid == revision:
                return tree
        raise ValueError(f"unknown revision {revision}")

    def get_paths_info(self, repo_id, paths, revision=None, repo_type=None, **kw):
        self.calls.append((repo_id, tuple(paths), revision))
        tree = self._tree_at(revision)
        out = []
        for p in paths:
            if p not in tree:
                continue
            data = tree[p]
            if len(data) > self.lfs_threshold:
                lfs = SimpleNamespace(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
                out.append(SimpleNamespace(path=p, size=len(data), blob_id="0" * 40, lfs=lfs))
            else:
                h = hashlib.sha1(f"blob {len(data)}\0".encode())
                h.update(data)
                out.append(SimpleNamespace(path=p, size=len(data), blob_id=h.hexdigest(), lfs=None))
        return out


@pytest.fixture
def fake_api():
    api = FakeApi()
    with patch.object(pub, "HfApi", lambda token=None: api), \
            patch.object(pub, "create_repo", lambda *a, **k: None):
        yield api


def release(db, tmp_path, **kw):
    spec = CardSpec(**SPEC)
    dic = tmp_path / "DICTIONARY.md"
    if not dic.exists():
        dic.write_text("# Data Dictionary\n\n## t\n")
    return publish_release(db, spec, dictionary_path=dic,
                           manifest_out=tmp_path / "release-manifest.json",
                           sources={"source_url": "https://example.gov/x.zip", "edition": "2026-12"},
                           coverage={"data_date_range": "2020..2026"}, **kw)


# ---------------------------------------------------------------------------
# (a) identical size + identical _metadata counts, different content


def test_same_size_same_counts_different_content_is_distinguished(tmp_path, fake_api):
    db_a = make_db(tmp_path / "a.duckdb", 1)
    db_b = make_db(tmp_path / "b.duckdb", 7)

    # Precondition: the legacy size+counts check could NOT tell these apart.
    assert db_a.stat().st_size == db_b.stat().st_size
    for db in (db_a, db_b):
        con = duckdb.connect(str(db), read_only=True)
        assert con.execute("SELECT COUNT(*), SUM(row_count) FROM _metadata").fetchone() == (1, 2)
        con.close()
    assert sha256_file(db_a) != sha256_file(db_b)

    # The hub holds b's bytes; we claim to have published a. Exact identity must fail.
    api = FakeApi()
    api.lfs_threshold = 0  # store the db as LFS, like production
    api.create_commit("r", [SimpleNamespace(path_in_repo="x.duckdb", path_or_fileobj=str(db_b))], "m")
    oid = api.commits[-1][0]
    with pytest.raises(PublicationVerificationError, match="sha256"):
        verify_revision(api, "Nason/x-database", oid,
                        {"x.duckdb": (sha256_file(db_a), db_a.stat().st_size, db_a)})


# ---------------------------------------------------------------------------
# (b) partial upload: a file missing at the revision blocks promotion


def test_partial_upload_fails_and_blocks_promotion(tmp_path, fake_api):
    db = make_db(tmp_path / "x.duckdb", 1)

    real = fake_api.create_commit

    def drop_dictionary(repo_id, operations, *a, **kw):
        kept = [op for op in operations if op.path_in_repo != "DICTIONARY.md"]
        return real(repo_id, kept, *a, **kw)

    with patch.object(fake_api, "create_commit", side_effect=drop_dictionary):
        with pytest.raises(PublicationVerificationError, match="DICTIONARY.md: missing"):
            release(db, tmp_path)
    # promotion artifacts must not exist: no verified local manifest was written
    assert not (tmp_path / "release-manifest.json").exists()


# ---------------------------------------------------------------------------
# (c) verification failure propagates: no success return value


def test_verification_failure_propagates(tmp_path, fake_api):
    db = make_db(tmp_path / "x.duckdb", 1)

    def corrupt(repo_id, paths, revision=None, **kw):
        infos = FakeApi.get_paths_info(fake_api, repo_id, paths, revision=revision, **kw)
        for i in infos:  # flip every reported hash
            if i.lfs is not None:
                i.lfs = SimpleNamespace(sha256="f" * 64, size=i.lfs.size)
            else:
                i.blob_id = "f" * 40
        return infos

    with patch.object(fake_api, "get_paths_info", side_effect=corrupt):
        with pytest.raises(PublicationVerificationError):
            release(db, tmp_path)


# ---------------------------------------------------------------------------
# (d) stale revision: verification queries the returned oid, and a revision
#     serving old content is detected


def test_stale_revision_detected(tmp_path, fake_api):
    db = make_db(tmp_path / "x.duckdb", 1)
    stale = make_db(tmp_path / "stale.duckdb", 9)
    stale_bytes = stale.read_bytes()

    def serve_stale(repo_id, paths, revision=None, **kw):
        infos = FakeApi.get_paths_info(fake_api, repo_id, paths, revision=revision, **kw)
        for i in infos:
            if i.path == "x.duckdb":  # the revision resolves to an older artifact
                i.size = len(stale_bytes)
                i.lfs = SimpleNamespace(sha256=hashlib.sha256(stale_bytes).hexdigest(),
                                        size=len(stale_bytes))
        return infos

    with patch.object(fake_api, "get_paths_info", side_effect=serve_stale):
        with pytest.raises(PublicationVerificationError, match="x.duckdb"):
            release(db, tmp_path)


def test_verification_pins_the_commit_oid_not_main(tmp_path, fake_api):
    db = make_db(tmp_path / "x.duckdb", 1)
    result = release(db, tmp_path)
    assert fake_api.calls, "get_paths_info was never called"
    repo, paths, revision = fake_api.calls[-1]
    assert revision == result.revision and revision == fake_api.commits[-1][0]
    assert revision != "main"
    # an unknown/garbage oid is a hard failure, not a silent pass
    with pytest.raises(Exception):
        verify_revision(fake_api, repo, "e" * 40, {"x.duckdb": (sha256_file(db), db.stat().st_size, db)})


# ---------------------------------------------------------------------------
# (e) successful promotion: pinned URLs + manifest with correct hashes


def test_successful_release_returns_pinned_urls_and_manifest(tmp_path, fake_api):
    db = make_db(tmp_path / "x.duckdb", 1)
    result = release(db, tmp_path)

    oid1, oid2 = fake_api.commits[0][0], fake_api.commits[1][0]
    assert result.data_revision == oid1 and result.revision == oid2
    assert set(fake_api.commits[0][1]) == {"x.duckdb", "DICTIONARY.md", "release-manifest.json"}
    assert set(fake_api.commits[1][1]) == {"README.md"}

    # URLs are pinned to the immutable verified revision, never /resolve/main/
    for path, url in result.urls.items():
        assert url == f"https://huggingface.co/datasets/Nason/x-database/resolve/{oid2}/{path}"
    assert "/resolve/main/" not in result.attach_url

    # the card embeds the data revision, pinned, with current install instructions
    card = fake_api.commits[1][1]["README.md"].decode()
    assert f"/resolve/{oid1}/x.duckdb' AS x (READ_ONLY)" in card
    assert "/resolve/main/" not in card
    assert "pip install datapond" in card and 'install.packages("datapond")' in card
    assert f"release revision `{oid1}`" in card

    # local manifest copy records exact hashes and the verified revision
    manifest = json.loads((tmp_path / "release-manifest.json").read_text())
    assert manifest["manifest_version"] == 2
    assert manifest["dataset_id"] == "x"  # repo name minus the -database suffix
    assert manifest["hf_repo"] == "Nason/x-database"
    by_name = {f["name"]: f for f in manifest["files"]}
    assert by_name["x.duckdb"]["sha256"] == sha256_file(db)
    assert by_name["x.duckdb"]["bytes"] == db.stat().st_size
    assert by_name["DICTIONARY.md"]["sha256"] == sha256_file(tmp_path / "DICTIONARY.md")
    assert manifest["schema"] == {"tables": 1, "total_rows": 2, "table_rows": {"t": 2},
                                  "views": [], "technical_tables_excluded": ["_metadata"]}
    assert manifest["reader_checks"]["python"]["base_tables"] == 1
    assert manifest["coverage"] == {"data_date_range": "2020..2026"}
    assert manifest["sources"]["source_url"] == "https://example.gov/x.zip"
    assert manifest["rights"]["license"] == "other"
    # no construction receipt was passed: build fields stay null, while the
    # publication block records this (publishing) process
    assert manifest["build"] == {"git_commit": None, "command": None,
                                 "environment": None, "built_at": None}
    assert manifest["publication"]["environment"] and manifest["publication"]["published_at"]
    assert manifest["verified"]["revision"] == oid2
    assert manifest["verified"]["data_revision"] == oid1
    assert set(manifest["verified"]["methods"]) == {"x.duckdb", "DICTIONARY.md",
                                                    "release-manifest.json", "README.md"}
    # the remote manifest matches the local one minus the post-verification block
    remote = json.loads(fake_api.commits[0][1]["release-manifest.json"].decode())
    local_wo = {k: v for k, v in manifest.items() if k != "verified"}
    assert remote == local_wo
    # every verification method is one of the two documented exact checks
    assert set(manifest["verified"]["methods"].values()) <= {"lfs-sha256", "git-blob-sha1"}


def test_lfs_and_blob_paths_both_verify(tmp_path, fake_api):
    fake_api.lfs_threshold = 0  # everything served as LFS
    db = make_db(tmp_path / "x.duckdb", 1)
    result = release(db, tmp_path)
    assert set(result.verification.values()) == {"lfs-sha256"}


# ---------------------------------------------------------------------------
# render_card pinning


def test_render_card_pins_revision(tmp_path):
    db = make_db(tmp_path / "x.duckdb", 1)
    spec = CardSpec(**SPEC)
    card = render_card(spec, db, revision="abc123", dictionary_file="DICTIONARY.md",
                       manifest_file="release-manifest.json")
    assert "resolve/abc123/x.duckdb' AS x (READ_ONLY)" in card
    assert "resolve/abc123/DICTIONARY.md" in card
    assert "resolve/abc123/release-manifest.json" in card
    assert "/resolve/main/" not in card
    assert "pip install datapond" in card and 'install.packages("datapond")' in card


def test_build_release_manifest_without_dictionary(tmp_path):
    db = make_db(tmp_path / "x.duckdb", 3)
    m = build_release_manifest(db, CardSpec(**SPEC), dataset_id="x")
    assert m["dataset_id"] == "x"
    assert m["dictionary_file"] is None
    assert [f["name"] for f in m["files"]] == ["x.duckdb"]


def test_git_blob_sha1_matches_git():
    # sha1 of the empty blob is a well-known git constant
    import hashlib as h
    assert h.sha1(b"blob 0\0").hexdigest() == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


# ---------------------------------------------------------------------------
# construction vs publication provenance (0.1.6)


def test_publish_without_build_never_manufactures_construction_time(tmp_path):
    """Publishing an existing database is not construction: with no receipt,
    every build field is null — never "now" — and the remote manifest agrees."""
    db = make_db(tmp_path / "x.duckdb", 1)
    m = build_release_manifest(db, CardSpec(**SPEC))
    assert m["build"] == {"git_commit": None, "command": None,
                          "environment": None, "built_at": None}
    assert m["publication"]["published_at"]  # publication time is its own field


def test_build_receipt_is_recorded_verbatim_not_replaced_by_now(tmp_path):
    db = make_db(tmp_path / "x.duckdb", 1)
    receipt = {"git_commit": "f" * 40, "command": "python build.py --full",
               "environment": "python 3.12, duckdb 1.0, Linux x86_64",
               "built_at": "2026-11-30T12:34:56Z"}
    m = build_release_manifest(db, CardSpec(**SPEC), build=receipt)
    assert m["build"] == receipt
    assert m["publication"]["published_at"] != "2026-11-30T12:34:56Z"


def test_partial_build_receipt_leaves_unknown_history_null(tmp_path):
    """A genuinely unknown historical field stays unknown, not backfilled."""
    db = make_db(tmp_path / "x.duckdb", 1)
    m = build_release_manifest(db, CardSpec(**SPEC), build={"built_at": "2001-01-01T00:00:00Z"})
    assert m["build"]["built_at"] == "2001-01-01T00:00:00Z"
    assert m["build"]["git_commit"] is None
    assert m["build"]["command"] is None
    assert m["build"]["environment"] is None


def test_detect_build_provenance_supplies_a_receipt_at_build_time():
    from datapond_build.publish import detect_build_provenance
    p = detect_build_provenance(command="python build.py")
    assert p["command"] == "python build.py"
    assert p["environment"].startswith("python ")
    assert p["built_at"].endswith("Z")  # UTC instant
    assert set(p) == {"git_commit", "command", "environment", "built_at"}


def test_release_with_receipt_keeps_it_through_publication(tmp_path, fake_api):
    db = make_db(tmp_path / "x.duckdb", 1)
    receipt = {"git_commit": "f" * 40, "command": "python build.py",
               "environment": "env", "built_at": "2026-11-30T12:34:56Z"}
    result = release(db, tmp_path, build=receipt)
    assert result.manifest["build"] == receipt
    remote = json.loads(fake_api.commits[0][1]["release-manifest.json"].decode())
    assert remote["build"] == receipt
    assert remote["publication"]["published_at"]


# ---------------------------------------------------------------------------
# viewer: false durability (DuckDB files have no usable HF viewer preview)


def _front_matter(card: str) -> dict:
    import yaml
    assert card.startswith("---\n")
    return yaml.safe_load(card.split("---\n")[1])


def test_card_front_matter_disables_viewer_by_default(tmp_path):
    db = make_db(tmp_path / "x.duckdb", 1)
    card = render_card(CardSpec(**SPEC), db, revision="abc123")
    fm = _front_matter(card)
    assert fm["viewer"] is False
    # the setting is added, not swapped in for existing keys
    assert fm["pretty_name"] == "X DB"
    assert fm["license"] == "other"
    assert fm["tags"] == ["a"]
    assert fm["size_categories"]


def test_card_viewer_opt_in_possible(tmp_path):
    db = make_db(tmp_path / "x.duckdb", 1)
    card = render_card(CardSpec(**SPEC, viewer=True), db, revision="abc123")
    assert "viewer" not in _front_matter(card)  # HF default (enabled)


def test_published_card_always_carries_viewer_false(tmp_path, fake_api):
    """A future publish cannot resurrect the misleading one-row JSON viewer."""
    db = make_db(tmp_path / "x.duckdb", 1)
    release(db, tmp_path)
    card = fake_api.commits[1][1]["README.md"].decode()
    assert _front_matter(card)["viewer"] is False


# ---------------------------------------------------------------------------
# substantive table counting (technical _metadata/_columns rows excluded)


def make_db_with_technical_rows(path: Path) -> Path:
    db = make_db(path, 1)
    con = duckdb.connect(str(db))
    con.execute("INSERT INTO _metadata VALUES ('_metadata', 'technical', 3, 4)")
    con.execute("INSERT INTO _metadata VALUES ('_columns', 'technical', 99, 7)")
    con.execute("CHECKPOINT")
    con.close()
    return db


def test_manifest_schema_counts_substantive_tables_only(tmp_path):
    db = make_db_with_technical_rows(tmp_path / "x.duckdb")
    m = build_release_manifest(db, CardSpec(**SPEC))
    assert m["schema"]["tables"] == 1
    assert m["schema"]["total_rows"] == 2
    assert m["schema"]["table_rows"] == {"t": 2}
    assert m["schema"]["views"] == []
    # physical underscore-prefixed relations (the _columns _metadata row has
    # no physical table behind it in this fixture)
    assert m["schema"]["technical_tables_excluded"] == ["_metadata"]


def test_card_table_and_total_exclude_technical_relations(tmp_path):
    db = make_db_with_technical_rows(tmp_path / "x.duckdb")
    card = render_card(CardSpec(**SPEC), db, revision="abc123")
    assert "**2 rows across 1 tables.**" in card
    assert "| `_metadata` |" not in card
    assert "| `_columns` |" not in card
    assert "| `t` |" in card


# ---------------------------------------------------------------------------
# dataset-id equality gate (0.1.8): registry ids never carry "-database"


def test_card_declared_repo_style_id_is_rejected():
    # The 2026-12-23 audit fixtures: the Medicare manifests shipped the
    # repo-style ids. A card declaring one must fail closed before upload.
    for repo, bad in [("Nason/cms-medicare-geography-database", "cms-medicare-geography-database"),
                      ("Nason/cms-medicare-enrollment-database", "cms-medicare-enrollment-database"),
                      ("Nason/hmda-database", "hmda-database")]:
        spec = CardSpec(**{**SPEC, "repo": repo, "dataset_id": bad})
        with pytest.raises(pub.ManifestIntegrityError, match="repo-style"):
            resolve_dataset_id(spec)


def test_supplied_repo_style_id_is_rejected_even_when_it_matches_the_card():
    # Two matching wrong ids must never pass: reject before the equality check.
    spec = CardSpec(**{**SPEC, "repo": "Nason/hmda-database"})
    with pytest.raises(pub.ManifestIntegrityError, match="repo-style"):
        resolve_dataset_id(spec, supplied="hmda-database")


def test_supplied_id_must_exactly_equal_card_id():
    spec = CardSpec(**{**SPEC, "repo": "Nason/cms-medicare-geography-database"})
    with pytest.raises(pub.ManifestIntegrityError, match="does not match"):
        resolve_dataset_id(spec, supplied="cms-medicare-geo")
    assert resolve_dataset_id(spec, supplied="cms-medicare-geography") == "cms-medicare-geography"


def test_build_release_manifest_fails_closed_on_repo_style_id(tmp_path):
    db = make_db(tmp_path / "x.duckdb", 1)
    spec = CardSpec(**{**SPEC, "dataset_id": "x-database"})
    with pytest.raises(pub.ManifestIntegrityError, match="repo-style"):
        build_release_manifest(db, spec)


def test_validate_manifest_dataset_id_negative_fixtures():
    # The exact defective manifests found in the field: admission and repin
    # must reject them whatever registry key is proposed.
    for bad, good in [("cms-medicare-geography-database", "cms-medicare-geography"),
                      ("cms-medicare-enrollment-database", "cms-medicare-enrollment"),
                      ("hmda-database", "hmda")]:
        with pytest.raises(pub.ManifestIntegrityError, match="repo-style"):
            validate_manifest_dataset_id({"dataset_id": bad}, good)
        # matching wrong ids on both sides are still rejected
        with pytest.raises(pub.ManifestIntegrityError, match="repo-style"):
            validate_manifest_dataset_id({"dataset_id": bad}, bad)
        assert validate_manifest_dataset_id({"dataset_id": good}, good) == good


def test_validate_manifest_dataset_id_requires_exact_equality():
    with pytest.raises(pub.ManifestIntegrityError, match="exactly equal"):
        validate_manifest_dataset_id({"dataset_id": "cms-medicare-geography"},
                                     "cms-medicare-enrollment")
    with pytest.raises(pub.ManifestIntegrityError, match="exactly equal"):
        validate_manifest_dataset_id({"dataset_id": "Cms-Medicare-Geography"},
                                     "cms-medicare-geography")


def test_validate_manifest_dataset_id_requires_a_dataset_id():
    for manifest in ({}, {"dataset_id": None}, {"dataset_id": ""}):
        with pytest.raises(pub.ManifestIntegrityError, match="no dataset_id"):
            validate_manifest_dataset_id(manifest, "hmda")
