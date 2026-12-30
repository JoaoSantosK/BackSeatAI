"""Execução limpa de energia e fechamento gracioso de apps do usuário.

Módulo PyInstaller-first: usa apenas stdlib (``ctypes`` no Windows), ``psutil``
e ferramentas já presentes no desktop Linux (``wmctrl``/session managers).
Zero novas dependências externas e zero ``sudo``/``pkexec``.

Toda a E/S é injetável (``subprocess_runner``, ``which``, ``sleep``,
``psutil_module``, ``win_api``, ``getpid_fn``, ``getuid_fn``, ``platform_fn``,
``path_exists``) para permitir testes 100% offline/mocados, sem jamais executar
um comando real de desligamento/reinício ou fechar processos reais.

Regra de ouro: depois do período de graça **sempre** prosseguimos para o
comando de energia do SO (registrando o que ficou aberto). Nunca usamos ``/f``
no Windows nem ``SIGKILL`` no Linux, então apps com trabalho não salvo continuam
protegidos pelo próprio SO.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:  # dependência opcional no ambiente de testes
    import psutil as _psutil_module
except Exception:  # pragma: no cover - ambiente sem psutil
    _psutil_module = None  # type: ignore[assignment]


# Flag nativa do Windows que suprime a janela de console em chamadas utilitárias.
# Vale 0 fora do Windows para que ``subprocess`` continue aceitando o kwarg.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

COMMAND_TIMEOUT_SECONDS = 15
WM_CLOSE = 0x0010
GW_OWNER = 4
_POLL_INTERVAL_SECONDS = 0.25

# Classes de janela do shell/desktop do Windows que NUNCA devem receber WM_CLOSE.
WINDOWS_WINDOW_CLASS_DENYLIST = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "traynotifywnd",
        "windows.ui.core.corewindow",
    }
)

# Processos do Windows (shell/serviços/host de UWP) que NUNCA devem ser fechados.
WINDOWS_PROCESS_DENYLIST = frozenset(
    {
        "explorer", "dwm", "sihost", "ctfmon", "taskhostw", "searchhost",
        "startmenuexperiencehost", "shellexperiencehost", "lockapp", "csrss",
        "winlogon", "wininit", "smss", "services", "lsass", "lsaiso",
        "fontdrvhost", "spoolsv", "runtimebroker", "applicationframehost",
        "textinputhost", "systemsettings", "securityhealthsystray", "msmpeng",
    }
)

# Processos do desktop/sessão gráfica no Linux que NUNCA devem receber SIGTERM.
# Entradas terminadas em ``*`` funcionam como prefixo.
LINUX_PROCESS_DENYLIST = frozenset(
    {
        "cinnamon*", "muffin", "nemo-desktop", "gnome-shell", "mutter",
        "kwin*", "plasmashell", "xfwm4", "xfce4-session", "xfdesktop",
        "xorg", "xwayland", "systemd", "dbus-daemon", "dbus-broker",
        "pipewire*", "pulseaudio", "at-spi*", "upowerd", "polkitd",
        "networkmanager", "gdm*", "lightdm", "sddm", "backseatai",
    }
)

# Terminais: fechar um terminal mata o shell/sessão do usuário; só por opt-in.
LINUX_TERMINAL_NAMES = frozenset(
    {
        "gnome-terminal*", "gnome-terminal-server", "konsole", "xfce4-terminal",
        "cinnamon-terminal", "xterm", "kitty", "alacritty", "tilix",
        "terminator", "wezterm*", "foot",
    }
)

# Classes WM_CLASS do desktop/shell (nunca fechar, nunca resolver por classe).
# Comparação por prefixo (``*`` = startswith), sempre em minúsculas.
LINUX_DESKTOP_WINDOW_CLASSES = frozenset(
    {
        "nemo-desktop*", "cinnamon*", "muffin*", "gnome-shell*", "mutter*",
        "plasmashell*", "kwin*", "xfce4-panel*", "xfdesktop*", "xfwm4*",
        "xorg*", "xwayland*", "gnome-panel*", "mate-panel*", "lxpanel*",
        "desktop_window*", "xfce4-notifyd*",
    }
)

# Allowlist ESTRITA de apps de bandeja: únicos processos sem janela mapeada
# que podem receber SIGTERM (Linux) / WM_CLOSE nas suas janelas (Windows).
LINUX_TRAY_APP_ALLOWLIST = frozenset(
    {
        "discord", "spotify", "steam", "telegram-desktop", "slack",
        "vesktop", "armcord",
    }
)
LINUX_TRAY_FLATPAK_IDS = (
    "com.discordapp.discord", "com.spotify.client", "org.telegram.desktop",
    "com.slack.slack", "com.valentine.vesktop", "dev.vencord.vesktop",
    "com.valvesoftware.steam",
)
WINDOWS_TRAY_APP_ALLOWLIST = frozenset(
    {"discord", "spotify", "steam", "telegram", "slack", "vesktop"}
)

# wm_class (minúsculo) → (nomes exatos de processo/exe, substrings de cmdline).
# Usado quando o ``_NET_WM_PID`` da janela é inútil (0, inexistente ou PID de
# namespace Flatpak — ex.: Chrome com PID 2 = ``kthreadd`` no host).
LINUX_WM_CLASS_PROCESS_HINTS = (
    ("google-chrome", ("chrome", "google-chrome", "google-chrome-stable"), ("com.google.chrome",)),
    ("chromium", ("chromium", "chromium-browser"), ("org.chromium.chromium",)),
    ("discord", ("discord",), ("com.discordapp.discord",)),
    ("vesktop", ("vesktop",), ()),
    ("armcord", ("armcord",), ()),
    ("spotify", ("spotify",), ("com.spotify.client",)),
    ("vscode", ("code", "code-oss"), ("com.microsoft.vscode",)),
    ("firefox", ("firefox", "firefox-bin"), ()),
    ("navigator", ("firefox", "firefox-bin"), ()),
    ("telegram", ("telegram-desktop", "telegram"), ("org.telegram.desktop",)),
    ("slack", ("slack",), ("com.slack.slack",)),
)

# Binários genéricos que nunca devem entrar na allowlist derivada de ``*.desktop``.
LINUX_GENERIC_EXECUTABLES = frozenset(
    {"flatpak", "env", "sh", "bash", "python", "python3", "gio", "x-terminal-emulator"}
)

# Janela extra (s) de espera após os SIGTERM da fase B (nunca SIGKILL).
TRAY_SIGTERM_EXTRA_GRACE_SECONDS = 1.5

_UNSET = object()


@dataclass
class CloseReport:
    """Resultado do fechamento gracioso: quantos fecharam e quem ficou aberto."""

    closed: int = 0
    remaining: list[str] = field(default_factory=list)


class _CtypesWindowsAPI:
    """Wrapper fino de ``user32`` (EnumWindows/PostMessageW/IsWindow).

    Só é instanciado em ``sys.platform == "win32"`` (``ctypes.windll``/``wintypes``
    não existem em outras plataformas). Expõe primitivas simples para que o
    ``PowerService`` mantenha toda a lógica de filtragem testável sem Windows.
    """

    def __init__(self) -> None:
        import ctypes  # noqa: PLC0415 - apenas no Windows
        from ctypes import wintypes  # noqa: PLC0415

        self._ctypes = ctypes
        self._wintypes = wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32 = user32

        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostMessageW.restype = wintypes.BOOL

    def enum_windows(self) -> list[int]:
        handles: list[int] = []
        enum_proc = self._ctypes.WINFUNCTYPE(
            self._wintypes.BOOL, self._wintypes.HWND, self._wintypes.LPARAM
        )

        def _callback(hwnd, _lparam):  # noqa: ANN001 - assinatura nativa
            handles.append(int(hwnd))
            return True

        callback = enum_proc(_callback)
        self._user32.EnumWindows(callback, 0)
        return handles

    def is_window_visible(self, hwnd: int) -> bool:
        return bool(self._user32.IsWindowVisible(hwnd))

    def is_window(self, hwnd: int) -> bool:
        return bool(self._user32.IsWindow(hwnd))

    def get_window_owner(self, hwnd: int) -> int:
        return int(self._user32.GetWindow(hwnd, GW_OWNER) or 0)

    def get_window_text(self, hwnd: int) -> str:
        length = int(self._user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buffer = self._ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buffer, length + 1)
        return str(buffer.value or "")

    def get_window_class(self, hwnd: int) -> str:
        buffer = self._ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(hwnd, buffer, 256)
        return str(buffer.value or "")

    def get_window_pid(self, hwnd: int) -> int:
        pid = self._wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, self._ctypes.byref(pid))
        return int(pid.value)

    def post_close(self, hwnd: int) -> bool:
        return bool(self._user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))



class PowerService:
    """Fecha apps do usuário graciosamente e despacha energia (Windows/Linux)."""

    def __init__(
        self,
        *,
        config_manager=None,
        subprocess_runner=None,
        popen_factory=None,
        which=None,
        platform_fn=None,
        sleep=None,
        psutil_module=_UNSET,
        win_api=None,
        getpid_fn=None,
        getuid_fn=None,
        path_exists=None,
    ) -> None:
        self.config = config_manager
        self._run = subprocess_runner or subprocess.run
        self._popen = popen_factory or subprocess.Popen
        self._which = which or shutil.which
        self._platform = platform_fn or (lambda: sys.platform)
        self._sleep = sleep or time.sleep
        self._psutil = _psutil_module if psutil_module is _UNSET else psutil_module
        self._win_api = win_api
        self._getpid = getpid_fn or os.getpid
        self._getuid = getuid_fn or (lambda: os.getuid() if hasattr(os, "getuid") else -1)
        self._path_exists = path_exists or os.path.exists
        self._desktop_executables_cache: set[str] | None = None

    # ------------------------------------------------------------------ #
    # Utilidades
    # ------------------------------------------------------------------ #
    def current_platform(self) -> str:
        try:
            return str(self._platform() or "")
        except Exception:
            return ""

    def _config_get(self, key: str, default):
        if self.config is None:
            return default
        try:
            value = self.config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    @staticmethod
    def _matches_denylist(name: str, denylist) -> bool:
        if not name:
            return False
        lowered = name.strip().lower()
        for entry in denylist:
            if entry.endswith("*"):
                if lowered.startswith(entry[:-1]):
                    return True
            elif lowered == entry:
                return True
        return False

    def _protected_pids(self) -> set[int]:
        """pid atual + todos os ancestrais (nunca fechar o próprio app/launcher)."""
        protected: set[int] = set()
        try:
            protected.add(int(self._getpid()))
        except Exception:
            pass
        ps = self._psutil
        if ps is None:
            return protected
        try:
            proc = ps.Process(self._getpid())
            for parent in proc.parents():
                protected.add(int(parent.pid))
        except Exception:
            pass
        return protected

    def _process_name(self, pid: int) -> str:
        ps = self._psutil
        if ps is None:
            return ""
        try:
            name = str(ps.Process(pid).name() or "").strip().lower()
        except Exception:
            return ""
        # No Windows ``psutil.Process.name()`` inclui ".exe" (ex.: "explorer.exe").
        if name.endswith(".exe"):
            name = name[:-4]
        return name

    def _windows_pid_protected(self, pid: int, protected: set[int]) -> bool:
        if pid <= 0 or pid in protected:
            return True
        name = self._process_name(pid)
        if not name:
            return True  # processo morto/inacessível: não fechar
        return self._matches_denylist(name, WINDOWS_PROCESS_DENYLIST)

    def _linux_pid_protected(
        self, pid: int, protected: set[int], uid: int, proc=None
    ) -> bool:
        if pid <= 0 or pid in protected:
            return True
        ps = self._psutil
        target = proc
        if target is None:
            if ps is None:
                return True
            try:
                target = ps.Process(pid)
            except Exception:
                return True
        name = ""
        info = getattr(target, "info", None) or {}
        if isinstance(info, dict):
            name = str(info.get("name") or "").strip().lower()
        if not name:
            try:
                name = str(target.name() or "").strip().lower()
            except Exception:
                name = ""
        if not name:
            return True
        if self._matches_denylist(name, LINUX_PROCESS_DENYLIST):
            return True
        try:
            uids = info.get("uids") if isinstance(info, dict) else None
            if uids is None and hasattr(target, "uids"):
                uids = target.uids()
            if uids is None:
                return True
            real_uid = uids.real if hasattr(uids, "real") else uids[0]
            if int(real_uid) != int(uid):
                return True
        except Exception:
            return True  # sem certeza do dono: não fechar
        return False

    # ------------------------------------------------------------------ #
    # Fechamento gracioso
    # ------------------------------------------------------------------ #
    def close_user_apps(self, grace_seconds: float = 4.0) -> CloseReport:
        """Pede fechamento gracioso das janelas/apps do usuário (1 passada)."""
        try:
            grace = max(0.0, float(grace_seconds or 0.0))
        except (TypeError, ValueError):
            grace = 0.0
        platform = self.current_platform()
        try:
            if platform == "win32":
                return self._close_apps_windows(grace)
            if platform.startswith("linux"):
                return self._close_apps_linux(grace)
        except Exception as exc:  # nunca derruba o desligamento por falha de close
            print(f"[Power] Falha no fechamento gracioso de apps: {exc}", flush=True)
        return CloseReport(0, [])


    # -- Windows -------------------------------------------------------- #
    def _windows_api(self):
        if self._win_api is not None:
            return self._win_api
        if self.current_platform() != "win32":
            return None
        try:
            self._win_api = _CtypesWindowsAPI()
        except Exception as exc:
            print(f"[Power] API do Windows indisponível: {exc}", flush=True)
            self._win_api = None
        return self._win_api

    def _windows_tray_app_pids(self, protected: set[int]) -> set[int]:
        """PIDs de apps de bandeja da allowlist estrita (Windows, mesmo usuário)."""
        ps = self._psutil
        if ps is None:
            return set()
        found: set[int] = set()
        try:
            iterator = ps.process_iter(["pid", "name"])
        except Exception:
            return set()
        for proc in iterator:
            try:
                pid = int(getattr(proc, "pid", 0) or 0)
                if pid <= 0 or pid in protected:
                    continue
                info = getattr(proc, "info", None) or {}
                name = str(info.get("name") or "").strip().lower() if isinstance(info, dict) else ""
                if not name:
                    name = self._process_name(pid)
                if name.endswith(".exe"):
                    name = name[:-4]
                if name not in WINDOWS_TRAY_APP_ALLOWLIST:
                    continue
                if self._windows_pid_protected(pid, protected):
                    continue
                found.add(pid)
            except Exception:
                continue
        return found

    def _close_apps_windows(self, grace_seconds: float) -> CloseReport:
        api = self._windows_api()
        if api is None:
            return CloseReport(0, [])
        protected = self._protected_pids()
        targets: dict[int, tuple[int, str]] = {}
        for hwnd in api.enum_windows():
            try:
                hwnd_int = int(hwnd)
                if not api.is_window_visible(hwnd_int):
                    continue
                if int(api.get_window_owner(hwnd_int) or 0) != 0:
                    continue
                title = str(api.get_window_text(hwnd_int) or "").strip()
                if not title:
                    continue
                window_class = str(api.get_window_class(hwnd_int) or "").strip().lower()
                if window_class in WINDOWS_WINDOW_CLASS_DENYLIST:
                    continue
                pid = int(api.get_window_pid(hwnd_int) or 0)
                if self._windows_pid_protected(pid, protected):
                    continue
            except Exception:
                continue
            targets[hwnd_int] = (pid, title)

        # Bandeja: SOMENTE janelas (mesmo ocultas) de PIDs da allowlist estrita.
        # Nunca WM_CLOSE cego em janelas invisíveis de processos arbitrários
        # (evita derrubar helpers de driver/mouse/áudio).
        if bool(self._config_get("power_close_tray_apps", True)):
            tray_pids = self._windows_tray_app_pids(protected)
            if tray_pids:
                for hwnd in api.enum_windows():
                    try:
                        hwnd_int = int(hwnd)
                        if hwnd_int in targets:
                            continue
                        if int(api.get_window_owner(hwnd_int) or 0) != 0:
                            continue
                        pid = int(api.get_window_pid(hwnd_int) or 0)
                        if pid <= 0 or pid in protected or pid not in tray_pids:
                            continue
                        window_class = str(api.get_window_class(hwnd_int) or "").strip().lower()
                        if window_class in WINDOWS_WINDOW_CLASS_DENYLIST:
                            continue
                        title = str(api.get_window_text(hwnd_int) or "").strip()
                    except Exception:
                        continue
                    targets[hwnd_int] = (pid, title)

        if not targets:
            return CloseReport(0, [])
        for hwnd in targets:
            try:
                api.post_close(hwnd)  # 1 única passada de PostMessageW(WM_CLOSE)
            except Exception:
                continue
        closed = self._wait_windows_close(api, list(targets), grace_seconds)
        remaining = [
            title for hwnd, (_pid, title) in targets.items() if hwnd not in closed
        ]
        return CloseReport(closed=len(closed), remaining=remaining)

    def _wait_windows_close(self, api, hwnds: list[int], grace_seconds: float) -> set[int]:
        closed: set[int] = set()
        pending = list(hwnds)
        ticks = max(1, int(math.ceil(max(0.0, grace_seconds) / _POLL_INTERVAL_SECONDS)))
        for tick in range(ticks):
            still: list[int] = []
            for hwnd in pending:
                try:
                    alive = bool(api.is_window(hwnd))
                except Exception:
                    alive = False
                if alive:
                    still.append(hwnd)
                else:
                    closed.add(hwnd)
            pending = still
            if not pending or tick >= ticks - 1:
                break
            self._sleep(_POLL_INTERVAL_SECONDS)
        return closed


    # -- Linux (zero sudo) ---------------------------------------------- #
    def _desktop_gui_executables(self) -> set[str]:
        """Executáveis de apps gráficos declarados em ``*.desktop``."""
        if self._desktop_executables_cache is not None:
            return self._desktop_executables_cache
        names: set[str] = set()
        roots = [
            Path("/usr/share/applications"),
            Path("/usr/local/share/applications"),
            Path("/var/lib/flatpak/exports/share/applications"),
            Path.home() / ".local/share/applications",
            Path.home() / ".local/share/flatpak/exports/share/applications",
        ]
        for root in roots:
            try:
                entries = sorted(root.glob("*.desktop"))[:400]
            except Exception:
                continue
            for entry in entries:
                try:
                    text = entry.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                for line in text.splitlines():
                    if line.startswith("Exec="):
                        raw = line[len("Exec="):].strip()
                        if not raw:
                            continue
                        exe = raw.split()[0].strip('"').strip("'")
                        base = os.path.basename(exe).lower()
                        # Binários genéricos (ex.: ``Exec=flatpak run ...``) nunca
                        # podem virar alvo: casariam qualquer app Flatpak.
                        if base and base not in LINUX_GENERIC_EXECUTABLES:
                            names.add(base)
                        break
        self._desktop_executables_cache = names
        return names

    def _close_apps_linux(self, grace_seconds: float) -> CloseReport:
        if self._which("wmctrl"):
            rows = self._wmctrl_rows()
            if rows is not None:
                return self._close_apps_linux_wmctrl(rows, grace_seconds)
        return self._close_apps_linux_psutil(grace_seconds)

    def _wmctrl_rows(self):
        """Lista janelas via ``wmctrl -lpx`` (fallback ``-lp``).

        Cada linha vira ``(win_id, pid, title, wm_class)``; no fallback sem
        ``-x`` o ``wm_class`` fica vazio. ``None`` = nenhum comando funcionou
        (usar fallback psutil).
        """
        for argv, has_class in (
            (["wmctrl", "-lpx"], True),
            (["wmctrl", "-lp"], False),
        ):
            try:
                result = self._run(
                    argv,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                continue
            if getattr(result, "returncode", 1) != 0:
                continue
            stdout = str(getattr(result, "stdout", "") or "")
            return self._parse_wmctrl_rows(stdout, has_class)
        return None

    @staticmethod
    def _parse_wmctrl_rows(stdout: str, has_class: bool) -> list[tuple[str, int, str, str]]:
        """Interpreta a saída literal do wmctrl em tuplas de 4 campos."""
        rows: list[tuple[str, int, str, str]] = []
        for line in stdout.splitlines():
            parts = line.split(None, 5 if has_class else 4)
            if has_class:
                # win_id desktop pid wm_class host [title...]
                if len(parts) < 5:
                    continue
                pid_raw = parts[2]
                wm_class = parts[3]
                title = parts[5].strip() if len(parts) > 5 else ""
            else:
                # win_id desktop pid host [title...]
                if len(parts) < 4:
                    continue
                pid_raw = parts[2]
                wm_class = ""
                title = parts[4].strip() if len(parts) > 4 else ""
            try:
                pid = int(pid_raw)
            except (TypeError, ValueError):
                continue
            rows.append(
                (str(parts[0]).lower(), pid, title, str(wm_class or "").strip().lower())
            )
        return rows

    @staticmethod
    def _unpack_wmctrl_row(row) -> tuple[str, int, str, str]:
        """Aceita tuplas de 3 (legado) ou 4 campos."""
        if len(row) >= 4:
            win_id, pid, title, wm_class = row[0], row[1], row[2], row[3]
        else:
            win_id, pid, title = row[0], row[1], row[2]
            wm_class = ""
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            pid_int = 0
        return str(win_id).lower(), pid_int, str(title or ""), str(wm_class or "").lower()

    @classmethod
    def _is_desktop_window_class(cls, wm_class: str) -> bool:
        value = str(wm_class or "").strip().lower()
        if not value:
            return False
        return cls._matches_denylist(value, LINUX_DESKTOP_WINDOW_CLASSES)

    def _linux_window_pid_state(
        self, pid: int, protected: set[int], uid: int, close_terminals: bool = False
    ) -> str:
        """Classifica o ``_NET_WM_PID`` da janela.

        Retorna ``ok`` | ``protected`` | ``denylist`` | ``foreign`` | ``unknown``.
        ``foreign``/``unknown`` (ex.: Flatpak Chrome publica PID 2, que no host é
        ``kthreadd`` uid 0) pedem resolução alternativa pelo ``wm_class``.
        """
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return "unknown"
        if pid_int <= 0:
            return "unknown"
        if pid_int in protected:
            return "protected"
        ps = self._psutil
        if ps is None:
            return "unknown"
        try:
            proc = ps.Process(pid_int)
            name = str(proc.name() or "").strip().lower()
            uids = proc.uids()
        except Exception:
            return "unknown"
        if not name:
            return "unknown"
        if self._matches_denylist(name, LINUX_PROCESS_DENYLIST):
            return "denylist"
        if not close_terminals and self._matches_denylist(name, LINUX_TERMINAL_NAMES):
            return "denylist"
        try:
            real_uid = uids.real if hasattr(uids, "real") else uids[0]
        except Exception:
            return "unknown"
        if int(real_uid) != int(uid):
            return "foreign"
        return "ok"

    @staticmethod
    def _linux_class_hints(wm_class: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        value = str(wm_class or "").strip().lower()
        if not value:
            return (), ()
        exact_names: list[str] = []
        cmd_tokens: list[str] = []
        for token, names, substrings in LINUX_WM_CLASS_PROCESS_HINTS:
            if token in value:
                exact_names.extend(names)
                cmd_tokens.extend(substrings)
        return tuple(dict.fromkeys(exact_names)), tuple(dict.fromkeys(cmd_tokens))

    def _resolve_linux_pids_by_window_class(
        self, wm_class: str, protected: set[int], uid: int, close_terminals: bool = False
    ) -> set[int]:
        """Resolve PIDs reais do usuário a partir do ``wm_class`` (Flatpak etc.)."""
        exact_names, cmd_tokens = self._linux_class_hints(wm_class)
        if not exact_names and not cmd_tokens:
            return set()
        ps = self._psutil
        if ps is None:
            return set()
        resolved: set[int] = set()
        try:
            iterator = ps.process_iter(["pid", "name", "uids", "exe", "cmdline"])
        except Exception:
            return set()
        for proc in iterator:
            try:
                pid = int(getattr(proc, "pid", 0) or 0)
                if pid <= 0 or pid in protected:
                    continue
                if self._linux_pid_protected(pid, protected, uid, proc=proc):
                    continue
                info = getattr(proc, "info", None) or {}
                name = (
                    str(info.get("name") or "").strip().lower()
                    if isinstance(info, dict)
                    else ""
                )
                if not name:
                    try:
                        name = str(proc.name() or "").strip().lower()
                    except Exception:
                        name = ""
                if not close_terminals and self._matches_denylist(name, LINUX_TERMINAL_NAMES):
                    continue
                exe = self._process_exe_key(proc, info)
                cmdline = info.get("cmdline") if isinstance(info, dict) else None
                joined = (
                    " ".join(str(part) for part in cmdline).lower()
                    if isinstance(cmdline, (list, tuple))
                    else ""
                )
                if name in exact_names or exe in exact_names:
                    resolved.add(pid)
                    continue
                if cmd_tokens and any(token in joined for token in cmd_tokens):
                    resolved.add(pid)
            except Exception:
                continue
        return resolved

    def _linux_tray_app_pids(self, protected: set[int], uid: int) -> set[int]:
        """PIDs de apps de bandeja da allowlist estrita (mesmo uid)."""
        ps = self._psutil
        if ps is None:
            return set()
        found: set[int] = set()
        try:
            iterator = ps.process_iter(["pid", "name", "uids", "exe", "cmdline"])
        except Exception:
            return set()
        for proc in iterator:
            try:
                pid = int(getattr(proc, "pid", 0) or 0)
                if pid <= 0 or pid in protected:
                    continue
                if self._linux_pid_protected(pid, protected, uid, proc=proc):
                    continue
                info = getattr(proc, "info", None) or {}
                name = (
                    str(info.get("name") or "").strip().lower()
                    if isinstance(info, dict)
                    else ""
                )
                if not name:
                    try:
                        name = str(proc.name() or "").strip().lower()
                    except Exception:
                        name = ""
                exe = self._process_exe_key(proc, info)
                if name in LINUX_TRAY_APP_ALLOWLIST or exe in LINUX_TRAY_APP_ALLOWLIST:
                    found.add(pid)
                    continue
                cmdline = info.get("cmdline") if isinstance(info, dict) else None
                joined = (
                    " ".join(str(part) for part in cmdline).lower()
                    if isinstance(cmdline, (list, tuple))
                    else ""
                )
                if any(app_id in joined for app_id in LINUX_TRAY_FLATPAK_IDS):
                    found.add(pid)
            except Exception:
                continue
        return found

    def _close_apps_linux_wmctrl(self, rows, grace_seconds: float) -> CloseReport:
        protected = self._protected_pids()
        uid = int(self._getuid())
        close_terminals = bool(self._config_get("power_close_terminal_apps", False))
        close_tray = bool(self._config_get("power_close_tray_apps", True))
        windows: list[tuple[str, str]] = []
        target_pids: set[int] = set()
        for row in rows:
            win_id, pid, title, wm_class = self._unpack_wmctrl_row(row)
            if self._is_desktop_window_class(wm_class):
                continue
            state = self._linux_window_pid_state(pid, protected, uid, close_terminals)
            if state == "ok":
                windows.append((win_id, title))
                target_pids.add(int(pid))
                continue
            if state in ("protected", "denylist"):
                continue
            resolved = self._resolve_linux_pids_by_window_class(
                wm_class, protected, uid, close_terminals=close_terminals
            )
            if not resolved:
                continue
            windows.append((win_id, title))
            target_pids.update(resolved)
        if close_tray:
            target_pids.update(self._linux_tray_app_pids(protected, uid))
        if not windows and not target_pids:
            return CloseReport(0, [])
        # Fase A: pedido gracioso de fechamento de janela (1 única passada).
        for win_id, _title in windows:
            try:
                self._run(
                    ["wmctrl", "-ic", win_id],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                continue
        # Aguarda a graça monitorando os PROCESSOS (não apenas a janela sumir).
        alive = self._wait_linux_processes(target_pids, grace_seconds)
        # Fase B: SIGTERM apenas (NUNCA SIGKILL) para os apps que continuaram
        # vivos após a graça (ex.: Discord minimizado para a bandeja).
        for pid in sorted(alive):
            proc = self._linux_proc_if_closable(pid, protected, uid, close_terminals)
            if proc is None:
                continue
            try:
                proc.terminate()
            except Exception:
                continue
        still = (
            self._wait_linux_processes(alive, TRAY_SIGTERM_EXTRA_GRACE_SECONDS)
            if alive
            else set()
        )
        closed = len(target_pids - still)
        remaining = [self._linux_pid_label(pid) for pid in sorted(still)]
        return CloseReport(closed=max(0, closed), remaining=remaining)

    def _linux_proc_if_closable(
        self, pid: int, protected: set[int], uid: int, close_terminals: bool
    ):
        """Revalida o PID antes do SIGTERM (ancestrais/denylist/uid)."""
        state = self._linux_window_pid_state(pid, protected, uid, close_terminals)
        if state != "ok":
            return None
        ps = self._psutil
        if ps is None:
            return None
        try:
            return ps.Process(int(pid))
        except Exception:
            return None

    def _linux_pid_alive(self, pid: int) -> bool:
        ps = self._psutil
        if ps is None:
            return False
        try:
            proc = ps.Process(int(pid))
            return bool(proc.is_running()) and proc.status() != "zombie"
        except Exception:
            return False

    def _wait_linux_processes(self, pids, grace_seconds: float) -> set[int]:
        pending = {int(pid) for pid in pids if int(pid) > 0}
        if not pending:
            return set()
        interval = _POLL_INTERVAL_SECONDS
        ticks = max(1, int(math.ceil(max(0.0, grace_seconds) / interval)))
        for tick in range(ticks):
            pending = {pid for pid in pending if self._linux_pid_alive(pid)}
            if not pending:
                return set()
            if tick >= ticks - 1:
                break
            self._sleep(interval)
        return {pid for pid in pending if self._linux_pid_alive(pid)}

    def _linux_pid_label(self, pid: int) -> str:
        ps = self._psutil
        if ps is not None:
            try:
                name = str(ps.Process(int(pid)).name() or "").strip()
                if name:
                    return name
            except Exception:
                pass
        return f"pid {pid}"


    def _close_apps_linux_psutil(self, grace_seconds: float) -> CloseReport:
        """Fallback sem wmctrl: SIGTERM apenas em apps gráficos do mesmo uid."""
        ps = self._psutil
        if ps is None:
            return CloseReport(0, [])
        protected = self._protected_pids()
        uid = int(self._getuid())
        close_terminals = bool(self._config_get("power_close_terminal_apps", False))
        gui_names = self._desktop_gui_executables()
        targets: list[tuple[object, str]] = []
        try:
            iterator = ps.process_iter(["pid", "name", "uids", "exe", "cmdline"])
        except Exception:
            return CloseReport(0, [])
        for proc in iterator:
            try:
                pid = int(getattr(proc, "pid", 0) or 0)
                info = getattr(proc, "info", None) or {}
                name = str(info.get("name") or "").strip().lower() if isinstance(info, dict) else ""
                if not close_terminals and self._matches_denylist(name, LINUX_TERMINAL_NAMES):
                    continue
                if self._linux_pid_protected(pid, protected, uid, proc=proc):
                    continue
                exe = self._process_exe_key(proc, info)
                if not exe or exe not in gui_names:
                    continue
            except Exception:
                continue
            targets.append((proc, name))
        if not targets:
            return CloseReport(0, [])
        for proc, _name in targets:
            try:
                proc.terminate()  # SIGTERM apenas; NUNCA kill()/SIGKILL
            except Exception:
                continue
        remaining = self._wait_processes_exit(
            [proc for proc, _ in targets], grace_seconds
        )
        return CloseReport(closed=len(targets) - len(remaining), remaining=remaining)

    @staticmethod
    def _process_exe_key(proc, info: dict) -> str:
        exe = str(info.get("exe") or "").strip() if isinstance(info, dict) else ""
        if not exe:
            cmdline = info.get("cmdline") if isinstance(info, dict) else None
            if isinstance(cmdline, (list, tuple)) and cmdline:
                exe = str(cmdline[0] or "").strip()
        if not exe:
            try:
                exe = str(proc.exe() or "").strip()
            except Exception:
                exe = ""
        return os.path.basename(exe).lower() if exe else ""

    def _wait_processes_exit(self, procs, grace_seconds: float) -> list[str]:
        remaining = list(procs)
        interval = _POLL_INTERVAL_SECONDS
        ticks = max(1, int(math.ceil(max(0.0, grace_seconds) / interval)))
        for tick in range(ticks):
            still = []
            for proc in remaining:
                try:
                    alive = bool(proc.is_running()) and proc.status() != "zombie"
                except Exception:
                    alive = False
                if alive:
                    still.append(proc)
            remaining = still
            if not remaining or tick >= ticks - 1:
                break
            self._sleep(interval)
        return [self._process_label(proc) for proc in remaining]

    @staticmethod
    def _process_label(proc) -> str:
        try:
            info = getattr(proc, "info", None) or {}
            if isinstance(info, dict) and info.get("name"):
                return str(info["name"])
        except Exception:
            pass
        return f"pid {getattr(proc, 'pid', '?')}"


    # ------------------------------------------------------------------ #
    # Execução limpa de energia
    # ------------------------------------------------------------------ #
    def _resolve_windows_shutdown_exe(self) -> str:
        system_root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidate = os.path.join(system_root, "System32", "shutdown.exe")
        try:
            if self._path_exists(candidate):
                return candidate
        except Exception:
            pass
        return "shutdown"

    def execute(self, action: str) -> tuple[bool, str]:
        """Despacha ``shutdown``/``restart`` limpos. Retorna ``(ok, detalhe)``."""
        act = str(action or "").strip().lower()
        if act not in ("shutdown", "restart"):
            return False, f"Ação de energia não suportada: {act or 'vazia'}"
        platform = self.current_platform()
        if platform == "win32":
            return self._execute_windows(act)
        if platform.startswith("linux"):
            return self._execute_linux(act)
        return False, f"Plataforma não suportada para energia: {platform or 'desconhecida'}"

    def _execute_windows(self, action: str) -> tuple[bool, str]:
        exe = self._resolve_windows_shutdown_exe()
        flag = "/s" if action == "shutdown" else "/r"
        # Tokens SEPARADOS (nunca "/t 0" como token único) e SEM /f.
        return self._run_power_command(
            [exe, flag, "/t", "0"],
            creationflags=CREATE_NO_WINDOW,
        )

    def cancel_os_schedule(self) -> tuple[bool, str]:
        """Cancela agendamento legado do SO (best-effort, sem elevação)."""
        platform = self.current_platform()
        if platform == "win32":
            exe = self._resolve_windows_shutdown_exe()
            # Sem argumento vazio: shutdown /a nao aceita operandos.
            return self._run_power_command([exe, "/a"], creationflags=CREATE_NO_WINDOW)
        if platform.startswith("linux"):
            ok, msg = self._run_power_command(
                ["/sbin/shutdown", "-c"], start_new_session=True
            )
            if ok:
                return True, msg
            return self._run_power_command(["shutdown", "-c"], start_new_session=True)
        return False, f"Plataforma não suportada para energia: {platform or 'desconhecida'}"

    @staticmethod
    def _linux_power_chain(action: str) -> list[list[str]]:
        """Cadeia principal: APENAS comandos síncronos com ``rc`` confiável.

        ``cinnamon-session-quit``/``gnome-session-quit``/``xfce4-session-logout``
        são fire-and-forget (saem com ``rc=0`` logo após despachar o pedido ao
        D-Bus, sem aplicar ``--no-prompt`` a shutdown/reboot) e por isso ficam
        FORA da cadeia de sucesso (ver ``_linux_session_fallback_chain``).
        """
        if action == "shutdown":
            return [
                ["systemctl", "poweroff", "--no-wall"],
                ["loginctl", "poweroff"],
                [
                    "dbus-send", "--system", "--print-reply",
                    "--dest=org.freedesktop.login1", "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager.PowerOff", "boolean:false",
                ],
                ["/sbin/shutdown", "-h", "now"],
            ]
        return [
            ["systemctl", "reboot", "--no-wall"],
            ["loginctl", "reboot"],
            [
                "dbus-send", "--system", "--print-reply",
                "--dest=org.freedesktop.login1", "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager.Reboot", "boolean:false",
            ],
            ["/sbin/shutdown", "-r", "now"],
        ]

    @staticmethod
    def _linux_session_fallback_chain(action: str) -> list[list[str]]:
        """Último recurso absoluto: só quando NENHUM comando síncrono existe.

        O ``rc=0`` destes comandos NÃO comprova desligamento (pedido assíncrono
        ao session manager); a mensagem de sucesso deixa isso explícito.
        """
        if action == "shutdown":
            return [
                ["cinnamon-session-quit", "--power-off", "--no-prompt"],
                ["gnome-session-quit", "--power-off", "--no-prompt"],
                ["xfce4-session-logout", "--halt"],
            ]
        return [
            ["cinnamon-session-quit", "--reboot", "--no-prompt"],
            ["gnome-session-quit", "--reboot", "--no-prompt"],
            ["xfce4-session-logout", "--reboot"],
        ]

    def _linux_inhibitor_diagnostics(self) -> str:
        """Best-effort: descreve inibidores de shutdown/reboot (somente leitura)."""
        try:
            if not self._which("systemd-inhibit"):
                return ""
            result = self._run(
                ["systemd-inhibit", "--list", "--no-pager"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return ""
        if getattr(result, "returncode", 1) != 0:
            return ""
        lines = [
            line
            for line in str(getattr(result, "stdout", "") or "").splitlines()
            if line.strip()
        ]
        if len(lines) <= 1:
            return ""
        interesting = [
            " ".join(line.split())
            for line in lines[1:]
            if "shutdown" in line.lower() or "reboot" in line.lower()
        ]
        return " | ".join(interesting[:3])

    def _execute_linux(self, action: str) -> tuple[bool, str]:
        errors: list[str] = []
        attempted = False
        for command in self._linux_power_chain(action):
            try:
                if not self._which(command[0]):
                    continue
            except Exception:
                continue
            attempted = True
            ok, msg = self._run_power_command(command, start_new_session=True)
            if ok:
                return True, msg
            errors.append(msg)
            print(f"[Power] Fallback Linux falhou: {msg}", flush=True)
        if attempted:
            # Houve comando síncrono e ele falhou (ex.: inibidor de shutdown):
            # reportar o erro real com diagnóstico — NUNCA mascarar com rc=0 de
            # session manager fire-and-forget.
            diagnostics = self._linux_inhibitor_diagnostics()
            detail = "; ".join(errors) if errors else "nenhum comando de energia disponível"
            if diagnostics:
                detail = f"{detail} [inibidores: {diagnostics}]"
            return False, detail
        # Nenhum comando síncrono disponível no sistema: último recurso absoluto.
        for command in self._linux_session_fallback_chain(action):
            try:
                if not self._which(command[0]):
                    continue
            except Exception:
                continue
            ok, msg = self._run_power_command(command, start_new_session=True)
            if ok:
                print(
                    f"[Power] Fallback de sessão usado (rc=0 não verificável): {msg}",
                    flush=True,
                )
                return True, (
                    f"{msg} (fallback de sessão; pedido assíncrono não verificável)"
                )
            errors.append(msg)
            print(f"[Power] Fallback Linux falhou: {msg}", flush=True)
        detail = "; ".join(errors) if errors else "nenhum comando de energia disponível"
        return False, detail

    def _run_power_command(
        self,
        args: list[str],
        *,
        creationflags=None,
        start_new_session: bool = False,
    ) -> tuple[bool, str]:
        argv = [str(item) for item in args]
        if any(token in ("sudo", "pkexec") for token in argv):
            return False, "Comando de energia bloqueado: elevação não é permitida."
        kwargs = {
            "check": False,
            "capture_output": True,
            "text": True,
            "timeout": COMMAND_TIMEOUT_SECONDS,
            "close_fds": True,
        }
        if creationflags is not None:
            kwargs["creationflags"] = creationflags
        if start_new_session:
            kwargs["start_new_session"] = True
        try:
            result = self._run(argv, **kwargs)
        except FileNotFoundError:
            return False, f"Executável não encontrado: {argv[0]}"
        except Exception as exc:
            return False, f"Falha ao executar {argv[0]}: {exc}"
        rc = getattr(result, "returncode", 1)
        if rc == 0:
            return True, " ".join(argv)
        detail = str(getattr(result, "stderr", "") or "").strip() or str(
            getattr(result, "stdout", "") or ""
        ).strip()
        message = f"{argv[0]} retornou código {rc}"
        if detail:
            message = f"{message}: {detail}"
        return False, message

