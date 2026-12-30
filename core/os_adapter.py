from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from skills.text_normalizer import canonicalize_app_name

try:
    import pyperclip
except Exception:  # pragma: no cover - dependencia opcional
    pyperclip = None  # type: ignore[assignment]

try:
    import psutil
except Exception:  # pragma: no cover - dependencia opcional
    psutil = None  # type: ignore[assignment]

try:
    from pynput.keyboard import Controller, Key
except Exception:  # pragma: no cover - dependencia opcional
    Controller = None  # type: ignore[assignment]
    Key = None  # type: ignore[assignment]

try:
    import mss
    from PIL import Image
except Exception:  # pragma: no cover - dependencia opcional
    mss = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]


# Flag nativa do Windows que suprime a janela de console em chamadas utilitárias
# (evita "flash" de janela preta no modo --windowed). Vale 0 fora do Windows para
# que ``subprocess`` continue aceitando o kwarg ``creationflags``.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SystemAudioError(RuntimeError):
    """Falha ao controlar o áudio do sistema (volume/mute).

    Levantada quando o backend nativo (Windows Core Audio via ``pycaw``/
    ``comtypes``) não está disponível ou retorna erro. Evita "falso sucesso"
    ao não cair silenciosamente em um fallback que não altera o volume real.
    """


class OSAdapter:
    """Isola todas as chamadas nativas do SO (Linux Ubuntu/Mint e Windows 10/11)."""

    def __init__(self, config_manager) -> None:
        self.config = config_manager
        self._kb = Controller() if Controller is not None else None
        self._app_path_cache: dict[str, tuple[list[str], str]] = {}
        self._desktop_app_cache: list[dict[str, Any]] | None = None
        self._desktop_name_cache: list[str] | None = None

    # ------------------------------------------------------------------ #
    # Midia
    # ------------------------------------------------------------------ #
    def media_action(self, action: str) -> None:
        if self._kb is None or Key is None:
            return
        mapping = {
            "play_pause": Key.media_play_pause,
            "next": Key.media_next,
            "previous": Key.media_previous,
            "volume_mute": Key.media_volume_mute,
            "volume_up": Key.media_volume_up,
            "volume_down": Key.media_volume_down,
        }
        key = mapping.get(action)
        if key is not None:
            self._kb.press(key)
            self._kb.release(key)

    # ------------------------------------------------------------------ #
    # Volume do sistema
    # ------------------------------------------------------------------ #
    def set_system_volume(self, action: str, level: int = -1) -> None:
        """Controla o volume/mute do sistema.

        No Windows levanta :class:`SystemAudioError` quando o backend falha,
        para não reportar sucesso sem que o volume tenha realmente mudado.
        """
        if sys.platform.startswith("linux"):
            self._volume_linux(action, level)
        elif sys.platform == "win32":
            self._volume_windows(action, level)
        else:
            self._fallback_media_volume(action)

    def _volume_linux(self, action: str, level: int) -> None:
        try:
            if action == "mute":
                subprocess.run(
                    ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"],
                    check=False,
                )
            elif action == "unmute":
                subprocess.run(
                    ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"],
                    check=False,
                )
            elif action == "set" and 0 <= level <= 100:
                subprocess.run(
                    ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{level}%"],
                    check=False,
                )
            elif action == "up":
                subprocess.run(
                    ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "+5%"],
                    check=False,
                )
            elif action == "down":
                subprocess.run(
                    ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "-5%"],
                    check=False,
                )
            else:
                self._fallback_media_volume(action)
        except Exception:
            self._fallback_media_volume(action)

    def _volume_windows(self, action: str, level: int) -> None:
        """Controla o volume/mute via Windows Core Audio (``pycaw`` + ``comtypes``).

        Inicializa/limpa o COM na thread atual (seguro para threads worker) e
        usa a interface ``IAudioEndpointVolume`` do dispositivo de saída padrão.
        Em qualquer falha levanta :class:`SystemAudioError` em vez de recorrer a
        um fallback silencioso que apenas simula a tecla de volume (pop-up
        nativo sem alterar o volume real).
        """
        try:
            import comtypes  # noqa: PLC0415
            from ctypes import cast, POINTER  # noqa: PLC0415
            from comtypes import CLSCTX_ALL  # noqa: PLC0415
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # noqa: PLC0415
        except ImportError as exc:
            raise SystemAudioError(
                "Controle de áudio indisponível: instale 'pycaw' e 'comtypes' no Windows."
            ) from exc

        # COM precisa ser inicializado na thread que faz a chamada (worker).
        try:
            comtypes.CoInitialize()
        except Exception as exc:
            raise SystemAudioError(
                f"Falha ao inicializar o COM do áudio: {exc}"
            ) from exc
        try:
            device = AudioUtilities.GetSpeakers()
            # pycaw recente expõe ``.EndpointVolume`` diretamente; versões
            # antigas exigem ``Activate`` + ``ctypes.cast``.
            endpoint_volume = getattr(device, "EndpointVolume", None)
            if endpoint_volume is None:
                interface = device.Activate(
                    IAudioEndpointVolume._iid_, CLSCTX_ALL, None
                )
                endpoint_volume = cast(interface, POINTER(IAudioEndpointVolume))

            if action == "mute":
                endpoint_volume.SetMute(1, None)
            elif action == "unmute":
                endpoint_volume.SetMute(0, None)
            elif action == "set" and 0 <= level <= 100:
                endpoint_volume.SetMasterVolumeLevelScalar(level / 100.0, None)
            elif action == "up":
                current = endpoint_volume.GetMasterVolumeLevelScalar()
                endpoint_volume.SetMasterVolumeLevelScalar(min(1.0, current + 0.05), None)
            elif action == "down":
                current = endpoint_volume.GetMasterVolumeLevelScalar()
                endpoint_volume.SetMasterVolumeLevelScalar(max(0.0, current - 0.05), None)
            else:
                raise SystemAudioError(
                    f"Ação de áudio inválida no Windows: {action} (level={level})."
                )
        except SystemAudioError:
            raise
        except Exception as exc:
            raise SystemAudioError(
                f"Falha ao controlar o áudio do sistema: {exc}"
            ) from exc
        finally:
            comtypes.CoUninitialize()

    def _fallback_media_volume(self, action: str) -> None:
        if action in ("up", "set"):
            self.media_action("volume_up")
        elif action == "down":
            self.media_action("volume_down")

    # ------------------------------------------------------------------ #
    # Microfone
    # ------------------------------------------------------------------ #
    def toggle_mic_mute(self, mode: str = "toggle") -> None:
        if sys.platform.startswith("linux"):
            try:
                val = {"mute": "1", "unmute": "0", "toggle": "toggle"}.get(
                    mode, "toggle"
                )
                result = subprocess.run(
                    ["pactl", "set-source-mute", "@DEFAULT_SOURCE@", val],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if result.returncode != 0:
                    raise RuntimeError(result.stderr.strip() or "pactl retornou erro")
            except Exception as exc:
                print(f"[OS] Não foi possível alterar mute do microfone (pactl): {exc}", flush=True)
        elif sys.platform == "win32":
            try:
                from pycaw.pycaw import AudioUtilities  # noqa: PLC0415

                for source in AudioUtilities.GetMicrophones():
                    if mode == "mute":
                        source.SetMute(1, None)
                    elif mode == "unmute":
                        source.SetMute(0, None)
                    else:
                        source.SetMute(None, None)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Aplicativos
    # ------------------------------------------------------------------ #
    def _canonical_app_key(self, app_name: str) -> str:
        name = canonicalize_app_name(app_name)
        if name not in {
            "chrome", "vscode", "spotify", "intellij", "dbeaver", "pycharm", "pgadmin",
            "discord", "firefox", "edge", "brave", "opera", "vivaldi",
        }:
            name = canonicalize_app_name(app_name, self._discovered_app_names())
        aliases = {
            "vs code": "vscode", "code": "vscode", "visual studio": "vscode", "pgadmin 4": "pgadmin",
            # Navegadores (v1.4.0): apelidos falados/executáveis -> chave canônica.
            "google chrome": "chrome", "google chrome stable": "chrome", "chromium": "chrome",
            "chromium browser": "chrome",
            "microsoft edge": "edge", "msedge": "edge", "microsoft edge stable": "edge",
            "brave browser": "brave", "brave browser stable": "brave",
            "vivaldi stable": "vivaldi",
        }
        return aliases.get(name, name)

    def _discovered_app_names(self) -> list[str]:
        if self._desktop_name_cache is not None:
            return self._desktop_name_cache
        entries = self._desktop_app_cache
        if entries is None:
            entries = self._desktop_entries()
            self._desktop_app_cache = entries
        self._desktop_name_cache = [str(entry.get("name", "")) for entry in entries if entry.get("name")]
        self._desktop_name_cache.extend(str(Path(entry.get("path", "")).stem) for entry in entries if entry.get("path"))
        return self._desktop_name_cache

    @staticmethod
    def _desktop_entries() -> list[dict[str, Any]]:
        roots = [Path("/usr/share/applications"), Path.home() / ".local/share/applications",
                 Path("/var/lib/flatpak/exports/share/applications"),
                 Path.home() / ".local/share/flatpak/exports/share/applications"]
        entries: list[dict[str, Any]] = []
        for root in roots:
            if not root.is_dir():
                continue
            try:
                paths = root.rglob("*.desktop")
                for path in paths:
                    try:
                        text = path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if "\nNoDisplay=true" in text or "\nHidden=true" in text:
                        continue
                    section = False
                    name = ""
                    exec_line = ""
                    for line in text.splitlines():
                        if line.startswith("["):
                            section = line == "[Desktop Entry]"
                            continue
                        if not section or "=" not in line:
                            continue
                        key, value = line.split("=", 1)
                        if key == "Name" and not name:
                            name = value.strip()
                        elif key == "Exec" and not exec_line:
                            exec_line = value.strip()
                    if exec_line:
                        # Desktop field codes have meaning only to the desktop shell.
                        exec_line = re.sub(r"%[fFuUdDnNickvmc]", "", exec_line).strip()
                        try:
                            argv = shlex.split(exec_line)
                        except ValueError:
                            continue
                        if argv:
                            if len(argv) >= 3 and Path(argv[0]).name == "flatpak" and argv[1] == "run":
                                app_id = next((token for token in argv[2:]
                                               if token.count(".") >= 2 and not token.startswith("-")
                                               and "/" not in token and "\\" not in token), "")
                                if app_id:
                                    argv = [shutil.which("flatpak") or argv[0], "run", app_id]
                            entries.append({"name": name, "argv": argv, "path": str(path)})
            except OSError:
                continue
        return entries

    @staticmethod
    def _app_candidates(key: str) -> tuple[list[str], list[str]]:
        executables = {
            "chrome": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
            "firefox": ["firefox"],
            "edge": ["microsoft-edge", "microsoft-edge-stable"],
            "brave": ["brave-browser", "brave-browser-stable", "brave"],
            "opera": ["opera"],
            "vivaldi": ["vivaldi", "vivaldi-stable"],
            "vscode": ["code", "code-insiders"],
            "intellij": ["idea", "intellij-idea-community", "intellij-idea-ultimate"],
            "pycharm": ["pycharm", "pycharm-community"],
            "dbeaver": ["dbeaver", "dbeaver-ce"],
            "pgadmin": ["pgadmin4", "/usr/pgadmin4/bin/pgadmin4"],
            "spotify": ["spotify"],
            "discord": ["discord"],
        }
        flatpaks = {
            "chrome": ["com.google.Chrome", "org.chromium.Chromium"],
            "firefox": ["org.mozilla.firefox"],
            "edge": ["com.microsoft.Edge"],
            "brave": ["com.brave.Browser"],
            "opera": ["com.opera.opera"],
            "vivaldi": ["com.vivaldi.Vivaldi"],
            "vscode": ["com.visualstudio.code"],
            "intellij": ["com.jetbrains.IntelliJ-IDEA-Community", "com.jetbrains.IntelliJ-IDEA-Ultimate"],
            "pycharm": ["com.jetbrains.PyCharm-Community", "com.jetbrains.PyCharm-Professional"],
            "dbeaver": ["io.dbeaver.DBeaverCommunity"],
            "pgadmin": ["org.pgadmin.pgadmin4"],
            "spotify": ["com.spotify.Client"],
            "discord": ["com.discordapp.Discord"],
        }
        return executables.get(key, [key]), flatpaks.get(key, [])

    def resolve_app_command(self, app_name: str) -> tuple[list[str] | None, str | None]:
        """Resolve aplicativo sem lançá-lo; retorna (argv, método) para diagnóstico/testes."""
        key = self._canonical_app_key(app_name)
        custom = str(self.config.get("apps", {}).get(key, "") or "").strip()
        cache_key = f"{sys.platform}|{key}|{custom}"
        cached = self._app_path_cache.get(cache_key)
        if cached is not None:
            return list(cached[0]), cached[1]

        candidates: list[tuple[list[str], str]] = []
        if custom:
            if Path(custom).exists() or shutil.which(custom):
                candidates.append(([custom], "config"))

        if sys.platform == "win32":
            local = Path(os.environ.get("LOCALAPPDATA", ""))
            start_roots = [Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
                           Path(os.environ.get("ProgramData", "C:/ProgramData")) / "Microsoft/Windows/Start Menu/Programs"]
            for root in start_roots:
                if root.is_dir():
                    for link in root.rglob("*.lnk"):
                        if key.replace("vscode", "visual studio code") in link.stem.casefold():
                            candidates.append(([str(link)], "start-menu"))
            toolbox = local / "JetBrains/Toolbox/apps"
            if key in {"intellij", "pycharm"} and toolbox.is_dir():
                for executable in toolbox.rglob("*.exe"):
                    if executable.name.casefold() in {"idea64.exe", "pycharm64.exe"} and key in str(executable).casefold():
                        candidates.append(([str(executable)], "toolbox"))
            for binary in self._windows_app_paths(key):
                if Path(binary).is_file():
                    candidates.append(([binary], "installation"))
        else:
            executables, flatpak_ids = self._app_candidates(key)
            for executable in executables:
                found = executable if Path(executable).is_file() else shutil.which(executable)
                if found:
                    method = "PATH"
                    toolbox_idea = Path.home() / ".local/share/JetBrains/Toolbox/scripts/idea"
                    if key == "intellij" and Path(found).resolve() == toolbox_idea.resolve():
                        method = "Toolbox"
                    candidates.append(([found], method))

            if key in {"intellij", "pycharm"}:
                toolbox_roots = [Path.home() / ".local/share/JetBrains/Toolbox/apps", Path("/opt")]
                names = {"idea.sh", "idea", "pycharm.sh", "pycharm"} if key == "pycharm" else {"idea.sh", "idea"}
                if key == "intellij":
                    script = Path.home() / ".local/share/JetBrains/Toolbox/scripts/idea"
                    if script.is_file():
                        candidates.append(([str(script)], "Toolbox"))
                for root in toolbox_roots:
                    if root.is_dir():
                        for executable in root.rglob("*"):
                            if executable.is_file() and executable.name.casefold() in names:
                                if key in str(executable).casefold() or root == Path("/opt"):
                                    candidates.append(([str(executable)], "Toolbox/opt"))

            name_terms = {
                "chrome": ("google chrome", "chromium"), "firefox": ("firefox",),
                "edge": ("microsoft edge", "msedge"), "brave": ("brave",),
                "opera": ("opera",), "vivaldi": ("vivaldi",),
                "vscode": ("visual studio code", "visual studio code - insiders"),
                "intellij": ("intellij idea",), "pycharm": ("pycharm",),
                "dbeaver": ("dbeaver",), "pgadmin": ("pgadmin",),
                "spotify": ("spotify",), "discord": ("discord",),
            }.get(key, (key,))
            entries = self._desktop_app_cache
            if entries is None:
                entries = self._desktop_entries()
                self._desktop_app_cache = entries
            for entry in entries:
                identity = (entry["name"] + " " + Path(entry["path"]).stem).casefold()
                if any(term in identity for term in name_terms):
                    is_flatpak = len(entry["argv"]) >= 3 and Path(entry["argv"][0]).name == "flatpak" and entry["argv"][1] == "run"
                    candidates.append((entry["argv"], "Flatpak" if is_flatpak else ".desktop"))
            preferred_ids = {
                "chrome": "com.google.Chrome", "firefox": "org.mozilla.firefox",
                "edge": "com.microsoft.Edge", "brave": "com.brave.Browser",
                "opera": "com.opera.opera", "vivaldi": "com.vivaldi.Vivaldi",
                "vscode": "com.visualstudio.code", "intellij": "com.jetbrains.IntelliJ-IDEA-Community",
                "pycharm": "com.jetbrains.PyCharm-Community", "dbeaver": "io.dbeaver.DBeaverCommunity",
                "pgadmin": "org.pgadmin.pgadmin4", "spotify": "com.spotify.Client",
                "discord": "com.discordapp.Discord",
            }
            preferred = preferred_ids.get(key)
            if preferred and any(preferred.casefold() in entry["path"].casefold() for entry in entries):
                candidates.append(([shutil.which("flatpak") or "flatpak", "run", preferred], "Flatpak"))
            if shutil.which("flatpak"):
                for app_id in flatpak_ids:
                    flatpak_locations = (Path("/var/lib/flatpak/app") / app_id,
                                         Path.home() / ".local/share/flatpak/app" / app_id)
                    desktop_present = any(app_id.casefold() in entry["path"].casefold() for entry in entries)
                    if desktop_present or any(location.is_dir() for location in flatpak_locations):
                        candidates.append((["flatpak", "run", app_id], "Flatpak"))

        for argv, method in candidates:
            if argv and (method in {"Flatpak", ".desktop", "start-menu"} or Path(argv[0]).exists() or shutil.which(argv[0])):
                self._app_path_cache[cache_key] = (list(argv), method)
                return list(argv), method
        self._app_path_cache[cache_key] = ([], "")
        return None, None

    #: Executáveis ``.exe`` por chave canônica no Windows (usados tanto na
    #: descoberta por instalação quanto no fallback de PATH do ramo ``win32``).
    _WINDOWS_APP_FILENAMES: dict[str, set[str]] = {
        "vscode": {"code.exe"}, "intellij": {"idea64.exe"}, "pycharm": {"pycharm64.exe"},
        "dbeaver": {"dbeaver.exe"}, "pgadmin": {"pgadmin4.exe"}, "firefox": {"firefox.exe"},
        "chrome": {"chrome.exe"}, "edge": {"msedge.exe"}, "brave": {"brave.exe"},
        "opera": {"opera.exe"}, "vivaldi": {"vivaldi.exe"},
        "spotify": {"spotify.exe"}, "discord": {"discord.exe"},
    }

    def _windows_app_paths(self, key: str) -> list[str]:
        roots = [Path(os.environ.get("ProgramFiles", "C:/Program Files")),
                 Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
                 Path(os.environ.get("LOCALAPPDATA", ""))]
        filenames = self._WINDOWS_APP_FILENAMES
        found: list[str] = []
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for item in root.rglob("*.exe"):
                    if item.name.casefold() in filenames.get(key, set()):
                        found.append(str(item))
            except OSError:
                continue
        return found

    def launch_app(self, app_name: str) -> bool:
        # Caminho livre vindo da aba Rotinas (ex.: "/usr/bin/code",
        # "C:\\...\\msedge.exe"): aceita direto quando o arquivo existe.
        raw_name = str(app_name or "").strip()
        direct = Path(raw_name) if raw_name else None
        if direct is not None and direct.is_file():
            argv, method = [str(direct)], "path"
        else:
            argv, method = self.resolve_app_command(app_name)
        if not argv:
            return False
        if method == "start-menu" and sys.platform == "win32":
            try:
                os.startfile(argv[0])  # type: ignore[attr-defined]
                return True
            except OSError:
                return False

        detached_kwargs: dict[str, Any] = {"close_fds": True}
        if sys.platform.startswith("linux"):
            detached_kwargs["start_new_session"] = True
        elif sys.platform == "win32":
            detached_kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )

        try:
            subprocess.Popen(argv, **detached_kwargs)
            return True
        except (OSError, ValueError):
            self._app_path_cache.pop(f"{sys.platform}|{self._canonical_app_key(app_name)}|{str(self.config.get('apps', {}).get(self._canonical_app_key(app_name), '') or '').strip()}", None)
            return False

    # ------------------------------------------------------------------ #
    # Jogos / launchers (delegado a core.game_launcher)
    # ------------------------------------------------------------------ #
    def _game_overrides(self) -> Dict[str, Any]:
        """Caminhos/URLs customizados do config que sobrescrevem a detecção."""
        overrides: Dict[str, Any] = {}
        for key in ("apps", "games"):
            section = self.config.get(key, {})
            if isinstance(section, dict):
                overrides.update(section)
        return overrides

    def search_games(self, query: str, store: str | None = None) -> list[dict[str, Any]]:
        """Busca jogos instalados por nome (opcionalmente filtrando pela loja)."""
        try:
            from core.game_launcher import search_games as _search  # noqa: PLC0415
        except Exception:
            return []
        try:
            return [entry.to_dict() for entry in _search(query, store)]
        except Exception:
            return []

    def launch_game(self, game_name: str, store: str | None = None) -> tuple[bool, str]:
        """Abre um jogo/launcher pelo nome, respeitando overrides do config."""
        try:
            from core.game_launcher import launch_game_by_name  # noqa: PLC0415
        except Exception:
            return False, f"Não foi possível abrir '{game_name}'."
        try:
            return launch_game_by_name(game_name, store, self._game_overrides())
        except Exception as exc:
            return False, f"Erro ao abrir '{game_name}': {exc}"

    # ------------------------------------------------------------------ #
    # Workspaces
    # ------------------------------------------------------------------ #
    def open_workspace(self, workspace_name: str, ide: str = "vscode") -> bool:
        workspaces = self.config.get("workspaces", {})
        path = workspaces.get(workspace_name, workspace_name)
        p = Path(path)
        if not p.exists():
            return False
        apps = self.config.get("apps", {})
        ide_path = apps.get(ide, "")
        if ide_path and Path(ide_path).exists():
            return self.launch_app(ide_path)
        return self.launch_app(ide)

    # ------------------------------------------------------------------ #
    # Energia / sistema
    # ------------------------------------------------------------------ #
    def _power_service(self):
        """``PowerService`` injetável (criado sob demanda e memoizado)."""
        service = getattr(self, "_power_service_instance", None)
        if service is None:
            from core.power_service import PowerService  # noqa: PLC0415

            service = PowerService(config_manager=getattr(self, "config", None))
            self._power_service_instance = service
        return service

    def power_action(self, action: str, delay_minutes: int = 0) -> tuple[bool, str]:
        """Executa ação de energia e devolve ``(ok, detalhe)``.

        ``delay_minutes`` é mantido por compatibilidade de assinatura; o
        agendamento com cancelamento por voz é responsabilidade do
        ``PowerController`` (timer interno), não do SO.
        """
        act = str(action or "").strip().lower()
        if sys.platform.startswith("linux"):
            return self._power_linux(act, delay_minutes)
        if sys.platform == "win32":
            return self._power_windows(act, delay_minutes)
        return False, f"Plataforma não suportada para energia: {sys.platform}"

    def _power_linux(self, action: str, delay: int) -> tuple[bool, str]:
        if action == "lock":
            for command in (["cinnamon-screensaver-command", "-l"], ["loginctl", "lock-session"]):
                try:
                    subprocess.Popen(command, close_fds=True, start_new_session=True)
                    return True, "Travando a sessão."
                except Exception:
                    continue
            return False, "Não foi possível bloquear a sessão."
        if action == "suspend":
            try:
                subprocess.Popen(
                    ["systemctl", "suspend"], close_fds=True, start_new_session=True
                )
                return True, "Suspendendo o sistema."
            except Exception as exc:
                return False, str(exc)
        service = self._power_service()
        if action in ("shutdown", "restart"):
            return service.execute(action)
        if action == "cancel_shutdown":
            return service.cancel_os_schedule()
        return False, f"Ação de energia não suportada: {action or 'vazia'}"

    def _power_windows(self, action: str, delay: int) -> tuple[bool, str]:
        # ``rundll32.exe`` é subsistema GUI (não abre console), então não precisa
        # de CREATE_NO_WINDOW. ``shutdown.exe`` fica no PowerService, com tokens
        # separados ("/t", "0"), sem "/f" e com captura de erro/returncode.
        if action == "lock":
            try:
                subprocess.Popen(
                    ["rundll32.exe", "user32.dll,LockWorkStation"], close_fds=True
                )
                return True, "Travando a sessão."
            except Exception as exc:
                return False, str(exc)
        if action == "suspend":
            try:
                subprocess.Popen(
                    ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                    close_fds=True,
                )
                return True, "Suspendendo o sistema."
            except Exception as exc:
                return False, str(exc)
        service = self._power_service()
        if action in ("shutdown", "restart"):
            return service.execute(action)
        if action == "cancel_shutdown":
            return service.cancel_os_schedule()
        return False, f"Ação de energia não suportada: {action or 'vazia'}"

    # ------------------------------------------------------------------ #
    # Captura de tela e area de transferencia
    # ------------------------------------------------------------------ #
    def take_screenshot(self) -> Optional[str]:
        if mss is None or Image is None:
            return None
        try:
            home = Path.home()
            pictures = home / "Pictures"
            if not pictures.exists():
                pictures = home / "Imagens"
            save_dir = pictures / "BackseatAI_Screenshots"
            save_dir.mkdir(parents=True, exist_ok=True)
            fname = save_dir / (
                f"BackseatAI_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            )
            with mss.mss() as sct:
                sct.shot(output=str(fname))
            self._copy_image_to_clipboard(str(fname))
            return str(fname)
        except Exception:
            return None

    def _copy_image_to_clipboard(self, path: str) -> None:
        if sys.platform.startswith("linux"):
            try:
                subprocess.run(
                    [
                        "xclip",
                        "-selection",
                        "clipboard",
                        "-t",
                        "image/png",
                        "-i",
                        path,
                    ],
                    check=False,
                )
            except Exception:
                pass
        elif sys.platform == "win32":
            try:
                ps_cmd = (
                    '$img = New-Object System.Drawing.Bitmap("'
                    + path.replace('"', '`"')
                    + '"); [System.Windows.Forms.Clipboard]::SetImage($img)'
                )
                subprocess.run(
                    ["powershell", "-Command", ps_cmd],
                    check=False,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass

    def read_clipboard(self) -> str:
        if pyperclip is None:
            return ""
        try:
            text = pyperclip.paste() or ""
            return text[:4000]
        except Exception:
            return ""

    # ------------------------------------------------------------------ #
    # Estatisticas de sistema
    # ------------------------------------------------------------------ #
    def get_system_stats(self) -> Dict[str, float]:
        if psutil is None:
            return {"cpu": 0.0, "ram": 0.0}
        try:
            cpu = float(psutil.cpu_percent(interval=0.1))
            mem = psutil.virtual_memory()
            return {"cpu": cpu, "ram": float(mem.percent)}
        except Exception:
            return {"cpu": 0.0, "ram": 0.0}

    # ------------------------------------------------------------------ #
    # URLs e busca na web
    # ------------------------------------------------------------------ #
    def open_url(self, url: str) -> None:
        try:
            if sys.platform.startswith("linux"):
                subprocess.Popen(
                    ["xdg-open", url],
                    start_new_session=True,
                    close_fds=True,
                )
            elif sys.platform == "win32":
                os.startfile(url)  # type: ignore[attr-defined]
            else:
                webbrowser.open(url)
        except Exception:
            webbrowser.open(url)

    @staticmethod
    def _detached_kwargs() -> dict[str, Any]:
        """Flags de processo desacoplado (compartilhado por ``launch_app``/``open_urls``)."""
        kwargs: dict[str, Any] = {"close_fds": True}
        if sys.platform.startswith("linux"):
            kwargs["start_new_session"] = True
        elif sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        return kwargs

    @staticmethod
    def _is_direct_executable(argv: list[str] | None, method: str | None = None) -> bool:
        """Indica se ``argv`` aceita URLs como argumentos (1 processo, N abas).

        Aceita executáveis reais (``.exe``/binário no PATH/arquivo existente) e
        ``flatpak run <app_id>``. **Rejeita** atalhos ``.lnk``/``start-menu`` e
        lançadores que não repassam múltiplas URLs (``cmd /c start``, ``env``,
        ``gtk-launch``, ``xdg-open``...) — nesses casos o runner usa o fallback
        ``open_url`` aba por aba.
        """
        if not argv:
            return False
        program = str(argv[0] or "")
        name = Path(program.replace("\\", "/")).name.casefold()
        if not name or method == "start-menu" or name.endswith(".lnk"):
            return False
        if name in {
            "cmd", "cmd.exe", "start", "start.exe", "env", "sh", "bash", "zsh",
            "gtk-launch", "gio", "xdg-open", "open", "explorer", "explorer.exe",
        }:
            return False
        if name == "flatpak":
            return len(argv) >= 3 and argv[1] == "run"
        if name.endswith(".exe"):
            return True
        return Path(program).is_file() or bool(shutil.which(program))

    def _resolve_browser_argv(self, browser: str) -> tuple[list[str] | None, str]:
        """Resolve o navegador para um ``argv`` que aceita URLs como argumento."""
        argv, method = self.resolve_app_command(browser)
        if argv and self._is_direct_executable(argv, method):
            return list(argv), method or ""
        # ``resolve_app_command`` pode ter caído num atalho .lnk do Windows ou
        # num lançador que não repassa URLs: procura o executável real.
        key = self._canonical_app_key(browser)
        if sys.platform == "win32":
            for binary in self._windows_app_paths(key):
                if Path(binary).is_file():
                    return [str(binary)], "installation"
            # Shims/instalações fora de Program Files (scoop/winget/portátil):
            # procura o executável Windows real (msedge.exe/brave.exe/...) no PATH.
            for name in sorted(self._WINDOWS_APP_FILENAMES.get(key, set())):
                found = shutil.which(name)
                if found:
                    return [str(found)], "PATH"
        for executable in self._app_candidates(key)[0]:
            found = executable if Path(executable).is_file() else shutil.which(executable)
            if found:
                return [str(found)], "PATH"
        return None, ""

    def open_urls(self, urls: list[str], browser: str | None = None) -> tuple[bool, str]:
        """Abre várias URLs em **um único processo** do navegador informado.

        Retorna ``(ok, detalhe)``: ``True`` quando o lote foi despachado (o
        navegador abre todas as abas na mesma janela/instância) e ``False``
        quando não há executável direto utilizável — o chamador
        (``skills/routine_runner.py``) decide o fallback para :meth:`open_url`.
        Nunca usa atalho ``.lnk`` nem ``cmd /c start`` como host das URLs.
        """
        clean_urls = [str(url).strip() for url in (urls or []) if str(url).strip()]
        if not clean_urls:
            return True, ""
        program = str(browser or "").strip()
        if not program:
            return False, "Nenhum navegador informado."
        argv, method = self._resolve_browser_argv(program)
        if not argv:
            return False, f"Não encontrei executável de navegador para '{program}'."
        try:
            subprocess.Popen(list(argv) + clean_urls, **self._detached_kwargs())
            return True, method
        except (OSError, ValueError) as exc:
            print(f"[OS] Falha ao abrir abas em '{program}': {exc}", flush=True)
            return False, str(exc)

    def web_search(self, query: str, engine: str = "google") -> None:
        from urllib.parse import quote

        engines = {
            "google": "https://www.google.com/search?q=",
            "youtube": "https://www.youtube.com/results?search_query=",
            "github": "https://github.com/search?q=",
        }
        base = engines.get(engine, engines["google"])
        self.open_url(base + quote(query))

    # ------------------------------------------------------------------ #
    # Inicializacao com o sistema (autostart)
    # ------------------------------------------------------------------ #
    def set_autostart(self, enabled: bool) -> None:
        if sys.platform.startswith("linux"):
            self._autostart_linux(enabled)
        elif sys.platform == "win32":
            self._autostart_windows(enabled)

    def _autostart_linux(self, enabled: bool) -> None:
        autostart_dir = Path.home() / ".config" / "autostart"
        autostart_dir.mkdir(parents=True, exist_ok=True)
        desktop_file = autostart_dir / "backseatai.desktop"
        if enabled:
            if getattr(sys, "frozen", False):
                # Executável empacotado: abre o binário diretamente.
                exec_line = f'"{sys.executable}"'
            else:
                exe = shutil.which("python3") or "python3"
                main_py = str(Path(__file__).resolve().parent.parent / "main.py")
                exec_line = f"{exe} {main_py}"
            content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=BackseatAI\n"
                f"Exec={exec_line}\n"
                "Terminal=false\n"
                "Hidden=false\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
            desktop_file.write_text(content, encoding="utf-8")
        else:
            desktop_file.unlink(missing_ok=True)

    def _autostart_windows(self, enabled: bool) -> None:
        try:
            import winreg  # noqa: PLC0415
        except Exception:
            return
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            reg = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                key_path,
                0,
                winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
            )
            if enabled:
                if getattr(sys, "frozen", False):
                    command = f'"{sys.executable}"'
                else:
                    exe = shutil.which("python") or "python"
                    main_py = str(Path(__file__).resolve().parent.parent / "main.py").replace(
                        "/", "\\"
                    )
                    command = f'"{exe}" "{main_py}"'
                winreg.SetValueEx(
                    reg, "BackseatAI", 0, winreg.REG_SZ, command
                )
            else:
                try:
                    winreg.DeleteValue(reg, "BackseatAI")
                except FileNotFoundError:
                    pass
            winreg.CloseKey(reg)
        except Exception:
            pass