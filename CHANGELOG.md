# Changelog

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
