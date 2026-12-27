"""Mecânica pura do auto-updater Linux do BackSeatAI (sem privilégios elevados).

Este módulo isola TODA a lógica específica do Linux para que seja 100% testável
offline (sem internet, sem PyInstaller real, sem Qt). Ele:

1. Detecta e valida o ``install_dir`` real do bundle congelado.
2. Baixa/inspeciona o ``.tar.gz`` com validação anti-"Tar Slip" rigorosa.
3. Sanitiza o ambiente herdado do bootloader PyInstaller antes de relançar o app.
4. Aplica a troca atômica do bundle via um *helper* POSIX desacoplado
   (Abordagem B): o helper espera o PID antigo morrer, faz
   ``install_dir -> backup`` / ``staging -> install_dir`` com rollback e inicia
   o novo binário. Nada aqui eleva privilégios e nenhuma dependência externa
   além da ``stdlib``.

Nenhuma decisão aqui depende de ``requests`` nem de Qt: a rede continua em
``core.updater``.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Optional

# --------------------------------------------------------------------------- #
# Constantes contratuais (NÃO alterar sem alinhar build.py / CI / build.yml)
# --------------------------------------------------------------------------- #
LINUX_TARBALL_NAME = "BackSeatAI-Linux-x86_64.tar.gz"
LINUX_BUNDLE_DIRNAME = "BackseatAI"
LINUX_BINARY_NAME = "BackseatAI"
SUPPORTED_LINUX_ARCHS = frozenset({"x86_64", "amd64"})

# Diretório temporário de downloads do updater (espelha core.updater).
UPDATE_DIR_NAME = "BackSeatAI-Updater"

# Timeout de espera do helper pela morte do processo antigo.
_HELPER_WAIT_ATTEMPTS = 75          # 75 * 0.2s = 15s
_HELPER_WAIT_INTERVAL_SECONDS = 0.2

# Variáveis que o bootloader PyInstaller altera e que DEVEM ser restauradas
# (a partir de ``<VAR>_ORIG``) ou removidas antes de relançar o binário novo.
_RESTART_ENV_VARS = (
    "LD_LIBRARY_PATH",
    "QT_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "QML_IMPORT_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "PYTHONHOME",
    "PYTHONPATH",
)
_MEIPASS_VARS = ("_MEIPASS", "_MEIPASS2")

# Variáveis que só são RESTAURADAS quando existe ``<VAR>_ORIG`` não-vazia (nunca
# removidas quando o par não existe). ``PATH`` entra aqui — e não em
# ``_RESTART_ENV_VARS`` — para preservar 100% o comportamento histórico do Linux
# (onde o bootloader não altera ``PATH``) e ainda permitir que o instalador
# Windows herde o ``PATH`` original quando o bootloader PyInstaller o tiver
# reescrito (``PATH_ORIG``).
_PATH_RESTORE_VARS = ("PATH",)


class LinuxUpdateError(RuntimeError):
    """Erro amigável e específico do fluxo de atualização Linux."""


# --------------------------------------------------------------------------- #
# Detecção e validação do install_dir
# --------------------------------------------------------------------------- #
def is_supported_linux_arch(machine: str | None = None) -> bool:
    """True quando a arquitetura da máquina casa com o asset Linux publicado."""
    value = (machine if machine is not None else platform.machine()) or ""
    return value.strip().lower() in SUPPORTED_LINUX_ARCHS


def detect_linux_install_dir(executable: str | Path | None = None) -> Path:
    """Diretório do bundle congelado: pasta do executável atual, resolvida."""
    target = executable if executable is not None else sys.executable
    return Path(target).resolve().parent


def _probe_write(directory: Path) -> bool:
    """Testa escrita REAL criando/removendo um arquivo temporário (não confia em os.access)."""
    if not directory.is_dir():
        return False
    probe = directory / f".backseatai-write-test-{os.getpid()}"
    try:
        probe.write_text("", encoding="utf-8")
    except OSError:
        return False
    try:
        probe.unlink()
    except OSError:
        pass
    return True


def validate_linux_install_dir(install_dir: Path) -> tuple[bool, Optional[str]]:
    """Valida que ``install_dir`` é um bundle BackSeatAI congelado e gravável.

    Retorna ``(True, None)`` quando tudo confere, ou ``(False, reason)`` onde
    ``reason`` é um código estável consumido pela UI:

    - ``"invalid_install_dir"``: não é um diretório, ou não contém o binário
      ``BackseatAI`` e a pasta ``_internal`` (recusa operar sobre uma pasta que
      não pareça o bundle — proteção contra apagar diretórios arbitrários/repo).
    - ``"no_write_permission"``: sem permissão real de escrita no próprio
      ``install_dir`` OU no seu diretório-pai (necessário para o ``mv`` atômico
      do bundle e do backup serem irmãos no mesmo filesystem).
    """
    directory = Path(install_dir)
    if not directory.is_dir():
        return (False, "invalid_install_dir")
    if not (directory / LINUX_BINARY_NAME).is_file():
        return (False, "invalid_install_dir")
    if not (directory / "_internal").is_dir():
        return (False, "invalid_install_dir")
    if not _probe_write(directory):
        return (False, "no_write_permission")
    parent = directory.parent
    if not _probe_write(parent):
        return (False, "no_write_permission")
    return (True, None)


# --------------------------------------------------------------------------- #
# Extração segura (anti-Tar Slip)
# --------------------------------------------------------------------------- #
def _path_within(base: Path, target: Path) -> bool:
    """True quando ``target`` (resolvido) permanece dentro de ``base`` (resolvida)."""
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except (ValueError, OSError):
        return False


def _reject_unsafe_member(member: tarfile.TarInfo, staging_root: Path) -> None:
    """Levanta ``LinuxUpdateError`` se o membro for inseguro (Tar Slip/special)."""
    name = member.name or ""
    pure = PurePosixPath(name)
    if pure.is_absolute() or name.startswith("/"):
        raise LinuxUpdateError(f"Membro com caminho absoluto rejeitado: {name!r}.")
    if ".." in pure.parts:
        raise LinuxUpdateError(f"Membro com path traversal rejeitado: {name!r}.")
    if member.isdev() or member.isfifo():
        raise LinuxUpdateError(f"Membro especial (device/FIFO) rejeitado: {name!r}.")
    if member.islnk():
        # Hardlink: o alvo é sempre relativo à raiz do tarball.
        link = PurePosixPath(member.linkname or "")
        if link.is_absolute() or ".." in link.parts:
            raise LinuxUpdateError(f"Hardlink inseguro rejeitado: {member.linkname!r}.")
    if member.issym():
        link = member.linkname or ""
        if PurePosixPath(link).is_absolute():
            raise LinuxUpdateError(f"Symlink absoluto rejeitado: {link!r}.")
        resolved = (staging_root / pure.parent / link)
        if not _path_within(staging_root, resolved):
            raise LinuxUpdateError(f"Symlink escapando do destino rejeitado: {link!r}.")
    # O caminho final do próprio membro deve permanecer dentro do staging.
    if not _path_within(staging_root, staging_root / pure):
        raise LinuxUpdateError(f"Membro fora do destino rejeitado: {name!r}.")


def _safe_extractall(tar: tarfile.TarFile, staging_root: Path) -> None:
    """Extrai com o filtro ``data`` quando disponível, com fallback validado."""
    try:
        tar.extractall(path=staging_root, filter="data")
    except TypeError:
        # Python < 3.12 não aceita ``filter=``: a validação explícita acima já
        # rejeitou qualquer membro fora de ``staging_root``.
        tar.extractall(path=staging_root)


def extract_tarball_safe(tarball_path: Path, staging_root: Path) -> Path:
    """Valida todos os membros e extrai o ``.tar.gz`` em ``staging_root``.

    Antes de escrever qualquer byte, inspeciona TODOS os membros e rejeita
    caminhos absolutos, path traversal (``..``), device nodes/FIFOs e
    symlinks/hardlinks que escapem de ``staging_root``. Após a extração, exige o
    layout ``BackseatAI/BackseatAI`` + ``BackseatAI/_internal`` e garante o bit
    executável do binário. Em qualquer falha, limpa ``staging_root`` inteiro.

    Retorna o diretório ``staging_root/BackseatAI`` pronto para virar o novo
    ``install_dir``.
    """
    tarball = Path(tarball_path)
    staging = Path(staging_root)
    if not tarball.is_file():
        raise LinuxUpdateError(f"Tarball não encontrado: {tarball}")
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tarball, "r:gz") as tar:
            for member in tar.getmembers():
                _reject_unsafe_member(member, staging)
            _safe_extractall(tar, staging)

        app_dir = staging / LINUX_BUNDLE_DIRNAME
        binary = app_dir / LINUX_BINARY_NAME
        if not binary.is_file():
            raise LinuxUpdateError(
                f"Estrutura inválida: binário '{LINUX_BINARY_NAME}' ausente no tarball."
            )
        if not (app_dir / "_internal").is_dir():
            raise LinuxUpdateError(
                "Estrutura inválida: pasta '_internal' ausente no tarball."
            )
        os.chmod(binary, binary.stat().st_mode | 0o111)
        return app_dir
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


# --------------------------------------------------------------------------- #
# Sanitização do ambiente PyInstaller antes de relançar
# --------------------------------------------------------------------------- #
def build_clean_restart_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Devolve um ``env`` limpo para lançar o novo binário/helper.

    O bootloader do PyInstaller altera ``LD_LIBRARY_PATH`` e variáveis de Qt
    apontando para o bundle ANTIGO em ``_internal/``. Sem sanitizar, o processo
    novo poderia carregar ``.so`` velhas (ou nem achar o Qt). Regra:

    - ``<VAR>_ORIG`` presente e não-vazia -> restaura ``VAR`` para esse valor.
    - ``<VAR>_ORIG`` ausente/vazia -> remove ``VAR``.
    - Remove ``_MEIPASS``/``_MEIPASS2``.

    Aplicado a ``LD_LIBRARY_PATH``, variáveis de plugins Qt, ``PYTHONHOME`` e
    ``PYTHONPATH``. ``PATH`` só é tocado quando existe ``PATH_ORIG`` não-vazia
    (restauração), para não alterar o comportamento histórico do Linux e ainda
    sanear o ``env`` herdado pelo Setup no Windows.
    """
    clean: dict[str, str] = dict(os.environ if env is None else env)
    for var in _RESTART_ENV_VARS:
        original = clean.pop(f"{var}_ORIG", None)
        if isinstance(original, str) and original:
            clean[var] = original
        else:
            clean.pop(var, None)
    for var in _PATH_RESTORE_VARS:
        original = clean.pop(f"{var}_ORIG", None)
        if isinstance(original, str) and original:
            clean[var] = original
    for var in _MEIPASS_VARS:
        clean.pop(var, None)
    return clean


# --------------------------------------------------------------------------- #
# Staging + helper POSIX desacoplado (Abordagem B)
# --------------------------------------------------------------------------- #
def prepare_linux_staging(
    tarball_path: Path, install_dir: Path, pid: int | None = None
) -> tuple[Path, Path]:
    """Cria um staging IRMÃO de ``install_dir`` e extrai o tarball nele.

    O staging fica no mesmo filesystem (pasta-pai comum) para que o ``mv`` do
    helper seja atômico (sem ``EXDEV``). Retorna ``(staging_root, staged_app_dir)``.
    """
    target = Path(install_dir)
    ok, reason = validate_linux_install_dir(target)
    if not ok:
        raise LinuxUpdateError(f"install_dir inválido ({reason}): {target}")
    owner = int(pid) if pid is not None else os.getpid()
    staging_root = target.parent / f".backseatai-update-staging-{owner}"
    shutil.rmtree(staging_root, ignore_errors=True)
    try:
        staged_app_dir = extract_tarball_safe(tarball_path, staging_root)
    except Exception:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise
    return (staging_root, staged_app_dir)


def render_linux_updater_script() -> str:
    """Devolve o helper POSIX (``/bin/sh``) que aplica a troca atômica.

    O script recebe TUDO por argumentos posicionais (``$1``..``$7``); nenhum
    caminho é interpolado no corpo, então espaços/caracteres especiais são
    seguros. Fluxo: espera o PID antigo morrer (poll 0.2s até 15s) -> troca
    ``install_dir -> backup`` -> ``staging -> install_dir`` com rollback ->
    limpa backup/staging/tarball -> inicia o novo binário desacoplado.
    """
    return r'''#!/bin/sh
# BackSeatAI Linux auto-updater helper (POSIX sh, sem privilegios, desacoplado).
# Todos os caminhos chegam por argumentos posicionais; nada e interpolado no
# corpo do script, entao espacos e caracteres especiais sao seguros.
set -eu

OLD_PID="$1"
INSTALL_DIR="$2"
STAGED_APP_DIR="$3"
STAGING_ROOT="$4"
TARBALL_PATH="$5"
LOG_FILE="$6"
SELF_SCRIPT="$7"

log() {
    if [ -n "$LOG_FILE" ]; then
        printf '[updater] %s\n' "$*" >> "$LOG_FILE" 2>/dev/null || true
    fi
}

cleanup_artifacts() {
    rm -rf "$STAGING_ROOT" 2>/dev/null || true
    if [ -n "$TARBALL_PATH" ]; then
        rm -f "$TARBALL_PATH" 2>/dev/null || true
    fi
}

# 1. Espera o processo antigo encerrar (poll 0.2s, ate 15s) para liberar
#    audio/microfone/Qt/single-instance antes de trocar os arquivos.
waited=0
while [ "$waited" -lt 75 ]; do
    if ! kill -0 "$OLD_PID" 2>/dev/null; then
        break
    fi
    sleep 0.2
    waited=$((waited + 1))
done
if kill -0 "$OLD_PID" 2>/dev/null; then
    log "processo antigo (PID $OLD_PID) ainda ativo apos 15s; abortando sem tocar no bundle."
    cleanup_artifacts
    rm -f "$SELF_SCRIPT" 2>/dev/null || true
    exit 1
fi

BACKUP_DIR="${INSTALL_DIR}.bak-update-${OLD_PID}"
rm -rf "$BACKUP_DIR" 2>/dev/null || true

# 2. Troca atomica com rollback.
if ! mv "$INSTALL_DIR" "$BACKUP_DIR"; then
    log "falha ao mover o bundle atual para o backup; abortando."
    cleanup_artifacts
    rm -f "$SELF_SCRIPT" 2>/dev/null || true
    exit 1
fi
if ! mv "$STAGED_APP_DIR" "$INSTALL_DIR"; then
    log "falha ao aplicar o novo bundle; revertendo a atualizacao."
    if ! mv "$BACKUP_DIR" "$INSTALL_DIR"; then
        log "ERRO CRITICO: rollback falhou; backup preservado em $BACKUP_DIR"
    fi
    cleanup_artifacts
    rm -f "$SELF_SCRIPT" 2>/dev/null || true
    exit 1
fi

chmod +x "$INSTALL_DIR/BackseatAI" 2>/dev/null || true
log "bundle atualizado em $INSTALL_DIR"

# 3. Limpeza dos artefatos temporarios (backup vira lixo apos sucesso).
rm -rf "$BACKUP_DIR" 2>/dev/null || true
cleanup_artifacts

# 4. Inicia o novo binario desacoplado e sai.
"$INSTALL_DIR/BackseatAI" >/dev/null 2>&1 &
log "atualizacao concluida; novo binario iniciado."
rm -f "$SELF_SCRIPT" 2>/dev/null || true
exit 0
'''


def _default_log_path() -> Path:
    """Caminho padrão do log do helper (best-effort, nunca bloqueia o update)."""
    directory = Path(tempfile.gettempdir()) / UPDATE_DIR_NAME
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return directory / "linux-updater.log"


def launch_linux_updater_helper(
    tarball_path: Path,
    install_dir: Path | None = None,
    *,
    pid: int | None = None,
    log_file: Path | None = None,
) -> Path:
    """Extrai o tarball e dispara o helper POSIX desacoplado (Abordagem B).

    O helper é escrito FORA do ``install_dir`` (na pasta-pai) e lançado com
    ``start_new_session=True`` e ambiente sanitizado. Ele aguarda o PID atual
    encerrar antes de trocar o bundle, de modo que áudio/microfone/Qt/lock sejam
    liberados. Retorna o caminho do script helper.
    """
    target = Path(install_dir) if install_dir is not None else detect_linux_install_dir()
    owner = int(pid) if pid is not None else os.getpid()
    staging_root, staged_app_dir = prepare_linux_staging(tarball_path, target, pid=owner)
    log_path = Path(log_file) if log_file is not None else _default_log_path()
    script_path = target.parent / f".backseatai-updater-{owner}.sh"
    script_path.write_text(render_linux_updater_script(), encoding="utf-8")
    os.chmod(script_path, 0o700)
    env = build_clean_restart_env()
    subprocess.Popen(
        [
            "/bin/sh",
            str(script_path),
            str(owner),
            str(target),
            str(staged_app_dir),
            str(staging_root),
            str(Path(tarball_path)),
            str(log_path),
            str(script_path),
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        close_fds=True,
    )
    return script_path


