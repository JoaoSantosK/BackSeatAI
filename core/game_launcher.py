"""Descoberta automática e abertura de jogos/launchers multiplataforma.

Módulo somente-stdlib que indexa os jogos instalados nos principais launchers e
os abre por voz, sem depender de caminhos fixos de uma máquina específica:

  - Steam (Windows/Linux)  -> parse de ``libraryfolders.vdf`` + ``appmanifest_*.acf``
    e abertura via ``steam://rungameid/<appid>``.
  - Epic Games (Windows)   -> parse dos ``*.item`` em ``ProgramData`` e abertura
    via ``com.epicgames.launcher://apps/<AppName>?action=launch&silent=true``.
  - Heroic (Linux)         -> parse do ``installed.json`` (Legendary) e abertura
    via ``heroic://launch/legendary/<app_name>``.
  - Lutris (Linux)         -> leitura somente-leitura do ``pga.db`` (SQLite) e
    abertura via ``lutris:rungameid/<id>``.
  - Riot Games (Windows)   -> descoberta do ``RiotClientServices.exe`` e abertura
    de Valorant/LoL pelos argumentos CLI ``--launch-product``.
  - Launchers avulsos      -> Steam, Epic, EA App, Battle.net, Ubisoft Connect,
    GOG Galaxy, Xbox, Minecraft, Prism, Discord, OBS, Riot Client.

A lista completa é indexada em memória com TTL (``CACHE_TTL_SECONDS``); **nunca**
se cacheia por consulta, apenas o índice, para não relançar varreduras de disco a
cada comando de voz e não atrasar a inicialização do app (nada é varrido até a
primeira busca real).
"""
from __future__ import annotations

import configparser
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable
from urllib.parse import quote, unquote

from skills.text_normalizer import expand_game_alias, normalize_words

__all__ = [
    "GameEntry",
    "CACHE_TTL_SECONDS",
    "discover_games",
    "get_games",
    "reset_cache",
    "search_games",
    "find_best_game",
    "launch_game",
    "launch_game_by_name",
    "parse_vdf",
    "steam_roots",
    "find_riot_client",
    "discover_launchers",
]

# TTL do índice em memória (5 minutos).
CACHE_TTL_SECONDS = 300.0
# Limiar mínimo de similaridade para considerar um jogo "encontrado".
MATCH_THRESHOLD = 0.62
# Margem usada para detectar empate/ambiguidade entre dois jogos parecidos.
AMBIGUITY_MARGIN = 0.03

# Ferramentas/runtimes da Steam que não devem ser oferecidos como jogos.
_STEAM_SKIP_NAMES = {
    "steamworks common redistributables",
    "steam linux runtime",
    "steamvr",
}

# Marcas registradas que a Epic costuma embutir no ``DisplayName`` dos jogos.
_TRADEMARK_RE = re.compile(r"[®™©℠]", re.UNICODE)


def _safe_log(message: str) -> None:
    """``print`` à prova de ``UnicodeEncodeError`` (ex.: Windows ``cp1252``).

    Mesmo padrão do ``audio/stt_client.py``: tenta o ``print`` normal e, quando o
    stream atual não representa algum codepoint (nomes de jogo com acentos ou
    símbolos no console ``cp1252``), degrada a mensagem para a codificação do
    stream com ``errors="replace"`` — nunca propaga erro de encoding.
    """
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            safe = str(message).encode(encoding, errors="replace").decode(encoding, errors="replace")
        except (LookupError, UnicodeDecodeError):
            safe = str(message).encode("ascii", errors="backslashreplace").decode("ascii")
        try:
            print(safe, flush=True)
        except UnicodeEncodeError:
            print(str(message).encode("ascii", errors="backslashreplace").decode("ascii"), flush=True)


def _normalize_game_name(text: str) -> str:
    """Normaliza nomes de jogos para busca (sem marca registrada/acento/pontuação)."""
    value = _TRADEMARK_RE.sub(" ", str(text or "").casefold())
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Mn")
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


@dataclass(frozen=True)
class GameEntry:
    """Um jogo (ou launcher) descoberto, com a forma de abri-lo."""

    name: str
    store: str
    launch_kind: str = "url"          # "url" (esquema/URL) ou "command" (executável)
    launch_target: str = ""           # URL scheme, comando ou caminho do executável
    launch_args: tuple[str, ...] = ()
    app_id: str = ""
    aliases: tuple[str, ...] = ()     # nomes alternativos para a busca (ex.: codinomes)
    install_dir: str = ""             # pasta de instalação (informativo/diagnóstico)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "store": self.store,
            "launch_kind": self.launch_kind,
            "launch_target": self.launch_target,
            "launch_args": list(self.launch_args),
            "app_id": self.app_id,
            "aliases": list(self.aliases),
            "install_dir": self.install_dir,
        }


# --------------------------------------------------------------------------- #
# Parser mínimo de Valve KeyValues (VDF) -- libraryfolders.vdf / appmanifest
# --------------------------------------------------------------------------- #
_VDF_TOKEN_RE = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|([{}]))')
_VDF_COMMENT_RE = re.compile(r"//[^\n]*")


def _vdf_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _VDF_TOKEN_RE.match(text, pos)
        if match is None:
            # Linha sem token válido; avança para evitar loop infinito.
            newline = text.find("\n", pos)
            if newline == -1:
                break
            pos = newline + 1
            continue
        pos = match.end()
        if match.group(1) is not None:
            tokens.append(match.group(1))
        else:
            tokens.append(match.group(2))
    return tokens


def parse_vdf(text: str) -> dict[str, Any]:
    """Parser tolerante de Valve KeyValues suficiente para VDF/ACF.

    Retorna um dicionário aninhado. Blocos viram ``dict``; chaves escalares viram
    ``str``. Funciona tanto para ``libraryfolders.vdf`` (moderno e legado) quanto
    para ``appmanifest_*.acf``.
    """
    tokens = _vdf_tokens(_VDF_COMMENT_RE.sub("", text or ""))
    index = 0

    def parse_block() -> dict[str, Any]:
        nonlocal index
        block: dict[str, Any] = {}
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if token == "}":
                break
            if token == "{":
                continue
            key = token
            if index >= len(tokens):
                block[key] = ""
                break
            value = tokens[index]
            if value == "{":
                index += 1
                block[key] = parse_block()
            else:
                index += 1
                block[key] = value
        return block

    return parse_block()


def _looks_like_path(value: str) -> bool:
    if not value:
        return False
    if "/" in value or "\\" in value:
        return True
    return bool(re.match(r"^[A-Za-z]:", value))


# --------------------------------------------------------------------------- #
# Steam
# --------------------------------------------------------------------------- #
def _windows_registry_value(hive_name: str, subkey: str, value_name: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg  # noqa: PLC0415
    except Exception:
        return ""
    hive = {
        "HKCU": getattr(winreg, "HKEY_CURRENT_USER", None),
        "HKLM": getattr(winreg, "HKEY_LOCAL_MACHINE", None),
    }.get(hive_name)
    if hive is None:
        return ""
    try:
        with winreg.OpenKey(hive, subkey) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
        return str(value or "")
    except OSError:
        return ""


# --------------------------------------------------------------------------- #
# Known Folders do Windows (``SHGetKnownFolderPath``) -- resolve Desktop/OneDrive
# --------------------------------------------------------------------------- #
# Identificadores ``FOLDERID_*`` (GUIDs) consumidos por ``SHGetKnownFolderPath``.
_FOLDER_IDS: dict[str, tuple[int, int, int, tuple[int, ...]]] = {
    # FOLDERID_Desktop
    "desktop": (0xB4BFCC3A, 0xDB2C, 0x424C, (0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41)),
    # FOLDERID_PublicDesktop
    "public_desktop": (0xC4AA340D, 0xF20F, 0x4863, (0xAF, 0xEF, 0xF8, 0x7E, 0xF2, 0xE6, 0xBA, 0x25)),
    # FOLDERID_Programs
    "programs": (0xA77F5D77, 0x2E2B, 0x44C3, (0xA6, 0xA2, 0xAB, 0xA6, 0x01, 0x05, 0x4A, 0x51)),
}


class _GUID(ctypes.Structure):
    """GUID Win32 (campos suficientes para ``SHGetKnownFolderPath``)."""

    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _windows_known_folder_path(folder_key: str) -> str:
    """Resolve uma Known Folder do Windows via ``SHGetKnownFolderPath``.

    Usa a API oficial do Shell (a mesma usada pelo Explorer), cobrindo o
    redirecionamento da Área de Trabalho pelo OneDrive sem depender de variáveis
    de ambiente. 100% stdlib e importável no Linux (onde devolve ``""`` sem tocar
    em ``ctypes.windll``). A memória devolvida pela API é sempre liberada com
    ``ole32.CoTaskMemFree`` no bloco ``finally``.
    """
    if sys.platform != "win32":
        return ""
    values = _FOLDER_IDS.get(folder_key)
    if values is None:
        return ""
    try:
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
    except Exception:  # pragma: no cover - somente Windows
        return ""

    folder_id = _GUID(values[0], values[1], values[2], (ctypes.c_ubyte * 8)(*values[3]))
    p_path = ctypes.c_void_p()
    try:
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        hr = shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), ctypes.c_uint32(0), None, ctypes.byref(p_path)
        )
        if hr == 0 and p_path.value:
            return ctypes.wstring_at(p_path.value)
    except Exception:  # pragma: no cover - somente Windows
        return ""
    finally:
        if p_path.value:
            try:
                ole32.CoTaskMemFree(p_path)
            except Exception:  # pragma: no cover - somente Windows
                pass
    return ""


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        key = str(path).casefold()
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def steam_roots() -> list[Path]:
    """Raízes de instalação da Steam (Registro no Windows, padrões no Linux)."""
    roots: list[Path] = []
    if sys.platform == "win32":
        for hive, subkey, value_name in (
            ("HKCU", r"Software\Valve\Steam", "SteamPath"),
            ("HKLM", r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            ("HKLM", r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            value = _windows_registry_value(hive, subkey, value_name)
            if value:
                roots.append(Path(value))
        roots.append(Path(r"C:\Program Files (x86)\Steam"))
        roots.append(Path(r"C:\Program Files\Steam"))
    else:
        home = Path.home()
        roots.extend(
            [
                home / ".steam" / "steam",
                home / ".local" / "share" / "Steam",
                home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
            ]
        )
    return _dedupe_paths(roots)


def _steam_library_paths(data: dict[str, Any]) -> list[str]:
    """Extrai os caminhos de biblioteca de um ``libraryfolders.vdf`` parseado."""
    container: Any = None
    for key, value in (data or {}).items():
        if isinstance(key, str) and key.casefold() == "libraryfolders":
            container = value
            break
    if container is None:
        container = data
    paths: list[str] = []
    if isinstance(container, dict):
        for key, value in container.items():
            if isinstance(value, dict):
                path = value.get("path")
                if isinstance(path, str) and path.strip():
                    paths.append(path.strip())
            elif isinstance(value, str) and _looks_like_path(value):
                # Formato legado: "1" "/mnt/games/SteamLibrary"
                paths.append(value.strip())
    return paths


def _skip_steam_name(name: str) -> bool:
    lowered = name.casefold().strip()
    if lowered in _STEAM_SKIP_NAMES:
        return True
    return lowered.startswith(("proton ", "steam linux runtime", "steamworks common redist"))


def _steam_entry_from_appstate(appstate: dict[str, Any]) -> GameEntry | None:
    app_id = str(appstate.get("appid") or "").strip()
    name = str(appstate.get("name") or "").strip()
    if not app_id or not name or _skip_steam_name(name):
        return None
    return GameEntry(
        name=name,
        store="steam",
        launch_kind="url",
        launch_target=f"steam://rungameid/{app_id}",
        app_id=app_id,
    )


def _steam_entry_from_path(path: Path) -> GameEntry | None:
    try:
        data = parse_vdf(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    appstate = data.get("AppState") if isinstance(data, dict) else None
    if not isinstance(appstate, dict):
        for value in (data or {}).values():
            if isinstance(value, dict) and value.get("appid") and value.get("name"):
                appstate = value
                break
    if not isinstance(appstate, dict):
        return None
    return _steam_entry_from_appstate(appstate)


def discover_steam_games() -> list[GameEntry]:
    """Indexa os jogos Steam instalados a partir dos ``appmanifest_*.acf``."""
    games: list[GameEntry] = []
    seen_ids: set[str] = set()
    libraries: list[Path] = []
    for root in steam_roots():
        libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                data = parse_vdf(vdf.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                data = {}
            for path in _steam_library_paths(data):
                libraries.append(Path(path))
    for library in _dedupe_paths(libraries):
        apps_dir = library / "steamapps"
        if not apps_dir.is_dir():
            continue
        try:
            manifests = sorted(apps_dir.glob("appmanifest_*.acf"))
        except OSError:
            continue
        for manifest in manifests:
            entry = _steam_entry_from_path(manifest)
            if entry and entry.app_id not in seen_ids:
                seen_ids.add(entry.app_id)
                games.append(entry)
    return games

# --------------------------------------------------------------------------- #
# Epic Games Launcher (Windows) -- descoberta multi-fonte
# --------------------------------------------------------------------------- #
# Nome interno (``AppName``) da Epic -> nome exibido legível. A Epic usa
# codinomes opacos para muitos jogos, então este mapa cobre os mais comuns.
_EPIC_APPNAME_ALIASES: dict[str, str] = {
    "sugar": "Rocket League",
    "fortnite": "Fortnite",
    "heather": "Fall Guys",
    "catnip": "Borderlands 3",
    "egret": "Among Us",
    "ginger": "Dead by Daylight",
    "peacock": "Genshin Impact",
    "9d2d0eb64d5c44529cece33fe2a46482": "Grand Theft Auto V",
}

_EPIC_URI_MARKER = "com.epicgames.launcher://apps/"


def _epic_registry_manifest_dirs() -> list[Path]:
    """Diretórios de manifestos vindos do Registro do Windows (``AppDataPath``)."""
    if sys.platform != "win32":
        return []
    dirs: list[Path] = []
    for hive_name in ("HKLM", "HKCU"):
        for subkey in (
            r"SOFTWARE\WOW6432Node\Epic Games\EpicGamesLauncher",
            r"SOFTWARE\Epic Games\EpicGamesLauncher",
        ):
            app_data_path = _windows_registry_value(hive_name, subkey, "AppDataPath")
            if not app_data_path:
                continue
            base = Path(app_data_path)
            # ``AppDataPath`` normalmente termina em ``...\Data``; adicionamos
            # também a própria pasta caso já termine em ``Manifests``.
            dirs.append(base / "Manifests")
            dirs.append(base)
    return dirs


def _epic_manifests_dirs() -> list[Path]:
    """Diretórios de ``*.item`` da Epic, deduplicados, via ProgramData + per-user + Registro.

    Além de ``%PROGRAMDATA%\\Epic\\...`` (instalação para todos os usuários), cobre
    instalações por usuário em ``%LOCALAPPDATA%`` (Launcher moderno instalado no
    perfil, sem pasta ``C:\\ProgramData\\Epic``).
    """
    candidates = [Path(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests")]
    program_data = os.environ.get("PROGRAMDATA")
    if program_data:
        candidates.append(
            Path(program_data) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
        )
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
        candidates.append(base / "Epic Games" / "Launcher" / "Data" / "Manifests")
        candidates.append(base / "EpicGamesLauncher" / "Data" / "Manifests")
    candidates.extend(_epic_registry_manifest_dirs())
    return _dedupe_paths(candidates)


# Subcaminhos relativos de ``LauncherInstalled.dat`` usados tanto em ``%PROGRAMDATA%``
# (clássico) quanto em ``%LOCALAPPDATA%`` (instalação por usuário).
_EPIC_LAUNCHER_DAT_RELATIVE = (
    Path("Epic") / "UnrealEngineLauncher" / "LauncherInstalled.dat",
    Path("Epic Games") / "Launcher" / "LauncherInstalled.dat",
    Path("EpicGamesLauncher") / "LauncherInstalled.dat",
    Path("UnrealEngineLauncher") / "LauncherInstalled.dat",
)


def _epic_launcher_installed_paths() -> list[Path]:
    """Candidatos de ``LauncherInstalled.dat`` (ProgramData + per-user ``%LOCALAPPDATA%``)."""
    candidates = [Path(r"C:\ProgramData\Epic\UnrealEngineLauncher\LauncherInstalled.dat")]
    program_data = os.environ.get("PROGRAMDATA")
    if program_data:
        for relative in _EPIC_LAUNCHER_DAT_RELATIVE:
            candidates.append(Path(program_data) / relative)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        for relative in _EPIC_LAUNCHER_DAT_RELATIVE:
            candidates.append(Path(local_app_data) / relative)
    return _dedupe_paths(candidates)


def _epic_launcher_installed_path() -> Path:
    """Compatibilidade: primeiro ``LauncherInstalled.dat`` existente; senão o clássico."""
    for path in _epic_launcher_installed_paths():
        if path.is_file():
            return path
    fallback = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return Path(fallback) / "Epic" / "UnrealEngineLauncher" / "LauncherInstalled.dat"


# --------------------------------------------------------------------------- #
# Epic Games -- bibliotecas de instalação e manifestos ``.egstore/*.mancpn``
# --------------------------------------------------------------------------- #
_EPIC_EGSTORE_DIR_NAME = ".egstore"
# Relativos de ``GameUserSettings.ini`` (per-user) que podem declarar a biblioteca.
_EPIC_SETTINGS_RELATIVE = (
    Path("EpicGamesLauncher") / "Saved" / "Config" / "Windows" / "GameUserSettings.ini",
    Path("Epic Games") / "Launcher" / "Saved" / "Config" / "Windows" / "GameUserSettings.ini",
)
_EPIC_INSTALL_LOCATION_RE = re.compile(
    r"^\s*(?:DefaultAppInstallLocation|InstallLocation)\s*=\s*(?P<value>.+?)\s*$",
    re.IGNORECASE,
)


def _safe_is_dir(entry: os.DirEntry) -> bool:
    """``DirEntry.is_dir()`` tolerante a ``OSError`` (reparse point/junction ruim)."""
    try:
        return entry.is_dir()
    except OSError:
        return False


def _safe_is_file(entry: os.DirEntry) -> bool:
    """``DirEntry.is_file()`` tolerante a ``OSError``."""
    try:
        return entry.is_file()
    except OSError:
        return False


def _epic_settings_install_locations() -> list[Path]:
    """Bibliotecas de instalação declaradas no ``GameUserSettings.ini`` da Epic."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return []
    base = Path(local_app_data)
    locations: list[Path] = []
    for relative in _EPIC_SETTINGS_RELATIVE:
        settings = base / relative
        if not settings.is_file():
            continue
        try:
            text = _read_text_utf8sig(settings)
        except OSError:
            continue
        for line in text.splitlines():
            match = _EPIC_INSTALL_LOCATION_RE.match(line)
            if match:
                value = match.group("value").strip().strip('"')
                if value:
                    locations.append(Path(value))
    return locations


def _windows_drive_roots() -> list[Path]:
    """Raízes de unidades no Windows (``C:\\``, ``D:\\``...) sem travar em drives mortos."""
    listdrives = getattr(os, "listdrives", None)
    if callable(listdrives):
        try:
            return _dedupe_paths([Path(drive) for drive in listdrives()])
        except OSError:
            return []
    roots: list[Path] = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = Path(f"{letter}:\\")
        try:
            if candidate.exists():
                roots.append(candidate)
        except OSError:
            continue
    return _dedupe_paths(roots)


def _epic_library_dirs() -> list[Path]:
    """Diretórios raiz de bibliotecas da Epic a inspecionar em busca de ``.egstore``.

    Cobre instalações por usuário (``%USERPROFILE%\\Epic Games``) e clássicas
    (``Program Files``), bibliotecas declaradas em ``GameUserSettings.ini`` e
    ``<unidade>\\Epic Games`` para cada unidade montada no Windows.
    """
    dirs: list[Path] = []
    for key in ("USERPROFILE", "HOME"):
        value = os.environ.get(key)
        if value:
            dirs.append(Path(value) / "Epic Games")
    try:
        dirs.append(Path.home() / "Epic Games")
    except Exception:  # pragma: no cover - ambiente exótico
        pass
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        dirs.append(Path(local_app_data) / "Epic Games")
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(key)
        if value:
            dirs.append(Path(value) / "Epic Games")
    dirs.append(Path(r"C:\Program Files\Epic Games"))
    dirs.append(Path(r"C:\Program Files (x86)\Epic Games"))
    dirs.extend(_epic_settings_install_locations())
    if sys.platform == "win32":
        for drive in _windows_drive_roots():
            dirs.append(drive / "Epic Games")
            dirs.append(drive / "Games" / "Epic Games")
    return _dedupe_paths(dirs)


def _find_child_dir_ci(parent: Path, name: str) -> Path | None:
    """Localiza um subdiretório pelo nome ignorando maiúsculas/minúsculas."""
    try:
        with os.scandir(parent) as iterator:
            for entry in iterator:
                if _safe_is_dir(entry) and entry.name.casefold() == name.casefold():
                    return Path(entry.path)
    except OSError:
        return None
    return None


def _epic_mancpn_launch_target(app_name: str, namespace: str, item_id: str) -> str:
    """Monta a URI oficial da Epic a partir dos dados de um ``*.mancpn``."""
    app_name = str(app_name or "").strip()
    namespace = str(namespace or "").strip()
    item_id = str(item_id or "").strip()
    if namespace and item_id and app_name:
        return f"{_EPIC_URI_MARKER}{namespace}:{item_id}:{app_name}?action=launch"
    return f"{_EPIC_URI_MARKER}{quote(app_name, safe='')}?action=launch&silent=true"


def _epic_entry_from_mancpn(path: Path, game_dir: Path) -> GameEntry | None:
    """Converte um ``<jogo>/.egstore/*.mancpn`` (JSON) em :class:`GameEntry`."""
    try:
        text = _read_text_utf8sig(path)
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    app_name = str(data.get("AppName") or "").strip()
    namespace = str(data.get("CatalogNamespace") or data.get("NamespaceId") or "").strip()
    item_id = str(data.get("CatalogItemId") or data.get("ItemId") or "").strip()
    dir_name = game_dir.name.strip()
    if not app_name and not dir_name:
        return None
    name = _epic_display_name(app_name or dir_name, str(game_dir)) or app_name or dir_name
    aliases = _epic_name_aliases((app_name, dir_name), name)
    return GameEntry(
        name=name,
        store="epic",
        launch_kind="url",
        launch_target=_epic_mancpn_launch_target(app_name, namespace, item_id),
        app_id=app_name or dir_name,
        aliases=aliases,
        install_dir=str(game_dir),
    )


def _epic_egstore_entries() -> tuple[list[GameEntry], int]:
    """Descobre jogos via ``<lib>/<jogo>/.egstore/*.mancpn`` (instalação per-user).

    Devolve ``(entradas, quantidade_de_libs_existentes)``. Cada diretório e cada
    arquivo é lido em ``try/except OSError`` para que um jogo corrompido ou sem
    permissão nunca zere a varredura dos demais.
    """
    entries: list[GameEntry] = []
    seen: set[str] = set()
    library_dirs = 0
    for library in _epic_library_dirs():
        if not library.is_dir():
            continue
        library_dirs += 1
        try:
            with os.scandir(library) as iterator:
                game_dirs = [Path(entry.path) for entry in iterator if _safe_is_dir(entry)]
        except OSError:
            continue
        for game_dir in game_dirs:
            egstore = game_dir / _EPIC_EGSTORE_DIR_NAME
            if not egstore.is_dir():
                egstore = _find_child_dir_ci(game_dir, _EPIC_EGSTORE_DIR_NAME)
                if egstore is None:
                    continue
            try:
                with os.scandir(egstore) as iterator:
                    mancpn_files = [
                        Path(entry.path)
                        for entry in iterator
                        if _safe_is_file(entry) and entry.name.casefold().endswith(".mancpn")
                    ]
            except OSError:
                continue
            for mancpn in mancpn_files:
                entry = _epic_entry_from_mancpn(mancpn, game_dir)
                if entry is None:
                    continue
                key = _epic_dedup_key(entry)
                if key in seen:
                    continue
                seen.add(key)
                entries.append(entry)
    return entries, library_dirs


# Nomes de pasta possíveis para a Área de Trabalho (inclui PT-BR "Área de Trabalho").
_SHORTCUT_DESKTOP_NAMES = ("Desktop", "Área de Trabalho", "Area de Trabalho")
# Possíveis nomes da pasta raiz do OneDrive no perfil do usuário.
_SHORTCUT_ONEDRIVE_FOLDER_NAMES = ("OneDrive", "OneDrive - Personal", "OneDrive - Pessoal")


_PERCENT_VAR_RE = re.compile(r"%([A-Za-z_][A-Za-z0-9_]*)%")


def _expand_env_percent(value: str) -> str:
    """Expande ``%VAR%`` (Windows) usando ``os.environ`` de forma portátil."""
    if not value:
        return ""
    expanded = _PERCENT_VAR_RE.sub(
        lambda match: os.environ.get(match.group(1), match.group(0)), value
    )
    return os.path.expandvars(expanded)


def _windows_shell_folder_value(hive_name: str, value_name: str) -> str:
    """Lê ``User Shell Folders\\<value_name>`` do Registro e expande ``%VAR%``.

    Essa é a fonte autoritativa do Windows para a Área de Trabalho/Menu Iniciar:
    cobre OneDrive (``%USERPROFILE%\\OneDrive\\Desktop``), redirecionamentos e
    nomes localizados (ex.: ``Área de Trabalho``) que variáveis de ambiente
    isoladas não garantem.
    """
    raw = _windows_registry_value(
        hive_name,
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        value_name,
    )
    if not raw:
        return ""
    return _expand_env_percent(raw)


def _epic_shortcut_dirs() -> list[Path]:
    """Pastas com atalhos ``.url`` (Desktop / OneDrive / Menu Iniciar) no Windows.

    Ordem de prioridade:
      1. Known Folders nativas (``SHGetKnownFolderPath``) -- cobrem o Desktop
         redirecionado pelo OneDrive sem depender de variáveis de ambiente;
      2. Registro ``User Shell Folders`` (incluindo a chave GUID do OneDrive
         ``{754AC886-DF64-4CBA-86B5-F7FBF4FBCEF5}``);
      3. candidatos derivados de ``USERPROFILE``/``HOME``/``Path.home()``;
      4. variáveis ``OneDrive``/``OneDriveConsumer``/``OneDriveCommercial`` e
         ``PUBLIC``;
      5. Menu Iniciar (Programs) por usuário e para todos os usuários.
    Nunca depende exclusivamente de ``HOME`` (ausente no Windows).
    """
    dirs: list[Path] = []

    if sys.platform == "win32":
        # 1) Known Folders nativas (fonte mais confiável no Windows 11 + OneDrive).
        for folder_key in ("desktop", "public_desktop", "programs"):
            known = _windows_known_folder_path(folder_key)
            if known:
                dirs.append(Path(known))

        # 2) Registro do Windows (fonte autoritativa clássica).
        for hive_name, value_name in (
            ("HKCU", "Desktop"),
            ("HKCU", "{754AC886-DF64-4CBA-86B5-F7FBF4FBCEF5}"),
            ("HKCU", "Programs"),
            ("HKLM", "Common Desktop"),
            ("HKLM", "Common Programs"),
        ):
            value = _windows_shell_folder_value(hive_name, value_name)
            if value:
                dirs.append(Path(value))

    # 3) Bases por perfil do usuário.
    profile_bases: list[Path] = []
    for key in ("USERPROFILE", "HOME"):
        value = os.environ.get(key)
        if value:
            profile_bases.append(Path(value))
    try:
        profile_bases.append(Path.home())
    except Exception:  # pragma: no cover - Path.home() pode falhar em ambiente exótico
        pass

    for base in profile_bases:
        for name in _SHORTCUT_DESKTOP_NAMES:
            dirs.append(base / name)
        for one_drive_name in _SHORTCUT_ONEDRIVE_FOLDER_NAMES:
            for name in _SHORTCUT_DESKTOP_NAMES:
                dirs.append(base / one_drive_name / name)

    # 3) Raízes explícitas do OneDrive e Área de Trabalho pública.
    for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(key)
        if value:
            for name in _SHORTCUT_DESKTOP_NAMES:
                dirs.append(Path(value) / name)
    public = os.environ.get("PUBLIC")
    if public:
        for name in _SHORTCUT_DESKTOP_NAMES:
            dirs.append(Path(public) / name)

    # 4) Menu Iniciar (Programs) por usuário e para todos os usuários.
    appdata = os.environ.get("APPDATA")
    if appdata:
        dirs.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    program_data = os.environ.get("PROGRAMDATA")
    if program_data:
        dirs.append(Path(program_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs")

    return _dedupe_paths(dirs)


def _decode_bytes(raw: bytes) -> str:
    """Decodifica bytes tolerando BOM/UTF-8/UTF-16/``cp1252``/``latin-1``.

    A ordem prioriza os formatos realmente usados pelo Windows para ``.url`` e
    JSONs de manifesto: ``utf-8-sig`` (BOM), ``utf-16`` (com ou sem BOM, detectado
    por bytes nulos), ``utf-8`` e, por fim, ``cp1252``/``latin-1``.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw.count(b"\x00") > max(1, len(raw) // 4):
        # UTF-16 sem BOM (típico do Windows): quase metade dos bytes é 0x00.
        for encoding in ("utf-16-le", "utf-16-be"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for encoding in ("cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _read_text_utf8sig(path: Path) -> str:
    """Lê um arquivo tolerando BOM UTF-8 e demais codificações do Windows."""
    raw = path.read_bytes()
    return _decode_bytes(raw)


_URL_LINE_RE = re.compile(r"^\s*url\s*=\s*(?P<value>.+?)\s*$", re.IGNORECASE)


def _read_url_shortcut(path: Path) -> str:
    """Extrai a ``URL=`` de um atalho ``.url`` (INI) com fallback linha a linha.

    Tolera ``utf-8``/``utf-16``/``cp1252`` (via ``_read_text_utf8sig``), múltiplas
    seções (ex.: ``[{GUID}]`` da Steam), ``URL`` com espaços ao redor do ``=`` e
    valores com ``:`` literal, ``%3A`` e/ou ``&silent=true``.
    """
    try:
        text = _read_text_utf8sig(path)
    except OSError:
        return ""
    try:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(text)
        for section in parser.sections():
            if parser.has_option(section, "URL"):
                return parser.get(section, "URL").strip()
    except configparser.Error:
        pass
    for line in text.splitlines():
        match = _URL_LINE_RE.match(line)
        if match:
            return match.group("value").strip()
    return ""


def _epic_app_name_from_uri(uri: str) -> str:
    """Extrai o ``AppName`` de uma URI ``com.epicgames.launcher://apps/...``."""
    index = (uri or "").casefold().find(_EPIC_URI_MARKER)
    if index == -1:
        return ""
    rest = uri[index + len(_EPIC_URI_MARKER):]
    rest = rest.split("?", 1)[0].split("#", 1)[0]
    parts = [part for part in unquote(rest).split(":") if part]
    if not parts:
        return ""
    # ``namespace:item:app`` -> app; ``app`` -> app.
    return parts[-1].strip() if len(parts) >= 3 else parts[0].strip()


def _epic_launch_target(app_name: str, namespace: str = "", item_id: str = "") -> str:
    """Monta a URI oficial da Epic (completa quando há namespace/item; senão simples)."""
    app_name = str(app_name or "").strip()
    namespace = str(namespace or "").strip()
    item_id = str(item_id or "").strip()
    if namespace and item_id and app_name:
        return (
            f"{_EPIC_URI_MARKER}"
            f"{quote(namespace, safe='')}%3A{quote(item_id, safe='')}%3A{quote(app_name, safe='')}"
            "?action=launch&silent=true"
        )
    return f"{_EPIC_URI_MARKER}{quote(app_name, safe='')}?action=launch&silent=true"


def _epic_name_from_install_location(install_location: str) -> str:
    """Humaniza a pasta final de ``InstallLocation`` (ex.: ``Fall_Guys``, ``AlanWake2``)."""
    if not install_location:
        return ""
    try:
        folder = PureWindowsPath(install_location).name
    except Exception:
        folder = ""
    folder = folder.strip()
    if not folder:
        return ""
    value = folder.replace("_", " ").replace("-", " ")
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value)  # CamelCase -> palavras
    return re.sub(r"\s+", " ", value).strip()


def _epic_display_name(app_name: str, install_location: str = "") -> str:
    """Nome legível para entradas sem ``DisplayName`` (alias -> pasta -> AppName)."""
    alias = _EPIC_APPNAME_ALIASES.get(str(app_name or "").casefold())
    if alias:
        return alias
    human = _epic_name_from_install_location(install_location)
    if human:
        return human
    return str(app_name or "").strip()


def _epic_name_candidates(app_name: str, display_name: str, install_location: str) -> tuple[str, ...]:
    """Todos os nomes alternativos úteis para a busca de um mesmo jogo Epic."""
    candidates: list[str] = []
    if display_name:
        candidates.append(display_name)
    alias = _EPIC_APPNAME_ALIASES.get(str(app_name or "").casefold())
    if alias:
        candidates.append(alias)
    human = _epic_name_from_install_location(install_location)
    if human:
        candidates.append(human)
    if app_name:
        candidates.append(app_name)
    return tuple(candidates)


def _epic_name_aliases(candidates: Iterable[str], primary: str) -> tuple[str, ...]:
    """Remove o nome primário e duplicatas normalizadas da lista de candidatos."""
    primary_key = _normalize_game_name(primary)
    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        text = str(candidate or "").strip()
        key = _normalize_game_name(text)
        if not text or not key or key == primary_key or key in seen:
            continue
        seen.add(key)
        result.append(text)
    return tuple(result)


def _epic_is_game(data: dict[str, Any]) -> bool:
    """Filtra entradas de engine/plugin/addon sem categoria de jogo."""
    categories = data.get("AppCategories")
    if categories is None:
        return True
    if isinstance(categories, str):
        items = [categories]
    elif isinstance(categories, (list, tuple)):
        items = [str(item) for item in categories]
    else:
        return True
    lowered = {item.strip().casefold() for item in items if item.strip()}
    if not lowered:
        return True
    if lowered & {"games", "game", "applications", "application"}:
        return True
    # Apenas engines/plugins/addons -> não é um jogo jogável.
    return not lowered <= {"engines", "engine", "plugins", "plugin", "addons", "addon"}


def _epic_entry_from_data(data: Any) -> GameEntry | None:
    """Converte o conteúdo de um ``*.item`` em :class:`GameEntry` (ou ``None``)."""
    if not isinstance(data, dict):
        return None
    if data.get("bIsIncompleteInstall"):
        launch_executable = str(data.get("LaunchExecutable") or "").strip()
        install_location = str(data.get("InstallLocation") or "").strip()
        installed_on_disk = bool(install_location) and Path(install_location).is_dir()
        # Instalação apenas com patch pendente na fila continua descoberível.
        if not launch_executable and not installed_on_disk:
            return None
    app_name = str(data.get("AppName") or "").strip()
    display_name = str(data.get("DisplayName") or "").strip()
    main_app = str(data.get("MainGameAppName") or "").strip()
    if main_app and main_app != app_name:
        # DLC/conteúdo extra do jogo base. ``MainGameAppName`` ausente/vazio é jogo.
        return None
    if not _epic_is_game(data):
        return None
    effective_app_name = app_name or main_app
    if not effective_app_name:
        return None
    install_location = str(data.get("InstallLocation") or "").strip()
    name = display_name or _epic_display_name(effective_app_name, install_location)
    if not name:
        return None
    namespace = str(data.get("CatalogNamespace") or data.get("NamespaceId") or "").strip()
    item_id = str(data.get("CatalogItemId") or data.get("ItemId") or "").strip()
    aliases = _epic_name_aliases(
        _epic_name_candidates(effective_app_name, display_name, install_location), name
    )
    return GameEntry(
        name=name,
        store="epic",
        launch_kind="url",
        launch_target=_epic_launch_target(effective_app_name, namespace, item_id),
        app_id=effective_app_name,
        aliases=aliases,
    )


def _epic_entries_from_launcher_installed(data: Any) -> list[GameEntry]:
    """Converte ``LauncherInstalled.dat`` em jogos (schema real ``InstallationList``)."""
    entries: list[GameEntry] = []
    if not isinstance(data, dict):
        return entries
    records: list[dict[str, Any]] = []
    installation_list = data.get("InstallationList")
    if isinstance(installation_list, list):
        records.extend(item for item in installation_list if isinstance(item, dict))
    else:
        # Defensivo: formato dict plano ``{"<chave>": {...}}``.
        for key, value in data.items():
            if isinstance(value, dict):
                record = dict(value)
                record.setdefault("AppName", key)
                records.append(record)
    seen: set[str] = set()
    for record in records:
        app_name = str(record.get("AppName") or "").strip()
        install_location = str(record.get("InstallLocation") or "").strip()
        if not app_name and not install_location:
            continue
        name = _epic_display_name(app_name, install_location)
        if not name:
            continue
        dedup_key = (app_name or name).casefold()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        namespace = str(record.get("CatalogNamespace") or record.get("NamespaceId") or "").strip()
        item_id = str(record.get("CatalogItemId") or record.get("ItemId") or "").strip()
        aliases = _epic_name_aliases(_epic_name_candidates(app_name, "", install_location), name)
        entries.append(
            GameEntry(
                name=name,
                store="epic",
                launch_kind="url",
                launch_target=_epic_launch_target(app_name or name, namespace, item_id),
                app_id=app_name or name,
                aliases=aliases,
            )
        )
    return entries


def _epic_entries_from_items() -> list[GameEntry]:
    """Fonte 1: manifestos ``*.item`` (ProgramData + Registro)."""
    entries: list[GameEntry] = []
    for directory in _epic_manifests_dirs():
        if not directory.is_dir():
            continue
        try:
            items = sorted(directory.glob("*.item"))
        except OSError as exc:
            _safe_log(f"[GameLauncher] Epic: falha ao listar '{directory}': {exc}")
            continue
        for item in items:
            try:
                text = _read_text_utf8sig(item)
            except OSError as exc:
                _safe_log(f"[GameLauncher] Epic: {item.name} ignorado (leitura): {exc}")
                continue
            try:
                data = json.loads(text)
            except ValueError as exc:
                # Manifesto corrompido não derruba a descoberta dos demais.
                _safe_log(f"[GameLauncher] Epic: {item.name} ignorado (JSON inválido): {exc}")
                continue
            entry = _epic_entry_from_data(data)
            if entry is not None:
                entries.append(entry)
    return entries


def _epic_entries_from_installed_dat() -> list[GameEntry]:
    """Fonte 2: ``LauncherInstalled.dat`` (ProgramData + per-user ``%LOCALAPPDATA%``)."""
    entries: list[GameEntry] = []
    seen_apps: set[str] = set()
    for path in _epic_launcher_installed_paths():
        if not path.is_file():
            continue
        try:
            text = _read_text_utf8sig(path)
        except OSError as exc:
            _safe_log(f"[GameLauncher] Epic: LauncherInstalled.dat ilegível ({path}): {exc}")
            continue
        try:
            data = json.loads(text)
        except ValueError as exc:
            _safe_log(f"[GameLauncher] Epic: LauncherInstalled.dat JSON inválido ({path}): {exc}")
            continue
        for entry in _epic_entries_from_launcher_installed(data):
            dedup_key = _epic_dedup_key(entry)
            if dedup_key in seen_apps:
                continue
            seen_apps.add(dedup_key)
            entries.append(entry)
    return entries


_MAX_SHORTCUT_DEPTH = 3


def _iter_url_files(root: Path, max_depth: int = _MAX_SHORTCUT_DEPTH):
    """Gera arquivos ``*.url`` sob ``root`` (até ``max_depth`` níveis).

    Cada diretório e cada entrada é isolado em ``try/except OSError`` para que um
    reparse point/junction problemático do OneDrive (ou uma subpasta sem
    permissão) nunca aborte a varredura do nível raiz, onde ficam os atalhos do
    Desktop.
    """
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    if _safe_is_dir(entry):
                        if depth < max_depth:
                            stack.append((Path(entry.path), depth + 1))
                        continue
                    if entry.name.casefold().endswith(".url"):
                        yield Path(entry.path)
        except OSError:
            continue


def _epic_shortcut_scan() -> tuple[list[GameEntry], int, int, int]:
    """Fonte ``.url``: devolve ``(entradas, dirs_existentes, arquivos, erros)``.

    Cada arquivo ``*.url`` é lido dentro do seu próprio ``try/except``: um atalho
    corrompido, sem permissão ou uma seção ``[{...}]`` da Steam nunca interrompe a
    leitura dos demais ``.url`` da mesma pasta.
    """
    entries: list[GameEntry] = []
    seen: set[str] = set()
    existing_dirs = [directory for directory in _epic_shortcut_dirs() if directory.is_dir()]
    url_files_scanned = 0
    url_errors = 0
    for directory in existing_dirs:
        for shortcut in _iter_url_files(directory):
            url_files_scanned += 1
            try:
                uri = _read_url_shortcut(shortcut)
            except Exception as exc:  # noqa: BLE001 - nunca abortar por um .url ruim
                url_errors += 1
                _safe_log(f"[GameLauncher] Epic: {shortcut.name} ignorado ({exc})")
                continue
            if not uri or _EPIC_URI_MARKER not in uri.casefold():
                continue
            app_name = _epic_app_name_from_uri(uri)
            raw_name = shortcut.stem.strip()
            if not raw_name and not app_name:
                continue
            display = _epic_display_name(app_name, "") if app_name else ""
            name = raw_name or display or app_name
            # Se o nome do arquivo for apenas o codinome (ex.: "Sugar.url"), prefira
            # o nome amigável conhecido ("Rocket League").
            if app_name and display and _normalize_game_name(raw_name) == _normalize_game_name(app_name):
                name = display
            dedup_key = (app_name or name).casefold()
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            friendly_alias = _EPIC_APPNAME_ALIASES.get(str(app_name or "").casefold(), "")
            aliases = _epic_name_aliases((app_name, friendly_alias, raw_name), name)
            entries.append(
                GameEntry(
                    name=name or app_name,
                    store="epic",
                    launch_kind="url",
                    launch_target=uri,
                    app_id=app_name or name,
                    aliases=aliases,
                )
            )
    return entries, len(existing_dirs), url_files_scanned, url_errors


def _epic_entries_from_shortcuts() -> list[GameEntry]:
    """Fonte ``.url``: atalhos (Desktop / OneDrive / Menu Iniciar) com URI da Epic."""
    entries, _dirs, _files, _errors = _epic_shortcut_scan()
    return entries


def _epic_dedup_key(entry: GameEntry) -> str:
    """Chave de deduplicação de um jogo Epic (AppName normalizado; senão nome)."""
    return _normalize_game_name(entry.app_id) or _normalize_game_name(entry.name)


def _merge_epic_entries(existing: GameEntry, new: GameEntry) -> GameEntry:
    """Mescla duas entradas do mesmo jogo preservando nomes e a URI mais completa."""
    name = existing.name or new.name
    aliases = _epic_name_aliases(
        (*existing.aliases, existing.name, *new.aliases, new.name), name
    )
    target = existing.launch_target
    if ("%3A" not in target) and ("%3A" in new.launch_target):
        target = new.launch_target
    elif not target:
        target = new.launch_target
    return GameEntry(
        name=name,
        store="epic",
        launch_kind="url",
        launch_target=target,
        app_id=existing.app_id or new.app_id,
        aliases=aliases,
        install_dir=existing.install_dir or new.install_dir,
    )


def _log_epic_diagnostic(url_errors: int = 0) -> None:
    """Loga candidatos (sem dados sensíveis) quando nenhum jogo Epic é indexado."""
    try:
        existing_shortcuts = sorted(
            str(path) for path in _epic_shortcut_dirs() if path.is_dir()
        )
        existing_libs = sorted(str(path) for path in _epic_library_dirs() if path.is_dir())
    except Exception as exc:  # noqa: BLE001 - diagnóstico nunca quebra a descoberta
        _safe_log(f"[GameLauncher] Epic: falha no diagnóstico: {exc}")
        return
    _safe_log(
        "[GameLauncher] Epic: nenhum jogo encontrado. "
        f"shortcut_dirs=[{', '.join(existing_shortcuts) or 'nenhuma'}]; "
        f"lib_dirs=[{', '.join(existing_libs) or 'nenhuma'}]; "
        f"url_errors={url_errors}"
    )


def discover_epic_games() -> list[GameEntry]:
    """Indexa jogos da Epic combinando ``.item``, ``.egstore/*.mancpn``, ``.url`` e ``LauncherInstalled.dat``.

    Ordem de prioridade (o merge preserva a entrada de maior prioridade):
    ``.item`` > ``.egstore/*.mancpn`` > ``.url`` > ``LauncherInstalled.dat``.
    Cada fonte é isolada: uma falha (arquivo corrompido, disco ausente) não
    interrompe as demais. As entradas são deduplicadas pelo ``AppName`` e os
    nomes alternativos são preservados para a busca.
    """
    item_entries = _epic_entries_from_items()
    mancpn_entries, library_dirs_count = _epic_egstore_entries()
    url_entries, shortcut_dirs_count, url_files_count, url_errors = _epic_shortcut_scan()
    dat_entries = _epic_entries_from_installed_dat()

    games: list[GameEntry] = []
    index: dict[str, int] = {}

    def _add(entry: GameEntry) -> None:
        key = _epic_dedup_key(entry)
        if key in index:
            position = index[key]
            games[position] = _merge_epic_entries(games[position], entry)
        else:
            index[key] = len(games)
            games.append(entry)

    for entry in item_entries:
        _add(entry)
    for entry in mancpn_entries:
        _add(entry)
    for entry in url_entries:
        _add(entry)
    for entry in dat_entries:
        _add(entry)

    _safe_log(
        f"[GameLauncher] Epic: {len(games)} jogos indexados "
        f"(item={len(item_entries)}, mancpn={len(mancpn_entries)}, "
        f"dat={len(dat_entries)}, url={len(url_entries)}; "
        f"lib_dirs={library_dirs_count}, shortcut_dirs={shortcut_dirs_count}, "
        f"url_files={url_files_count}, url_errors={url_errors})"
    )
    if not games:
        _log_epic_diagnostic(url_errors)
    return games


# --------------------------------------------------------------------------- #
# Heroic Games Launcher (Linux)
# --------------------------------------------------------------------------- #
def _heroic_installed_paths() -> list[Path]:
    home = Path.home()
    return _dedupe_paths(
        [
            home / ".config" / "heroic" / "legendaryConfig" / "legendary" / "installed.json",
            home / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic"
            / "legendaryConfig" / "legendary" / "installed.json",
        ]
    )


def _heroic_entries_from_data(data: Any) -> list[GameEntry]:
    """Converte o ``installed.json`` do Heroic/Legendary em entradas de jogo."""
    entries: list[GameEntry] = []
    if not isinstance(data, dict):
        return entries
    for app_name, info in data.items():
        if not isinstance(info, dict):
            continue
        if info.get("is_dlc"):
            continue
        title = str(info.get("title") or "").strip()
        resolved = str(info.get("app_name") or app_name).strip()
        if not title or not resolved:
            continue
        entries.append(
            GameEntry(
                name=title,
                store="heroic",
                launch_kind="url",
                launch_target=f"heroic://launch/legendary/{resolved}",
                app_id=resolved,
            )
        )
    return entries


def discover_heroic_games() -> list[GameEntry]:
    games: list[GameEntry] = []
    seen: set[str] = set()
    for path in _heroic_installed_paths():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        for entry in _heroic_entries_from_data(data):
            if entry.app_id not in seen:
                seen.add(entry.app_id)
                games.append(entry)
    return games

# --------------------------------------------------------------------------- #
# Lutris (Linux) -- detecção básica via banco SQLite ``pga.db``
# --------------------------------------------------------------------------- #
def discover_lutris_games() -> list[GameEntry]:
    db = Path.home() / ".local" / "share" / "lutris" / "pga.db"
    games: list[GameEntry] = []
    if not db.is_file():
        return games
    try:
        import sqlite3  # noqa: PLC0415

        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except Exception:
        return games
    try:
        rows: list[tuple[Any, ...]] = []
        for query in (
            "SELECT id, name FROM games WHERE installed = 1 AND COALESCE(hidden, 0) = 0",
            "SELECT id, name FROM games WHERE installed = 1",
            "SELECT id, name FROM games",
        ):
            try:
                rows = connection.execute(query).fetchall()
                break
            except Exception:
                continue
        for row in rows:
            game_id, name = row[0], row[1]
            if not name:
                continue
            games.append(
                GameEntry(
                    name=str(name),
                    store="lutris",
                    launch_kind="url",
                    launch_target=f"lutris:rungameid/{game_id}",
                    app_id=str(game_id),
                )
            )
    except Exception:
        pass
    finally:
        try:
            connection.close()
        except Exception:
            pass
    return games


# --------------------------------------------------------------------------- #
# Riot Games (Windows)
# --------------------------------------------------------------------------- #
def _riot_installs_file() -> Path:
    program_data = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return Path(program_data) / "Riot Games" / "RiotClientInstalls.json"


def _normalize_exe_path(path: str) -> str:
    """Normaliza um caminho de executável (barras ``/`` -> ``\\`` no Windows)."""
    cleaned = (path or "").strip().strip('"')
    if cleaned and sys.platform == "win32":
        cleaned = cleaned.replace("/", "\\")
    return cleaned


def _extract_exe_path(value: str) -> str:
    match = re.search(r"^(.*?\.exe)\b", value or "", re.IGNORECASE)
    if match:
        return _normalize_exe_path(match.group(1))
    return ""


def _iter_riot_install_strings(data: Any) -> list[str]:
    """Coleta todos os caminhos de string em ``RiotClientInstalls.json``.

    Inclui os valores de ``associated_client`` (um dicionário ``diretório -> exe``
    presente em instalações que registram League/Valorant de forma explícita).
    """
    values: list[str] = []
    if not isinstance(data, dict):
        return values
    for value in data.values():
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, dict):
            values.extend(str(item) for item in value.values() if isinstance(item, str))
    return values


def _riot_exe_from_installs(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("rc_live", "rc_default", "rc_beta"):
        value = data.get(key)
        if isinstance(value, str):
            path = _extract_exe_path(value)
            if path:
                return path
    for value in _iter_riot_install_strings(data):
        path = _extract_exe_path(value)
        if path and path.casefold().endswith("riotclientservices.exe"):
            return path
    return ""


def _riot_installed_products(data: Any) -> set[str]:
    """Confirma jogos instalados via ``associated_client`` / caminhos conhecidos."""
    products: set[str] = set()
    if not isinstance(data, dict):
        return products
    for value in _iter_riot_install_strings(data):
        lowered = value.casefold()
        if "leagueclient.exe" in lowered or "league of legends" in lowered:
            products.add("league_of_legends")
        if "valorant" in lowered:
            products.add("valorant")
    return products


def _riot_installs_data() -> dict[str, Any]:
    installs = _riot_installs_file()
    if not installs.is_file():
        return {}
    try:
        value = json.loads(installs.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def find_riot_client() -> str:
    """Caminho do ``RiotClientServices.exe`` (ou ``""`` quando não instalado).

    Nunca retorna um caminho inexistente: o fallback clássico só é aceito após
    ``os.path.isfile`` confirmar, evitando falsos positivos.
    """
    data = _riot_installs_data()
    exe = _riot_exe_from_installs(data)
    if exe and os.path.isfile(exe):
        return exe
    fallback = _normalize_exe_path(r"C:\Riot Games\Riot Client\RiotClientServices.exe")
    if fallback and os.path.isfile(fallback):
        return fallback
    return ""


def _riot_entries_from_exe(exe: str) -> list[GameEntry]:
    return [
        GameEntry(
            name="Valorant",
            store="riot",
            launch_kind="command",
            launch_target=exe,
            launch_args=("--launch-product=valorant", "--launch-patchline=live"),
            app_id="valorant",
        ),
        GameEntry(
            name="League of Legends",
            store="riot",
            launch_kind="command",
            launch_target=exe,
            launch_args=("--launch-product=league_of_legends", "--launch-patchline=live"),
            app_id="league_of_legends",
        ),
        GameEntry(
            name="Riot Client",
            store="riot",
            launch_kind="command",
            launch_target=exe,
            launch_args=(),
            app_id="riot_client",
        ),
    ]


def discover_riot_games() -> list[GameEntry]:
    if sys.platform != "win32":
        return []
    exe = find_riot_client()
    if not exe:
        return []
    installed = _riot_installed_products(_riot_installs_data())
    if installed:
        _safe_log(f"[GameLauncher] Riot: produtos instalados confirmados: {sorted(installed)}")
    return _riot_entries_from_exe(exe)

# --------------------------------------------------------------------------- #
# Launchers avulsos (Steam, Epic, EA, Battle.net, Ubisoft, GOG, Xbox, ...)
# --------------------------------------------------------------------------- #
# (nome, store, candidatos de caminho, argumentos)
_WINDOWS_LAUNCHERS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("Steam", "steam", (r"%ProgramFiles(x86)%\Steam\steam.exe", r"%ProgramFiles%\Steam\steam.exe"), ()),
    ("Epic Games Launcher", "epic", (
        r"%ProgramFiles(x86)%\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe",
        r"%ProgramFiles(x86)%\Epic Games\Launcher\Portal\Binaries\Win32\EpicGamesLauncher.exe",
    ), ()),
    ("EA App", "ea", (
        r"%ProgramFiles%\Electronic Arts\EA Desktop\EA Desktop\EADesktop.exe",
        r"%ProgramFiles(x86)%\Origin\Origin.exe",
    ), ()),
    ("Battle.net", "battlenet", (
        r"%ProgramFiles(x86)%\Battle.net\Battle.net Launcher.exe",
        r"%ProgramFiles(x86)%\Battle.net\Battle.net.exe",
    ), ()),
    ("Ubisoft Connect", "ubisoft", (
        r"%ProgramFiles(x86)%\Ubisoft\Ubisoft Game Launcher\UbisoftConnect.exe",
        r"%ProgramFiles(x86)%\Ubisoft\Ubisoft Game Launcher\UbisoftGameLauncher.exe",
    ), ()),
    ("GOG Galaxy", "gog", (r"%ProgramFiles(x86)%\GOG Galaxy\GalaxyClient.exe",), ()),
    ("Minecraft Launcher", "minecraft", (
        r"%ProgramFiles(x86)%\Minecraft Launcher\MinecraftLauncher.exe",
        r"%ProgramFiles%\Minecraft Launcher\MinecraftLauncher.exe",
    ), ()),
    ("Prism Launcher", "prism", (
        r"%ProgramFiles%\PrismLauncher\prismlauncher.exe",
        r"%LOCALAPPDATA%\Programs\PrismLauncher\prismlauncher.exe",
    ), ()),
    ("OBS Studio", "obs", (r"%ProgramFiles%\obs-studio\bin\64bit\obs64.exe",), ()),
    ("Discord", "discord", (r"%LOCALAPPDATA%\Discord\Update.exe",), ("--processStart", "Discord.exe")),
    ("Xbox", "xbox", (r"%LOCALAPPDATA%\Microsoft\WindowsApps\gamelaunchhelper.exe",), ()),
    ("Riot Client", "riot", (r"C:\Riot Games\Riot Client\RiotClientServices.exe",), ()),
)

# (nome, store, comandos no PATH, ids flatpak, argumentos)
_LINUX_LAUNCHERS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    ("Steam", "steam", ("steam",), ("com.valvesoftware.Steam",), ()),
    ("Heroic Games Launcher", "heroic", ("heroic",), ("com.heroicgameslauncher.hgl",), ()),
    ("Lutris", "lutris", ("lutris",), ("net.lutris.Lutris",), ()),
    ("Minecraft Launcher", "minecraft", ("minecraft-launcher",), ("com.mojang.Minecraft",), ()),
    ("Prism Launcher", "prism", ("prismlauncher", "prism-launcher"), ("org.prismlauncher.PrismLauncher",), ()),
    ("Discord", "discord", ("discord",), ("com.discordapp.Discord",), ()),
    ("OBS Studio", "obs", ("obs", "obs-studio"), ("com.obsproject.Studio",), ()),
)


def _first_existing_expanded(candidates: Iterable[str]) -> str:
    for candidate in candidates:
        expanded = os.path.expandvars(candidate)
        if Path(expanded).is_file():
            return expanded
    return ""


def _flatpak_installed(app_id: str) -> bool:
    locations = (
        Path("/var/lib/flatpak/app") / app_id,
        Path.home() / ".local" / "share" / "flatpak" / "app" / app_id,
    )
    return any(location.is_dir() for location in locations)

def discover_launcher_apps() -> list[GameEntry]:
    """Descobre os launchers avulsos instalados (comando ou URL scheme)."""
    entries: list[GameEntry] = []
    if sys.platform == "win32":
        for name, store, candidates, args in _WINDOWS_LAUNCHERS:
            if store == "riot":
                # O Riot Client usa o caminho realmente registrado (Registro +
                # fallback validado), e não um candidato fixo.
                riot_exe = find_riot_client()
                if riot_exe:
                    entries.append(
                        GameEntry(
                            name="Riot Client",
                            store="riot",
                            launch_kind="command",
                            launch_target=riot_exe,
                            launch_args=(),
                            app_id="riot",
                        )
                    )
                continue
            found = _first_existing_expanded(candidates)
            if found:
                entries.append(
                    GameEntry(
                        name=name,
                        store=store,
                        launch_kind="command",
                        launch_target=found,
                        launch_args=args,
                        app_id=store,
                    )
                )
    else:
        flatpak = shutil.which("flatpak")
        for name, store, commands, flatpak_ids, args in _LINUX_LAUNCHERS:
            target = ""
            launch_args = args
            for command in commands:
                found = shutil.which(command)
                if found:
                    target = found
                    break
            if not target and flatpak:
                for app_id in flatpak_ids:
                    if _flatpak_installed(app_id):
                        target, launch_args = flatpak, ("run", app_id)
                        break
            if target:
                entries.append(
                    GameEntry(
                        name=name,
                        store=store,
                        launch_kind="command",
                        launch_target=target,
                        launch_args=launch_args,
                        app_id=store,
                    )
                )
    return entries


def discover_launchers() -> list[GameEntry]:
    """Launchers avulsos instalados (inclui o Riot Client quando presente).

    Alias público de :func:`discover_launcher_apps`, usado por ``open_application``
    e ``open_game`` para expor o Riot Client sem ``--launch-product``.
    """
    return discover_launcher_apps()


def discover_games() -> list[GameEntry]:
    """Executa todos os descobridores; cada falha isolada não derruba o resto."""
    games: list[GameEntry] = []
    for discoverer in (
        discover_steam_games,
        discover_epic_games,
        discover_heroic_games,
        discover_lutris_games,
        discover_riot_games,
        discover_launcher_apps,
    ):
        try:
            games.extend(discoverer())
        except Exception:
            continue
    return games


# --------------------------------------------------------------------------- #
# Índice em memória (TTL de 5 min). Nunca é cacheado por consulta.
# --------------------------------------------------------------------------- #
_cache: tuple[float, list[GameEntry]] | None = None
_cache_lock = threading.Lock()


def get_games(force_refresh: bool = False) -> list[GameEntry]:
    """Retorna a lista de jogos indexada (reaproveitando o cache dentro do TTL)."""
    global _cache
    now = time.monotonic()
    if not force_refresh:
        with _cache_lock:
            cached = _cache
        if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]
    games = discover_games()
    with _cache_lock:
        _cache = (time.monotonic(), games)
    return games


def reset_cache() -> None:
    """Limpa o índice em memória (usado em testes e após mudanças de instalação)."""
    global _cache
    with _cache_lock:
        _cache = None

# --------------------------------------------------------------------------- #
# Busca aproximada (fuzzy) e abertura
# --------------------------------------------------------------------------- #
def _score(query: str, name: str) -> float:
    """Similaridade 0..1 entre consulta e nome (já normalizados)."""
    if not query or not name:
        return 0.0
    if query == name:
        return 1.0
    if name.startswith(query) or query in name:
        # Prefere o nome mais próximo do tamanho da consulta entre os que contêm.
        penalty = max(0, len(name) - len(query)) * 0.002
        return max(0.0, 0.94 - penalty)
    base = SequenceMatcher(None, query, name).ratio()
    # Comparação compacta (sem espaços): "rocket league" ~ "rocketleague",
    # "gta v" ~ "gtav". Cobre codinomes e pastas de instalação sem separadores.
    compact_query = query.replace(" ", "")
    compact_name = name.replace(" ", "")
    if compact_query and compact_name:
        if compact_query == compact_name:
            base = max(base, 0.95)
        elif compact_name.startswith(compact_query) or compact_query in compact_name:
            base = max(base, 0.90)
        else:
            base = max(base, SequenceMatcher(None, compact_query, compact_name).ratio())
    return base


def _entry_score(query: str, entry: GameEntry) -> float:
    """Melhor similaridade entre a consulta e o nome/aliases de um jogo."""
    best = _score(query, _normalize_game_name(entry.name))
    for alias in entry.aliases:
        best = max(best, _score(query, _normalize_game_name(alias)))
    return best


def _search_entries(
    query: str,
    games: Iterable[GameEntry],
    store: str | None = None,
    limit: int = 8,
) -> list[GameEntry]:
    """Filtra por loja e devolve os jogos acima do limiar, do mais para o menos similar."""
    normalized = _normalize_game_name(expand_game_alias(query))
    if not normalized:
        return []
    pool = [entry for entry in games if store is None or entry.store == store]
    scored = [(_entry_score(normalized, entry), entry) for entry in pool]
    matches = [pair for pair in scored if pair[0] >= MATCH_THRESHOLD]
    matches.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in matches[:limit]]


def search_games(query: str, store: str | None = None, limit: int = 8) -> list[GameEntry]:
    """Busca jogos instalados por nome, opcionalmente filtrando pela loja."""
    return _search_entries(query, get_games(), store, limit)


def _best_match(
    query: str,
    games: Iterable[GameEntry],
    store: str | None = None,
) -> tuple[GameEntry | None, list[GameEntry]]:
    """Retorna (melhor, []) ou (None, alternativas) quando há empate/ambiguidade."""
    matches = _search_entries(query, games, store)
    if not matches:
        return None, []
    normalized = _normalize_game_name(expand_game_alias(query))
    scored = [(_entry_score(normalized, entry), entry) for entry in matches]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score = scored[0][0]
    close = [entry for score, entry in scored if best_score - score <= AMBIGUITY_MARGIN]
    if len(close) > 1:
        return None, close
    return scored[0][1], []


def find_best_game(
    query: str,
    store: str | None = None,
) -> tuple[GameEntry | None, list[GameEntry]]:
    """Melhor jogo instalado para a consulta (ou alternativas ambíguas)."""
    return _best_match(query, get_games(), store)


def _open_url(url: str) -> bool:
    """Abre um esquema/URL no handler padrão do SO."""
    if not url:
        return False
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", url], close_fds=True, start_new_session=True)
        else:
            subprocess.Popen(["open", url], close_fds=True, start_new_session=True)
        return True
    except Exception:
        return False


def _run_command(target: str, args: tuple[str, ...] = ()) -> bool:
    """Dispara um executável (ou URL scheme) destacado do processo atual."""
    if not target:
        return False
    if "://" in target:
        return _open_url(target)
    argv = [target, *args]
    # Log do comando exato disparado (sem segredos) para diagnóstico no log.
    _safe_log(f"[GameLauncher] Executando: {' '.join(argv)}")
    kwargs: dict[str, Any] = {"close_fds": True}
    if sys.platform.startswith("linux"):
        kwargs["start_new_session"] = True
    elif sys.platform == "win32":
        # Launchers/jogos são apps GUI: usamos DETACHED_PROCESS (para sobreviver ao
        # fechamento do app) e NÃO adicionamos CREATE_NO_WINDOW — as duas flags são
        # mutuamente exclusivas na Win32 API. Não há chamadas utilitárias de console
        # neste módulo, então não há "flash" de janela a suprimir aqui.
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    try:
        subprocess.Popen(argv, **kwargs)
        return True
    except (OSError, ValueError) as exc:
        _safe_log(f"[GameLauncher] Falha ao executar {argv[0]!r}: {exc}")
        return False


def launch_game(entry: GameEntry) -> bool:
    """Abre um :class:`GameEntry` pela forma correta (URL scheme ou comando)."""
    if entry.launch_kind == "url":
        if _EPIC_URI_MARKER in entry.launch_target:
            # Só a URI completa (com ``&silent=true``) abre direto sem diálogo.
            _safe_log(f"[GameLauncher] Executando Epic URI: {entry.launch_target}")
        return _open_url(entry.launch_target)
    return _run_command(entry.launch_target, entry.launch_args)


def _run_custom_target(value: str) -> bool:
    if "://" in value:
        return _open_url(value)
    if Path(value).exists() or shutil.which(value):
        return _run_command(value, ())
    return False


def _find_override(query: str, overrides: dict[str, Any]) -> str:
    """Caminho/URL customizado em ``config.json`` que sobrescreve a detecção."""
    normalized = normalize_words(query)
    if not normalized:
        return ""
    for key, value in (overrides or {}).items():
        text = str(value or "").strip()
        if text and normalize_words(str(key)) == normalized:
            return text
    return ""


def launch_game_by_name(
    query: str,
    store: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Resolve o jogo por nome e o abre. Retorna ``(sucesso, mensagem)``.

    ``overrides`` (vindo de ``config.json``, seção ``apps``/``games``) tem
    prioridade sobre a detecção automática.
    """
    query = (query or "").strip()
    if not query:
        return False, "Nenhum jogo informado."

    custom = _find_override(query, overrides or {})
    if custom:
        if _run_custom_target(custom):
            return True, f"Abrindo {query}."
        return False, f"Não foi possível abrir '{query}'."

    best, alternatives = find_best_game(query, store)
    if best is None and not alternatives:
        # 1 tentativa automática de re-scan antes de reportar "não encontrado"
        # (instalação nova ou índice em cache desatualizado).
        best, alternatives = _best_match(query, get_games(force_refresh=True), store)
    if best is not None:
        if launch_game(best):
            if best.store:
                return True, f"Abrindo {best.name} ({best.store})."
            return True, f"Abrindo {best.name}."
        return False, f"Encontrei {best.name}, mas não consegui abri-lo."

    if alternatives:
        names = ", ".join(entry.name for entry in alternatives[:3])
        return False, f"Encontrei mais de um jogo parecido: {names}. Qual deles você quer abrir?"

    if store:
        return False, f"Não encontrei o jogo '{query}' na loja {store}."
    return False, f"Não encontrei o jogo '{query}' instalado."
