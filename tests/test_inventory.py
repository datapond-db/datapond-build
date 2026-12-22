"""0.1.7 safeguards: physical-inventory counting, identity and reader gates.

These encode the December 22, 2026 audit findings: census-cbp counted a view
as a table, nces-ccd dropped its ordinary ``sources`` base table, hmda shipped
dataset_id "hmda-database", and the first fees-history release was unreadable
by the released R client despite passing a package-version constraint.
"""

import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from datapond_build import publish as pub
from datapond_build.metadata import physical_inventory
from datapond_build.publish import (
    CardSpec,
    ManifestIntegrityError,
    ReaderCompatibilityError,
    build_release_manifest,
    check_readers,
    render_card,
    resolve_dataset_id,
)

SPEC = dict(repo="Nason/x-database", file="x.duckdb", pretty_name="X DB", intro="Intro.",
            tags=["a"], alias="x")


def make_db(path: Path, *, metadata_rows, tables=("t",), views=(), sources_rows: int = 0) -> Path:
    """A real DuckDB file with named base tables, views and a _metadata table.

    ``metadata_rows`` is the list of (table_name, row_count) rows written to
    _metadata — deliberately independent of the physical truth, so tests can
    make them disagree.
    """
    con = duckdb.connect(str(path))
    for t in tables:
        con.execute(f'CREATE TABLE "{t}" (a INTEGER)')
        con.execute(f'INSERT INTO "{t}" VALUES (1), (2)')
    if sources_rows:
        con.execute("CREATE TABLE sources (url VARCHAR)")
        con.execute("INSERT INTO sources SELECT 'https://example.gov/' || range FROM range(?)",
                    [sources_rows])
    for v in views:
        con.execute(f'CREATE VIEW "{v}" AS SELECT * FROM "{tables[0]}" WHERE a = 1')
    con.execute("CREATE TABLE _metadata (table_name VARCHAR, description VARCHAR, "
                "row_count BIGINT, column_count INTEGER)")
    for name, rc in metadata_rows:
        con.execute("INSERT INTO _metadata VALUES (?, 'd', ?, 1)", [name, rc])
    con.execute("CHECKPOINT")
    con.close()
    return path


# ---------------------------------------------------------------------------
# physical_inventory: base tables vs views vs technical relations


def test_physical_inventory_separates_base_tables_views_and_technical(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), views=("v",), sources_rows=5,
                 metadata_rows=[("t", 2), ("sources", 5)])
    con = duckdb.connect(str(db), read_only=True)
    inv = physical_inventory(con)
    con.close()
    assert inv["base_tables"] == {"t": 2, "sources": 5}
    assert inv["views"] == ["v"]
    assert inv["technical"] == ["_metadata"]


def test_ordinary_sources_table_is_counted_as_base(tmp_path):
    """nces-ccd regression: the 10-row ``sources`` table belongs in the counts."""
    db = make_db(tmp_path / "x.duckdb", tables=("t",), sources_rows=10,
                 metadata_rows=[("t", 2), ("sources", 10)])
    m = build_release_manifest(db, CardSpec(**SPEC))
    assert m["schema"]["tables"] == 2
    assert m["schema"]["total_rows"] == 12
    assert m["schema"]["table_rows"] == {"sources": 10, "t": 2}
    assert m["schema"]["views"] == []


# ---------------------------------------------------------------------------
# fail closed: views, missing tables, count drift, identity


def test_view_counted_in_metadata_fails_closed(tmp_path):
    """census-cbp regression: a _metadata row for a VIEW must block publication."""
    db = make_db(tmp_path / "x.duckdb", tables=("t",), views=("county_all_industries",),
                 metadata_rows=[("t", 2), ("county_all_industries", 1)])
    with pytest.raises(ManifestIntegrityError, match="VIEW"):
        build_release_manifest(db, CardSpec(**SPEC))


def test_views_are_listed_separately_never_summed(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), views=("v1", "v2"),
                 metadata_rows=[("t", 2)])
    m = build_release_manifest(db, CardSpec(**SPEC))
    assert m["schema"]["views"] == ["v1", "v2"]
    assert m["schema"]["tables"] == 1
    assert m["schema"]["total_rows"] == 2


def test_metadata_count_disagreeing_with_physical_fails_closed(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), metadata_rows=[("t", 99)])
    with pytest.raises(ManifestIntegrityError, match="99"):
        build_release_manifest(db, CardSpec(**SPEC))


def test_base_table_missing_from_metadata_fails_closed(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), sources_rows=10,
                 metadata_rows=[("t", 2)])  # sources never registered
    with pytest.raises(ManifestIntegrityError, match="sources"):
        build_release_manifest(db, CardSpec(**SPEC))


def test_metadata_row_for_nonexistent_relation_fails_closed(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), metadata_rows=[("t", 2), ("ghost", 1)])
    with pytest.raises(ManifestIntegrityError, match="ghost"):
        build_release_manifest(db, CardSpec(**SPEC))


def test_supplied_dataset_id_mismatching_card_fails_closed(tmp_path):
    """hmda regression: 'hmda-database' must never pass as a dataset_id again."""
    db = make_db(tmp_path / "x.duckdb", tables=("t",), metadata_rows=[("t", 2)])
    with pytest.raises(ManifestIntegrityError, match="dataset_id"):
        build_release_manifest(db, CardSpec(**SPEC), dataset_id="x-database")


def test_dataset_id_defaults_to_repo_minus_database_suffix():
    assert resolve_dataset_id(CardSpec(**SPEC)) == "x"
    assert resolve_dataset_id(CardSpec(**SPEC), supplied="x") == "x"
    assert resolve_dataset_id(CardSpec(**{**SPEC, "repo": "Nason/hmda-database"})) == "hmda"


def test_card_declared_dataset_id_is_authoritative():
    spec = CardSpec(**SPEC, dataset_id="special")
    assert resolve_dataset_id(spec) == "special"
    assert resolve_dataset_id(spec, supplied="special") == "special"
    with pytest.raises(ManifestIntegrityError):
        resolve_dataset_id(spec, supplied="x")


# ---------------------------------------------------------------------------
# the card follows the same counting rule


def test_card_totals_exclude_views_and_name_them(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), views=("v",), sources_rows=3,
                 metadata_rows=[("t", 2), ("sources", 3)])
    card = render_card(CardSpec(**SPEC), db, revision="abc123")
    assert "**5 rows across 2 tables.**" in card
    assert "| `t` |" in card and "| `sources` |" in card
    assert "| `v` |" not in card
    assert "Views (not counted in the totals above): `v`." in card


def test_card_row_counts_are_physical_not_metadata(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), metadata_rows=[("t", 99)])
    card = render_card(CardSpec(**SPEC), db, revision="abc123")
    assert "**2 rows across 1 tables.**" in card  # physical truth, not 99


# ---------------------------------------------------------------------------
# pre-promotion reader check: the actual file, a real query


def test_check_readers_runs_real_queries_against_the_actual_file(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), sources_rows=3,
                 metadata_rows=[("t", 2), ("sources", 3)])
    result = check_readers(db)
    assert result["python"]["base_tables"] == 2
    assert result["python"]["first_table_rows"] in (2, 3)
    assert result["python"]["duckdb"]  # the reader's version is recorded
    assert "r" in result  # ran, or explicitly skipped with a reason
    if "skipped" not in result["r"]:
        assert result["r"]["base_tables"] == 2
        assert result["r"]["first_table_rows"] == result["python"]["first_table_rows"]


def test_check_readers_fails_closed_on_unreadable_bytes(tmp_path):
    bad = tmp_path / "bad.duckdb"
    bad.write_bytes(b"not a duckdb file at all" * 100)
    with pytest.raises(ReaderCompatibilityError):
        check_readers(bad, rscript=None)


def test_reader_failure_blocks_publication_before_any_upload(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), metadata_rows=[("t", 2)])

    class NeverApi:
        def __init__(self, token=None):
            self.commits = []

        def create_commit(self, *a, **k):  # pragma: no cover - must not run
            raise AssertionError("nothing may be uploaded after a reader failure")

    api = NeverApi()
    with patch.object(pub, "HfApi", lambda token=None: api), \
            patch.object(pub, "create_repo", lambda *a, **k: None), \
            patch.object(pub, "check_readers",
                         side_effect=ReaderCompatibilityError("R cannot open the storage")):
        with pytest.raises(ReaderCompatibilityError):
            pub.publish_release(db, CardSpec(**SPEC))
    assert api.commits == []
    assert not (tmp_path / "release-manifest.json").exists()


def test_manifest_records_reader_checks(tmp_path):
    db = make_db(tmp_path / "x.duckdb", tables=("t",), metadata_rows=[("t", 2)])
    m = build_release_manifest(db, CardSpec(**SPEC))
    assert "reader_checks" not in m  # added by publish_release, after the gate runs
    checks = check_readers(db)
    m["reader_checks"] = checks
    text = json.dumps(m)
    assert "reader_checks" in text and checks["python"]["duckdb"] in text
