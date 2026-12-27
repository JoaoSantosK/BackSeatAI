"""Testes da v1.3.0 PR#2: modo coluna vertical, snap nas 4 bordas com histerese,
arraste com botão direito (clique rápido = reset) e abertura do Log na vertical.

Cobrem 100% offline (``QT_QPA_PLATFORM=offscreen``):
  - a matemática pura de ``core/geometry.py`` (orientação, snap com histerese,
    recenter, Modo Gota e abertura do Painel de Log);
  - a retrocompatibilidade/persistência de ``island_custom_position``;
  - ``SidebarWindow``/``AudioVisualizerWidget`` no modo coluna vertical;
  - o hit-test e o arraste com botão direito; e a limpeza no ``SettingsDialog``.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QBoxLayout

from core.config_manager import ConfigManager, DEFAULT_CONFIG
from core.geometry import (
    DEFAULT_BAR_LONG,
    DEFAULT_BAR_SHORT,
    EDGE_SNAP_CURSOR_PX,
    ORIENTATION_FLIP_COOLDOWN_S,
    SNAP_THRESHOLD_PX,
    UNSNAP_HYSTERESIS_PX,
    Point,
    Rect,
    compute_expanded_rect,
    compute_popup_position,
    constrain_drip_drag,
    detect_snap_edge,
    detect_snap_edge_for_cursor,
    make_custom_position,
    orientation_for_edge,
    orientation_for_position,
    recenter_on_cursor,
    validate_custom_position,
)
from ui.settings_dialog import SettingsDialog
from ui.sidebar import (
    AudioVisualizerWidget,
    CircularCloseButton,
    IslandPanel,
    NeonSendButton,
    SidebarWindow,
    build_panel_border_path,
    build_panel_path,
)

import main as main_module

APP = QApplication.instance() or QApplication([])

# Config “estilo v1.2.0”: NÃO contém ``island_custom_position``.
V12_CONFIG = {
    "assistant_name": "Ohana",
    "wake_word": "hey jarvis",
    "island_position": "top_center",
    "island_top_margin": 0,
    "island_edge_margin": 14,
    "sidebar_position": "top_center",
    "always_on_top": True,
    "games": {},
    "routines": {"modo foco": []},
}


def _available_rect() -> Rect:
    """Work area da tela atual, como ``geometry.Rect`` (offscreen = 800x800)."""
    avail = QGuiApplication.primaryScreen().availableGeometry()
    return Rect(avail.x(), avail.y(), avail.width(), avail.height())


def _make_config(tmp_dir: str, ui_mode: str = "island", position: str = "top_center"):
    """ConfigManager real (gravável) com modo/posição sobrescritos."""
    cfg = ConfigManager(str(Path(tmp_dir) / "config.json"))
    cfg._config = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg._config["ui_mode"] = ui_mode
    cfg._config["island_position"] = position
    return cfg


def _painted_body_rect(panel, dock_edge):
    """Retângulo do corpo pintado pelo ``IslandPanel`` (mesma lógica do paintEvent)."""
    r = QRectF(panel.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
    if dock_edge == "top":
        r.setTop(0.0)
    elif dock_edge == "bottom":
        r.setBottom(float(panel.height()))
    elif dock_edge == "left":
        r.setLeft(0.0)
    elif dock_edge == "right":
        r.setRight(float(panel.width()))
    return r


def _widget_center_in(panel, widget):
    """Centro geométrico real (float) do ``widget`` em coords do ``panel``."""
    tl = widget.mapTo(panel, QPoint(0, 0))
    return (tl.x() + widget.width() / 2.0, tl.y() + widget.height() / 2.0)


_CONTROL_NAMES = ("_icon_btn", "_visualizer", "_mute_btn", "_close_btn")


def _panel_path(sidebar):
    """``QPainterPath`` do ``IslandPanel`` no estado atual (mesma lógica do paint)."""
    panel = sidebar._panel
    rect = QRectF(panel.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
    dock = sidebar._dock_edge
    if dock == "top":
        rect.setTop(0.0)
    elif dock == "bottom":
        rect.setBottom(float(panel.height()))
    elif dock == "left":
        rect.setLeft(0.0)
    elif dock == "right":
        rect.setRight(float(panel.width()))
    return build_panel_path(rect, dock, panel._radius, panel._flare)


def _corner_points_in_panel(panel, widget, radius):
    """Pontos críticos do ``widget`` (cantos retos + 45 graus + meio das arestas).

    Retornados em coordenadas do ``panel`` para checar contenção no
    ``build_panel_path`` (prova de zero vazamento pela curva arredondada).
    """
    tl = widget.mapTo(panel, QPoint(0, 0))
    w, h = widget.width(), widget.height()
    offset = radius * (1.0 - 0.70710678)
    points = []
    for cx, cy, sx, sy in ((0, 0, 1, 1), (w, 0, -1, 1), (0, h, 1, -1), (w, h, -1, -1)):
        points.append(QPointF(tl.x() + cx, tl.y() + cy))                       # canto reto
        points.append(QPointF(tl.x() + cx - sx * offset, tl.y() + cy - sy * offset))  # 45 graus
    points += [
        QPointF(tl.x() + w / 2.0, tl.y()),
        QPointF(tl.x() + w / 2.0, tl.y() + h),
        QPointF(tl.x(), tl.y() + h / 2.0),
        QPointF(tl.x() + w, tl.y() + h / 2.0),
    ]
    return points



class GeometryOrientationTests(unittest.TestCase):
    """``orientation_for_position`` / ``orientation_for_edge``."""

    def test_orientation_for_position(self):
        for pos in ("middle_left", "middle_right"):
            self.assertEqual(orientation_for_position(pos), "vertical", pos)
        for pos in ("top_left", "top_center", "top_right", "bottom_left", "bottom_right"):
            self.assertEqual(orientation_for_position(pos), "horizontal", pos)
        self.assertEqual(orientation_for_position("weird"), "horizontal")

    def test_orientation_for_edge(self):
        self.assertEqual(orientation_for_edge("left"), "vertical")
        self.assertEqual(orientation_for_edge("right"), "vertical")
        self.assertEqual(orientation_for_edge("top"), "horizontal")
        self.assertEqual(orientation_for_edge("bottom"), "horizontal")
        self.assertEqual(orientation_for_edge(None), "horizontal")


class SnapEdgeTests(unittest.TestCase):
    """``detect_snap_edge`` nas 4 bordas + histerese anti-flicker."""

    def setUp(self):
        self.bounds = Rect(0, 0, 1000, 700)

    def test_horizontal_to_vertical_on_left_and_right(self):
        left = Rect(5, 300, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        self.assertEqual(detect_snap_edge(left, self.bounds, "horizontal"), ("left", "vertical"))
        right = Rect(1000 - 5 - DEFAULT_BAR_LONG, 300, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        self.assertEqual(detect_snap_edge(right, self.bounds, "horizontal"), ("right", "vertical"))

    def test_vertical_to_horizontal_on_top_and_bottom(self):
        top = Rect(400, 4, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        self.assertEqual(detect_snap_edge(top, self.bounds, "vertical"), ("top", "horizontal"))
        bottom = Rect(400, 700 - 4 - DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        self.assertEqual(detect_snap_edge(bottom, self.bounds, "vertical"), ("bottom", "horizontal"))

    def test_far_from_every_edge_keeps_orientation_and_clears_lock(self):
        mid_h = Rect(400, 300, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        self.assertEqual(detect_snap_edge(mid_h, self.bounds, "horizontal", "top"), (None, "horizontal"))
        mid_v = Rect(400, 300, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        self.assertEqual(detect_snap_edge(mid_v, self.bounds, "vertical", "left"), (None, "vertical"))

    def test_hysteresis_prevents_flip_loop_at_corner(self):
        # Barra vertical colada à esquerda E perto do topo: oscilar perto da
        # lateral NÃO pode gerar flip para horizontal em loop.
        for x in (0, 10, 3, 30, 8, 45, 1):
            bar = Rect(x, 6, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
            self.assertEqual(
                detect_snap_edge(bar, self.bounds, "vertical", "left"), ("left", "vertical"), f"x={x}"
            )

    def test_hysteresis_releases_after_moving_away_from_side(self):
        bar = Rect(20 + UNSNAP_HYSTERESIS_PX, 4, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        self.assertEqual(detect_snap_edge(bar, self.bounds, "vertical", "left"), ("top", "horizontal"))

    def test_horizontal_locked_top_stays_until_moving_away(self):
        glued = Rect(400, 0, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        self.assertEqual(detect_snap_edge(glued, self.bounds, "horizontal", "top"), ("top", "horizontal"))
        moving = Rect(4, 300, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        self.assertEqual(detect_snap_edge(moving, self.bounds, "horizontal", "top"), ("left", "vertical"))

    def test_threshold_constant_is_small(self):
        self.assertLessEqual(SNAP_THRESHOLD_PX, 32)
        self.assertGreater(UNSNAP_HYSTERESIS_PX, SNAP_THRESHOLD_PX)


class SnapEdgeForCursorTests(unittest.TestCase):
    """``detect_snap_edge_for_cursor``: zona estrita + canto + histerese."""

    def setUp(self):
        self.bounds = Rect(0, 0, 1000, 700)

    def test_does_not_trigger_while_cursor_far_from_side(self):
        # Cursor 60-150 px da borda: NÃO vira vertical (mesmo com a caixa perto).
        for x in (60, 100, 150):
            self.assertEqual(
                detect_snap_edge_for_cursor(Point(x, 350), self.bounds, "horizontal", None),
                (None, "horizontal"),
                f"x={x}",
            )

    def test_triggers_only_within_edge_cursor_px(self):
        self.assertEqual(
            detect_snap_edge_for_cursor(Point(EDGE_SNAP_CURSOR_PX, 350), self.bounds, "horizontal"),
            ("left", "vertical"),
        )
        self.assertEqual(
            detect_snap_edge_for_cursor(Point(1000 - EDGE_SNAP_CURSOR_PX, 350), self.bounds, "horizontal"),
            ("right", "vertical"),
        )
        self.assertEqual(
            detect_snap_edge_for_cursor(Point(500, EDGE_SNAP_CURSOR_PX), self.bounds, "vertical", "left"),
            ("top", "horizontal"),
        )
        self.assertEqual(
            detect_snap_edge_for_cursor(Point(500, 700 - EDGE_SNAP_CURSOR_PX), self.bounds, "vertical", "left"),
            ("bottom", "horizontal"),
        )

    def test_corner_keeps_current_orientation(self):
        corner = Point(EDGE_SNAP_CURSOR_PX, EDGE_SNAP_CURSOR_PX)
        self.assertEqual(detect_snap_edge_for_cursor(corner, self.bounds, "horizontal", "top"),
                         ("top", "horizontal"))
        self.assertEqual(detect_snap_edge_for_cursor(corner, self.bounds, "vertical", "left"),
                         ("left", "vertical"))
        bottom_right = Point(1000 - EDGE_SNAP_CURSOR_PX, 700 - EDGE_SNAP_CURSOR_PX)
        self.assertEqual(detect_snap_edge_for_cursor(bottom_right, self.bounds, "vertical", "right"),
                         ("right", "vertical"))

    def test_hysteresis_requires_moving_away_from_locked_side(self):
        # Vertical travado à esquerda: perto do topo MAS ainda dentro da histerese
        # da lateral -> mantém vertical.
        within = Point(UNSNAP_HYSTERESIS_PX, EDGE_SNAP_CURSOR_PX)
        self.assertEqual(detect_snap_edge_for_cursor(within, self.bounds, "vertical", "left"),
                         ("left", "vertical"))
        # Afastado o suficiente da lateral e perto do topo -> volta a horizontal.
        away = Point(UNSNAP_HYSTERESIS_PX + 40, EDGE_SNAP_CURSOR_PX)
        self.assertEqual(detect_snap_edge_for_cursor(away, self.bounds, "vertical", "left"),
                         ("top", "horizontal"))

    def test_free_mid_screen_keeps_orientation(self):
        self.assertEqual(detect_snap_edge_for_cursor(Point(500, 350), self.bounds, "horizontal", "top"),
                         (None, "horizontal"))
        self.assertEqual(detect_snap_edge_for_cursor(Point(500, 350), self.bounds, "vertical", "left"),
                         (None, "vertical"))




class RecenterTests(unittest.TestCase):
    """``recenter_on_cursor`` mantém a barra ancorada/colada sem saltos."""

    def setUp(self):
        self.bounds = Rect(0, 0, 1000, 700)

    def test_recenter_glues_to_locked_edge_and_follows_cursor(self):
        top_left = recenter_on_cursor(Point(10, 350), 50, 270, self.bounds, "left")
        self.assertEqual(top_left.x, 0)
        self.assertEqual(top_left.y, 350 - 135)
        down = recenter_on_cursor(Point(300, 800), 270, 50, self.bounds, "top")
        self.assertEqual(down.y, 0)
        self.assertEqual(down.x, 300 - 135)

    def test_recenter_clamps_inside_bounds(self):
        self.assertEqual(recenter_on_cursor(Point(0, 0), 50, 270, self.bounds, "left"), Point(0, 0))
        point = recenter_on_cursor(Point(10000, 10000), 50, 270, self.bounds, "left")
        self.assertEqual(point.x, 0)
        self.assertEqual(point.y, 700 - 270)


class DripDragTests(unittest.TestCase):
    """``constrain_drip_drag``: sempre colado à borda e transição de canto."""

    def setUp(self):
        self.bounds = Rect(0, 0, 1000, 700)
        self.offset = Point(20, 15)

    def test_top_and_bottom_are_glued_during_drag(self):
        top_point, top_edge, top_orient = constrain_drip_drag(Point(500, 40), self.offset, self.bounds, "top")
        self.assertEqual((top_edge, top_orient), ("top", "horizontal"))
        self.assertEqual(top_point.y, self.bounds.top)
        bottom_point, bottom_edge, _ = constrain_drip_drag(Point(500, 690), self.offset, self.bounds, "bottom")
        self.assertEqual(bottom_edge, "bottom")
        self.assertEqual(bottom_point.y, self.bounds.bottom - DEFAULT_BAR_SHORT + 1)

    def test_left_and_right_are_glued_during_drag(self):
        left_point, left_edge, left_orient = constrain_drip_drag(Point(30, 400), self.offset, self.bounds, "left")
        self.assertEqual((left_edge, left_orient), ("left", "vertical"))
        self.assertEqual(left_point.x, self.bounds.left)
        right_point, right_edge, _ = constrain_drip_drag(Point(980, 400), self.offset, self.bounds, "right")
        self.assertEqual(right_edge, "right")
        self.assertEqual(right_point.x, self.bounds.right - DEFAULT_BAR_SHORT + 1)

    def test_corner_top_to_left_vertical(self):
        # Cursor no canto superior esquerdo, já afastado da borda do topo.
        point, edge, orientation = constrain_drip_drag(Point(10, 120), Point(10, 10), self.bounds, "top")
        self.assertEqual((edge, orientation), ("left", "vertical"))
        self.assertEqual(point.x, self.bounds.left)

    def test_corner_left_to_bottom_horizontal(self):
        point, edge, orientation = constrain_drip_drag(Point(120, 690), Point(10, 10), self.bounds, "left")
        self.assertEqual((edge, orientation), ("bottom", "horizontal"))
        self.assertEqual(point.y, self.bounds.bottom - DEFAULT_BAR_SHORT + 1)



class ExpandedRectTests(unittest.TestCase):
    """``compute_expanded_rect`` abre o Log para dentro da tela, sempre contido."""

    def setUp(self):
        self.bounds = Rect(0, 0, 1000, 700)

    def _contained(self, rect: Rect) -> bool:
        return (
            rect.left >= self.bounds.left and rect.top >= self.bounds.top
            and rect.right <= self.bounds.right and rect.bottom <= self.bounds.bottom
        )

    def test_vertical_left_expands_right(self):
        collapsed = Rect(0, 215, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        expanded = compute_expanded_rect(collapsed, self.bounds, "vertical", "left", 300, collapsed.height)
        self.assertEqual(expanded.left, collapsed.left)  # borda esquerda fixa
        self.assertGreater(expanded.width, collapsed.width)  # abriu para a direita
        self.assertTrue(self._contained(expanded))

    def test_vertical_right_expands_left(self):
        collapsed = Rect(1000 - DEFAULT_BAR_SHORT, 215, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        expanded = compute_expanded_rect(collapsed, self.bounds, "vertical", "right", 300, collapsed.height)
        self.assertEqual(expanded.right, collapsed.right)  # borda direita fixa
        self.assertLess(expanded.left, collapsed.left)  # abriu para a esquerda
        self.assertTrue(self._contained(expanded))

    def test_horizontal_top_expands_down(self):
        collapsed = Rect(300, 0, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        expanded = compute_expanded_rect(collapsed, self.bounds, "horizontal", "top", collapsed.width, 280)
        self.assertEqual(expanded.top, collapsed.top)  # topo fixo
        self.assertGreater(expanded.bottom, collapsed.bottom)  # abriu para baixo
        self.assertTrue(self._contained(expanded))

    def test_horizontal_bottom_expands_up(self):
        collapsed = Rect(300, 700 - DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG, DEFAULT_BAR_SHORT)
        expanded = compute_expanded_rect(collapsed, self.bounds, "horizontal", "bottom", collapsed.width, 280)
        self.assertEqual(expanded.bottom, collapsed.bottom)  # base fixa
        self.assertLess(expanded.top, collapsed.top)  # abriu para cima
        self.assertTrue(self._contained(expanded))

    def test_expanded_never_exceeds_bounds_even_if_panel_is_huge(self):
        collapsed = Rect(5, 5, DEFAULT_BAR_SHORT, DEFAULT_BAR_LONG)
        expanded = compute_expanded_rect(collapsed, self.bounds, "vertical", "left", 5000, 5000)
        self.assertLessEqual(expanded.width, self.bounds.width)
        self.assertLessEqual(expanded.height, self.bounds.height)
        self.assertTrue(self._contained(expanded))


class CustomPositionModuleTests(unittest.TestCase):
    """Validadores puros de ``island_custom_position``."""

    def test_make_and_validate_roundtrip(self):
        payload = make_custom_position(120, 340, "vertical", "left")
        self.assertEqual(payload, {"x": 120, "y": 340, "orientation": "vertical", "dock_edge": "left"})
        self.assertEqual(validate_custom_position(payload), payload)

    def test_validate_rejects_garbage(self):
        for bad in (None, 5, "x", [], {"y": 1, "orientation": "vertical"},
                    {"x": 1, "orientation": "vertical"}, {"x": 1, "y": 2},
                    {"x": 1.5, "y": 2, "orientation": "vertical"},
                    {"x": True, "y": 2, "orientation": "vertical"},
                    {"x": 1, "y": 2, "orientation": "diagonal"}):
            self.assertIsNone(validate_custom_position(bad), repr(bad))

    def test_invalid_dock_edge_is_coerced_to_none(self):
        payload = validate_custom_position({"x": 1, "y": 2, "orientation": "horizontal", "dock_edge": "diagonal"})
        self.assertEqual(payload, {"x": 1, "y": 2, "orientation": "horizontal", "dock_edge": None})


class ConfigCustomPositionTests(unittest.TestCase):
    """Retrocompatibilidade e persistência em ``ConfigManager``."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "config.json")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, data) -> None:
        Path(self.path).write_text(json.dumps(data), encoding="utf-8")

    def test_default_config_has_custom_position_key(self):
        self.assertIn("island_custom_position", DEFAULT_CONFIG)
        self.assertIsNone(DEFAULT_CONFIG["island_custom_position"])

    def test_v120_config_defaults_custom_position_to_none(self):
        self._write(V12_CONFIG)
        cfg = ConfigManager(self.path)
        self.assertIsNone(cfg.get("island_custom_position"))

    def test_valid_custom_position_roundtrips(self):
        data = dict(V12_CONFIG)
        data["island_custom_position"] = {"x": 42, "y": 99, "orientation": "vertical", "dock_edge": "left"}
        self._write(data)
        cfg = ConfigManager(self.path)
        self.assertEqual(
            cfg.get("island_custom_position"),
            {"x": 42, "y": 99, "orientation": "vertical", "dock_edge": "left"},
        )

    def test_corrupted_custom_position_falls_back_to_none(self):
        for bad in ({"x": "nope", "y": 1, "orientation": "vertical"},
                    {"orientation": "vertical"},
                    {"x": 1, "y": 2, "orientation": 3},
                    "totally-wrong"):
            data = dict(V12_CONFIG)
            data["island_custom_position"] = bad
            self._write(data)
            cfg = ConfigManager(self.path)
            self.assertIsNone(cfg.get("island_custom_position"), repr(bad))



class SidebarVerticalModeUITests(unittest.TestCase):
    """``SidebarWindow``/``AudioVisualizerWidget`` em modo coluna (offscreen)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _sidebar(self, ui_mode="island", position="top_center"):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        return cfg, sidebar

    def test_middle_positions_use_vertical_column(self):
        for position in ("middle_left", "middle_right"):
            _cfg, sidebar = self._sidebar("island", position)
            try:
                self.assertEqual(sidebar._orientation, "vertical", position)
                self.assertGreater(sidebar.height(), sidebar.width(), position)
                self.assertEqual(sidebar._header_layout.direction(), QBoxLayout.Direction.TopToBottom)
                self.assertIsInstance(sidebar._visualizer, AudioVisualizerWidget)
                self.assertEqual(sidebar._visualizer._orientation, "vertical")
                self.assertGreater(sidebar._visualizer.height(), sidebar._visualizer.width())
                # Pintar nas duas orientações sem exceções.
                sidebar._visualizer.set_state("listening")
                self.assertFalse(sidebar._visualizer.grab().isNull())
                sidebar._visualizer.set_state("idle")
                self.assertFalse(sidebar.grab().isNull())
            finally:
                sidebar.close()

    def test_visualizer_set_orientation_resizes(self):
        viz = AudioVisualizerWidget()
        viz.set_orientation("vertical")
        self.assertEqual((viz.width(), viz.height()), (30, 104))
        viz.set_orientation("horizontal")
        self.assertEqual((viz.width(), viz.height()), (104, 30))

    def test_expand_log_vertical_stays_inside_screen(self):
        avail = _available_rect()
        for position in ("middle_left", "middle_right"):
            _cfg, sidebar = self._sidebar("island", position)
            try:
                target = sidebar._target_rect(True)
                self.assertGreaterEqual(target.left(), avail.left, position)
                self.assertGreaterEqual(target.top(), avail.top, position)
                self.assertLessEqual(target.right(), avail.right, position)
                self.assertLessEqual(target.bottom(), avail.bottom, position)
                sidebar.show_log()
                APP.processEvents()
                self.assertTrue(sidebar._content.isVisible())
                sidebar._anim.stop()
                sidebar.setGeometry(target)
                geo = sidebar.geometry()
                self.assertGreaterEqual(geo.left(), avail.left)
                self.assertLessEqual(geo.right(), avail.right)
                self.assertLessEqual(geo.bottom(), avail.bottom)
            finally:
                sidebar.close()

    def test_switching_back_to_horizontal_restores_row_layout(self):
        cfg, sidebar = self._sidebar("island", "middle_left")
        try:
            self.assertEqual(sidebar._orientation, "vertical")
            cfg.set("island_position", "top_center")
            sidebar.apply_settings()
            self.assertEqual(sidebar._orientation, "horizontal")
            self.assertLess(sidebar.height(), sidebar.width())
            self.assertEqual(sidebar._header_layout.direction(), QBoxLayout.Direction.LeftToRight)
            self.assertEqual(sidebar._visualizer._orientation, "horizontal")
        finally:
            sidebar.close()

    def test_vertical_notch_icons_are_centered(self):
        """No Modo Vertical Notch (left/right) os 4 widgets ficam centrados em X."""
        for ui_mode, position in (("drip", "middle_left"), ("drip", "middle_right"),
                                   ("island", "middle_left"), ("island", "middle_right")):
            _cfg, sidebar = self._sidebar(ui_mode, position)
            try:
                panel = sidebar._panel
                panel_center_x = panel.rect().center().x()
                for name in ("_icon_btn", "_visualizer", "_mute_btn", "_close_btn"):
                    widget = getattr(sidebar, name)
                    center = widget.mapTo(panel, widget.rect().center())
                    self.assertLessEqual(
                        abs(center.x() - panel_center_x), 1,
                        f"{ui_mode}/{position} {name} off-center: {center.x()} vs {panel_center_x}",
                    )
            finally:
                sidebar.close()

    def test_vertical_notch_margins_are_symmetric(self):
        """No notch vertical as margens Y (topo/base, onde ficam as orelhas) são iguais."""
        for position in ("middle_left", "middle_right"):
            _cfg, sidebar = self._sidebar("drip", position)
            try:
                panel = sidebar._panel
                first = sidebar._icon_btn.mapTo(panel, sidebar._icon_btn.rect().topLeft())
                last = sidebar._close_btn.mapTo(panel, sidebar._close_btn.rect().bottomLeft())
                top_gap = first.y()
                bottom_gap = panel.height() - last.y()
                self.assertLessEqual(abs(top_gap - bottom_gap), 1, f"{position}: {top_gap} vs {bottom_gap}")
                # E o primeiro/último botão não colam nas curvas do notch (>= flare).
                self.assertGreaterEqual(top_gap, int(sidebar._flare))
                self.assertGreaterEqual(bottom_gap, int(sidebar._flare))
            finally:
                sidebar.close()




class RightClickDragUITests(unittest.TestCase):
    """Hit-test, arraste longo e clique rápido de reset (offscreen)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _sidebar(self, ui_mode="island", position="top_center", custom=None):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        if custom is not None:
            cfg._config["island_custom_position"] = custom
            cfg.save()
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        return cfg, sidebar

    def _neutral_local(self, sidebar):
        for cand in (QPoint(sidebar.width() // 2, sidebar.height() // 2),
                     QPoint(sidebar.width() - 8, sidebar.height() - 8),
                     QPoint(8, sidebar.height() - 8),
                     QPoint(sidebar.width() - 8, 8)):
            if sidebar.is_neutral_drag_target(cand):
                return cand
        raise AssertionError("nenhum ponto neutro encontrado para arraste")

    def test_hit_test_protects_buttons(self):
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            for button in (sidebar._icon_btn, sidebar._mute_btn, sidebar._close_btn):
                local = button.mapTo(sidebar, button.rect().center())
                self.assertFalse(sidebar.is_neutral_drag_target(local))
                self.assertFalse(sidebar._right_press(button.mapToGlobal(button.rect().center()), local))
                self.assertFalse(sidebar._drag_pending)
                self.assertFalse(sidebar._right_release())
            self.assertTrue(sidebar.is_neutral_drag_target(self._neutral_local(sidebar)))
        finally:
            sidebar.close()

    def test_long_drag_island_saves_and_snaps(self):
        cfg, sidebar = self._sidebar("island", "top_center")
        try:
            avail = _available_rect()
            # --- Arraste 1: cursor encosta na lateral esquerda -> coluna vertical ---
            local = self._neutral_local(sidebar)
            self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
            sidebar._right_move(QPoint(avail.left + 8, 300))
            self.assertTrue(sidebar._dragging)
            self.assertEqual(sidebar._orientation, "vertical")
            self.assertEqual(sidebar.geometry().x(), avail.left)
            sidebar._right_release()
            saved = cfg.get("island_custom_position")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["orientation"], "vertical")
            self.assertEqual(saved["dock_edge"], "left")
            # --- Arraste 2 (novo press): cursor no topo e afastado da lateral ---
            local = self._neutral_local(sidebar)
            self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
            sidebar._right_move(QPoint(300, avail.top + 8))
            self.assertEqual(sidebar._orientation, "horizontal")
            sidebar._right_release()
            self.assertEqual(cfg.get("island_custom_position")["orientation"], "horizontal")
        finally:
            sidebar.close()

    def test_island_does_not_grow_vertical_while_cursor_far_from_side(self):
        """Não dispara cedo: ponta da barra na borda, cursor ainda longe (>18px)."""
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            avail = _available_rect()
            local = self._neutral_local(sidebar)
            sidebar._right_press(sidebar.mapToGlobal(local), local)
            offset_x = sidebar._drag_offset.x()
            for cursor_x in (offset_x, offset_x - 40, offset_x + 15):
                if cursor_x - avail.left <= EDGE_SNAP_CURSOR_PX:
                    continue  # cursor realmente perto da borda: outro cenário
                sidebar._right_move(QPoint(cursor_x, 320))
                tip = sidebar.geometry().x()
                self.assertLessEqual(tip - avail.left, SNAP_THRESHOLD_PX, f"cursor_x={cursor_x}")
                self.assertGreater(cursor_x - avail.left, EDGE_SNAP_CURSOR_PX)
                self.assertEqual(sidebar._orientation, "horizontal", f"cursor_x={cursor_x}")
            sidebar._right_release()
        finally:
            sidebar.close()

    def test_island_flips_vertical_once_when_cursor_near_edge(self):
        """Entrar na lateral + oscilar no canto: no máximo 1 troca de orientação."""
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            avail = _available_rect()
            local = self._neutral_local(sidebar)
            sidebar._right_press(sidebar.mapToGlobal(local), local)
            previous = sidebar._orientation
            changes = 0
            # Passo 1: entra na lateral esquerda (longe do canto) -> vira vertical.
            sidebar._right_move(QPoint(avail.left + 12, 300))
            if sidebar._orientation != previous:
                changes += 1
                previous = sidebar._orientation
            self.assertEqual(sidebar._orientation, "vertical")
            # Passos 2..21: oscila +/- alguns px perto da borda e do canto sup-esq.
            for step in range(20):
                cursor_x = avail.left + max(2, 12 + (step % 6) - 3)  # ~9..14 px
                cursor_y = 8 + (step % 4) * 4                        # 8..20 px (canto)
                sidebar._right_move(QPoint(cursor_x, cursor_y))
                if sidebar._orientation != previous:
                    changes += 1
                    previous = sidebar._orientation
            self.assertEqual(changes, 1, "esperava exatamente 1 troca (sem flicker)")
            sidebar._right_release()
        finally:
            sidebar.close()

    def test_drag_offset_stays_consistent_after_rotation(self):
        """Após girar, mouse +1px mantém estabilidade (sem salto > 2px)."""
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            avail = _available_rect()
            local = self._neutral_local(sidebar)
            sidebar._right_press(sidebar.mapToGlobal(local), local)
            sidebar._right_move(QPoint(avail.left + 8, 300))
            self.assertEqual(sidebar._orientation, "vertical")
            before = sidebar.geometry()
            size_before = (before.width(), before.height())
            sidebar._right_move(QPoint(avail.left + 9, 301))
            after = sidebar.geometry()
            self.assertEqual(sidebar._orientation, "vertical")
            self.assertEqual((after.width(), after.height()), size_before)
            self.assertLessEqual(abs(after.x() - before.x()), 2)
            self.assertLessEqual(abs(after.y() - before.y()), 2)
            sidebar._right_release()
        finally:
            sidebar.close()

    def test_long_drag_drip_stays_glued_and_switches_border(self):
        cfg, sidebar = self._sidebar("drip", "top_center")
        clock = {"t": 1000.0}
        sidebar._clock = lambda: clock["t"]
        try:
            avail = _available_rect()
            self.assertEqual(sidebar._dock_edge, "top")
            local = self._neutral_local(sidebar)
            self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
            # Desliza no topo (longe dos cantos): continua colada no topo.
            sidebar._right_move(QPoint(600, avail.top))
            self.assertTrue(sidebar._dragging)
            self.assertEqual(sidebar.geometry().y(), avail.top)
            self.assertEqual(sidebar._orientation, "horizontal")
            # Canto esquerdo: transita para a lateral esquerda (vertical).
            clock["t"] += 1.0
            sidebar._right_move(QPoint(avail.left + 5, 300))
            self.assertEqual(sidebar._dock_edge, "left")
            self.assertEqual(sidebar._orientation, "vertical")
            self.assertEqual(sidebar.geometry().x(), avail.left)
            # Base: transita para a borda inferior (horizontal), sem descolar.
            clock["t"] += 1.0
            sidebar._right_move(QPoint(300, avail.bottom - 5))
            self.assertEqual(sidebar._dock_edge, "bottom")
            self.assertEqual(sidebar._orientation, "horizontal")
            self.assertEqual(sidebar.geometry().y(), avail.bottom - DEFAULT_BAR_SHORT + 1)
            sidebar._right_release()
            self.assertEqual(cfg.get("island_custom_position")["dock_edge"], "bottom")
        finally:
            sidebar.close()

    def test_orientation_flip_cooldown_blocks_rapid_reflips(self):
        """Cooldown: inversões em rajada (< 0.22s) são ignoradas."""
        _cfg, sidebar = self._sidebar("island", "top_center")
        clock = {"t": 500.0}
        sidebar._clock = lambda: clock["t"]
        try:
            avail = _available_rect()
            self.assertGreater(ORIENTATION_FLIP_COOLDOWN_S, 0.0)
            local = self._neutral_local(sidebar)
            sidebar._right_press(sidebar.mapToGlobal(local), local)
            sidebar._right_move(QPoint(avail.left + 8, 300))  # gira p/ vertical (1ª)
            self.assertEqual(sidebar._orientation, "vertical")
            # Tenta voltar a horizontal 0.02s depois (ainda no cooldown) -> bloqueado.
            clock["t"] += 0.02
            sidebar._right_move(QPoint(400, avail.top + 8))
            self.assertEqual(sidebar._orientation, "vertical")
            # Depois do cooldown a inversão é permitida.
            clock["t"] += ORIENTATION_FLIP_COOLDOWN_S + 0.01
            sidebar._right_move(QPoint(400, avail.top + 8))
            self.assertEqual(sidebar._orientation, "horizontal")
            sidebar._right_release()
        finally:
            sidebar.close()

    def test_quick_right_click_resets_to_preset(self):
        custom = {"x": 100, "y": 100, "orientation": "vertical", "dock_edge": "left"}
        cfg, sidebar = self._sidebar("island", "top_center", custom=custom)
        try:
            self.assertEqual(sidebar._orientation, "vertical")
            local = self._neutral_local(sidebar)
            self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
            sidebar._right_release()  # sem mover = clique rápido
            self.assertIsNone(cfg.get("island_custom_position"))
            self.assertEqual(sidebar._orientation, "horizontal")
            self.assertEqual(sidebar.geometry(), sidebar._anchor_rect(*sidebar._collapsed_size()))
        finally:
            sidebar.close()



class SettingsDialogCustomPositionTests(unittest.TestCase):
    """Aba Estilo: presets/restaurar limpam a posição; Cancelar preserva."""

    def _dialog(self, cfg):
        return SettingsDialog(cfg, object())

    def test_selecting_position_clears_custom_position(self):
        cfg = ConfigManager("/dev/null/backseatai-vscene.json")
        cfg._config = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg._config["island_custom_position"] = {"x": 10, "y": 20, "orientation": "horizontal", "dock_edge": None}
        dlg = self._dialog(cfg)
        try:
            dlg._set_pos("middle_left")
            self.assertIsNone(cfg.get("island_custom_position"))
        finally:
            dlg.close()

    def test_restore_default_style_clears_custom_position(self):
        cfg = ConfigManager("/dev/null/backseatai-vscene.json")
        cfg._config = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg._config["island_custom_position"] = {"x": 1, "y": 2, "orientation": "vertical", "dock_edge": "left"}
        dlg = self._dialog(cfg)
        try:
            dlg._restore_default_style()
            self.assertIsNone(cfg.get("island_custom_position"))
        finally:
            dlg.close()

    def test_cancel_preserves_previous_custom_position_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "config.json")
            original = {"x": 55, "y": 66, "orientation": "vertical", "dock_edge": "right"}
            data = json.loads(json.dumps(DEFAULT_CONFIG))
            data["island_position"] = "top_center"
            data["island_custom_position"] = original
            Path(path).write_text(json.dumps(data), encoding="utf-8")
            cfg = ConfigManager(path)
            dlg = self._dialog(cfg)
            try:
                dlg._set_pos("bottom_left")
                self.assertIsNone(cfg.get("island_custom_position"))
                dlg.reject()
                self.assertEqual(cfg.get("island_position"), "top_center")
                self.assertEqual(cfg.get("island_custom_position"), original)
                # Nada foi gravado em disco: preserva exatamente o valor anterior.
                reloaded = json.loads(Path(path).read_text(encoding="utf-8"))
                self.assertEqual(reloaded["island_custom_position"], original)
                self.assertEqual(reloaded["island_position"], "top_center")
            finally:
                dlg.close()

    def test_dialog_exposes_drag_hint(self):
        cfg = ConfigManager("/dev/null/backseatai-vscene.json")
        cfg._config = json.loads(json.dumps(DEFAULT_CONFIG))
        dlg = self._dialog(cfg)
        try:
            self.assertIn("botão direito", dlg.lbl_drag_hint.text())
        finally:
            dlg.close()



class PopupPositionGeometryTests(unittest.TestCase):
    """``compute_popup_position``: abre sempre para dentro e nunca vaza."""

    def setUp(self):
        self.bounds = Rect(0, 0, 800, 800)
        self.size = (230, 104)

    def _contained(self, point: Point) -> bool:
        return (
            point.x >= self.bounds.left
            and point.y >= self.bounds.top
            and point.x + self.size[0] <= self.bounds.right
            and point.y + self.size[1] <= self.bounds.bottom
        )

    def test_vertical_right_opens_left(self):
        anchor = Rect(750, 265, 50, 270)
        point = compute_popup_position(anchor, self.size, self.bounds, orientation="vertical", dock_edge="right")
        self.assertEqual(point.x, anchor.left - 8 - self.size[0])
        self.assertLessEqual(point.x + self.size[0], anchor.left)
        self.assertTrue(self._contained(point))

    def test_vertical_left_opens_right(self):
        anchor = Rect(0, 265, 50, 270)
        point = compute_popup_position(anchor, self.size, self.bounds, orientation="vertical", dock_edge="left")
        self.assertEqual(point.x, anchor.right + 8)
        self.assertTrue(self._contained(point))

    def test_horizontal_top_opens_below(self):
        anchor = Rect(265, 54, 270, 50)
        point = compute_popup_position(anchor, self.size, self.bounds, orientation="horizontal", dock_edge=None)
        self.assertEqual(point.y, anchor.bottom + 8)
        self.assertEqual(point.x, anchor.left)
        self.assertTrue(self._contained(point))

    def test_horizontal_bottom_opens_above(self):
        anchor = Rect(265, 736, 270, 50)
        point = compute_popup_position(anchor, self.size, self.bounds, orientation="horizontal", dock_edge="bottom")
        self.assertEqual(point.y, anchor.top - 8 - self.size[1])
        self.assertTrue(self._contained(point))

    def test_containment_invariant_on_every_corner(self):
        for anchor in (
            Rect(0, 0, 270, 50), Rect(530, 0, 270, 50),          # topo esq/dir
            Rect(0, 750, 270, 50), Rect(530, 750, 270, 50),      # base esq/dir
            Rect(0, 265, 50, 270), Rect(750, 265, 50, 270),      # meio esq/dir
            Rect(770, 770, 30, 30), Rect(0, 0, 30, 30),          # cantos extremos
        ):
            for orientation in ("horizontal", "vertical"):
                for dock in (None, "top", "bottom", "left", "right"):
                    point = compute_popup_position(anchor, self.size, self.bounds,
                                                   orientation=orientation, dock_edge=dock)
                    self.assertTrue(self._contained(point), f"{anchor} {orientation} {dock} -> {point}")

    def test_oversized_popup_is_clamped_inside(self):
        tiny = Rect(0, 0, 200, 200)
        point = compute_popup_position(Rect(100, 100, 50, 50), (500, 500), tiny, gap=8)
        self.assertEqual((point.x, point.y), (tiny.left, tiny.top))


class ControlAlignmentTests(unittest.TestCase):
    """Alinhamento simétrico dos 4 controles nas 4 combinações (offscreen)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _sidebar(self, ui_mode, position):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        APP.processEvents()
        return cfg, sidebar

    def _assert_cross_axis_centered(self, sidebar, tol=1.0):
        panel = sidebar._panel
        body = _painted_body_rect(panel, sidebar._dock_edge)
        if sidebar._orientation == "vertical":
            target = body.x() + body.width() / 2.0
            for name in _CONTROL_NAMES:
                cx, _ = _widget_center_in(panel, getattr(sidebar, name))
                self.assertLessEqual(abs(cx - target), tol, f"{name} cx={cx} target={target}")
        else:
            target = body.y() + body.height() / 2.0
            for name in _CONTROL_NAMES:
                _, cy = _widget_center_in(panel, getattr(sidebar, name))
                self.assertLessEqual(abs(cy - target), tol, f"{name} cy={cy} target={target}")

    def _assert_symmetric_margins(self, sidebar, tol=1):
        panel = sidebar._panel
        first = sidebar._icon_btn
        last = sidebar._close_btn
        if sidebar._orientation == "vertical":
            start = first.mapTo(panel, QPoint(0, 0)).y()
            end = panel.height() - (last.mapTo(panel, QPoint(0, 0)).y() + last.height())
        else:
            start = first.mapTo(panel, QPoint(0, 0)).x()
            end = panel.width() - (last.mapTo(panel, QPoint(0, 0)).x() + last.width())
        self.assertLessEqual(abs(start - end), tol, f"margens {start} vs {end}")

    def test_horizontal_island_centered(self):
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            self._assert_cross_axis_centered(sidebar)
            self._assert_symmetric_margins(sidebar)
        finally:
            sidebar.close()

    def test_horizontal_notch_centered(self):
        for position in ("top_center", "bottom_left"):
            _cfg, sidebar = self._sidebar("drip", position)
            try:
                self._assert_cross_axis_centered(sidebar)
                self._assert_symmetric_margins(sidebar)
            finally:
                sidebar.close()

    def test_vertical_island_centered(self):
        for position in ("middle_left", "middle_right"):
            _cfg, sidebar = self._sidebar("island", position)
            try:
                self._assert_cross_axis_centered(sidebar)
                self._assert_symmetric_margins(sidebar)
            finally:
                sidebar.close()

    def test_vertical_notch_centered_to_painted_body(self):
        for position in ("middle_left", "middle_right"):
            _cfg, sidebar = self._sidebar("drip", position)
            try:
                self._assert_cross_axis_centered(sidebar)
                self._assert_symmetric_margins(sidebar)
            finally:
                sidebar.close()

    def test_alignment_survives_orientation_and_mode_cycles(self):
        cfg, sidebar = self._sidebar("island", "top_center")
        try:
            for position in ("middle_left", "top_center", "middle_right", "top_center"):
                cfg.set("island_position", position)
                sidebar.apply_settings()
                APP.processEvents()
                self._assert_cross_axis_centered(sidebar)
                self._assert_symmetric_margins(sidebar)
            for ui_mode in ("drip", "island", "drip", "island"):
                cfg.set("ui_mode", ui_mode)
                sidebar.apply_settings()
                APP.processEvents()
                self._assert_cross_axis_centered(sidebar)
                self._assert_symmetric_margins(sidebar)
        finally:
            sidebar.close()

    def test_alignment_survives_expand_and_collapse(self):
        _cfg, sidebar = self._sidebar("island", "middle_left")
        try:
            sidebar.expand()
            sidebar._anim.stop()
            sidebar.setGeometry(sidebar._target_rect(True))
            APP.processEvents()
            panel = sidebar._panel
            container = sidebar._header_container
            column_center = container.mapTo(panel, QPoint(0, 0)).x() + container.width() / 2.0
            for name in _CONTROL_NAMES:
                cx, _ = _widget_center_in(panel, getattr(sidebar, name))
                self.assertLessEqual(abs(cx - column_center), 1.0, name)
            sidebar.collapse()
            sidebar._anim.stop()
            sidebar.setGeometry(sidebar._target_rect(False))
            APP.processEvents()
            self._assert_cross_axis_centered(sidebar)
            self._assert_symmetric_margins(sidebar)
        finally:
            sidebar.close()



class ClosePopupBoundsTests(unittest.TestCase):
    """O ``ClosePopup`` abre sempre 100% dentro do ``availableGeometry``."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _sidebar(self, ui_mode, position):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        APP.processEvents()
        return sidebar

    def _open(self, sidebar):
        sidebar._show_close_popup()
        APP.processEvents()
        return sidebar._close_popup.geometry()

    def test_popup_inside_screen_for_all_positions(self):
        available = QGuiApplication.primaryScreen().availableGeometry()
        positions = ("top_left", "top_center", "top_right", "middle_left",
                     "middle_right", "bottom_left", "bottom_right")
        for ui_mode in ("island", "drip"):
            for position in positions:
                sidebar = self._sidebar(ui_mode, position)
                try:
                    rect = self._open(sidebar)
                    self.assertTrue(available.contains(rect), f"{ui_mode}/{position}: {rect} fora de {available}")
                finally:
                    sidebar.close()

    def test_popup_opens_left_of_right_side_bar(self):
        available = QGuiApplication.primaryScreen().availableGeometry()
        for ui_mode in ("island", "drip"):
            sidebar = self._sidebar(ui_mode, "middle_right")
            try:
                rect = self._open(sidebar)
                bar = sidebar.geometry()
                self.assertTrue(available.contains(rect))
                self.assertLessEqual(rect.right(), bar.left(), f"{ui_mode}: popup {rect} nao abriu a esquerda de {bar}")
            finally:
                sidebar.close()

    def test_popup_opens_right_of_left_side_bar(self):
        available = QGuiApplication.primaryScreen().availableGeometry()
        for ui_mode in ("island", "drip"):
            sidebar = self._sidebar(ui_mode, "middle_left")
            try:
                rect = self._open(sidebar)
                bar = sidebar.geometry()
                self.assertTrue(available.contains(rect))
                self.assertGreaterEqual(rect.left(), bar.right(), f"{ui_mode}: popup {rect} nao abriu a direita de {bar}")
            finally:
                sidebar.close()

    def test_popup_above_bar_for_bottom_positions(self):
        available = QGuiApplication.primaryScreen().availableGeometry()
        for ui_mode in ("island", "drip"):
            for position in ("bottom_left", "bottom_right"):
                sidebar = self._sidebar(ui_mode, position)
                try:
                    rect = self._open(sidebar)
                    bar = sidebar.geometry()
                    self.assertTrue(available.contains(rect))
                    self.assertLessEqual(rect.bottom(), bar.top(), f"{ui_mode}/{position}")
                finally:
                    sidebar.close()



class ExpandedLogContainmentTests(unittest.TestCase):
    """O Painel de Log expandido fica 100% DENTRO da curva do ``IslandPanel``.

    Prova matemática via ``QPainterPath.contains()`` dos pontos críticos do
    ``_response`` (cantos retos, ponto de 45 graus do arredondado e meio das
    arestas), do campo de input e do ``NeonSendButton`` — zero vazamento pela
    curva de raio 24 px, em Ilha e Notch (vertical e horizontal).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _expanded(self, ui_mode, position):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        sidebar.expand()
        sidebar._anim.stop()
        sidebar.setGeometry(sidebar._target_rect(True))
        APP.processEvents()
        APP.processEvents()
        return sidebar

    def _assert_no_leak(self, sidebar, label):
        path = _panel_path(sidebar)
        panel = sidebar._panel
        targets = (("_response", sidebar._response, 12),
                   ("_input", sidebar._input, 17),
                   ("_send_button", sidebar._send_button, 17))
        for name, widget, radius in targets:
            self.assertTrue(widget.isVisible(), f"{label}: {name} invisível")
            for point in _corner_points_in_panel(panel, widget, radius):
                self.assertTrue(
                    path.contains(point),
                    f"{label}: {name} vaza da curva em ({point.x():.1f}, {point.y():.1f})",
                )
        scrollbar = sidebar._response.verticalScrollBar()
        if scrollbar is not None and scrollbar.isVisible():
            for point in _corner_points_in_panel(panel, scrollbar, 3):
                self.assertTrue(path.contains(point), f"{label}: scrollbar vaza em {point}")

    def test_expanded_log_inside_panel_vertical(self):
        for ui_mode in ("island", "drip"):
            for position in ("middle_left", "middle_right"):
                sidebar = self._expanded(ui_mode, position)
                try:
                    self._assert_no_leak(sidebar, f"{ui_mode}/{position}")
                finally:
                    sidebar.close()

    def test_expanded_log_inside_panel_horizontal(self):
        for ui_mode, position in (("island", "top_center"), ("island", "bottom_right"),
                                  ("drip", "top_center"), ("drip", "bottom_right")):
            sidebar = self._expanded(ui_mode, position)
            try:
                self._assert_no_leak(sidebar, f"{ui_mode}/{position}")
            finally:
                sidebar.close()

    def test_content_is_inset_on_the_outer_side_in_vertical(self):
        for ui_mode in ("island", "drip"):
            for position in ("middle_left", "middle_right"):
                sidebar = self._expanded(ui_mode, position)
                try:
                    margins = sidebar._content_layout.contentsMargins()
                    if sidebar._header_on_right():
                        self.assertGreaterEqual(margins.left(), 12, f"{ui_mode}/{position}")
                        self.assertLessEqual(margins.right(), 6, f"{ui_mode}/{position}")
                    else:
                        self.assertGreaterEqual(margins.right(), 12, f"{ui_mode}/{position}")
                        self.assertLessEqual(margins.left(), 6, f"{ui_mode}/{position}")
                finally:
                    sidebar.close()

    def test_horizontal_content_margins_unchanged(self):
        for ui_mode, position in (("island", "top_center"), ("drip", "bottom_left")):
            cfg = _make_config(self._tmp.name, ui_mode, position)
            sidebar = SidebarWindow(cfg, object())
            sidebar.show()
            APP.processEvents()
            try:
                margins = sidebar._content_layout.contentsMargins()
                self.assertEqual((margins.left(), margins.top(), margins.right(), margins.bottom()),
                                 (1, 0, 1, 0), f"{ui_mode}/{position}")
            finally:
                sidebar.close()


    def test_island_middle_right_keeps_header_on_right(self):
        """Modo Ilha `middle_right` expandido: coluna à DIREITA e Log à esquerda."""
        sidebar = self._expanded("island", "middle_right")
        try:
            self.assertTrue(sidebar._header_on_right())
            panel = sidebar._panel
            header_x = sidebar._header_container.mapTo(panel, QPoint(0, 0)).x()
            content_x = sidebar._content.mapTo(panel, QPoint(0, 0)).x()
            self.assertGreater(header_x, content_x, "coluna deve ficar à direita do Log")
            margins = sidebar._content_layout.contentsMargins()
            self.assertGreaterEqual(margins.left(), 12)   # inset externo à esquerda
            self.assertLessEqual(margins.right(), 6)      # respiro interno à direita
            self._assert_no_leak(sidebar, "island/middle_right")
        finally:
            sidebar.close()

    def test_island_middle_left_keeps_header_on_left(self):
        sidebar = self._expanded("island", "middle_left")
        try:
            self.assertFalse(sidebar._header_on_right())
            panel = sidebar._panel
            self.assertLess(sidebar._header_container.mapTo(panel, QPoint(0, 0)).x(),
                            sidebar._content.mapTo(panel, QPoint(0, 0)).x())
            margins = sidebar._content_layout.contentsMargins()
            self.assertGreaterEqual(margins.right(), 12)
            self.assertLessEqual(margins.left(), 6)
            self._assert_no_leak(sidebar, "island/middle_left")
        finally:
            sidebar.close()

    def test_dragged_bar_on_right_half_places_header_on_right(self):
        """Barra arrastada para a metade/borda direita (modo Ilha) -> coluna à direita."""
        custom = {
            "x": _available_rect().right - 60,
            "y": 200,
            "orientation": "vertical",
            "dock_edge": None,
        }
        cfg = _make_config(self._tmp.name, "island", "top_center")
        cfg._config["island_custom_position"] = custom
        cfg.save()
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        try:
            sidebar.expand()
            sidebar._anim.stop()
            sidebar.setGeometry(sidebar._target_rect(True))
            APP.processEvents()
            self.assertTrue(sidebar._header_on_right())
            panel = sidebar._panel
            self.assertGreater(sidebar._header_container.mapTo(panel, QPoint(0, 0)).x(),
                               sidebar._content.mapTo(panel, QPoint(0, 0)).x())
            self._assert_no_leak(sidebar, "island/custom-right")
        finally:
            sidebar.close()




class _FakeMouseEvent:
    """Evento de mouse mínimo para exercitar os overrides virtuais sem display."""

    def __init__(self, button, pos=None):
        self._button = button
        self._pos = pos or QPointF(0.0, 0.0)
        self.accepted = None

    def button(self):
        return self._button

    def buttons(self):
        return self._button

    def globalPosition(self):
        return self._pos

    def position(self):
        return self._pos

    def pos(self):
        return self._pos.toPoint()

    def accept(self):
        self.accepted = True

    def ignore(self):
        self.accepted = False


def _neutral_drag_point(sidebar):
    """Primeiro ponto neutro (não botão/input/log) para iniciar um arraste."""
    w, h = sidebar.width(), sidebar.height()
    candidates = [QPoint(w // 2, h // 2), QPoint(w - 8, h - 8), QPoint(8, h - 8),
                  QPoint(w - 8, 8), QPoint(8, 8), QPoint(w // 2, 8)]
    for cand in candidates:
        if sidebar.is_neutral_drag_target(cand):
            return cand
    for y in range(2, max(3, h - 2), 3):
        for x in range(2, max(3, w - 2), 3):
            if sidebar.is_neutral_drag_target(QPoint(x, y)):
                return QPoint(x, y)
    raise AssertionError("nenhum ponto neutro encontrado para arraste")


def _make_painter_spy(real_painter, spies):
    """Cria um wrapper de ``QPainter`` que registra ``end()``/``isActive()``.

    Usado para provar que nenhum ``paintEvent`` deixa um ``QPainter`` pendente.
    """

    class _PainterSpy:
        RenderHint = real_painter.RenderHint

        def __init__(self, *args, **kwargs):
            self.real = real_painter(*args, **kwargs)
            self.ended = False
            spies.append(self)

        def end(self):
            self.ended = True
            return self.real.end()

        def isActive(self):
            return self.real.isActive()

        def __getattr__(self, name):
            return getattr(self.real, name)

    return _PainterSpy


class DragAnimationRaceTests(unittest.TestCase):
    """Blindagem v1.3.0 PR#2: animação vs arraste, colapso síncrono e ClosePopup."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _sidebar(self, ui_mode="island", position="top_center", custom=None):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        if custom is not None:
            cfg._config["island_custom_position"] = custom
            cfg.save()
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        return cfg, sidebar

    def test_drag_with_open_log_stops_animation_and_collapses_synchronously(self):
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            avail = _available_rect()
            sidebar.expand()
            APP.processEvents()
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            local = _neutral_drag_point(sidebar)
            self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
            # ``_right_press`` já para a animação de expansão em voo.
            self.assertIsNone(sidebar._anim)
            sidebar._right_move(QPoint(avail.left + 8, 300))
            self.assertTrue(sidebar._dragging)
            # Colapso SÍNCRONO: nenhuma QPropertyAnimation ativa durante o drag.
            self.assertFalse(sidebar._expanded)
            self.assertIsNone(sidebar._anim)
            self.assertFalse(sidebar._content.isVisible())
            sidebar._right_release()
            self.assertIsNone(sidebar._anim)
        finally:
            sidebar.close()

    def test_collapse_immediately_clamps_drag_offset_from_middle_and_bottom_right(self):
        avail = _available_rect()
        for position in ("middle_right", "bottom_right"):
            _cfg, sidebar = self._sidebar("island", position)
            try:
                sidebar.expand()
                APP.processEvents()
                local = _neutral_drag_point(sidebar)
                self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
                cursor = QPoint(avail.right - 4, avail.bottom - 4)
                sidebar._right_move(cursor)
                self.assertTrue(sidebar._dragging, position)
                self.assertFalse(sidebar._expanded, position)
                self.assertIsNone(sidebar._anim, position)
                width, height = sidebar._collapsed_size()
                self.assertTrue(0 <= sidebar._drag_offset.x() < width, position)
                self.assertTrue(0 <= sidebar._drag_offset.y() < height, position)
                # Sem salto: mover +1px não desloca a barra colapsada mais de 2px.
                before = sidebar.geometry()
                sidebar._right_move(QPoint(cursor.x() + 1, cursor.y() + 1))
                after = sidebar.geometry()
                self.assertEqual((after.width(), after.height()), (width, height), position)
                self.assertLessEqual(abs(after.x() - before.x()), 2, position)
                self.assertLessEqual(abs(after.y() - before.y()), 2, position)
                sidebar._right_release()
            finally:
                sidebar.close()

    def test_no_animation_is_active_at_any_point_of_the_drag(self):
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            avail = _available_rect()
            sidebar.expand()
            APP.processEvents()
            local = _neutral_drag_point(sidebar)
            sidebar._right_press(sidebar.mapToGlobal(local), local)
            for step in range(12):
                sidebar._right_move(QPoint(avail.left + 8 + step, 200 + step * 3))
                self.assertIsNone(sidebar._anim, f"passo {step}")
                self.assertFalse(sidebar._expanded, f"passo {step}")
            sidebar._right_release()
        finally:
            sidebar.close()

    def test_close_popup_dismissed_before_new_popup_and_before_drag(self):
        _cfg, sidebar = self._sidebar("island", "top_center")
        try:
            sidebar._show_close_popup()
            first = sidebar._close_popup
            self.assertIsNotNone(first)
            sidebar._show_close_popup()
            second = sidebar._close_popup
            self.assertIsNotNone(second)
            self.assertIsNot(first, second)
            APP.processEvents()  # processa o deleteLater do popup antigo
            local = _neutral_drag_point(sidebar)
            self.assertTrue(sidebar._right_press(sidebar.mapToGlobal(local), local))
            # Ao iniciar o arraste o popup é fechado/descartado e a referência zera.
            self.assertIsNone(sidebar._close_popup)
            sidebar._right_release()
        finally:
            sidebar.close()


class SaveConfigSafeTests(unittest.TestCase):
    """``_save_config_safe`` nunca deixa uma falha de I/O escapar da thread."""

    def test_save_config_safe_swallows_io_error(self):
        calls = []

        class _BadConfig:
            def save(self):
                calls.append(True)
                raise OSError("disco cheio")

        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            main_module._save_config_safe(_BadConfig())  # não propaga
        self.assertEqual(calls, [True])
        self.assertIn("disco cheio", captured.getvalue())

    def test_save_config_safe_invokes_save_on_success(self):
        calls = []

        class _GoodConfig:
            def save(self):
                calls.append(True)

        main_module._save_config_safe(_GoodConfig())
        self.assertEqual(calls, [True])

    def test_daemon_config_saves_are_wrapped_by_safe_helper(self):
        source = Path(main_module.__file__).read_text(encoding="utf-8")
        self.assertNotIn("target=self.config.save", source)
        self.assertIn("target=_save_config_safe", source)


class DevExcepthookTests(unittest.TestCase):
    """Blindagem de dev: ``faulthandler`` + hook de exceção stderr/log."""

    def test_enable_faulthandler_never_raises(self):
        main_module._enable_faulthandler()  # idempotente e best-effort

    def test_dev_excepthook_writes_stderr_and_log(self):
        original = sys.excepthook
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "backseatai.log"
            try:
                with patch.object(main_module.sys, "frozen", False, create=True), \
                        patch("core.win_runtime.log_path", return_value=log_file):
                    main_module._install_dev_excepthook()
                    self.assertIsNot(sys.excepthook, original)
                    buf = io.StringIO()
                    with contextlib.redirect_stderr(buf):
                        try:
                            raise ValueError("dev-boom")
                        except ValueError:
                            sys.excepthook(*sys.exc_info())
                self.assertIn("dev-boom", buf.getvalue())
                self.assertIn("dev-boom", log_file.read_text(encoding="utf-8"))
            finally:
                sys.excepthook = original

    def test_dev_excepthook_noop_when_frozen(self):
        original = sys.excepthook
        try:
            with patch.object(main_module.sys, "frozen", True, create=True):
                main_module._install_dev_excepthook()
            self.assertIs(sys.excepthook, original)
        finally:
            sys.excepthook = original


class DegeneratePaintTests(unittest.TestCase):
    """``paintEvent``/``build_panel_path`` em tamanhos degenerados (Blindagem PR#2)."""

    SIZE_CASES = ((0, 0), (1, 1), (2, 2), (10, 10), (50, 270), (270, 50))
    _MAX = 16777215

    def _widgets(self):
        viz_v = AudioVisualizerWidget()
        viz_v.set_orientation("vertical")
        return [IslandPanel(), AudioVisualizerWidget(), viz_v, CircularCloseButton(), NeonSendButton()]

    def _force_size(self, widget, w, h):
        widget.setMinimumSize(0, 0)
        widget.setMaximumSize(self._MAX, self._MAX)
        widget.resize(w, h)

    def test_build_paths_empty_for_degenerate_rects(self):
        for w, h in ((0, 0), (1, 0), (-5, 10), (10, -5), (0, 50)):
            rect = QRectF(0, 0, w, h)
            self.assertTrue(build_panel_path(rect).isEmpty(), f"fill {w}x{h}")
            self.assertTrue(build_panel_border_path(rect).isEmpty(), f"border {w}x{h}")
            for dock in ("top", "bottom", "left", "right"):
                self.assertTrue(build_panel_path(rect, dock).isEmpty(), f"fill {w}x{h}/{dock}")
                self.assertTrue(build_panel_border_path(rect, dock).isEmpty(), f"border {w}x{h}/{dock}")

    def test_paint_at_degenerate_sizes_leaves_no_active_painter(self):
        import ui.sidebar as sidebar_module

        widgets = self._widgets()
        spies = []
        real = sidebar_module.QPainter
        sidebar_module.QPainter = _make_painter_spy(real, spies)
        try:
            for w, h in self.SIZE_CASES:
                for widget in widgets:
                    self._force_size(widget, w, h)
                    widget.repaint()
                    widget.grab()  # força o ``paintEvent`` mesmo em widget oculto
        finally:
            sidebar_module.QPainter = real
        self.assertTrue(spies, "nenhum QPainter foi observado durante o paint")
        for spy in spies:
            self.assertTrue(
                spy.ended or not spy.real.isActive(),
                "QPainter ativo/pendente após o paintEvent",
            )
        # Com o QPainter real restaurado, a pintura normal continua funcionando.
        panel = widgets[0]
        self._force_size(panel, 140, 70)
        self.assertFalse(panel.grab().isNull())

    def test_paint_event_survives_internal_path_error(self):
        import ui.sidebar as sidebar_module

        panel = IslandPanel()
        self._force_size(panel, 140, 70)
        calls = {"n": 0}
        original = sidebar_module.build_panel_path

        def _boom(*args, **kwargs):
            calls["n"] += 1
            raise RuntimeError("boom-panel-path")

        sidebar_module.build_panel_path = _boom
        captured = io.StringIO()
        try:
            with contextlib.redirect_stderr(captured):
                # Sem a blindagem a exceção escaparia para o C++ do Shiboken e o
                # teste explodiria aqui em vez de ser capturada internamente.
                self.assertFalse(panel.grab().isNull())
        finally:
            sidebar_module.build_panel_path = original
        self.assertGreaterEqual(calls["n"], 1)
        self.assertIn("RuntimeError", captured.getvalue())
        # QPainter foi encerrado com segurança: nova pintura funciona normalmente.
        self.assertFalse(panel.grab().isNull())


class VirtualOverrideGuardTests(unittest.TestCase):
    """Overrides virtuais: exceção interna nunca escapa para o C++ do Shiboken."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def test_mouse_press_override_swallows_exception_and_resets_drag(self):
        cfg = _make_config(self._tmp.name, "island", "top_center")
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        try:
            sidebar._drag_pending = True
            sidebar._dragging = True
            event = _FakeMouseEvent(Qt.MouseButton.RightButton, QPointF(5.0, 5.0))
            captured = io.StringIO()
            with patch.object(SidebarWindow, "_right_press", side_effect=RuntimeError("boom-mouse")):
                with contextlib.redirect_stderr(captured):
                    sidebar.mousePressEvent(event)
            self.assertIn("RuntimeError", captured.getvalue())
            self.assertFalse(sidebar._drag_pending)
            self.assertFalse(sidebar._dragging)
        finally:
            sidebar.close()


class LogOpenSettingsRegressionTests(unittest.TestCase):
    """v1.3.1: ``apply_settings()`` com o Log ABERTO nunca esmaga o header.

    Regressão do bug: trocar Ilha<->Notch/posição/cor (ou OK/Cancelar do
    ``SettingsDialog``) colapsava a janela para 50px mantendo ``_content``
    visível, esmagando/cortando o header. Agora a geometria expandida é
    preservada, coerente com o novo modo e a nova orientação.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def _sidebar(self, ui_mode="island", position="top_center"):
        cfg = _make_config(self._tmp.name, ui_mode, position)
        sidebar = SidebarWindow(cfg, object())
        sidebar.show()
        APP.processEvents()
        return cfg, sidebar

    def _expand(self, sidebar):
        sidebar.expand()
        sidebar._anim.stop()
        sidebar.setGeometry(sidebar._target_rect(True))
        APP.processEvents()
        APP.processEvents()

    def test_expanded_log_survives_island_notch_switch(self):
        cfg, sidebar = self._sidebar("island", "top_center")
        try:
            self._expand(sidebar)
            for mode in ("drip", "island", "drip", "island"):
                cfg.set("ui_mode", mode)
                sidebar.apply_settings()
                APP.processEvents()
                self.assertTrue(sidebar._expanded, mode)
                self.assertTrue(sidebar._content.isVisible(), mode)
                self.assertGreater(sidebar.height(), 100, mode)   # nunca 50px
                self.assertGreater(sidebar.width(), 50, mode)
        finally:
            sidebar.close()

    def test_expanded_log_survives_horizontal_vertical_switch_then_collapses(self):
        avail = _available_rect()
        cfg, sidebar = self._sidebar("island", "top_center")
        try:
            self._expand(sidebar)
            for position in ("middle_left", "middle_right", "top_center"):
                cfg.set("island_position", position)
                sidebar.apply_settings()
                APP.processEvents()
                self.assertTrue(sidebar._content.isVisible(), position)
                geo = sidebar.geometry()
                self.assertGreaterEqual(geo.left(), avail.left, position)
                self.assertGreaterEqual(geo.top(), avail.top, position)
                self.assertLessEqual(geo.right(), avail.right, position)
                self.assertLessEqual(geo.bottom(), avail.bottom, position)
                if position.startswith("middle"):
                    self.assertGreater(sidebar.width(), sidebar._bar_short, position)
                else:
                    self.assertGreater(sidebar.height(), sidebar._bar_short, position)
            # Colapsar depois recolhe limpo, sem resquício do Log visível.
            sidebar.collapse()
            sidebar._anim.stop()
            sidebar.setGeometry(sidebar._target_rect(False))
            APP.processEvents()
            self.assertFalse(sidebar._expanded)
            self.assertFalse(sidebar._content.isVisible())
        finally:
            sidebar.close()

    def test_header_not_squashed_after_settings_change(self):
        cfg, sidebar = self._sidebar("island", "top_center")
        try:
            self._expand(sidebar)
            cfg.set("ui_mode", "drip")
            sidebar.apply_settings()
            APP.processEvents()
            APP.processEvents()
            self.assertGreaterEqual(sidebar._header_container.height(), 30)
            path = _panel_path(sidebar)
            panel = sidebar._panel
            for name in _CONTROL_NAMES:
                widget = getattr(sidebar, name)
                self.assertTrue(widget.isVisible(), name)
                for point in _corner_points_in_panel(panel, widget, 0):
                    self.assertTrue(path.contains(point), f"{name} fora do painel em {point}")
        finally:
            sidebar.close()

    def test_settings_dialog_ok_and_cancel_keep_log_expanded(self):
        cfg, sidebar = self._sidebar("island", "top_center")
        dlg = SettingsDialog(cfg, object())
        dlg.style_changed.connect(sidebar.apply_settings)
        dlg.position_changed.connect(sidebar.apply_settings)
        try:
            self._expand(sidebar)
            dlg.btn_mode_drip.click()          # style_changed -> apply_settings
            APP.processEvents()
            self.assertTrue(sidebar._content.isVisible())
            self.assertGreater(sidebar.height(), 100)
            dlg.reject()                       # Cancelar -> position_changed
            APP.processEvents()
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            self.assertGreater(sidebar.height(), 100)
            # OK-equivalente (nova troca de modo) também mantém o Log expandido.
            dlg2 = SettingsDialog(cfg, object())
            dlg2.style_changed.connect(sidebar.apply_settings)
            dlg2.btn_mode_island.click()
            APP.processEvents()
            self.assertTrue(sidebar._content.isVisible())
            self.assertGreater(sidebar.height(), 100)
            dlg2.reject()
        finally:
            dlg.close()
            sidebar.close()


class VersionLiteralTests(unittest.TestCase):
    """O literal ``"1.0.0"`` de ``core/version.py`` segue intacto."""

    def test_version_placeholder_literal_is_intact(self):
        version_path = Path(__file__).resolve().parent.parent / "core" / "version.py"
        content = version_path.read_text(encoding="utf-8")
        self.assertIn('__version__ = "1.0.0"', content)


if __name__ == "__main__":
    unittest.main()

