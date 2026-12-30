#!/usr/bin/env python3
"""
Kodi2Plex: Syncs Kodi Smart Playlists with Plex Collections.

Each configured sync pairs one Kodi smart playlist (a list of TV shows) with
one Plex collection. Two directions are supported per sync:

- ``kodi_to_plex``: the Kodi playlist is the source of truth. Missing shows
  are added to the Plex collection and stale ones are removed.
- ``both``: additions and removals on either side are carried to the other.
  A small state file remembers the last agreed membership so a removal on
  one side can be told apart from an addition on the other.

Shows are matched by their external IDs (IMDb / TMDB / TVDB) first, then by
manual title overrides and guarded fuzzy title matching.
"""

import argparse
import base64
import json
import logging
import logging.handlers
import re
import shutil
import sys
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import unescape as _xml_unescape

from plexapi.server import PlexServer
from thefuzz import fuzz

DIRECTIONS = ("kodi_to_plex", "both")
ID_PROVIDERS = ("imdb", "tmdb", "tvdb")

# Removal guard: a sync aborts (unless --force) when it would remove more
# than this many shows from one side AND more than this share of the list.
REMOVAL_GUARD_MIN = 5
REMOVAL_GUARD_RATIO = 0.5

BACKUPS_TO_KEEP = 20
ADDED_MARKER = "  <!-- Added by Kodi2Plex -->"


# ── Configuration ──────────────────────────────────────────────────────────────

@dataclass
class PushoverConfig:
    """Pushover notification settings."""
    user_key: str
    app_token: str


@dataclass
class KodiConfig:
    """Kodi connection settings."""
    url: str
    playlist: str | None = None          # legacy single-sync setting
    username: str | None = None
    password: str | None = None
    playlist_dir: str | None = None      # local folder holding the .xsp files


@dataclass
class SyncTarget:
    """One Kodi playlist <-> Plex collection pairing."""
    playlist: str
    collection: str | None = None
    direction: str = "kodi_to_plex"

    @property
    def collection_name(self) -> str:
        return self.collection or self.playlist

    @property
    def label(self) -> str:
        return self.collection_name


@dataclass
class Config:
    """Script configuration loaded from JSON."""
    plex_url: str
    plex_token: str
    library_names: list[str]
    kodi: KodiConfig
    syncs: list[SyncTarget] = field(default_factory=list)
    collection_name: str | None = None   # legacy single-sync setting
    log_file: str | None = None
    state_dir: str | None = None
    fuzzy_threshold: int = 80
    dry_run: bool = False
    pushover: PushoverConfig | None = None
    title_overrides: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: str) -> "Config":
        """Load configuration from a JSON file."""
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        config = cls.from_dict(data)
        # Relative paths are relative to the config file, not the working
        # directory (a scheduled task often starts in System32).
        base = config_path.resolve().parent
        config.state_dir = str(base / (config.state_dir or "state"))
        if config.log_file:
            config.log_file = str(base / config.log_file)
        return config

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        data = dict(data)

        # Support both "library_name" (string) and "library_names" (list)
        if "library_name" in data and "library_names" not in data:
            value = data.pop("library_name")
            data["library_names"] = [value] if isinstance(value, str) else value
        elif isinstance(data.get("library_names"), str):
            data["library_names"] = [data["library_names"]]

        data["kodi"] = KodiConfig(**data.pop("kodi"))

        pushover_data = data.pop("pushover", None)
        if pushover_data and isinstance(pushover_data, dict):
            data["pushover"] = PushoverConfig(**pushover_data)

        syncs = [SyncTarget(**s) for s in data.pop("syncs", None) or []]
        if not syncs:
            # Legacy layout: one playlist under kodi.playlist
            if not data["kodi"].playlist:
                raise TypeError("config needs 'syncs' or 'kodi.playlist'")
            syncs = [SyncTarget(
                playlist=data["kodi"].playlist,
                collection=data.get("collection_name"),
            )]
        for s in syncs:
            if s.direction not in DIRECTIONS:
                raise TypeError(
                    f"sync '{s.playlist}': direction must be one of {DIRECTIONS}"
                )
            if s.direction == "both" and not data["kodi"].playlist_dir:
                raise TypeError(
                    f"sync '{s.playlist}': direction 'both' needs kodi.playlist_dir"
                )
        data["syncs"] = syncs
        return cls(**data)


# ── Logging Setup ──────────────────────────────────────────────────────────────

class ColorFormatter(logging.Formatter):
    """Adds color codes to console log output."""
    COLORS = {
        logging.DEBUG:    "\033[90m",     # Gray
        logging.INFO:     "\033[97m",     # White
        logging.WARNING:  "\033[93m",     # Yellow
        logging.ERROR:    "\033[91m",     # Red
        logging.CRITICAL: "\033[91;1m",   # Bold Red
    }
    ACTION_COLORS = {
        "add": "\033[92m",      # Green
        "remove": "\033[91m",   # Red
        "skip": "\033[93m",     # Yellow
        "match": "\033[96m",    # Cyan
    }
    RESET = "\033[0m"

    def format(self, record: logging.LogRecord) -> str:
        color = self.COLORS.get(record.levelno, self.RESET)
        color = self.ACTION_COLORS.get(getattr(record, "action", ""), color)
        return f"{color}{super().format(record)}{self.RESET}"


def setup_logging(log_file: str | None, run_id: str) -> logging.Logger:
    """Configure console (colored) and optional file logging."""
    logger = logging.getLogger("kodi2plex")
    logger.setLevel(logging.DEBUG)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(ColorFormatter("%(message)s"))
    logger.addHandler(console)

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=1_000_000, backupCount=5, encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        formatter = logging.Formatter(
            f"%(asctime)s [%(levelname)-7s] run={run_id} %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
        formatter.converter = _utc_timetuple
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


def _utc_timetuple(seconds: float | None) -> Any:
    return datetime.fromtimestamp(seconds or 0, timezone.utc).timetuple()


# ── Title Normalization ────────────────────────────────────────────────────────

def normalize_title(title: str) -> str:
    """
    Normalize a title for fuzzy comparison.

    - Lowercase
    - Replace '&' with 'and'
    - Strip leading articles (the, a, an)
    - Remove year suffixes like (2014), (2024)
    - Remove punctuation
    - Collapse whitespace
    """
    t = title.lower().strip()
    t = t.replace("&amp;", "and").replace("&", "and")
    t = re.sub(r"^(the|a|an)\s+", "", t)
    t = re.sub(r"\s*\(\d{4}\)\s*$", "", t)  # Strip trailing year
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def xml_unescape(text: str) -> str:
    return _xml_unescape(text, {"&quot;": '"', "&apos;": "'"})


# ── Kodi JSON-RPC ─────────────────────────────────────────────────────────────

@dataclass
class KodiShow:
    """A TV show as reported by Kodi."""
    title: str
    year: int | None = None
    episodes: int = 0
    file: str = ""
    ids: set[str] = field(default_factory=set)   # e.g. {"imdb://tt123"}

    @property
    def deleted(self) -> bool:
        """Kodi keeps library entries for shows whose episodes are gone."""
        return self.episodes == 0


KODI_SHOW_PROPERTIES = ["title", "episode", "uniqueid", "year", "file"]


def kodi_jsonrpc(kodi: KodiConfig, method: str, params: dict) -> dict:
    """
    Send a JSON-RPC request to Kodi and return the result.

    Supports optional HTTP Basic Auth.
    """
    url = kodi.url.rstrip("/") + "/jsonrpc"
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    if kodi.username and kodi.password:
        credentials = f"{kodi.username}:{kodi.password}"
        b64 = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {b64}")

    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    if "error" in data:
        error = data["error"]
        raise RuntimeError(
            f"Kodi JSON-RPC error: {error.get('message', error)}"
        )

    return data.get("result", {})


def kodi_show_from_item(item: dict) -> KodiShow:
    ids = {
        f"{src}://{value}"
        for src, value in (item.get("uniqueid") or {}).items()
        if src in ID_PROVIDERS and value
    }
    return KodiShow(
        title=item.get("title") or item.get("label") or "",
        year=item.get("year") or None,
        episodes=int(item.get("episode") or 0),
        file=item.get("file", ""),
        ids=ids,
    )


def fetch_kodi_playlist(kodi: KodiConfig, playlist_name: str) -> list[KodiShow]:
    """
    Fetch the resolved list of TV shows from a Kodi Smart Playlist
    via JSON-RPC Files.GetDirectory. Kodi evaluates the playlist rules.
    """
    result = kodi_jsonrpc(kodi, "Files.GetDirectory", {
        "directory": f"special://profile/playlists/video/{playlist_name}.xsp",
        "media": "video",
        "properties": KODI_SHOW_PROPERTIES,
    })
    shows = [kodi_show_from_item(f) for f in result.get("files", []) if f.get("label")]
    if not shows:
        # An empty answer is treated as an error, never as "remove everything".
        raise RuntimeError(
            f"No shows found in Kodi playlist '{playlist_name}'. "
            f"Check the playlist name and ensure Kodi's library is populated."
        )
    return shows


def fetch_kodi_library(kodi: KodiConfig) -> list[KodiShow]:
    """Fetch every TV show in Kodi's library."""
    result = kodi_jsonrpc(kodi, "VideoLibrary.GetTVShows", {
        "properties": KODI_SHOW_PROPERTIES,
    })
    return [kodi_show_from_item(s) for s in result.get("tvshows", [])]


# ── Kodi Smart Playlist File ──────────────────────────────────────────────────

_RULE_RE = re.compile(r"<rule\b([^>]*)>(.*?)</rule>", re.DOTALL)
_VALUE_LINE_RE = re.compile(
    r"^([ \t]*)<value>(.*?)</value>[^\r\n]*(\r?\n)?", re.MULTILINE
)


class SmartPlaylistFile:
    """
    Text-level editor for the ``title is`` rule of a Kodi .xsp file.

    Edits touch only <value> lines inside that rule, so the rest of the
    file (other rules, comments, formatting) is preserved byte for byte.
    """

    def __init__(self, path: Path, text: str):
        self.path = path
        self.text = text
        self.original = text
        self.newline = "\r\n" if "\r\n" in text else "\n"
        if self._title_rule() is None:
            raise ValueError(
                f"{path.name}: no <rule field=\"title\" operator=\"is\"> found"
            )

    @classmethod
    def load(cls, path: Path) -> "SmartPlaylistFile":
        return cls(path, path.read_bytes().decode("utf-8"))

    def _title_rule(self) -> re.Match | None:
        for m in _RULE_RE.finditer(self.text):
            attrs = m.group(1)
            if re.search(r'field\s*=\s*"title"', attrs) and re.search(
                r'operator\s*=\s*"is"', attrs
            ):
                return m
        return None

    def _body(self) -> tuple[int, int]:
        m = self._title_rule()
        assert m is not None
        return m.start(2), m.end(2)

    def title_values(self) -> list[str]:
        start, end = self._body()
        return [xml_unescape(v.group(2)) for v in _VALUE_LINE_RE.finditer(self.text, start, end)]

    def has_title(self, title: str) -> bool:
        key = title.casefold()
        return any(v.casefold() == key for v in self.title_values())

    def add_title(self, title: str) -> bool:
        """Append a <value> line. Returns False if the title is already listed."""
        if self.has_title(title):
            return False
        start, end = self._body()
        values = list(_VALUE_LINE_RE.finditer(self.text, start, end))
        line = f"<value>{xml_escape(title)}</value>{ADDED_MARKER}"
        if values:
            last = values[-1]
            indent = last.group(1)
            if last.group(3):
                insert_at = last.end()
                new = f"{indent}{line}{self.newline}"
            else:
                insert_at = last.end()
                new = f"{self.newline}{indent}{line}"
        else:
            # Empty rule: put the value just before </rule>
            insert_at = end
            new = f"{self.newline}        {line}{self.newline}    "
        self.text = self.text[:insert_at] + new + self.text[insert_at:]
        return True

    def remove_title(self, title: str) -> int:
        """Remove every <value> line equal to title (case-insensitive)."""
        key = title.casefold()
        start, end = self._body()
        body = self.text[start:end]
        removed = 0

        def drop(m: re.Match) -> str:
            nonlocal removed
            if xml_unescape(m.group(2)).casefold() == key:
                removed += 1
                return ""
            return m.group(0)

        body = _VALUE_LINE_RE.sub(drop, body)
        self.text = self.text[:start] + body + self.text[end:]
        return removed

    @property
    def changed(self) -> bool:
        return self.text != self.original

    def save(self, backup_dir: Path) -> Path:
        """Validate, back up the current file, then replace it atomically."""
        ET.fromstring(self.text.encode("utf-8"))  # raises if not well-formed
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = backup_dir / f"{self.path.stem}.{stamp}.xsp"
        shutil.copy2(self.path, backup)
        tmp = self.path.with_suffix(".xsp.tmp")
        tmp.write_bytes(self.text.encode("utf-8"))
        tmp.replace(self.path)
        self.original = self.text
        _prune_backups(backup_dir, self.path.stem)
        return backup


def _prune_backups(backup_dir: Path, stem: str) -> None:
    backups = sorted(backup_dir.glob(f"{stem}.*.xsp"))
    for old in backups[:-BACKUPS_TO_KEEP]:
        old.unlink(missing_ok=True)


# ── Plex Matching ─────────────────────────────────────────────────────────────

@dataclass
class MatchResult:
    """Result of matching a playlist title to a Plex show."""
    playlist_title: str
    plex_show: object | None = None
    plex_title: str | None = None
    score: int = 0
    matched: bool = False
    method: str = ""


def plex_external_ids(show: Any) -> set[str]:
    return {
        g.id for g in getattr(show, "guids", []) or []
        if g.id.split("://", 1)[0] in ID_PROVIDERS
    }


def show_key(show: Any) -> str:
    """Stable identity for a Plex show (survives re-adding the show)."""
    return show.guid or f"ratingKey://{show.ratingKey}"


def _providers(ids: set[str]) -> dict[str, str]:
    return dict(i.split("://", 1) for i in ids)


def ids_conflict(a: set[str], b: set[str]) -> bool:
    """True when both sides carry an ID from the same provider that differs."""
    pa, pb = _providers(a), _providers(b)
    return any(pa[p] != pb[p] for p in pa.keys() & pb.keys())


def _fuzzy_score(normalized_playlist: str, normalized_plex: str) -> tuple[int, int]:
    """Return (combined score, basic ratio) for two normalized titles."""
    ratio_score = fuzz.ratio(normalized_playlist, normalized_plex)
    token_sort_score = fuzz.token_sort_ratio(normalized_playlist, normalized_plex)
    partial_score = 0
    len_a, len_b = len(normalized_playlist), len(normalized_plex)
    if len_a > 0 and len_b > 0 and max(len_a, len_b) / min(len_a, len_b) <= 2.0:
        partial_score = fuzz.partial_ratio(normalized_playlist, normalized_plex)
    return max(ratio_score, token_sort_score, partial_score), ratio_score


def find_best_match(
    playlist_title: str,
    plex_shows: list,
    threshold: int
) -> MatchResult:
    """
    Find the best fuzzy match for a playlist title in the Plex library.

    Matching strategy:
    - ratio and token_sort_ratio are always used
    - partial_ratio is only used when normalized title lengths are within
      a 2x ratio, preventing short substrings from matching inside longer
      titles (e.g. "kin" inside "workin moms")
    - A minimum basic ratio of 70 is required as a guard rail to prevent
      matches that only score well on token_sort or partial strategies
    """
    normalized_playlist = normalize_title(playlist_title)
    best_score = 0
    best_ratio = 0
    best_show = None

    for show in plex_shows:
        score, ratio_score = _fuzzy_score(normalized_playlist, normalize_title(show.title))
        # Use (score, ratio) as sort key: when combined scores tie,
        # prefer the candidate with the higher basic ratio; this stops
        # "Castlevania" from beating "Castlevania: Nocturne" via partial
        if (score, ratio_score) > (best_score, best_ratio):
            best_score = score
            best_ratio = ratio_score
            best_show = show

    min_ratio = 70
    if best_score >= threshold and best_ratio >= min_ratio and best_show:
        return MatchResult(
            playlist_title=playlist_title,
            plex_show=best_show,
            plex_title=best_show.title,
            score=best_score,
            matched=True,
            method="fuzzy",
        )

    return MatchResult(playlist_title=playlist_title, score=best_score)


def find_top_candidates(
    playlist_title: str,
    plex_shows: list,
    max_results: int = 5,
) -> list[tuple[str, int]]:
    """
    Return the top N Plex shows by fuzzy score for a given title.

    Used in interactive mode to present candidates to the user.
    Returns list of (plex_title, score) tuples, sorted by score descending.
    """
    normalized_playlist = normalize_title(playlist_title)
    scored = [
        (show.title, _fuzzy_score(normalized_playlist, normalize_title(show.title))[0])
        for show in plex_shows
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:max_results]


class PlexIndex:
    """Lookup tables over all shows in the configured Plex libraries."""

    def __init__(self, shows: list):
        self.shows = shows
        self.by_key: dict[str, Any] = {}
        self.by_id: dict[str, Any] = {}
        self.by_title: dict[str, Any] = {}
        for show in shows:
            self.by_key.setdefault(show_key(show), show)
            for i in plex_external_ids(show):
                self.by_id.setdefault(i, show)
            self.by_title.setdefault(show.title.lower(), show)

    def match(
        self,
        kodi: KodiShow,
        overrides: dict[str, str],
        threshold: int,
    ) -> MatchResult:
        """Match a Kodi show: override, then external ID, then guarded fuzzy."""
        title = kodi.title
        if title in overrides:
            show = self.by_title.get(overrides[title].lower())
            if show is None:
                return MatchResult(playlist_title=title, method="override_missing")
            return MatchResult(title, show, show.title, 100, True, "override")

        for i in sorted(kodi.ids):
            show = self.by_id.get(i)
            if show is not None:
                return MatchResult(title, show, show.title, 100, True, "id")

        # Fuzzy fallback, but never onto a show that is provably different:
        # a conflicting external ID or a year more than one apart.
        candidates = [
            s for s in self.shows
            if not ids_conflict(kodi.ids, plex_external_ids(s))
            and not (kodi.year and s.year and abs(kodi.year - s.year) > 1)
        ]
        return find_best_match(title, candidates, threshold)

    def match_rule_title(self, title: str, overrides: dict[str, str]) -> Any | None:
        """Exact (normalized) match for a rule title Kodi's library lacks."""
        if title in overrides:
            return self.by_title.get(overrides[title].lower())
        wanted = normalize_title(title)
        for show in self.shows:
            if normalize_title(show.title) == wanted:
                return show
        return None


def find_kodi_show(
    ids: set[str] | list[str],
    title: str,
    year: int | None,
    library: list[KodiShow],
    overrides: dict[str, str],
) -> KodiShow | None:
    """Find the Kodi library entry (with episodes) for a Plex show."""
    ids = set(ids)
    live = [s for s in library if not s.deleted]
    for s in live:
        if s.ids & ids:
            return s
    reverse = {v.lower(): k for k, v in overrides.items()}
    if title.lower() in reverse:
        for s in live:
            if s.title == reverse[title.lower()]:
                return s
    wanted = normalize_title(title)
    for s in live:
        if normalize_title(s.title) == wanted and not ids_conflict(s.ids, ids) and (
            not year or not s.year or abs(year - s.year) <= 1
        ):
            return s
    return None


# ── Sync Planning (pure) ──────────────────────────────────────────────────────

def plan_membership(
    kodi: set[str],
    plex: set[str],
    state: set[str] | None,
    plex_known: set[str],
    kodi_known: set[str],
) -> set[str]:
    """
    Decide the desired membership for a bidirectional sync.

    kodi / plex:  keys currently in the playlist / collection
    state:        keys both sides agreed on after the previous run
                  (None on the first run: take the union, remove nothing)
    plex_known:   keys that still exist in the Plex libraries
    kodi_known:   keys that still exist (with episodes) in Kodi's library

    A key that left one list while the show still exists on that side was
    removed deliberately, so it is dropped everywhere. A key that left
    because the show vanished from that side's library is not a removal.
    """
    if state is None:
        return kodi | plex

    desired = set()
    for key in kodi | plex | state:
        in_k, in_p, in_s = key in kodi, key in plex, key in state
        if in_k and in_p:
            desired.add(key)
        elif not in_s:
            desired.add(key)                     # new on one side
        elif in_k and key not in plex_known:
            desired.add(key)                     # vanished from Plex
        elif in_p and key not in kodi_known:
            desired.add(key)                     # vanished from Kodi
    return desired


def removal_guard_tripped(removals: int, baseline: int) -> bool:
    return removals > REMOVAL_GUARD_MIN and removals > REMOVAL_GUARD_RATIO * max(baseline, 1)


# ── State and History ─────────────────────────────────────────────────────────

def _slug(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name).strip("_") or "sync"


def state_path(state_dir: Path, target: SyncTarget) -> Path:
    return state_dir / f"{_slug(target.label)}.json"


def load_state(path: Path) -> dict[str, dict] | None:
    """Return {key: {"title", "ids", "year"}} or None when no state exists."""
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return {m["key"]: m for m in data.get("members", [])}


def save_state(path: Path, members: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "updated": utc_now(),
        "members": sorted(members.values(), key=lambda m: m["title"].lower()),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_history(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def print_history(path: Path, limit: int) -> None:
    """Print the most recent sync records from the history file."""
    if not path.exists():
        print(f"No history yet ({path}).")
        return
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    for line in lines:
        r = json.loads(line)
        mode = " [dry run]" if r.get("dry_run") else ""
        print(f"{r['ts']}  {r['sync']}{mode}  outcome={r['outcome']}")
        for label, key in HISTORY_SECTIONS:
            items = r.get(key) or []
            if items:
                print(f"    {label} ({len(items)}): {', '.join(items)}")
        if r.get("error"):
            print(f"    error: {r['error']}")


HISTORY_SECTIONS = [
    ("Plex +", "plex_added"),
    ("Plex -", "plex_removed"),
    ("Kodi +", "kodi_added"),
    ("Kodi -", "kodi_removed"),
    ("Deleted (0 episodes in Kodi)", "deleted"),
    ("Not in Plex", "not_in_plex"),
    ("Not in Kodi library", "not_in_kodi_library"),
    ("Kept in Kodi (cannot remove)", "kodi_blocked"),
    ("Dead playlist entries", "dead_rule_entries"),
]


# ── Collection Sync ───────────────────────────────────────────────────────────

@dataclass
class SyncReport:
    """Outcome of one sync, also written to the history file."""
    sync: str
    playlist: str
    direction: str
    outcome: str = "success"
    error: str | None = None
    playlist_count: int = 0
    collection_count: int = 0
    in_sync: int = 0
    plex_added: list[str] = field(default_factory=list)
    plex_removed: list[str] = field(default_factory=list)
    kodi_added: list[str] = field(default_factory=list)
    kodi_removed: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    not_in_plex: list[str] = field(default_factory=list)
    not_in_kodi_library: list[str] = field(default_factory=list)
    kodi_blocked: list[str] = field(default_factory=list)
    dead_rule_entries: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.plex_added or self.plex_removed or self.kodi_added or self.kodi_removed)


@dataclass
class KodiMember:
    """A playlist member as seen from Kodi, matched to a Plex show."""
    show: Any
    rule_values: set[str] = field(default_factory=set)   # .xsp values naming it


class SyncContext:
    """Shared, per-run resources."""

    def __init__(self, config: Config, logger: logging.Logger, force: bool, run_id: str):
        self.config = config
        self.logger = logger
        self.force = force
        self.run_id = run_id
        self.state_dir = Path(config.state_dir or "state")
        logger.info(f"Connecting to Plex at {config.plex_url}...")
        self.plex = PlexServer(config.plex_url, config.plex_token)
        self.libraries = []
        shows = []
        for lib_name in config.library_names:
            library = self.plex.library.section(lib_name)
            self.libraries.append(library)
            lib_shows = library.all()
            shows.extend(lib_shows)
            logger.info(f"Library '{lib_name}' contains {len(lib_shows)} shows")
        self.index = PlexIndex(shows)
        self._kodi_library: list[KodiShow] | None = None

    @property
    def kodi_library(self) -> list[KodiShow]:
        if self._kodi_library is None:
            self._kodi_library = fetch_kodi_library(self.config.kodi)
        return self._kodi_library

    def collection_members(self, name: str) -> dict[str, Any]:
        members: dict[str, Any] = {}
        for library in self.libraries:
            try:
                collections = library.search(title=name, libtype="collection")
            except Exception:
                collections = []
            for col in collections:
                if col.title == name:
                    for show in col.items():
                        members.setdefault(show_key(show), show)
        return members


def sync_target(
    target: SyncTarget,
    ctx: SyncContext,
    interactive: bool = False,
    config_path: str | None = None,
) -> SyncReport:
    """Sync one Kodi playlist with one Plex collection."""
    config, logger = ctx.config, ctx.logger
    report = SyncReport(sync=target.label, playlist=target.playlist, direction=target.direction)
    bidirectional = target.direction == "both"
    arrow = "<->" if bidirectional else "->"

    logger.info("=" * 60)
    logger.info(f"  {target.playlist}  {arrow}  Plex collection '{target.collection_name}'")
    logger.info("=" * 60)

    # ── Kodi side ─────────────────────────────────────────────────────────
    kodi_shows = fetch_kodi_playlist(config.kodi, target.playlist)
    report.playlist_count = len(kodi_shows)

    xsp: SmartPlaylistFile | None = None
    if config.kodi.playlist_dir:
        xsp_path = Path(config.kodi.playlist_dir) / f"{target.playlist}.xsp"
        if xsp_path.exists():
            xsp = SmartPlaylistFile.load(xsp_path)
        elif bidirectional:
            raise FileNotFoundError(f"Playlist file not found: {xsp_path}")
    rule_values = xsp.title_values() if xsp else []

    def values_for(title: str) -> set[str]:
        return {v for v in rule_values if v.casefold() == title.casefold()}

    kodi_members: dict[str, KodiMember] = {}
    unmatched: list[str] = []
    logger.info("Matching playlist titles to Plex libraries...")
    for ks in sorted(kodi_shows, key=lambda s: s.title.lower()):
        if ks.deleted:
            report.deleted.append(ks.title)
            logger.debug(f"  - '{ks.title}' has 0 episodes in Kodi (deleted), skipped")
            continue
        result = ctx.index.match(ks, config.title_overrides, config.fuzzy_threshold)
        if not result.matched:
            unmatched.append(ks.title)
            if ks.year:
                report.not_in_plex.append(f"{ks.title} ({ks.year})")
            else:
                report.not_in_plex.append(ks.title)
            reason = ("override target not found" if result.method == "override_missing"
                      else f"no match (best score: {result.score}%)")
            logger.warning(f"  ✗ '{ks.title}' — {reason}", extra={"action": "skip"})
            continue
        how = {"id": "id", "override": "override"}.get(result.method, f"{result.score}%")
        shown = f"'{ks.title}'" if ks.title.lower() == result.plex_title.lower() \
            else f"'{ks.title}' → '{result.plex_title}'"
        logger.info(f"  ✓ {shown} ({how})", extra={"action": "match"})
        member = kodi_members.setdefault(show_key(result.plex_show), KodiMember(result.plex_show))
        member.rule_values |= values_for(ks.title)

    # Rule titles Kodi's library does not know (never scanned, or renamed)
    resolved = {s.title.casefold() for s in kodi_shows}
    for value in rule_values:
        if value.casefold() in resolved:
            continue
        show = ctx.index.match_rule_title(value, config.title_overrides)
        if show is None:
            report.dead_rule_entries.append(value)
            continue
        key = show_key(show)
        if key not in kodi_members:
            # Only in the rule: Kodi's library has no entry for this title
            # (a duplicate spelling of a known show is not reported).
            kodi_members[key] = KodiMember(show)
            if value.casefold() not in {s.title.casefold() for s in ctx.kodi_library}:
                report.not_in_kodi_library.append(show.title)
        kodi_members[key].rule_values.add(value)

    if interactive and unmatched:
        new_overrides = interactive_resolve(
            unmatched, ctx.index.shows, ctx.index.by_title, logger,
        )
        for kodi_title, plex_title in new_overrides.items():
            show = ctx.index.by_title[plex_title.lower()]
            member = kodi_members.setdefault(show_key(show), KodiMember(show))
            member.rule_values |= values_for(kodi_title)
            index = unmatched.index(kodi_title)
            unmatched.pop(index)
            report.not_in_plex.pop(index)
        if new_overrides:
            config.title_overrides.update(new_overrides)
            if config_path:
                save_overrides_to_config(config_path, new_overrides, logger)

    logger.info(
        f"Matched {len(kodi_members)} shows; {len(report.deleted)} deleted, "
        f"{len(unmatched)} not in Plex"
    )
    logger.info("-" * 60)

    # ── Plex side ─────────────────────────────────────────────────────────
    plex_members = ctx.collection_members(target.collection_name)
    report.collection_count = len(plex_members)

    kodi_keys, plex_keys = set(kodi_members), set(plex_members)
    s_path = state_path(ctx.state_dir, target)
    state = load_state(s_path) if bidirectional else None

    if bidirectional:
        kodi_known = set()
        for key in (state or {}).keys() - kodi_keys:
            info = _show_info(key, ctx, state)
            if find_kodi_show(info["ids"], info["title"], info["year"],
                              ctx.kodi_library, config.title_overrides):
                kodi_known.add(key)
        desired = plan_membership(
            kodi_keys, plex_keys, set(state) if state is not None else None,
            set(ctx.index.by_key), kodi_known,
        )
        if state is None:
            logger.info("First bidirectional run: merging both sides, nothing is removed.")
    else:
        desired = kodi_keys

    def title_of(key: str) -> str:
        show = ctx.index.by_key.get(key) or plex_members.get(key)
        if show is not None:
            return show.title
        return (state or {}).get(key, {}).get("title", key)

    def by_title(keys: set[str]) -> list[str]:
        return sorted(keys, key=lambda key: title_of(key).lower())

    plex_add = by_title({key for key in desired - plex_keys if key in ctx.index.by_key})
    plex_remove = by_title(plex_keys - desired)
    kodi_add = by_title(desired - kodi_keys) if bidirectional else []
    kodi_remove = by_title(kodi_keys - desired) if bidirectional else []
    report.in_sync = len(kodi_keys & plex_keys)

    baseline = len(state) if state else len(kodi_keys | plex_keys)
    for side, count in (("Plex", len(plex_remove)), ("Kodi", len(kodi_remove))):
        if removal_guard_tripped(count, baseline) and not ctx.force:
            raise RuntimeError(
                f"Refusing to remove {count} of {baseline} shows from {side} "
                f"for '{target.label}'. Check both lists, then rerun with --force."
            )

    # ── Apply to Plex ─────────────────────────────────────────────────────
    for key in plex_add:
        show = ctx.index.by_key[key]
        logger.info(f"  Plex + {show.title}", extra={"action": "add"})
        if not config.dry_run:
            show.addCollection(target.collection_name)
        report.plex_added.append(show.title)
    for key in plex_remove:
        show = plex_members[key]
        logger.info(f"  Plex - {show.title}", extra={"action": "remove"})
        if not config.dry_run:
            show.removeCollection(target.collection_name)
        report.plex_removed.append(show.title)

    # ── Apply to Kodi ─────────────────────────────────────────────────────
    kodi_final = set(kodi_keys)
    blocked: set[str] = set()
    if bidirectional and xsp is not None:
        for key in kodi_add:
            info = _show_info(key, ctx, state)
            kodi_show = find_kodi_show(info["ids"], info["title"], info["year"],
                                       ctx.kodi_library, config.title_overrides)
            if kodi_show is None:
                report.not_in_kodi_library.append(info["title"])
                logger.warning(f"  Kodi: '{info['title']}' is not in Kodi's library, "
                               f"cannot add", extra={"action": "skip"})
                continue
            xsp.add_title(kodi_show.title)
            kodi_final.add(key)
            logger.info(f"  Kodi + {kodi_show.title}", extra={"action": "add"})
            report.kodi_added.append(kodi_show.title)

        for key in kodi_remove:
            values = kodi_members[key].rule_values
            # A title value can cover several shows (e.g. remakes share a
            # title); only drop it when every show it covers is unwanted.
            shared = any(
                other in desired and kodi_members[other].rule_values & values
                for other in kodi_members if other != key
            )
            if not values or shared:
                why = "shares its title with a kept show" if shared \
                    else "included by another playlist rule"
                logger.warning(f"  Kodi: cannot remove '{title_of(key)}' ({why})",
                               extra={"action": "skip"})
                report.kodi_blocked.append(title_of(key))
                blocked.add(key)
                continue
            for value in values:
                xsp.remove_title(value)
            kodi_final.discard(key)
            logger.info(f"  Kodi - {title_of(key)}", extra={"action": "remove"})
            report.kodi_removed.append(title_of(key))

        if xsp.changed and not config.dry_run:
            backup = xsp.save(ctx.state_dir / "backups")
            logger.info(f"Updated {xsp.path.name} (backup: {backup.name})")

    if not report.changed:
        logger.info("Already in sync.")

    # ── Remember the agreed membership ────────────────────────────────────
    if bidirectional and not config.dry_run:
        agreed = (desired & kodi_final) | blocked
        save_state(s_path, {key: _show_info(key, ctx, state) for key in agreed})

    return report


def _show_info(key: str, ctx: SyncContext, state: dict[str, dict] | None) -> dict:
    """Title / external IDs / year for a key, from Plex or the saved state."""
    show = ctx.index.by_key.get(key)
    if show is not None:
        return {"key": key, "title": show.title, "year": show.year,
                "ids": sorted(plex_external_ids(show))}
    saved = (state or {}).get(key) or {}
    return {"key": key, "title": saved.get("title", key), "year": saved.get("year"),
            "ids": sorted(saved.get("ids", []))}


# ── Summary ───────────────────────────────────────────────────────────────────

def print_summary(reports: list[SyncReport], logger: logging.Logger, dry_run: bool = False):
    """Print a summary of every sync in this run."""
    logger.info("")
    logger.info("=" * 60)
    logger.info(f"  {'[DRY RUN] ' if dry_run else ''}Sync Summary")
    logger.info("=" * 60)
    for r in reports:
        logger.info(f"  {r.sync} ({r.direction}): {r.outcome}")
        if r.error:
            logger.error(f"    error: {r.error}")
            continue
        logger.info(f"    Playlist: {r.playlist_count}  Collection: {r.collection_count}  "
                    f"In sync: {r.in_sync}")
        for label, key in HISTORY_SECTIONS:
            items = getattr(r, key)
            if items:
                action = {"plex_added": "add", "kodi_added": "add",
                          "plex_removed": "remove", "kodi_removed": "remove"}.get(key, "skip")
                logger.info(f"    {label} ({len(items)}): {', '.join(items)}",
                            extra={"action": action})
    logger.info("=" * 60)


# ── Pushover Notifications ────────────────────────────────────────────────────

PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"


def build_notification(reports: list[SyncReport]) -> str | None:
    """
    Build a Pushover notification message from sync reports.

    Returns None if there are no changes or errors to report.
    """
    blocks = []
    for r in reports:
        if not r.changed and not r.error:
            continue
        lines = [f"{r.sync}:"]
        if r.error:
            lines.append(f"  error: {r.error}")
        for label, key in HISTORY_SECTIONS[:4]:
            lines += [f"  {label} {title}" for title in getattr(r, key)]
        if r.not_in_plex:
            lines.append(f"  Not in Plex: {', '.join(r.not_in_plex)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else None


def send_pushover(
    pushover: "PushoverConfig",
    title: str,
    message: str,
    logger: logging.Logger,
) -> None:
    """Send a Pushover notification using urllib (no extra dependencies)."""
    payload = urllib.parse.urlencode({
        "token": pushover.app_token,
        "user": pushover.user_key,
        "title": title,
        "message": message,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(PUSHOVER_API_URL, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status == 200:
                logger.info("Pushover notification sent successfully")
            else:
                logger.warning(f"Pushover returned status {resp.status}")
    except Exception as e:
        logger.error(f"Failed to send Pushover notification: {e}")


# ── Interactive Override Builder ───────────────────────────────────────────────

def interactive_resolve(
    unmatched_titles: list[str],
    plex_shows: list,
    plex_shows_by_title: dict,
    logger: logging.Logger,
) -> dict[str, str]:
    """
    Interactively prompt the user to map unmatched titles to Plex shows.

    For each unmatched title, shows the top fuzzy candidates and lets the
    user pick one by number, type a custom Plex title, or skip.

    Returns a dict of new title_overrides {kodi_title: plex_title}.
    """
    new_overrides = {}

    print()
    print("=" * 60)
    print("  Interactive Override Builder")
    print("=" * 60)
    print(f"  {len(unmatched_titles)} unmatched title(s) to resolve")
    print("  For each title, pick a number, type a Plex title,")
    print("  press Enter to skip, or type 'q' to stop.")
    print("=" * 60)

    for i, title in enumerate(unmatched_titles, 1):
        print(f"\n  [{i}/{len(unmatched_titles)}] '{title}'")
        print()

        candidates = find_top_candidates(title, plex_shows, max_results=5)
        for idx, (plex_title, score) in enumerate(candidates, 1):
            print(f"    {idx}. {plex_title} ({score}%)")

        print()
        choice = input("  Pick [1-5], type exact Plex title, Enter=skip, q=quit: ").strip()

        if choice.lower() == "q":
            print("  Stopping interactive mode.")
            break
        elif choice == "":
            print("  Skipped.")
            continue
        elif choice.isdigit() and 1 <= int(choice) <= len(candidates):
            plex_title = candidates[int(choice) - 1][0]
            new_overrides[title] = plex_title
            print(f"  \033[92m✓ '{title}' → '{plex_title}'\033[0m")
        else:
            plex_show = plex_shows_by_title.get(choice.lower())
            if plex_show:
                new_overrides[title] = plex_show.title
                print(f"  \033[92m✓ '{title}' → '{plex_show.title}'\033[0m")
            else:
                print(f"  \033[93m⚠ '{choice}' not found in Plex — skipped.\033[0m")

    logger.debug(f"interactive_overrides count={len(new_overrides)}")
    return new_overrides


def save_overrides_to_config(
    config_path: str,
    new_overrides: dict[str, str],
    logger: logging.Logger,
) -> None:
    """Merge new title overrides into the config JSON file and save it."""
    path = Path(config_path)
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    existing = data.get("title_overrides", {})
    existing.update(new_overrides)
    data["title_overrides"] = existing

    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
        f.write("\n")

    logger.info(f"Saved {len(new_overrides)} new override(s) to {config_path}")


# ── Entry Point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Kodi2Plex: sync Kodi Smart Playlists with Plex Collections."
    )
    parser.add_argument(
        "-c", "--config",
        default="config.json",
        help="Path to JSON config file (default: config.json)",
    )
    parser.add_argument(
        "-n", "--collection-name",
        default=None,
        help="Collection name (only with a single configured sync)",
    )
    parser.add_argument(
        "-s", "--sync",
        action="append",
        default=None,
        metavar="NAME",
        help="Only run the sync(s) with this collection or playlist name (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying Plex, Kodi or the state files",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow large removals that the safety guard would otherwise block",
    )
    parser.add_argument(
        "-i", "--interactive",
        action="store_true",
        help="Interactively create title overrides for unmatched shows",
    )
    parser.add_argument(
        "--history",
        nargs="?",
        type=int,
        const=20,
        default=None,
        metavar="N",
        help="Show the last N recorded syncs (default 20) and exit",
    )
    parser.add_argument(
        "--log",
        default=None,
        help="Log file path (overrides config)",
    )
    args = parser.parse_args()

    try:
        config = Config.from_file(args.config)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except (json.JSONDecodeError, TypeError, KeyError) as e:
        print(f"Error reading config: {e}", file=sys.stderr)
        sys.exit(1)

    history_file = Path(config.state_dir or "state") / "history.jsonl"
    if args.history is not None:
        print_history(history_file, args.history)
        return

    if args.collection_name:
        if len(config.syncs) != 1:
            print("Error: --collection-name needs exactly one configured sync",
                  file=sys.stderr)
            sys.exit(1)
        config.syncs[0].collection = args.collection_name
    if args.dry_run:
        config.dry_run = True
    if args.log:
        config.log_file = str(Path(args.log).resolve())

    targets = config.syncs
    if args.sync:
        wanted = {s.casefold() for s in args.sync}
        targets = [t for t in targets
                   if t.label.casefold() in wanted or t.playlist.casefold() in wanted]
        if not targets:
            print(f"Error: no sync named {', '.join(args.sync)}", file=sys.stderr)
            sys.exit(1)

    run_id = uuid.uuid4().hex[:8]
    logger = setup_logging(config.log_file, run_id)
    if config.dry_run:
        logger.info("*** DRY RUN: nothing will be changed ***")

    try:
        ctx = SyncContext(config, logger, args.force, run_id)
    except Exception as e:
        logger.error(f"Error connecting to Plex: {e}")
        logger.debug("Details:", exc_info=True)
        sys.exit(1)

    reports = []
    for target in targets:
        try:
            report = sync_target(target, ctx, args.interactive, args.config)
        except Exception as e:
            logger.error(f"Sync '{target.label}' failed: {e}")
            logger.debug("Details:", exc_info=True)
            report = SyncReport(sync=target.label, playlist=target.playlist,
                                direction=target.direction, outcome="error", error=str(e))
        reports.append(report)
        record = {"ts": utc_now(), "run_id": run_id, "dry_run": config.dry_run,
                  **report.__dict__}
        try:
            append_history(history_file, record)
        except OSError as e:
            logger.warning(f"Could not write history file {history_file}: {e}")

    print_summary(reports, logger, config.dry_run)

    if config.pushover and not config.dry_run:
        message = build_notification(reports)
        if message:
            send_pushover(config.pushover, "Kodi2Plex Sync", message, logger)

    if any(r.outcome == "error" for r in reports):
        sys.exit(1)


if __name__ == "__main__":
    main()
