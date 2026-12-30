# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [3.0.0] - 2026-12-30

### Added

- Multiple syncs: a `syncs` list pairs each Kodi playlist with its own Plex collection
- Bidirectional sync (`"direction": "both"`): additions and removals in the Plex
  collection are written back to the playlist's `.xsp` file (needs `kodi.playlist_dir`).
  A per-sync state file in `state/` tells a removal on one side from an addition on the other.
  The first bidirectional run only merges, it never removes.
- Every `.xsp` write is validated and backed up first (`state/backups/`, last 20 kept)
- Run history: every sync appends a JSON line to `state/history.jsonl`; view it with `--history [N]`
- `--sync NAME` to run one sync, `--force` to allow large removals
- Removal guard: a sync stops if it would remove more than 5 shows and more than half of the list from one side
- Rotating log file (1 MB x 5); relative `log_file` / `state_dir` resolve against the config file's folder

### Changed

- Matching uses IMDb / TMDB / TVDB IDs first. Fuzzy matching remains the fallback but
  skips Plex shows with a conflicting ID or a year more than one apart. This fixes remakes
  matching the original (e.g. a 2024 remake matched to the 2005 show) and substring false
  positives (e.g. "The Holiday Movies That Made Us" matched to "The Movies That Made Us").
- Shows with 0 episodes in Kodi (deleted from disk, entry still in Kodi's library) are
  reported as "deleted" instead of "not found in Plex", and are never synced
- Playlist titles that Kodi's library does not contain are matched to Plex by exact title
  (when `kodi.playlist_dir` is set), so they are no longer dropped from the collection
- Pushover: one message per run, covering every sync, sent on changes or errors
- The legacy single-playlist config (`kodi.playlist` + `collection_name`) still works
  and behaves as one `kodi_to_plex` sync

## [2.1.0] - 2026-02-28

### Added

- Interactive mode (`--interactive` / `-i`) to create title overrides for unmatched shows
- Shows top 5 fuzzy candidates for each unmatched title
- New mappings saved automatically to `title_overrides` in config file
- Supports pick-by-number, type exact title, skip, or quit

## [2.0.0] - 2026-02-27

### Changed

- **Breaking**: Replaced XSP file parsing with Kodi JSON-RPC
  - `playlist_path` config replaced by `kodi` object with `url`, `playlist`, `username`, `password`
  - Removed `-p` / `--playlist` CLI argument
  - Playlist rules are now evaluated by Kodi — always matches what you see in Kodi
- No longer requires access to Kodi's filesystem

### Added

- Kodi JSON-RPC integration via `Files.GetDirectory`
- Optional HTTP Basic Auth for Kodi web interface

## [1.1.0] - 2026-02-26

### Added

- Pushover notification support (shows added, removed, and not found)
- Notifications only sent when changes are made and not during dry runs
- No extra dependencies — uses Python's built-in urllib
- Title overrides: manually map Kodi titles to exact Plex titles for shows that fuzzy matching can't resolve

## [1.0.0] - 2026-02-20

### Added

- Initial release
- Kodi Smart Playlist (.xsp) parsing
- Fuzzy title matching with configurable threshold
- Full sync: add missing shows, remove stale ones
- Multi-library support
- Dry run mode for previewing changes
- Color-coded console output
- Optional log file
- CLI argument overrides for all config settings
- Title normalization: articles, punctuation, year suffixes, ampersands
- Guarded matching to prevent false positives from substring matches
