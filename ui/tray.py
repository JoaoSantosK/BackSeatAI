from __future__ import annotations

from __future__ import annotations

import threading
from typing import Optional

from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtGui import QIcon, QPainter, QPixmap, QColor, QFont
from PySide6.QtWidgets import QSystemTrayIcon, QMenu, QWidget


def load_assistant_icon(custom_icon_path: str = "", color_hex: str = "#A1A1AA") -> QIcon:
    """Carrega ícone customizado se existir; senão o PNG oficial; vetorial como fallback.

    Ordem de prioridade:
      1. ``custom_icon_path`` (se o arquivo existir).
      2. ``assets/backseat-icon.png`` empacotado junto do app/executável.
      3. Ícone vetorial desenhado em memória (círculo com as letras BAI).
    """
    from pathlib import Path as _Path

    if custom_icon_path:
        p = _Path(custom_icon_path)
        if p.exists() and p.suffix.lower() in (".png", ".ico", ".svg", ".jpg", ".jpeg"):
            return QIcon(str(p))
    # Ícone oficial padrão (PNG transparente 1024x1024).
    try:
        from core.config_manager import resource_path

        default_icon = resource_path("assets/backseat-icon.png")
        if _Path(default_icon).exists():
            icon = QIcon(default_icon)
            if not icon.isNull():
                return icon
    except Exception:
        pass
    # Ícone vetorial padrão (círculo com letras BAI)
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("#00000000"))  # transparente
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    color = QColor(color_hex)
    painter.setBrush(color)
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(4, 4, 56, 56)
    painter.setPen(QColor("#FFFFFF"))
    painter.setFont(QFont("Segoe UI, Arial", 24, QFont.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignCenter, "BAI")
    painter.end()
    return QIcon(pixmap)


class TrayManager(QObject):
    """Gerencia o ícone da bandeja do sistema (system tray)."""

    show_requested = Signal()
    settings_requested = Signal()
    quit_requested = Signal()
    stealth_toggled = Signal(bool)
    mute_requested = Signal()
    update_requested = Signal()

    def __init__(self, config_manager, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.config = config_manager
        self._tray: Optional[QSystemTrayIcon] = None
        self.menu: Optional[QMenu] = None
        self.act_listen: Optional[QMenu] = None  # type: ignore[assignment]
        self.act_mute = None  # type: ignore[assignment]
        self.act_stealth = None  # type: ignore[assignment]
        self.act_settings = None  # type: ignore[assignment]
        self.act_quit = None  # type: ignore[assignment]
        self.act_update = None  # type: ignore[assignment]
        self._create_tray()

    def _create_tray(self) -> None:
        print("[BackseatAI] Tray: criando ícone da bandeja...", flush=True)
        self._tray = QSystemTrayIcon()
        self._tray.setIcon(self._current_icon())
        name = self.config.get("assistant_name", "BackseatAI")
        self._tray.setToolTip(f"{name} - Assistente Pessoal")

        self.menu = QMenu()
        self.act_listen = self.menu.addAction("Ouvir Agora (Ctrl+Espaço)")
        self.act_listen.triggered.connect(self.show_requested.emit)
        self.act_mute = self.menu.addAction("Mutar microfone")
        self.act_mute.triggered.connect(lambda checked=False: self.mute_requested.emit())
        self.act_stealth = self.menu.addAction("Modo Silencioso")
        self.act_stealth.setCheckable(True)
        self.act_stealth.setChecked(bool(self.config.get("stealth_mode", False)))
        self.act_stealth.triggered.connect(self._on_stealth)
        self.menu.addSeparator()
        self.act_settings = self.menu.addAction("Configurações")
        # Evita incompatibilidade de assinatura do booleano 'checked' no PySide6
        self.act_settings.triggered.connect(
            lambda checked=False: self.settings_requested.emit()
        )
        self.act_update = self.menu.addAction("Verificar atualizações")
        self.act_update.triggered.connect(
            lambda checked=False: self.update_requested.emit()
        )
        self.menu.addSeparator()
        self.act_quit = self.menu.addAction(f"Sair do {name}")
        self.act_quit.triggered.connect(self.quit_requested.emit)

        self._tray.setContextMenu(self.menu)
        self._tray.activated.connect(self._on_activated)
        self._tray.show()
        print("[BackseatAI] Tray: ícone da bandeja criado com sucesso.", flush=True)

    def _current_icon(self) -> QIcon:
        return load_assistant_icon(
            self.config.get("custom_icon_path", ""),
            "#A1A1AA",
        )

    def _on_activated(self, reason) -> None:  # noqa: ARG002
        print("[BackseatAI] Tray: ícone ativado (clique).", flush=True)
        self.show_requested.emit()

    def _on_stealth(self, checked: bool) -> None:
        self.config.set("stealth_mode", checked)
        threading.Thread(target=self.config.save, daemon=True, name="BackseatTrayConfigSave").start()
        self.stealth_toggled.emit(checked)

    def set_muted(self, muted: bool) -> None:
        if self.act_mute is not None:
            self.act_mute.setText("Desmutar microfone" if muted else "Mutar microfone")
            self.act_mute.setIconText("🔇" if muted else "🎙")

    def set_update_available(self, version: Optional[str]) -> None:
        """Renomeia a ação de atualização quando há uma versão pendente."""
        if self.act_update is None:
            return
        if version:
            self.act_update.setText(f"Atualizar para v{version}")
        else:
            self.act_update.setText("Verificar atualizações")

    # ------------------------------------------------------------------ #
    # Aplicacao de configuracoes em tempo real
    # ------------------------------------------------------------------ #
    def apply_settings(self) -> None:
        if self._tray is None:
            return
        self._tray.setIcon(self._current_icon())
        name = self.config.get("assistant_name", "BackseatAI")
        self._tray.setToolTip(f"{name} - Assistente Pessoal")
        if self.menu is not None:
            for action in self.menu.actions():
                if action.text().startswith("Sair do "):
                    action.setText(f"Sair do {name}")
                    break

    # ------------------------------------------------------------------ #
    # Notificacao nativa
    # ------------------------------------------------------------------ #
    def notify(self, title: str, message: str) -> None:
        if self._tray is not None:
            self._tray.showMessage(title, message, QSystemTrayIcon.Information, 3000)