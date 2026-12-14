from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import game_launcher as gl
from skills.fast_router import FastCommandRouter
from skills.text_normalizer import (
    expand_game_alias,
    is_known_game,
    normalize_game_open_command,
    split_store_query,
)


# Fixtures de jogos usados pelos testes de busca/abertura (sem tocar no disco).
GAMES = [
    gl.GameEntry(name="Hollow Knight", store="steam", launch_kind="url",
                 launch_target="steam://rungameid/367520", app_id="367520"),
    gl.GameEntry(name="Hollow Knight: Silksong", store="steam", launch_kind="url",
                 launch_target="steam://rungameid/1030300", app_id="1030300"),
    gl.GameEntry(name="Valorant", store="riot", launch_kind="command",
                 launch_target="C:/Riot/RiotClientServices.exe",
                 launch_args=("--launch-product=valorant", "--launch-patchline=live"),
                 app_id="valorant"),
    gl.GameEntry(name="League of Legends", store="riot", launch_kind="command",
                 launch_target="C:/Riot/RiotClientServices.exe",
                 launch_args=("--launch-product=league_of_legends", "--launch-patchline=live"),
                 app_id="league_of_legends"),
    gl.GameEntry(name="Fortnite", store="epic", launch_kind="url",
                 launch_target="com.epicgames.launcher://apps/Fortnite?action=launch&silent=true",
                 app_id="Fortnite"),
    gl.GameEntry(name="Disco Elysium", store="heroic", launch_kind="url",
                 launch_target="heroic://launch/legendary/DiscoElysium", app_id="DiscoElysium"),
]


class _FakeOS:
    """Fake de ``OSAdapter`` com busca de jogos controlada (sem disco)."""

    def __init__(self, games=()):
        self.games = list(games)

    def search_games(self, query, store=None):
        return [entry.to_dict() for entry in gl._search_entries(query, self.games, store)]

    def open_url(self, _url):
        return None


class _FakeTools:
    def __init__(self, os_adapter):
        self.calls = []
        self.os = os_adapter

    def execute(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return "ok"


class SteamVdfParserTests(unittest.TestCase):
    def test_parse_vdf_nested_blocks(self):
        data = gl.parse_vdf(
            '"AppState"\n{\n\t"appid"\t\t"1245620"\n\t"name"\t\t"ELDEN RING"\n}\n'
        )
        self.assertEqual(data["AppState"]["appid"], "1245620")
        self.assertEqual(data["AppState"]["name"], "ELDEN RING")

    def test_parse_vdf_modern_libraryfolders(self):
        text = (
            '"libraryfolders"\n{\n'
            '\t"0"\n\t{\n\t\t"path"\t\t"/home/user/.local/share/Steam"\n\t}\n'
            '\t"1"\n\t{\n\t\t"path"\t\t"/mnt/games/SteamLibrary"\n\t}\n}\n'
        )
        paths = gl._steam_library_paths(gl.parse_vdf(text))
        self.assertEqual(paths, ["/home/user/.local/share/Steam", "/mnt/games/SteamLibrary"])

    def test_parse_vdf_legacy_libraryfolders(self):
        text = (
            '"LibraryFolders"\n{\n'
            '\t"TimeNextStatsReport"\t"123"\n'
            '\t"1"\t"/mnt/extra/SteamLibrary"\n}\n'
        )
        paths = gl._steam_library_paths(gl.parse_vdf(text))
        self.assertEqual(paths, ["/mnt/extra/SteamLibrary"])

    def test_steam_entry_skips_proton_and_redistributables(self):
        self.assertIsNone(gl._steam_entry_from_appstate({"appid": "1", "name": "Proton Experimental"}))
        self.assertIsNone(gl._steam_entry_from_appstate({"appid": "2", "name": "Steamworks Common Redistributables"}))
        entry = gl._steam_entry_from_appstate({"appid": "367520", "name": "Hollow Knight"})
        self.assertEqual(entry.launch_target, "steam://rungameid/367520")
        self.assertEqual(entry.store, "steam")

    def test_steam_entry_from_acf_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / "appmanifest_367520.acf"
            acf.write_text(
                '"AppState"\n{\n\t"appid"\t\t"367520"\n\t"name"\t\t"Hollow Knight"\n}\n',
                encoding="utf-8",
            )
            entry = gl._steam_entry_from_path(acf)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.name, "Hollow Knight")
            self.assertEqual(entry.app_id, "367520")

    def test_discover_steam_games_reads_libraries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "steamapps"
            steamapps.mkdir()
            (steamapps / "libraryfolders.vdf").write_text(
                '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"%s"\n\t}\n}\n' % root,
                encoding="utf-8",
            )
            (steamapps / "appmanifest_367520.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"367520"\n\t"name"\t\t"Hollow Knight"\n}\n',
                encoding="utf-8",
            )
            with patch.object(gl, "steam_roots", return_value=[root]):
                games = gl.discover_steam_games()
            self.assertEqual([g.name for g in games], ["Hollow Knight"])

class EpicHeroicRiotParserTests(unittest.TestCase):
    def test_epic_entry_from_data(self):
        entry = gl._epic_entry_from_data(
            {"AppName": "Fortnite", "DisplayName": "Fortnite", "MainGameAppName": "Fortnite"}
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry.store, "epic")
        self.assertIn("com.epicgames.launcher://apps/Fortnite", entry.launch_target)
        self.assertIn("action=launch", entry.launch_target)

    def test_epic_skips_incomplete_and_dlc(self):
        self.assertIsNone(
            gl._epic_entry_from_data({"AppName": "X", "DisplayName": "X", "bIsIncompleteInstall": True})
        )
        self.assertIsNone(gl._epic_entry_from_data(
            {"AppName": "DLC", "DisplayName": "DLC", "MainGameAppName": "Base"}
        ))

    def test_heroic_entries_skip_dlc(self):
        data = {
            "DiscoElysium": {"title": "Disco Elysium", "app_name": "DiscoElysium", "is_dlc": False},
            "DiscoDLC": {"title": "Extra", "app_name": "DiscoDLC", "is_dlc": True},
        }
        entries = gl._heroic_entries_from_data(data)
        self.assertEqual([e.name for e in entries], ["Disco Elysium"])
        self.assertEqual(entries[0].launch_target, "heroic://launch/legendary/DiscoElysium")

    def test_riot_exe_from_installs_with_appended_args(self):
        exe = gl._riot_exe_from_installs(
            {"rc_live": r"C:\Riot Games\Riot Client\RiotClientServices.exe --launch-product=valorant"}
        )
        self.assertEqual(exe, r"C:\Riot Games\Riot Client\RiotClientServices.exe")

    def test_riot_entries_have_expected_products_and_args(self):
        entries = {e.app_id: e for e in gl._riot_entries_from_exe("C:/Riot/RiotClientServices.exe")}
        self.assertEqual(
            entries["valorant"].launch_args,
            ("--launch-product=valorant", "--launch-patchline=live"),
        )
        self.assertEqual(
            entries["league_of_legends"].launch_args,
            ("--launch-product=league_of_legends", "--launch-patchline=live"),
        )
        self.assertEqual(entries["riot_client"].launch_args, ())


class FuzzyMatchingTests(unittest.TestCase):
    def test_alias_expansion(self):
        self.assertEqual(expand_game_alias("lol"), "league of legends")
        self.assertEqual(expand_game_alias("vava"), "valorant")
        self.assertEqual(expand_game_alias("mine"), "minecraft")
        self.assertTrue(is_known_game("valorant"))
        self.assertFalse(is_known_game("planilha de gastos"))

    def test_split_store_query(self):
        self.assertEqual(split_store_query("hollow knight silksong na steam"),
                         ("hollow knight silksong", "steam"))
        self.assertEqual(split_store_query("fortnite no epic games"), ("fortnite", "epic"))
        self.assertEqual(split_store_query("valorant"), ("valorant", None))

    def test_normalize_game_open_command(self):
        self.assertEqual(normalize_game_open_command("abrir lol"), ("league of legends", None))
        self.assertEqual(normalize_game_open_command("abrir hollow knight silksong na steam"),
                         ("hollow knight: silksong", "steam"))
        self.assertIsNone(normalize_game_open_command("bom dia"))

    def test_typo_still_matches_silksong(self):
        matches = gl._search_entries("hollow knight silk song", GAMES)
        self.assertEqual(matches[0].name, "Hollow Knight: Silksong")

    def test_exact_name_wins_over_substring(self):
        matches = gl._search_entries("hollow knight", GAMES)
        self.assertEqual(matches[0].name, "Hollow Knight")

    def test_ambiguity_detected(self):
        games = [
            gl.GameEntry(name="The Witcher 3", store="steam"),
            gl.GameEntry(name="The Witcher 2", store="steam"),
        ]
        best, alternatives = gl._best_match("witcher", games)
        self.assertIsNone(best)
        self.assertEqual(len(alternatives), 2)

    def test_store_filter_restricts_pool(self):
        self.assertEqual([e.name for e in gl._search_entries("fortnite", GAMES, "epic")], ["Fortnite"])
        self.assertEqual(gl._search_entries("valorant", GAMES, "steam"), [])

class LaunchTests(unittest.TestCase):
    def test_launch_url_entry_uses_open_url(self):
        entry = gl.GameEntry(name="Fortnite", store="epic", launch_kind="url",
                             launch_target="com.epicgames.launcher://apps/Fortnite?action=launch")
        with patch.object(gl, "_open_url", return_value=True) as opened:
            self.assertTrue(gl.launch_game(entry))
        opened.assert_called_once_with(entry.launch_target)

    def test_launch_command_entry_uses_run_command(self):
        entry = gl.GameEntry(name="Valorant", store="riot", launch_kind="command",
                             launch_target="C:/Riot/RiotClientServices.exe",
                             launch_args=("--launch-product=valorant",))
        with patch.object(gl, "_run_command", return_value=True) as run:
            self.assertTrue(gl.launch_game(entry))
        run.assert_called_once_with(entry.launch_target, entry.launch_args)

    def test_launch_game_by_name_not_found(self):
        with patch.object(gl, "get_games", return_value=GAMES):
            ok, message = gl.launch_game_by_name("Jogo Inexistente")
        self.assertFalse(ok)
        self.assertIn("Não encontrei", message)

    def test_launch_game_by_name_store_not_found(self):
        with patch.object(gl, "get_games", return_value=GAMES):
            ok, message = gl.launch_game_by_name("Valorant", "steam")
        self.assertFalse(ok)
        self.assertIn("na loja steam", message)

    def test_launch_game_by_name_finds_and_launches(self):
        with patch.object(gl, "get_games", return_value=GAMES), patch.object(gl, "_open_url", return_value=True):
            ok, message = gl.launch_game_by_name("hollow knight silksong")
        self.assertTrue(ok)
        self.assertIn("Silksong", message)

    def test_launch_game_by_name_reports_ambiguity(self):
        games = [
            gl.GameEntry(name="The Witcher 3", store="steam"),
            gl.GameEntry(name="The Witcher 2", store="steam"),
        ]
        with patch.object(gl, "get_games", return_value=games):
            ok, message = gl.launch_game_by_name("witcher")
        self.assertFalse(ok)
        self.assertIn("mais de um", message)

    def test_custom_override_takes_priority(self):
        with patch.object(gl, "_open_url", return_value=True) as opened:
            ok, _message = gl.launch_game_by_name(
                "hollow knight silksong", None,
                {"hollow knight silksong": "steam://rungameid/999"},
            )
        self.assertTrue(ok)
        opened.assert_called_once_with("steam://rungameid/999")

    def test_find_override_ignores_empty_values(self):
        self.assertEqual(gl._find_override("chrome", {"chrome": ""}), "")


class CacheTests(unittest.TestCase):
    def setUp(self):
        gl.reset_cache()

    def tearDown(self):
        gl.reset_cache()

    @staticmethod
    def _counter():
        calls = {"n": 0}

        def fake():
            calls["n"] += 1
            return list(GAMES)

        return calls, fake

    def test_index_is_cached_between_calls(self):
        calls, fake = self._counter()
        with patch.object(gl, "discover_games", side_effect=fake):
            gl.get_games()
            gl.get_games()
        self.assertEqual(calls["n"], 1)

    def test_force_refresh_reindexes(self):
        calls, fake = self._counter()
        with patch.object(gl, "discover_games", side_effect=fake):
            gl.get_games()
            gl.get_games(force_refresh=True)
        self.assertEqual(calls["n"], 2)

    def test_reset_cache_forces_reindex(self):
        calls, fake = self._counter()
        with patch.object(gl, "discover_games", side_effect=fake):
            gl.get_games()
            gl.reset_cache()
            gl.get_games()
        self.assertEqual(calls["n"], 2)


class FastRouterGameTests(unittest.TestCase):
    def _router(self, games=()):
        tools = _FakeTools(_FakeOS(games))
        router = FastCommandRouter(tools, SimpleNamespace(get=lambda _key, default=None: default))
        return router, tools

    def test_store_command_routes_to_open_game(self):
        router, tools = self._router()
        handled, _response, _skip = router.route("abrir hollow knight silksong na steam")
        self.assertTrue(handled)
        self.assertEqual(
            tools.calls[-1],
            ("open_game", {"game_name": "hollow knight: silksong", "store": "steam"}),
        )

    def test_known_game_alias_routes(self):
        router, tools = self._router()
        handled, _response, _skip = router.route("abrir lol")
        self.assertTrue(handled)
        self.assertEqual(tools.calls[-1], ("open_game", {"game_name": "league of legends", "store": ""}))

    def test_installed_game_without_store_routes(self):
        router, tools = self._router(GAMES)
        handled, _response, _skip = router.route("abrir hollow knight silksong")
        self.assertTrue(handled)
        self.assertEqual(tools.calls[-1][0], "open_game")

    def test_unknown_target_is_not_handled(self):
        router, tools = self._router()
        handled, _response, _skip = router.route("abrir meu projeto novo")
        self.assertFalse(handled)
        self.assertEqual(tools.calls, [])


if __name__ == "__main__":
    unittest.main()
