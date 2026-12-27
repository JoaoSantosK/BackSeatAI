from __future__ import annotations

import time
import traceback
from typing import Optional

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, QPropertyAnimation, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QPixmap, QTransform
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QBoxLayout, QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit,
    QPushButton, QTextEdit, QVBoxLayout, QWidget,
)

from core.geometry import (
    DEFAULT_BAR_LONG,
    DEFAULT_BAR_SHORT,
    ORIENTATION_FLIP_COOLDOWN_S,
    Point,
    Rect,
    compute_expanded_rect,
    compute_popup_position,
    constrain_drip_drag,
    detect_snap_edge_for_cursor,
    make_custom_position,
    orientation_for_edge,
    orientation_for_position,
    recenter_on_cursor,
    validate_custom_position,
)

from core.theme import (
    DEFAULT_PRIMARY_COLOR,
    DEFAULT_SECONDARY_COLOR,
    DEFAULT_UI_MODE,
    VALID_UI_MODES,
    ThemePalette,
    build_theme_palette,
    mix_colors,
    muted_alert_color,
    pick_contrasting_foreground,
    relative_luminance,
)
from ui.tray import load_assistant_icon


# Limite máximo de um QWidget (equivale a ``QWIDGETSIZE_MAX`` do Qt).
_QWIDGETSIZE_MAX = 16777215

#: Recesso (px) dos cantos do Painel de Log dentro da curva do ``IslandPanel``.
#: Com ``radius = 24`` e ``border-radius`` 12 no ``_response``, 13 px mantém os
#: cantos concêntricos (24 - 13 = 11 <= 12) sem vazar para fora do arredondado.
_CONTENT_CORNER_INSET = 13
#: Respiro (px) entre a coluna de 50 px e o Painel de Log no modo vertical.
_CONTENT_INNER_GAP = 5


# --------------------------------------------------------------------------- #
# Geometria da barra (funções puras — testáveis sem instanciar a UI)
# --------------------------------------------------------------------------- #
def dock_edge_for_position(position: str, ui_mode: str) -> Optional[str]:
    """Determina a borda encostada da "Gota" para uma posição + modo.

    - Modo Ilha (``ui_mode != "drip"``): nunca encosta -> ``None``.
    - Modo Gota (``drip``): cola em **uma única** borda:
        * ``top_*`` -> ``"top"`` (top_left/top_right mantêm margem lateral);
        * ``bottom_left``/``bottom_right`` -> ``"bottom"``;
        * ``middle_left`` -> ``"left"``; ``middle_right`` -> ``"right"``.
    """
    if ui_mode != "drip":
        return None
    return {
        "top_left": "top",
        "top_center": "top",
        "top_right": "top",
        "bottom_left": "bottom",
        "bottom_right": "bottom",
        "middle_left": "left",
        "middle_right": "right",
    }.get(position)


def _clamp_flare_radius(width: float, height: float, radius: float, flare: float):
    radius = max(0.0, min(float(radius), width / 2.0, height / 2.0))
    flare = max(0.0, min(float(flare), width / 4.0, height / 4.0))
    return radius, flare


def _canonical_dock_path(width: float, height: float, radius: float, flare: float) -> QPainterPath:
    """Forma canônica encostada no TOPO de uma caixa (origem no canto superior).

    Topo reto (para encostar na tela), "orelhas" suaves de ``flare`` px nos
    cantos superiores e os dois cantos inferiores arredondados (``radius``).
    """
    width = max(1.0, float(width))
    height = max(1.0, float(height))
    radius, flare = _clamp_flare_radius(width, height, radius, flare)
    path = QPainterPath()
    path.moveTo(0.0, height - radius)
    path.lineTo(0.0, flare)
    path.quadTo(0.0, 0.0, flare, 0.0)
    path.lineTo(width - flare, 0.0)
    path.quadTo(width, 0.0, width, flare)
    path.lineTo(width, height - radius)
    if radius > 0.01:
        path.arcTo(width - 2 * radius, height - 2 * radius, 2 * radius, 2 * radius, 0.0, -90.0)
        path.lineTo(radius, height)
        path.arcTo(0.0, height - 2 * radius, 2 * radius, 2 * radius, 270.0, -90.0)
    else:
        path.lineTo(width, height)
        path.lineTo(0.0, height)
    path.closeSubpath()
    return path


def _canonical_dock_border_path(width: float, height: float, radius: float, flare: float) -> QPainterPath:
    """Contorno aberto da forma canônica, **sem** a aresta reta encostada."""
    width = max(1.0, float(width))
    height = max(1.0, float(height))
    radius, flare = _clamp_flare_radius(width, height, radius, flare)
    path = QPainterPath()
    path.moveTo(flare, 0.0)
    path.quadTo(0.0, 0.0, 0.0, flare)
    path.lineTo(0.0, height - radius)
    if radius > 0.01:
        path.arcTo(0.0, height - 2 * radius, 2 * radius, 2 * radius, 180.0, 90.0)
        path.lineTo(width - radius, height)
        path.arcTo(width - 2 * radius, height - 2 * radius, 2 * radius, 2 * radius, 270.0, 90.0)
    else:
        path.lineTo(0.0, height)
        path.lineTo(width, height)
    path.lineTo(width, flare)
    path.quadTo(width, 0.0, width - flare, 0.0)
    return path


def _dock_transform(rect: QRectF, dock_edge: str) -> QTransform:
    """Mapeia a forma canônica (topo) para a borda encostada dentro de ``rect``."""
    if dock_edge == "top":
        return QTransform(1.0, 0.0, 0.0, 1.0, rect.x(), rect.y())
    if dock_edge == "bottom":
        return QTransform(1.0, 0.0, 0.0, -1.0, rect.x(), rect.y() + rect.height())
    if dock_edge == "left":
        # (x, y) -> (rect.x + y, rect.y + x)
        return QTransform(0.0, 1.0, 1.0, 0.0, rect.x(), rect.y())
    # right: (x, y) -> (rect.right - y, rect.y + x)
    return QTransform(0.0, 1.0, -1.0, 0.0, rect.right(), rect.y())


def _canonical_dims(rect: QRectF, dock_edge: str):
    """Dimensões (largura, altura) da caixa canônica para cada borda."""
    if dock_edge in ("top", "bottom"):
        return rect.width(), rect.height()
    return rect.height(), rect.width()


def build_panel_path(rect, dock_edge: Optional[str] = None, radius: float = 24.0, flare: float = 10.0) -> QPainterPath:
    """Constrói o ``QPainterPath`` de preenchimento da casca da barra.

    - ``dock_edge is None`` (Modo Ilha): retângulo de 4 cantos arredondados.
    - ``dock_edge == "top"`` (Gota no topo): topo reto colado na tela + orelhas
      suaves + cantos inferiores arredondados.
    - ``"bottom"``/``"left"``/``"right"``: mesmo princípio, simétrico.
    """
    rect = QRectF(rect)
    # Guarda defensiva: retângulo degenerado nunca deve chegar ao
    # ``addRoundedRect``/``arcTo`` (raio negativo/zero geraria path inválido).
    if rect.width() <= 0.0 or rect.height() <= 0.0:
        return QPainterPath()
    if dock_edge is None:
        r = min(radius, rect.width() / 2.0, rect.height() / 2.0)
        path = QPainterPath()
        path.addRoundedRect(rect, r, r)
        return path
    width, height = _canonical_dims(rect, dock_edge)
    return _dock_transform(rect, dock_edge).map(_canonical_dock_path(width, height, radius, flare))


def build_panel_border_path(rect, dock_edge: Optional[str] = None, radius: float = 24.0, flare: float = 10.0) -> QPainterPath:
    """Contorno (traço) da casca — sem a aresta encostada no Modo Gota."""
    rect = QRectF(rect)
    # Mesma guarda de ``build_panel_path``: dimensão <= 0 -> contorno vazio.
    if rect.width() <= 0.0 or rect.height() <= 0.0:
        return QPainterPath()
    if dock_edge is None:
        r = min(radius, rect.width() / 2.0, rect.height() / 2.0)
        path = QPainterPath()
        path.addRoundedRect(rect, r, r)
        return path
    width, height = _canonical_dims(rect, dock_edge)
    return _dock_transform(rect, dock_edge).map(_canonical_dock_border_path(width, height, radius, flare))


class AudioVisualizerWidget(QWidget):
    """Visualizador monocromático de onze barras simétricas (tematizável).

    Suporta duas orientações com o mesmo efeito "sanfona":
      - ``"horizontal"``: 104x30, 11 barras verticais ao longo do eixo X.
      - ``"vertical"``: 30x104, 11 barras horizontais empilhadas ao longo do Y.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        from PySide6.QtCore import QTimer

        self._state = "idle"
        self._level = 0.0
        self._heights = [6.0] * 11
        self._phase = 0
        self._pulse = 0
        self._orientation = "horizontal"
        self._palette = build_theme_palette(DEFAULT_PRIMARY_COLOR, DEFAULT_SECONDARY_COLOR)
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._animate)
        self.setFixedSize(104, 30)

    def set_orientation(self, orientation: str) -> None:
        """Alterna entre as orientações horizontal (104x30) e vertical (30x104)."""
        orientation = orientation if orientation in ("horizontal", "vertical") else "horizontal"
        self._orientation = orientation
        self.setFixedSize(30, 104) if orientation == "vertical" else self.setFixedSize(104, 30)
        self.update()

    def apply_theme(self, palette: ThemePalette) -> None:
        """Aplica a paleta atual (barras seguem o acento visível sobre o fundo)."""
        self._palette = palette
        self.update()

    def _bar_color(self, state: str) -> QColor:
        """Cor de uma barra para o estado dado (fonte única usada no paintEvent).

        Ativo (``listening``/``speaking``/``processing``): acento opaco (alpha 255).
        Repouso (``idle``/``muted``): acento com alpha reduzido (~135), garantindo
        visibilidade tanto em fundo escuro quanto branco e reagindo ao vivo à
        troca da cor secundária.
        """
        accent = QColor(self._palette.accent_on_primary)
        if state in {"listening", "speaking", "processing"}:
            accent.setAlpha(255)
            return accent
        accent.setAlpha(135 if state == "idle" else 120)
        return accent

    def set_state(self, state: str) -> None:
        self._state = state if state in {"idle", "muted", "listening", "processing", "speaking"} else "idle"
        if self._state in {"listening", "speaking", "processing"}:
            self._timer.start()
            if self._state in {"listening", "speaking"}:
                self._pulse = 5
        else:
            self._timer.stop()
            self._heights = [3.0] * 11 if self._state == "muted" else [5.5] * 11
        self.update()

    def set_level(self, level: float) -> None:
        self._level = max(0.0, min(1.0, float(level)))

    def _animate(self) -> None:
        self._phase = (self._phase + 1) % 11
        center = 5
        for index in range(11):
            distance = abs(index - center) / center
            if self._state == "processing":
                target = 5.5 + 9.0 * max(0.0, 1.0 - abs(index - self._phase) / 3.0)
            else:
                envelope = (1.0 - distance * 0.68)
                target = 5.5 + min(16.0, self._level * 32.0 + (4.0 if self._pulse else 0.0)) * envelope
            self._heights[index] += (target - self._heights[index]) * 0.32
        if self._pulse:
            self._pulse -= 1
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        if self.width() <= 0 or self.height() <= 0:
            return
        painter = QPainter(self)
        if not painter.isActive():
            return
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            self._paint_bars(painter, vertical=self._orientation == "vertical")
        except Exception:  # nunca deixar exceção escapar para o C++ do Shiboken
            traceback.print_exc()
        finally:
            if painter.isActive():
                painter.end()

    def _paint_bars(self, painter: QPainter, vertical: bool) -> None:
        """Pinta as 11 barras na orientação pedida (mesma lógica/cores)."""
        thickness, spacing = 4, 5
        total = 11 * thickness + 10 * spacing
        cross_axis = self.width() if vertical else self.height()
        long_axis = self.height() if vertical else self.width()
        # Guarda: widgets minúsculos (menores que a soma das barras) nunca podem
        # gerar comprimento/raio negativos no ``drawRoundedRect``.
        if cross_axis <= 0 or long_axis <= 0:
            return
        limit = max(0.0, long_axis - 2.0)
        start = (cross_axis - total) / 2.0
        cross = cross_axis / 2.0
        radius = max(0.0, thickness / 2.0)
        active_color = self._bar_color("listening")
        for index, length in enumerate(self._heights):
            length = max(3.0, min(limit, length)) if limit >= 3.0 else limit
            length = max(0.0, length)
            offset = start + index * (thickness + spacing)
            if vertical:
                rect = QRect(int(cross - length / 2), int(offset), int(length), thickness)
            else:
                rect = QRect(int(offset), int(cross - length / 2), thickness, int(length))
            if self._state in {"listening", "speaking"}:
                for grow, alpha in ((thickness + 4, 45), (thickness + 2, 110)):
                    halo_color = QColor(active_color)
                    halo_color.setAlpha(alpha)
                    painter.setBrush(halo_color)
                    halo_radius = max(0.0, grow / 2.0)
                    if vertical:
                        halo = QRect(int(cross - length / 2), int(offset - (grow - thickness) / 2),
                                     int(length), grow)
                    else:
                        halo = QRect(int(offset - (grow - thickness) / 2), int(cross - length / 2),
                                     grow, int(length))
                    painter.drawRoundedRect(halo, halo_radius, halo_radius)
                color = QColor(active_color)
            elif self._state == "processing":
                wave = max(0.0, 1.0 - abs(index - self._phase) / 3.0)
                color = self._bar_color("processing").lighter(100 + int(35 * wave))
            else:
                color = self._bar_color(self._state)
            painter.setBrush(color)
            painter.drawRoundedRect(rect, radius, radius)


class NeonSendButton(QPushButton):
    """Botão circular de envio com ícone e brilho pintados sem efeitos externos."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ready = False
        self._hovered = False
        self._palette = build_theme_palette(DEFAULT_PRIMARY_COLOR, DEFAULT_SECONDARY_COLOR)
        self.setFixedSize(34, 34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Enviar comando")
        self.setToolTip("Enviar comando")

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def set_ready(self, ready: bool) -> None:
        ready = bool(ready)
        if self._ready != ready:
            self._ready = ready
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: ARG002
        if self.width() <= 0 or self.height() <= 0:
            return
        painter = QPainter(self)
        if not painter.isActive():
            return
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            bounds = self.rect().adjusted(3, 3, -3, -3)
            accent = QColor(self._palette.accent_on_primary)
            on_accent = QColor(pick_contrasting_foreground(self._palette.accent_on_primary))
            if self._ready:
                glow_alpha = 90 if self._hovered else 55
                for inset, alpha in ((-2, glow_alpha), (0, glow_alpha + 35)):
                    halo = bounds.adjusted(inset, inset, -inset, -inset)
                    painter.setPen(Qt.PenStyle.NoPen)
                    halo_color = QColor(accent)
                    halo_color.setAlpha(min(190, alpha))
                    painter.setBrush(halo_color)
                    painter.drawEllipse(halo)
                fill = accent.lighter(120) if self.isDown() else accent
                icon = on_accent
                button_bounds = bounds.adjusted(3, 3, -3, -3)
                pen = QPen(accent, 1)
            else:
                fill = QColor(self._palette.surface_elevated)
                icon = QColor(self._palette.muted_foreground)
                button_bounds = bounds
                pen = QPen(QColor(self._palette.border_inactive), 1)
            painter.setPen(pen)
            painter.setBrush(fill)
            painter.drawEllipse(button_bounds)

            center_x = self.width() / 2
            center_y = self.height() / 2
            painter.setPen(QPen(icon, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawLine(int(center_x), int(center_y + 5), int(center_x), int(center_y - 5))
            painter.drawLine(int(center_x), int(center_y - 5), int(center_x - 4), int(center_y - 1))
            painter.drawLine(int(center_x), int(center_y - 5), int(center_x + 4), int(center_y - 1))
        except Exception:  # nunca deixar exceção escapar para o C++ do Shiboken
            traceback.print_exc()
        finally:
            if painter.isActive():
                painter.end()


class CircularCloseButton(QPushButton):
    """Botão circular de fechar com ícone vetorial e estados de alto contraste."""

    DIAMETER = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self._palette = build_theme_palette(DEFAULT_PRIMARY_COLOR, DEFAULT_SECONDARY_COLOR)
        self.setFixedSize(self.DIAMETER, self.DIAMETER)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Fechar BackseatAI")
        self.setToolTip("Fechar BackseatAI")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: ARG002
        if self.width() <= 0 or self.height() <= 0:
            return
        painter = QPainter(self)
        if not painter.isActive():
            return
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            cx, cy = self.width() / 2.0, self.height() / 2.0
            margin = 3.0
            diameter = max(0.0, min(self.width(), self.height()) - 2.0 * margin)
            radius = diameter / 2.0
            bounds = QRectF(cx - radius, cy - radius, diameter, diameter)
            pressed = self.isDown()
            accent = QColor(self._palette.accent_on_primary)
            accent_soft = QColor(accent)
            accent_soft.setAlpha(150)
            on_accent = QColor(pick_contrasting_foreground(self._palette.accent_on_primary))
            surface = QColor(self._palette.surface_elevated)
            foreground = QColor(self._palette.foreground)
            if pressed:
                fill, border, icon = accent, accent, on_accent
            elif self._hovered:
                fill = QColor(mix_colors(self._palette.surface_elevated, self._palette.accent_on_primary, 0.35))
                border, icon = accent, foreground
                painter.setPen(Qt.PenStyle.NoPen)
                halo = QColor(accent)
                halo.setAlpha(95)
                painter.setBrush(halo)
                painter.drawEllipse(bounds.adjusted(-1, -1, 1, 1))
            else:
                fill, border, icon = surface, accent_soft, foreground
            painter.setPen(QPen(border, 1))
            painter.setBrush(fill)
            painter.drawEllipse(bounds)

            cross_half = radius * 0.34
            left, right = cx - cross_half, cx + cross_half
            top, bottom = cy - cross_half, cy + cross_half
            painter.setPen(QPen(icon, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(QPointF(left, top), QPointF(right, bottom))
            painter.drawLine(QPointF(left, bottom), QPointF(right, top))
        except Exception:  # nunca deixar exceção escapar para o C++ do Shiboken
            traceback.print_exc()
        finally:
            if painter.isActive():
                painter.end()


class IslandPanel(QFrame):
    """Casca da ilha/gota desenhada 100% via ``QPainterPath`` (zero conflito de QSS).

    A borda encostada (Modo Gota) chega até a borda da janela e **não** recebe
    traço, para a barra ficar literalmente colada à extremidade da tela.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active = False
        self._dock_edge: Optional[str] = None
        self._palette: ThemePalette = build_theme_palette(DEFAULT_PRIMARY_COLOR, DEFAULT_SECONDARY_COLOR)
        self._radius = 24.0
        self._flare = 10.0
        self.setObjectName("island")
        # Sem fundo/borda no QSS: tudo é pintado no paintEvent (evita conflito).
        self.setStyleSheet("#island { background: transparent; border: none; }")

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if self._active != active:
            self._active = active
            self.update()

    def set_dock_edge(self, dock_edge: Optional[str]) -> None:
        if self._dock_edge != dock_edge:
            self._dock_edge = dock_edge
            self.update()

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ARG002
        # O corpo usa ``.adjusted(1.0, 1.0, -1.0, -1.0)``: com largura/altura
        # <= 2 o retângulo fica degenerado -> nunca instanciar QPainter nele.
        if self.width() <= 2 or self.height() <= 2:
            return
        painter = QPainter(self)
        if not painter.isActive():
            return
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
            # No Modo Gota a aresta encostada alcança a borda real da tela.
            if self._dock_edge == "top":
                rect.setTop(0.0)
            elif self._dock_edge == "bottom":
                rect.setBottom(float(self.height()))
            elif self._dock_edge == "left":
                rect.setLeft(0.0)
            elif self._dock_edge == "right":
                rect.setRight(float(self.width()))

            fill = QColor(self._palette.primary)
            fill.setAlpha(246)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawPath(build_panel_path(rect, self._dock_edge, self._radius, self._flare))

            border_path = build_panel_border_path(rect, self._dock_edge, self._radius, self._flare)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            accent = QColor(self._palette.accent_on_primary)
            if self._active:
                glow = QColor(accent)
                glow.setAlpha(80)
                painter.setPen(QPen(glow, 4))
                painter.drawPath(border_path)
                painter.setPen(QPen(accent, 2))
            else:
                # Repouso: acento visível (alpha ~160) para a cor secundária refletir
                # na casca mesmo quando ociosa.
                rest = QColor(self._palette.border_idle)
                rest.setAlpha(160)
                painter.setPen(QPen(rest, 1))
            painter.drawPath(border_path)
        except Exception:  # nunca deixar exceção escapar para o C++ do Shiboken
            traceback.print_exc()
        finally:
            if painter.isActive():
                painter.end()

    # A casca não trata cliques: ignora tudo para que os eventos propaguem ao
    # ``SidebarWindow``, que centraliza o arraste com botão direito e o clique
    # rápido de reset (os botões/inputs filhos continuam consumindo os seus).
    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        event.ignore()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.ignore()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.ignore()



class ClosePopup(QWidget):
    """Popup sem moldura nativa para confirmar o encerramento."""

    confirmed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("closePopup")
        self.setFixedSize(230, 104)
        self.setStyleSheet("#closePopup { background:#0C0C0E; border:1px solid #454552; border-radius:16px; } QLabel { color:#E4E4E7; font-size:14px; } QPushButton { background:#24242B; color:#E4E4E7; border:1px solid #2B2B33; border-radius:8px; padding:7px 20px; } QPushButton:hover { background:#32323C; border-color:#454552; } QPushButton#yes { background:#FFFFFF; color:#09090B; border:1px solid #FFFFFF; font-weight:600; } QPushButton#yes:hover { background:#FFFFFF; color:#09090B; border-color:#FFFFFF; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        label = QLabel("Deseja fechar?")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(label)
        row = QHBoxLayout()
        yes, no = QPushButton("Sim"), QPushButton("Não")
        yes.setObjectName("yes")
        yes.clicked.connect(self.confirmed.emit)
        yes.clicked.connect(self.close)
        no.clicked.connect(self.close)
        row.addWidget(yes)
        row.addWidget(no)
        layout.addLayout(row)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)


class SidebarWindow(QWidget):
    """Ilha flutuante monocromática com histórico expansível sob demanda."""

    settings_clicked = Signal()
    stealth_toggled = Signal(bool)
    command_submitted = Signal(str)
    mic_clicked = Signal()
    mute_clicked = Signal()
    close_confirmed = Signal()

    POSITIONS = ("top_left", "top_center", "top_right", "middle_left", "middle_right", "bottom_left", "bottom_right")
    POSITION_MIGRATION = {"left": "middle_left", "right": "middle_right"}

    def __init__(self, config_manager, os_adapter):
        super().__init__()
        self.config = config_manager
        self.os = os_adapter
        # Dimensões colapsadas: horizontal (270x50) <-> vertical (50x270).
        self._bar_long = DEFAULT_BAR_LONG
        self._bar_short = DEFAULT_BAR_SHORT
        self._collapsed_width, self._collapsed_height = self._bar_long, self._bar_short
        self._expanded_height = 330
        self._expanded_width = 300
        self._expanded = False
        self._anim: Optional[QPropertyAnimation] = None
        # Geração da animação de geometria: um callback ``finished`` de uma
        # animação já parada/substituída é ignorado (nunca mexe em ``_content``).
        self._anim_generation = 0
        self._stealth_active = bool(self.config.get("stealth_mode", False))
        self._muted = False
        self._history: list[tuple[str, str]] = []
        self._radius = 24.0
        self._flare = 10.0
        # Estado de estilo precisa existir antes de posicionar a janela.
        self._ui_mode = DEFAULT_UI_MODE
        self._dock_edge: Optional[str] = None
        self._orientation = "horizontal"
        self._snap_edge: Optional[str] = None
        self._custom_position: Optional[dict] = None
        # Estado do arraste com botão direito (clique rápido = reset).
        self._drag_pending = False
        self._dragging = False
        self._drag_press_global = QPoint()
        self._drag_offset = QPoint()
        # Anti-flicker temporal: relógio monotônico injetável para os testes.
        self._clock = time.monotonic
        self._last_flip_time = float("-inf")
        self._palette: ThemePalette = build_theme_palette(DEFAULT_PRIMARY_COLOR, DEFAULT_SECONDARY_COLOR)
        self._reload_style()
        self._build_ui()
        self._apply_layout()
        self._apply_position()
        self.apply_settings()

    def _build_ui(self) -> None:
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        # A geometria da janela é sempre definida explicitamente; sem constraint o
        # layout não "trava" um tamanho mínimo obsoleto ao trocar de orientação.
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._root_layout = root
        self._panel = IslandPanel()
        root.addWidget(self._panel)
        layout = QVBoxLayout(self._panel)
        layout.setContentsMargins(11, 7, 11, 7)
        layout.setSpacing(7)
        self._panel_layout = layout

        header = QHBoxLayout()
        header.setSpacing(8)
        # Zera as margens padrão do estilo (~9 px): sem isto o header infla a
        # altura mínima para ~50 px e empurra os widgets para fora do centro.
        header.setContentsMargins(0, 0, 0, 0)
        self._header_layout = header
        self._icon_btn = QPushButton()
        self._icon_btn.setFixedSize(32, 32)
        self._icon_btn.setIconSize(QSize(22, 22))
        self._icon_btn.setToolTip("Clique para expandir ou recolher o log")
        self._icon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._icon_btn.clicked.connect(self.toggle_expanded)
        header.addWidget(self._icon_btn)
        self._visualizer = AudioVisualizerWidget()
        header.addStretch(1)
        header.addWidget(self._visualizer)
        header.addStretch(1)
        self._mute_btn = QPushButton("♩")
        self._mute_btn.setFixedSize(30, 30)
        self._mute_btn.setText("")
        self._mute_btn.setIconSize(QSize(16, 16))
        self._mute_btn.clicked.connect(lambda: self.mute_clicked.emit())
        self._mute_btn.setFixedSize(CircularCloseButton.DIAMETER, CircularCloseButton.DIAMETER)
        header.addWidget(self._mute_btn)
        self._close_btn = CircularCloseButton()
        self._close_btn.clicked.connect(self._show_close_popup)
        header.addWidget(self._close_btn)
        # Container do header: no Modo Vertical ganha largura fixa = barra (50 px)
        # para a coluna (e os ícones) ficar centrada MESMO com o Log expandido.
        self._header_container = QWidget()
        self._header_container.setObjectName("headerContainer")
        self._header_container.setStyleSheet("#headerContainer { background: transparent; }")
        self._header_container.setLayout(header)
        layout.addWidget(self._header_container)

        self._content = QWidget()
        content_layout = QVBoxLayout(self._content)
        content_layout.setContentsMargins(1, 0, 1, 0)
        content_layout.setSpacing(6)
        self._content_layout = content_layout
        self._response = QTextEdit()
        self._response.setReadOnly(True)
        self._response.document().setMaximumBlockCount(240)
        self._response.setMinimumHeight(150)
        content_layout.addWidget(self._response)
        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText("Digite um comando...")
        self._input.setFixedHeight(34)
        self._input.installEventFilter(self)
        input_row.addWidget(self._input, 1)
        input_row.setContentsMargins(4, 4, 4, 4)
        input_row.setSpacing(8)
        self._send_button = NeonSendButton()
        self._send_button.clicked.connect(self._submit_input)
        self._input.textChanged.connect(lambda text: self._send_button.set_ready(bool(text.strip())))
        input_row.addWidget(self._send_button)
        content_layout.addLayout(input_row)
        self._content.hide()
        layout.addWidget(self._content)
        self._update_visuals()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._input and event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._submit_input()
            return True
        return super().eventFilter(obj, event)

    def _submit_input(self) -> None:
        text = self._input.text().strip()
        if text:
            self._append_history("Você", text)
            self._input.clear()
            self.command_submitted.emit(text)

    def _append_history(self, who: str, text: str) -> None:
        self._history.append((who, text))
        if len(self._history) > 60:
            del self._history[:-60]
        self._response.append(f"<b style='color:{self._palette.muted_foreground}'>{who}</b><br>{text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace(chr(10), '<br>')}<br>")
        self._response.verticalScrollBar().setValue(self._response.verticalScrollBar().maximum())

    def _resolved_position(self) -> str:
        raw = self.config.get("island_position", self.config.get("sidebar_position", "top_center"))
        pos = self.POSITION_MIGRATION.get(raw, raw)
        if pos not in self.POSITIONS:
            pos = "top_center"
        return pos

    def _custom_position_is_reachable(self, x: int, y: int, width: int, height: int) -> bool:
        """``True`` se o retângulo salvo em ``(x, y, w, h)`` tocar um monitor ATIVO.

        A checagem é a INTERSEÇÃO real contra ``availableGeometry()`` de todas as
        telas de ``QGuiApplication.screens()`` — nunca um limite ``x >= 0``: assim
        coordenadas negativas legítimas (monitores à esquerda/acima do primário)
        continuam válidas e o multi-monitor real não quebra.

        Sem nenhuma tela disponível (ex.: contexto sem ``QGuiApplication``) o
        valor é considerado alcançável: não há como verificar, então não descarta.
        """
        app = QGuiApplication.instance()
        screens = list(app.screens()) if app is not None else []
        if not screens:
            return True
        candidate = QRect(int(x), int(y), int(width), int(height))
        for screen in screens:
            try:
                if candidate.intersects(screen.availableGeometry()):
                    return True
            except RuntimeError:  # tela removida durante a iteração
                continue
        return False

    def _resolved_custom_position(
        self, width: Optional[int] = None, height: Optional[int] = None
    ) -> Optional[dict]:
        """Posição livre válida E alcançável; ``None`` quando está órfã.

        Um ``island_custom_position`` salvo num monitor secundário que foi
        desconectado (ou cuja resolução diminuiu) fica 100% fora de todos os
        monitores ativos — ex.: ``x=5000`` ou ``x=-5000``. Nesse caso a posição é
        ignorada e ``_anchor_rect`` cai no preset (``island_position``), mantendo
        a barra sempre visível em vez de ancorar numa coordenada fantasma.
        """
        custom = self._custom_position
        if custom is None:
            return None
        if width is None or height is None:
            # Usa a orientação DA PRÓPRIA posição salva: este método também roda
            # em ``_reload_style()``, antes de ``self._orientation`` refletir o
            # valor persistido.
            width, height = self._collapsed_size_for(
                custom.get("orientation", "horizontal")
            )
        if self._custom_position_is_reachable(
            int(custom["x"]), int(custom["y"]), width, height
        ):
            return custom
        return None

    def _anchor_rect(self, width: int, height: int) -> QRect:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        screen = (app.screenAt(self.geometry().center()) if app else None) or QGuiApplication.primaryScreen()
        if screen is None:
            return QRect(14, 54, width, height)
        available, full = screen.availableGeometry(), screen.geometry()
        # Posição livre persistida por arraste: ancora em (x, y), colando na borda
        # de snap quando houver e sempre dentro da área disponível. Se o retângulo
        # salvo estiver 100% fora de TODOS os monitores ativos (ex.: monitor
        # secundário desconectado), ``_resolved_custom_position`` devolve ``None``
        # e o preset assume — a barra nunca fica numa coordenada órfã.
        custom = self._resolved_custom_position(width, height)
        if custom is not None:
            x = int(custom["x"])
            y = int(custom["y"])
            edge = custom.get("dock_edge") or self._dock_edge
            if edge == "top":
                y = available.top()
            elif edge == "bottom":
                y = available.bottom() - height + 1
            elif edge == "left":
                x = available.left()
            elif edge == "right":
                x = available.right() - width + 1
            x = max(available.left(), min(x, available.right() + 1 - width))
            y = max(available.top(), min(y, available.bottom() + 1 - height))
            return QRect(x, y, width, height)
        pos = self._resolved_position()
        edge = max(0, int(self.config.get("island_edge_margin", 14)))

        if self._dock_edge is None:
            # Modo Ilha: preserva integralmente a heurística da v1.2.0.
            top_extra = max(0, min(120, int(self.config.get("island_top_margin", 14))))
            top = available.top() + top_extra
            if available.top() == full.top():
                top += 40
            right, bottom = available.right() + 1 - edge, available.bottom() + 1 - edge
            if pos.endswith("left"):
                x = available.left() + edge
            elif pos.endswith("right"):
                x = right - width
            else:
                x = available.left() + (available.width() - width) // 2
            if pos.startswith("top_"):
                y = top
            elif pos.startswith("middle_"):
                # Centraliza pelo eixo maior: usa a altura real no modo coluna.
                basis = height if self._orientation == "vertical" else self._collapsed_height
                y = available.top() + (available.height() - basis) // 2
            else:
                y = bottom - height
            if height > self._collapsed_height and pos.startswith("bottom_"):
                y = max(top, bottom - height)
            x = max(available.left(), min(x, available.right() + 1 - width))
            y = max(available.top(), min(y, available.bottom() + 1 - height))
            return QRect(x, y, width, height)

        # Modo Gota (drip): colada em UMA borda, SEM margem superior extra.
        if self._dock_edge == "top":
            y = available.top()
        elif self._dock_edge == "bottom":
            y = available.bottom() - height + 1
        else:
            y = available.top() + (available.height() - height) // 2
        if self._dock_edge == "left":
            x = available.left()
        elif self._dock_edge == "right":
            x = available.right() - width + 1
        elif pos.endswith("left"):
            x = available.left() + edge
        elif pos.endswith("right"):
            x = available.right() + 1 - width - edge
        else:
            x = available.left() + (available.width() - width) // 2
        x = max(available.left(), min(x, available.right() + 1 - width))
        y = max(available.top(), min(y, available.bottom() + 1 - height))
        return QRect(x, y, width, height)

    def _collapsed_size_for(self, orientation: str) -> tuple[int, int]:
        """Dimensões colapsadas ``(width, height)`` para a orientação dada."""
        if orientation == "vertical":
            return self._bar_short, self._bar_long
        return self._bar_long, self._bar_short

    def _collapsed_size(self) -> tuple[int, int]:
        return self._collapsed_size_for(self._orientation)

    def _available_rect(self) -> Rect:
        """Área disponível (work area) da tela atual, como ``geometry.Rect``."""
        app = QGuiApplication.instance()
        screen = (app.screenAt(self.geometry().center()) if app else None) or QGuiApplication.primaryScreen()
        if screen is None:
            return Rect(0, 0, 1920, 1080)
        avail = screen.availableGeometry()
        return Rect(avail.x(), avail.y(), avail.width(), avail.height())

    def _target_rect(self, expanded: bool) -> QRect:
        """Geometria alvo (recolhida ou expandida) respeitando a orientação."""
        width, height = self._collapsed_size()
        if not expanded:
            return self._anchor_rect(width, height)
        collapsed = self._anchor_rect(width, height)
        if self._orientation == "vertical":
            geo = Rect(collapsed.x(), collapsed.y(), collapsed.width(), collapsed.height())
            expanded_geo = compute_expanded_rect(
                geo, self._available_rect(), "vertical", self._dock_edge,
                self._expanded_width, collapsed.height(),
            )
            return QRect(expanded_geo.x, expanded_geo.y, expanded_geo.width, expanded_geo.height)
        return self._anchor_rect(width, self._expanded_height)

    def _stop_animation(self) -> None:
        """Para e descarta com segurança qualquer ``QPropertyAnimation`` ativa.

        Chamado antes de qualquer ``setGeometry()`` direto (fora de
        ``_animate_geometry``) para impedir que a animação assíncrona de 220 ms
        continue sobrescrevendo a geometria durante o arraste com botão direito.

        Incrementa a geração e desconecta o sinal ``finished`` ANTES de parar:
        um callback atrasado de uma animação já substituída (ex.: ``collapse()``
        interrompido por ``apply_settings()``/``expand()``) nunca mais toca em
        ``_content`` nem na geometria.
        """
        self._anim_generation += 1
        anim = self._anim
        self._anim = None
        if anim is None:
            return
        try:
            anim.finished.disconnect()
        except (RuntimeError, TypeError):
            # RuntimeError: objeto C++ já deletado / sem conexões; TypeError: assinatura.
            pass
        try:
            anim.stop()
        except RuntimeError:  # objeto C++ já deletado
            pass

    def _on_geometry_animation_finished(self, generation: int) -> None:
        """``finished`` da animação de geometria, validado por GERAÇÃO.

        Só a geração corrente libera ``self._anim``. ``_expanded`` e a
        visibilidade de ``_content`` são definidos de forma SÍNCRONA em
        ``expand()``/``collapse()``/``_apply_position()`` — este callback nunca
        esconde nem mostra o Log, então um ``finished`` atrasado não consegue
        desfazer um ``apply_settings()``/``expand()``.
        """
        if generation != self._anim_generation:
            return  # animação obsoleta: ignora silenciosamente
        self._anim = None

    def _reset_drag_state(self) -> None:
        """Zera o estado de arraste (nunca deixa a janela travada arrastando)."""
        self._drag_pending = False
        self._dragging = False

    def _collapse_immediately(self, cursor_global: Optional[QPoint] = None) -> None:
        """Colapsa o Log de forma SÍNCRONA (sem a animação assíncrona de 220 ms).

        Usado quando o arraste começa com o Log aberto: para qualquer animação,
        esconde ``_content``, marca ``_expanded = False``, reaplica o layout e
        redimensiona para o tamanho colapsado **mantendo a barra ancorada sob o
        cursor atual**. Em seguida recalcula/clampa ``_drag_offset`` para dentro
        do retângulo colapsado ``(w, h)`` — é isso que elimina o "salto" ao
        colapsar a partir de ``middle_right`` ou ``bottom_*``.
        """
        self._stop_animation()
        self._expanded = False
        self._content.hide()
        self._apply_layout()
        width, height = self._collapsed_size()

        if cursor_global is not None:
            cursor = Point(int(cursor_global.x()), int(cursor_global.y()))
            bounds = self._available_rect()
            top_left = recenter_on_cursor(cursor, width, height, bounds, self._snap_edge)
            self.setGeometry(QRect(top_left.x, top_left.y, width, height))
            offset_x = cursor.x - top_left.x
            offset_y = cursor.y - top_left.y
        else:
            self._apply_position()
            offset_x = self._drag_offset.x()
            offset_y = self._drag_offset.y()

        # Clampa o offset ao retângulo colapsado (o ponto de pega nunca sai da barra).
        self._drag_offset = QPoint(
            max(0, min(int(offset_x), max(0, width - 1))),
            max(0, min(int(offset_y), max(0, height - 1))),
        )

    def _dismiss_close_popup(self) -> None:
        """Fecha e descarta o ``ClosePopup`` atual, se houver (evita leak/grab)."""
        popup = getattr(self, "_close_popup", None)
        self._close_popup = None
        if popup is None:
            return
        try:
            popup.close()
        except RuntimeError:  # objeto C++ já deletado
            return
        try:
            popup.deleteLater()
        except RuntimeError:  # objeto C++ já deletado
            pass

    def _apply_position(self) -> None:
        """Reposiciona a janela respeitando o estado atual (colapsado/expandido).

        Com o Painel de Log aberto (``_expanded is True``) aplica a geometria
        EXPANDIDA recalculada (``_target_rect(True)``) para o modo/orientação
        atuais e mantém ``_content`` visível; colapsado usa o tamanho colapsado.
        Isso elimina o bug do header esmagado quando ``apply_settings()`` roda
        (troca Ilha<->Notch, posição/cor ou OK/Cancelar das Configurações) com o
        Log aberto: nunca mais deixa ``_content`` visível dentro da caixa de 50px.
        """
        self._stop_animation()
        self._content.setVisible(self._expanded)
        self.setGeometry(self._target_rect(self._expanded))

    def _animate_geometry(self, expanded: bool) -> None:
        target = self._target_rect(expanded)
        # Durante o arraste NUNCA anima: a geometria é aplicada diretamente para
        # não competir com o ``setGeometry`` de cada passo do mouse.
        if self._dragging:
            self._stop_animation()
            self.setGeometry(target)
            return
        self._stop_animation()
        generation = self._anim_generation
        anim = QPropertyAnimation(self, b"geometry", self)
        anim.setDuration(220)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(self.geometry())
        anim.setEndValue(target)
        # Callback validado por geração: se ``_stop_animation()`` for chamado
        # antes do fim (``apply_settings()``/``expand()``/arraste), a geração
        # muda e este callback é ignorado — nunca altera ``_content``.
        anim.finished.connect(
            lambda gen=generation: self._on_geometry_animation_finished(gen)
        )
        self._anim = anim
        anim.start()

    def expand(self) -> None:
        self.show()
        self._expanded = True
        self._content.show()
        self._animate_geometry(True)

    def collapse(self) -> None:
        self._expanded = False
        self._content.hide()
        self._animate_geometry(False)

    def toggle_expanded(self) -> None:
        self.collapse() if self._expanded else self.expand()

    def _show_close_popup(self) -> None:
        # Nunca deixa uma instância anterior viva (leak de janelas + conflito de
        # mouse grab no X11): fecha/descarta antes de criar a nova.
        self._dismiss_close_popup()
        self._close_popup = ClosePopup(self)
        self._close_popup.confirmed.connect(self.close_confirmed.emit)
        # Garante que o tamanho já esteja calculado antes de posicionar.
        self._close_popup.adjustSize()
        popup_size = (self._close_popup.width(), self._close_popup.height())
        # Ancora no retângulo GLOBAL da barra e abre sempre para dentro da tela.
        top_left = self.mapToGlobal(QPoint(0, 0))
        anchor = Rect(top_left.x(), top_left.y(), self.width(), self.height())
        position = compute_popup_position(
            anchor,
            popup_size,
            self._available_rect(),
            orientation=self._orientation,
            dock_edge=self._dock_edge,
            gap=8,
        )
        self._close_popup.move(position.x, position.y)
        self._close_popup.show()

    def set_state(self, state: str) -> None:
        self._visualizer.set_state(state)
        active = state in {"listening", "speaking"}
        self._panel.set_active(active)
        self._update_visuals()

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        self._mute_btn.setIcon(self._microphone_icon(muted))
        self._mute_btn.setToolTip("Desmutar microfone" if muted else "Mutar microfone")
        self._mute_btn.setStyleSheet(self._mute_button_style())
        if muted or self._visualizer._state == "muted":
            self._visualizer.set_state("muted" if muted else "idle")

    def _mute_icon_color(self, muted: bool) -> str:
        """Cor do ícone do microfone, com contraste garantido sobre ``primary``.

        Desmutado: acento visível (a secundária quando contrasta; senão o
        fallback WCAG ``foreground``). Mutado: cor de alerta com contraste
        garantido (nunca desaparece em fundo branco).
        """
        if muted:
            return muted_alert_color(self._palette.primary)
        return self._palette.accent_on_primary

    def _mute_button_style(self) -> str:
        """Estilo do botão de mute derivado SEMPRE da paleta atual (sem hardcode)."""
        p = self._palette
        if self._muted:
            muted = muted_alert_color(p.primary)
            return (
                "QPushButton { background:%s; border:1px solid %s; border-radius:15px; } "
                "QPushButton:hover { border-color:%s; }"
                % (p.surface_elevated, muted, muted)
            )
        return (
            "QPushButton { background:transparent; border:1px solid transparent; border-radius:15px; } "
            "QPushButton:hover { background:%s; border-color:%s; }"
            % (p.surface_elevated, p.accent_on_primary)
        )

    def _microphone_icon(self, muted: bool) -> QIcon:
        pixmap = QPixmap(32, 32)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor(self._mute_icon_color(muted)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRect(12, 5, 8, 15), 4, 4)
        painter.drawArc(QRect(8, 10, 16, 15), 180 * 16, 180 * 16)
        painter.drawLine(16, 25, 16, 28)
        painter.drawLine(12, 28, 20, 28)
        if muted:
            painter.drawLine(5, 5, 27, 27)
        painter.end()
        return QIcon(pixmap)

    def set_response(self, text: str) -> None:
        self._append_history("BackseatAI", text)

    def set_input(self, text: str) -> None:
        self._input.setText(text)

    def show_log(self) -> None:
        self._response.clear()
        for who, text in self._history:
            safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
            self._response.append(f"<b style='color:{self._palette.muted_foreground}'>{who}</b><br>{safe}<br>")
        self.expand()

    def _reload_style(self) -> None:
        """Recarrega modo (Ilha/Gota), cores, orientação e posição custom."""
        ui_mode = self.config.get("ui_mode", DEFAULT_UI_MODE)
        if ui_mode not in VALID_UI_MODES:
            ui_mode = DEFAULT_UI_MODE
        self._ui_mode = ui_mode
        self._palette = build_theme_palette(
            self.config.get("island_color_primary", DEFAULT_PRIMARY_COLOR),
            self.config.get("island_color_secondary", DEFAULT_SECONDARY_COLOR),
            ui_mode,
        )
        # Posição livre (arraste) tem prioridade sobre o preset quando válida E
        # alcançável: se o monitor onde ela foi salva não está mais ativo (ou a
        # resolução diminuiu), a posição órfã é descartada e o preset
        # ``island_position`` assume — a barra nunca fica fora da tela.
        self._custom_position = validate_custom_position(self.config.get("island_custom_position"))
        if self._resolved_custom_position() is None:
            self._custom_position = None
        if self._custom_position is not None:
            self._orientation = self._custom_position["orientation"]
            self._snap_edge = self._custom_position.get("dock_edge")
            # No Modo Ilha não há borda encostada (casca sempre arredondada).
            self._dock_edge = self._snap_edge if ui_mode == "drip" else None
        else:
            pos = self._resolved_position()
            self._orientation = orientation_for_position(pos)
            self._dock_edge = dock_edge_for_position(pos, ui_mode)
            self._snap_edge = self._dock_edge

    def _header_on_right(self) -> bool:
        """True quando a coluna da barra fica no lado DIREITO do painel (vertical).

        Cobre os três casos: Notch ``dock_edge == "right"``, Ilha ``middle_right``
        (preset) e a barra ARRASTADA para a metade/borda direita. Decide pela
        posição REAL da barra colapsada via ``_anchor_rect`` — que já resolve o
        preset, a ``island_custom_position`` (arraste) e a colagem de borda do
        Notch. Usado por ``_apply_layout`` e ``_apply_content_padding`` para que o
        Log continue abrindo para DENTRO da tela (espelhamento à esquerda).
        """
        if self._orientation != "vertical":
            return False
        bar = self._anchor_rect(*self._collapsed_size())
        return bar.center().x() > self._available_rect().center_x

    def _apply_layout(self) -> None:
        """Alterna o layout entre linha (horizontal) e coluna (vertical).

        Reaproveita os MESMOS widgets/botões (sem recriar sinais nem estado):
        apenas troca a direção do ``QBoxLayout`` do header e do container, e a
        orientação do ``AudioVisualizerWidget``.
        """
        vertical = self._orientation == "vertical"
        side_direction = QBoxLayout.Direction.RightToLeft if self._header_on_right() else QBoxLayout.Direction.LeftToRight
        self._header_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if vertical else QBoxLayout.Direction.LeftToRight
        )
        # Barra + log: empilhados (horizontal) ou lado a lado (vertical).
        self._panel_layout.setDirection(QBoxLayout.Direction.TopToBottom if not vertical else side_direction)
        self._root_layout.setDirection(QBoxLayout.Direction.TopToBottom if not vertical else side_direction)
        self._visualizer.set_orientation(self._orientation)
        self._center_header(vertical)
        self._apply_panel_padding()
        self._apply_content_padding()

    def _center_header(self, vertical: bool) -> None:
        """Reseta constraints e alinha os 4 widgets no eixo perpendicular.

        - **Horizontal**: remove qualquer trava de largura herdada do vertical e
          aplica ``AlignVCenter`` nos 4 widgets (centro Y = centro do corpo).
          NUNCA deixa ``AlignHCenter`` ativo no horizontal.
        - **Vertical**: remove travas de altura do horizontal, fixa a largura da
          coluna em ``bar_short`` (50 px) e aplica ``AlignHCenter`` nos 4 widgets.
        """
        if vertical:
            self._header_container.setMinimumHeight(0)
            self._header_container.setMaximumHeight(_QWIDGETSIZE_MAX)
            self._header_container.setFixedWidth(self._bar_short)
            alignment = Qt.AlignmentFlag.AlignHCenter
        else:
            self._header_container.setMinimumWidth(0)
            self._header_container.setMaximumWidth(_QWIDGETSIZE_MAX)
            self._header_container.setMinimumHeight(0)
            self._header_container.setMaximumHeight(_QWIDGETSIZE_MAX)
            alignment = Qt.AlignmentFlag.AlignVCenter
        for widget in (self._icon_btn, self._visualizer, self._mute_btn, self._close_btn):
            self._header_layout.setAlignment(widget, alignment)

    def _panel_margins(self) -> tuple[int, int, int, int]:
        """Margens ``(left, top, right, bottom)`` do layout do ``IslandPanel``."""
        if self._orientation == "vertical":
            left = right = 0
            top = bottom = 6
            if self._dock_edge in ("left", "right"):
                top += int(self._flare)
                bottom += int(self._flare)
        else:
            # margem simétrica em X (>= flare) para as orelhas das pontas.
            left = right = max(11, int(self._flare))
            top = bottom = 7
        return left, top, right, bottom

    def _apply_panel_padding(self) -> None:
        """Padding da casca — simétrico por eixo (nunca descentraliza).

        - **Horizontal** (Ilha ou Notch top/bottom): as "orelhas" do ``flare``
          ficam nas PONTAS em X (esquerda/direita), já cobertas pela margem
          simétrica ``left == right`` (>= flare). NÃO somamos flare em Y — isso
          empurrava os widgets para baixo e os descentralizava.
        - **Vertical** (Ilha ou Notch left/right): as "orelhas" ficam nas pontas
          em Y (topo/base); reservamos flare simétrico em Y (``top == bottom``) e
          o X fica simétrico (0, pois a coluna ocupa toda a largura do painel).
        """
        left, top, right, bottom = self._panel_margins()
        self._panel_layout.setContentsMargins(left, top, right, bottom)

    def _apply_content_padding(self) -> None:
        """Recolhe o ``_content`` para DENTRO da curva arredondada do panel.

        No modo vertical o Painel de Log fica ao lado da coluna de 50 px e ocupa
        quase toda a altura do painel; sem inset os 4 cantos do ``_response`` (e a
        barra de rolagem / input) vazam para fora da curva de raio 24 do
        ``IslandPanel``. Reservamos ``_CONTENT_CORNER_INSET`` px no lado EXTERNO e
        no topo/base (descontando o que o próprio ``_panel`` já reserva), e um
        respiro pequeno no lado INTERNO (junto à coluna). O modo horizontal fica
        exatamente como antes (as margens do painel já contêm os cantos).
        """
        if self._orientation != "vertical":
            self._content_layout.setContentsMargins(1, 0, 1, 0)
            return
        _pleft, ptop, _pright, pbottom = self._panel_margins()
        header_on_right = self._header_on_right()
        outer = _CONTENT_CORNER_INSET
        inner = _CONTENT_INNER_GAP
        # Lado interno = junto à coluna de 50 px; lado externo = borda arredondada.
        left = outer if header_on_right else inner
        right = inner if header_on_right else outer
        top = max(0, outer - ptop)
        bottom = max(0, outer - pbottom)
        self._content_layout.setContentsMargins(left, top, right, bottom)

    def _apply_theme_to_widgets(self) -> None:
        """Aplica a paleta em todos os subwidgets (visível em fundo claro ou escuro)."""
        p = self._palette
        # Regenera o ícone do microfone com a paleta ATUAL. Corrige o bug do ícone
        # herdado (claro) que sumia ao trocar para fundo claro/branco em tempo real.
        self._mute_btn.setIcon(self._microphone_icon(bool(getattr(self, "_muted", False))))
        self._mute_btn.setStyleSheet(self._mute_button_style())
        self._response.setStyleSheet(
            "QTextEdit { background:%s; color:%s; border:1px solid %s; border-radius:12px; padding:8px; "
            "selection-background-color:%s; selection-color:%s; } "
            "QScrollBar:vertical { background:%s; width:7px; margin:2px; } "
            "QScrollBar::handle:vertical { background:%s; border-radius:3px; min-height:20px; } "
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical { height:0; }"
            % (p.surface_elevated, p.foreground, p.border_inactive, p.secondary, p.on_secondary,
               p.surface_elevated, p.border_inactive)
        )
        self._input.setStyleSheet(
            "QLineEdit { background:%s; color:%s; border:1px solid %s; border-radius:17px; padding:0 12px; } "
            "QLineEdit:focus { border:1.5px solid %s; }"
            % (p.surface_elevated, p.foreground, p.border_inactive, p.accent_on_primary)
        )
        self._send_button.apply_theme(p)
        self._close_btn.apply_theme(p)
        self._visualizer.apply_theme(p)

    def _update_visuals(self) -> None:
        p = self._palette
        active = getattr(self._visualizer, "_state", "idle") in {"listening", "speaking"}
        # Ícone menor na coluna vertical (50px de largura) para não ser cortado.
        icon_size = 28 if self._orientation == "vertical" else 32
        if self._icon_btn.width() != icon_size:
            self._icon_btn.setFixedSize(icon_size, icon_size)
            self._icon_btn.setIconSize(QSize(icon_size - 6, icon_size - 6))
        icon = load_assistant_icon(self.config.get("custom_icon_path", ""), p.foreground)
        self._icon_btn.setIcon(icon)
        accent = p.accent_on_primary
        # Fundo claro: "pill" sutil atrás do ícone para ele não apagar em branco.
        icon_bg = mix_colors(p.primary, "#000000", 0.12) if relative_luminance(p.primary) > 0.5 else p.surface_elevated
        border_width = 2 if active else 1
        self._icon_btn.setStyleSheet(
            "QPushButton { background:%s; border:%dpx solid %s; border-radius:%dpx; } "
            "QPushButton:hover { background:%s; border-color:%s; }"
            % (icon_bg, border_width, accent, icon_size // 2, mix_colors(icon_bg, accent, 0.25), accent)
        )
        name = self.config.get("assistant_name", "BackseatAI")
        self.setWindowTitle(name)

    def _on_stealth_clicked(self, checked: bool) -> None:
        self._stealth_active = checked
        self.stealth_toggled.emit(checked)

    def apply_settings(self) -> None:
        """Hot-reload sem reiniciar: recarrega modo/cores, aplica tema e reposiciona."""
        # Uma animação em voo continuaria sobrescrevendo a geometria reposicionada.
        self._stop_animation()
        self._reload_style()
        self._panel.set_dock_edge(self._dock_edge)
        self._panel.apply_theme(self._palette)
        self._apply_layout()
        self._apply_theme_to_widgets()
        flags = self.windowFlags()
        if self.config.get("always_on_top", True):
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        # Preserva o Painel de Log aberto AO VIVO: sincroniza a visibilidade de
        # ``_content`` com ``_expanded`` e aplica a geometria COERENTE — expandida
        # recalculada para o novo modo (Ilha/Notch) e orientação (horizontal/
        # vertical), ou colapsada. ``_apply_position`` faz exatamente isso; sem
        # essa coerência, trocar Ilha<->Notch/posição/cor (ou OK/Cancelar) com o
        # Log aberto colapsava a janela para 50px esmagando o header.
        #
        # Roda DEPOIS do ``setWindowFlags`` porque trocar as flags recria a janela
        # nativa e pode reaplicar geometria/visibilidade: a última palavra sobre
        # ``_expanded``, ``_content.isVisible()`` e ``geometry()`` é daqui (e o
        # ``_apply_position`` ainda para qualquer animação de geometria em voo,
        # invalidando o callback ``finished`` dela por geração).
        self._content.setVisible(self._expanded)
        self._apply_position()
        self._update_visuals()
        # Repaint imediato garantido em todos os controles (hot-reload visível).
        for widget in (self._panel, self._visualizer, self._mute_btn, self._close_btn, self._icon_btn):
            widget.update()
        self.show()

    # ------------------------------------------------------------------ #
    # Hit-test e arraste com botão direito (clique rápido = reset)
    # ------------------------------------------------------------------ #
    def is_neutral_drag_target(self, pos) -> bool:
        """Indica se ``pos`` (coords locais) é área neutra para arrastar.

        Percorre ``childAt(pos)`` e sua cadeia de pais: **rejeita** qualquer
        ``QAbstractButton`` (ícone, mute, fechar, enviar), ``QLineEdit`` (campo de
        comando) e ``QTextEdit`` (Log — preserva o menu copiar/colar). **Aceita**
        fundo do ``IslandPanel``, header vazio, espaçamento e o visualizador.
        """
        if hasattr(pos, "toPoint"):
            pos = pos.toPoint()
        widget = self.childAt(pos)
        while widget is not None and widget is not self:
            if isinstance(widget, (QAbstractButton, QLineEdit, QTextEdit)):
                return False
            widget = widget.parentWidget()
        return True

    def _drag_threshold(self) -> int:
        """Distância mínima (px) para distinguir clique rápido de arraste longo."""
        try:
            return max(6, int(QApplication.startDragDistance()))
        except Exception:
            return 6

    def _right_press(self, global_pos: QPoint, local_pos: QPoint) -> bool:
        """Inicia (talvez) um arraste. Retorna ``False`` se o alvo não é neutro."""
        # Fecha um popup de fechar pendente e para a animação ANTES de medir o
        # alvo: qualquer clique com botão direito cancela o estado assíncrono.
        self._dismiss_close_popup()
        self._stop_animation()
        if not self.is_neutral_drag_target(local_pos):
            return False
        self._drag_pending = True
        self._dragging = False
        self._drag_press_global = QPoint(global_pos)
        self._drag_offset = QPoint(local_pos)
        # Cada arraste começa "liberado": o cooldown só atua entre inversões.
        self._last_flip_time = float("-inf")
        return True

    def _flip_cooldown_active(self) -> bool:
        """True enquanto o cooldown anti-flicker estiver ativo (movimento livre)."""
        return (self._clock() - self._last_flip_time) < ORIENTATION_FLIP_COOLDOWN_S

    def _mark_flip(self) -> None:
        """Marca o instante da última troca de orientação/borda (anti-flicker)."""
        self._last_flip_time = self._clock()

    def _right_move(self, global_pos: QPoint) -> bool:
        """Atualiza o movimento; promove clique->arraste ao passar do limiar."""
        if not self._drag_pending:
            return False
        # Durante o arraste a geometria é sagrada: nenhuma animação pode rodar.
        self._stop_animation()
        dx = global_pos.x() - self._drag_press_global.x()
        dy = global_pos.y() - self._drag_press_global.y()
        if not self._dragging and max(abs(dx), abs(dy)) >= self._drag_threshold():
            self._dragging = True
            # Colapsa o Log de forma SÍNCRONA ao começar a arrastar (ergonomia):
            # ``collapse()`` iniciaria uma animação de 220 ms que brigaria com o
            # ``setGeometry`` de cada passo do mouse.
            if self._expanded:
                self._collapse_immediately(global_pos)
        if self._dragging:
            self._perform_drag(global_pos)
        return True

    def _right_release(self) -> bool:
        """Finaliza: arraste longo persiste; clique rápido volta ao preset."""
        if not self._drag_pending:
            return False
        self._stop_animation()
        self._drag_pending = False
        if self._dragging:
            self._dragging = False
            self._persist_custom_position()
            # A posição livre mudou de lado: reavalia o espelhamento da coluna/Log.
            self._apply_layout()
        else:
            self._reset_to_preset()
        return True


    def _perform_drag(self, global_pos: QPoint) -> None:
        """Move/reorienta a barra durante o arraste com botão direito."""
        bounds = self._available_rect()
        cursor = Point(global_pos.x(), global_pos.y())
        if self._ui_mode == "drip":
            self._perform_drip_drag(cursor, bounds)
        else:
            self._perform_island_drag(cursor, bounds)

    def _perform_island_drag(self, cursor: Point, bounds: Rect) -> None:
        """Arraste livre (Modo Ilha) com snap orientado pelo cursor + anti-flicker."""
        self._stop_animation()
        new_edge, orientation = detect_snap_edge_for_cursor(
            cursor, bounds, self._orientation, self._snap_edge
        )
        if orientation != self._orientation:
            if self._flip_cooldown_active():
                # Cooldown ativo: ignora a inversão (a janela continua seguindo o
                # cursor; apenas não gira em rajadas de eventos sintéticos).
                orientation = self._orientation
                new_edge = self._snap_edge
            else:
                new_w, new_h = self._collapsed_size_for(orientation)
                top_left = recenter_on_cursor(cursor, new_w, new_h, bounds, new_edge)
                self._orientation = orientation
                self._snap_edge = new_edge
                self._apply_layout()
                self.setGeometry(QRect(top_left.x, top_left.y, new_w, new_h))
                # Reancora o offset no MESMO passo: o próximo move (+1px) não salta.
                self._drag_offset = QPoint(cursor.x - top_left.x, cursor.y - top_left.y)
                self._mark_flip()
                return
        width, height = self._collapsed_size()
        self._snap_edge = new_edge
        x = max(bounds.left, min(cursor.x - self._drag_offset.x(), bounds.right - width))
        y = max(bounds.top, min(cursor.y - self._drag_offset.y(), bounds.bottom - height))
        self.setGeometry(QRect(x, y, width, height))

    def _perform_drip_drag(self, cursor: Point, bounds: Rect) -> None:
        """Arraste preso à borda (Modo Gota) com troca de canto + anti-flicker."""
        self._stop_animation()
        offset = Point(self._drag_offset.x(), self._drag_offset.y())
        edge = self._dock_edge or self._snap_edge or "top"
        top_left, new_edge, orientation = constrain_drip_drag(
            cursor, offset, bounds, edge, self._bar_long, self._bar_short,
            allow_edge_switch=not self._flip_cooldown_active(),
        )
        switched = new_edge != self._dock_edge
        self._orientation = orientation
        self._snap_edge = new_edge
        self._dock_edge = new_edge
        if switched:
            self._panel.set_dock_edge(self._dock_edge)
            self._apply_layout()
            # Reancora o offset no novo eixo (evita tremor ao trocar de canto).
            self._drag_offset = QPoint(cursor.x - top_left.x, cursor.y - top_left.y)
            self._mark_flip()
        width, height = self._collapsed_size()
        self.setGeometry(QRect(top_left.x, top_left.y, width, height))

    def _persist_custom_position(self) -> None:
        """Grava ``island_custom_position`` (x, y, orientação, borda)."""
        edge = self._dock_edge if self._ui_mode == "drip" else self._snap_edge
        geo = self.geometry()
        payload = make_custom_position(geo.x(), geo.y(), self._orientation, edge)
        self._custom_position = payload
        self.config.set("island_custom_position", payload)
        try:
            self.config.save()
        except Exception as exc:  # nunca derruba a UI por falha de I/O
            print(f"[BackseatAI] Falha ao salvar posição custom da barra: {exc}", flush=True)

    def _reset_to_preset(self) -> None:
        """Clique rápido: volta à posição preset (limpa a posição custom)."""
        self._stop_animation()
        self._custom_position = None
        self.config.set("island_custom_position", None)
        try:
            self.config.save()
        except Exception as exc:  # nunca derruba a UI por falha de I/O
            print(f"[BackseatAI] Falha ao limpar posição custom da barra: {exc}", flush=True)
        self._reload_style()
        self._panel.set_dock_edge(self._dock_edge)
        self._apply_layout()
        self._apply_position()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        try:
            if event.button() == Qt.MouseButton.RightButton:
                if self._right_press(event.globalPosition().toPoint(), event.position().toPoint()):
                    event.accept()
                    return
            super().mousePressEvent(event)
        except Exception:
            # Nunca deixar uma exceção escapar para o C++ do Shiboken (crash).
            traceback.print_exc()
            self._reset_drag_state()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        try:
            if self._drag_pending and (event.buttons() & Qt.MouseButton.RightButton):
                if self._right_move(event.globalPosition().toPoint()):
                    event.accept()
                    return
            super().mouseMoveEvent(event)
        except Exception:
            traceback.print_exc()
            self._reset_drag_state()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        try:
            if event.button() == Qt.MouseButton.RightButton and self._drag_pending:
                self._right_release()
                event.accept()
                return
            super().mouseReleaseEvent(event)
        except Exception:
            traceback.print_exc()
            self._reset_drag_state()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        # Sem menu fantasma do sistema na área neutra; dentro do Log o QTextEdit
        # trata o próprio menu de copiar/colar (nunca chega aqui).
        try:
            if self.is_neutral_drag_target(event.pos()):
                event.accept()
                return
            super().contextMenuEvent(event)
        except Exception:
            traceback.print_exc()
            self._reset_drag_state()
