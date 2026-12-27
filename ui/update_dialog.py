"""Diálogo de atualização do BackSeatAI (estética minimalista alto-contraste)."""
from __future__ import annotations

import sys

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)

from core.updater import ReleaseInfo, can_apply_in_place_update, update_logs_dir

# Mensagens acionáveis exibidas quando a atualização de 1 clique não é possível,
# indexadas pelo código de motivo devolvido por core.updater.can_apply_in_place_update.
_REASON_MESSAGES = {
    "dev_mode": (
        "Você está executando o BackSeatAI a partir do código-fonte. O "
        "auto-update de 1 clique só funciona na versão instalada (pacote). "
        "Baixe a nova versão pela página da Release."
    ),
    "no_write_permission": (
        "A pasta de instalação não tem permissão de escrita. Reinstale o "
        "BackSeatAI em uma pasta do seu usuário ou baixe a nova versão pela "
        "página da Release."
    ),
    "unsupported_arch": (
        "Arquitetura não suportada para atualização automática. Baixe a nova "
        "versão pela página da Release."
    ),
    "unsupported_os": (
        "Sistema não suportado para atualização automática. Baixe a nova "
        "versão pela página da Release."
    ),
    "invalid_install_dir": (
        "A instalação atual não foi reconhecida como um pacote válido do "
        "BackSeatAI. Baixe a nova versão pela página da Release."
    ),
    "asset_unavailable": (
        "Esta release não contém o pacote de atualização para o seu sistema. "
        "Baixe manualmente pela página da Release."
    ),
    # Trava anti-loop: a tentativa anterior não mudou a versão em execução.
    "update_failed": (
        "A última tentativa de atualização não foi concluída. Baixe a nova "
        "versão pela página da Release e instale manualmente."
    ),
}


def _apply_warning_text(platform_name: str) -> str:
    if platform_name == "win32":
        return "O Windows SmartScreen pode pedir uma confirmação na atualização."
    return (
        "A atualização é aplicada sem senha de administrador e o BackseatAI "
        "será reiniciado automaticamente."
    )


_STYLE = (
    "QDialog { background:#09090B; color:#E4E4E7; }"
    "QLabel { color:#E4E4E7; }"
    "QLabel#secondary { color:#A1A1AA; }"
    "QLabel#version { color:#FFFFFF; font-size:15px; font-weight:600; }"
    "QLabel#notes { color:#A1A1AA; }"
    "QLabel#warn { color:#F2C14E; font-size:11px; }"
    "QTextEdit { background:#141418; color:#E4E4E7; border:1px solid #27272A;"
    " border-radius:6px; padding:6px; selection-background-color:#454552; }"
    "QProgressBar { background:#141418; color:#E4E4E7; border:1px solid #27272A;"
    " border-radius:6px; height:18px; text-align:center; }"
    "QProgressBar::chunk { background:#FFFFFF; border-radius:5px; }"
    "QPushButton { background:#24242B; color:#E4E4E7; border:1px solid #27272A;"
    " border-radius:6px; padding:7px 16px; }"
    "QPushButton:hover { background:#32323C; border-color:#454552; }"
    "QPushButton#primary { background:#FFFFFF; color:#09090B; border:1px solid #FFFFFF;"
    " font-weight:600; }"
    "QPushButton#primary:hover { background:#FFFFFF; color:#09090B; border-color:#FFFFFF; }"
    "QPushButton#link { background:transparent; color:#A1A1AA; border:none; padding:2px 4px; }"
    "QPushButton#link:hover { color:#FFFFFF; }"
)


class UpdateDialog(QDialog):
    """Mostra a versão disponível e conduz o fluxo de atualização.

    No Windows empacotado oferece download + aplicação silenciosa; no Linux ou
    em modo desenvolvimento apenas exibe os detalhes e abre a página da release.
    Com ``blocked_message`` (trava anti-loop: a tentativa anterior não mudou a
    versão) nunca oferece o fluxo de 1 clique — só o diagnóstico e o link da
    Release, evitando o ciclo baixar → fechar → reabrir → popup.
    """

    download_requested = Signal()
    cancel_requested = Signal()
    skip_requested = Signal()
    apply_requested = Signal(str)   # caminho do instalador verificado
    reveal_release = Signal(str)    # URL da página da release

    def __init__(
        self,
        release: ReleaseInfo,
        current_version: str,
        parent=None,
        blocked_message: str = "",
    ) -> None:
        super().__init__(parent)
        self.release = release
        self.current_version = current_version
        self._installer_path = ""
        self._blocked_message = str(blocked_message or "")
        can_apply, reason = can_apply_in_place_update()
        has_asset = bool(
            getattr(release, "installer_url", "") and getattr(release, "sha256_url", "")
        )
        if can_apply and not has_asset:
            can_apply, reason = False, "asset_unavailable"
        if self._blocked_message:
            # Anti-loop: nunca reoferece "Atualizar agora" para a mesma versão.
            can_apply, reason = False, "update_failed"
        self._apply_reason = reason
        self._can_apply = bool(can_apply)
        self.setWindowTitle("Atualização disponível - BackseatAI")
        self.setMinimumWidth(520)
        self.setStyleSheet(_STYLE)
        self._build_ui()

    # ------------------------------------------------------------------ #
    # Construção
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        title = QLabel("Atualização disponível")
        title.setObjectName("version")
        layout.addWidget(title)

        version_label = QLabel(f"v{self.current_version}  →  v{self.release.version}")
        version_label.setObjectName("secondary")
        layout.addWidget(version_label)

        notes_label = QLabel("Novidades desta versão:")
        notes_label.setObjectName("notes")
        layout.addWidget(notes_label)

        self.notes = QTextEdit()
        self.notes.setReadOnly(True)
        self.notes.setPlainText(self.release.notes.strip() or "Sem notas de versão.")
        self.notes.setMinimumHeight(150)
        layout.addWidget(self.notes)

        self.status = QLabel("")
        self.status.setObjectName("secondary")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        if self._blocked_message:
            warning_text = self._blocked_message
        elif self._can_apply:
            warning_text = _apply_warning_text(sys.platform)
        else:
            warning_text = _REASON_MESSAGES.get(self._apply_reason or "", "")
        if warning_text:
            warning = QLabel(warning_text)
            warning.setObjectName("warn")
            warning.setWordWrap(True)
            layout.addWidget(warning)

        self.link = QPushButton("Ver detalhes no GitHub")
        self.link.setObjectName("link")
        self.link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.link.clicked.connect(self._on_reveal)
        layout.addWidget(self.link, 0, Qt.AlignmentFlag.AlignLeft)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        if self._can_apply:
            self.btn_primary = QPushButton("Atualizar agora")
            self.btn_primary.setObjectName("primary")
            self.btn_primary.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_primary.clicked.connect(self._on_primary)
        else:
            self.btn_primary = QPushButton("Abrir página da Release")
            self.btn_primary.setObjectName("primary")
            self.btn_primary.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_primary.clicked.connect(self._on_reveal)

        self.btn_cancel = QPushButton("Cancelar")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self._on_cancel)

        self.btn_later = QPushButton("Depois")
        self.btn_later.clicked.connect(self.reject)

        self.btn_skip = QPushButton("Ignorar esta versão")
        self.btn_skip.clicked.connect(self._on_skip)

        # Diagnóstico acionável: só existe no estado bloqueado (anti-loop), onde
        # o usuário precisa das evidências (installer-update.log / update.log).
        self.btn_logs = None
        if self._blocked_message:
            self.btn_logs = QPushButton("Abrir pasta de logs")
            self.btn_logs.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_logs.clicked.connect(self._on_open_logs)

        buttons.addWidget(self.btn_cancel)
        buttons.addWidget(self.btn_skip)
        if self.btn_logs is not None:
            buttons.addWidget(self.btn_logs)
        buttons.addWidget(self.btn_later)
        buttons.addWidget(self.btn_primary)
        layout.addLayout(buttons)

    # ------------------------------------------------------------------ #
    # Ações
    # ------------------------------------------------------------------ #
    def _on_primary(self) -> None:
        # Modo download: barra visível, "Atualizar agora" desabilitado, "Cancelar" ativo.
        self.download_requested.emit()
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self.btn_primary.setEnabled(False)
        self.btn_skip.setEnabled(False)
        self.btn_later.setEnabled(False)
        self.btn_cancel.setVisible(True)
        self.set_status("Baixando e validando a atualização...")

    def _on_cancel(self) -> None:
        self.cancel_requested.emit()
        self.set_status("Cancelando download...")

    def _on_skip(self) -> None:
        self.skip_requested.emit()
        self.accept()

    def _on_reveal(self) -> None:
        url = self.release.html_url
        self.reveal_release.emit(url)
        try:
            QDesktopServices.openUrl(QUrl(url))
        except Exception:
            pass

    def _on_open_logs(self) -> None:
        """Abre a pasta de logs do auto-update (best-effort, nunca levanta)."""
        try:
            target = update_logs_dir(platform_name=sys.platform)
        except Exception:  # noqa: BLE001 - diagnóstico nunca quebra a UI
            target = None
        if target is None:
            return
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        except Exception:  # noqa: BLE001 - sem abridor de arquivos, silencia
            pass

    # ------------------------------------------------------------------ #
    # Feedback do download
    # ------------------------------------------------------------------ #
    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def set_download_progress(self, downloaded: int, total: int) -> None:
        if total and total > 0:
            percent = int(min(100, max(0, round(downloaded * 100 / total))))
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)
        else:
            # Sem Content-Length: barra indeterminada até o fim.
            self.progress.setRange(0, 0)

    def on_download_finished(self, installer_path: str) -> None:
        self._installer_path = installer_path
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self.set_status("Download verificado (SHA-256 OK). Reiniciando para aplicar...")
        # 1-clique: aplica automaticamente após a validação.
        QTimer.singleShot(0, lambda: self.apply_requested.emit(self._installer_path))

    def on_download_failed(self, message: str) -> None:
        self.set_status(f"Falha na atualização: {message}")
        self.progress.setVisible(False)
        self.btn_cancel.setVisible(False)
        self.btn_primary.setEnabled(True)
        self.btn_skip.setEnabled(True)
        self.btn_later.setEnabled(True)

