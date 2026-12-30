# Kodi2Plex

<p align="center">
  <img src="icon.svg" width="128" height="128" alt="Kodi2Plex Icon"/>
</p>

Keep [Kodi Smart Playlists](https://kodi.wiki/view/Smart_playlists) and [Plex](https://www.plex.tv/) Collections of TV shows in sync, one way or both ways.

Typical use: each person in the household has a hand-picked "my shows" playlist in Kodi and wants the same list as a collection in Plex. With bidirectional sync, adding a show in either place adds it in the other, and removing it in either place removes it in the other.

## Features

- **Several playlists**: each sync pairs one Kodi playlist with one Plex collection
- **One way or both ways**: `kodi_to_plex` (Kodi is the source of truth) or `both`
- **Reliable matching**: uses IMDb / TMDB / TVDB IDs first, then title overrides, then guarded fuzzy title matching
- **Deleted shows recognised**: shows that Kodi still lists but that have no episodes left are reported as deleted, not as "not found"
- **Safe edits**: the Kodi playlist file is validated and backed up before every change; large removals are blocked unless you pass `--force`
- **Run history**: every sync is recorded and can be reviewed with `--history`
- **Multi-library**: searches across several Plex TV libraries
- **Interactive mode**: pick the right Plex show for titles that cannot be matched; saved as overrides
- **Dry run**: preview everything before changing anything
- **Pushover notifications**: optional push message when something changed or a sync failed

## How It Works

For every configured sync, on each run:

1. Kodi is asked (over [JSON-RPC](https://kodi.wiki/view/JSON-RPC_API)) which shows the smart playlist contains. Kodi evaluates the playlist rules, so this always matches what you see in Kodi.
2. Every show is matched to a Plex show in the configured libraries.
3. The current members of the Plex collection are read.
4. Differences are applied:
   - **`kodi_to_plex`**: missing shows are added to the collection, shows not in the playlist are removed from it.
   - **`both`**: the script compares both lists with the membership both sides agreed on after the previous run (the *state*). Something new on one side is added to the other; something taken off one side is removed from the other. Changes for Kodi are written into the playlist's `.xsp` file.
5. The result is recorded in the run history, and optionally sent as a Pushover notification.

## Requirements

- Python 3.10+
- A Kodi instance with the [web interface enabled](#enabling-kodis-web-interface)
- A Plex server with a valid [Plex token](#finding-your-plex-token)
- For `both` direction: file access to Kodi's playlist folder from the machine running Kodi2Plex (for example a local folder that Kodi reads through path substitution, or a mapped share)
- Dependencies: [`plexapi`](https://github.com/pkkid/python-plexapi), [`thefuzz`](https://github.com/seatgeek/thefuzz)

## Installation

```bash
git clone https://github.com/Rouzax/Kodi2Plex.git
cd Kodi2Plex
pip install -r requirements.txt
```

## Quick Start

1. Copy the example config and fill in your details:

   ```bash
   cp config.json.example config.json
   ```

2. Edit `config.json`: Kodi and Plex connection details, and one entry under `syncs` per playlist.

3. Preview (nothing is changed in Kodi, Plex or the state files):

   ```bash
   python kodi2plex.py --dry-run
   ```

4. Resolve any titles that could not be matched:

   ```bash
   python kodi2plex.py --interactive --dry-run
   ```

5. Run the sync:

   ```bash
   python kodi2plex.py
   ```

## Configuration

All settings are stored in `config.json`. Copy `config.json.example` to get started.

| Setting           | Type       | Description                                                          | Default  |
|-------------------|------------|----------------------------------------------------------------------|----------|
| `kodi`            | `object`   | Kodi connection settings ([details](#kodi-settings))                 | (none)   |
| `plex_url`        | `string`   | Plex server URL                                                      | (none)   |
| `plex_token`      | `string`   | Plex authentication token                                            | (none)   |
| `library_names`   | `string[]` | Plex TV show library names to search                                 | (none)   |
| `syncs`           | `object[]` | Playlist / collection pairs ([details](#syncs))                      | (none)   |
| `log_file`        | `string`   | Log file path (`null` = console only), rotated at 1 MB, 5 kept        | `null`   |
| `state_dir`       | `string`   | Folder for state, playlist backups and history                       | `state`  |
| `fuzzy_threshold` | `int`      | Minimum fuzzy match score, 0 to 100                                  | `80`     |
| `dry_run`         | `bool`     | Preview mode: nothing is changed                                     | `false`  |
| `pushover`        | `object`   | Pushover notification settings ([details](#pushover-notifications))  | `null`   |
| `title_overrides` | `object`   | Manual Kodi to Plex title mappings ([details](#title-overrides))     | `{}`     |

Relative paths in `log_file` and `state_dir` are resolved against the folder that holds the config file, not the current working directory. This matters for scheduled tasks, which often start in a system folder.

### Kodi Settings

```json
"kodi": {
    "url": "http://kodi.local:8080",
    "username": null,
    "password": null,
    "playlist_dir": "D:\\Kodi\\userdata\\playlists\\video"
}
```

| Setting        | Description                                                                 |
|----------------|-----------------------------------------------------------------------------|
| `url`          | Kodi web interface URL (default port: 8080)                                 |
| `username`     | HTTP username (`null` if no authentication)                                 |
| `password`     | HTTP password (`null` if no authentication)                                 |
| `playlist_dir` | Folder with the `.xsp` files, as seen from this machine. Required for `both`; optional for `kodi_to_plex` (see below) |

When `playlist_dir` is set, titles listed in the playlist file that Kodi's library does not contain (for example a show Kodi has not scanned yet) are matched to Plex by exact title, so they stay in the collection. Without it, only what Kodi returns is used.

#### Enabling Kodi's Web Interface

1. Go to **Settings** > **Services** > **Control**
2. Enable **Allow remote control via HTTP**
3. Set a port (default: 8080)
4. Optionally set a username and password

### Syncs

```json
"syncs": [
    { "playlist": "TV Shows - Alice", "collection": "Alice", "direction": "both" },
    { "playlist": "TV Shows - Bob",   "collection": "Bob",   "direction": "kodi_to_plex" }
]
```

| Setting      | Description                                                                  | Default          |
|--------------|------------------------------------------------------------------------------|------------------|
| `playlist`   | Kodi smart playlist name, without `.xsp`                                     | (required)       |
| `collection` | Plex collection name                                                         | playlist name    |
| `direction`  | `kodi_to_plex` or `both`                                                     | `kodi_to_plex`   |

The older single-playlist layout (`kodi.playlist` plus `collection_name`) still works and is treated as one `kodi_to_plex` sync.

Note that a Plex collection belongs to a library, not to a user: every Plex user who can see the library can see the collection. Only the Plex admin can change collections in Plex; other household members change their list in Kodi, and bidirectional sync carries that to Plex.

### Bidirectional Sync

With `"direction": "both"`:

- **Adding** a show to the Plex collection adds its Kodi title as a `<value>` line in the playlist's `title is` rule (marked with `<!-- Added by Kodi2Plex -->`). Adding it in Kodi adds it to the collection.
- **Removing** a show on one side removes it on the other.
- **First run**: there is no state yet, so both lists are merged and nothing is removed.
- **A show that disappears from a library** (deleted from disk, or no longer in Plex) is not treated as a removal by the user. Only taking a show off the list counts.
- **The playlist must have a `title is` rule.** Only `<value>` lines inside that rule are added or removed; other rules, comments and formatting are left as they are.

What the script cannot do in Kodi, and reports instead under *Kept in Kodi (cannot remove)*:

- A show included by **another rule** (for example a "path contains" rule that includes a whole folder) cannot be removed by editing the title list.
- Kodi matches **by title**. When two shows share a title (an original and its remake), they can only be in the playlist together. Removing one of them in Plex while the other stays is reported and not applied.

A show added in Plex that **Kodi's library does not have** is reported under *Not in Kodi library* and retried on every run.

Before each change the playlist file is checked to still be valid XML, the previous version is copied to `state/backups/` (the last 20 per playlist are kept), and the new version replaces the old one in a single step.

#### Removal Guard

If a sync would remove more than 5 shows **and** more than half of the list from either side, it stops without changing anything and reports an error. This protects against a misconfigured playlist or a deleted collection wiping the other side. If the removal is intended, run once with `--force`.

### Run History

Every sync, including dry runs and failures, appends one JSON line to `state/history.jsonl` with the time (UTC), the outcome and the lists of shows added, removed, deleted, not found, and so on. To review recent runs:

```bash
python kodi2plex.py --history        # last 20 syncs
python kodi2plex.py --history 100    # last 100
```

The reported categories:

| Category                          | Meaning                                                                                        |
|-----------------------------------|------------------------------------------------------------------------------------------------|
| Plex + / Plex -                   | Added to / removed from the Plex collection                                                    |
| Kodi + / Kodi -                   | Added to / removed from the Kodi playlist file                                                 |
| Deleted (0 episodes in Kodi)      | Kodi still has a library entry, but no episodes. Usually deleted from disk; running *Clean library* in Kodi removes such entries when the folder is gone |
| Not in Plex                       | Kodi has the show with episodes, but no Plex show matched. Use `--interactive` or `title_overrides` |
| Not in Kodi library               | Listed in the playlist or collection, but Kodi's library has no such show                      |
| Kept in Kodi (cannot remove)      | See [Bidirectional Sync](#bidirectional-sync)                                                  |
| Dead playlist entries             | Titles in the playlist file that neither Kodi nor Plex has                                     |

### Title Overrides

When matching cannot find a show, map the Kodi title to the exact Plex title:

```json
"title_overrides": {
    "Clarkson's Farm": "Clarkson's Farm (2021)",
    "The Great": "The Great (2020)"
}
```

The left side is the title as it appears in Kodi; the right side must be the exact Plex title (case-insensitive). Overrides apply to every sync and take precedence over ID and fuzzy matching. If the Plex title does not exist, the show is reported as not in Plex.

The easiest way to build overrides is [interactive mode](#interactive-mode).

### Pushover Notifications

```json
"pushover": {
    "user_key": "YOUR_PUSHOVER_USER_KEY",
    "app_token": "YOUR_PUSHOVER_APP_TOKEN"
}
```

Set to `null` to disable. One message per run, covering every sync, is sent when shows were added or removed on either side or when a sync failed. Dry runs never notify. Failures to send are logged but do not break the sync.

To get your keys: sign in at [pushover.net](https://pushover.net/); the **User Key** is on the dashboard, and **Your Applications** > **Create an Application/API Token** gives the **App Token**.

### Finding Your Plex Token

1. Open Plex Web and browse to any media item
2. Click **Get Info** > **View XML**
3. The URL will contain `X-Plex-Token=xxxx`: that is your token

## Usage

```
usage: kodi2plex.py [-h] [-c CONFIG] [-n COLLECTION_NAME] [-s NAME] [--dry-run]
                    [--force] [-i] [--history [N]] [--log LOG]

options:
  -c, --config CONFIG   Path to JSON config file (default: config.json)
  -n, --collection-name COLLECTION_NAME
                        Collection name (only with a single configured sync)
  -s, --sync NAME       Only run the sync(s) with this collection or playlist name (repeatable)
  --dry-run             Preview changes without modifying Plex, Kodi or the state files
  --force               Allow large removals that the safety guard would otherwise block
  -i, --interactive     Interactively create title overrides for unmatched shows
  --history [N]         Show the last N recorded syncs (default 20) and exit
  --log LOG             Log file path (overrides config)
```

The exit code is `1` when any sync failed, so a scheduler can flag the run.

### Examples

```bash
# Run every configured sync
python kodi2plex.py

# Preview only one of them
python kodi2plex.py --sync Alice --dry-run

# Review what recent runs did
python kodi2plex.py --history

# Specify a different config file
python kodi2plex.py -c /path/to/config.json
```

### Interactive Mode

Run with `--interactive` (or `-i`) to resolve titles that could not be matched. Each one is shown with its top 5 fuzzy candidates:

```
  [1/2] 'Clarkson's Farm'

    1. Clarkson's Farm (2021) (67%)
    2. Clark (58%)
    ...

  Pick [1-5], type exact Plex title, Enter=skip, q=quit: 1
  ✓ 'Clarkson's Farm' → 'Clarkson's Farm (2021)'
```

Pick a number, type an exact Plex title, press Enter to skip, or type `q` to stop. New mappings are saved to `title_overrides` and used right away. Shows that are deleted in Kodi (0 episodes) are not offered.

## Automation

### Windows Task Scheduler

```powershell
#Requires -RunAsAdministrator

$ScriptDir = "C:\path\to\Kodi2Plex"

$Action = New-ScheduledTaskAction `
    -Execute "python" `
    -Argument "`"$ScriptDir\kodi2plex.py`" -c `"$ScriptDir\config.json`"" `
    -WorkingDirectory $ScriptDir

$Trigger = New-ScheduledTaskTrigger -Daily -At 12:00

$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable

Register-ScheduledTask `
    -TaskName "Kodi2Plex" `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Sync Kodi Smart Playlists with Plex Collections"
```

Set `log_file` in the config to keep a log of scheduled runs; `--history` works either way.

### Linux (cron)

```bash
0 */6 * * * cd /path/to/Kodi2Plex && python kodi2plex.py
```

## Matching Logic

Each Kodi show is matched in this order:

1. **Title override** (exact Plex title from `title_overrides`)
2. **External ID**: the IMDb, TMDB or TVDB ID Kodi has for the show, compared with the IDs Plex has. This is exact and distinguishes remakes and same-named shows.
3. **Fuzzy title match**, used when no ID matches. Plex shows that are provably different are skipped first: a different ID from the same provider, or a year more than one apart.

For fuzzy matching, titles are normalized: lowercased, `&` replaced with `and`, leading `The` / `A` / `An` removed, a trailing `(year)` removed, punctuation removed, whitespace collapsed. Three strategies are scored and the best wins:

| Strategy                | Use case                      | Guard                                   |
|-------------------------|-------------------------------|-----------------------------------------|
| `fuzz.ratio`            | Straight character comparison | Always used                             |
| `fuzz.token_sort_ratio` | Word-order independent        | Always used                             |
| `fuzz.partial_ratio`    | Substring matching            | Only when title lengths are within 2x   |

A fuzzy match needs the best score to reach `fuzzy_threshold` **and** a basic `fuzz.ratio` of at least 70. On a tie, the higher basic ratio wins.

## Example Output

```
============================================================
  TV Shows - Alice  <->  Plex collection 'Alice'
============================================================
Matching playlist titles to Plex libraries...
  ✓ 'Acapulco' → 'Acapulco (2021)' (id)
  ✓ 'Arcane' (id)
  ✗ 'DuckTales' — no match (best score: 0%)
  ...
Matched 47 shows; 11 deleted, 2 not in Plex
------------------------------------------------------------
  Plex + Avatar: The Last Airbender (2024)
  Kodi + Breeders
Updated TV Shows - Alice.xsp (backup: TV Shows - Alice.20261230T120000Z.xsp)

============================================================
  Sync Summary
============================================================
  Alice (both): success
    Playlist: 59  Collection: 47  In sync: 46
    Plex + (1): Avatar: The Last Airbender (2024)
    Kodi + (1): Breeders
    Deleted (0 episodes in Kodi) (11): Silicon Valley, Space Force, ...
    Not in Plex (2): DuckTales (1987), The Holiday Movies That Made Us (2020)
============================================================
```

## Troubleshooting

**A show keeps showing up under "Deleted (0 episodes in Kodi)"**: Kodi still has a library entry for it. Run *Clean library* in Kodi. If the show's folder still exists (for example with only artwork or `tvshow.nfo` left), delete the folder first. You can also remove the title from the playlist.

**"Not in Plex" for a show you do have in Plex**: the show may be in a Plex library that is not listed in `library_names`, or the IDs and titles differ too much. Add the library, or use `--interactive`.

**"Refusing to remove N of M shows"**: the removal guard stopped the sync. Check both the playlist and the collection (was the collection deleted or renamed?). If the removal is intended, run once with `--force`.

**A removal in Plex comes back, or "Kept in Kodi (cannot remove)"**: the show is included by another playlist rule or shares its title with another show in the playlist. Change the playlist in Kodi instead.

**"No shows found in Kodi playlist"**: check the playlist name (without `.xsp`) and that Kodi is running with its library populated. The sync stops rather than treating an empty answer as "remove everything".

**"direction 'both' needs kodi.playlist_dir"** or **"Playlist file not found"**: set `kodi.playlist_dir` to the folder holding the `.xsp` files, as reachable from this machine.

**"no <rule field="title" operator="is"> found"**: bidirectional sync edits only a `title is` rule. Add one to the playlist (in Kodi's playlist editor, a rule *Title is* with any show).

**Connection refused / HTTP 401 from Kodi**: enable the web interface (Settings > Services > Control), and set `username` / `password` if Kodi asks for authentication.

**Undoing a playlist change**: copy the wanted version from `state/backups/` back over the `.xsp` file. Delete the sync's file in `state/` as well, so the next run starts fresh (merge only, no removals).

## License

[MIT](LICENSE)
