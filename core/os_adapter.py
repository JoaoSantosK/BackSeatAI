from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from skills.text_normalizer import APP_VARIANTS, canonicalize_app_name, normalize_words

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


# ---------------------------------------------------------------------- #
# Índice unificado de aplicativos (v1.4.1)
#
# A MESMA fonte alimenta o dropdown de Apps (``list_installed_apps``) e a
# resolução/execução (``resolve_app_command`` / ``launch_app``). Isso é o
# invariante de round-trip: todo nome sugerido na UI precisa ser lançável.
# ---------------------------------------------------------------------- #
#: TTL do índice em memória (segundos).
APP_INDEX_TTL = 120.0

#: Variáveis que nunca devem vazar para apps externos (PyInstaller/venv).
_ENV_STRIP_KEYS = (
    "PYTHONHOME",
    "PYTHONPATH",
    "QT_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "QT_QPA_PLATFORM",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "VIRTUAL_ENV",
)

#: Ruído do Menu Iniciar / Uninstall que nunca deve aparecer como "app".
_APP_NOISE_RE = re.compile(
    r"uninstall|desinstalar|desinstalacao|\bhelp\b|ajuda|manual|readme|leia-?me|"
    r"documentation|documentacao|website|homepage|release notes|notas de versao|"
    r"licen[cs]e|licenca|\bsetup\b|repair|reparar|modify|modificar|\bupdate\b|"
    r"atualizacao|troubleshoot|diagnostico",
    re.IGNORECASE,
)

#: Entradas de "Uninstall" que são updates/hotfixes/redistributáveis/drivers.
_UNINSTALL_NOISE_RE = re.compile(
    r"\bupdate for\b|hotfix|\bkb\d{5,}\b|redistributable|runtime|driver|\bsdk\b|"
    r"visual c\+\+|directx|\.net|microsoft edge webview|security platform|"
    r"atualizacao|\bpatch\b|language pack|componente",
    re.IGNORECASE,
)

#: Binários de manutenção que jamais podem ser "o app" (nunca abrir desinstalador).
_MAINTENANCE_EXE_RE = re.compile(
    r"^(?:unins|uninstall|setup|msiexec|update|updater|crashpad|helper|elevate|"
    r"repair|install)",
    re.IGNORECASE,
)

#: Apelidos canônicos -> variantes normalizadas (fonte: ``skills.text_normalizer``).
_APP_VARIANT_ALIASES: dict[str, frozenset[str]] = {}


def _normalize_app_key(text: str) -> str:
    """Chave de comparação de apps: sem acento, minúscula e **sem pontuação**.

    ``"org.gnome.Terminal"`` -> ``"org gnome terminal"``; ``"Date & Time"`` ->
    ``"date time"``; ``"transmission-gtk"`` -> ``"transmission gtk"``. Normalizar
    os DOIS lados (índice e consulta) é o que corrige o round-trip do Linux.
    """
    try:
        return normalize_words(str(text or ""))
    except Exception:
        return str(text or "").strip().casefold()


for _canonical_app, _app_variants in APP_VARIANTS.items():
    _APP_VARIANT_ALIASES[_canonical_app] = frozenset(
        _normalize_app_key(_variant) for _variant in _app_variants
    )
    _APP_VARIANT_ALIASES[_canonical_app] |= {_normalize_app_key(_canonical_app)}


def _log_event(message: str) -> None:
    """``[OS]`` no stdout **e** no ``logs/backseatai.log`` (nunca levanta)."""
    try:
        print(message, flush=True)
    except Exception:
        pass
    try:
        from core.win_runtime import append_log_line  # noqa: PLC0415

        append_log_line(message)
    except Exception:
        pass


def _normalize_env_path(value: str) -> str:
    """Normaliza uma entrada de ``PATH`` para comparação determinística.

    O ambiente saneado é consumido apenas no Linux (``PATH`` com separador
    ``:`` e paths POSIX), mas a suíte roda também em hosts Windows de CI:
    normaliza sempre com ``/`` e sem barra final (em vez de ``os.path.normpath``,
    que viraria ``\\`` no Windows) e aplica ``casefold`` só em ``win32``.
    """
    text = str(value or "").strip().replace("\\", "/")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text.casefold() if sys.platform == "win32" else text


def _clean_subprocess_env() -> dict[str, str] | None:
    """Ambiente saneado para lançar apps externos no Linux (PyInstaller/venv).

    * restaura ``LD_LIBRARY_PATH`` a partir de ``LD_LIBRARY_PATH_ORIG`` (ou
      remove a variável quando ela aponta para o bundle ``_MEI`` do PyInstaller);
    * remove ``PYTHONHOME``/``PYTHONPATH``/``QT_*``/``VIRTUAL_ENV``;
    * tira o ``bin`` do virtualenv do ``PATH`` para que wrappers do sistema
      (``gnome-terminal``, ``flatpak``, ``code``) achem o ``python3`` do SO.

    Retorna ``None`` quando o ambiente está vazio (o ``Popen`` herda o atual).
    """
    try:
        env = dict(os.environ)
    except Exception:
        return None
    if not env:
        return None

    original_ld = env.get("LD_LIBRARY_PATH_ORIG")
    if original_ld is not None:
        env["LD_LIBRARY_PATH"] = original_ld
    else:
        ld_path = str(env.get("LD_LIBRARY_PATH", "") or "")
        mei_dir = str(getattr(sys, "_MEIPASS", "") or "")
        if ld_path and ("_MEI" in ld_path or (mei_dir and mei_dir in ld_path)):
            env.pop("LD_LIBRARY_PATH", None)

    for key in _ENV_STRIP_KEYS:
        env.pop(key, None)

    # ``PATH`` do subprocesso é POSIX: separador ``:`` e diretórios com ``/``
    # mesmo quando este módulo roda num runner Windows (nunca ``os.pathsep``/``Path``).
    path_sep = ":"
    venv_roots: list[str] = []
    prefix = str(getattr(sys, "prefix", "") or "")
    base_prefix = str(getattr(sys, "base_prefix", prefix) or prefix)
    venv_env = str(os.environ.get("VIRTUAL_ENV", "") or "")
    if prefix and (prefix != base_prefix or venv_env):
        venv_roots.append(prefix)
    if venv_env:
        venv_roots.append(venv_env)
    venv_bin_dirs = {
        _normalize_env_path(f"{root}/{leaf}")
        for root in venv_roots
        for leaf in ("bin", "Scripts")
    }

    raw_path = str(env.get("PATH", "") or "")
    if raw_path and venv_bin_dirs:
        keep = [
            item
            for item in raw_path.split(path_sep)
            if item and _normalize_env_path(item) not in venv_bin_dirs
        ]
        if keep:
            env["PATH"] = path_sep.join(keep)
    return env


@dataclass(frozen=True)
class AppRecord:
    """Um app instalado com o **mesmo** caminho para listar, resolver e lançar."""

    name: str
    argv: tuple[str, ...] = ()
    method: str = ""
    key: str = ""
    aliases: tuple[str, ...] = ()
    verified: bool = True
    launch_target: str | None = None
    env: tuple[tuple[str, str], ...] = ()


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
        # Índice unificado (round-trip listagem -> execução) com TTL e prefetch.
        self._app_index_lock = threading.RLock()
        self._app_index_cache: tuple[float, list[AppRecord]] | None = None
        self._app_alias_cache: dict[str, AppRecord] | None = None
        self._app_prefetch_lock = threading.Lock()
        self._app_prefetch_thread: threading.Thread | None = None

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
            # Atalho: quando o nome já existe no índice na forma normalizada, o
            # fuzzy sobre 200+ nomes devolveria exatamente ele (custa ~190 ms).
            normalized = _normalize_app_key(app_name)
            alias_map = self.__dict__.get("_app_alias_cache")
            if alias_map and normalized and normalized in alias_map:
                name = normalized
            else:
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
        """Nomes/aliases descobertos (usado pelo fuzzy do ``text_normalizer``)."""
        cached = self.__dict__.get("_desktop_name_cache")
        if cached is not None:
            return cached
        names: list[str] = []
        seen: set[str] = set()
        for record in self._app_index():
            for value in (record.name, *record.aliases):
                text = str(value or "").strip()
                key = text.casefold()
                if not text or key in seen:
                    continue
                seen.add(key)
                names.append(text)
        self._desktop_name_cache = names
        return names

    # ------------------------------------------------------------------ #
    # Índice unificado de apps (round-trip listagem <-> execução)
    # ------------------------------------------------------------------ #
    def _index_lock(self) -> threading.RLock:
        """Lock do índice criado sob demanda (``object.__new__`` em testes)."""
        lock = self.__dict__.get("_app_index_lock")
        if lock is None:
            lock = threading.RLock()
            self._app_index_lock = lock
        return lock

    def _app_index(self, max_wait: float | None = None) -> list[AppRecord]:
        """Índice de apps com TTL (:data:`APP_INDEX_TTL`).

        ``max_wait=None`` (default) constrói de forma síncrona quando o cache
        expirou. Com ``max_wait`` (ex.: ``0.05`` na thread Qt) dispara o prefetch
        em background e espera no máximo o tempo informado — a UI nunca fica
        presa numa varredura de disco.
        """
        cached = self.__dict__.get("_app_index_cache")
        if cached is not None and (time.monotonic() - cached[0]) < APP_INDEX_TTL:
            return cached[1]
        if max_wait is None:
            with self._index_lock():
                cached = self.__dict__.get("_app_index_cache")
                if cached is not None and (time.monotonic() - cached[0]) < APP_INDEX_TTL:
                    return cached[1]
                records = self._build_app_index()
                names_with_games, names_apps_only = self._installed_name_lists(records)
                self._app_index_cache = (
                    time.monotonic(),
                    records,
                    names_with_games,
                    names_apps_only,
                )
                self._app_alias_cache = self._alias_map(records)
                return records
        self.prefetch_app_index()
        deadline = time.monotonic() + max(0.0, float(max_wait))
        while time.monotonic() < deadline:
            cached = self.__dict__.get("_app_index_cache")
            if cached is not None and (time.monotonic() - cached[0]) < APP_INDEX_TTL:
                return cached[1]
            time.sleep(0.005)
        cached = self.__dict__.get("_app_index_cache")
        return cached[1] if cached else []

    def prefetch_app_index(self) -> None:
        """Aquece o índice numa thread daemon (nunca bloqueia a thread Qt)."""
        cached = self.__dict__.get("_app_index_cache")
        if cached is not None and (time.monotonic() - cached[0]) < APP_INDEX_TTL:
            return
        lock = self.__dict__.get("_app_prefetch_lock")
        if lock is None:
            lock = threading.Lock()
            self._app_prefetch_lock = lock
        with lock:
            current = self.__dict__.get("_app_prefetch_thread")
            if current is not None and current.is_alive():
                return
            worker = threading.Thread(
                target=self._prefetch_app_index_worker,
                name="BackseatAppIndex",
                daemon=True,
            )
            self._app_prefetch_thread = worker
        worker.start()

    def _prefetch_app_index_worker(self) -> None:
        try:
            self._app_index()
        except Exception:  # noqa: BLE001 - prefetch nunca derruba nada
            return

    def invalidate_app_index(self) -> None:
        """Descarta o índice e caches derivados (após instalar/remover um app)."""
        with self._index_lock():
            self._app_index_cache = None
            self._app_alias_cache = None
        self._app_path_cache = {}
        self._desktop_app_cache = None
        self._desktop_name_cache = None

    def _build_app_index(self) -> list[AppRecord]:
        """Monta o índice a partir de TODAS as fontes (nunca levanta exceção)."""
        records: list[AppRecord] = []
        seen: set[str] = set()

        def _add(record: AppRecord) -> None:
            key = record.key or _normalize_app_key(record.name)
            if not key or key in seen:
                return
            seen.add(key)
            records.append(record)

        sources = [self._config_app_records]
        if sys.platform == "win32":
            sources.append(self._windows_app_records)
        else:
            sources.append(self._linux_app_records)
        sources.append(self._game_app_records)
        for source in sources:
            try:
                for record in source():
                    _add(record)
            except Exception:  # noqa: BLE001 - uma fonte quebrada não derruba o resto
                continue
        return records

    @staticmethod
    def _alias_map(records: list[AppRecord]) -> dict[str, AppRecord]:
        """Mapa ``chave normalizada -> AppRecord`` (nome, aliases e apelidos)."""
        alias_map: dict[str, AppRecord] = {}
        for record in records:
            keys = {record.key}
            keys.update(_normalize_app_key(alias) for alias in record.aliases)
            keys.discard("")
            for canonical, variants in _APP_VARIANT_ALIASES.items():
                if canonical in keys or (keys & variants):
                    keys.add(canonical)
                    keys.update(variants)
            for key in keys:
                if key and key not in alias_map:
                    alias_map[key] = record
        return alias_map

    @staticmethod
    def _app_group_key(record: AppRecord) -> str:
        """Agrupa variantes do MESMO app (``chrome`` / ``Google Chrome``)."""
        keys = {record.key}
        keys.update(_normalize_app_key(alias) for alias in record.aliases)
        keys.discard("")
        for canonical, variants in _APP_VARIANT_ALIASES.items():
            if canonical in keys or (keys & variants):
                return f"group:{canonical}"
        return record.key or _normalize_app_key(record.name)

    def _resolve_record(self, app_name: str, include_games: bool = True) -> AppRecord | None:
        """Localiza o ``AppRecord`` pelo nome/alias (matching normalizado)."""
        raw = str(app_name or "").strip()
        if not raw:
            return None
        if Path(raw).is_file():
            return AppRecord(
                name=Path(raw).stem,
                argv=(raw,),
                method="path",
                key=_normalize_app_key(raw),
                verified=True,
            )
        records = self._app_index()
        if not records:
            return None
        alias_map = self.__dict__.get("_app_alias_cache")
        if not alias_map:
            alias_map = self._alias_map(records)
            self._app_alias_cache = alias_map
        query = _normalize_app_key(raw)
        if not query:
            return None
        record = alias_map.get(query)
        if record is not None and (include_games or record.method != "game"):
            return record
        # Só no *miss* vale pagar o fuzzy do ``canonicalize_app_name``.
        canonical = _normalize_app_key(self._canonical_app_key(raw))
        if canonical and canonical != query:
            record = alias_map.get(canonical)
            if record is not None and (include_games or record.method != "game"):
                return record
        return None

    def list_installed_apps(
        self,
        include_games: bool = True,
        max_wait: float | None = None,
    ) -> list[str]:
        """Nomes limpos dos apps instalados (fonte única do dropdown de Rotinas).

        **Invariante de round-trip:** todo nome devolvido aqui resolve em
        :meth:`resolve_app_command` (app normal) ou em :meth:`launch_game`
        (jogo) — nunca existe "app fantasma" na lista. Em *cache hit* é O(1)
        (a lista é pré-computada junto com o índice).
        """
        records = self._app_index(max_wait=max_wait)
        if not records:
            return []
        cached = self.__dict__.get("_app_index_cache")
        if cached is not None and cached[1] is records:
            return list(cached[2] if include_games else cached[3])
        names_with_games, names_apps_only = self._installed_name_lists(records)
        return list(names_with_games if include_games else names_apps_only)

    def _installed_name_lists(
        self, records: list[AppRecord]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """``(com jogos, só apps)`` — nomes limpos, sem variantes duplicadas."""

        def _collect(include_games: bool) -> tuple[str, ...]:
            names: list[str] = []
            seen: set[str] = set()
            for record in records:
                if not record.verified or not str(record.name or "").strip():
                    continue
                if record.method == "game" and not include_games:
                    continue
                group = self._app_group_key(record)
                if group in seen:
                    continue
                seen.add(group)
                names.append(str(record.name).strip())
            return tuple(names)

        return _collect(True), _collect(False)

    @staticmethod
    def _argv_exists(argv: list[str] | tuple[str, ...]) -> bool:
        """True quando ``argv[0]`` existe de fato (arquivo ou no ``PATH``)."""
        if not argv:
            return False
        program = str(argv[0] or "")
        if not program:
            return False
        return Path(program).is_file() or bool(shutil.which(program))
    def _config_app_records(self) -> list[AppRecord]:
        """Caminhos customizados de ``config["apps"]`` (prioridade máxima)."""
        records: list[AppRecord] = []
        try:
            apps_cfg = self.config.get("apps", {}) or {}
        except Exception:
            return records
        if not isinstance(apps_cfg, dict):
            return records
        for key, value in apps_cfg.items():
            custom = str(value or "").strip()
            if not custom or not (Path(custom).exists() or shutil.which(custom)):
                continue
            records.append(
                AppRecord(
                    name=str(key),
                    argv=(custom,),
                    method="config",
                    key=_normalize_app_key(str(key)),
                    aliases=(Path(custom).stem,),
                    verified=True,
                )
            )
        return records

    # ------------------------------------------------------------------ #
    # Linux: .desktop (Name + Name[pt_BR], env, Flatpak, Terminal=true...)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _desktop_roots() -> list[Path]:
        """Pastas de ``.desktop`` (sistema, usuário e exports do Flatpak)."""
        return [
            Path("/usr/share/applications"),
            Path.home() / ".local/share/applications",
            Path("/var/lib/flatpak/exports/share/applications"),
            Path.home() / ".local/share/flatpak/exports/share/applications",
        ]

    @staticmethod
    def _desktop_entries() -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for root in OSAdapter._desktop_roots():
            if not root.is_dir():
                continue
            try:
                paths = list(root.rglob("*.desktop"))
            except OSError:
                continue
            for path in paths:
                entry = OSAdapter._parse_desktop_entry(path)
                if entry is not None:
                    entries.append(entry)
        return entries

    @staticmethod
    def _unwrap_env_argv(argv: list[str]) -> tuple[list[str], dict[str, str]]:
        """Resolve ``env VAR=VAL ... <bin>`` no executável real + env extra."""
        tokens = [str(token) for token in (argv or [])]
        extra: dict[str, str] = {}

        def _is_env(token: str) -> bool:
            return Path(token.replace("\\", "/")).name.casefold() == "env"

        while tokens and _is_env(tokens[0]):
            rest = tokens[1:]
            index = 0
            while index < len(rest):
                token = rest[index]
                if token in {"-i", "-0", "--ignore-environment"}:
                    index += 1
                elif token in {"-u", "--unset"} and index + 1 < len(rest):
                    index += 2
                elif token.startswith("--unset="):
                    index += 1
                elif token in {"-S", "--split-string"} and index + 1 < len(rest):
                    try:
                        tokens = shlex.split(rest[index + 1]) + rest[index + 2:]
                    except ValueError:
                        return [], {}
                    break
                elif "=" in token and not token.startswith("-"):
                    name, value = token.split("=", 1)
                    if name:
                        extra[name] = value
                    index += 1
                else:
                    tokens = rest[index:]
                    break
            else:
                tokens = []
        return tokens, extra
    @staticmethod
    def _parse_desktop_entry(path: Path) -> dict[str, Any] | None:
        """Lê ``[Desktop Entry]`` de um ``.desktop`` (ignora ``[Desktop Action]``)."""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        names: dict[str, str] = {}
        exec_line = ""
        try_exec = ""
        section = ""
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                continue
            if section != "Desktop Entry" or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if key == "Name":
                names[""] = value
            elif key.startswith("Name[") and key.endswith("]"):
                names[key[5:-1]] = value
            elif key == "Exec" and not exec_line:
                exec_line = value
            elif key == "TryExec" and not try_exec:
                try_exec = value
            elif key in {"NoDisplay", "Hidden"} and value.casefold() == "true":
                return None
            elif key == "Terminal" and value.casefold() == "true":
                return None
        if try_exec and not OSAdapter._argv_exists([try_exec]):
            return None
        name = names.get("") or names.get("pt_BR") or names.get("pt") or ""
        if not name:
            name = next((value for value in names.values() if value), "")
        if not name or not exec_line:
            return None
        # Placeholders (``%U``, ``%F``, ``%%``) só têm sentido no shell do desktop.
        exec_line = re.sub(r"%%|%[fFuUdDnNickvmc]", "", exec_line).strip()
        if not exec_line:
            return None
        try:
            argv = shlex.split(exec_line)
        except ValueError:
            return None
        argv, extra_env = OSAdapter._unwrap_env_argv(argv)
        if not argv:
            return None
        if len(argv) >= 3 and Path(argv[0]).name == "flatpak" and argv[1] == "run":
            app_id = next(
                (
                    token
                    for token in argv[2:]
                    if token.count(".") >= 2
                    and not token.startswith("-")
                    and "/" not in token
                    and "\\" not in token
                ),
                "",
            )
            if app_id:
                argv = [shutil.which("flatpak") or argv[0], "run", app_id]
        return {
            "name": name,
            "aliases": [value for value in names.values() if value],
            "argv": argv,
            "env": extra_env,
            "path": str(path),
        }
    def _linux_app_records(self) -> list[AppRecord]:
        """Converte as entradas ``.desktop`` em ``AppRecord`` validados."""
        records: list[AppRecord] = []
        for entry in self._desktop_entries() or []:
            name = str(entry.get("name") or "").strip()
            argv = tuple(str(token) for token in (entry.get("argv") or ()))
            if not name or not argv:
                continue
            aliases: list[str] = []
            raw_aliases = list(entry.get("aliases") or ()) + [str(entry.get("path") or "")]
            for alias in raw_aliases:
                text = str(alias or "").strip()
                if text.endswith(".desktop"):
                    text = Path(text).stem
                if text and text not in aliases:
                    aliases.append(text)
            is_flatpak = len(argv) >= 3 and Path(argv[0]).name == "flatpak" and argv[1] == "run"
            if is_flatpak and argv[2] not in aliases:
                aliases.append(argv[2])
            records.append(
                AppRecord(
                    name=name,
                    argv=argv,
                    method="Flatpak" if is_flatpak else ".desktop",
                    key=_normalize_app_key(name),
                    aliases=tuple(aliases),
                    verified=self._argv_exists(argv),
                    env=tuple(sorted((entry.get("env") or {}).items())),
                )
            )
        return records

    # ------------------------------------------------------------------ #
    # Jogos/launchers (delegado a ``core.game_launcher``, mesma fonte do
    # comando de voz ``abrir <jogo>``)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _installed_game_names() -> list[str]:
        try:
            from core.game_launcher import installed_game_names  # noqa: PLC0415
        except Exception:
            return []
        try:
            return [str(name) for name in (installed_game_names() or [])]
        except Exception:
            return []

    def _game_app_records(self) -> list[AppRecord]:
        records: list[AppRecord] = []
        for name in self._installed_game_names():
            text = str(name or "").strip()
            if not text:
                continue
            records.append(
                AppRecord(
                    name=text,
                    argv=(),
                    method="game",
                    key=_normalize_app_key(text),
                    verified=True,
                    launch_target=text,
                )
            )
        return records

    # ------------------------------------------------------------------ #
    # Windows: registro (App Paths/Uninstall) + Menu Iniciar (.lnk/.url)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _windows_start_menu_roots() -> list[Path]:
        """``%APPDATA%`` e ``%ProgramData%`` -> Start Menu/Programs."""
        roots: list[Path] = []
        for base in (os.environ.get("APPDATA", ""), os.environ.get("ProgramData", "")):
            if not base:
                continue
            roots.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        return roots

    def _windows_app_records(self) -> list[AppRecord]:
        """Fontes do Windows: App Paths > instalações > Menu Iniciar > Uninstall."""
        records: list[AppRecord] = []
        for source in (
            self._windows_app_path_records,
            self._windows_installation_records,
            self._windows_start_menu_records,
            self._windows_uninstall_records,
        ):
            try:
                records.extend(source())
            except Exception:  # noqa: BLE001 - uma fonte quebrada não derruba o resto
                continue
        return records

    @staticmethod
    def _exe_stem(text: str) -> str:
        """``stem`` de um caminho de executável (aceita ``\\`` e ``/``)."""
        return Path(str(text or "").replace("\\", "/")).stem

    @staticmethod
    def _clean_executable_path(raw: Any) -> str:
        """Normaliza ``DisplayIcon``/``App Paths`` para um ``.exe`` válido.

        Remove aspas e índice de ícone (``"C:\\\\App\\\\app.exe",0``), descarta
        ``.ico``/``.dll`` e qualquer binário de manutenção (``unins000.exe``,
        ``setup.exe``, ``msiexec.exe``, ``update.exe``...): o índice nunca pode
        apontar para um desinstalador.
        """
        text = str(raw or "").strip().strip('"').strip()
        if not text:
            return ""
        text = re.sub(r",\s*-?\d+\s*$", "", text).strip().strip('"')
        match = re.search(r"(?i)^(.*?\.exe)\b", text)
        if match:
            text = match.group(1).strip().strip('"')
        if not text.casefold().endswith(".exe"):
            return ""
        if _MAINTENANCE_EXE_RE.match(OSAdapter._exe_stem(text)):
            return ""
        return text

    def _windows_start_menu_records(self) -> list[AppRecord]:
        """``.lnk`` e ``.url`` do Menu Iniciar (usuário + todos os usuários)."""
        records: list[AppRecord] = []
        seen: set[str] = set()
        for root in self._windows_start_menu_roots():
            if not root.is_dir():
                continue
            for pattern in ("*.lnk", "*.url"):
                try:
                    paths = list(root.rglob(pattern))
                except OSError:
                    continue
                for path in paths:
                    name = str(path.stem or "").strip()
                    key = _normalize_app_key(name)
                    if not name or not key or key in seen:
                        continue
                    if _APP_NOISE_RE.search(name):
                        continue
                    seen.add(key)
                    records.append(
                        AppRecord(
                            name=name,
                            argv=(str(path),),
                            method="start-menu",
                            key=key,
                            aliases=(str(path.name),),
                            verified=path.exists(),
                            launch_target=str(path),
                        )
                    )
        return records



    @staticmethod
    def _reg_subkeys(winreg_mod: Any, key: Any) -> list[str]:
        """Lista as subchaves de uma chave de registro (tolerante a erro)."""
        subkeys: list[str] = []
        try:
            count = int(winreg_mod.QueryInfoKey(key)[0])
        except Exception:
            return subkeys
        for index in range(count):
            try:
                subkeys.append(str(winreg_mod.EnumKey(key, index)))
            except Exception:
                continue
        return subkeys

    @staticmethod
    def _reg_values(winreg_mod: Any, key: Any) -> dict[str, Any]:
        """Lê todos os valores de uma chave de registro (tolerante a erro)."""
        values: dict[str, Any] = {}
        try:
            count = int(winreg_mod.QueryInfoKey(key)[1])
        except Exception:
            return values
        for index in range(count):
            try:
                name, value, _kind = winreg_mod.EnumValue(key, index)
            except Exception:
                continue
            values[str(name)] = value
        return values

    def _windows_app_path_records(self) -> list[AppRecord]:
        """``App Paths``: ``<app>.exe`` -> executável real (leitura, sem admin)."""
        try:
            import winreg  # noqa: PLC0415
        except Exception:
            return []
        records: list[AppRecord] = []
        subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
        for hive_name in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
            hive = getattr(winreg, hive_name, None)
            if hive is None:
                continue
            children: list[tuple[str, str]] = []
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    for child in self._reg_subkeys(winreg, key):
                        try:
                            with winreg.OpenKey(key, child) as sub:
                                raw, _kind = winreg.QueryValueEx(sub, "")
                        except Exception:
                            continue
                        children.append((child, str(raw or "")))
            except Exception:
                continue
            for child, raw in children:
                exe = self._clean_executable_path(raw)
                if not exe or not Path(exe).is_file():
                    continue
                stem = Path(child).stem
                name = self._WINDOWS_APP_DISPLAY.get(stem.casefold(), stem)
                if _APP_NOISE_RE.search(name):
                    continue
                records.append(
                    AppRecord(
                        name=name,
                        argv=(exe,),
                        method="registry",
                        key=_normalize_app_key(name),
                        aliases=(child, stem, OSAdapter._exe_stem(exe)),
                        verified=True,
                    )
                )
        return records
    _UNINSTALL_SUBKEYS: tuple[str, ...] = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )

    def _uninstall_record(self, values: dict[str, Any]) -> AppRecord | None:
        """Constrói o ``AppRecord`` de uma entrada ``Uninstall`` (ou ``None``)."""
        system_component = str(values.get("SystemComponent", "") or "").strip().casefold()
        if system_component in {"1", "true", "yes"}:
            return None
        if str(values.get("ParentKeyName", "") or "").strip():
            return None
        name = str(values.get("DisplayName", "") or "").strip()
        if not name or _APP_NOISE_RE.search(name) or _UNINSTALL_NOISE_RE.search(name):
            return None
        exe = self._clean_executable_path(values.get("DisplayIcon", ""))
        if not exe or not Path(exe).is_file():
            return None
        if _MAINTENANCE_EXE_RE.match(OSAdapter._exe_stem(exe)):
            return None
        return AppRecord(
            name=name,
            argv=(exe,),
            method="registry",
            key=_normalize_app_key(name),
            aliases=(OSAdapter._exe_stem(exe),),
            verified=True,
        )

    def _windows_uninstall_records(self) -> list[AppRecord]:
        """``Uninstall`` (HKLM, WOW6432Node, HKCU): só com executável válido."""
        try:
            import winreg  # noqa: PLC0415
        except Exception:
            return []
        records: list[AppRecord] = []
        for hive_name in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
            hive = getattr(winreg, hive_name, None)
            if hive is None:
                continue
            for subkey in self._UNINSTALL_SUBKEYS:
                rows: list[dict[str, Any]] = []
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        for child in self._reg_subkeys(winreg, key):
                            try:
                                with winreg.OpenKey(key, child) as sub:
                                    rows.append(self._reg_values(winreg, sub))
                            except Exception:
                                continue
                except Exception:
                    continue
                for values in rows:
                    record = self._uninstall_record(values)
                    if record is not None:
                        records.append(record)
        return records

    #: Nome legível por chave canônica de executável (fontes do Windows).
    _WINDOWS_APP_DISPLAY: dict[str, str] = {
        "chrome": "Google Chrome",
        "edge": "Microsoft Edge",
        "firefox": "Firefox",
        "brave": "Brave",
        "opera": "Opera",
        "vivaldi": "Vivaldi",
        "vscode": "Visual Studio Code",
        "intellij": "IntelliJ IDEA",
        "pycharm": "PyCharm",
        "dbeaver": "DBeaver",
        "pgadmin": "pgAdmin 4",
        "spotify": "Spotify",
        "discord": "Discord",
    }

    def _windows_installation_records(self) -> list[AppRecord]:
        """Instalações conhecidas (Program Files/LOCALAPPDATA), O(1) primeiro."""
        records: list[AppRecord] = []
        for key in self._WINDOWS_APP_FILENAMES:
            try:
                paths = self._windows_app_paths(key)
            except Exception:
                continue
            for path in paths or ():
                if not Path(path).is_file():
                    continue
                name = self._WINDOWS_APP_DISPLAY.get(key, Path(path).stem)
                records.append(
                    AppRecord(
                        name=name,
                        argv=(str(path),),
                        method="installation",
                        key=_normalize_app_key(name),
                        aliases=(key, Path(path).stem),
                        verified=True,
                    )
                )
                break
        return records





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
        """Resolve aplicativo sem lançá-lo; retorna (argv, método) para diagnóstico/testes.

        Consulta primeiro o **índice unificado** (mesma fonte de
        :meth:`list_installed_apps`) e só então a cadeia legada de candidatos.
        Isso garante o round-trip listagem -> execução.
        """
        record = self._resolve_record(app_name, include_games=False)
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

        if record is not None and record.verified and record.argv:
            candidates.append((list(record.argv), record.method or ".desktop"))

        candidates.extend(self._legacy_app_candidates(key))

        for argv, method in candidates:
            if argv and self._argv_exists(argv):
                self._app_path_cache[cache_key] = (list(argv), method)
                return list(argv), method
        self._app_path_cache[cache_key] = ([], "")
        return None, None

    def _legacy_app_candidates(self, key: str) -> list[tuple[list[str], str]]:
        """Cadeia legada de candidatos (tabela de executáveis, PATH, atalhos)."""
        candidates: list[tuple[list[str], str]] = []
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

        return candidates

    #: Executáveis ``.exe`` por chave canônica no Windows (usados tanto na
    #: descoberta por instalação quanto no fallback de PATH do ramo ``win32``).
    _WINDOWS_APP_FILENAMES: dict[str, set[str]] = {
        "vscode": {"code.exe"}, "intellij": {"idea64.exe"}, "pycharm": {"pycharm64.exe"},
        "dbeaver": {"dbeaver.exe"}, "pgadmin": {"pgadmin4.exe"}, "firefox": {"firefox.exe"},
        "chrome": {"chrome.exe"}, "edge": {"msedge.exe"}, "brave": {"brave.exe"},
        "opera": {"opera.exe"}, "vivaldi": {"vivaldi.exe"},
        "spotify": {"spotify.exe"}, "discord": {"discord.exe"},
    }

    #: Caminhos diretos (O(1)) por chave canônica, relativos a Program Files,
    #: Program Files (x86) e LOCALAPPDATA — evita ``rglob`` no caso comum.
    _WINDOWS_DIRECT_APP_PATHS: dict[str, tuple[str, ...]] = {
        "chrome": (r"Google\Chrome\Application\chrome.exe",),
        "edge": (r"Microsoft\Edge\Application\msedge.exe",),
        "brave": (r"BraveSoftware\Brave-Browser\Application\brave.exe",),
        "firefox": (r"Mozilla Firefox\firefox.exe",),
        "opera": (r"Opera\opera.exe", r"Programs\Opera\opera.exe"),
        "vivaldi": (r"Vivaldi\Application\vivaldi.exe",),
        "vscode": (r"Programs\Microsoft VS Code\Code.exe",),
        "spotify": (r"Spotify\Spotify.exe",),
        "discord": (r"Discord\Update.exe",),
    }

    def _windows_app_paths(self, key: str) -> list[str]:
        """Caminhos de ``.exe`` conhecidos no Windows (O(1) primeiro, rglob depois).

        **Nunca** varre o disco para chave desconhecida: ``key`` fora de
        :data:`_WINDOWS_APP_FILENAMES` retorna ``[]`` imediatamente (antes, cada
        nome desconhecido disparava um ``rglob`` completo em Program Files).
        """
        filenames = self._WINDOWS_APP_FILENAMES.get(key, set())
        if not filenames:
            return []
        roots = [Path(os.environ.get("ProgramFiles", "C:/Program Files")),
                 Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
                 Path(os.environ.get("LOCALAPPDATA", ""))]
        found: list[str] = []
        seen: set[str] = set()
        for root in roots:
            if not root.is_dir():
                continue
            for relative in self._WINDOWS_DIRECT_APP_PATHS.get(key, ()):
                candidate = root.joinpath(*relative.split("\\"))
                if candidate.is_file():
                    text = str(candidate)
                    if text.casefold() not in seen:
                        seen.add(text.casefold())
                        found.append(text)
        if found:
            return found
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for item in root.rglob("*.exe"):
                    if item.name.casefold() in filenames:
                        text = str(item)
                        if text.casefold() not in seen:
                            seen.add(text.casefold())
                            found.append(text)
            except OSError:
                continue
        return found

    def launch_app(self, app_name: str) -> bool:
        """Abre um app (ou jogo) pelo nome, com fallback tolerante a falhas."""
        # Caminho livre vindo da aba Rotinas (ex.: "/usr/bin/code",
        # "C:\\...\\msedge.exe"): aceita direto quando o arquivo existe.
        raw_name = str(app_name or "").strip()
        extra_env: tuple[tuple[str, str], ...] = ()
        launch_target: str | None = None
        direct = Path(raw_name) if raw_name else None
        if direct is not None and direct.is_file():
            argv, method = [str(direct)], "path"
        else:
            record = self._resolve_record(raw_name)
            if record is not None and record.method == "game":
                return self._launch_game_fallback(app_name)
            if record is not None:
                extra_env = record.env
                launch_target = record.launch_target
            argv, method = self.resolve_app_command(app_name)
        if not argv:
            # App desconhecido: pode ser um jogo/launcher (Epic, Steam, Riot...).
            return self._launch_game_fallback(app_name)
        if method == "start-menu" and sys.platform == "win32":
            target = launch_target or argv[0]
            startfile = getattr(os, "startfile", None)  # type: ignore[attr-defined]
            if not callable(startfile):
                return self._launch_game_fallback(app_name)
            try:
                startfile(target)
                _log_event(f"[OS] launch_app('{raw_name}') -> atalho {target}")
                return True
            except OSError as exc:
                _log_event(f"[OS] Falha no atalho '{target}': {exc}")
                return self._launch_game_fallback(app_name)

        detached_kwargs: dict[str, Any] = {
            "close_fds": True,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform.startswith("linux"):
            detached_kwargs["start_new_session"] = True
            env = _clean_subprocess_env()
            if env is not None:
                for env_name, env_value in extra_env:
                    env[str(env_name)] = str(env_value)
                detached_kwargs["env"] = env
        elif sys.platform == "win32":
            detached_kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )

        try:
            subprocess.Popen(argv, **detached_kwargs)
            _log_event(f"[OS] launch_app('{raw_name}') -> {argv[0]} ({method})")
            return True
        except (OSError, ValueError) as exc:
            _log_event(f"[OS] Falha ao abrir '{raw_name}': {exc}")
            app_key = self._canonical_app_key(app_name)
            custom = str(self.config.get("apps", {}).get(app_key, "") or "").strip()
            self._app_path_cache.pop(f"{sys.platform}|{app_key}|{custom}", None)
            return self._launch_game_fallback(app_name)

    def _launch_game_fallback(self, app_name: str) -> bool:
        """Última chance: abrir ``app_name`` como jogo/launcher instalado."""
        try:
            ok, message = self.launch_game(app_name)
        except Exception as exc:  # noqa: BLE001 - fallback nunca derruba a rotina
            _log_event(f"[OS] Falha no fallback de jogo '{app_name}': {exc}")
            return False
        _log_event(f"[OS] launch_app('{app_name}') -> jogo: {message}")
        return bool(ok)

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
    def _clean_subprocess_env() -> dict[str, str] | None:
        """Atalho para :func:`_clean_subprocess_env` (testável pelo adapter)."""
        return _clean_subprocess_env()

    @staticmethod
    def _is_direct_executable(argv: list[str] | None, method: str | None = None) -> bool:
        """Indica se ``argv`` aceita URLs como argumentos (1 processo, N abas).

        Aceita executáveis reais (``.exe``/binário no PATH/arquivo existente) e
        ``flatpak run <app_id>``. **Rejeita** atalhos ``.lnk``/``.url`` /
        ``start-menu`` e lançadores que não repassam múltiplas URLs
        (``cmd /c start``, ``env``, ``gtk-launch``, ``xdg-open``...) — nesses
        casos o runner usa o fallback ``open_url`` aba por aba.
        """
        if not argv:
            return False
        argv, _extra_env = OSAdapter._unwrap_env_argv(list(argv))
        if not argv:
            return False
        program = str(argv[0] or "")
        name = Path(program.replace("\\", "/")).name.casefold()
        if not name or method == "start-menu" or name.endswith((".lnk", ".url")):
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
        quando não há executável direto utilizável **ou** o processo morreu na
        hora com código diferente de zero — o chamador
        (``skills/routine_runner.py``) decide o fallback para :meth:`open_url`.
        Nunca usa atalho ``.lnk``/``.url`` nem ``cmd /c start`` como host.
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
        kwargs = self._detached_kwargs()
        kwargs.update(
            {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
        )
        if sys.platform.startswith("linux"):
            env = _clean_subprocess_env()
            if env is not None:
                kwargs["env"] = env
        try:
            proc = subprocess.Popen(list(argv) + clean_urls, **kwargs)
        except (OSError, ValueError) as exc:
            _log_event(f"[OS] Falha ao abrir abas em '{program}': {exc}")
            return False, str(exc)
        # Falha imediata (ex.: ``flatpak run`` sem o app): o ``Popen`` succeeded
        # mas o processo morre em <0,3 s com código != 0 -> não é sucesso.
        return_code: Any = None
        wait = getattr(proc, "wait", None)
        if callable(wait):
            try:
                return_code = wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                return_code = None  # segue vivo = sucesso (navegador aberto)
            except Exception:  # noqa: BLE001 - mocks/objetos parciais
                return_code = None
        if isinstance(return_code, int) and return_code != 0:
            _log_event(
                f"[OS] '{program}' encerrou com código {return_code} "
                f"ao abrir {len(clean_urls)} aba(s)"
            )
            return False, f"O navegador '{program}' encerrou com código {return_code}."
        _log_event(f"[OS] {len(clean_urls)} aba(s) -> '{program}' ({method})")
        return True, method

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