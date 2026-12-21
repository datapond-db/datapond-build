# datapond-build

Shared build tooling for the [datapond](https://github.com/datapond-db) databases.
Each database repo used to carry its own copy of the same five things; this
package holds one version of each.

| Module | Replaces (per repo) |
|--------|---------------------|
| `session.connect()` | `duckdb.connect` + the memory/threads/temp-dir `SET` lines |
| `metadata.ensure_metadata()` / `build_columns_table()` / `export_dictionary()` | `build_metadata`, `build_columns_table`, `export_dictionary` |
| `publish` (+ `card.yaml`) | `publish_to_hf.py` |
| `fetch.download_file()` / `extract_zip()` | the streaming download and unzip helpers |
| `checks.Checker` | the ad-hoc PASS/FAIL printing in `run_validation` |

## Install into a build repo

```bash
uv add "datapond-build @ git+https://github.com/datapond-db/datapond-build@v0.1.6"
```

## Use

```python
from datapond_build import connect, ensure_metadata, build_columns_table, export_dictionary, Checker

con = connect("mydb.duckdb", fresh=True, memory_limit="6GB", threads=4)
# ... load tables ...
ensure_metadata(con, descriptions=TABLE_DESCRIPTIONS, source_url=SOURCE_URL, license="Public domain")
build_columns_table(con, join_hints=JOIN_HINTS)
export_dictionary(con, "DICTIONARY.md", intro=["Source: [Agency](https://...)"], style="registry")

ck = Checker("Audit regression checks")
ck.query(con, "rows present", "SELECT COUNT(*) FROM main_table", lambda n: n > 0)
ck.report(); ck.exit_if_failed()
```

Publish with a `card.yaml` next to the build script:

```bash
python -m datapond_build.publish --db mydb.duckdb --dictionary DICTIONARY.md \
    --source-manifest sources.json --data-date-range "2000..2026" --token "$HF_TOKEN"
```

## Exact-identity publication (0.1.5)

Publishing is release-based, not size-based. `publish_release` uploads the
database, the dictionary and a `release-manifest.json` (local SHA-256 + bytes of
every file, source identities, build provenance, schema counts, coverage,
rights) in **one HF commit**, then a second commit adds the README whose URLs
are pinned to the first commit's immutable revision (`/resolve/<oid>/...`,
never `/resolve/main/`). Two commits only because the card must embed the data
revision, which exists after commit 1; `parent_commit` chains them so nothing
interleaves.

Every published file is then verified at the final revision from the Hub's own
object metadata: LFS files by their LFS `sha256` + size against the locally
computed SHA-256, non-LFS files by their git blob OID recomputed from the exact
local bytes. A missing file or any mismatch raises
`PublicationVerificationError`, so a partial or divergent upload can never be
promoted. The verified local manifest copy additionally records the release
revision, verification methods and pinned URLs for the registry
(`attach_url`/`download_url`/`dictionary_url`). The old size + `_metadata`-count
check (`verify_remote`) remains only for legacy callers and must not gate
promotion: different content can share a byte size and aggregate counts.

Since 0.1.6 the manifest separates **construction from publication**: the
`build` block holds only the construction receipt you pass (`build=` /
`--build-receipt`; produce one at build time with `detect_build_provenance()`),
with omitted fields `null` — publishing an existing database never invents a
`built_at` — while a `publication` block records the publishing command,
commit, environment and `published_at` (all instants are UTC). `schema` counts
substantive tables only (technical `_metadata`/`_columns` rows are excluded and
listed), and generated cards set `viewer: false` by default so HF's dataset
viewer cannot show a misleading one-row preview of a DuckDB file (`viewer:
true` in `card.yaml` opts back in). See `CHANGELOG.md`.

## The dictionary convention

`_metadata`: one row per data table (`table_name`, `description`, `row_count`,
`column_count`, plus `source_url`, `license`, `built_at`). `_columns`: one row per
column (`table_name`, `column_name`, `data_type`, `source_file`, `example_value`,
`join_hint`, `null_pct`). `export_dictionary` renders either the `registry`
layout (`| Column | Type | Nulls | Example | Join |`) or the `backtick` layout
(`| Column | Type | Null % | Example |`).

Environment overrides honoured everywhere: `DATAPOND_MEMORY_LIMIT`, `DATAPOND_THREADS`.

## Migrating a repo

1. Replace the connect + `SET` block with `connect(..., fresh=True)`.
2. Delete the repo's `build_columns_table` / `export_dictionary`; call the shared ones with the
   repo's `join_hints` and `intro` lines. Keep the repo's `build_metadata` if it has extra columns
   (or call `ensure_metadata` after it to fill the standard ones).
3. Replace `publish_to_hf.py` with a `card.yaml`.
4. Rebuild from identical cached inputs and diff `DICTIONARY.md` with the Example column blanked
   (`tools/diff_dictionary.py`); only the `_columns` column order and example values may differ.

## Source freshness reports

`python -m datapond_build.freshness --spec sources.json [--out report.json] [--md]`
checks every source in a dataset's `sources.json` manifest with bounded
requests only (HEAD for files, one GitHub compare call for repos, a ranged GET
for pages) and classifies each as unchanged / changed-payload / new-edition /
tooling-only / page-changed / hold / inaccessible / unknown. Page checks are
reported separately and never count as data changes; `hold` sources are never
contacted. Exit code 3 means something needs attention. The module docstring
documents the manifest format. Running it on a schedule is a separate,
deliberate decision — nothing here creates one.
