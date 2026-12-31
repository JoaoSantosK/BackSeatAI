"""Round-trip de descoberta -> execução de apps (hotfix v1.4.1).

100% offline: nenhum processo real é criado (``subprocess.Popen`` e
``os.startfile`` sempre mockados) e o sistema de arquivos usado é temporário.

Cobre:
* Linux: ``.desktop`` com ``Name`` + ``Name[pt_BR]``, ``Exec=env ...``,
  Flatpak (``/usr/bin/flatpak run ... @@u %U @@``), stems com pontuação
  (``org.gnome.Terminal``, ``transmission-gtk``, ``Date & Time``), descarte de
  ``NoDisplay``/``Hidden``/``Terminal=true``/``TryExec`` inválido;
* Windows: Menu Iniciar (``.lnk`` + ``.url`` com filtro de ruído), ``winreg``
  mockado (``App Paths`` + ``Uninstall`` com parser estrito de ``DisplayIcon``),
  performance de ``_windows_app_paths`` (sem ``rglob`` para chave desconhecida);
* jogos (``Fortnite``) via ``GameLauncher`` dentro de ``RoutineRunner``;
* ``open_urls`` com falha imediata (``returncode != 0``) e processo vivo;
* UI: dedupe de sugestões e ``_routine_app_suggestions`` sem varredura síncrona.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core import os_adapter as os_adapter_module
from core.os_adapter import OSAdapter, _clean_subprocess_env, _normalize_env_path
from skills.routine_runner import RoutineRunner
from ui.routine_dialog import RoutineEditorDialog
from ui.settings_dialog import SettingsDialog


class _FakeConfig:
    def __init__(self, values=None):
        self.values = values or {}

    def get(self, key, default=None):
        return self.values.get(key, default)


def _adapter(config=None):
    """``OSAdapter`` sem ``pynput`` (nenhum dispositivo de entrada é tocado)."""
    with patch("core.os_adapter.Controller", MagicMock()):
        return OSAdapter(config or _FakeConfig())


@contextlib.contextmanager
def _platform(name: str):
    """Fixa ``sys.platform`` durante o bloco (restaura no fim)."""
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


_LINUX_BINARIES = frozenset({
    "/usr/bin/fake-editor",
    "/usr/bin/gnome-terminal",
    "/usr/bin/file-roller",
    "/usr/bin/transmission-gtk",
    "/usr/bin/cinnamon-settings",
    "/usr/bin/code",
    "/usr/bin/flatpak",
    "/usr/bin/vim",
})


def _fake_which(name):
    text = str(name)
    return text if text in _LINUX_BINARIES else None


class _FakeProcess:
    """Processo falso: ``wait`` estoura ``TimeoutExpired`` quando vivo."""

    def __init__(self, returncode: int | None):
        self._returncode = returncode

    def wait(self, timeout=None):
        if self._returncode is None:
            raise subprocess.TimeoutExpired(cmd="browser", timeout=timeout or 0.3)
        return self._returncode

    def poll(self):
        return self._returncode


class _PopenRecorder:
    """``subprocess.Popen`` falso: grava argv/kwargs e simula processo vivo."""

    def __init__(self, fail_immediately: int | None = None):
        self.calls: list[tuple[list[str], dict]] = []
        self._fail_immediately = fail_immediately

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        return _FakeProcess(self._fail_immediately)


# ---------------------------------------------------------------------------- #
# Linux: fixtures de .desktop
# ---------------------------------------------------------------------------- #
_DESKTOP_FILES = {
    "org.gnome.Terminal.desktop": (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Terminal\n"
        "Name[pt_BR]=Terminal do GNOME\n"
        "TryExec=/usr/bin/gnome-terminal\n"
        "Exec=/usr/bin/gnome-terminal\n"
        "Terminal=false\n"
    ),
    "org.gnome.FileRoller.desktop": (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Archive Manager\n"
        "Name[pt_BR]=Gerenciador de Arquivos\n"
        "Exec=/usr/bin/file-roller %U\n"
        "Terminal=false\n"
        "\n"
        "[Desktop Action new-window]\n"
        "Name=New Window\n"
        "Exec=/usr/bin/file-roller --new-window\n"
    ),
    "transmission-gtk.desktop": (
        "[Desktop Entry]\nName=Transmission\nExec=/usr/bin/transmission-gtk %F\n"
    ),
    "cinnamon-settings-calendar.desktop": (
        "[Desktop Entry]\nName=Date & Time\nExec=/usr/bin/cinnamon-settings calendar\n"
    ),
    "com.visualstudio.code.desktop": (
        "[Desktop Entry]\nName=Visual Studio Code\nExec=/usr/bin/code %F\n"
    ),
    "com.google.Chrome.desktop": (
        "[Desktop Entry]\n"
        "Name=Google Chrome\n"
        "Exec=/usr/bin/flatpak run --branch=stable --arch=x86_64 "
        "--command=/app/bin/chrome --file-forwarding com.google.Chrome @@u %U @@\n"
    ),
    "fake-editor.desktop": (
        "[Desktop Entry]\n"
        "Name=Text Editor\n"
        "Name[pt_BR]=Editor de Texto\n"
        "Exec=env BAMF_DESKTOP_FILE_HINT=/x/fake-editor.desktop /usr/bin/fake-editor %U\n"
    ),
    "hidden-nodisplay.desktop": (
        "[Desktop Entry]\nNoDisplay=true\nName=Hidden Helper\nExec=/usr/bin/code\n"
    ),
    "legacy-hidden.desktop": (
        "[Desktop Entry]\nName=Legacy Hidden\nExec=/usr/bin/code\nHidden=True\n"
    ),
    "vim.desktop": (
        "[Desktop Entry]\nName=Vim\nExec=/usr/bin/vim %F\nTerminal=true\n"
    ),
    "broken-tryexec.desktop": (
        "[Desktop Entry]\n"
        "Name=Broken App\n"
        "TryExec=/opt/does-not-exist/bin\n"
        "Exec=/opt/does-not-exist/bin %U\n"
    ),
}


@contextlib.contextmanager
def _linux_desktop_env(files=None, which=None):
    """Árvore ``.desktop`` temporária + ramo Linux + ``shutil.which`` falso."""
    files = _DESKTOP_FILES if files is None else files
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, content in files.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        with contextlib.ExitStack() as stack:
            stack.enter_context(_platform("linux"))
            stack.enter_context(
                patch.object(OSAdapter, "_desktop_roots", staticmethod(lambda: [root]))
            )
            stack.enter_context(
                patch.object(OSAdapter, "_installed_game_names", staticmethod(lambda: []))
            )
            stack.enter_context(
                patch("core.os_adapter.shutil.which", side_effect=which or _fake_which)
            )
            yield root


class LinuxDesktopDiscoveryTests(unittest.TestCase):
    """``.desktop`` -> ``AppRecord`` -> ``resolve_app_command`` (round-trip)."""

    def test_name_and_localized_name_both_resolve(self):
        with _linux_desktop_env():
            adapter = _adapter()
            for query in ("Text Editor", "Editor de Texto", "fake-editor"):
                with self.subTest(query=query):
                    argv, method = adapter.resolve_app_command(query)
                    self.assertEqual(argv, ["/usr/bin/fake-editor"])
                    self.assertEqual(method, ".desktop")

    def test_exec_env_prefix_is_unwrapped(self):
        with _linux_desktop_env() as root:
            entry = OSAdapter._parse_desktop_entry(root / "fake-editor.desktop")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["argv"], ["/usr/bin/fake-editor"])
        self.assertEqual(entry["env"], {"BAMF_DESKTOP_FILE_HINT": "/x/fake-editor.desktop"})

    def test_flatpak_exec_is_collapsed_to_run_app_id(self):
        with _linux_desktop_env():
            adapter = _adapter()
            for query in ("Chrome", "Google Chrome", "com.google.Chrome"):
                with self.subTest(query=query):
                    argv, method = adapter.resolve_app_command(query)
                    self.assertEqual(argv, ["/usr/bin/flatpak", "run", "com.google.Chrome"])
                    self.assertEqual(method, "Flatpak")

    def test_dotted_and_hyphenated_stems_resolve(self):
        expectations = {
            "org.gnome.Terminal": ["/usr/bin/gnome-terminal"],
            "Terminal": ["/usr/bin/gnome-terminal"],
            "Terminal do GNOME": ["/usr/bin/gnome-terminal"],
            "org.gnome.FileRoller": ["/usr/bin/file-roller"],
            "Archive Manager": ["/usr/bin/file-roller"],
            "Gerenciador de Arquivos": ["/usr/bin/file-roller"],
            "transmission-gtk": ["/usr/bin/transmission-gtk"],
            "Transmission": ["/usr/bin/transmission-gtk"],
            "Date & Time": ["/usr/bin/cinnamon-settings", "calendar"],
            "cinnamon-settings-calendar": ["/usr/bin/cinnamon-settings", "calendar"],
        }
        with _linux_desktop_env():
            adapter = _adapter()
            for query, expected in expectations.items():
                with self.subTest(query=query):
                    argv, method = adapter.resolve_app_command(query)
                    self.assertEqual(argv, expected)
                    self.assertEqual(method, ".desktop")

    def test_desktop_action_section_is_ignored(self):
        with _linux_desktop_env() as root:
            entry = OSAdapter._parse_desktop_entry(root / "org.gnome.FileRoller.desktop")
        self.assertEqual(entry["name"], "Archive Manager")
        self.assertEqual(entry["argv"], ["/usr/bin/file-roller"])

    def test_noise_entries_are_discarded(self):
        with _linux_desktop_env():
            adapter = _adapter()
            names = adapter.list_installed_apps(include_games=False)
            for junk in ("Hidden Helper", "Legacy Hidden", "Vim", "Broken App"):
                with self.subTest(junk=junk):
                    self.assertNotIn(junk, names)
                    self.assertEqual(adapter.resolve_app_command(junk), (None, None))

    def test_round_trip_invariant_every_suggested_name_launches(self):
        with _linux_desktop_env():
            adapter = _adapter()
            names = adapter.list_installed_apps(include_games=False)
            self.assertIn("Terminal", names)
            self.assertIn("Archive Manager", names)
            self.assertIn("Google Chrome", names)
            for name in names:
                with self.subTest(name=name):
                    argv, _method = adapter.resolve_app_command(name)
                    self.assertTrue(argv, f"{name!r} sugerido mas não resolve")


class CleanSubprocessEnvTests(unittest.TestCase):
    def test_removes_pyinstaller_and_venv_leakage(self):
        venv = "/tmp/fake-venv"
        base_env = {
            # Entrada do venv com barra final (deve ser normalizada) + PATH POSIX.
            "PATH": f"{venv}/bin/:/usr/bin:/bin",
            "LD_LIBRARY_PATH": "/tmp/_MEI123456:/usr/lib",
            "PYTHONHOME": "/tmp/_MEI123456",
            "PYTHONPATH": "/tmp/_MEI123456/base_library.zip",
            "QT_PLUGIN_PATH": "/tmp/_MEI123456/PySide6/plugins",
            "QML2_IMPORT_PATH": "/tmp/_MEI123456/PySide6/qml",
            "QT_QPA_PLATFORM": "offscreen",
            "QT_QPA_PLATFORM_PLUGIN_PATH": "/tmp/_MEI123456/plugins",
            "VIRTUAL_ENV": venv,
            "HOME": "/home/user",
        }
        # O ``PATH`` saneado é sempre POSIX (separador ``:`` e ``/``), mesmo num
        # runner Windows de CI: exercita as 4 combinações host x ``os.pathsep``.
        for platform_name in ("linux", "win32"):
            for pathsep in (":", ";"):
                with self.subTest(platform=platform_name, os_pathsep=pathsep):
                    with _platform(platform_name), patch.object(
                        os, "pathsep", pathsep
                    ), patch.dict(os.environ, base_env, clear=True), patch.object(
                        sys, "prefix", venv
                    ), patch.object(sys, "base_prefix", "/usr"):
                        env = _clean_subprocess_env()
                    self.assertIsNotNone(env)
                    for key in (
                        "PYTHONHOME",
                        "PYTHONPATH",
                        "QT_PLUGIN_PATH",
                        "QML2_IMPORT_PATH",
                        "QT_QPA_PLATFORM",
                        "QT_QPA_PLATFORM_PLUGIN_PATH",
                        "VIRTUAL_ENV",
                        "LD_LIBRARY_PATH",
                    ):
                        self.assertNotIn(key, env)
                    self.assertEqual(env["PATH"], "/usr/bin:/bin")
                    self.assertEqual(env["HOME"], "/home/user")

    def test_normalize_env_path_uses_posix_separator(self):
        """``_normalize_env_path`` normaliza ``\\`` -> ``/`` e tira a barra final."""
        with _platform("linux"):
            self.assertEqual(_normalize_env_path("/tmp/venv/bin/"), "/tmp/venv/bin")
            self.assertEqual(_normalize_env_path(r"C:\proj\.venv\Scripts"), "C:/proj/.venv/Scripts")
        with _platform("win32"):
            # Em host Windows a comparação é case-insensitive (FS case-insensitive).
            self.assertEqual(
                _normalize_env_path(r"C:\Proj\.VENV\Scripts"), "c:/proj/.venv/scripts"
            )

    def test_ld_library_path_orig_is_restored(self):
        env_in = {
            "PATH": "/usr/bin",
            "LD_LIBRARY_PATH": "/tmp/_MEI1",
            "LD_LIBRARY_PATH_ORIG": "/opt/lib",
        }
        with patch.dict(os.environ, env_in, clear=True):
            env = _clean_subprocess_env()
        self.assertEqual(env.get("LD_LIBRARY_PATH"), "/opt/lib")


class LinuxRoutineEndToEndTests(unittest.TestCase):
    """Rotina real do usuário (Chrome + VS Code + Terminal + Archive Manager)."""

    def test_routine_launches_every_app_and_opens_tab_in_browser(self):
        record_popen = _PopenRecorder()
        with _linux_desktop_env(), patch(
            "core.os_adapter.subprocess.Popen", new=record_popen
        ):
            adapter = _adapter()
            runner = RoutineRunner(
                _FakeConfig(
                    {
                        "routines": {
                            "vamos mexer no assistente": {
                                "apps": ["Chrome", "VS Code", "Terminal", "Archive Manager"],
                                "tabs": ["Gemini"],
                            }
                        }
                    }
                ),
                adapter,
                sleep=lambda _seconds: None,
            )
            report = runner.run("vamos mexer no assistente")

        self.assertIn("Rotina vamos mexer no assistente ativada.", report)
        self.assertNotIn("Não encontrei", report)
        argvs = [argv for argv, _kwargs in record_popen.calls]
        self.assertIn(
            ["/usr/bin/flatpak", "run", "com.google.Chrome", "https://gemini.google.com"],
            argvs,
        )
        self.assertIn(["/usr/bin/code"], argvs)
        self.assertIn(["/usr/bin/gnome-terminal"], argvs)
        self.assertIn(["/usr/bin/file-roller"], argvs)
        for _argv, kwargs in record_popen.calls:
            self.assertTrue(kwargs["close_fds"])
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertIn("env", kwargs)


class OpenUrlsVerificationTests(unittest.TestCase):
    def test_immediate_nonzero_exit_is_failure_and_falls_back(self):
        record_popen = _PopenRecorder(fail_immediately=1)
        with _linux_desktop_env(), patch(
            "core.os_adapter.subprocess.Popen", new=record_popen
        ), patch.object(OSAdapter, "open_url", MagicMock()) as open_url:
            adapter = _adapter()
            ok, detail = adapter.open_urls(["https://a.com"], browser="Chrome")
            self.assertFalse(ok)
            self.assertIn("encerrou", detail)

            opened: list[str] = []
            open_url.side_effect = lambda url: opened.append(url)
            runner = RoutineRunner(
                _FakeConfig(
                    {"routines": {"Estudo": {"apps": ["Chrome"], "tabs": ["netflix"]}}}
                ),
                adapter,
                sleep=lambda _seconds: None,
            )
            report = runner.run("Estudo")
        # O ``open_urls`` devolveu False -> o runner caiu no ``open_url`` por aba
        # (a aba abriu pelo navegador padrão) e culpou o navegador da lista.
        self.assertEqual(opened, ["https://www.netflix.com"])
        self.assertIn("Não encontrei: Chrome", report)
        self.assertNotIn("1 aba não abriu", report)

    def test_immediate_failure_without_default_browser_reports_failed_tab(self):
        record_popen = _PopenRecorder(fail_immediately=2)
        with _linux_desktop_env(), patch(
            "core.os_adapter.subprocess.Popen", new=record_popen
        ), patch.object(
            OSAdapter, "open_url", side_effect=OSError("sem navegador padrão")
        ):
            adapter = _adapter()
            runner = RoutineRunner(
                _FakeConfig(
                    {"routines": {"Estudo": {"apps": ["Chrome"], "tabs": ["netflix"]}}}
                ),
                adapter,
                sleep=lambda _seconds: None,
            )
            report = runner.run("Estudo")
        self.assertIn("1 aba não abriu", report)

    def test_process_alive_after_timeout_is_success(self):
        record_popen = _PopenRecorder()
        with _linux_desktop_env(), patch(
            "core.os_adapter.subprocess.Popen", new=record_popen
        ):
            adapter = _adapter()
            ok, detail = adapter.open_urls(["https://a.com"], browser="Chrome")
        self.assertTrue(ok)
        self.assertEqual(detail, "Flatpak")

    def test_shortcut_files_never_host_urls(self):
        self.assertFalse(
            OSAdapter._is_direct_executable([r"C:\Start\Fortnite.url"], "start-menu")
        )
        self.assertFalse(
            OSAdapter._is_direct_executable([r"C:\Start\Chrome.lnk"], "start-menu")
        )
        self.assertTrue(
            OSAdapter._is_direct_executable(
                ["/usr/bin/flatpak", "run", "com.google.Chrome"], "Flatpak"
            )
        )


# ---------------------------------------------------------------------------- #
# Windows: winreg + Menu Iniciar falsos
# ---------------------------------------------------------------------------- #
class _FakeRegKey:
    def __init__(self, values=None, children=None):
        self.values = dict(values or {})
        self.children = dict(children or {})

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeWinreg(types.ModuleType):
    """``winreg`` somente-leitura em memória (HKLM/HKCU)."""

    HKEY_LOCAL_MACHINE = "HKLM"
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 0x20019

    def __init__(self, paths):
        super().__init__("winreg")
        self._paths = paths

    def OpenKey(self, parent, subkey, *_args):
        if isinstance(parent, _FakeRegKey):
            values = parent.children.get(str(subkey))
            if values is None:
                raise FileNotFoundError(subkey)
            return _FakeRegKey(values=values)
        children = (self._paths.get(str(parent)) or {}).get(str(subkey))
        if children is None:
            raise FileNotFoundError(subkey)
        return _FakeRegKey(children=children)

    def QueryInfoKey(self, key):
        return (len(key.children), len(key.values), 0)

    def EnumKey(self, key, index):
        names = list(key.children)
        if index >= len(names):
            raise OSError("sem mais subchaves")
        return names[index]

    def EnumValue(self, key, index):
        items = list(key.values.items())
        if index >= len(items):
            raise OSError("sem mais valores")
        name, value = items[index]
        return (name, value, 1)

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return (key.values[name], 1)


@contextlib.contextmanager
def _windows_env(tmp_root: Path, winreg_module=None, patch_games: bool = True):
    """Ambiente Windows isolado (Start Menu temporário + sem binários reais)."""
    appdata = tmp_root / "appdata"
    programdata = tmp_root / "programdata"
    for base in (appdata, programdata):
        (base / "Microsoft" / "Windows" / "Start Menu" / "Programs").mkdir(
            parents=True, exist_ok=True
        )
    env = {
        "APPDATA": str(appdata),
        "ProgramData": str(programdata),
        "LOCALAPPDATA": str(tmp_root / "local"),
        "ProgramFiles": str(tmp_root / "pf"),
        "ProgramFiles(x86)": str(tmp_root / "pf86"),
    }
    with contextlib.ExitStack() as stack:
        stack.enter_context(_platform("win32"))
        stack.enter_context(patch.dict(os.environ, env))
        stack.enter_context(
            patch("core.os_adapter.shutil.which", side_effect=lambda _name: None)
        )
        if patch_games:
            stack.enter_context(
                patch.object(OSAdapter, "_installed_game_names", staticmethod(lambda: []))
            )
        if winreg_module is not None:
            stack.enter_context(patch.dict(sys.modules, {"winreg": winreg_module}))
        else:
            stack.enter_context(patch.dict(sys.modules, {"winreg": None}))
        yield appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"


class WindowsStartMenuTests(unittest.TestCase):
    def test_lnk_and_url_listed_and_noise_filtered(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _windows_env(Path(tmp)) as start_menu:
                for name in (
                    "Google Chrome.lnk",
                    "Fortnite.url",
                    "Uninstall Chrome.lnk",
                    "Readme.lnk",
                    "Setup Foo.lnk",
                    "Release Notes.lnk",
                ):
                    (start_menu / name).write_text("x", encoding="utf-8")
                adapter = _adapter()
                names = adapter.list_installed_apps(include_games=False)
                self.assertIn("Google Chrome", names)
                self.assertIn("Fortnite", names)
                for junk in ("Uninstall Chrome", "Readme", "Setup Foo", "Release Notes"):
                    with self.subTest(junk=junk):
                        self.assertNotIn(junk, names)
                argv, method = adapter.resolve_app_command("Fortnite")
                self.assertEqual(method, "start-menu")
                self.assertEqual(argv, [str(start_menu / "Fortnite.url")])

    def test_launch_app_start_menu_uses_startfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _windows_env(Path(tmp)) as start_menu:
                url = start_menu / "Fortnite.url"
                url.write_text("[InternetShortcut]\nURL=x", encoding="utf-8")
                adapter = _adapter()
                with patch.object(
                    os_adapter_module.os, "startfile", create=True
                ) as startfile:
                    self.assertTrue(adapter.launch_app("Fortnite"))
        startfile.assert_called_once_with(str(url))


class WindowsRegistryDiscoveryTests(unittest.TestCase):
    @staticmethod
    def _tree(chrome: Path, notion: Path, bad: Path):
        return _FakeWinreg({
            "HKLM": {
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths": {
                    "chrome.exe": {"": str(chrome)},
                },
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall": {
                    "Notion": {"DisplayName": "Notion", "DisplayIcon": f'"{notion}",0'},
                    "SystemComp": {
                        "DisplayName": "System Comp",
                        "DisplayIcon": str(bad),
                        "SystemComponent": 1,
                    },
                    "Parented": {
                        "DisplayName": "Parented App",
                        "DisplayIcon": str(bad),
                        "ParentKeyName": "SomeParent",
                    },
                    "Update": {"DisplayName": "Update for Notion", "DisplayIcon": str(bad)},
                    "Uninstaller": {
                        "DisplayName": "Some App",
                        "DisplayIcon": str(bad.parent / "unins000.exe"),
                    },
                    "IcoOnly": {
                        "DisplayName": "Icon Only",
                        "DisplayIcon": str(bad.with_suffix(".ico")),
                    },
                },
            },
            "HKCU": {
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall": {},
            },
        })

    @staticmethod
    def _files(root: Path):
        chrome = root / "Chrome" / "chrome.exe"
        notion = root / "Notion" / "Notion.exe"
        bad = root / "Other" / "app.exe"
        unins = root / "Other" / "unins000.exe"
        ico = root / "Other" / "app.ico"
        for path in (chrome, notion, bad, unins, ico):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
        return chrome, notion, bad

    def test_app_paths_and_uninstall_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chrome, notion, bad = self._files(root)
            tree = self._tree(chrome, notion, bad)
            with _windows_env(root, tree):
                adapter = _adapter()
                names = adapter.list_installed_apps(include_games=False)
                self.assertIn("Google Chrome", names)
                self.assertIn("Notion", names)
                for junk in (
                    "System Comp",
                    "Parented App",
                    "Update for Notion",
                    "Some App",
                    "Icon Only",
                ):
                    with self.subTest(junk=junk):
                        self.assertNotIn(junk, names)
                self.assertEqual(
                    adapter.resolve_app_command("Notion"), ([str(notion)], "registry")
                )
                self.assertEqual(
                    adapter.resolve_app_command("Chrome"), ([str(chrome)], "registry")
                )
                for name in names:
                    with self.subTest(name=name):
                        self.assertTrue(adapter.resolve_app_command(name)[0], name)

    def test_clean_executable_path_rejects_maintenance_and_non_exe(self):
        self.assertEqual(
            OSAdapter._clean_executable_path(r'"C:\App\Foo.exe",0'), r"C:\App\Foo.exe"
        )
        self.assertEqual(
            OSAdapter._clean_executable_path(r"C:\App\Foo.exe,-101"), r"C:\App\Foo.exe"
        )
        for raw in (
            r"C:\App\unins000.exe",
            r"C:\App\setup.exe",
            r"C:\App\msiexec.exe",
            r"C:\App\update.exe",
            r"C:\App\crashpad_handler.exe",
            r"C:\App\foo.ico",
            r"C:\App\foo.dll",
            "",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(OSAdapter._clean_executable_path(raw), "")


class WindowsPerformanceTests(unittest.TestCase):
    def test_windows_app_paths_never_rglobs_for_unknown_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _windows_env(Path(tmp)):
                adapter = _adapter()
                with patch.object(
                    Path, "rglob", side_effect=AssertionError("rglob proibido")
                ):
                    self.assertEqual(adapter._windows_app_paths("fortnite"), [])


class GameRoutineIntegrationTests(unittest.TestCase):
    def test_fortnite_listed_and_launched_via_game_launcher(self):
        from core.game_launcher import GameEntry

        entry = GameEntry(
            name="Fortnite",
            store="epic",
            launch_kind="url",
            launch_target="com.epicgames.launcher://apps/Fortnite?action=launch&silent=true",
        )
        with patch("core.game_launcher.get_games", return_value=[entry]), patch(
            "core.game_launcher.launch_game", return_value=True
        ) as game_launch:
            with tempfile.TemporaryDirectory() as tmp, _windows_env(
                Path(tmp), patch_games=False
            ):
                adapter = _adapter()
                names = adapter.list_installed_apps()
                self.assertIn("Fortnite", names)
                for name in names:
                    with self.subTest(name=name):
                        self.assertNotIn(" (", name)
                self.assertTrue(adapter.launch_app("Fortnite"))
                game_launch.assert_called_once()
                self.assertEqual(game_launch.call_args.args[0].name, "Fortnite")

    def test_routine_runner_falls_back_to_launch_game(self):
        class _OsWithoutApp:
            def launch_app(self, _name):
                return False

            def launch_game(self, name):
                return (True, f"Abrindo {name}.")

        runner = RoutineRunner(
            _FakeConfig({"routines": {"Jogar": {"apps": ["Fortnite"], "tabs": []}}}),
            _OsWithoutApp(),
            sleep=lambda _seconds: None,
        )
        report = runner.run("Jogar")
        self.assertIn("Rotina Jogar ativada.", report)
        self.assertNotIn("Não encontrei", report)

    def test_routine_runner_uses_injected_game_launcher(self):
        calls: list[str] = []

        class _Launcher:
            def launch(self, name):
                calls.append(name)
                return True

        class _OsWithoutApp:
            def launch_app(self, _name):
                return False

        runner = RoutineRunner(
            _FakeConfig({"routines": {"Jogar": {"apps": ["Fortnite"], "tabs": []}}}),
            _OsWithoutApp(),
            sleep=lambda _seconds: None,
            game_launcher=_Launcher(),
        )
        report = runner.run("Jogar")
        self.assertEqual(calls, ["Fortnite"])
        self.assertIn("ativada", report)


class RoutineSuggestionsUITests(unittest.TestCase):
    def test_build_suggestions_dedupes_variants(self):
        built = RoutineEditorDialog._build_suggestions(
            ["chrome", "Google Chrome", "com.google.Chrome", "Terminal", "org.gnome.Terminal"]
        )
        self.assertEqual(built.count("chrome"), 1)
        self.assertNotIn("Google Chrome", built)
        self.assertNotIn("com.google.Chrome", built)
        self.assertIn("Terminal", built)
        self.assertNotIn("org.gnome.Terminal", built)

    def test_suggestions_do_not_scan_disk_synchronously(self):
        listed = MagicMock(return_value=["Terminal", "Fortnite"])
        os_stub = types.SimpleNamespace(
            list_installed_apps=listed,
            _desktop_entries=MagicMock(side_effect=AssertionError("varredura síncrona")),
        )
        stub = types.SimpleNamespace(
            os=os_stub, config=_FakeConfig({"apps": {"chrome": "", "vscode": ""}})
        )
        suggestions = SettingsDialog._routine_app_suggestions(stub)
        listed.assert_called_once_with(max_wait=0.05)
        self.assertIn("Terminal", suggestions)
        self.assertIn("Fortnite", suggestions)
        self.assertIn("chrome", suggestions)

    def test_suggestions_fall_back_when_adapter_has_no_index(self):
        os_stub = types.SimpleNamespace(_discovered_app_names=lambda: ["Terminal"])
        stub = types.SimpleNamespace(os=os_stub, config=_FakeConfig({"apps": {"vscode": ""}}))
        suggestions = SettingsDialog._routine_app_suggestions(stub)
        self.assertEqual(suggestions, ["Terminal", "vscode"])


if __name__ == "__main__":
    unittest.main()

