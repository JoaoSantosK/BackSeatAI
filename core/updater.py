"""Motor de auto-atualização do BackSeatAI.

A lógica pura (verificação, download e validação de hash) fica em funções de
módulo, sem depender de Qt nem de internet nos testes. A ponte thread-safe com
a thread gráfica é a classe :class:`UpdateManager` (``QObject``), que emite
sinais na thread do Qt.

Consome GitHub Releases públicas de ``JoaoSantosK/BackSeatAI``: baixa o asset
adequado por plataforma (``BackSeatAI-Setup.exe`` no Windows,
``BackSeatAI-Linux-x86_64.tar.gz`` no Linux) e o ``SHA256SUMS.txt`` e valida o
SHA-256 antes de executar/aplicar qualquer coisa. A aplicação in-place no Linux
(zero-sudo, troca atômica com rollback) vive em ``core.updater_linux``.
Dependências: ``stdlib`` + ``requests`` + ``PySide6`` (nenhuma nova).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

import requests
from PySide6.QtCore import QObject, Signal

from core.version import GITHUB_REPOSITORY, RELEASES_URL
from core.version import __version__ as CURRENT_VERSION


# --------------------------------------------------------------------------- #
# Constantes
# --------------------------------------------------------------------------- #
API_LATEST_RELEASE = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases/latest"
USER_AGENT = f"BackSeatAI/{CURRENT_VERSION}"

# Hosts HTTPS confiáveis para download (redirects do GitHub Releases passam por
# ``objects.githubusercontent.com`` / ``release-assets.githubusercontent.com``).
TRUSTED_HOSTS = (
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)
TRUSTED_HOST_SUFFIX = ".githubusercontent.com"

INSTALLER_NAME = "BackSeatAI-Setup.exe"
SUMS_NAME = "SHA256SUMS.txt"
UPDATE_DIR_NAME = "BackSeatAI-Updater"
# Asset Linux (mesmo nome contratual de build.py/CI). Importado de
# ``core.updater_linux`` para manter uma única fonte de verdade, com fallback
# defensivo caso o módulo não possa ser importado.
try:  # pragma: no cover - o import direto é o caminho normal
    from core.updater_linux import LINUX_TARBALL_NAME
except Exception:  # noqa: BLE001
    LINUX_TARBALL_NAME = "BackSeatAI-Linux-x86_64.tar.gz"

_REQUEST_TIMEOUT = 10
_DOWNLOAD_TIMEOUT = (10, 30)
_CHUNK_SIZE = 65536


# --------------------------------------------------------------------------- #
# Exceções
# --------------------------------------------------------------------------- #
class UpdateError(Exception):
    """Erro genérico e amigável do updater."""


class NoReleaseError(UpdateError):
    """Nenhuma release publicada / estável (trata HTTP 404 sem erro visível)."""


class RateLimitError(UpdateError):
    """Rate limit da API do GitHub (HTTP 403 com remaining=0 ou HTTP 429)."""


class _DownloadCancelled(Exception):
    """Cancelamento cooperativo do download (uso interno)."""


# --------------------------------------------------------------------------- #
# Estruturas
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ReleaseInfo:
    """Metadados da release mais recente relevantes para a atualização."""

    version: str
    tag_name: str
    notes: str
    html_url: str
    installer_name: str
    installer_url: str
    installer_size: int
    sha256_url: str
    # Nome exato do asset selecionado na release (``BackSeatAI-Setup.exe`` no
    # Windows, ``BackSeatAI-Linux-x86_64.tar.gz`` no Linux). Campo com default
    # para manter compatibilidade retroativa com construções existentes.
    asset_name: str = ""


# --------------------------------------------------------------------------- #
# Lógica pura
# --------------------------------------------------------------------------- #
def parse_semver(version: str) -> tuple[int, int, int]:
    """Converte ``"v1.10.0"``/``"1.0.0-rc1"``/``"1.0"`` em ``(major, minor, patch)``.

    Ignora o prefixo ``v``/``V`` e qualquer sufixo de pré-release (``-rc1``) ou
    build metadata (``+build``), comparando sempre números — nunca strings.
    """
    text = str(version or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    text = re.split(r"[-+]", text, maxsplit=1)[0]
    numbers: list[int] = []
    for part in text.split(".")[:3]:
        chunk = part.strip()
        if not re.fullmatch(r"\d+", chunk):
            raise ValueError(f"Versao invalida: {version!r}")
        numbers.append(int(chunk))
    if not numbers:
        raise ValueError(f"Versao invalida: {version!r}")
    while len(numbers) < 3:
        numbers.append(0)
    return (numbers[0], numbers[1], numbers[2])


def is_newer_version(candidate: str, current: str) -> bool:
    """True se ``candidate`` for estritamente mais nova que ``current``."""
    return parse_semver(candidate) > parse_semver(current)


def is_trusted_github_url(url: str) -> bool:
    """Aceita apenas HTTPS em hosts GitHub/GitHubusercontent confiáveis."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host in TRUSTED_HOSTS:
        return True
    return host.endswith(TRUSTED_HOST_SUFFIX)


def parse_sha256_sums(content: str, filename: str = INSTALLER_NAME) -> str:
    """Extrai o hash SHA-256 (hex minúsculo) de ``filename`` em um ``SHA256SUMS``.

    Suporta ``<hash>  <filename>`` e ``<hash> *<filename>`` e a comparação do
    nome é case-insensitive (ignorando diretórios no caminho).
    """
    target = Path(filename).name.lower()
    for raw_line in str(content or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", line)
        if not match:
            continue
        digest, name = match.group(1), match.group(2).strip()
        if Path(name).name.lower() == target:
            return digest.lower()
    raise ValueError(f"Hash SHA-256 de {filename} ausente em SHA256SUMS.txt.")


# --------------------------------------------------------------------------- #
# Rede — Fase 1: checagem leve (sem baixar o instalador)
# --------------------------------------------------------------------------- #
def fetch_latest_release(
    timeout: float = _REQUEST_TIMEOUT,
    platform_name: Optional[str] = None,
    machine: Optional[str] = None,
) -> ReleaseInfo:
    """Consulta a release mais recente e devolve um :class:`ReleaseInfo`.

    Levanta :class:`NoReleaseError` (HTTP 404 / draft / prerelease),
    :class:`RateLimitError` (HTTP 403 com remaining=0 ou HTTP 429) ou
    :class:`UpdateError` para os demais erros de rede/formato.

    ``platform_name``/``machine`` são injetáveis para testes. Quando
    ``platform_name`` é ``None`` mantém-se o comportamento histórico (Windows),
    preservando 100% dos fluxos e testes existentes; o runtime passa a
    plataforma real (``sys.platform``). No Linux seleciona
    ``BackSeatAI-Linux-x86_64.tar.gz`` e, se o asset não existir (arquitetura
    não suportada ou release antiga), devolve a versão mais nova com
    ``installer_url`` vazio para a UI oferecer o link da Release.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    try:
        response = requests.get(
            API_LATEST_RELEASE, headers=headers, timeout=timeout, verify=True
        )
    except requests.exceptions.Timeout as exc:
        raise UpdateError("A verificação de atualizações demorou demais.") from exc
    except requests.exceptions.RequestException as exc:
        raise UpdateError("Sem conexão para verificar atualizações.") from exc

    status = response.status_code
    if status == 404:
        raise NoReleaseError("Nenhuma versão publicada ainda.")
    if status in (403, 429):
        remaining = ""
        try:
            remaining = str(response.headers.get("X-RateLimit-Remaining", ""))
        except Exception:  # pragma: no cover - headers sempre presentes
            remaining = ""
        if status == 429 or remaining == "0":
            raise RateLimitError(
                "Limite de verificações do GitHub atingido. Tente novamente mais tarde."
            )
        raise UpdateError(f"Falha ao consultar o GitHub (HTTP {status}).")
    if status != 200:
        raise UpdateError(f"Falha ao consultar o GitHub (HTTP {status}).")

    try:
        payload = response.json()
    except ValueError as exc:
        raise UpdateError("Resposta inválida do GitHub.") from exc
    if not isinstance(payload, dict):
        raise UpdateError("Resposta inválida do GitHub.")

    if payload.get("draft") or payload.get("prerelease"):
        raise NoReleaseError("Nenhuma versão estável publicada ainda.")

    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        raise NoReleaseError("Release sem tag de versão.")
    version = tag.lstrip("vV") or tag

    resolved_platform = (platform_name or "win32").lower()
    is_linux = resolved_platform.startswith("linux")

    installer_asset: Optional[dict] = None
    sums_asset: Optional[dict] = None
    asset_name = ""
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        lowered = name.lower()
        if is_linux:
            if lowered == LINUX_TARBALL_NAME.lower():
                installer_asset = asset
                asset_name = name
            elif lowered == SUMS_NAME.lower():
                sums_asset = asset
        else:
            if lowered == INSTALLER_NAME.lower() or lowered.endswith("-setup.exe"):
                installer_asset = asset
                asset_name = name
            elif lowered == SUMS_NAME.lower():
                sums_asset = asset

    # Windows: comportamento histórico -- exige o instalador. Linux: tolera a
    # ausência do tarball (arquitetura não suportada / release antiga) e a UI
    # oferece o link da Release em vez de tratar como erro.
    if installer_asset is None and not is_linux:
        raise UpdateError(
            "O instalador BackSeatAI-Setup.exe não foi encontrado na release."
        )

    installer_url = ""
    if installer_asset is not None:
        installer_url = str(installer_asset.get("browser_download_url") or "")
        if not is_trusted_github_url(installer_url):
            raise UpdateError("A URL do instalador não é confiável.")

    sha256_url = ""
    if sums_asset is not None:
        sha256_url = str(sums_asset.get("browser_download_url") or "")
        if sha256_url and not is_trusted_github_url(sha256_url):
            raise UpdateError("A URL do SHA256SUMS.txt não é confiável.")

    installer_size = 0
    if installer_asset is not None:
        try:
            installer_size = int(installer_asset.get("size") or 0)
        except (TypeError, ValueError):
            installer_size = 0

    return ReleaseInfo(
        version=version,
        tag_name=tag,
        notes=str(payload.get("body") or ""),
        html_url=str(payload.get("html_url") or RELEASES_URL),
        installer_name=str(
            (installer_asset or {}).get("name") or asset_name or INSTALLER_NAME
        ),
        installer_url=installer_url,
        installer_size=installer_size,
        sha256_url=sha256_url,
        asset_name=asset_name,
    )


# --------------------------------------------------------------------------- #
# Rede — Fase 2: download + validação (somente após clique do usuário)
# --------------------------------------------------------------------------- #
def update_dir() -> Path:
    """Diretório dedicado de downloads temporários do updater."""
    directory = Path(tempfile.gettempdir()) / UPDATE_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _safe_unlink(path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def cleanup_old_installers() -> None:
    """Remove instaladores/pacotes antigos (``.exe``/``.tar.gz``/``.part``).

    Ignora silenciosamente erros de permissão/arquivo em uso.
    """
    try:
        directory = Path(tempfile.gettempdir()) / UPDATE_DIR_NAME
    except Exception:  # pragma: no cover - gettempdir sempre disponível
        return
    if not directory.is_dir():
        return
    for pattern in ("*.exe", "*.tar.gz", "*.part"):
        for path in directory.glob(pattern):
            try:
                path.unlink()
            except OSError:
                continue


def _fetch_expected_hash(url: str, headers: dict, filename: str = INSTALLER_NAME) -> str:
    if not is_trusted_github_url(url):
        raise UpdateError("A URL do SHA256SUMS.txt não é confiável.")
    try:
        response = requests.get(url, headers=headers, timeout=_REQUEST_TIMEOUT, verify=True)
    except requests.exceptions.RequestException as exc:
        raise UpdateError("Falha ao baixar o SHA256SUMS.txt.") from exc
    if response.status_code != 200:
        raise UpdateError(
            f"Falha ao baixar o SHA256SUMS.txt (HTTP {response.status_code})."
        )
    final_url = str(getattr(response, "url", url) or url)
    if not is_trusted_github_url(final_url):
        raise UpdateError("Download do SHA256SUMS.txt redirecionado a domínio não confiável.")
    try:
        return parse_sha256_sums(response.text, filename)
    except ValueError as exc:
        raise UpdateError(str(exc)) from exc


def download_and_verify_installer(
    release: ReleaseInfo,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """Baixa o instalador em streaming, valida o SHA-256 e devolve o caminho.

    - Baixa ``SHA256SUMS.txt`` primeiro; sem hash válido, recusa a atualização.
    - Grava em ``<nome>.part`` atualizando ``hashlib.sha256`` a cada chunk.
    - Suporta cancelamento via ``threading.Event`` (apaga o ``.part``).
    - Em divergência de hash, apaga o ``.part`` e levanta ``ValueError``.
    """
    headers = {"User-Agent": USER_AGENT}
    directory = update_dir()
    asset_name = release.asset_name or release.installer_name or INSTALLER_NAME
    expected = _fetch_expected_hash(release.sha256_url, headers, asset_name)

    # Nome local do arquivo: mantém o padrão histórico no Windows e usa um nome
    # claro para o .tar.gz Linux. O sufixo correto é sempre derivado do asset.
    if asset_name.lower().endswith(".tar.gz"):
        target = directory / f"BackSeatAI-Linux-{release.version}.tar.gz"
    else:
        target = directory / f"BackSeatAI-Setup-{release.version}.exe"
    part = target.parent / f"{target.name}.part"
    _safe_unlink(part)

    digest = hashlib.sha256()
    downloaded = 0
    total = int(release.installer_size or 0)

    try:
        with requests.get(
            release.installer_url,
            headers=headers,
            stream=True,
            timeout=_DOWNLOAD_TIMEOUT,
            verify=True,
        ) as response:
            if response.status_code != 200:
                raise UpdateError(
                    f"Falha no download do instalador (HTTP {response.status_code})."
                )
            final_url = str(
                getattr(response, "url", release.installer_url) or release.installer_url
            )
            if not is_trusted_github_url(final_url):
                raise UpdateError("Download redirecionado a um domínio não confiável.")
            with open(part, "wb") as handle:
                for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                    if cancel_event is not None and cancel_event.is_set():
                        raise _DownloadCancelled()
                    if not chunk:
                        continue
                    handle.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    if progress_callback is not None:
                        progress_callback(downloaded, total)
    except _DownloadCancelled:
        _safe_unlink(part)
        raise
    except requests.exceptions.Timeout as exc:
        _safe_unlink(part)
        raise UpdateError("Tempo esgotado durante o download do instalador.") from exc
    except requests.exceptions.RequestException as exc:
        _safe_unlink(part)
        raise UpdateError("Falha de rede durante o download do instalador.") from exc
    except Exception:
        _safe_unlink(part)
        raise

    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, expected):
        _safe_unlink(part)
        raise ValueError(
            f"Verificacao SHA-256 falhou (esperado {expected}, obtido {actual})."
        )

    _safe_unlink(target)
    os.replace(part, target)
    return target


# --------------------------------------------------------------------------- #
# Execução do instalador (Windows)
# --------------------------------------------------------------------------- #
def installer_log_path() -> Optional[Path]:
    """Caminho do log do Inno Setup para diagnóstico (best-effort).

    Aponta para ``<config_dir>/logs/installer-update.log`` (no Windows
    congelado: ``%APPDATA%\\BackseatAI\\logs\\installer-update.log``). Devolve
    ``None`` quando o diretório não pode ser criado — nesse caso o ``/LOG=`` é
    omitido para nunca impedir a atualização.
    """
    try:
        from core.config_manager import get_config_dir  # noqa: PLC0415

        directory = Path(get_config_dir()) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "installer-update.log"
    except Exception:  # noqa: BLE001 - o log é opcional, nunca bloqueia o update
        return None


def launch_silent_installer(installer_path, log_path=None) -> bool:
    """Executa o instalador Inno Setup em modo silencioso (somente Windows).

    Nunca copia o instalador para ``{appdir}`` nem passa ``/DMyAppVersion`` em
    runtime: o processo é desacoplado para o app encerrar limpo enquanto o
    instalador inicia. Quando um caminho de log está disponível (por padrão
    :func:`installer_log_path`), passa ``/LOG=<caminho>`` para diagnóstico real
    de qualquer falha do Inno Setup.
    """
    if sys.platform != "win32":
        raise RuntimeError(
            "A atualização automática do instalador só é suportada no Windows."
        )
    path = Path(installer_path)
    if not path.is_file():
        raise FileNotFoundError(f"Instalador não encontrado: {path}")
    creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    args = [
        str(path),
        "/SILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
    ]
    if log_path is None:
        log_path = installer_log_path()
    if log_path:
        args.append(f"/LOG={log_path}")
    subprocess.Popen(args, creationflags=creationflags, close_fds=True)
    return True


# --------------------------------------------------------------------------- #
# Capacidade de aplicar atualização in-place (multi-OS)
# --------------------------------------------------------------------------- #
def can_apply_in_place_update(
    platform_name: Optional[str] = None,
    frozen: Optional[bool] = None,
    machine: Optional[str] = None,
    install_dir: Optional[Path] = None,
) -> tuple[bool, Optional[str]]:
    """Indica se a atualização de 1 clique in-place é possível NESTE ambiente.

    Retorna ``(True, None)`` quando sim, ou ``(False, reason)`` com código
    estável para a UI:

    - ``"dev_mode"``: rodando do código-fonte (``not sys.frozen``).
    - ``"unsupported_arch"``: Linux em arquitetura sem asset publicado.
    - ``"invalid_install_dir"`` / ``"no_write_permission"``: bundle inválido ou
      pasta sem permissão real de escrita.
    - ``"unsupported_os"``: SO sem fluxo de aplicação definido.

    Windows congela o comportamento histórico (``(True, None)`` quando frozen).
    """
    resolved_platform = (platform_name or sys.platform).lower()
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if not is_frozen:
        return (False, "dev_mode")
    if resolved_platform == "win32":
        return (True, None)
    if resolved_platform.startswith("linux"):
        from core import updater_linux  # noqa: PLC0415 - import preguiçoso

        if not updater_linux.is_supported_linux_arch(machine):
            return (False, "unsupported_arch")
        target = (
            Path(install_dir)
            if install_dir is not None
            else updater_linux.detect_linux_install_dir()
        )
        return updater_linux.validate_linux_install_dir(target)
    return (False, "unsupported_os")


def apply_downloaded_update_asset(asset_path, log_path=None):
    """Aplica um asset já baixado e verificado, despachando por plataforma.

    - Windows: dispara o Inno Setup silencioso (:func:`launch_silent_installer`).
    - Linux: extrai e dispara o helper POSIX desacoplado que espera o PID atual
      encerrar e faz a troca atômica do bundle.
    - Outros SOs: ``RuntimeError``.
    """
    path = Path(asset_path)
    if sys.platform == "win32":
        return launch_silent_installer(path, log_path=log_path)
    if sys.platform.startswith("linux"):
        from core import updater_linux  # noqa: PLC0415 - import preguiçoso

        return updater_linux.launch_linux_updater_helper(path, log_file=log_path)
    raise RuntimeError(
        "A atualização automática de 1 clique não é suportada neste sistema."
    )


# --------------------------------------------------------------------------- #
# Ponte Qt thread-safe
# --------------------------------------------------------------------------- #
class UpdateManager(QObject):
    """Coordena checagem e download em threads, sinalizando na thread do Qt."""

    update_available = Signal(object, bool)  # (ReleaseInfo, manual)
    up_to_date = Signal(str, bool)           # (current_version, manual)
    check_failed = Signal(str, bool)         # (message, manual)
    download_progress = Signal(int, int)     # (downloaded_bytes, total_bytes)
    download_finished = Signal(str)          # (installer_path)
    download_failed = Signal(str)            # (message)

    def __init__(self, config, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.config = config
        self._checking = False
        self._downloading = False
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()

    @property
    def current_version(self) -> str:
        return CURRENT_VERSION

    # ------------------------------------------------------------------ #
    # Checagem
    # ------------------------------------------------------------------ #
    def check_for_updates(self, manual: bool = False) -> None:
        """Dispara a checagem em thread separada (no-op se já em execução)."""
        with self._lock:
            if self._checking:
                return
            self._checking = True
        threading.Thread(
            target=self._check_worker,
            args=(bool(manual),),
            daemon=True,
            name="BackseatUpdateCheck",
        ).start()

    def _check_worker(self, manual: bool) -> None:
        try:
            if not manual and not bool(self.config.get("auto_check_updates", True)):
                return
            try:
                release = fetch_latest_release(platform_name=sys.platform)
            except (NoReleaseError, RateLimitError, UpdateError) as exc:
                self.check_failed.emit(str(exc), manual)
                return

            if not is_newer_version(release.version, CURRENT_VERSION):
                self.up_to_date.emit(CURRENT_VERSION, manual)
                return

            if not manual:
                skipped = self.config.get("skipped_update_version")
                if skipped and str(skipped).lstrip("vV") == release.version:
                    # Versão pulada pelo usuário: silencia no check automático.
                    return

            self.update_available.emit(release, manual)
        except Exception as exc:  # noqa: BLE001 - nunca derrubar a thread de boot
            self.check_failed.emit(f"Falha inesperada na verificação: {exc}", manual)
        finally:
            with self._lock:
                self._checking = False

    # ------------------------------------------------------------------ #
    # Download
    # ------------------------------------------------------------------ #
    def download(self, release: ReleaseInfo) -> None:
        """Inicia o download em thread separada (no-op se já em execução)."""
        with self._lock:
            if self._downloading:
                return
            self._downloading = True
        self._cancel_event = threading.Event()
        threading.Thread(
            target=self._download_worker,
            args=(release,),
            daemon=True,
            name="BackseatUpdateDownload",
        ).start()

    def _download_worker(self, release: ReleaseInfo) -> None:
        try:
            path = download_and_verify_installer(
                release,
                progress_callback=lambda done, total: self.download_progress.emit(
                    int(done), int(total)
                ),
                cancel_event=self._cancel_event,
            )
            self.download_finished.emit(str(path))
        except _DownloadCancelled:
            self.download_failed.emit("Download cancelado.")
        except Exception as exc:  # noqa: BLE001
            self.download_failed.emit(str(exc))
        finally:
            with self._lock:
                self._downloading = False

    def cancel_download(self) -> None:
        """Solicita o cancelamento cooperativo do download em andamento."""
        self._cancel_event.set()

    @property
    def is_downloading(self) -> bool:
        return self._downloading







