# Changelog

## 0.1.8 (2026-12-23)

- **Registry-id equality is enforced fail-closed everywhere.** A repo-style
  id with a trailing `-database` is rejected wherever it was declared — the
  card's `dataset_id:`, `--dataset-id`, or the default — so a wrong card can
  no longer reproduce the hmda class of defect (the 2026-12-23 independent
  audit found the same defect in the Medicare geography and enrollment
  manifests: `cms-medicare-geography-database`,
  `cms-medicare-enrollment-database`). New
  `validate_manifest_dataset_id(manifest, registry_id)` is the admission and
  repin gate: the release manifest's `dataset_id` must EXACTLY equal the
  proposed registry key (repo-style forms rejected on both sides before the
  comparison, so two matching wrong ids never pass), raising
  `ManifestIntegrityError` otherwise. Negative fixtures cover both Medicare
  ids and the hmda case.

## 0.1.7 (2026-12-22)

- **Counts come from the physical inventory (manifest_version 2).** The
  release manifest's `schema` block and the card's table list are now derived
  from the actual physical relations of the file
  (`information_schema.tables`, `table_type = 'BASE TABLE'`, `main` schema):
  underscore-prefixed technical relations excluded, an ordinary `sources`
  table included, and views listed separately under `schema.views` — never
  summed into `tables`/`total_rows`. Publication fails closed
  (`ManifestIntegrityError`, nothing uploaded) when `_metadata` lists a view,
  misses a base table, or carries a `row_count` that disagrees with the
  physical count. (The census-cbp/nces-ccd releases of 2026-12-21/22 counted
  a view and dropped a `sources` table because counts came from `_metadata`.)
- **Dataset identity fails closed.** The manifest `dataset_id` defaults to the
  HF repo name minus a trailing `-database` (declare `dataset_id:` in
  `card.yaml` when the id genuinely differs), and a supplied `--dataset-id`
  that contradicts the card raises `ManifestIntegrityError`. (The hmda release
  shipped `dataset_id: hmda-database` under the old raw-repo-name default.)
- **Pre-promotion reader check.** `publish_release` now opens the ACTUAL
  output file with a fresh Python duckdb process and, when reachable, the R
  duckdb client (`$DATAPOND_RSCRIPT`, PATH, known locations; `--rscript`),
  runs a real base-table query in each, cross-checks the answers, and records
  the results in the manifest under `reader_checks`. This checks the written
  storage format directly — a package-version constraint at build time does
  not establish that the released readers can open the bytes actually written
  (the first cms-dmepos-fees-history release passed every version pin and was
  unreadable by R duckdb 1.5.x until re-serialized as `8ac0767a`). Any reader
  failure raises `ReaderCompatibilityError` before anything is uploaded.

## 0.1.6 (2026-12-21)

- **Construction vs publication provenance.** The release manifest now keeps
  them separate: `build` holds only the construction receipt the caller
  provides (`build=` / `--build-receipt`; see `detect_build_provenance()` to
  produce one at build time), and fields the receipt omits stay `null` —
  publishing an existing database never manufactures a `built_at` or other
  construction fields. A new `publication` block records the publishing
  process itself (command, git commit, environment, `published_at`).
- **Dataset viewer disabled durably.** Generated cards set `viewer: false` in
  the front matter by default (HF's viewer renders a DuckDB file as a
  misleading one-row JSON preview), so republishing preserves the setting.
  Opt back in with `viewer: true` in `card.yaml`.
- **Substantive table counts.** Manifest `schema` counts and the card's table
  list now exclude `_metadata`/`_columns`-style technical relations
  (`_`-prefixed `_metadata` rows); excluded names are listed under
  `schema.technical_tables_excluded`.
- **UTC timestamps.** `ensure_metadata` records `built_at` as a UTC instant
  instead of local wall-clock time, so a build finishing after UTC midnight
  cannot read as a different calendar day depending on where it ran.

## 0.1.5

- Exact-identity publication: `publish_release` uploads data + dictionary +
  `release-manifest.json` in one commit, pins the card to that revision, and
  verifies every file at the final revision by content identity
  (LFS sha256 / git blob OID). Earlier history is in the commit log.
