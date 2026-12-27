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
import time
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
#: Nome do executável do bundle PyInstaller ``--onedir`` (Windows).
WINDOWS_EXE_NAME = "BackseatAI.exe"
#: Subdiretório do bundle ``--onedir`` que precisa existir na pasta validada.
WINDOWS_INTERNAL_DIRNAME = "_internal"
#: Log estruturado do auto-updater (``%APPDATA%\\BackseatAI\\logs\\update.log``).
UPDATE_LOG_NAME = "update.log"
#: Tentativas automáticas toleradas para a MESMA versão-alvo antes de o popup
#: automático ser suspenso e a UI oferecer apenas a página da Release.
MAX_UPDATE_ATTEMPTS = 2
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
def windows_install_dir(executable: str | Path | None = None) -> Path:
    """Diretório do bundle congelado no Windows: pasta do executável atual.

    Espelha :func:`core.updater_linux.detect_linux_install_dir` — o alvo do
    instalador passa a ser, por construção, a pasta do binário que está rodando
    (via ``/DIR=``) e não ``DefaultDirName``/``UsePreviousAppDir``, impedindo
    que o update seja aplicado em uma cópia paralela e o app reabra na versão
    antiga (loop de atualização).
    """
    target = executable if executable is not None else sys.executable
    return Path(target).resolve().parent


def validate_windows_install_dir(install_dir: Path) -> tuple[bool, Optional[str]]:
    """Valida que ``install_dir`` é um bundle BackSeatAI gravável (Windows).

    Devolve ``(True, None)`` ou ``(False, reason)`` com os mesmos códigos
    estáveis consumidos pela UI no fluxo Linux (``ui/update_dialog.py``):

    - ``"invalid_install_dir"``: não é diretório, não contém o executável
      ``BackseatAI.exe`` (comparação case-insensitive) ou não tem a pasta
      ``_internal``.
    - ``"no_write_permission"``: sem permissão real de escrita (probe real de
      criação/remoção de arquivo, nunca ``os.access``).
    """
    directory = Path(install_dir)
    if not directory.is_dir():
        return (False, "invalid_install_dir")
    expected_exe = WINDOWS_EXE_NAME.lower()
    try:
        entries = list(directory.iterdir())
    except OSError:
        return (False, "invalid_install_dir")
    has_exe = any(
        entry.is_file() and entry.name.lower() == expected_exe for entry in entries
    )
    if not has_exe:
        return (False, "invalid_install_dir")
    if not (directory / WINDOWS_INTERNAL_DIRNAME).is_dir():
        return (False, "invalid_install_dir")
    from core import updater_linux  # noqa: PLC0415 - reutiliza o probe de escrita real

    if not updater_linux._probe_write(directory):  # noqa: SLF001 - helper compartilhado
        return (False, "no_write_permission")
    return (True, None)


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


def update_log_path() -> Optional[Path]:
    """Caminho do log estruturado do auto-updater (best-effort).

    ``<config_dir>/logs/update.log`` (no Windows congelado:
    ``%APPDATA%\\BackseatAI\\logs\\update.log``). Devolve ``None`` fora do
    pacote congelado (dev/testes — mantém a suíte hermética) ou quando o
    diretório não pode ser criado. Nunca bloqueia o update.
    """
    if not getattr(sys, "frozen", False):
        return None
    try:
        from core.config_manager import get_config_dir  # noqa: PLC0415

        directory = Path(get_config_dir()) / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / UPDATE_LOG_NAME
    except Exception:  # noqa: BLE001 - log opcional
        return None


def log_update_event(message: str, *, path: Optional[Path] = None) -> None:
    """Anexa uma linha timestampada ao ``update.log`` (best-effort, nunca levanta)."""
    target = Path(path) if path is not None else update_log_path()
    if target is None:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8", errors="replace") as handle:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            handle.write(f"[{stamp}] {message}\n")
    except (OSError, ValueError):
        pass


def update_logs_dir(
    platform_name: Optional[str] = None, log_path=None
) -> Optional[Path]:
    """Pasta de logs do auto-update (alvo do botão "Abrir pasta de logs").

    - Windows: pasta de :func:`installer_log_path`
      (``%APPDATA%\\BackseatAI\\logs``).
    - Linux/outros: pasta do ``log_path`` informado; na falta dele, o
      :func:`update_dir` (``%TEMP%/BackSeatAI-Updater``), onde o helper grava
      ``linux-updater.log``.

    Garante a criação do diretório em best-effort e devolve ``None`` quando não
    é possível resolver/criar a pasta (nunca levanta).
    """
    resolved = (platform_name or sys.platform).lower()
    candidate: Optional[Path] = None
    if resolved == "win32":
        installer_log = installer_log_path()
        if installer_log is not None:
            candidate = Path(installer_log).parent
    elif log_path:
        raw = Path(log_path)
        try:
            candidate = raw if raw.is_dir() else raw.parent
        except OSError:
            candidate = raw.parent
    else:
        try:
            candidate = update_dir()
        except (OSError, ValueError):
            candidate = None
    if candidate is None:
        return None
    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return candidate


def _install_dir_argument(install_dir) -> str:
    """Normaliza a pasta para ``/DIR=`` (sem aspas literais embutidas).

    Remove barras finais (``C:\\App\\`` -> ``C:\\App``) preservando a raiz de
    drive (``C:`` -> ``C:\\``). O quoting padrão do ``subprocess.Popen`` no
    Windows cuida de espaços e caracteres especiais.
    """
    text = str(install_dir).strip()
    cleaned = text.rstrip("\\/")
    if len(cleaned) == 2 and cleaned[1] == ":":
        return cleaned + "\\"
    if not cleaned:
        return text
    return cleaned


def build_installer_args(
    installer_path,
    *,
    install_dir: Optional[Path] = None,
    log_path: Optional[Path] = None,
) -> list[str]:
    """Monta a linha de comando do Inno Setup silencioso (função pura).

    Flags fixas: ``/SILENT``, ``/SUPPRESSMSGBOXES``, ``/NORESTART``,
    ``/CLOSEAPPLICATIONS``, ``/FORCECLOSEAPPLICATIONS``, ``/SP-``.
    ``/DIR=`` fixa o alvo na pasta do executável em execução (nunca em uma
    cópia paralela) e ``/LOG=`` aponta o log do Inno para diagnóstico. Os
    valores vão SEM aspas literais: o ``subprocess`` faz o quoting do Windows.
    """
    args = [
        str(installer_path),
        "/SILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        "/SP-",
    ]
    if install_dir is not None:
        args.append(f"/DIR={_install_dir_argument(install_dir)}")
    if log_path:
        args.append(f"/LOG={log_path}")
    return args


def _sanitized_installer_env(env: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``env`` limpo para o Setup: remove ``_MEIPASS*``/``PYTHON*`` herdados.

    Reutiliza :func:`core.updater_linux.build_clean_restart_env` (mesmo
    sanitizador do helper Linux) para que o Setup e o ``[Run]`` do Inno não
    herdem variáveis do bootloader PyInstaller antigo. Em falha do import,
    devolve o ambiente original.
    """
    source = dict(os.environ if env is None else env)
    try:
        from core.updater_linux import build_clean_restart_env  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - nunca impede o update
        return source
    return build_clean_restart_env(source)


_INSTALLER_FAILURE_KEYWORDS = (
    "error",
    "failed",
    "failure",
    "abort",
    "cancel",
    "unable",
    "cannot",
    "could not",
)


def _read_text_tolerant(path: Path) -> str:
    """Lê texto tolerando ``utf-8`` e ``cp1252`` (log do Inno no Windows)."""
    data = path.read_bytes()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def summarize_installer_log(log_path) -> tuple[str, str]:
    """Resume o log do Inno Setup em ``("succeeded"|"failed"|"missing", detalhe)``.

    - ``("missing", "")``: caminho ausente, vazio ou ilegível.
    - ``("succeeded", "")``: o log contém ``Installation process succeeded.``.
    - ``("failed", resumo)``: última linha com indício de erro/abort (ou a
      última linha não-vazia, quando o Setup morreu antes de concluir).
    """
    if not log_path:
        return ("missing", "")
    path = Path(log_path)
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return ("missing", "")
        text = _read_text_tolerant(path)
    except OSError:
        return ("missing", "")
    if not text.strip():
        return ("missing", "")
    if "Installation process succeeded." in text:
        return ("succeeded", "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    summary = ""
    for line in lines:
        lowered = line.lower()
        if any(keyword in lowered for keyword in _INSTALLER_FAILURE_KEYWORDS):
            summary = line
    if not summary:
        summary = lines[-1] if lines else ""
    return ("failed", summary[:300])


def launch_silent_installer(
    installer_path, log_path=None, install_dir: Optional[Path] = None
) -> bool:
    """Executa o instalador Inno Setup em modo silencioso (somente Windows).

    Nunca copia o instalador para ``{appdir}`` nem passa ``/DMyAppVersion`` em
    runtime: o processo é desacoplado para o app encerrar limpo enquanto o
    instalador inicia. ``install_dir`` vira ``/DIR=<pasta>`` (alvo = pasta do
    executável em execução) e ``log_path`` (por padrão
    :func:`installer_log_path`) vira ``/LOG=<caminho>``. O ambiente é sanitizado
    antes do ``Popen`` e cada lançamento é registrado no ``update.log``.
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
    if log_path is None:
        log_path = installer_log_path()
    args = build_installer_args(path, install_dir=install_dir, log_path=log_path)
    env = _sanitized_installer_env()
    meipass_stripped = "_MEIPASS" not in env
    target_dir = (
        _install_dir_argument(install_dir) if install_dir is not None else "default"
    )
    log_update_event(
        f"launch installer: {' '.join(args)} | install_dir={target_dir}"
        f" | _MEIPASS_stripped={meipass_stripped}"
    )
    subprocess.Popen(args, creationflags=creationflags, close_fds=True, env=env)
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

    No Windows valida o bundle da pasta do executável atual (paridade com o
    Linux): sem ``BackseatAI.exe``/``_internal`` graváveis o update de 1 clique
    é recusado em favor do link da Release, em vez de instalar em outra pasta e
    deixar o app preso na versão antiga.
    """
    resolved_platform = (platform_name or sys.platform).lower()
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if not is_frozen:
        return (False, "dev_mode")
    if resolved_platform == "win32":
        target = (
            Path(install_dir)
            if install_dir is not None
            else windows_install_dir()
        )
        return validate_windows_install_dir(target)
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


def apply_downloaded_update_asset(asset_path, log_path=None, install_dir=None):
    """Aplica um asset já baixado e verificado, despachando por plataforma.

    - Windows: dispara o Inno Setup silencioso (:func:`launch_silent_installer`)
      com ``/DIR=`` apontando para ``install_dir`` (pasta do executável em
      execução) — paridade com o alvo do helper Linux.
    - Linux: extrai e dispara o helper POSIX desacoplado que espera o PID atual
      encerrar e faz a troca atômica do bundle (o alvo é sempre detectado do
      próprio executável, ``core.updater_linux.detect_linux_install_dir``).
    - Outros SOs: ``RuntimeError``.
    """
    path = Path(asset_path)
    if sys.platform == "win32":
        return launch_silent_installer(
            path, log_path=log_path, install_dir=install_dir
        )
    if sys.platform.startswith("linux"):
        from core import updater_linux  # noqa: PLC0415 - import preguiçoso

        return updater_linux.launch_linux_updater_helper(path, log_file=log_path)
    raise RuntimeError(
        "A atualização automática de 1 clique não é suportada neste sistema."
    )


# --------------------------------------------------------------------------- #
# Anti-loop / diagnóstico das tentativas (puro, testável offline)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class UpdateBlock:
    """Diagnóstico da última tentativa de atualização (trava anti-loop)."""

    blocked: bool = False
    message: str = ""
    should_notify: bool = False


def _strip_version(value: str) -> str:
    """Normaliza texto de versão: sem espaços e sem prefixo ``v``/``V``."""
    return str(value or "").strip().lstrip("vV")


def version_reached(current: str, target: str) -> bool:
    """True quando ``current`` já é >= ``target`` (comparação numérica)."""
    try:
        return parse_semver(current) >= parse_semver(target)
    except (TypeError, ValueError):
        return False


def pending_attempts(config) -> int:
    """Número de tentativas consecutivas registradas (nunca negativo)."""
    try:
        return max(0, int(config.get("update_attempts", 0) or 0))
    except (TypeError, ValueError):
        return 0


def next_update_attempts(config, target: str) -> int:
    """Nº de tentativas para ``target``: 1 ao trocar de versão-alvo.

    O contador só cresce quando a MESMA versão-alvo falha de novo; ao oferecer
    uma versão-alvo diferente (ex.: ``1.3.2`` depois de falhar na ``1.3.1``) o
    contador reinicia em 1 — falhas antigas nunca penalizam a versão nova.
    """
    pending = config.get("pending_update")
    previous_target = ""
    if isinstance(pending, dict):
        previous_target = _strip_version(pending.get("target") or "")
    normalized = _strip_version(target)
    if normalized and normalized == previous_target:
        return pending_attempts(config) + 1
    return 1


def pending_update_block(
    config, release_version: str, current_version: str
) -> UpdateBlock:
    """Detecta tentativa de update que NÃO mudou a versão (trava anti-loop).

    Existe ``pending_update`` gravado antes de encerrar para o Setup (ver
    ``main.py::_apply_downloaded_update``). Se o app reabriu na MESMA versão de
    origem ainda havendo uma versão-alvo igual à ofertada, o update falhou
    silenciosamente: o popup automático não pode reabrir (loop infinito).
    Nesse caso devolve ``UpdateBlock(blocked=True, message=..., should_notify=)``
    com resumo do log do Inno; caso contrário ``UpdateBlock()``.
    """
    pending = config.get("pending_update")
    if not isinstance(pending, dict):
        return UpdateBlock()
    target = _strip_version(pending.get("target"))
    expected = _strip_version(release_version)
    if not target or not expected or target != expected:
        return UpdateBlock()
    if version_reached(current_version, target):
        return UpdateBlock()
    attempts = pending_attempts(config)
    status, detail = summarize_installer_log(pending.get("log_path") or None)
    parts = [
        "A atualização para v" + target + " não foi concluída: o BackSeatAI "
        "continua na v" + _strip_version(current_version) + ".",
        f"Tentativas automáticas: {attempts}/{MAX_UPDATE_ATTEMPTS}.",
    ]
    if status == "succeeded":
        parts.append(
            "O instalador informou sucesso, mas a versão em execução não mudou — "
            "provavelmente o atalho aponta para outra cópia do BackSeatAI."
        )
    elif status == "failed":
        parts.append(f"Log do instalador: {detail or 'falha sem detalhe registrado.'}")
    else:
        parts.append("O instalador não registrou log (installer-update.log ausente).")
    if attempts >= MAX_UPDATE_ATTEMPTS:
        parts.append(
            "Limite de tentativas automáticas atingido: baixe a versão nova "
            "manualmente pela página da Release."
        )
    parts.append(
        "Logs em %APPDATA%\\BackseatAI\\logs\\ "
        "(installer-update.log e update.log)."
    )
    return UpdateBlock(
        blocked=True,
        message=" ".join(parts),
        should_notify=not bool(pending.get("notified")),
    )


# --------------------------------------------------------------------------- #
# Ponte Qt thread-safe
# --------------------------------------------------------------------------- #
class UpdateManager(QObject):
    """Coordena checagem e download em threads, sinalizando na thread do Qt."""

    update_available = Signal(object, bool)  # (ReleaseInfo, manual)
    up_to_date = Signal(str, bool)           # (current_version, manual)
    check_failed = Signal(str, bool)         # (message, manual)
    # (ReleaseInfo, message, manual): tentativa anterior não mudou a versão
    # (trava anti-loop) — a UI mostra erro acionável em vez de reabrir o popup.
    update_blocked = Signal(object, str, bool)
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
            self._reconcile_pending_update()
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

            # Trava anti-loop: já houve tentativa para ESTA versão-alvo que não
            # mudou a versão em execução? Então nunca reabre o popup automático;
            # emite um diagnóstico acionável (uma única notificação por tentativa).
            block = pending_update_block(self.config, release.version, CURRENT_VERSION)
            if block.blocked:
                if block.should_notify:
                    self._mark_update_notified()
                if manual or block.should_notify:
                    log_update_event(f"update blocked: {block.message}")
                    self.update_blocked.emit(release, block.message, manual)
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
    # Estado anti-loop persistido no config
    # ------------------------------------------------------------------ #
    def _reconcile_pending_update(self) -> None:
        """Limpa o estado anti-loop quando a versão em execução alcançou o alvo."""
        pending = self.config.get("pending_update")
        if not isinstance(pending, dict):
            return
        target = _strip_version(pending.get("target") or "")
        if target and not version_reached(CURRENT_VERSION, target):
            return
        self.config.set("pending_update", None)
        self.config.set("update_attempts", 0)
        log_update_event("pending_update reconciled: versão atual já alcançou o alvo.")
        try:
            self.config.save()
        except Exception:  # noqa: BLE001 - best effort, nunca derruba a checagem
            pass

    def _mark_update_notified(self) -> None:
        """Marca ``notified`` no ``pending_update`` (notifica só uma vez)."""
        pending = self.config.get("pending_update")
        if not isinstance(pending, dict):
            return
        updated = dict(pending)
        updated["notified"] = True
        self.config.set("pending_update", updated)
        try:
            self.config.save()
        except Exception:  # noqa: BLE001 - best effort
            pass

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







