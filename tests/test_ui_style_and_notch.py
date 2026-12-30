"""Testes da v1.3.0 PR#1: tema (cores), contraste WCAG e Modo Ilha/Gota (notch).

Cobrem 100% offline (``QT_QPA_PLATFORM=offscreen``):
  - retrocompatibilidade do ``config.json`` da v1.2.0 + validação das novas chaves;
  - o módulo puro ``core/theme.py`` (hex, presets, luminância/contraste WCAG);
  - a geometria de ancoragem Ilha x Gota (``dock_edge`` / ``_anchor_rect`` / paths);
  - a UI aplicando o tema e alternando entre ``island`` e ``drip``.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QPainterPath
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.config_manager import CUSTOM_COLOR_SLOTS_COUNT, ConfigManager, DEFAULT_CONFIG
from core.theme import (
    COLOR_PRESETS,
    COLOR_PRESET_MAP,
    DEFAULT_PRIMARY_COLOR,
    DEFAULT_SECONDARY_COLOR,
    VALID_UI_MODES,
    build_theme_palette,
    contrast_ratio,
    ensure_visible_accent,
    hex_to_rgb,
    is_valid_hex_color,
    mix_colors,
    muted_alert_color,
    normalize_hex_color,
    pick_contrasting_foreground,
    relative_luminance,
)
from ui.settings_dialog import SettingsDialog
from ui.sidebar import (
    AudioVisualizerWidget,
    IslandPanel,
    SidebarWindow,
    build_panel_border_path,
    build_panel_path,
    dock_edge_for_position,
)

APP = QApplication.instance() or QApplication([])

# Config "estilo v1.2.0": contém chaves antigas e NENHUMA das 3 chaves novas.
V12_CONFIG = {
    "assistant_name": "Ohana",
    "wake_word": "hey jarvis",
    "island_position": "top_center",
    "island_top_margin": 0,
    "island_edge_margin": 14,
    "sidebar_position": "top_center",
    "always_on_top": True,
    "stealth_mode": False,
    "tts_rate": "+10%",
    "mic_sensitivity": 1.5,
    "wake_word_aliases": ["Ohana"],
    "vad_silence_seconds": 1.0,
    "notes_path": "/home/usuario/Documents/BackseatAI_Notas.md",
    "games": {},
    "routines": {"modo foco": []},
}


class ThemeModuleTests(unittest.TestCase):
    """Funções puras de ``core/theme.py`` (sem Qt)."""

    def test_normalize_hex_color_accepts_and_canonicalizes(self):
        self.assertEqual(normalize_hex_color("#09090b"), "#09090B")
        self.assertEqual(normalize_hex_color("  #ffffff  "), "#FFFFFF")
        self.assertEqual(normalize_hex_color("#fff"), "#FFFFFF")
        self.assertEqual(normalize_hex_color("abc"), "#AABBCC")
        self.assertEqual(normalize_hex_color("#8B5CF6"), "#8B5CF6")

    def test_normalize_hex_color_rejects_garbage(self):
        for bad in ("red", "#GGGGGG", "#12345", "", "   ", "#1234567", "rgb(1,2,3)", None):
            self.assertIsNone(normalize_hex_color(bad))
            self.assertFalse(is_valid_hex_color(bad))
        # Fallback é respeitado para entradas inválidas.
        self.assertEqual(normalize_hex_color("red", "#000000"), "#000000")
        self.assertEqual(normalize_hex_color("", "#AABBCC"), "#AABBCC")

    def test_required_color_presets_present(self):
        names = [name for name, _ in COLOR_PRESETS]
        for required in ("Preto", "Grafite", "Cinza", "Branco", "Vermelho", "Verde", "Azul", "Roxo", "Rosa", "Âmbar"):
            self.assertIn(required, names)
        self.assertEqual(COLOR_PRESET_MAP["Preto"], "#09090B")
        self.assertEqual(COLOR_PRESET_MAP["Branco"], "#F4F4F5")
        self.assertEqual(COLOR_PRESET_MAP["Roxo"], "#8B5CF6")
        self.assertEqual(COLOR_PRESET_MAP["Rosa"], "#EC4899")
        # Todos os presets são hex válidos.
        for _name, value in COLOR_PRESETS:
            self.assertTrue(is_valid_hex_color(value))

    def test_hex_to_rgb_and_relative_luminance(self):
        self.assertEqual(hex_to_rgb("#FFFFFF"), (255, 255, 255))
        self.assertEqual(hex_to_rgb("#000000"), (0, 0, 0))
        self.assertEqual(hex_to_rgb("#09090B"), (9, 9, 11))
        self.assertAlmostEqual(relative_luminance("#FFFFFF"), 1.0, places=4)
        self.assertAlmostEqual(relative_luminance("#000000"), 0.0, places=4)
        with self.assertRaises(ValueError):
            hex_to_rgb("nope")

    def test_contrast_ratio_is_symmetric_and_bounded(self):
        self.assertAlmostEqual(contrast_ratio("#000000", "#FFFFFF"), 21.0, places=1)
        self.assertEqual(contrast_ratio("#3B82F6", "#3B82F6"), 1.0)
        self.assertAlmostEqual(
            contrast_ratio("#09090B", "#F4F4F5"), contrast_ratio("#F4F4F5", "#09090B"), places=6
        )
        self.assertGreaterEqual(contrast_ratio("#09090B", "#F4F4F5"), 4.5)

    def test_pick_contrasting_foreground_auto_selects(self):
        # Fundo escuro -> foreground claro; fundo claro/amarelo -> foreground escuro.
        self.assertEqual(pick_contrasting_foreground("#09090B"), "#F4F4F5")
        self.assertEqual(pick_contrasting_foreground("#F4F4F5"), "#09090B")
        self.assertEqual(pick_contrasting_foreground("#FFFF00"), "#09090B")
        self.assertEqual(pick_contrasting_foreground("#FFFFFF"), "#09090B")
        # Sempre escolhe a opção de MAIOR contraste entre claro e escuro.
        for _name, value in COLOR_PRESETS:
            chosen = pick_contrasting_foreground(value)
            self.assertIn(chosen, ("#F4F4F5", "#09090B"))
            other = "#09090B" if chosen == "#F4F4F5" else "#F4F4F5"
            self.assertGreaterEqual(contrast_ratio(value, chosen), contrast_ratio(value, other))

    def test_build_theme_palette_defaults_match_v120(self):
        palette = build_theme_palette(DEFAULT_PRIMARY_COLOR, DEFAULT_SECONDARY_COLOR, "island")
        self.assertEqual(palette.primary, "#09090B")
        self.assertEqual(palette.secondary, "#FFFFFF")
        self.assertEqual(palette.foreground, "#F4F4F5")
        self.assertEqual(palette.ui_mode, "island")
        self.assertGreaterEqual(contrast_ratio(palette.muted_foreground, palette.primary), 3.0)

    def test_build_theme_palette_sanitizes_inputs_and_light_background(self):
        palette = build_theme_palette("#f4f4f5", "#8b5cf6", "drip")
        self.assertEqual(palette.primary, "#F4F4F5")
        self.assertEqual(palette.secondary, "#8B5CF6")
        self.assertEqual(palette.foreground, "#09090B")  # texto escuro sobre fundo claro
        self.assertEqual(palette.ui_mode, "drip")
        # Entradas inválidas caem nos defaults; modo inválido cai para "island".
        bad = build_theme_palette("not-a-color", "#GGGG", "weird")
        self.assertEqual(bad.primary, DEFAULT_PRIMARY_COLOR)
        self.assertEqual(bad.secondary, DEFAULT_SECONDARY_COLOR)
        self.assertEqual(bad.ui_mode, "island")

    def test_mix_colors_is_safe(self):
        self.assertEqual(mix_colors("#000000", "#FFFFFF", 0.0), "#000000")
        self.assertEqual(mix_colors("#000000", "#FFFFFF", 1.0), "#FFFFFF")
        self.assertEqual(mix_colors("#000000", "#FFFFFF", 0.5), "#808080")
        self.assertEqual(mix_colors("#000000", "#FFFFFF", -5.0), "#000000")
        self.assertEqual(mix_colors("x", "y", 2.0), DEFAULT_SECONDARY_COLOR)

    def test_accent_on_primary_respects_visible_secondary(self):
        # Secundária com contraste suficiente é usada exatamente como escolhida.
        self.assertEqual(build_theme_palette("#F4F4F5", "#EF4444").accent_on_primary, "#EF4444")
        self.assertEqual(build_theme_palette("#F4F4F5", "#09090B").accent_on_primary, "#09090B")
        self.assertEqual(build_theme_palette("#09090B", "#3B82F6").accent_on_primary, "#3B82F6")

    def test_accent_on_primary_falls_back_when_invisible(self):
        # Branco sobre branco: nunca fica invisível -> cai num escuro WCAG.
        pal = build_theme_palette("#FFFFFF", "#FFFFFF")
        self.assertEqual(pal.accent_on_primary, "#09090B")
        self.assertNotEqual(pal.accent_on_primary, pal.primary)
        self.assertGreaterEqual(contrast_ratio(pal.primary, pal.accent_on_primary), 4.5)
        # Preto sobre preto: cai num claro WCAG.
        dark = build_theme_palette("#09090B", "#09090B")
        self.assertEqual(dark.accent_on_primary, "#F4F4F5")
        self.assertGreaterEqual(contrast_ratio(dark.primary, dark.accent_on_primary), 4.5)
        # E o border_idle acompanha o acento (reflete a secundária/troca ao vivo).
        self.assertEqual(pal.border_idle, pal.accent_on_primary)
        self.assertEqual(build_theme_palette("#F4F4F5", "#EF4444").border_idle, "#EF4444")

    def test_accent_preserves_hue_on_light_background(self):
        # Verde sobre fundo claro continua VERDE (nunca preto).
        green = build_theme_palette("#F4F4F5", "#22C55E").accent_on_primary
        gr, gg, gb = hex_to_rgb(green)
        self.assertGreaterEqual(contrast_ratio("#F4F4F5", green), 3.0)
        self.assertGreater(gg, gr)
        self.assertGreater(gg, gb)
        self.assertNotEqual(green, "#09090B")
        # Âmbar sobre fundo claro continua QUENTE/âmbar (nunca preto).
        amber = build_theme_palette("#F4F4F5", "#F59E0B").accent_on_primary
        ar, ag, ab = hex_to_rgb(amber)
        self.assertGreaterEqual(contrast_ratio("#F4F4F5", amber), 3.0)
        self.assertGreater(ar, ab)
        self.assertNotEqual(amber, "#09090B")

    def test_accent_preserves_hue_on_dark_background(self):
        # Azul-marinho sobre fundo preto continua AZUL (nunca branco).
        for navy in ("#0F172A", "#1E3A8A"):
            blue = build_theme_palette("#09090B", navy).accent_on_primary
            br, bg, bb = hex_to_rgb(blue)
            self.assertGreaterEqual(contrast_ratio("#09090B", blue), 3.0)
            self.assertGreater(bb, br)
            self.assertNotEqual(blue, "#F4F4F5")

    def test_ensure_visible_accent_verbatim_and_monotonic(self):
        # Já visível -> devolve exatamente a cor escolhida.
        self.assertEqual(ensure_visible_accent("#F4F4F5", "#EF4444"), "#EF4444")
        self.assertEqual(ensure_visible_accent("#09090B", "#FFFFFF"), "#FFFFFF")
        # Ajuste de luminosidade atinge o mínimo de contraste.
        adjusted = ensure_visible_accent("#FFFFFF", "#22C55E", 3.0)
        self.assertGreaterEqual(contrast_ratio("#FFFFFF", adjusted), 3.0)
        # Verifica que 12 passos +/- convergem para um contraste próximo do mínimo.
        self.assertLess(contrast_ratio("#FFFFFF", adjusted), 6.0)

    def test_muted_alert_color_always_visible(self):
        for primary in ("#FFFFFF", "#F4F4F5", "#09090B", "#27272A"):
            color = muted_alert_color(primary)
            self.assertNotEqual(color.upper(), primary.upper())
            self.assertGreaterEqual(contrast_ratio(primary, color), 3.0)
        # Fundo vermelho (secundária vermelha): usa a variação clara, não o mesmo vermelho.
        self.assertEqual(muted_alert_color("#EF4444").upper(), "#FCA5A5")


class ConfigRetrocompatTests(unittest.TestCase):
    """``config.json`` da v1.2.0 carrega preservando tudo + novas chaves."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "config.json")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, data) -> None:
        Path(self.path).write_text(json.dumps(data), encoding="utf-8")

    def test_v120_config_preserved_and_new_keys_defaulted(self):
        self._write(V12_CONFIG)
        cfg = ConfigManager(self.path)
        # Chaves antigas preservadas exatamente.
        self.assertEqual(cfg.get("assistant_name"), "Ohana")
        self.assertEqual(cfg.get("mic_sensitivity"), 1.5)
        self.assertEqual(cfg.get("vad_silence_seconds"), 1.0)
        self.assertEqual(cfg.get("notes_path"), "/home/usuario/Documents/BackseatAI_Notas.md")
        self.assertEqual(cfg.get("wake_word_aliases"), ["Ohana"])
        # v1.4.0: rotinas pré-feitas removidas e rotinas legadas (lista de
        # passos) descartadas -> o config v1.2.0 carrega com a aba Rotinas VAZIA.
        self.assertEqual(cfg.get("routines"), {})
        # Novas chaves preenchidas com os defaults (aparência idêntica à v1.2.0).
        self.assertEqual(cfg.get("ui_mode"), "island")
        self.assertEqual(cfg.get("island_color_primary"), "#09090B")
        self.assertEqual(cfg.get("island_color_secondary"), "#FFFFFF")
        # Chaves ausentes seguem vindo do DEFAULT_CONFIG.
        self.assertEqual(cfg.get("gemini_model"), DEFAULT_CONFIG["gemini_model"])

    def test_invalid_values_fall_back_to_defaults(self):
        data = dict(V12_CONFIG)
        data["ui_mode"] = "regenbogen"
        data["island_color_primary"] = "red"
        data["island_color_secondary"] = "#12345"
        self._write(data)
        cfg = ConfigManager(self.path)
        self.assertEqual(cfg.get("ui_mode"), "island")
        self.assertEqual(cfg.get("island_color_primary"), "#09090B")
        self.assertEqual(cfg.get("island_color_secondary"), "#FFFFFF")

    def test_valid_lowercase_hex_is_normalized_to_uppercase(self):
        data = dict(V12_CONFIG)
        data["ui_mode"] = "drip"
        data["island_color_primary"] = "#09090b"
        data["island_color_secondary"] = "#fff"
        self._write(data)
        cfg = ConfigManager(self.path)
        self.assertEqual(cfg.get("ui_mode"), "drip")
        self.assertEqual(cfg.get("island_color_primary"), "#09090B")
        self.assertEqual(cfg.get("island_color_secondary"), "#FFFFFF")

    def test_defaults_are_retrocompatible(self):
        self.assertIn("ui_mode", DEFAULT_CONFIG)
        self.assertIn("island_color_primary", DEFAULT_CONFIG)
        self.assertIn("island_color_secondary", DEFAULT_CONFIG)
        self.assertIn(DEFAULT_CONFIG["ui_mode"], VALID_UI_MODES)

    def test_custom_color_slots_default_to_nones(self):
        # config.json da v1.3.0 NÃO tem as chaves novas: viram N posições vazias.
        self._write(V12_CONFIG)
        cfg = ConfigManager(self.path)
        self.assertEqual(cfg.get("custom_primary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)
        self.assertEqual(cfg.get("custom_secondary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)

    def test_custom_color_slots_normalize_valid_invalid_and_pad(self):
        data = dict(V12_CONFIG)
        data["custom_primary_colors"] = ["#ff0000", "not-hex", None]
        data["custom_secondary_colors"] = ["#0a0b0c"]  # curta demais -> completa com None
        self._write(data)
        cfg = ConfigManager(self.path)
        self.assertEqual(
            cfg.get("custom_primary_colors"),
            ["#FF0000", None, None] + [None] * (CUSTOM_COLOR_SLOTS_COUNT - 3),
        )
        self.assertEqual(
            cfg.get("custom_secondary_colors"),
            ["#0A0B0C"] + [None] * (CUSTOM_COLOR_SLOTS_COUNT - 1),
        )

    def test_custom_color_slots_partial_preserves_and_completes(self):
        data = dict(V12_CONFIG)
        data["custom_primary_colors"] = ["#111111", "#222222", "#333333"]
        self._write(data)
        cfg = ConfigManager(self.path)
        slots = cfg.get("custom_primary_colors")
        self.assertEqual(len(slots), CUSTOM_COLOR_SLOTS_COUNT)
        self.assertEqual(slots[:3], ["#111111", "#222222", "#333333"])
        self.assertEqual(slots[3:], [None] * (CUSTOM_COLOR_SLOTS_COUNT - 3))

    def test_custom_color_slots_wrong_type_falls_back_to_all_nones(self):
        data = dict(V12_CONFIG)
        data["custom_primary_colors"] = "nope"
        data["custom_secondary_colors"] = {"a": 1}
        self._write(data)
        cfg = ConfigManager(self.path)
        self.assertEqual(cfg.get("custom_primary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)
        self.assertEqual(cfg.get("custom_secondary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)

    def test_custom_color_slots_truncate_extra_and_persist(self):
        data = dict(V12_CONFIG)
        data["custom_primary_colors"] = ["#%02X0000" % i for i in range(10)]  # 10 itens
        self._write(data)
        cfg = ConfigManager(self.path)
        self.assertEqual(
            cfg.get("custom_primary_colors"),
            ["#%02X0000" % i for i in range(CUSTOM_COLOR_SLOTS_COUNT)],
        )
        # Persistência com TODOS os slots preenchidos.
        full = ["#%06X" % (0x111111 * (i + 1)) for i in range(CUSTOM_COLOR_SLOTS_COUNT)]
        cfg.set("custom_secondary_colors", full)
        cfg.save()
        reloaded = ConfigManager(self.path)
        self.assertEqual(reloaded.get("custom_secondary_colors"), full)
        self.assertEqual(len(reloaded.get("custom_secondary_colors")), CUSTOM_COLOR_SLOTS_COUNT)

    def test_load_never_mutates_default_config_slots(self):
        self._write(V12_CONFIG)
        cfg = ConfigManager(self.path)
        cfg._config["custom_primary_colors"][0] = "#FF0000"
        cfg._config["custom_secondary_colors"][-1] = "#00FF00"
        self.assertEqual(DEFAULT_CONFIG["custom_primary_colors"], [None] * CUSTOM_COLOR_SLOTS_COUNT)
        self.assertEqual(DEFAULT_CONFIG["custom_secondary_colors"], [None] * CUSTOM_COLOR_SLOTS_COUNT)


def _make_sidebar(ui_mode: str, position: str, primary: str = "#09090B", secondary: str = "#FFFFFF"):
    config = ConfigManager("/dev/null/backseatai-style-test.json")
    config._config = dict(DEFAULT_CONFIG)
    config._config["ui_mode"] = ui_mode
    config._config["island_position"] = position
    config._config["island_color_primary"] = primary
    config._config["island_color_secondary"] = secondary
    sidebar = SidebarWindow(config, object())
    return config, sidebar


class DockEdgeAndPanelPathTests(unittest.TestCase):
    """Funções puras de geometria (``dock_edge`` + ``QPainterPath``)."""

    def test_dock_edge_island_is_always_none(self):
        for position in ("top_left", "top_center", "top_right", "middle_left",
                         "middle_right", "bottom_left", "bottom_right"):
            self.assertIsNone(dock_edge_for_position(position, "island"))

    def test_dock_edge_drip_top_group(self):
        for position in ("top_left", "top_center", "top_right"):
            self.assertEqual(dock_edge_for_position(position, "drip"), "top")

    def test_dock_edge_drip_bottom_and_middle(self):
        self.assertEqual(dock_edge_for_position("bottom_left", "drip"), "bottom")
        self.assertEqual(dock_edge_for_position("bottom_right", "drip"), "bottom")
        self.assertEqual(dock_edge_for_position("middle_left", "drip"), "left")
        self.assertEqual(dock_edge_for_position("middle_right", "drip"), "right")

    def test_build_panel_path_is_valid_for_all_edges_and_sizes(self):
        from PySide6.QtCore import QRectF

        for width, height in ((270, 50), (270, 330)):
            for edge in (None, "top", "bottom", "left", "right"):
                rect = QRectF(0.0, 0.0, float(width), float(height))
                path = build_panel_path(rect, edge)
                self.assertIsInstance(path, QPainterPath)
                self.assertGreater(path.elementCount(), 0, f"{edge} {width}x{height}")
                self.assertFalse(path.boundingRect().isEmpty())
                border = build_panel_border_path(rect, edge)
                self.assertGreater(border.elementCount(), 0)

    def test_island_path_matches_four_rounded_corners(self):
        from PySide6.QtCore import QRectF

        path = build_panel_path(QRectF(0, 0, 270, 50), None)
        # Um retângulo de 4 cantos arredondados cobre a caixa inteira.
        self.assertAlmostEqual(path.boundingRect().width(), 270.0, places=1)
        self.assertAlmostEqual(path.boundingRect().height(), 50.0, places=1)


class AnchorRectDockTests(unittest.TestCase):
    """``SidebarWindow._anchor_rect`` — Ilha preservada e Gota colada nas bordas."""

    def tearDown(self):
        for attr in ("sidebar",):
            sidebar = getattr(self, attr, None)
            if sidebar is not None:
                sidebar.close()

    def _available(self):
        screen = QGuiApplication.primaryScreen()
        return screen.availableGeometry(), screen.geometry()

    def test_drip_top_left_is_glued_to_top_with_lateral_margin(self):
        config, self.sidebar = _make_sidebar("drip", "top_left")
        available, _full = self._available()
        edge = int(config.get("island_edge_margin", 14))
        rect = self.sidebar._anchor_rect(270, 50)
        self.assertEqual(self.sidebar._dock_edge, "top")
        # Colado no topo (sem +40 nem island_top_margin) e deslocado da esquerda.
        self.assertEqual(rect.y(), available.top())
        self.assertEqual(rect.x(), available.left() + edge)

    def test_drip_top_center_and_top_right_glued_to_top(self):
        available, _full = self._available()
        for position in ("top_center", "top_right"):
            config, sidebar = _make_sidebar("drip", position)
            try:
                rect = sidebar._anchor_rect(270, 50)
                self.assertEqual(rect.y(), available.top(), position)
            finally:
                sidebar.close()

    def test_drip_bottom_group_glued_to_bottom(self):
        available, _full = self._available()
        for position in ("bottom_left", "bottom_right"):
            config, sidebar = _make_sidebar("drip", position)
            try:
                self.assertEqual(sidebar._dock_edge, "bottom")
                rect = sidebar._anchor_rect(270, 50)
                self.assertEqual(rect.y(), available.bottom() - 50 + 1, position)
            finally:
                sidebar.close()

    def test_drip_middle_group_glued_to_side(self):
        available, _full = self._available()
        _config, sidebar = _make_sidebar("drip", "middle_left")
        try:
            self.assertEqual(sidebar._dock_edge, "left")
            rect = sidebar._anchor_rect(270, 50)
            self.assertEqual(rect.x(), available.left())
        finally:
            sidebar.close()
        _config, sidebar = _make_sidebar("drip", "middle_right")
        try:
            self.assertEqual(sidebar._dock_edge, "right")
            rect = sidebar._anchor_rect(270, 50)
            self.assertEqual(rect.x(), available.right() - 270 + 1)
        finally:
            sidebar.close()

    def test_island_mode_preserves_previous_behavior(self):
        config, self.sidebar = _make_sidebar("island", "top_center")
        config._config["island_top_margin"] = 0
        available, full = self._available()
        self.sidebar._dock_edge = None
        rect = self.sidebar._anchor_rect(270, 50)
        expected_top = available.top() + (40 if available.top() == full.top() else 0)
        self.assertEqual(rect.y(), expected_top)
        self.assertEqual(rect.y(), self.sidebar._anchor_rect(270, 50).y())


class SidebarThemeUITests(unittest.TestCase):
    """``SidebarWindow`` aplicando tema e alternando Ilha/Gota (offscreen)."""

    def test_sidebar_applies_theme_and_toggles_modes(self):
        config, sidebar = _make_sidebar("island", "top_center", "#F4F4F5", "#8B5CF6")
        try:
            self.assertEqual(sidebar._palette.primary, "#F4F4F5")
            self.assertEqual(sidebar._palette.secondary, "#8B5CF6")
            # O visualizador recebe a paleta (barras ativas = secondary).
            self.assertIsInstance(sidebar._visualizer, AudioVisualizerWidget)
            self.assertEqual(sidebar._visualizer._palette.secondary, "#8B5CF6")
            self.assertIsNone(sidebar._dock_edge)
            # Alterna para Gota e mantém o efeito "sanfona" funcionando.
            config.set("ui_mode", "drip")
            sidebar.apply_settings()
            self.assertEqual(sidebar._dock_edge, "top")
            self.assertIsInstance(sidebar._panel, IslandPanel)
            sidebar.set_state("listening")
            self.assertEqual(sidebar._visualizer._state, "listening")
            self.assertTrue(sidebar._visualizer._timer.isActive())
            sidebar.set_state("idle")
            self.assertFalse(sidebar._visualizer._timer.isActive())
            # Volta para Ilha (hot-reload sem exceções).
            config.set("ui_mode", "island")
            sidebar.apply_settings()
            self.assertIsNone(sidebar._dock_edge)
        finally:
            sidebar.close()

    def test_sidebar_buttons_remain_clickable_in_drip_light_theme(self):
        _config, sidebar = _make_sidebar("drip", "top_left", "#F4F4F5", "#EF4444")
        try:
            self.assertEqual(sidebar._close_btn.size(), sidebar._mute_btn.size())
            self.assertEqual(sidebar._close_btn.width(), sidebar._close_btn.height())
            sidebar._mute_btn.click()
            sidebar._icon_btn.click()
            sidebar._input.setText("teste")
            sidebar._send_button.click()
            sidebar._close_btn.click()
            APP.processEvents()
            self.assertIsNotNone(getattr(sidebar, "_close_popup", None))
        finally:
            sidebar.close()


class SettingsDialogStyleUITests(unittest.TestCase):
    """Aba "Estilo" do ``SettingsDialog`` (seletor, presets, hex, restaurar/cancelar)."""

    class _FakeOS:
        def set_autostart(self, enabled: bool) -> None:  # noqa: D401
            return None

    def _new_config(self) -> ConfigManager:
        cfg = ConfigManager("/dev/null/backseatai-style-test.json")
        cfg._config = dict(DEFAULT_CONFIG)
        return cfg

    def test_dialog_has_estilo_tab_with_all_controls(self):
        dlg = SettingsDialog(self._new_config(), object())
        try:
            titles = [dlg._tabs.tabText(i) for i in range(dlg._tabs.count())]
            self.assertIn("Estilo", titles)
            self.assertEqual(titles.index("Estilo"), titles.index("Geral") + 1)
            self.assertTrue(dlg.btn_mode_island.isChecked())
            self.assertFalse(dlg.btn_mode_drip.isChecked())
            self.assertEqual(len(dlg.primary_swatches), len(COLOR_PRESETS))
            self.assertEqual(len(dlg.secondary_swatches), len(COLOR_PRESETS))
            self.assertIn("#09090B", dlg.primary_swatches)
            self.assertIn("#8B5CF6", dlg.secondary_swatches)
            # Controles de posição/margem movidos para "Estilo" com os mesmos nomes.
            self.assertEqual(
                set(dlg.position_buttons),
                {"top_left", "top_center", "top_right", "middle_left", "middle_right", "bottom_left", "bottom_right"},
            )
            self.assertEqual(dlg.spin_island_margin.minimum(), 0)
            self.assertIsNotNone(dlg.btn_restore_style)
        finally:
            dlg.close()

    def test_drip_mode_disables_margin_and_notes_it(self):
        cfg = self._new_config()
        dlg = SettingsDialog(cfg, object())
        try:
            dlg.btn_mode_drip.click()
            self.assertEqual(cfg.get("ui_mode"), "drip")
            self.assertFalse(dlg.spin_island_margin.isEnabled())
            self.assertIn("Ilha", dlg.lbl_margin_note.text())
            dlg.btn_mode_island.click()
            self.assertTrue(dlg.spin_island_margin.isEnabled())
        finally:
            dlg.close()

    def test_hex_field_accepts_valid_and_ignores_invalid(self):
        cfg = self._new_config()
        dlg = SettingsDialog(cfg, object())
        try:
            # Hex inválido: não aplica na ilha e sinaliza visualmente.
            dlg.edt_primary_color.setText("nao-e-hex")
            self.assertEqual(cfg.get("island_color_primary"), "#09090B")
            self.assertEqual(dlg.lbl_primary_warn.text(), "HEX inválido")
            # Hex válido em minúsculas: normaliza e aplica ao vivo.
            dlg.edt_primary_color.setText("#8b5cf6")
            self.assertEqual(cfg.get("island_color_primary"), "#8B5CF6")
            self.assertEqual(dlg.lbl_primary_warn.text(), "")
            # Swatch correspondente fica marcado; preview atualizado.
            self.assertTrue(dlg.primary_swatches["#8B5CF6"].isChecked())
            self.assertIn("#8B5CF6", dlg.lbl_primary_preview.styleSheet())
        finally:
            dlg.close()

    def test_secondary_hex_field_live_preview_reaches_sidebar(self):
        cfg = self._new_config()
        cfg._config["island_color_primary"] = "#FFFFFF"
        sidebar = SidebarWindow(cfg, object())
        dlg = SettingsDialog(cfg, object())
        emitted = []
        dlg.style_changed.connect(lambda: emitted.append(1))
        dlg.style_changed.connect(sidebar.apply_settings)  # igual ao wiring do main.py
        try:
            for hexv in ("#22C55E", "#00FFFF", "#1E3A8A"):
                before = len(emitted)
                dlg.edt_secondary_color.setText(hexv)
                self.assertEqual(len(emitted), before + 1)               # dispara style_changed
                self.assertEqual(cfg.get("island_color_secondary"), hexv)
                self.assertEqual(dlg.edt_secondary_color.text(), hexv)   # campo não sobrescrito
                accent = sidebar._palette.accent_on_primary
                self.assertGreaterEqual(contrast_ratio("#FFFFFF", accent), 3.0)
                self.assertNotEqual(accent.upper(), "#FFFFFF")
            # A matiz chega à barra: verde continua verde no acento aplicado.
            dlg.edt_secondary_color.setText("#22C55E")
            gr, gg, gb = hex_to_rgb(sidebar._palette.accent_on_primary)
            self.assertGreater(gg, gr)
            self.assertGreater(gg, gb)
            # Consistência com a primária: o '#' é opcional nos dois campos.
            dlg.edt_primary_color.setText("22C55E")
            self.assertEqual(cfg.get("island_color_primary"), "#22C55E")
            # Limpar o campo restaura o preview (não fica preso no vermelho de inválido).
            dlg.edt_secondary_color.setText("")
            self.assertEqual(dlg.lbl_secondary_warn.text(), "")
            self.assertNotIn("#2A1414", dlg.lbl_secondary_preview.styleSheet())
        finally:
            dlg.close()
            sidebar.close()

    def test_restore_default_style(self):
        cfg = self._new_config()
        cfg._config["ui_mode"] = "drip"
        cfg._config["island_color_primary"] = "#EF4444"
        cfg._config["island_color_secondary"] = "#22C55E"
        dlg = SettingsDialog(cfg, object())
        try:
            dlg._restore_default_style()
            self.assertEqual(cfg.get("ui_mode"), "island")
            self.assertEqual(cfg.get("island_color_primary"), "#09090B")
            self.assertEqual(cfg.get("island_color_secondary"), "#FFFFFF")
            self.assertTrue(dlg.btn_mode_island.isChecked())
        finally:
            dlg.close()

    def test_cancel_does_not_persist_style_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "config.json")
            data = dict(DEFAULT_CONFIG)
            data["ui_mode"] = "island"
            data["island_color_primary"] = "#09090B"
            data["island_color_secondary"] = "#FFFFFF"
            Path(path).write_text(json.dumps(data), encoding="utf-8")
            cfg = ConfigManager(path)
            dlg = SettingsDialog(cfg, object())
            try:
                dlg.btn_mode_drip.click()
                dlg._apply_color("primary", "#EF4444")
                self.assertEqual(cfg.get("ui_mode"), "drip")
                self.assertEqual(cfg.get("island_color_primary"), "#EF4444")
                # Cancelar restaura a memória E não grava no disco.
                dlg.reject()
                self.assertEqual(cfg.get("ui_mode"), "island")
                self.assertEqual(cfg.get("island_color_primary"), "#09090B")
                reloaded = ConfigManager(path)
                self.assertEqual(reloaded.get("ui_mode"), "island")
                self.assertEqual(reloaded.get("island_color_primary"), "#09090B")
                self.assertEqual(reloaded.get("island_color_secondary"), "#FFFFFF")
            finally:
                dlg.close()

    def test_save_persists_valid_style_and_ignores_invalid_hex(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "config.json")
            Path(path).write_text(json.dumps(dict(DEFAULT_CONFIG)), encoding="utf-8")
            cfg = ConfigManager(path)
            dlg = SettingsDialog(cfg, self._FakeOS())
            try:
                dlg.btn_mode_drip.click()
                dlg._apply_color("primary", "#22C55E")
                dlg.edt_secondary_color.setText("zzzzzz")  # inválido -> mantém #FFFFFF
                dlg._on_save()
                reloaded = None
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    APP.processEvents()
                    reloaded = json.loads(Path(path).read_text(encoding="utf-8"))
                    if reloaded.get("ui_mode") == "drip" and reloaded.get("island_color_primary") == "#22C55E":
                        break
                    time.sleep(0.02)
                self.assertEqual(reloaded.get("ui_mode"), "drip")
                self.assertEqual(reloaded.get("island_color_primary"), "#22C55E")
                self.assertEqual(reloaded.get("island_color_secondary"), "#FFFFFF")
            finally:
                dlg.close()
    # ------------------------------------------------------------------ #
    # Bloquinhos customizáveis (CUSTOM_COLOR_SLOTS_COUNT por seção, grade 4x2)
    # ------------------------------------------------------------------ #
    def _dialog_with_sidebar(self, **config_overrides):
        cfg = self._new_config()
        for key, value in config_overrides.items():
            cfg._config[key] = value
        sidebar = SidebarWindow(cfg, object())
        dlg = SettingsDialog(cfg, object())
        dlg.style_changed.connect(sidebar.apply_settings)
        dlg.position_changed.connect(sidebar.apply_settings)
        return cfg, dlg, sidebar

    @staticmethod
    def _slots(*values):
        """Lista canônica de ``CUSTOM_COLOR_SLOTS_COUNT`` slots com os valores dados."""
        given = list(values)
        return given + [None] * (CUSTOM_COLOR_SLOTS_COUNT - len(given))

    def test_dialog_exposes_custom_slots_grid_4x2(self):
        dlg = SettingsDialog(self._new_config(), object())
        try:
            for buttons in (dlg.custom_primary_slots, dlg.custom_secondary_slots):
                self.assertEqual(len(buttons), CUSTOM_COLOR_SLOTS_COUNT)
                grid = buttons[0].parentWidget().layout()
                self.assertEqual(grid.columnCount(), 4)
                self.assertEqual(grid.rowCount(), 2)
                for index, button in enumerate(buttons):
                    self.assertEqual((button.width(), button.height()), (26, 26))
                    self.assertTrue(button.isCheckable())
                    row, col, _rs, _cs = grid.getItemPosition(grid.indexOf(button))
                    self.assertEqual((row, col), (index // 4, index % 4), index)
        finally:
            dlg.close()

    def test_empty_slot_selects_without_changing_active_color(self):
        cfg = self._new_config()
        before = cfg.get("island_color_primary")
        dlg = SettingsDialog(cfg, object())
        try:
            dlg._on_slot_clicked("primary", 1)
            self.assertEqual(dlg._selected_custom_slot["primary"], 1)
            self.assertTrue(dlg.custom_primary_slots[1].isChecked())
            self.assertEqual(cfg.get("island_color_primary"), before)
        finally:
            dlg.close()

    def test_hex_text_with_selected_slot_updates_slot_and_bar(self):
        cfg, dlg, sidebar = self._dialog_with_sidebar(custom_primary_colors=self._slots("#111111"))
        try:
            dlg._on_slot_clicked("primary", 0)
            dlg.edt_primary_color.setText("#22c55e")
            self.assertEqual(cfg.get("custom_primary_colors")[0], "#22C55E")
            self.assertEqual(cfg.get("island_color_primary"), "#22C55E")
            self.assertEqual(sidebar._palette.primary, "#22C55E")
            self.assertTrue(dlg.custom_primary_slots[0].isChecked())
            self.assertIn("#22C55E", dlg.custom_primary_slots[0].styleSheet())
        finally:
            dlg.close()
            sidebar.close()

    def test_partial_invalid_text_does_not_wipe_selected_slot(self):
        cfg, dlg, extra_sidebar = self._dialog_with_sidebar(custom_primary_colors=self._slots("#22C55E"))
        try:
            dlg._on_slot_clicked("primary", 0)
            dlg.edt_primary_color.setText("#22")  # parcial/inválido
            self.assertEqual(cfg.get("custom_primary_colors")[0], "#22C55E")
            self.assertEqual(dlg.lbl_primary_warn.text(), "HEX inválido")
        finally:
            dlg.close()
            extra_sidebar.close()


    def test_return_in_hex_does_not_close_dialog_and_fills_first_empty_slot(self):
        cfg = self._new_config()
        dlg = SettingsDialog(cfg, object())
        try:
            dlg.show()
            APP.processEvents()
            dlg.edt_primary_color.setText("#123456")
            QTest.keyClick(dlg.edt_primary_color, Qt.Key.Key_Return)
            APP.processEvents()
            self.assertTrue(dlg.isVisible())   # Enter NÃO fechou o diálogo
            self.assertEqual(dlg.result(), 0)  # não foi aceito
            self.assertEqual(cfg.get("custom_primary_colors"), self._slots("#123456"))
            self.assertEqual(dlg._selected_custom_slot["primary"], 0)
            self.assertTrue(dlg.custom_primary_slots[0].isChecked())
        finally:
            dlg.close()

    def test_return_selects_existing_slot_without_duplication(self):
        cfg = self._new_config()
        cfg._config["custom_primary_colors"] = self._slots("#22C55E")
        dlg = SettingsDialog(cfg, object())
        try:
            dlg.show()
            APP.processEvents()
            dlg.edt_primary_color.setText("#22c55e")
            QTest.keyClick(dlg.edt_primary_color, Qt.Key.Key_Return)
            self.assertEqual(cfg.get("custom_primary_colors"), self._slots("#22C55E"))
            self.assertEqual(dlg._selected_custom_slot["primary"], 0)
        finally:
            dlg.close()

    def test_return_when_all_eight_slots_full_shows_hint_without_overwrite(self):
        full = ["#%06X" % (0x111111 * (i + 1)) for i in range(CUSTOM_COLOR_SLOTS_COUNT)]
        cfg = self._new_config()
        cfg._config["custom_primary_colors"] = list(full)
        dlg = SettingsDialog(cfg, object())
        try:
            dlg.show()
            APP.processEvents()
            dlg.edt_primary_color.setText("#ABCDEF")
            QTest.keyClick(dlg.edt_primary_color, Qt.Key.Key_Return)
            self.assertEqual(cfg.get("custom_primary_colors"), full)  # nenhum sobrescrito
            self.assertNotIn("#ABCDEF", cfg.get("custom_primary_colors"))
            self.assertEqual(dlg.lbl_primary_warn.text(), "Clique em um bloquinho para substituir")
            self.assertTrue(dlg.isVisible())
        finally:
            dlg.close()

    def test_clicking_filled_slot_applies_color_to_sidebar(self):
        cfg, dlg, sidebar = self._dialog_with_sidebar(custom_secondary_colors=self._slots("#EC4899"))
        try:
            dlg._on_slot_clicked("secondary", 0)
            self.assertEqual(cfg.get("island_color_secondary"), "#EC4899")
            self.assertEqual(dlg.edt_secondary_color.text(), "#EC4899")
            self.assertIn("#EC4899", dlg.lbl_secondary_preview.styleSheet())
            self.assertEqual(sidebar._palette.secondary, "#EC4899")
            self.assertTrue(dlg.custom_secondary_slots[0].isChecked())
        finally:
            dlg.close()
            sidebar.close()

    def test_preset_click_unchecks_slot_without_overwriting(self):
        cfg = self._new_config()
        cfg._config["custom_primary_colors"] = self._slots("#22C55E")
        dlg = SettingsDialog(cfg, object())
        try:
            dlg._on_slot_clicked("primary", 0)
            self.assertEqual(dlg._selected_custom_slot["primary"], 0)
            dlg._on_preset_clicked("primary", "#3B82F6")
            self.assertIsNone(dlg._selected_custom_slot["primary"])
            self.assertFalse(dlg.custom_primary_slots[0].isChecked())
            self.assertEqual(cfg.get("custom_primary_colors"), self._slots("#22C55E"))
            self.assertEqual(cfg.get("island_color_primary"), "#3B82F6")
        finally:
            dlg.close()

    def test_right_click_clears_slot_to_empty(self):
        cfg = self._new_config()
        cfg._config["custom_secondary_colors"] = self._slots("#EC4899")
        dlg = SettingsDialog(cfg, object())
        try:
            dlg._clear_custom_slot("secondary", 0)
            self.assertEqual(cfg.get("custom_secondary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)
            self.assertIn("#1E1E24", dlg.custom_secondary_slots[0].styleSheet())
        finally:
            dlg.close()

    def test_last_slot_index_seven_click_edit_clear_and_rollback(self):
        last = CUSTOM_COLOR_SLOTS_COUNT - 1  # índice 7
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "config.json")
            Path(path).write_text(json.dumps(dict(DEFAULT_CONFIG)), encoding="utf-8")
            cfg = ConfigManager(path)
            dlg = SettingsDialog(cfg, object())
            try:
                # Clique no último slot (vazio) seleciona sem mudar a cor ativa.
                before = cfg.get("island_color_primary")
                dlg._on_slot_clicked("primary", last)
                self.assertEqual(dlg._selected_custom_slot["primary"], last)
                self.assertTrue(dlg.custom_primary_slots[last].isChecked())
                self.assertEqual(cfg.get("island_color_primary"), before)
                # Editar o #HEX grava no último slot.
                dlg.edt_primary_color.setText("#7F00FF")
                self.assertEqual(cfg.get("custom_primary_colors")[last], "#7F00FF")
                # Botão direito limpa o último slot.
                dlg._clear_custom_slot("primary", last)
                self.assertIsNone(cfg.get("custom_primary_colors")[last])
                # Preenche de novo e cancela: rollback completo (sem tocar no disco).
                dlg._on_slot_clicked("primary", last)
                dlg.edt_primary_color.setText("#102030")
                self.assertEqual(cfg.get("custom_primary_colors")[last], "#102030")
                dlg.reject()
                self.assertEqual(cfg.get("custom_primary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)
                reloaded = ConfigManager(path)
                self.assertEqual(
                    reloaded.get("custom_primary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT
                )
            finally:
                dlg.close()

    def test_reject_rolls_back_slots_without_persisting(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "config.json")
            Path(path).write_text(json.dumps(dict(DEFAULT_CONFIG)), encoding="utf-8")
            cfg = ConfigManager(path)
            dlg = SettingsDialog(cfg, object())
            try:
                dlg.edt_primary_color.setText("#123456")
                QTest.keyClick(dlg.edt_primary_color, Qt.Key.Key_Return)
                self.assertEqual(cfg.get("custom_primary_colors"), self._slots("#123456"))
                dlg.reject()
                self.assertEqual(cfg.get("custom_primary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT)
                reloaded = ConfigManager(path)
                self.assertEqual(
                    reloaded.get("custom_primary_colors"), [None] * CUSTOM_COLOR_SLOTS_COUNT
                )
            finally:
                dlg.close()

    def test_restore_default_style_preserves_slots(self):
        cfg = self._new_config()
        cfg._config["custom_primary_colors"] = self._slots("#22C55E", "#3B82F6")
        cfg._config["custom_secondary_colors"] = self._slots("#EF4444")
        cfg._config["ui_mode"] = "drip"
        cfg._config["island_color_primary"] = "#EF4444"
        dlg = SettingsDialog(cfg, object())
        try:
            dlg._on_slot_clicked("primary", 0)
            dlg._restore_default_style()
            self.assertEqual(cfg.get("ui_mode"), "island")
            self.assertEqual(cfg.get("island_color_primary"), "#09090B")
            self.assertEqual(cfg.get("island_color_secondary"), "#FFFFFF")
            self.assertEqual(cfg.get("custom_primary_colors"), self._slots("#22C55E", "#3B82F6"))
            self.assertEqual(cfg.get("custom_secondary_colors"), self._slots("#EF4444"))
            self.assertIsNone(dlg._selected_custom_slot["primary"])
        finally:
            dlg.close()




class AccentVisibilityUITests(unittest.TestCase):
    """Garante que a cor secundária fica visível em tempo real (repouso incluso)."""

    def tearDown(self):
        sidebar = getattr(self, "sidebar", None)
        if sidebar is not None:
            sidebar.close()

    def test_mic_visualizer_and_border_follow_secondary_on_white(self):
        _config, self.sidebar = _make_sidebar("island", "top_center", "#FFFFFF", "#EF4444")
        sidebar = self.sidebar
        self.assertEqual(sidebar._palette.accent_on_primary, "#EF4444")
        # Microfone DESMUTADO: ícone realmente desenhado no acento (vermelho).
        sidebar.set_muted(False)
        self.assertEqual(sidebar._mute_icon_color(False), "#EF4444")
        img = sidebar._microphone_icon(False).pixmap(32, 32).toImage()
        sample = img.pixelColor(12, 12)
        self.assertNotEqual(sample.alpha(), 0)          # não é transparente/apagado
        self.assertGreater(sample.red(), sample.blue())  # vermelho dominante
        # Microfone MUTADO: alerta com contraste garantido (nunca branco sobre branco).
        sidebar.set_muted(True)
        muted = sidebar._mute_icon_color(True)
        self.assertNotEqual(muted.upper(), "#FFFFFF")
        self.assertGreaterEqual(contrast_ratio("#FFFFFF", muted), 3.0)
        # Sanfona: repouso usa o acento (alpha ~135); ativo em alpha 255.
        sidebar.set_state("idle")
        self.assertEqual(sidebar._visualizer._bar_color("idle").name().upper(), "#EF4444")
        self.assertEqual(sidebar._visualizer._bar_color("idle").alpha(), 135)
        self.assertEqual(sidebar._visualizer._bar_color("listening").alpha(), 255)
        # Borda em repouso da casca reflete o acento (troca visível sem falar).
        self.assertEqual(sidebar._palette.border_idle.upper(), "#EF4444")

    def test_switching_secondary_to_white_never_matches_background(self):
        config, self.sidebar = _make_sidebar("island", "top_center", "#FFFFFF", "#EF4444")
        sidebar = self.sidebar
        red_icon = sidebar._microphone_icon(False).pixmap(32, 32).toImage()
        # Secundária branca sobre primária branca -> fallback automático escuro.
        config.set("island_color_secondary", "#FFFFFF")
        sidebar.set_muted(False)
        sidebar.apply_settings()
        self.assertEqual(sidebar._palette.accent_on_primary, "#09090B")
        self.assertNotEqual(sidebar._mute_icon_color(False).upper(), "#FFFFFF")
        self.assertNotEqual(sidebar._visualizer._bar_color("idle").name().upper(), "#FFFFFF")
        self.assertEqual(sidebar._visualizer._bar_color("idle").alpha(), 135)
        self.assertNotEqual(sidebar._palette.border_idle.upper(), "#FFFFFF")
        # O ícone do microfone é REGERADO no hot-reload (não fica com a cor antiga).
        dark_icon = sidebar._microphone_icon(False).pixmap(32, 32).toImage()
        self.assertNotEqual(red_icon, dark_icon)


class VersionLiteralTests(unittest.TestCase):
    """Garante que o literal ``"1.0.0"`` de ``core/version.py`` segue intacto."""

    def test_version_placeholder_literal_is_intact(self):
        version_path = Path(__file__).resolve().parent.parent / "core" / "version.py"
        content = version_path.read_text(encoding="utf-8")
        self.assertIn('__version__ = "1.0.0"', content)


if __name__ == "__main__":
    unittest.main()





