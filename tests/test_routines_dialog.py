"""Testes de UI da v1.4.0 — aba Rotinas e popup de criação/edição.

100% offline (``QT_QPA_PLATFORM=offscreen``), sem nenhum app/navegador real:
o popup ``RoutineEditorDialog`` é exercitado direto e, nos testes da aba, o
``exec()`` modal é substituído por um dublê.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.config_manager import ConfigManager, DEFAULT_CONFIG
from skills.routines import MAX_ROUTINE_APPS, MAX_ROUTINE_TABS
from ui.routine_dialog import RoutineEditorDialog
from ui.settings_dialog import SettingsDialog

APP = QApplication.instance() or QApplication([])


class _FakeOS:
    """``os_adapter`` mínimo para o ``SettingsDialog``."""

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
    deadline = time.time() + timeout
    while time.time() < deadline and not dlg.isEnabled():
        APP.processEvents()
        time.sleep(0.01)
    APP.processEvents()


# ---------------------------------------------------------------------------- #
# 1. RoutineEditorDialog (popup 8 apps / 6 abas)
# ---------------------------------------------------------------------------- #
class RoutineEditorDialogTests(unittest.TestCase):
    def _dialog(self, **kwargs):
        defaults = dict(name="", data=None, existing_names=(), app_suggestions=("code", "spotify"))
        defaults.update(kwargs)
        dialog = RoutineEditorDialog(**defaults)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_apps_counter_and_hard_limit_of_eight(self):
        dialog = self._dialog()
        self.assertEqual(dialog.lbl_app_counter.text(), f"0/{MAX_ROUTINE_APPS}")
        for index in range(MAX_ROUTINE_APPS):
            self.assertIsNotNone(dialog._add_app_row(f"app{index}"))
        self.assertEqual(dialog.lbl_app_counter.text(), f"{MAX_ROUTINE_APPS}/{MAX_ROUTINE_APPS}")
        self.assertFalse(dialog.btn_add_app.isEnabled())
        # Nona linha é recusada (teto estrito).
        self.assertIsNone(dialog._add_app_row("extra"))
        self.assertEqual(len(dialog.app_values()), MAX_ROUTINE_APPS)

    def test_tabs_counter_and_hard_limit_of_six(self):
        dialog = self._dialog()
        for index in range(MAX_ROUTINE_TABS):
            self.assertIsNotNone(dialog._add_tab_row(f"netflix{index}"))
        self.assertEqual(dialog.lbl_tab_counter.text(), f"{MAX_ROUTINE_TABS}/{MAX_ROUTINE_TABS}")
        self.assertFalse(dialog.btn_add_tab.isEnabled())
        self.assertIsNone(dialog._add_tab_row("extra"))
        self.assertEqual(len(dialog.tab_values()), MAX_ROUTINE_TABS)

    def test_removing_a_row_reenables_the_add_button(self):
        dialog = self._dialog(
            data={"apps": [f"app{i}" for i in range(MAX_ROUTINE_APPS)], "tabs": []}
        )
        self.assertFalse(dialog.btn_add_app.isEnabled())
        row, _combo, _badge = dialog._app_rows[0]
        dialog._remove_row("apps", row)
        self.assertTrue(dialog.btn_add_app.isEnabled())
        self.assertEqual(
            dialog.lbl_app_counter.text(), f"{MAX_ROUTINE_APPS - 1}/{MAX_ROUTINE_APPS}"
        )

    def test_requires_name_and_unique_case_insensitive(self):
        dialog = self._dialog(existing_names=("Estudo", "Trabalho"))
        dialog._add_tab_row("netflix")

        dialog.edt_name.setText("")
        self.assertIn("nome", dialog.validation_error().lower())
        self.assertFalse(dialog.btn_save.isEnabled())

        dialog.edt_name.setText("trabalho")  # colide com "Trabalho"
        self.assertIn("Trabalho", dialog.validation_error())
        self.assertFalse(dialog.btn_save.isEnabled())

        dialog.edt_name.setText("Lazer")
        self.assertEqual(dialog.validation_error(), "")
        self.assertTrue(dialog.btn_save.isEnabled())

    def test_editing_own_name_is_not_a_duplicate(self):
        dialog = self._dialog(
            name="Estudo",
            data={"apps": ["firefox"], "tabs": []},
            existing_names=("Estudo", "Trabalho"),
        )
        self.assertEqual(dialog.validation_error(), "")

    def test_requires_at_least_one_app_or_tab(self):
        dialog = self._dialog()
        dialog.edt_name.setText("Estudo")
        self.assertIn("1 app ou 1 aba", dialog.validation_error())
        self.assertFalse(dialog.btn_save.isEnabled())
        dialog._add_tab_row("netflix")
        self.assertEqual(dialog.validation_error(), "")

    def test_tabs_hint_asks_for_full_url(self):
        dialog = self._dialog()
        hint = dialog.lbl_tabs_help.text()
        self.assertIn("URL completa", hint)
        self.assertIn("netflix", hint)
        placeholder = dialog._add_tab_row("").placeholderText()
        self.assertIn("https://", placeholder)

    def test_first_browser_badge_only_on_first_browser_row(self):
        dialog = self._dialog(data={"apps": ["firefox", "chrome", "vscode"], "tabs": []})
        badges = [badge for _row, _combo, badge in dialog._app_rows]
        self.assertTrue(badges[0].isVisibleTo(dialog))
        self.assertFalse(badges[1].isVisibleTo(dialog))
        self.assertFalse(badges[2].isVisibleTo(dialog))

    def test_round_trip_preserves_order(self):
        data = {"apps": ["firefox", "vscode"], "tabs": ["https://github.com/a/b", "netflix"]}
        dialog = self._dialog(name="Estudo", data=data)
        self.assertEqual(dialog.routine_name(), "Estudo")
        self.assertEqual(dialog.routine_data(), data)

    def test_accept_is_blocked_while_invalid(self):
        dialog = self._dialog()
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        dialog.edt_name.setText("Estudo")
        dialog._add_app_row("firefox")
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)


# ---------------------------------------------------------------------------- #
# 2. Aba Rotinas do SettingsDialog (lista, popup, persistência, reabertura)
# ---------------------------------------------------------------------------- #
class _ConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "config.json")
        Path(self.path).write_text(json.dumps(copy.deepcopy(DEFAULT_CONFIG)), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _config(self) -> ConfigManager:
        return ConfigManager(self.path)


class RoutinesTabTests(_ConfigCase):
    @staticmethod
    def _fake_editor(name: str, data: dict):
        fake = MagicMock()
        fake.exec.return_value = QDialog.DialogCode.Accepted
        fake.routine_name.return_value = name
        fake.routine_data.return_value = data
        return fake

    def test_tab_starts_empty_and_has_no_json_editor(self):
        dlg = SettingsDialog(self._config(), _FakeOS())
        self.assertEqual(dlg.list_routines.count(), 0)
        self.assertFalse(hasattr(dlg, "edt_routines"))
        self.assertTrue(dlg.btn_new_routine.isEnabled())
        self.assertFalse(dlg.btn_edit_routine.isEnabled())
        self.assertFalse(dlg.btn_delete_routine.isEnabled())

    def test_new_routine_adds_to_list_and_draft(self):
        dlg = SettingsDialog(self._config(), _FakeOS())
        fake = self._fake_editor("Estudo", {"apps": ["firefox"], "tabs": ["netflix"]})
        with patch("ui.settings_dialog.RoutineEditorDialog", return_value=fake) as editor_cls:
            dlg._new_routine()
        self.assertEqual(dlg.list_routines.count(), 1)
        self.assertIn("Estudo", dlg.list_routines.item(0).text())
        self.assertEqual(
            dlg._routines_draft, {"Estudo": {"apps": ["firefox"], "tabs": ["netflix"]}}
        )
        self.assertEqual(editor_cls.call_args.kwargs["existing_names"], [])
        self.assertTrue(dlg.btn_edit_routine.isEnabled())

    def test_edit_renames_routine(self):
        cfg = self._config()
        cfg.set("routines", {"Estudo": {"apps": ["firefox"], "tabs": []}})
        dlg = SettingsDialog(cfg, _FakeOS())
        self.assertEqual(dlg.list_routines.count(), 1)
        dlg.list_routines.setCurrentRow(0)
        fake = self._fake_editor("Estudos", {"apps": ["firefox", "vscode"], "tabs": ["github"]})
        with patch("ui.settings_dialog.RoutineEditorDialog", return_value=fake) as editor_cls:
            dlg._edit_routine()
        self.assertEqual(list(dlg._routines_draft.keys()), ["Estudos"])
        self.assertEqual(editor_cls.call_args.kwargs["name"], "Estudo")

    def test_delete_removes_after_confirmation(self):
        cfg = self._config()
        cfg.set("routines", {"Estudo": {"apps": ["firefox"], "tabs": []}})
        dlg = SettingsDialog(cfg, _FakeOS())
        dlg.list_routines.setCurrentRow(0)
        with patch(
            "PySide6.QtWidgets.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            dlg._delete_routine()
        self.assertEqual(dlg._routines_draft, {})
        self.assertEqual(dlg.list_routines.count(), 0)

    def test_delete_cancelled_keeps_routine(self):
        cfg = self._config()
        cfg.set("routines", {"Estudo": {"apps": ["firefox"], "tabs": []}})
        dlg = SettingsDialog(cfg, _FakeOS())
        dlg.list_routines.setCurrentRow(0)
        with patch(
            "PySide6.QtWidgets.QMessageBox.question",
            return_value=QMessageBox.StandardButton.No,
        ):
            dlg._delete_routine()
        self.assertEqual(list(dlg._routines_draft.keys()), ["Estudo"])

    def test_save_persists_routines_to_config_and_disk(self):
        cfg = self._config()
        dlg = SettingsDialog(cfg, _FakeOS())
        fake = self._fake_editor("Trabalho", {"apps": ["brave", "vscode"], "tabs": ["github"]})
        with patch("ui.settings_dialog.RoutineEditorDialog", return_value=fake):
            dlg._new_routine()
        dlg._on_save()
        saved = _wait_for_disk(
            self.path,
            lambda data: data.get("routines", {}).get("Trabalho", {}).get("apps") == ["brave", "vscode"],
        )
        self.assertEqual(
            saved["routines"], {"Trabalho": {"apps": ["brave", "vscode"], "tabs": ["github"]}}
        )
        self.assertEqual(
            cfg.get("routines"), {"Trabalho": {"apps": ["brave", "vscode"], "tabs": ["github"]}}
        )
        _wait_dialog_enabled(dlg)

    def test_reload_from_config_refreshes_list(self):
        cfg = self._config()
        dlg = SettingsDialog(cfg, _FakeOS())
        self.assertEqual(dlg.list_routines.count(), 0)
        cfg.set("routines", {"Jogo": {"apps": ["steam"], "tabs": []}})
        dlg.reload_from_config()
        self.assertEqual(dlg.list_routines.count(), 1)
        self.assertIn("Jogo", dlg.list_routines.item(0).text())

    def test_invalid_apps_json_still_blocks_save(self):
        dlg = SettingsDialog(self._config(), _FakeOS())
        dlg.edt_apps.setPlainText("{invalido")
        with patch("PySide6.QtWidgets.QMessageBox.critical") as critical:
            dlg._on_save()
        critical.assert_called_once()
        self.assertTrue(dlg.isEnabled())



