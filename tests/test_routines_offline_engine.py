"""Testes da v1.4.0 — rotinas v2 100% offline (schema, URLs, navegador, fuzzy).

Cobre ``skills/routines.py``, ``skills/routine_runner.py``, o roteamento local
do ``FastCommandRouter`` e as novidades do ``core/os_adapter.py``
(``open_urls`` em lote + tabelas de navegadores).

Todos os testes são 100% offline e mockados: nenhum app/navegador real é
aberto (``subprocess.Popen``/``shutil.which`` são sempre patcheados quando
necessário).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import core.os_adapter as os_adapter_module
from core.config_manager import DEFAULT_CONFIG, ConfigManager
from core.os_adapter import OSAdapter
from skills.fast_router import FastCommandRouter
from skills.routine_runner import RoutineRunner
from skills.routines import (
    COMMON_SITES,
    MAX_ROUTINE_APPS,
    MAX_ROUTINE_TABS,
    find_routine,
    is_browser_app,
    match_routine_name,
    normalize_routine_name,
    normalize_routines,
    resolve_tab_url,
)


class _FakeConfig:
    """Config fake mínimo (só ``get``), com rotinas em memória."""

    def __init__(self, routines=None, **extra):
        self.values = {"routines": routines if routines is not None else {}, **extra}

    def get(self, key, default=None):
        return self.values.get(key, default)


class _FakeOS:
    """Dublê do ``OSAdapter``: registra chamadas e simula falhas por nome."""

    def __init__(self, fail_apps=(), fail_browsers=(), fail_open_urls=False,
                 fail_urls=(), has_open_urls=True):
        self.launched: list[str] = []
        self.opened_urls: list[str] = []
        self.url_batches: list[dict] = []
        self._fail_apps = {name.casefold() for name in fail_apps}
        self._fail_browsers = {name.casefold() for name in fail_browsers}
        self._fail_open_urls = fail_open_urls
        self._fail_urls = set(fail_urls)
        if not has_open_urls:
            self.open_urls = None  # type: ignore[assignment]

    def launch_app(self, app_name: str) -> bool:
        self.launched.append(app_name)
        return app_name.casefold() not in self._fail_apps

    def open_url(self, url: str) -> None:
        if url in self._fail_urls:
            raise OSError(f"falha simulada em {url}")
        self.opened_urls.append(url)

    def open_urls(self, urls, browser=None):
        self.url_batches.append({"urls": list(urls), "browser": browser})
        if self._fail_open_urls or str(browser or "").casefold() in self._fail_browsers:
            return False, "sem executável"
        return True, "PATH"


# ---------------------------------------------------------------------------- #
# 1. Schema v2 e limpeza das rotinas legadas
# ---------------------------------------------------------------------------- #
class RoutineSchemaTests(unittest.TestCase):
    def test_default_config_has_no_premade_routines(self):
        self.assertEqual(DEFAULT_CONFIG["routines"], {})

    def test_normalize_drops_legacy_list_routines(self):
        legacy = {
            "modo estudo": [{"action": "open_app", "app_name": "vscode"}],
            "modo foco": [{"action": "start_pomodoro", "focus_minutes": 25}],
        }
        self.assertEqual(normalize_routines(legacy), {})

    def test_normalize_keeps_v2_and_sanitizes(self):
        raw = {
            "Estudo": {
                "apps": ["firefox", "Firefox", " vscode ", ""],
                "tabs": ["netflix", "netflix", " ", "https://github.com/a/b"],
            },
        }
        self.assertEqual(
            normalize_routines(raw),
            {"Estudo": {"apps": ["firefox", "vscode"], "tabs": ["netflix", "https://github.com/a/b"]}},
        )

    def test_normalize_enforces_hard_limits(self):
        raw = {
            "Cheia": {
                "apps": [f"app{i}" for i in range(12)],
                "tabs": [f"site{i}" for i in range(10)],
            },
        }
        result = normalize_routines(raw)["Cheia"]
        self.assertEqual(len(result["apps"]), MAX_ROUTINE_APPS)
        self.assertEqual(len(result["tabs"]), MAX_ROUTINE_TABS)

    def test_normalize_drops_empty_and_case_insensitive_collision(self):
        raw = {
            "Vazia": {"apps": [], "tabs": []},
            "": {"apps": ["firefox"], "tabs": []},
            "Estudo": {"apps": ["firefox"], "tabs": []},
            "estudo": {"apps": ["chrome"], "tabs": []},
        }
        result = normalize_routines(raw)
        self.assertEqual(list(result.keys()), ["Estudo"])
        self.assertEqual(result["Estudo"]["apps"], ["firefox"])

    def test_normalize_routine_name_folds_accents_and_underscores(self):
        self.assertEqual(normalize_routine_name("Modo_Estudo"), "modo estudo")
        self.assertEqual(normalize_routine_name("  Trabalho  Ágil "), "trabalho agil")

    def test_find_routine_is_case_insensitive(self):
        routines = {"Estudo": {"apps": ["firefox"], "tabs": []}}
        self.assertEqual(find_routine(routines, "estudo")[0], "Estudo")
        self.assertIsNone(find_routine(routines, "jogo"))

    def test_config_manager_drops_legacy_and_premade_on_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps({"routines": {"modo estudo": [{"action": "open_app"}]}}),
                encoding="utf-8",
            )
            cfg = ConfigManager(str(path))
            self.assertEqual(cfg.get("routines"), {})
            # Não grava em disco durante load(): o arquivo segue como estava.
            self.assertIn("modo estudo", path.read_text(encoding="utf-8"))

    def test_config_manager_keeps_valid_v2_routines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps({"routines": {"Trabalho": {"apps": ["firefox"], "tabs": ["github"]}}}),
                encoding="utf-8",
            )
            cfg = ConfigManager(str(path))
            self.assertEqual(
                cfg.get("routines"),
                {"Trabalho": {"apps": ["firefox"], "tabs": ["github"]}},
            )


# ---------------------------------------------------------------------------- #
# 2. Resolução de abas (nome simples x URL completa) e navegadores
# ---------------------------------------------------------------------------- #
class TabUrlResolutionTests(unittest.TestCase):
    def test_simple_site_name_opens_home(self):
        self.assertEqual(resolve_tab_url("netflix"), "https://www.netflix.com")
        self.assertEqual(resolve_tab_url("youtube"), COMMON_SITES["youtube"])
        # "chat gpt" (com espaço) resolve para o slug sem espaço do mapa.
        self.assertEqual(resolve_tab_url("chat gpt"), "https://chatgpt.com")

    def test_full_url_is_returned_untouched(self):
        url = "https://github.com/kaizen/BackSeatAI/blob/main/README.md?plain=1#L10"
        self.assertEqual(resolve_tab_url(url), url)
        self.assertEqual(resolve_tab_url("http://example.com/a"), "http://example.com/a")

    def test_url_with_path_is_never_forced_to_home(self):
        self.assertEqual(resolve_tab_url("netflix.com/browse"), "https://netflix.com/browse")
        self.assertEqual(resolve_tab_url("docs.python.org/3/"), "https://docs.python.org/3/")

    def test_protocol_relative_gets_https(self):
        self.assertEqual(resolve_tab_url("//example.com/x"), "https://example.com/x")

    def test_localhost_gets_http(self):
        self.assertEqual(resolve_tab_url("localhost:3000"), "http://localhost:3000")
        self.assertEqual(resolve_tab_url("localhost"), "http://localhost")
        self.assertEqual(resolve_tab_url("127.0.0.1:8000/api"), "http://127.0.0.1:8000/api")

    def test_non_http_schemes_are_rejected(self):
        for entry in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,<h1>x</h1>",
            "ftp://ftp.example.com/file",
        ):
            with self.subTest(entry=entry):
                self.assertIsNone(resolve_tab_url(entry))

    def test_empty_and_blank_return_none(self):
        self.assertIsNone(resolve_tab_url(""))
        self.assertIsNone(resolve_tab_url("   "))

    def test_unknown_plain_name_falls_back_to_com(self):
        self.assertEqual(resolve_tab_url("meusiteincrivel"), "https://www.meusiteincrivel.com")

    def test_popular_v115_shortcuts_resolve_to_correct_hosts(self):
        """Catálogo ampliado: sites populares que antes caíam em ``www.<slug>.com``."""
        expected = {
            "gemini": "https://gemini.google.com",
            "Gemini": "https://gemini.google.com",
            "claude": "https://claude.ai",
            "calendar": "https://calendar.google.com",
            "google calendar": "https://calendar.google.com",
            "agenda": "https://calendar.google.com",
            "meet": "https://meet.google.com",
            "google meet": "https://meet.google.com",
            "docs": "https://docs.google.com",
            "google docs": "https://docs.google.com",
            "sheets": "https://sheets.google.com",
            "google sheets": "https://sheets.google.com",
            "planilhas": "https://sheets.google.com",
            "stackoverflow": "https://stackoverflow.com",
            "stack overflow": "https://stackoverflow.com",
            "notion": "https://www.notion.so",
            "trello": "https://trello.com",
            "figma": "https://www.figma.com",
            "canva": "https://www.canva.com",
        }
        for entry, url in expected.items():
            with self.subTest(entry=entry):
                self.assertEqual(resolve_tab_url(entry), url)


class BrowserDetectionTests(unittest.TestCase):
    def test_recognizes_browser_names_and_aliases(self):
        for name in (
            "chrome", "Google Chrome", "chromium", "firefox", "edge", "microsoft edge",
            "msedge", "brave", "brave-browser", "opera", "vivaldi",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_browser_app(name))

    def test_recognizes_flatpak_ids_and_commands(self):
        for name in (
            "com.google.Chrome", "org.mozilla.firefox", "com.brave.Browser",
            "com.microsoft.Edge", "com.opera.opera", "com.vivaldi.Vivaldi",
            "flatpak run com.google.Chrome",
            "/usr/bin/flatpak run org.mozilla.firefox",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_browser_app(name))

    def test_recognizes_full_paths(self):
        for path in (
            "/usr/bin/brave-browser",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            "/var/lib/flatpak/exports/share/applications/com.google.Chrome.desktop",
        ):
            with self.subTest(path=path):
                self.assertTrue(is_browser_app(path))

    def test_non_browsers_are_rejected(self):
        for name in ("vscode", "spotify", "dbeaver", "code", "", "notes"):
            with self.subTest(name=name):
                self.assertFalse(is_browser_app(name))


# ---------------------------------------------------------------------------- #
# 3. Matcher offline (fuzzy seguro x falsos positivos)
# ---------------------------------------------------------------------------- #
class RoutineMatcherTests(unittest.TestCase):
    NAMES = ["modo estudo", "modo foco", "Trabalho", "Jogo"]

    def test_natural_variations_and_stt_typos_match(self):
        cases = {
            "modo estudo": "modo estudo",
            "ativa o modo estudo": "modo estudo",
            "modo studo": "modo estudo",
            "Eu quero que você ative o modo estudo": "modo estudo",
            "inicia rotina trabalho": "Trabalho",
            "rodar trabalho": "Trabalho",
            "modo trabaho": "Trabalho",
            "abre meu modo jogo": "Jogo",
            "coloca no modo jogo": "Jogo",
        }
        for utterance, expected in cases.items():
            with self.subTest(utterance=utterance):
                self.assertEqual(match_routine_name(utterance, self.NAMES), expected)

    def test_bare_single_token_name_matches_exactly(self):
        self.assertEqual(match_routine_name("estudo", ["Estudo"]), "Estudo")
        self.assertEqual(match_routine_name("trabalho", ["Trabalho"]), "Trabalho")

    def test_common_commands_and_questions_never_trigger_routines(self):
        for utterance in (
            "qual a capital do japao",
            "o que e uma funcao em python",
            "como funciona o pomodoro",
            "me conta uma piada",
            "abrir youtube",
            "diminua o volume",
            "desligue o computador",
            "fecha o jogo",
            "fala sobre trabalho",
            "toca uma musica",
        ):
            with self.subTest(utterance=utterance):
                self.assertIsNone(match_routine_name(utterance, self.NAMES))

    def test_single_token_fuzzy_without_marker_is_rejected(self):
        # "trabalhando" (0.84) x "trabalho": sem marcador e 1 token -> não casa.
        self.assertIsNone(match_routine_name("trabalhando", ["Trabalho"]))
        # "modo joguinhos" (0.61) x "jogo": abaixo do threshold.
        self.assertIsNone(match_routine_name("modo joguinhos", ["Jogo"]))

    def test_ambiguous_names_do_not_match(self):
        # "modo focu" empata (0.889) entre "modo foco" e "modo foca": sem margem.
        self.assertIsNone(match_routine_name("modo focu", ["modo foco", "modo foca"]))

    def test_interrogative_guard_blocks_exact_name(self):
        self.assertIsNone(match_routine_name("qual a capital do japao", ["Japão"]))

    def test_marker_is_not_stripped_from_routine_names(self):
        # Regressão: "modo" NÃO pode entrar no prefixo conversacional, senão
        # "ativa o modo estudo" deixaria de casar com a rotina "modo estudo".
        self.assertEqual(match_routine_name("ativa o modo estudo", ["modo estudo"]), "modo estudo")


class FastRouterOfflineRoutineTests(unittest.TestCase):
    """Integração: rota local -> ``run_routine`` (sem Gemini) e sem falsos positivos."""

    def _router(self, routines):
        tools = _FakeRouterTools()
        return FastCommandRouter(tools, _FakeConfig(routines)), tools

    def test_voice_command_routes_to_run_routine(self):
        router, tools = self._router({"Estudo": {"apps": ["firefox"], "tabs": ["netflix"]}})
        handled, _response, _skip = router.route("ativa o modo estudo")
        self.assertTrue(handled)
        self.assertEqual(tools.calls[-1], ("run_routine", {"routine_name": "Estudo"}))

    def test_open_app_still_wins_over_routines(self):
        router, tools = self._router({"Estudo": {"apps": ["firefox"], "tabs": []}})
        router.route("abrir vscode")
        self.assertEqual(tools.calls[-1][0], "open_application")

    def test_common_site_still_wins_over_routines(self):
        router, tools = self._router({"Youtube": {"apps": [], "tabs": ["youtube"]}})
        handled, _response, _skip = router.route("abrir youtube")
        self.assertTrue(handled)
        self.assertEqual(tools.os.opened, ["https://www.youtube.com"])
        self.assertFalse(any(call[0] == "run_routine" for call in tools.calls))


class _FakeRouterOS:
    """Só o necessário para ``FastCommandRouter`` (navegação/sites)."""

    def __init__(self):
        self.opened: list[str] = []

    def open_url(self, url: str) -> None:
        self.opened.append(url)

    def _discovered_app_names(self):
        return []


class _FakeRouterTools:
    def __init__(self):
        self.calls = []
        self.os = _FakeRouterOS()

    def execute(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return "ok"


# ---------------------------------------------------------------------------- #
# 4. RoutineRunner: 1º navegador, lote de abas, tolerância a falhas
# ---------------------------------------------------------------------------- #
class RoutineRunnerTests(unittest.TestCase):
    def _runner(self, routines, **os_kwargs):
        sleeps: list[float] = []
        fake_os = _FakeOS(**os_kwargs)
        runner = RoutineRunner(
            _FakeConfig(routines),
            fake_os,
            sleep=lambda seconds: sleeps.append(seconds),
        )
        return runner, fake_os, sleeps

    def test_first_browser_receives_all_tabs_in_one_batch(self):
        routines = {
            "Estudo": {
                "apps": ["firefox", "vscode"],
                "tabs": ["netflix", "https://github.com/a/b"],
            },
        }
        runner, fake_os, sleeps = self._runner(routines)
        report = runner.run("Estudo")

        self.assertEqual(
            fake_os.url_batches,
            [{
                "urls": ["https://www.netflix.com", "https://github.com/a/b"],
                "browser": "firefox",
            }],
        )
        # O 1º navegador NÃO é lançado em separado (sobe junto com o lote).
        self.assertEqual(fake_os.launched, ["vscode"])
        self.assertEqual(fake_os.opened_urls, [])
        self.assertEqual(sleeps, [])
        self.assertIn("Rotina Estudo ativada.", report)

    def test_only_first_browser_hosts_tabs_others_are_launched(self):
        routines = {
            "Trabalho": {
                "apps": ["brave", "chrome", "dbeaver"],
                "tabs": ["github"],
            },
        }
        runner, fake_os, _sleeps = self._runner(routines)
        runner.run("Trabalho")

        self.assertEqual(fake_os.url_batches[0]["browser"], "brave")
        self.assertEqual(fake_os.launched, ["chrome", "dbeaver"])

    def test_falls_back_to_next_browser_when_first_has_no_executable(self):
        routines = {
            "Jogo": {"apps": ["firefox", "chrome"], "tabs": ["netflix"]},
        }
        runner, fake_os, _sleeps = self._runner(routines, fail_browsers=("firefox",))
        report = runner.run("Jogo")

        self.assertEqual([b["browser"] for b in fake_os.url_batches], ["firefox", "chrome"])
        self.assertEqual(fake_os.launched, [])
        self.assertIn("Não encontrei: firefox", report)

    def test_default_browser_fallback_opens_tab_by_tab_with_pacing(self):
        routines = {
            "Estudo": {"apps": ["firefox", "vscode"], "tabs": ["netflix", "github", "youtube"]},
        }
        runner, fake_os, sleeps = self._runner(routines, fail_open_urls=True)
        report = runner.run("Estudo")

        self.assertEqual(
            fake_os.opened_urls,
            ["https://www.netflix.com", "https://github.com", "https://www.youtube.com"],
        )
        self.assertEqual(len(sleeps), 2)  # pacing só ENTRE as abas
        self.assertTrue(all(round(value, 2) == 0.15 for value in sleeps))
        self.assertEqual(fake_os.launched, ["vscode"])
        self.assertIn("Não encontrei: firefox", report)
        self.assertIn("Rotina Estudo ativada.", report)

    def test_no_browser_in_apps_uses_default_browser(self):
        routines = {"Somente Apps": {"apps": ["vscode"], "tabs": ["docs.python.org/3/"]}}
        runner, fake_os, _sleeps = self._runner(routines)
        runner.run("Somente Apps")

        self.assertEqual(fake_os.url_batches, [])
        self.assertEqual(fake_os.opened_urls, ["https://docs.python.org/3/"])
        self.assertEqual(fake_os.launched, ["vscode"])

    def test_missing_app_does_not_break_rest_of_routine(self):
        routines = {"Estudo": {"apps": ["firefox", "dbeaver", "vscode"], "tabs": []}}
        runner, fake_os, _sleeps = self._runner(routines, fail_apps=("dbeaver",))
        report = runner.run("Estudo")

        self.assertEqual(fake_os.launched, ["firefox", "dbeaver", "vscode"])
        self.assertIn("Rotina Estudo ativada.", report)
        self.assertIn("Não encontrei: dbeaver", report)

    def test_invalid_tab_is_reported_and_does_not_abort(self):
        routines = {"Estudo": {"apps": [], "tabs": ["javascript:alert(1)", "netflix"]}}
        runner, fake_os, _sleeps = self._runner(routines)
        report = runner.run("Estudo")

        self.assertEqual(fake_os.opened_urls, ["https://www.netflix.com"])
        self.assertIn("1 aba não abriu", report)

    def test_unknown_routine_reports_not_found(self):
        runner, fake_os, _sleeps = self._runner({"Estudo": {"apps": ["firefox"], "tabs": []}})
        report = runner.run("Inexistente")

        self.assertEqual(report, "Rotina 'Inexistente' não encontrada.")
        self.assertEqual(fake_os.launched, [])

    def test_legacy_routine_is_not_executed(self):
        runner, fake_os, _sleeps = self._runner(
            {"modo estudo": [{"action": "open_app", "app_name": "vscode"}]}
        )
        report = runner.run("modo estudo")

        self.assertIn("não encontrada", report)
        self.assertEqual(fake_os.launched, [])

    def test_lookup_is_case_insensitive(self):
        routines = {"Estudo": {"apps": ["firefox"], "tabs": []}}
        runner, fake_os, _sleeps = self._runner(routines)
        runner.run("estudo")
        self.assertEqual(fake_os.launched, ["firefox"])

    def test_legacy_os_adapter_without_open_urls_still_opens_tabs(self):
        routines = {"Estudo": {"apps": ["firefox"], "tabs": ["netflix"]}}
        runner, fake_os, _sleeps = self._runner(routines, has_open_urls=False)
        report = runner.run("Estudo")

        self.assertEqual(fake_os.url_batches, [])
        self.assertEqual(fake_os.opened_urls, ["https://www.netflix.com"])
        # Sem ``open_urls`` o navegador é iniciado como app (não é "culpado").
        self.assertEqual(fake_os.launched, ["firefox"])
        self.assertIn("Rotina Estudo ativada.", report)
        self.assertNotIn("Não encontrei", report)


# ---------------------------------------------------------------------------- #
# 5. OSAdapter: navegadores extras + open_urls em lote (sem .lnk/cmd)
# ---------------------------------------------------------------------------- #
@contextlib.contextmanager
def _fake_platform(name: str):
    """Fixa ``sys.platform`` apenas durante o bloco (restaura no fim).

    Os testes de ``OSAdapter`` precisam rodar os DOIS ramos (Linux e Windows)
    de forma determinística, independentemente do runner de CI. Em ``win32``
    também cria ``subprocess.DETACHED_PROCESS``/``CREATE_NEW_PROCESS_GROUP``
    (constantes que não existem no Linux) para ``_detached_kwargs`` funcionar —
    ``subprocess.Popen`` é sempre mockado nesses blocos.
    """
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(os_adapter_module.sys, "platform", name))
        if name == "win32":
            stack.enter_context(
                patch.object(subprocess, "DETACHED_PROCESS", 0x00000008, create=True)
            )
            stack.enter_context(
                patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True)
            )
        yield


@contextlib.contextmanager
def _isolated_windows_env(tmp_dir: str, which=None):
    """Ambiente Windows isolado: sem atalhos, Registro, jogos ou binários reais.

    Aponta ``APPDATA``/``ProgramData``/``LOCALAPPDATA``/``ProgramFiles`` para um
    diretório temporário vazio (Start Menu e ``_windows_app_paths``), substitui
    ``shutil.which`` e **zera** as fontes que leem o host real: o Registro do
    Windows (``winreg`` — ``App Paths``/``Uninstall``) e o índice de jogos do
    ``GameLauncher``. Sem isso, um runner ``windows-latest`` com Chrome/Edge
    instalados devolveria ``method="registry"`` e jogos reais vazariam para o
    ``resolve_app_command``/índice do teste.
    """
    env = {
        "APPDATA": tmp_dir,
        "ProgramData": tmp_dir,
        "LOCALAPPDATA": tmp_dir,
        "ProgramFiles": tmp_dir,
        "ProgramFiles(x86)": tmp_dir,
    }
    with _fake_platform("win32"), patch.dict(os.environ, env):
        with patch("core.os_adapter.shutil.which", side_effect=which or (lambda _name: None)), \
                patch.object(OSAdapter, "_windows_app_path_records", return_value=[]), \
                patch.object(OSAdapter, "_windows_uninstall_records", return_value=[]), \
                patch.object(OSAdapter, "_installed_game_names", staticmethod(lambda: [])):
            yield


def _which_absolute_only(name):
    """``shutil.which`` falso: aceita apenas caminhos POSIX absolutos."""
    return name if str(name).startswith("/") else None


class OSAdapterBrowserTests(unittest.TestCase):
    @staticmethod
    def _adapter():
        with patch("core.os_adapter.Controller", MagicMock()):
            return OSAdapter(_FakeConfig({}, apps={}))

    def test_linux_candidates_cover_edge_brave_opera_vivaldi(self):
        executables, flatpaks = OSAdapter._app_candidates("brave")
        self.assertIn("brave-browser", executables)
        self.assertIn("com.brave.Browser", flatpaks)
        edge_exec, edge_flatpak = OSAdapter._app_candidates("edge")
        self.assertIn("microsoft-edge", edge_exec)
        self.assertIn("com.microsoft.Edge", edge_flatpak)
        self.assertIn("opera", OSAdapter._app_candidates("opera")[0])
        self.assertIn("vivaldi", OSAdapter._app_candidates("vivaldi")[0])

    def test_windows_app_paths_table_finds_new_browsers(self):
        """Tabela de ``.exe`` do Windows validada em árvore temporária (sem FS real)."""
        adapter = self._adapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = {
                "chrome": Path("Google/Chrome/Application/chrome.exe"),
                "edge": Path("Microsoft/Edge/Application/msedge.exe"),
                "brave": Path("BraveSoftware/Brave-Browser/Application/brave.exe"),
                "opera": Path("Opera/opera.exe"),
                "vivaldi": Path("Vivaldi/Application/vivaldi.exe"),
            }
            for relative in expected.values():
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("", encoding="utf-8")
            env = {"ProgramFiles": tmp, "ProgramFiles(x86)": tmp, "LOCALAPPDATA": tmp}
            with patch.dict(os.environ, env):
                for key, relative in expected.items():
                    with self.subTest(key=key):
                        found = [Path(item).name.casefold() for item in adapter._windows_app_paths(key)]
                        self.assertIn(relative.name.casefold(), found)
                # Chave sem executável no diretório continua vazia (sem vazamento).
                self.assertEqual(adapter._windows_app_paths("firefox"), [])

    def test_linux_resolve_app_command_uses_candidate_binary(self):
        """Ramo Linux: ``brave`` resolve pelo binário real do ``PATH``."""
        adapter = self._adapter()

        def fake_which(name):
            if name in {"brave-browser", "/usr/bin/brave-browser"}:
                return "/usr/bin/brave-browser"
            return None

        with _fake_platform("linux"), \
                patch("core.os_adapter.shutil.which", side_effect=fake_which), \
                patch.object(OSAdapter, "_desktop_entries", staticmethod(lambda: [])):
            argv, method = adapter.resolve_app_command("brave")
        self.assertEqual(argv, ["/usr/bin/brave-browser"])
        self.assertEqual(method, "PATH")

    def test_linux_open_urls_batches_all_urls_in_one_process(self):
        """Ramo Linux: 1 ``Popen`` com todas as URLs + ``start_new_session``."""
        adapter = self._adapter()
        urls = ["https://www.netflix.com", "https://github.com/a/b"]
        with _fake_platform("linux"), patch("core.os_adapter.shutil.which",
                                            side_effect=_which_absolute_only), patch.object(
            OSAdapter,
            "resolve_app_command",
            return_value=(["/usr/bin/firefox"], "PATH"),
        ), patch("core.os_adapter.subprocess.Popen") as popen:
            ok, detail = adapter.open_urls(urls, browser="firefox")

        self.assertTrue(ok)
        self.assertEqual(detail, "PATH")
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertEqual(argv, ["/usr/bin/firefox", *urls])
        kwargs = popen.call_args.kwargs
        self.assertTrue(kwargs["close_fds"])
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("creationflags", kwargs)

    def test_linux_open_urls_accepts_flatpak_run(self):
        adapter = self._adapter()
        with _fake_platform("linux"), patch.object(
            OSAdapter,
            "resolve_app_command",
            return_value=(["flatpak", "run", "com.google.Chrome"], "Flatpak"),
        ), patch("core.os_adapter.subprocess.Popen") as popen:
            ok, detail = adapter.open_urls(["https://a.com"], browser="chrome")
        self.assertTrue(ok)
        self.assertEqual(detail, "Flatpak")
        self.assertEqual(
            popen.call_args.args[0],
            ["flatpak", "run", "com.google.Chrome", "https://a.com"],
        )

    def test_windows_open_urls_uses_installed_exe(self):
        """Ramo Windows: ``_windows_app_paths`` -> ``detail == "installation"``."""
        adapter = self._adapter()
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "Chrome" / "Application" / "chrome.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("", encoding="utf-8")
            with _isolated_windows_env(tmp), \
                    patch.object(OSAdapter, "_windows_app_paths", return_value=[str(exe)]), \
                    patch("core.os_adapter.subprocess.Popen") as popen:
                ok, detail = adapter.open_urls(["https://a.com"], browser="chrome")
        self.assertTrue(ok)
        self.assertEqual(detail, "installation")
        self.assertEqual(popen.call_args.args[0], [str(exe), "https://a.com"])
        kwargs = popen.call_args.kwargs
        self.assertIn("creationflags", kwargs)
        self.assertTrue(kwargs["close_fds"])
        self.assertNotIn("start_new_session", kwargs)

    def test_windows_edge_and_brave_resolve_via_path_when_not_installed(self):
        """Ramo Windows: sem instalação, resolve ``msedge.exe``/``brave.exe`` no PATH."""
        expected = {"edge": r"C:\Tools\msedge.exe", "brave": r"C:\Tools\brave.exe"}
        which_map = {"msedge.exe": expected["edge"], "brave.exe": expected["brave"]}

        def fake_which(name):
            return which_map.get(name)

        with tempfile.TemporaryDirectory() as tmp:
            for browser, executable in expected.items():
                with self.subTest(browser=browser):
                    adapter = self._adapter()
                    with _isolated_windows_env(tmp, which=fake_which), \
                            patch.object(OSAdapter, "_windows_app_paths", return_value=[]), \
                            patch("core.os_adapter.subprocess.Popen") as popen:
                        ok, detail = adapter.open_urls(["https://a.com"], browser=browser)
                    self.assertTrue(ok)
                    self.assertEqual(detail, "PATH")
                    self.assertEqual(popen.call_args.args[0], [executable, "https://a.com"])

    def test_windows_open_urls_refuses_shortcut_lnk(self):
        """Ramo Windows: atalho ``.lnk`` é rejeitado (nunca recebe URLs)."""
        adapter = self._adapter()
        with tempfile.TemporaryDirectory() as tmp:
            with _isolated_windows_env(tmp), patch.object(
                OSAdapter,
                "resolve_app_command",
                return_value=([r"C:\Users\me\Start Menu\Chrome.lnk"], "start-menu"),
            ), patch.object(OSAdapter, "_windows_app_paths", return_value=[]), \
                    patch("core.os_adapter.subprocess.Popen") as popen:
                ok, detail = adapter.open_urls(["https://a.com"], browser="chrome")
        self.assertFalse(ok)
        self.assertIn("navegador", detail)
        self.assertNotIn("https://a.com", detail)
        popen.assert_not_called()

    def test_linux_open_urls_returns_false_on_popen_error(self):
        adapter = self._adapter()
        with _fake_platform("linux"), patch("core.os_adapter.shutil.which",
                                            side_effect=_which_absolute_only), patch.object(
            OSAdapter,
            "resolve_app_command",
            return_value=(["/usr/bin/firefox"], "PATH"),
        ), patch("core.os_adapter.subprocess.Popen", side_effect=OSError("boom")):
            ok, detail = adapter.open_urls(["https://a.com"], browser="firefox")
        self.assertFalse(ok)
        self.assertIn("boom", detail)

    def test_open_urls_without_urls_is_noop(self):
        adapter = self._adapter()
        with patch("core.os_adapter.subprocess.Popen") as popen:
            self.assertEqual(adapter.open_urls([], browser="firefox"), (True, ""))
        popen.assert_not_called()

    def test_linux_open_url_keeps_xdg_open(self):
        """``open_url`` segue intacto: ``xdg-open`` + ``start_new_session``."""
        adapter = self._adapter()
        with _fake_platform("linux"), patch("core.os_adapter.subprocess.Popen") as popen:
            adapter.open_url("https://example.com")
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], ["xdg-open", "https://example.com"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])





