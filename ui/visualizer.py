from __future__ import annotations

import random

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QWidget


class AudioVisualizerWidget(QWidget):
    """Visualizador de áudio com ~18 barras verticais arredondadas, reativo ao RMS."""

    STATE_COLORS = {
        "idle": QColor("#22D3EE"),        # azul ciano
        "listening": QColor("#10B981"),   # verde esmeralda
        "processing": QColor("#8B5CF6"),  # violeta
        "speaking": QColor("#3B82F6"),    # azul royal
    }

    def __init__(self):
        super().__init__()
        self._state = "idle"
        self._levels = [0.0] * 18
        self._target_levels = [0.0] * 18
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._animate)
        self._timer.setInterval(50)  # 20 FPS
        self.setMinimumHeight(120)
        # Em idle o timer fica parado para consumir 0% de CPU

    # ------------------------------------------------------------------ #
    # Estado e nivel
    # ------------------------------------------------------------------ #
    def set_state(self, state: str) -> None:
        self._state = state
        if state == "listening":
            self._timer.start()
        else:
            self._timer.stop()
            if state == "idle":
                self._target_levels = [0.0] * len(self._target_levels)
        self.update()

    def set_level(self, level: float) -> None:
        """Recebe o nível RMS (0.0 a 1.0) vindo do motor de áudio."""
        if self._state != "listening":
            return
        self._target_levels = [max(0.0, min(1.0, random.uniform(level * 0.6, min(1.0, level + 0.2)))) for _ in self._target_levels]
        if not self._timer.isActive():
            self._timer.start()

    # ------------------------------------------------------------------ #
    # Animacao e pintura
    # ------------------------------------------------------------------ #
    def _animate(self) -> None:
        changed = False
        for i in range(len(self._levels)):
            cur = self._levels[i]
            tgt = self._target_levels[i]
            if abs(cur - tgt) > 0.02:
                cur += (tgt - cur) * 0.35
                changed = True
            self._levels[i] = cur
        if changed:
            self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        color = self.STATE_COLORS.get(self._state, self.STATE_COLORS["idle"])
        rect = self.rect()
        bar_count = len(self._levels)
        bar_width = max(4, rect.width() // (bar_count * 2 + 2))
        spacing = max(2, rect.width() // (bar_count * 4))
        max_height = rect.height() - 8
        base_x = (rect.width() - (bar_count * bar_width + (bar_count - 1) * spacing)) // 2
        for i, level in enumerate(self._levels):
            h = int(max_height * max(0.15, level))
            x = base_x + i * (bar_width + spacing)
            y = rect.height() - h - 4
            painter.setBrush(color)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(x, y, bar_width, h, 3, 3)