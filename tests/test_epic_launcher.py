"""Testes da descoberta e do lançamento de jogos da Epic Games.

Todos executáveis no Linux sem a Epic instalada: simulamos os arquivos reais do
Windows (``*.item`` com BOM, ``LauncherInstalled.dat`` com ``InstallationList``,
atalhos ``.url`` e o Registro via mock) em diretórios temporários ou via
``unittest.mock``.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import game_launcher as gl


def _write_item(directory: Path, name: str, payload: dict, *, bom: bool = False) -> Path:
    """Grava um ``*.item`` (opcionalmente com BOM UTF-8) e devolve o caminho."""
    path = directory / f"{name}.item"
    text = json.dumps(payload)
    data = text.encode("utf-8")
    if bom:
        data = "\ufeff".encode("utf-8") + data
    path.write_bytes(data)
    return path


def _patch_sources(testcase, *, items_dirs=(), shortcut_dirs=(), installed_dat=None):
    """Aplica os patches das 3 fontes para isolar a descoberta."""
    if installed_dat is None:
        installed_dat = Path(tempfile.gettempdir()) / "nonexistent_epic.dat"
    testcase.enterContext(patch.object(gl, "_epic_manifests_dirs", return_value=list(items_dirs)))
    testcase.enterContext(patch.object(gl, "_epic_shortcut_dirs", return_value=list(shortcut_dirs)))
    testcase.enterContext(
        patch.object(gl, "_epic_launcher_installed_paths", return_value=[installed_dat])
    )


class ItemReadingTests(unittest.TestCase):
    """Fonte 1: leitura de ``*.item`` (BOM, JSON corrompido)."""

    def test_read_text_utf8sig_strips_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Fortnite.item"
            path.write_bytes("\ufeff".encode("utf-8") + json.dumps({"AppName": "Fortnite"}).encode("utf-8"))
            text = gl._read_text_utf8sig(path)
            self.assertFalse(text.startswith("\ufeff"))
            self.assertEqual(json.loads(text)["AppName"], "Fortnite")

    def test_read_text_utf8sig_without_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Fortnite.item"
            path.write_text(json.dumps({"AppName": "Fortnite"}), encoding="utf-8")
            self.assertEqual(json.loads(gl._read_text_utf8sig(path))["AppName"], "Fortnite")

    def test_item_with_bom_is_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _write_item(directory, "Fortnite", {"AppName": "Fortnite", "DisplayName": "Fortnite"}, bom=True)
            _patch_sources(self, items_dirs=[directory])
            games = gl.discover_epic_games()
            self.assertEqual([g.name for g in games], ["Fortnite"])

    def test_corrupt_item_does_not_break_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "broken.item").write_text("{ this is not json", encoding="utf-8")
            _write_item(directory, "Fortnite", {"AppName": "Fortnite", "DisplayName": "Fortnite"})
            _patch_sources(self, items_dirs=[directory])
            games = gl.discover_epic_games()
            self.assertEqual([g.name for g in games], ["Fortnite"])


class ItemNameNormalizationTests(unittest.TestCase):
    """Fonte 1: nomes com marca registrada casam com o nome falado."""

    def test_trademark_rocket_league_matches(self):
        entry = gl._epic_entry_from_data(
            {"AppName": "Sugar", "DisplayName": "Rocket League®", "MainGameAppName": "Sugar"}
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry.name, "Rocket League®")
        matches = gl._search_entries("rocket league", [entry])
        self.assertEqual(matches[0].name, "Rocket League®")

    def test_trademark_fortnite_matches(self):
        entry = gl._epic_entry_from_data({"AppName": "Fortnite", "DisplayName": "Fortnite™"})
        self.assertEqual(gl._search_entries("fortnite", [entry])[0].name, "Fortnite™")


class ItemFilterTests(unittest.TestCase):
    """Fonte 1: filtros de DLC, instalação incompleta e engines."""

    def test_empty_main_game_app_name_is_accepted(self):
        entry = gl._epic_entry_from_data(
            {"AppName": "Fortnite", "DisplayName": "Fortnite", "MainGameAppName": ""}
        )
        self.assertIsNotNone(entry)

    def test_dlc_is_skipped(self):
        self.assertIsNone(
            gl._epic_entry_from_data({"AppName": "DLC", "DisplayName": "DLC", "MainGameAppName": "Base"})
        )

    def test_incomplete_install_is_skipped(self):
        self.assertIsNone(
            gl._epic_entry_from_data({"AppName": "X", "DisplayName": "X", "bIsIncompleteInstall": True})
        )

    def test_engine_only_category_is_skipped(self):
        self.assertIsNone(
            gl._epic_entry_from_data({"AppName": "UE", "DisplayName": "UE", "AppCategories": ["engines"]})
        )

    def test_game_category_is_kept(self):
        entry = gl._epic_entry_from_data(
            {"AppName": "Fortnite", "DisplayName": "Fortnite", "AppCategories": ["games", "applications"]}
        )
        self.assertIsNotNone(entry)

    def test_display_name_missing_uses_app_name(self):
        entry = gl._epic_entry_from_data({"AppName": "Fortnite"})
        self.assertIsNotNone(entry)
        self.assertEqual(entry.name, "Fortnite")


class LauncherInstalledTests(unittest.TestCase):
    """Fonte 2: ``LauncherInstalled.dat`` (schema real, sem ``DisplayName``)."""

    def test_sugar_resolves_to_rocket_league_with_full_uri(self):
        data = {
            "InstallationList": [
                {
                    "AppName": "Sugar",
                    "InstallLocation": r"C:\Program Files\Epic Games\RocketLeague",
                    "NamespaceId": "9773aa1aa54f4f7b80e44bef04986cea",
                    "ItemId": "9773aa1aa54f4f7b80e44bef04986cea",
                    "ArtifactId": "SugarLive",
                    "AppVersion": "1.0",
                }
            ]
        }
        entries = gl._epic_entries_from_launcher_installed(data)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.name, "Rocket League")
        self.assertIn("%3A", entry.launch_target)
        self.assertIn("?action=launch&silent=true", entry.launch_target)
        self.assertIn("Sugar", entry.aliases)
        self.assertEqual(gl._search_entries("rocket league", entries)[0].name, "Rocket League")

    def test_launcher_installed_file_is_read_with_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            dat = Path(tmp) / "LauncherInstalled.dat"
            dat.write_bytes(
                "\ufeff".encode("utf-8")
                + json.dumps(
                    {"InstallationList": [{"AppName": "Sugar", "InstallLocation": r"D:\Epic Games\RocketLeague"}]}
                ).encode("utf-8")
            )
            _patch_sources(self, installed_dat=dat)
            games = gl.discover_epic_games()
            self.assertEqual([g.name for g in games], ["Rocket League"])

    def test_unknown_game_uses_humanized_install_folder(self):
        data = {"InstallationList": [{"AppName": "OpaqueCodename", "InstallLocation": r"D:\Epic Games\AlanWake2"}]}
        entries = gl._epic_entries_from_launcher_installed(data)
        self.assertEqual(entries[0].name, "Alan Wake2")
        self.assertEqual(gl._search_entries("alan wake 2", entries)[0].name, "Alan Wake2")

    def test_single_word_folder_matches_compact_query(self):
        data = {"InstallationList": [{"AppName": "rocketleague", "InstallLocation": r"D:\Epic\rocketleague"}]}
        entries = gl._epic_entries_from_launcher_installed(data)
        self.assertEqual(entries[0].name, "rocketleague")
        self.assertEqual(gl._search_entries("rocket league", entries)[0].name, "rocketleague")

    def test_flat_dict_schema_is_supported(self):
        data = {"Sugar": {"InstallLocation": r"C:\Epic\RocketLeague", "NamespaceId": "ns", "ItemId": "it"}}
        entries = gl._epic_entries_from_launcher_installed(data)
        self.assertEqual(entries[0].name, "Rocket League")
        self.assertIn("%3A", entries[0].launch_target)

    def test_corrupt_installed_dat_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            dat = Path(tmp) / "LauncherInstalled.dat"
            dat.write_text("{ not json", encoding="utf-8")
            directory = Path(tmp) / "items"
            directory.mkdir()
            _write_item(directory, "Fortnite", {"AppName": "Fortnite", "DisplayName": "Fortnite"})
            _patch_sources(self, items_dirs=[directory], installed_dat=dat)
            games = gl.discover_epic_games()
            self.assertEqual([g.name for g in games], ["Fortnite"])


class UrlShortcutTests(unittest.TestCase):
    """Fonte 3: atalhos ``.url`` (Desktop / OneDrive / Menu Iniciar)."""

    def test_shortcut_is_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            desktop = Path(tmp) / "OneDrive" / "Desktop"
            desktop.mkdir(parents=True)
            (desktop / "Control.url").write_text(
                "[InternetShortcut]\n"
                "URL=com.epicgames.launcher://apps/ns%3Aitem%3AControl?action=launch&silent=true\n",
                encoding="utf-8",
            )
            _patch_sources(self, shortcut_dirs=[desktop])
            games = gl.discover_epic_games()
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0].name, "Control")
            self.assertEqual(games[0].app_id, "Control")
            self.assertIn("%3A", games[0].launch_target)

    def test_shortcut_deduped_with_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            items = directory / "items"
            items.mkdir()
            _write_item(items, "rl", {"AppName": "Sugar", "DisplayName": "Rocket League"})
            desktop = directory / "desktop"
            desktop.mkdir()
            (desktop / "Rocket League.url").write_text(
                "[InternetShortcut]\n"
                "URL=com.epicgames.launcher://apps/ns%3Aitem%3ASugar?action=launch&silent=true\n",
                encoding="utf-8",
            )
            _patch_sources(self, items_dirs=[items], shortcut_dirs=[desktop])
            games = gl.discover_epic_games()
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0].name, "Rocket League")
            # A URI completa do atalho prevalece sobre a simples do .item.
            self.assertIn("%3A", games[0].launch_target)

    def test_non_epic_shortcut_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            desktop = Path(tmp)
            (desktop / "Google.url").write_text(
                "[InternetShortcut]\nURL=https://www.google.com\n", encoding="utf-8"
            )
            _patch_sources(self, shortcut_dirs=[desktop])
            self.assertEqual(gl.discover_epic_games(), [])


class RegistryTests(unittest.TestCase):
    """Fonte 1: ``AppDataPath`` via Registro do Windows (mockado)."""

    def test_app_data_path_includes_manifests(self):
        app_data = r"C:\Users\me\AppData\Local\EpicGamesLauncher\Saved\Data"
        with patch.object(gl.sys, "platform", "win32"), \
                patch.object(gl, "_windows_registry_value", return_value=app_data) as reg:
            dirs = gl._epic_manifests_dirs()
        normalized = [str(d).replace("\\", "/") for d in dirs]
        self.assertTrue(any(s.endswith("Saved/Data/Manifests") for s in normalized))
        self.assertTrue(any(s.endswith("Saved/Data") for s in normalized))
        self.assertTrue(reg.called)

    def test_registry_dirs_empty_on_non_windows(self):
        with patch.object(gl.sys, "platform", "linux"):
            self.assertEqual(gl._epic_registry_manifest_dirs(), [])


class LaunchTests(unittest.TestCase):
    """Lançamento no Windows e re-scan automático do índice."""

    def test_windows_launch_uses_startfile_with_full_uri(self):
        entry = gl.GameEntry(
            name="Rocket League",
            store="epic",
            launch_kind="url",
            launch_target="com.epicgames.launcher://apps/ns%3Aitem%3ASugar?action=launch&silent=true",
            app_id="Sugar",
        )
        with patch.object(gl.sys, "platform", "win32"), \
                patch.object(gl.os, "startfile", create=True) as startfile:
            self.assertTrue(gl.launch_game(entry))
        startfile.assert_called_once_with(entry.launch_target)
        # O sufixo "&silent=true" não pode ter sido truncado.
        self.assertIn("&silent=true", startfile.call_args[0][0])
        self.assertIn("%3A", startfile.call_args[0][0])

    def test_rescan_when_cache_is_empty(self):
        entry = gl.GameEntry(
            name="Rocket League",
            store="epic",
            launch_kind="url",
            launch_target="com.epicgames.launcher://apps/Sugar?action=launch&silent=true",
            app_id="Sugar",
        )
        calls = {"n": 0}

        def fake_get_games(force_refresh=False):
            calls["n"] += 1
            return [] if not force_refresh else [entry]

        with patch.object(gl, "get_games", side_effect=fake_get_games), \
                patch.object(gl, "_open_url", return_value=True):
            ok, message = gl.launch_game_by_name("rocket league")
        self.assertTrue(ok)
        self.assertIn("Rocket League", message)
        self.assertEqual(calls["n"], 2)


class LogSafetyTests(unittest.TestCase):
    """``_safe_log`` não pode quebrar com console ``cp1252`` no Windows."""

    def test_safe_log_survives_cp1252(self):
        class FakeStdout:
            encoding = "cp1252"

            def __init__(self):
                self.chunks = []

            def write(self, text):
                text.encode("cp1252")  # dispara UnicodeEncodeError p/ glifos fora do cp1252
                self.chunks.append(text)
                return len(text)

            def flush(self):
                pass

        fake = FakeStdout()
        with patch.object(gl.sys, "stdout", fake):
            gl._safe_log("Epic: Pokémon™ -> Rocket League")
        self.assertTrue(fake.chunks)
        # A mensagem degradada é gravada e nenhum erro de encoding propaga.
        self.assertTrue(any("Pok" in chunk for chunk in fake.chunks))


class DiscoverySummaryTests(unittest.TestCase):
    """A descoberta loga um resumo claro por fonte."""

    def test_summary_reports_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _write_item(directory, "Fortnite", {"AppName": "Fortnite", "DisplayName": "Fortnite"})
            _patch_sources(self, items_dirs=[directory])
            with patch.object(gl, "_safe_log") as log:
                gl.discover_epic_games()
        messages = [call.args[0] for call in log.call_args_list]
        self.assertTrue(
            any("Epic:" in m and "item=" in m and "dat=" in m and "url=" in m for m in messages)
        )


# --------------------------------------------------------------------------- #
# Fixtures reais do Windows 11 (OneDrive\Desktop do usuário "navij").
# --------------------------------------------------------------------------- #
ASTRONEER_URL = (
    "[{000214A0-0000-0000-C000-000000000046}]\n"
    "Prop3=19,0\n"
    "[InternetShortcut]\n"
    "IDList=\n"
    "URL=steam://rungameid/361420\n"
    "IconFile=C:\\Program Files (x86)\\Steam\\steam.exe\n"
    "IconIndex=0\n"
)
WITCHER_URL = (
    "[{000214A0-0000-0000-C000-000000000046}]\n"
    "Prop3=19,0\n"
    "[InternetShortcut]\n"
    "IDList=\n"
    "URL=steam://rungameid/292030\n"
    "IconFile=C:\\Program Files (x86)\\Steam\\steam.exe\n"
    "IconIndex=0\n"
)
FORTNITE_URL = (
    "[InternetShortcut]\n"
    "URL=com.epicgames.launcher://apps/fn:4fe75bbc5a674f4f9b356b5c90567da5:Fortnite?action=launch\n"
    "IconFile=C:\\Users\\navij\\Epic Games\\Fortnite\\FortniteGame\\Binaries\\Win64\\FortniteBootstrapper.exe\n"
    "IconIndex=0\n"
)
ROCKET_LEAGUE_URL = (
    "[InternetShortcut]\n"
    "URL=com.epicgames.launcher://apps/9773aa1aa54f4f7b80e44bef04986cea:530145df28a24424923f5828cc9031a1:Sugar?action=launch\n"
    "IconFile=C:\\Users\\navij\\Epic Games\\rocketleague\\Binaries\\Win64\\Launcher.exe\n"
    "IconIndex=0\n"
)
FORTNITE_EXACT_URI = "com.epicgames.launcher://apps/fn:4fe75bbc5a674f4f9b356b5c90567da5:Fortnite?action=launch"
ROCKET_LEAGUE_EXACT_URI = (
    "com.epicgames.launcher://apps/9773aa1aa54f4f7b80e44bef04986cea:530145df28a24424923f5828cc9031a1:Sugar?action=launch"
)


class RealDesktopMixedFolderTests(unittest.TestCase):
    """Cenário real do Windows 11: ``OneDrive\\Desktop`` mistura ``.url`` da Steam e da Epic."""

    def _make_desktop(self) -> Path:
        tmp = tempfile.mkdtemp()
        desktop = Path(tmp) / "OneDrive" / "Desktop"
        desktop.mkdir(parents=True)
        (desktop / "ASTRONEER.url").write_text(ASTRONEER_URL, encoding="utf-8")
        (desktop / "The Witcher 3 Wild Hunt — Remastered.url").write_text(WITCHER_URL, encoding="utf-8")
        (desktop / "Fortnite.url").write_text(FORTNITE_URL, encoding="utf-8")
        (desktop / "Rocket League®.url").write_text(ROCKET_LEAGUE_URL, encoding="utf-8")
        return desktop

    def test_mixed_folder_indexes_only_epic_games(self):
        desktop = self._make_desktop()
        _patch_sources(self, shortcut_dirs=[desktop])
        games = gl.discover_epic_games()
        self.assertEqual(len(games), 2)
        names = sorted(game.name for game in games)
        self.assertIn("Fortnite", names)
        self.assertTrue(any(name.startswith("Rocket League") for name in names))

    def test_launch_targets_preserve_exact_uris(self):
        desktop = self._make_desktop()
        _patch_sources(self, shortcut_dirs=[desktop])
        games = gl.discover_epic_games()
        by_name = {game.name: game for game in games}
        self.assertEqual(by_name["Fortnite"].launch_target, FORTNITE_EXACT_URI)
        rocket_league = next(g for g in games if g.name.startswith("Rocket League"))
        self.assertEqual(rocket_league.launch_target, ROCKET_LEAGUE_EXACT_URI)
        # A URI literal com ":" (não "%3A") é preservada integralmente.
        self.assertNotIn("%3A", rocket_league.launch_target)

    def test_search_fortnite_rocket_league_and_codename(self):
        desktop = self._make_desktop()
        _patch_sources(self, shortcut_dirs=[desktop])
        games = gl.discover_epic_games()
        self.assertEqual(gl._search_entries("fortnite", games)[0].name, "Fortnite")
        self.assertTrue(gl._search_entries("rocket league", games)[0].name.startswith("Rocket League"))
        # O codinome "sugar" também deve casar via alias.
        self.assertTrue(gl._search_entries("sugar", games))
        with patch.object(gl, "get_games", return_value=games):
            self.assertEqual(gl.search_games("fortnite")[0].name, "Fortnite")
            self.assertTrue(gl.search_games("rocket league")[0].name.startswith("Rocket League"))

    def test_steam_shortcuts_are_ignored(self):
        desktop = self._make_desktop()
        _patch_sources(self, shortcut_dirs=[desktop])
        games = gl.discover_epic_games()
        self.assertNotIn("ASTRONEER", [game.name for game in games])
        self.assertFalse(any("Witcher" in game.name for game in games))


class ShortcutDirDiscoveryTests(unittest.TestCase):
    """``_epic_shortcut_dirs`` cobre o Registro e não depende de ``HOME`` (ausente no Windows)."""

    def test_registry_desktop_with_onedrive_and_pt_br(self):
        reg_values = {
            ("HKCU", "Desktop"): r"%USERPROFILE%\OneDrive\Área de Trabalho",
            ("HKCU", "Programs"): r"%APPDATA%\Microsoft\Windows\Start Menu\Programs",
        }

        def fake_reg(hive_name, subkey, value_name):
            return reg_values.get((hive_name, value_name), "")

        env = {
            "USERPROFILE": r"C:\Users\navij",
            "APPDATA": r"C:\Users\navij\AppData\Roaming",
        }
        with patch.object(gl.sys, "platform", "win32"), \
                patch.object(gl, "_windows_registry_value", side_effect=fake_reg), \
                patch.dict(gl.os.environ, env, clear=False):
            for key in ("HOME", "OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
                gl.os.environ.pop(key, None)
            dirs = gl._epic_shortcut_dirs()
        normalized = [str(path).replace("\\", "/") for path in dirs]
        # Caminho PT-BR do OneDrive vindo do Registro (fonte autoritativa).
        self.assertTrue(any(s.endswith("OneDrive/Área de Trabalho") for s in normalized))
        # Candidatos derivados de USERPROFILE (cobre Desktop + OneDrive/Desktop).
        self.assertTrue(any(s.endswith("Users/navij/Desktop") for s in normalized))
        self.assertTrue(any(s.endswith("Users/navij/OneDrive/Desktop") for s in normalized))

    def test_no_home_dependency_on_windows(self):
        env = {"USERPROFILE": r"C:\Users\navij"}
        with patch.object(gl.sys, "platform", "win32"), \
                patch.object(gl, "_windows_registry_value", return_value=""), \
                patch.dict(gl.os.environ, env, clear=False):
            gl.os.environ.pop("HOME", None)
            dirs = gl._epic_shortcut_dirs()
        normalized = [str(path).replace("\\", "/") for path in dirs]
        self.assertTrue(any(s.endswith("Users/navij/OneDrive/Desktop") for s in normalized))

    def test_dedupes_case_insensitively(self):
        env = {"USERPROFILE": r"C:\Users\navij", "OneDrive": r"C:\Users\navij\OneDrive"}
        with patch.object(gl.sys, "platform", "win32"), \
                patch.object(gl, "_windows_registry_value", return_value=""), \
                patch.dict(gl.os.environ, env, clear=False):
            dirs = gl._epic_shortcut_dirs()
        keys = [str(path).casefold() for path in dirs]
        self.assertEqual(len(keys), len(set(keys)))


class LauncherInstalledPathsTests(unittest.TestCase):
    """``LauncherInstalled.dat`` é descoberto em instalações por usuário (``%LOCALAPPDATA%``)."""

    def test_local_appdata_candidate_is_included(self):
        env = {"LOCALAPPDATA": r"C:\Users\navij\AppData\Local", "PROGRAMDATA": r"C:\ProgramData"}
        with patch.dict(gl.os.environ, env, clear=False):
            paths = gl._epic_launcher_installed_paths()
        normalized = [str(path).replace("\\", "/") for path in paths]
        self.assertTrue(
            any(s.endswith("Local/Epic Games/Launcher/LauncherInstalled.dat") for s in normalized)
        )
        self.assertTrue(
            any(s.endswith("Local/EpicGamesLauncher/LauncherInstalled.dat") for s in normalized)
        )

    def test_discovers_per_user_dat_when_programdata_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "Local"
            dat = local / "Epic Games" / "Launcher" / "LauncherInstalled.dat"
            dat.parent.mkdir(parents=True)
            dat.write_text(
                json.dumps(
                    {
                        "InstallationList": [
                            {
                                "AppName": "Sugar",
                                "InstallLocation": r"D:\Epic\rocketleague",
                                "NamespaceId": "9773aa1aa54f4f7b80e44bef04986cea",
                                "ItemId": "530145df28a24424923f5828cc9031a1",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "LOCALAPPDATA": str(local),
                "PROGRAMDATA": str(Path(tmp) / "nonexistent_programdata"),
            }
            with patch.dict(gl.os.environ, env, clear=False):
                entries = gl._epic_entries_from_installed_dat()
        self.assertEqual([entry.name for entry in entries], ["Rocket League"])




if __name__ == "__main__":
    unittest.main()
