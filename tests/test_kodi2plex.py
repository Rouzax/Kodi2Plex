"""Unit tests for Kodi2Plex logic that needs neither Kodi nor Plex.

Written with unittest so they run without extra packages:
    python -m unittest discover -s tests
(pytest also collects them as-is.)
"""

import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import kodi2plex as k  # noqa: E402

XSP = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\r\n'
    '<smartplaylist type="tvshows">\r\n'
    '    <name>Test</name>\r\n'
    '    <match>one</match>\r\n'
    '    <rule field="path" operator="contains">\r\n'
    '        <value>smb://server/NL/</value>\r\n'
    '    </rule>\r\n'
    '    <rule field="title" operator="is">\r\n'
    '        <value>Arcane</value>\r\n'
    '        <value>Mr. &amp; Mrs. Smith</value>\r\n'
    '        <value>Barry</value>  <!-- Added by QuickList -->\r\n'
    '    </rule>\r\n'
    '    <order direction="ascending">sorttitle</order>\r\n'
    '</smartplaylist>\r\n'
)


class SmartPlaylistFileTests(unittest.TestCase):
    def make(self, text: str = XSP) -> k.SmartPlaylistFile:
        return k.SmartPlaylistFile(Path("Test.xsp"), text)

    def test_reads_only_title_rule_values_unescaped(self):
        self.assertEqual(self.make().title_values(), ["Arcane", "Mr. & Mrs. Smith", "Barry"])

    def test_add_appends_escaped_line_with_crlf_and_keeps_rest(self):
        f = self.make()
        self.assertTrue(f.add_title("Tom & Jerry"))
        self.assertIn(
            "        <value>Tom &amp; Jerry</value>  <!-- Added by Kodi2Plex -->\r\n    </rule>",
            f.text,
        )
        self.assertIn("<value>smb://server/NL/</value>", f.text)
        self.assertFalse(f.add_title("arcane"))  # already present, case-insensitive

    def test_remove_drops_whole_line_including_comment(self):
        f = self.make()
        self.assertEqual(f.remove_title("barry"), 1)
        self.assertNotIn("Barry", f.text)
        self.assertNotIn("QuickList", f.text)
        self.assertEqual(f.title_values(), ["Arcane", "Mr. & Mrs. Smith"])
        self.assertEqual(f.remove_title("Unknown"), 0)

    def test_remove_never_touches_other_rules(self):
        f = self.make()
        self.assertEqual(f.remove_title("smb://server/NL/"), 0)

    def test_requires_title_rule(self):
        with self.assertRaises(ValueError):
            self.make(XSP.replace('field="title"', 'field="genre"'))

    def test_save_backs_up_and_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Test.xsp"
            path.write_bytes(XSP.encode("utf-8"))
            f = k.SmartPlaylistFile.load(path)
            f.add_title("Severance")
            backup = f.save(Path(tmp) / "backups")
            self.assertEqual(backup.read_bytes(), XSP.encode("utf-8"))
            self.assertIn("Severance", path.read_text(encoding="utf-8"))
            self.assertFalse(f.changed)

    def test_save_refuses_broken_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Test.xsp"
            path.write_bytes(XSP.encode("utf-8"))
            f = k.SmartPlaylistFile.load(path)
            f.text = f.text.replace("</smartplaylist>", "")
            with self.assertRaises(Exception):
                f.save(Path(tmp) / "backups")
            self.assertEqual(path.read_bytes(), XSP.encode("utf-8"))


class PlanMembershipTests(unittest.TestCase):
    known = {"a", "b", "c", "d"}

    def plan(self, kodi, plex, state, plex_known=None, kodi_known=None):
        return k.plan_membership(
            set(kodi), set(plex), None if state is None else set(state),
            self.known if plex_known is None else set(plex_known),
            self.known if kodi_known is None else set(kodi_known),
        )

    def test_first_run_is_union(self):
        self.assertEqual(self.plan("ab", "bc", None), {"a", "b", "c"})

    def test_additions_flow_both_ways(self):
        self.assertEqual(self.plan("ab", "ac", "a"), {"a", "b", "c"})

    def test_removal_in_kodi_removes_from_plex(self):
        self.assertEqual(self.plan("a", "ab", "ab"), {"a"})

    def test_removal_in_plex_removes_from_kodi(self):
        self.assertEqual(self.plan("ab", "a", "ab"), {"a"})

    def test_show_vanished_from_plex_is_not_a_removal(self):
        self.assertEqual(self.plan("ab", "a", "ab", plex_known="a"), {"a", "b"})

    def test_show_vanished_from_kodi_is_not_a_removal(self):
        self.assertEqual(self.plan("a", "ab", "ab", kodi_known="a"), {"a", "b"})

    def test_removed_on_both_sides(self):
        self.assertEqual(self.plan("a", "a", "ab"), {"a"})


class GuardTests(unittest.TestCase):
    def test_guard(self):
        self.assertFalse(k.removal_guard_tripped(5, 6))      # small lists: up to 5 ok
        self.assertTrue(k.removal_guard_tripped(6, 10))      # > 5 and > 50%
        self.assertFalse(k.removal_guard_tripped(6, 20))     # > 5 but only 30%


@dataclass
class FakeGuid:
    id: str


@dataclass
class FakeShow:
    title: str
    year: int | None = None
    guid: str = ""
    ratingKey: int = 0
    guids: list = field(default_factory=list)


def show(title, year, *ids):
    return FakeShow(title, year, f"plex://show/{title}{year}", 0, [FakeGuid(i) for i in ids])


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.movies = show("The Movies That Made Us", 2019, "tmdb://1")
        self.duck17 = show("DuckTales (2017)", 2017, "tvdb://330134")
        self.avatar05 = show("Avatar: The Last Airbender", 2005, "tvdb://74852")
        self.avatar24 = show("Avatar: The Last Airbender (2024)", 2024, "tvdb://385925")
        self.index = k.PlexIndex([self.movies, self.duck17, self.avatar05, self.avatar24])

    def match(self, title, year, *ids):
        return self.index.match(k.KodiShow(title, year, 5, "", set(ids)), {}, 80)

    def test_id_match_beats_title(self):
        r = self.match("Avatar: The Last Airbender", 2024, "tvdb://385925")
        self.assertIs(r.plex_show, self.avatar24)
        self.assertEqual(r.method, "id")

    def test_conflicting_id_blocks_fuzzy_false_positive(self):
        r = self.match("The Holiday Movies That Made Us", 2020, "tmdb://114053")
        self.assertFalse(r.matched)

    def test_year_gap_blocks_fuzzy(self):
        self.assertFalse(self.match("DuckTales", 1987).matched)
        self.assertIs(self.match("DuckTales", 2017).plex_show, self.duck17)

    def test_override(self):
        r = self.index.match(k.KodiShow("Duck", None), {"Duck": "DuckTales (2017)"}, 80)
        self.assertEqual(r.method, "override")

    def test_rule_title_exact_normalized(self):
        self.assertIs(self.index.match_rule_title("Movies That Made Us", {}), self.movies)
        self.assertIsNone(self.index.match_rule_title("WondLa", {}))

    def test_find_kodi_show_skips_deleted(self):
        lib = [k.KodiShow("Severance", 2022, 0, "", {"tvdb://1"}),
               k.KodiShow("Severance", 2022, 10, "", {"tvdb://1"})]
        self.assertEqual(k.find_kodi_show(["tvdb://1"], "Severance", 2022, lib, {}).episodes, 10)


class ConfigTests(unittest.TestCase):
    base = {"plex_url": "u", "plex_token": "t", "library_names": "TV"}

    def test_legacy_single_playlist(self):
        c = k.Config.from_dict({**self.base, "collection_name": "Mine",
                                "kodi": {"url": "k", "playlist": "TV Shows"}})
        self.assertEqual(c.library_names, ["TV"])
        self.assertEqual([(s.playlist, s.collection_name, s.direction) for s in c.syncs],
                         [("TV Shows", "Mine", "kodi_to_plex")])

    def test_syncs_list(self):
        c = k.Config.from_dict({**self.base, "kodi": {"url": "k", "playlist_dir": "d"},
                                "syncs": [{"playlist": "A", "direction": "both"},
                                          {"playlist": "B", "collection": "Bee"}]})
        self.assertEqual([s.label for s in c.syncs], ["A", "Bee"])

    def test_both_requires_playlist_dir(self):
        with self.assertRaises(TypeError):
            k.Config.from_dict({**self.base, "kodi": {"url": "k"},
                                "syncs": [{"playlist": "A", "direction": "both"}]})

    def test_relative_paths_follow_config_file(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({**self.base, "log_file": "logs/x.log",
                                        "kodi": {"url": "k", "playlist": "P"}}))
            c = k.Config.from_file(str(path))
            self.assertEqual(Path(c.log_file), Path(tmp).resolve() / "logs" / "x.log")
            self.assertEqual(Path(c.state_dir), Path(tmp).resolve() / "state")

    def test_bad_direction(self):
        with self.assertRaises(TypeError):
            k.Config.from_dict({**self.base, "kodi": {"url": "k"},
                                "syncs": [{"playlist": "A", "direction": "up"}]})


class NotificationTests(unittest.TestCase):
    def test_none_without_changes(self):
        self.assertIsNone(k.build_notification([k.SyncReport("A", "A", "both")]))

    def test_lists_changes(self):
        r = k.SyncReport("Alice", "P", "both", kodi_added=["Maid"])
        self.assertEqual(k.build_notification([r]), "Alice:\n  Kodi + Maid")


if __name__ == "__main__":
    unittest.main()
