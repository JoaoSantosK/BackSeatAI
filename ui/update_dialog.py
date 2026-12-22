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

from core.updater import ReleaseInfo
from core.win_runtime import is_frozen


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
    """

    download_requested = Signal()
    cancel_requested = Signal()
    skip_requested = Signal()
    apply_requested = Signal(str)   # caminho do instalador verificado
    reveal_release = Signal(str)    # URL da página da release

    def __init__(self, release: ReleaseInfo, current_version: str, parent=None) -> None:
        super().__init__(parent)
        self.release = release
        self.current_version = current_version
        self._installer_path = ""
        self._can_apply = bool(sys.platform == "win32" and is_frozen())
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

        if self._can_apply:
            warning = QLabel(
                "O Windows SmartScreen pode pedir uma confirmação na atualização."
            )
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

        buttons.addWidget(self.btn_cancel)
        buttons.addWidget(self.btn_skip)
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
        self.set_status("Baixando e validando o instalador...")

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

