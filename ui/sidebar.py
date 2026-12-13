from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QSize, QPropertyAnimation, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTextEdit, QVBoxLayout, QWidget,
)

from ui.tray import load_assistant_icon


class AudioVisualizerWidget(QWidget):
    """Visualizador monocromático de onze barras simétricas."""

    def __init__(self, parent=None):
        super().__init__(parent)
        from PySide6.QtCore import QTimer

        self._state = "idle"
        self._level = 0.0
        self._heights = [6.0] * 11
        self._phase = 0
        self._pulse = 0
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._animate)
        self.setFixedSize(104, 30)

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
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width, spacing = 4, 5
        total = 11 * width + 10 * spacing
        start = (self.width() - total) / 2
        cy = self.height() / 2
        painter.setPen(Qt.PenStyle.NoPen)
        for index, height in enumerate(self._heights):
            height = max(3.0, min(self.height() - 2.0, height))
            x = start + index * (width + spacing)
            rect = QRect(int(x), int(cy - height / 2), width, int(height))
            if self._state in {"listening", "speaking"}:
                for halo_width, alpha in ((width + 4, 45), (width + 2, 110)):
                    painter.setBrush(QColor(255, 255, 255, alpha))
                    halo = QRect(
                        int(x - (halo_width - width) / 2),
                        int(cy - height / 2),
                        halo_width,
                        int(height),
                    )
                    painter.drawRoundedRect(halo, halo_width / 2, halo_width / 2)
                color = QColor("#FFFFFF")
            elif self._state == "processing":
                wave = max(0.0, 1.0 - abs(index - self._phase) / 3.0)
                shade = round(228 + 27 * wave)
                color = QColor(shade, shade, min(255, shade + 3))
            elif self._state == "muted":
                color = QColor("#3F3F46")
            else:
                color = QColor("#8A8A96")
            painter.setBrush(color)
            painter.drawRoundedRect(rect, width / 2, width / 2)


class NeonSendButton(QPushButton):
    """Botão circular de envio com ícone e brilho pintados sem efeitos externos."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ready = False
        self._hovered = False
        self.setFixedSize(34, 34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Enviar comando")
        self.setToolTip("Enviar comando")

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
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        bounds = self.rect().adjusted(3, 3, -3, -3)
        if self._ready:
            glow_alpha = 90 if self._hovered else 55
            for inset, alpha in ((-2, glow_alpha), (0, glow_alpha + 35)):
                halo = bounds.adjusted(inset, inset, -inset, -inset)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(255, 255, 255, min(190, alpha)))
                painter.drawEllipse(halo)
            fill = QColor("#D4D4D8") if self.isDown() else QColor("#FFFFFF")
            icon = QColor("#09090B")
            button_bounds = bounds.adjusted(3, 3, -3, -3)
        else:
            fill = QColor("#23232B")
            icon = QColor("#A1A1AA")
            button_bounds = bounds
        painter.setPen(QPen(QColor("#FFFFFF") if self._ready else QColor("#454552"), 1))
        painter.setBrush(fill)
        painter.drawEllipse(button_bounds)

        center_x = self.width() / 2
        center_y = self.height() / 2
        painter.setPen(QPen(icon, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawLine(int(center_x), int(center_y + 5), int(center_x), int(center_y - 5))
        painter.drawLine(int(center_x), int(center_y - 5), int(center_x - 4), int(center_y - 1))
        painter.drawLine(int(center_x), int(center_y - 5), int(center_x + 4), int(center_y - 1))


class CircularCloseButton(QPushButton):
    """Botão circular de fechar com ícone vetorial e estados de alto contraste."""

    DIAMETER = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self.setFixedSize(self.DIAMETER, self.DIAMETER)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Fechar BackseatAI")
        self.setToolTip("Fechar BackseatAI")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: ARG002
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        margin = 3.0
        diameter = max(0.0, min(self.width(), self.height()) - 2.0 * margin)
        radius = diameter / 2.0
        bounds = QRectF(cx - radius, cy - radius, diameter, diameter)
        pressed = self.isDown()
        if pressed:
            fill, border, icon = QColor("#FFFFFF"), QColor("#FFFFFF"), QColor("#09090B")
        elif self._hovered:
            fill, border, icon = QColor("#272730"), QColor("#FFFFFF"), QColor("#FFFFFF")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 95))
            painter.drawEllipse(bounds.adjusted(-1, -1, 1, 1))
        else:
            fill, border, icon = QColor("#1B1B21"), QColor("#2E2E38"), QColor("#A1A1AA")
        painter.setPen(QPen(border, 1))
        painter.setBrush(fill)
        painter.drawEllipse(bounds)

        cross_half = radius * 0.34
        left, right = cx - cross_half, cx + cross_half
        top, bottom = cy - cross_half, cy + cross_half
        painter.setPen(QPen(icon, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(left, top), QPointF(right, bottom))
        painter.drawLine(QPointF(left, bottom), QPointF(right, top))


class IslandPanel(QFrame):
    """Painel com contorno branco e halo pintados no próprio widget."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active = False
        self.setObjectName("island")

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if self._active != active:
            self._active = active
            self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self._active:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 90), 2))
        painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 24, 24)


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
        self._collapsed_width, self._collapsed_height = 270, 50
        self._expanded_height = 330
        self._expanded = False
        self._anim: Optional[QPropertyAnimation] = None
        self._stealth_active = bool(self.config.get("stealth_mode", False))
        self._history: list[tuple[str, str]] = []
        self._build_ui()
        self._apply_position()
        self.apply_settings()

    def _build_ui(self) -> None:
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self._panel = IslandPanel()
        self._panel.setStyleSheet("#island { background:rgba(9,9,11,246); border:1px solid #2C2C34; border-radius:25px; }")
        root.addWidget(self._panel)
        layout = QVBoxLayout(self._panel)
        layout.setContentsMargins(11, 7, 11, 7)
        layout.setSpacing(7)

        header = QHBoxLayout()
        header.setSpacing(8)
        self._icon_btn = QPushButton()
        self._icon_btn.setFixedSize(32, 32)
        self._icon_btn.setIconSize(QSize(22, 22))
        self._icon_btn.setToolTip("Clique para expandir ou recolher o log")
        self._icon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._icon_btn.setStyleSheet("QPushButton { background:#1E1E24; border:1px solid #2B2B33; border-radius:16px; } QPushButton:hover { background:#32323C; }")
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
        layout.addLayout(header)

        self._content = QWidget()
        content_layout = QVBoxLayout(self._content)
        content_layout.setContentsMargins(1, 0, 1, 0)
        content_layout.setSpacing(6)
        self._response = QTextEdit()
        self._response.setReadOnly(True)
        self._response.document().setMaximumBlockCount(240)
        self._response.setMinimumHeight(150)
        self._response.setStyleSheet("QTextEdit { background:#16161A; color:#E4E4E7; border:1px solid #2B2B33; border-radius:10px; padding:8px; selection-background-color:#454552; } QScrollBar:vertical { background:#16161A; width:7px; margin:2px; } QScrollBar::handle:vertical { background:#454552; border-radius:3px; min-height:20px; } QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical { height:0; }")
        content_layout.addWidget(self._response)
        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText("Digite um comando...")
        self._input.setFixedHeight(34)
        self._input.setStyleSheet("QLineEdit { background:#141418; color:#FFFFFF; border:1px solid #2E2E38; border-radius:17px; padding:0 12px; } QLineEdit:focus { border:1.5px solid #FFFFFF; }")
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
        self._response.append(f"<b style='color:#A1A1AA'>{who}</b><br>{text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace(chr(10), '<br>')}<br>")
        self._response.verticalScrollBar().setValue(self._response.verticalScrollBar().maximum())

    def _anchor_rect(self, width: int, height: int) -> QRect:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        screen = (app.screenAt(self.geometry().center()) if app else None) or QGuiApplication.primaryScreen()
        if screen is None:
            return QRect(14, 54, width, height)
        available, full = screen.availableGeometry(), screen.geometry()
        pos = self.POSITION_MIGRATION.get(self.config.get("island_position", self.config.get("sidebar_position", "top_center")), self.config.get("island_position", self.config.get("sidebar_position", "top_center")))
        if pos not in self.POSITIONS:
            pos = "top_center"
        edge = max(0, int(self.config.get("island_edge_margin", 14)))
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
            y = available.top() + (available.height() - self._collapsed_height) // 2
        else:
            y = bottom - height
        if height > self._collapsed_height and pos.startswith("bottom_"):
            y = max(top, bottom - height)
        x = max(available.left(), min(x, available.right() + 1 - width))
        y = max(available.top(), min(y, available.bottom() + 1 - height))
        return QRect(x, y, width, height)

    def _apply_position(self) -> None:
        self.setGeometry(self._anchor_rect(self._collapsed_width, self._collapsed_height))

    def _animate_geometry(self, expanded: bool) -> None:
        target_height = self._expanded_height if expanded else self._collapsed_height
        target = self._anchor_rect(self._collapsed_width, target_height)
        if self._anim is not None:
            self._anim.stop()
        self._anim = QPropertyAnimation(self, b"geometry", self)
        self._anim.setDuration(220)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.setStartValue(self.geometry())
        self._anim.setEndValue(target)
        self._anim.start()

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
        self._close_popup = ClosePopup(self)
        self._close_popup.confirmed.connect(self.close_confirmed.emit)
        point = self.mapToGlobal(QPoint(max(0, self.width() - 230), self.height() + 5))
        self._close_popup.move(point)
        self._close_popup.show()

    def set_state(self, state: str) -> None:
        self._visualizer.set_state(state)
        active = state in {"listening", "speaking"}
        self._panel.set_active(active)
        self._panel.setStyleSheet(
            "#island { background:rgba(9,9,11,246); border:1px solid #FFFFFF; border-radius:25px; }"
            if active else
            "#island { background:rgba(9,9,11,246); border:1px solid #2C2C34; border-radius:25px; }"
        )
        self._update_visuals()

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        self._mute_btn.setIcon(self._microphone_icon(muted))
        self._mute_btn.setToolTip("Desmutar microfone" if muted else "Mutar microfone")
        self._mute_btn.setStyleSheet("QPushButton { color:#71717A; background:#26262E; border:1px solid #2B2B33; border-radius:15px; font-size:16px; }" if muted else "QPushButton { color:#D4D4D8; background:transparent; border:1px solid transparent; border-radius:15px; font-size:16px; } QPushButton:hover { background:#24242B; }")
        if muted or self._visualizer._state == "muted":
            self._visualizer.set_state("muted" if muted else "idle")

    @staticmethod
    def _microphone_icon(muted: bool) -> QIcon:
        pixmap = QPixmap(32, 32)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor("#71717A" if muted else "#D4D4D8"))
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
            self._response.append(f"<b style='color:#A1A1AA'>{who}</b><br>{safe}<br>")
        self.expand()

    def _update_visuals(self) -> None:
        active = getattr(self._visualizer, "_state", "idle") in {"listening", "speaking"}
        icon = load_assistant_icon(self.config.get("custom_icon_path", ""), "#09090B" if active else "#A1A1AA")
        self._icon_btn.setIcon(icon)
        self._icon_btn.setStyleSheet(
            "QPushButton { background:#FFFFFF; border:1px solid #FFFFFF; border-radius:16px; } "
            "QPushButton:hover { background:#FFFFFF; border-color:#FFFFFF; }"
            if active else
            "QPushButton { background:#1E1E24; border:1px solid #2B2B33; border-radius:16px; } "
            "QPushButton:hover { background:#32323C; }"
        )
        name = self.config.get("assistant_name", "BackseatAI")
        self.setWindowTitle(name)

    def _on_stealth_clicked(self, checked: bool) -> None:
        self._stealth_active = checked
        self.stealth_toggled.emit(checked)

    def apply_settings(self) -> None:
        self._apply_position()
        flags = self.windowFlags()
        if self.config.get("always_on_top", True):
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self._update_visuals()
        self.show()