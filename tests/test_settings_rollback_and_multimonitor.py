"""Regressões da v1.3.2: rollback do SettingsDialog reutilizado, animação
interrompida e fallback multi-monitor (monitor secundário desconectado).

Cobrem 100% offline (``QT_QPA_PLATFORM=offscreen``):
  - Bug #1: um bloquinho de cor salvo numa abertura NUNCA desaparece quando o
    diálogo é reaberto (a MESMA instância, via ``reload_from_config()``), a cor
    é trocada e o usuário sai sem salvar (Cancelar / Esc / botão X);
  - ``ui_mode`` (Ilha <-> Notch): o Cancelar volta ao ÚLTIMO valor SALVO, nunca
    ao baseline da primeira abertura;
  - alteração externa de ``island_custom_position`` (arraste da barra) feita
    entre duas aberturas é preservada no Cancelar;
  - animação de geometria interrompida no meio (``collapse()``/``expand()``
    seguidos de ``apply_settings()``) nunca deixa um callback ``finished``
    atrasado escondendo o Log;
  - ``island_custom_position`` 100% fora de todos os monitores ativos
    (``x = 9999`` / ``x = -9999``) cai no preset, com a barra sempre visível.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from core.config_manager import CUSTOM_COLOR_SLOTS_COUNT, ConfigManager, DEFAULT_CONFIG
from ui.settings_dialog import SettingsDialog
from ui.sidebar import SidebarWindow

APP = QApplication.instance() or QApplication([])

LAST_SLOT = CUSTOM_COLOR_SLOTS_COUNT - 1  # índice 7


class _FakeOS:
    """``os_adapter`` mínimo: ``_on_save()`` só chama ``set_autostart``."""

    def set_autostart(self, enabled: bool) -> None:
        return None


def _wait_for_disk(path: str, predicate, timeout: float = 5.0) -> dict:
    """Aguarda a thread ``BackseatSettingsSave`` gravar o ``config.json``."""
    data: dict = {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        APP.processEvents()
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if data and predicate(data):
            break
        time.sleep(0.02)
    APP.processEvents()
    return data


def _wait_dialog_enabled(dlg, timeout: float = 5.0) -> None:
    """Entrega o ``save_finished`` (thread -> GUI) e espera o diálogo reabilitar."""
    deadline = time.time() + timeout
    while time.time() < deadline and not dlg.isEnabled():
        APP.processEvents()
        time.sleep(0.01)
    APP.processEvents()


def _wait_animation_finished(sidebar, timeout: float = 3.0) -> None:
    """Processa eventos até a animação de geometria terminar (``_anim`` None)."""
    deadline = time.time() + timeout
    while time.time() < deadline and sidebar._anim is not None:
        APP.processEvents()
        time.sleep(0.01)
    APP.processEvents()


class _ConfigCase(unittest.TestCase):
    """Base com ``config.json`` real em diretório temporário."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "config.json")
        Path(self.path).write_text(json.dumps(copy.deepcopy(DEFAULT_CONFIG)), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _config(self) -> ConfigManager:
        return ConfigManager(self.path)

    @staticmethod
    def _slots(*values) -> list:
        given = list(values)
        return given + [None] * (CUSTOM_COLOR_SLOTS_COUNT - len(given))


class SettingsRollbackBug1RegressionTests(_ConfigCase):
    """Fluxo real de 3 aberturas reutilizando a MESMA instância do diálogo."""

    def test_saved_slots_survive_reopen_change_and_cancel_across_openings(self):
        cfg = self._config()
        dlg = SettingsDialog(cfg, _FakeOS())
        try:
            # ---------------- Abertura 1 ----------------
            # Preenche Primária[0] e Secundária[7] digitando (SEM Enter) e SALVA.
            dlg._on_slot_clicked("primary", 0)
            dlg.edt_primary_color.setText("#36454F")
            dlg._on_slot_clicked("secondary", LAST_SLOT)
            dlg.edt_secondary_color.setText("#A1B2C3")
            self.assertEqual(cfg.get("custom_primary_colors")[0], "#36454F")
            self.assertEqual(cfg.get("custom_secondary_colors")[LAST_SLOT], "#A1B2C3")

            dlg._on_save()
            saved = _wait_for_disk(
                self.path,
                lambda d: d.get("custom_primary_colors", [None])[0] == "#36454F"
                and d.get("custom_secondary_colors", [None])[LAST_SLOT] == "#A1B2C3",
            )
            self.assertEqual(saved["custom_primary_colors"][0], "#36454F")
            self.assertEqual(saved["custom_secondary_colors"][LAST_SLOT], "#A1B2C3")
            _wait_dialog_enabled(dlg)

            # ---------------- Abertura 2 (mesma instância) ----------------
            dlg.reload_from_config()
            # A UI mostra os bloquinhos preenchidos, nenhum selecionado.
            self.assertIn("#36454F", dlg.custom_primary_slots[0].styleSheet())
            self.assertIn("#A1B2C3", dlg.custom_secondary_slots[LAST_SLOT].styleSheet())
            self.assertIsNone(dlg._selected_custom_slot["primary"])
            self.assertIsNone(dlg._selected_custom_slot["secondary"])
            # Troca as duas cores e sai SEM salvar (Cancelar/Esc/X -> reject()).
            dlg._on_slot_clicked("primary", 0)
            dlg.edt_primary_color.setText("#FF00FF")
            dlg._on_slot_clicked("secondary", LAST_SLOT)
            dlg.edt_secondary_color.setText("#010203")
            self.assertEqual(cfg.get("custom_primary_colors")[0], "#FF00FF")
            self.assertEqual(cfg.get("custom_secondary_colors")[LAST_SLOT], "#010203")

            dlg.reject()

            # Rollback em MEMÓRIA volta ao que foi salvo na Abertura 1.
            self.assertEqual(cfg.get("custom_primary_colors")[0], "#36454F")
            self.assertEqual(cfg.get("custom_secondary_colors")[LAST_SLOT], "#A1B2C3")
            self.assertEqual(cfg.get("island_color_primary"), "#36454F")
            self.assertEqual(cfg.get("island_color_secondary"), "#A1B2C3")
            self.assertIn("#36454F", dlg.custom_primary_slots[0].styleSheet())
            self.assertIn("#A1B2C3", dlg.custom_secondary_slots[LAST_SLOT].styleSheet())
            self.assertIsNone(dlg._selected_custom_slot["primary"])
            self.assertIsNone(dlg._selected_custom_slot["secondary"])

            # reject() NUNCA grava em disco: o arquivo segue com o que foi salvo.
            on_disk = json.loads(Path(self.path).read_text(encoding="utf-8"))
            self.assertEqual(on_disk["custom_primary_colors"][0], "#36454F")
            self.assertEqual(on_disk["custom_secondary_colors"][LAST_SLOT], "#A1B2C3")

            # Um config.save() de OUTRA origem (ex.: arrastar a barra) depois do
            # reject NÃO pode apagar os bloquinhos salvos.
            cfg.set("island_top_margin", 21)
            cfg.save()
            after_other_save = json.loads(Path(self.path).read_text(encoding="utf-8"))
            self.assertEqual(after_other_save["custom_primary_colors"][0], "#36454F")
            self.assertEqual(after_other_save["custom_secondary_colors"][LAST_SLOT], "#A1B2C3")

            # Releitura limpa do disco confirma os dois bloquinhos intactos.
            reloaded = ConfigManager(self.path)
            self.assertEqual(reloaded.get("custom_primary_colors")[0], "#36454F")
            self.assertEqual(reloaded.get("custom_secondary_colors")[LAST_SLOT], "#A1B2C3")

            # ---------------- Abertura 3 (mesma instância) ----------------
            dlg.reload_from_config()
            self.assertIn("#36454F", dlg.custom_primary_slots[0].styleSheet())
            self.assertIn("#A1B2C3", dlg.custom_secondary_slots[LAST_SLOT].styleSheet())
            self.assertFalse(dlg.custom_primary_slots[0].isChecked())
            self.assertFalse(dlg.custom_secondary_slots[LAST_SLOT].isChecked())
        finally:
            dlg.close()

    def test_ui_mode_rollback_uses_last_saved_baseline_not_first_opening(self):
        cfg = self._config()
        dlg = SettingsDialog(cfg, _FakeOS())
        try:
            # Abertura 1: troca para Notch/Gota e salva.
            dlg.btn_mode_drip.click()
            self.assertEqual(cfg.get("ui_mode"), "drip")
            dlg._on_save()
            saved = _wait_for_disk(self.path, lambda d: d.get("ui_mode") == "drip")
            self.assertEqual(saved["ui_mode"], "drip")
            _wait_dialog_enabled(dlg)  # ``_on_save`` desabilita o diálogo até salvar

            # Abertura 2 (mesma instância): UI já reflete o que foi salvo.
            dlg.reload_from_config()
            self.assertTrue(dlg.btn_mode_drip.isChecked())
            self.assertFalse(dlg.btn_mode_island.isChecked())

            # Volta para Ilha e CANCELA: tem de voltar ao "drip" SALVO na
            # Abertura 1 (nunca ao "island" do baseline da 0ª abertura).
            dlg.btn_mode_island.click()
            self.assertEqual(cfg.get("ui_mode"), "island")
            dlg.reject()
            self.assertEqual(cfg.get("ui_mode"), "drip")
            self.assertTrue(dlg.btn_mode_drip.isChecked())
            self.assertFalse(dlg.btn_mode_island.isChecked())
            on_disk = json.loads(Path(self.path).read_text(encoding="utf-8"))
            self.assertEqual(on_disk["ui_mode"], "drip")

            # Abertura 3: repete o ciclo (Ilha -> cancela em Gota salvo).
            dlg.reload_from_config()
            self.assertTrue(dlg.btn_mode_drip.isChecked())
            dlg.btn_mode_island.click()
            dlg.reject()
            self.assertEqual(cfg.get("ui_mode"), "drip")
        finally:
            dlg.close()

    def test_external_custom_position_between_openings_survives_cancel(self):
        cfg = self._config()
        dlg = SettingsDialog(cfg, _FakeOS())
        try:
            # Abertura 1: salva sem posição livre.
            self.assertIsNone(cfg.get("island_custom_position"))
            dlg._on_save()
            _wait_for_disk(self.path, lambda d: "custom_primary_colors" in d)
            _wait_dialog_enabled(dlg)

            # Alteração EXTERNA (arraste da barra) acontecendo entre aberturas:
            # ``_persist_custom_position`` grava em memória E em disco.
            external = {"x": 120, "y": 300, "orientation": "vertical", "dock_edge": "left"}
            cfg.set("island_custom_position", external)
            cfg.save()

            # Abertura 2: recarrega (novo baseline) e o usuário escolhe um preset
            # explícito (o que limpa a posição livre), mas CANCELA em seguida.
            dlg.reload_from_config()
            dlg._set_pos("middle_right")
            self.assertIsNone(cfg.get("island_custom_position"))
            dlg.reject()

            # A posição externa é preservada (rollback ao baseline da reabertura).
            self.assertEqual(cfg.get("island_custom_position"), external)
            self.assertEqual(cfg.get("island_position"), "top_center")
            on_disk = json.loads(Path(self.path).read_text(encoding="utf-8"))
            self.assertEqual(on_disk["island_custom_position"], external)
        finally:
            dlg.close()

    def test_reject_never_writes_config_to_disk(self):
        cfg = self._config()
        before = Path(self.path).read_text(encoding="utf-8")
        dlg = SettingsDialog(cfg, _FakeOS())
        try:
            dlg.btn_mode_drip.click()
            dlg._on_slot_clicked("primary", 0)
            dlg.edt_primary_color.setText("#123456")
            dlg._set_pos("middle_right")
            dlg.reject()
        finally:
            dlg.close()
        self.assertEqual(Path(self.path).read_text(encoding="utf-8"), before)

    def test_snapshot_originals_copies_are_independent_from_config(self):
        cfg = self._config()
        dlg = SettingsDialog(cfg, _FakeOS())
        try:
            cfg._config["custom_primary_colors"][0] = "#ABCDEF"
            self.assertIsNone(dlg._original_custom_primary[0])
            # E o inverso: mutar o baseline não mexe no config.
            dlg._original_custom_primary[0] = "#000000"
            self.assertEqual(cfg.get("custom_primary_colors")[0], "#ABCDEF")
            dlg._original_custom_position = {
                "x": 1, "y": 2, "orientation": "horizontal", "dock_edge": None,
            }
            cfg.set(
                "island_custom_position",
                {"x": 7, "y": 8, "orientation": "vertical", "dock_edge": None},
            )
            dlg.reject()
            self.assertEqual(
                cfg.get("island_custom_position"),
                {"x": 1, "y": 2, "orientation": "horizontal", "dock_edge": None},
            )
        finally:
            dlg.close()



class SidebarInterruptedAnimationTests(_ConfigCase):
    """``_stop_animation()`` neutraliza callbacks ``finished`` atrasados."""

    def _sidebar(self) -> SidebarWindow:
        sidebar = SidebarWindow(self._config(), object())
        sidebar.show()
        APP.processEvents()
        return sidebar

    def test_collapse_interrupted_by_apply_settings_stays_coherent(self):
        sidebar = self._sidebar()
        try:
            sidebar.expand()
            APP.processEvents()
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())

            sidebar.collapse()          # animação de 220 ms em voo
            self.assertFalse(sidebar._expanded)
            self.assertFalse(sidebar._content.isVisible())
            self.assertIsNotNone(sidebar._anim)
            sidebar.apply_settings()    # interrompe no meio
            APP.processEvents()

            self.assertFalse(sidebar._expanded)
            self.assertFalse(sidebar._content.isVisible())
            width, height = sidebar._collapsed_size()
            self.assertEqual((sidebar.width(), sidebar.height()), (width, height))
            self.assertIsNone(sidebar._anim)
        finally:
            sidebar.close()

    def test_expand_interrupted_by_apply_settings_stays_coherent(self):
        sidebar = self._sidebar()
        try:
            sidebar.collapse()
            APP.processEvents()
            self.assertFalse(sidebar._expanded)

            sidebar.expand()            # animação em voo
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            sidebar.apply_settings()    # interrompe no meio
            APP.processEvents()

            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            self.assertGreater(sidebar.height(), 100)  # nunca a caixa de 50px
        finally:
            sidebar.close()

    def test_stale_finished_callback_never_hides_expanded_log(self):
        sidebar = self._sidebar()
        try:
            sidebar.expand()
            APP.processEvents()
            stale_generation = sidebar._anim_generation
            self.assertIsNotNone(sidebar._anim)

            # collapse() para a animação anterior; expand() volta a expandir no
            # meio — o callback ``finished`` da animação antiga chega ATRASADO.
            sidebar.collapse()
            sidebar.expand()
            sidebar._on_geometry_animation_finished(stale_generation)

            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            self.assertIsNotNone(sidebar._anim)   # animação viva não foi liberada
            _wait_animation_finished(sidebar)
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            self.assertGreater(sidebar.height(), 100)
        finally:
            sidebar.close()

    def test_collapse_then_expand_immediately_keeps_log_visible(self):
        sidebar = self._sidebar()
        try:
            sidebar.expand()
            APP.processEvents()
            sidebar.collapse()   # em voo
            sidebar.expand()     # interrompe no meio
            # Coerência já no instante da interrupção (sem esperar a animação).
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            # E depois que a animação de ``expand()`` termina de fato.
            _wait_animation_finished(sidebar)
            self.assertTrue(sidebar._expanded)
            self.assertTrue(sidebar._content.isVisible())
            self.assertGreater(sidebar.height(), 100)
        finally:
            sidebar.close()



class DisconnectedMonitorFallbackTests(_ConfigCase):
    """``island_custom_position`` órfão cai no preset, sempre visível."""

    def _sidebar(self, custom: dict) -> SidebarWindow:
        cfg = self._config()
        cfg._config["island_custom_position"] = custom
        return SidebarWindow(cfg, object())

    def _assert_inside_active_screen(self, rect: QRect, label) -> None:
        screens = QGuiApplication.screens()
        self.assertTrue(screens, label)
        for screen in screens:
            if screen.availableGeometry().contains(rect):
                return
        self.fail(f"{label}: retângulo {rect} fora de todos os monitores ativos")

    def test_custom_position_off_every_screen_falls_back_to_preset(self):
        for orphan_x in (9999, -9999, 5000, -5000):
            custom = {"x": orphan_x, "y": 200, "orientation": "horizontal", "dock_edge": None}
            sidebar = self._sidebar(custom)
            try:
                # Posição órfã descartada no ``_reload_style()``.
                self.assertIsNone(sidebar._custom_position, orphan_x)
                self.assertIsNone(sidebar._resolved_custom_position(), orphan_x)
                rect = sidebar._anchor_rect(*sidebar._collapsed_size())
                self._assert_inside_active_screen(rect, orphan_x)
                # E a geometria real da janela também está dentro da tela.
                self._assert_inside_active_screen(sidebar.geometry(), f"geo/{orphan_x}")
                self.assertEqual(
                    (sidebar.width(), sidebar.height()), sidebar._collapsed_size()
                )
            finally:
                sidebar.close()

    def test_orphan_position_does_not_glue_bar_to_drip_edge(self):
        # Órfã com ``dock_edge`` = left não pode contaminar o preset do Notch.
        custom = {"x": 9999, "y": 200, "orientation": "vertical", "dock_edge": "left"}
        sidebar = self._sidebar(custom)
        try:
            self.assertIsNone(sidebar._custom_position)
            self.assertEqual(sidebar._orientation, "horizontal")   # preset top_center
            rect = sidebar._anchor_rect(*sidebar._collapsed_size())
            self._assert_inside_active_screen(rect, "drip/orphan")
        finally:
            sidebar.close()

    def test_reachable_custom_position_is_kept(self):
        avail = QGuiApplication.primaryScreen().availableGeometry()
        custom = {
            "x": avail.left() + 40, "y": avail.top() + 200,
            "orientation": "horizontal", "dock_edge": None,
        }
        sidebar = self._sidebar(custom)
        try:
            self.assertEqual(sidebar._custom_position, custom)
            self.assertEqual(sidebar._resolved_custom_position(), custom)
            rect = sidebar._anchor_rect(*sidebar._collapsed_size())
            self.assertEqual((rect.x(), rect.y()), (avail.left() + 40, avail.top() + 200))
        finally:
            sidebar.close()

    def test_reachability_accepts_negative_coordinates_on_active_screen(self):
        """Coordenadas negativas que TOCAM um monitor ativo não são descartadas.

        É o caso legítimo de multi-monitor com o secundário à esquerda/acima do
        primário: o teste é de interseção real, nunca ``x >= 0``.
        """
        sidebar = self._sidebar({"x": 0, "y": 0, "orientation": "horizontal", "dock_edge": None})
        try:
            width, height = sidebar._collapsed_size()
            avail = QGuiApplication.primaryScreen().availableGeometry()
            touching_left = avail.left() - 40          # parcialmente fora, mas toca a tela
            self.assertTrue(
                sidebar._custom_position_is_reachable(
                    touching_left, avail.top() + 200, width, height
                )
            )
            fully_outside = avail.left() - width - 100
            self.assertFalse(
                sidebar._custom_position_is_reachable(
                    fully_outside, avail.top() + 200, width, height
                )
            )
            self.assertFalse(
                sidebar._custom_position_is_reachable(
                    avail.right() + 100, avail.top() + 200, width, height
                )
            )
        finally:
            sidebar.close()

    def test_negative_position_touching_screen_is_not_dropped_on_load(self):
        custom = {"x": -40, "y": 200, "orientation": "horizontal", "dock_edge": None}
        sidebar = self._sidebar(custom)
        try:
            self.assertEqual(sidebar._custom_position, custom)  # mantida
            rect = sidebar._anchor_rect(*sidebar._collapsed_size())
            self._assert_inside_active_screen(rect, "negativo-legitimo")
        finally:
            sidebar.close()


if __name__ == "__main__":
    unittest.main()

