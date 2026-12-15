# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This file starts at
0.7.83; earlier history is in the git log and the
[GitHub releases](https://github.com/lene/go-3/releases).

## [0.7.83] - 2026-12-15

### Added

- `CHANGELOG.md`: every PR adds an entry for its version, checked by the `Changelog is updated`
  CI job (#107).

### Changed

- The `Changelog is updated` job accepts any date in the entry's heading, so a PR that is
  reviewed over several days or a "CI Fix" PR without a version bump no longer fails on it.

[0.7.83]: https://github.com/lene/go-3/compare/0.7.80...0.7.83
