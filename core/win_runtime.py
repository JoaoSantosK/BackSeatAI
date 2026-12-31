"""Blindagem de runtime específica do Windows para builds PyInstaller ``--windowed``.

Módulo **stdlib-only** e seguro de importar no Linux: toda chamada nativa do
Windows fica sob ``sys.platform == "win32"`` e dentro de ``try/except`` para
nunca derrubar o boot. Cobre três frentes:

1. ``AppUserModelID`` (identidade do app no Menu Iniciar / barra de tarefas).
2. Redirecionamento de ``stdout``/``stderr`` ausentes (modo ``--windowed``).
3. ``sys.excepthook`` que loga o traceback e avisa o usuário no Windows.
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path
from typing import IO, Optional

APP_USER_MODEL_ID = "BackSeatAI.Desktop.App"
_LOG_MAX_BYTES = 2 * 1024 * 1024  # ~2 MB


def is_frozen() -> bool:
    """True quando executando a partir de um binário PyInstaller."""
    return bool(getattr(sys, "frozen", False))


def set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Define o ``AppUserModelID`` do processo (só no Windows). Nunca levanta."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes  # noqa: PLC0415

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
        return True
    except Exception as exc:  # noqa: BLE001 - best effort
        print(f"[win_runtime] Não foi possível definir AppUserModelID: {exc}", flush=True)
        return False


def log_path() -> Path:
    """Caminho do log persistente (``get_config_dir()/logs/backseatai.log``)."""
    from core.config_manager import get_config_dir  # noqa: PLC0415

    return Path(get_config_dir()) / "logs" / "backseatai.log"


def _open_log_stream(path: Path) -> Optional[IO[str]]:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
            path.write_text("", encoding="utf-8")  # trunca para não crescer sem limite
        return open(path, "a", encoding="utf-8", errors="replace")
    except OSError:
        return None


def append_log_line(message: str) -> None:
    """Anexa uma linha ao ``logs/backseatai.log`` (best-effort, nunca levanta).

    Usado pelas linhas de telemetria ``[FastPath]``/``[OS]``/``[Routine]`` para
    que a execução real fique registrada mesmo em build ``--windowed`` (sem
    console). Nunca deve receber segredos/chaves — apenas eventos operacionais.
    """
    try:
        text = str(message or "").rstrip("\n")
        if not text:
            return
        # Suíte de testes não deve poluir o log real do usuário (o stdout já é
        # capturado pelo unittest); o app congelado sempre grava.
        if "unittest" in sys.modules and not is_frozen():
            return
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
            path.write_text("", encoding="utf-8")
        with open(path, "a", encoding="utf-8", errors="replace") as handle:
            handle.write(text + "\n")
    except Exception:  # noqa: BLE001 - log nunca pode derrubar o app
        return


def redirect_standard_streams() -> Optional[IO[str]]:
    """Redireciona ``stdout``/``stderr`` ausentes em binário ``--windowed``.

    Só age quando o processo está congelado e algum stream é ``None``. Devolve o
    stream de log aberto (ou ``None`` quando nada foi redirecionado).
    """
    if not is_frozen():
        return None
    if sys.stdout is not None and sys.stderr is not None:
        return None

    stream: Optional[IO[str]] = None
    try:
        stream = _open_log_stream(log_path())
    except Exception:  # noqa: BLE001 - fallback para devnull
        stream = None
    if stream is None:
        stream = open(os.devnull, "w", encoding="utf-8", errors="replace")

    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    return stream


def install_excepthook(log_stream: Optional[IO[str]] = None, *, force: bool = False) -> None:
    """Instala um ``sys.excepthook`` que loga e, no Windows, mostra um dialog.

    O parâmetro ``force`` (opcional, default ``False``) permite instalar o hook
    mesmo fora de build congelado — usado pela blindagem de desenvolvimento em
    ``main.py``. Com o default o comportamento é idêntico ao histórico (no-op
    quando ``not is_frozen()``), preservando 100% dos contratos existentes.
    """
    if not is_frozen() and not force:
        return

    def _hook(exc_type, exc_value, exc_tb) -> None:  # noqa: ANN001
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        target = log_stream
        try:
            if target is None:
                target = _open_log_stream(log_path())
        except Exception:  # noqa: BLE001
            target = None
        try:
            hint = str(log_path())
        except Exception:  # noqa: BLE001
            hint = "(caminho indisponível)"
        if target is not None:
            try:
                target.write(text + "\n")
                target.flush()
            except Exception:  # noqa: BLE001
                pass
        if sys.platform == "win32":
            try:
                import ctypes  # noqa: PLC0415

                message = (
                    f"BackSeatAI encontrou um erro inesperado:\n\n{exc_value}\n\n"
                    f"Log: {hint}"
                )
                ctypes.windll.user32.MessageBoxW(0, message, "BackSeatAI - Erro", 0x10)
            except Exception:  # noqa: BLE001
                pass
        else:
            sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook
