"""Testes offline do endurecimento do auto-updater no Windows (v1.3.2).

Cobrem, sem internet e sem Windows real (``patch.object(sys, "platform",
"win32")`` + mocks de ``subprocess.Popen``):

- ``build_installer_args`` (``/DIR``, ``/FORCECLOSEAPPLICATIONS``, ``/SP-``,
  ``/LOG`` sem aspas literais embutidas);
- ``windows_install_dir`` / ``validate_windows_install_dir`` e o ramo
  ``win32`` de ``can_apply_in_place_update``;
- env sanitizado (``PATH_ORIG``/``_MEIPASS`` via ``build_clean_restart_env``);
- ``summarize_installer_log`` (succeeded/failed/missing + cp1252);
- trava anti-loop (``pending_update_block`` + ``UpdateManager.update_blocked``);
- schema ``pending_update``/``update_attempts`` em ``config.json``;
- ``UpdateDialog`` em modo bloqueado (``QT_QPA_PLATFORM=offscreen``).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import updater as u
from core import updater_linux as ul
from core.config_manager import DEFAULT_CONFIG, ConfigManager

CURRENT = u.CURRENT_VERSION


def _next_version(current: str) -> str:
    """Versão estritamente maior que ``current`` (simula uma release nova)."""
    major, minor, patch_number = u.parse_semver(current)
    return f"{major}.{minor}.{patch_number + 1}"


NEXT = _next_version(CURRENT)


def _make_release(version: str = NEXT):
    return u.ReleaseInfo(
        version=version,
        tag_name=f"v{version}",
        notes="notas",
        html_url=f"https://github.com/JoaoSantosK/BackSeatAI/releases/tag/v{version}",
        installer_name="BackSeatAI-Setup.exe",
        installer_url=(
            "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
            f"v{version}/BackSeatAI-Setup.exe"
        ),
        installer_size=2048,
        sha256_url=(
            "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
            f"v{version}/SHA256SUMS.txt"
        ),
    )


def _make_win_bundle(root: Path) -> Path:
    """Cria um bundle ``--onedir`` mínimo (``BackseatAI.exe`` + ``_internal``)."""
    bundle = root / "BackSeatAI"
    bundle.mkdir(parents=True)
    (bundle / "BackseatAI.exe").write_bytes(b"exe")
    (bundle / "_internal").mkdir()
    return bundle


class _TempDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


# --------------------------------------------------------------------------- #
# Bloco 2.2 — flags do instalador
# --------------------------------------------------------------------------- #
class InstallerArgsTests(unittest.TestCase):
    def test_base_flags(self):
        args = u.build_installer_args("C:\\tmp\\BackSeatAI-Setup-1.3.2.exe")
        self.assertEqual(
            args,
            [
                "C:\\tmp\\BackSeatAI-Setup-1.3.2.exe",
                "/SILENT",
                "/SUPPRESSMSGBOXES",
                "/NORESTART",
                "/CLOSEAPPLICATIONS",
                "/FORCECLOSEAPPLICATIONS",
                "/SP-",
            ],
        )

    def test_dir_argument_with_spaces_and_trailing_separator(self):
        args = u.build_installer_args(
            "setup.exe",
            install_dir=Path("C:\\Users\\João Silva\\AppData\\Local\\Programs\\BackSeatAI\\"),
        )
        dir_args = [a for a in args if a.startswith("/DIR=")]
        self.assertEqual(
            dir_args,
            ["/DIR=C:\\Users\\João Silva\\AppData\\Local\\Programs\\BackSeatAI"],
        )
        # Sem aspas literais embutidas: o quoting é do subprocess (Windows).
        self.assertNotIn('"', " ".join(args))

    def test_dir_argument_preserves_drive_root(self):
        args = u.build_installer_args("setup.exe", install_dir=Path("C:\\"))
        self.assertIn("/DIR=C:\\", args)

    def test_log_argument_has_no_literal_quotes(self):
        args = u.build_installer_args(
            "setup.exe", log_path=Path("C:\\Users\\João Silva\\installer-update.log")
        )
        self.assertIn("/LOG=C:\\Users\\João Silva\\installer-update.log", args)
        self.assertNotIn('"', " ".join(args))

    def test_dir_and_log_order(self):
        args = u.build_installer_args(
            "setup.exe", install_dir=Path("C:\\App"), log_path=Path("C:\\tmp\\l.log")
        )
        self.assertEqual(args[-2], "/DIR=C:\\App")
        self.assertEqual(args[-1], "/LOG=C:\\tmp\\l.log")

    def test_has_no_very_silent(self):
        args = u.build_installer_args("setup.exe")
        self.assertNotIn("/VERYSILENT", args)


# --------------------------------------------------------------------------- #
# Bloco 2.1 — paridade de diretório no Windows
# --------------------------------------------------------------------------- #
class WindowsInstallDirTests(_TempDirMixin, unittest.TestCase):
    def test_windows_install_dir_uses_executable_parent(self):
        exe = self.tmp / "bundle" / "BackseatAI.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"exe")
        self.assertEqual(u.windows_install_dir(exe), exe.parent.resolve())

    def test_windows_install_dir_defaults_to_sys_executable(self):
        fake = self.tmp / "dir" / "python.exe"
        fake.parent.mkdir()
        fake.write_bytes(b"x")
        with patch.object(u.sys, "executable", str(fake)):
            self.assertEqual(u.windows_install_dir(), fake.parent.resolve())

    def test_validate_accepts_valid_bundle(self):
        bundle = _make_win_bundle(self.tmp)
        self.assertEqual(u.validate_windows_install_dir(bundle), (True, None))

    def test_validate_exe_check_is_case_insensitive(self):
        bundle = _make_win_bundle(self.tmp)
        (bundle / "BackseatAI.exe").rename(bundle / "BACKSEATAI.EXE")
        self.assertEqual(u.validate_windows_install_dir(bundle), (True, None))

    def test_validate_rejects_missing_exe(self):
        bundle = _make_win_bundle(self.tmp)
        (bundle / "BackseatAI.exe").unlink()
        self.assertEqual(
            u.validate_windows_install_dir(bundle), (False, "invalid_install_dir")
        )

    def test_validate_rejects_missing_internal(self):
        bundle = _make_win_bundle(self.tmp)
        (bundle / "_internal").rmdir()
        self.assertEqual(
            u.validate_windows_install_dir(bundle), (False, "invalid_install_dir")
        )

    def test_validate_rejects_not_a_directory(self):
        file_path = self.tmp / "arquivo.txt"
        file_path.write_text("x", encoding="utf-8")
        self.assertEqual(
            u.validate_windows_install_dir(file_path), (False, "invalid_install_dir")
        )

    def test_validate_rejects_read_only_dir(self):
        bundle = _make_win_bundle(self.tmp)
        bundle.chmod(0o500)
        self.addCleanup(bundle.chmod, 0o700)
        if os.access(bundle, os.W_OK):
            self.skipTest("executando como root: escrita continua permitida")
        self.assertEqual(
            u.validate_windows_install_dir(bundle), (False, "no_write_permission")
        )

    def test_can_apply_windows_accepts_valid_install_dir(self):
        bundle = _make_win_bundle(self.tmp)
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="win32", frozen=True, install_dir=bundle
            ),
            (True, None),
        )

    def test_can_apply_windows_defaults_to_running_executable_dir(self):
        bundle = _make_win_bundle(self.tmp)
        with patch.object(u, "windows_install_dir", return_value=bundle) as mocked:
            self.assertEqual(
                u.can_apply_in_place_update(platform_name="win32", frozen=True),
                (True, None),
            )
        mocked.assert_called_once()

    def test_can_apply_windows_rejects_portable_copy(self):
        portable = self.tmp / "Downloads" / "BackSeatAI"
        portable.mkdir(parents=True)
        (portable / "BackseatAI.exe").write_bytes(b"exe")
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="win32", frozen=True, install_dir=portable
            ),
            (False, "invalid_install_dir"),
        )

    def test_apply_downloaded_update_asset_forwards_install_dir(self):
        installer = self.tmp / "BackSeatAI-Setup.exe"
        installer.write_bytes(b"x")
        bundle = _make_win_bundle(self.tmp)
        with patch.object(u.sys, "platform", "win32"), patch.object(
            u, "launch_silent_installer", return_value=True
        ) as mocked:
            self.assertTrue(
                u.apply_downloaded_update_asset(
                    installer, log_path=self.tmp / "l.log", install_dir=bundle
                )
            )
        mocked.assert_called_once_with(
            installer, log_path=self.tmp / "l.log", install_dir=bundle
        )


# --------------------------------------------------------------------------- #
# Bloco 2.3 — env sanitizado (PATH_ORIG / _MEIPASS)
# --------------------------------------------------------------------------- #
class SanitizedEnvTests(unittest.TestCase):
    def test_removes_meipass_and_python_vars(self):
        clean = ul.build_clean_restart_env(
            {
                "_MEIPASS": "/old/_internal",
                "_MEIPASS2": "/old/_internal",
                "PYTHONHOME": "/old",
                "PYTHONPATH": "/old",
                "LD_LIBRARY_PATH": "/old/lib",
                "KEEP": "1",
            }
        )
        for removed in (
            "_MEIPASS",
            "_MEIPASS2",
            "PYTHONHOME",
            "PYTHONPATH",
            "LD_LIBRARY_PATH",
        ):
            self.assertNotIn(removed, clean)
        self.assertEqual(clean["KEEP"], "1")

    def test_restores_ld_library_path_from_orig(self):
        clean = ul.build_clean_restart_env(
            {"LD_LIBRARY_PATH": "/old/lib", "LD_LIBRARY_PATH_ORIG": "/usr/lib"}
        )
        self.assertEqual(clean["LD_LIBRARY_PATH"], "/usr/lib")
        self.assertNotIn("LD_LIBRARY_PATH_ORIG", clean)

    def test_path_untouched_without_path_orig(self):
        clean = ul.build_clean_restart_env({"PATH": "/usr/bin:/bin"})
        self.assertEqual(clean["PATH"], "/usr/bin:/bin")

    def test_path_is_not_removed_when_orig_is_empty(self):
        clean = ul.build_clean_restart_env({"PATH": "/usr/bin", "PATH_ORIG": ""})
        self.assertEqual(clean["PATH"], "/usr/bin")
        self.assertNotIn("PATH_ORIG", clean)

    def test_path_restored_from_path_orig(self):
        clean = ul.build_clean_restart_env(
            {
                "PATH": "C:\\old\\_internal;C:\\Windows",
                "PATH_ORIG": "C:\\Windows\\System32",
            }
        )
        self.assertEqual(clean["PATH"], "C:\\Windows\\System32")
        self.assertNotIn("PATH_ORIG", clean)

    def test_launcher_passes_sanitized_env_to_popen(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer = Path(tmp) / "BackSeatAI-Setup.exe"
            installer.write_bytes(b"x")
            env = {
                "_MEIPASS": "/old/_internal",
                "_MEIPASS2": "/old/_internal",
                "PYTHONHOME": "/old",
                "PYTHONPATH": "/old",
                "PATH": "C:\\old;C:\\Windows",
                "PATH_ORIG": "C:\\Windows\\System32",
            }
            with patch.object(u.sys, "platform", "win32"), patch.dict(
                os.environ, env, clear=False
            ), patch.object(
                u, "installer_log_path", return_value=None
            ), patch.object(
                u.subprocess, "Popen"
            ) as popen:
                u.launch_silent_installer(installer)
            kwargs = popen.call_args.kwargs
            self.assertNotIn("_MEIPASS", kwargs["env"])
            self.assertNotIn("_MEIPASS2", kwargs["env"])
            self.assertNotIn("PYTHONHOME", kwargs["env"])
            self.assertNotIn("PYTHONPATH", kwargs["env"])
            self.assertEqual(kwargs["env"]["PATH"], "C:\\Windows\\System32")


# --------------------------------------------------------------------------- #
# Bloco 2.4 — leitor best-effort do log do Inno Setup
# --------------------------------------------------------------------------- #
class InstallerLogSummaryTests(_TempDirMixin, unittest.TestCase):
    def _write(self, name: str, content: bytes | str) -> Path:
        path = self.tmp / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def test_missing_paths(self):
        self.assertEqual(u.summarize_installer_log(None), ("missing", ""))
        self.assertEqual(
            u.summarize_installer_log(self.tmp / "nao-existe.log"), ("missing", "")
        )
        empty = self._write("vazio.log", "")
        self.assertEqual(u.summarize_installer_log(empty), ("missing", ""))
        blank = self._write("branco.log", "   \n\n")
        self.assertEqual(u.summarize_installer_log(blank), ("missing", ""))

    def test_succeeded(self):
        log = self._write(
            "ok.log",
            "2026-12-27 10:00:00.000   Starting the installation process.\n"
            "2026-12-27 10:00:09.000   Installation process succeeded.\n"
            "2026-12-27 10:00:09.000   Need to restart Windows? No\n",
        )
        self.assertEqual(u.summarize_installer_log(log), ("succeeded", ""))

    def test_failed_extracts_last_error_line(self):
        log = self._write(
            "fail.log",
            "2026-12-27 10:00:00.000   Starting the installation process.\n"
            "2026-12-27 10:00:01.000   Dest filename: C:\\App\\BackseatAI.exe\n"
            "2026-12-27 10:00:05.000   An error occurred while trying to copy a file: "
            "the file is in use.\n"
            "2026-12-27 10:00:06.000   Message box (Retry/Cancel) returned Cancel.\n",
        )
        status, detail = u.summarize_installer_log(log)
        self.assertEqual(status, "failed")
        self.assertIn("Retry/Cancel", detail)
        self.assertLessEqual(len(detail), 300)

    def test_failed_without_keywords_falls_back_to_last_line(self):
        log = self._write(
            "truncado.log", "Preparing to Install\nExtracting files...\n"
        )
        status, detail = u.summarize_installer_log(log)
        self.assertEqual(status, "failed")
        self.assertEqual(detail, "Extracting files...")

    def test_reads_cp1252_log(self):
        log = self._write(
            "cp1252.log",
            "Instalando em C:\\Usu\u00e1rios\\Jo\u00e3o\n"
            "Erro: unable to replace file.\n".encode("cp1252"),
        )
        status, detail = u.summarize_installer_log(log)
        self.assertEqual(status, "failed")
        self.assertIn("unable to replace", detail)


# --------------------------------------------------------------------------- #
# Bloco 3 — schema e log estruturado
# --------------------------------------------------------------------------- #
class UpdateStateSchemaTests(_TempDirMixin, unittest.TestCase):
    def test_default_config_has_anti_loop_keys(self):
        self.assertIn("pending_update", DEFAULT_CONFIG)
        self.assertIn("update_attempts", DEFAULT_CONFIG)
        self.assertIsNone(DEFAULT_CONFIG["pending_update"])
        self.assertEqual(DEFAULT_CONFIG["update_attempts"], 0)

    def test_roundtrip_persists_pending_update_and_attempts(self):
        cfg_path = self.tmp / "config.json"
        cm = ConfigManager(str(cfg_path))
        pending = {
            "target": NEXT,
            "from_version": CURRENT,
            "ts": 1.0,
            "installer": "C:\\tmp\\BackSeatAI-Setup.exe",
            "log_path": "C:\\logs\\installer-update.log",
            "notified": False,
        }
        cm.set("pending_update", pending)
        cm.set("update_attempts", 2)
        cm.save()
        cm2 = ConfigManager(str(cfg_path))
        self.assertEqual(cm2.get("pending_update"), pending)
        self.assertEqual(cm2.get("update_attempts"), 2)

    def test_log_update_event_appends_timestamped_lines(self):
        target = self.tmp / "logs" / "update.log"
        u.log_update_event("primeira", path=target)
        u.log_update_event("segunda", path=target)
        content = target.read_text(encoding="utf-8")
        self.assertEqual(len(content.strip().splitlines()), 2)
        self.assertIn("primeira", content)
        self.assertIn("segunda", content)
        self.assertTrue(content.startswith("["))

    def test_log_update_event_never_raises_on_bad_path(self):
        u.log_update_event("x", path=self.tmp / "nao" / "existe" / "sub" / "u.log")

    def test_update_log_path_is_none_when_not_frozen(self):
        with patch.object(u.sys, "frozen", False, create=True):
            self.assertIsNone(u.update_log_path())


# --------------------------------------------------------------------------- #
# Bloco 3 — trava anti-loop (funções puras)
# --------------------------------------------------------------------------- #
class AntiLoopStateTests(_TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg = ConfigManager(str(self.tmp / "config.json"))

    def _pending(self, target=NEXT, log_path="", notified=False):
        self.cfg.set(
            "pending_update",
            {
                "target": target,
                "from_version": CURRENT,
                "ts": 1.0,
                "installer": "C:\\tmp\\BackSeatAI-Setup.exe",
                "log_path": log_path,
                "notified": notified,
            },
        )
        return self.cfg

    def test_no_pending_is_not_blocked(self):
        self.assertFalse(u.pending_update_block(self.cfg, NEXT, CURRENT).blocked)

    def test_target_mismatch_is_not_blocked(self):
        self._pending(target=NEXT)
        other = _next_version(NEXT)
        self.assertFalse(u.pending_update_block(self.cfg, other, CURRENT).blocked)

    def test_version_reached_is_not_blocked(self):
        self._pending(target="1.0.0")
        self.assertFalse(u.pending_update_block(self.cfg, "1.0.0", CURRENT).blocked)

    def test_missing_log_is_reported(self):
        self._pending(log_path=str(self.tmp / "ausente.log"))
        self.cfg.set("update_attempts", 1)
        block = u.pending_update_block(self.cfg, NEXT, CURRENT)
        self.assertTrue(block.blocked)
        self.assertIn("não foi concluída", block.message)
        self.assertIn(f"v{NEXT}", block.message)
        self.assertIn(f"Tentativas automáticas: 1/{u.MAX_UPDATE_ATTEMPTS}", block.message)
        self.assertIn("installer-update.log ausente", block.message)
        self.assertTrue(block.should_notify)

    def test_failed_log_detail_is_included(self):
        log = self.tmp / "installer-update.log"
        log.write_text(
            "Starting\nAn error occurred: unable to replace file.\n", encoding="utf-8"
        )
        self._pending(log_path=str(log))
        block = u.pending_update_block(self.cfg, NEXT, CURRENT)
        self.assertIn("unable to replace file", block.message)
        self.assertIn("Log do instalador:", block.message)

    def test_succeeded_log_mentions_parallel_copy(self):
        log = self.tmp / "installer-update.log"
        log.write_text("Installation process succeeded.\n", encoding="utf-8")
        self._pending(log_path=str(log))
        block = u.pending_update_block(self.cfg, NEXT, CURRENT)
        self.assertIn("instalador informou sucesso", block.message)

    def test_attempt_limit_is_mentioned(self):
        self._pending(log_path=str(self.tmp / "ausente.log"))
        self.cfg.set("update_attempts", u.MAX_UPDATE_ATTEMPTS)
        block = u.pending_update_block(self.cfg, NEXT, CURRENT)
        self.assertIn("Limite de tentativas automáticas atingido", block.message)

    def test_notified_flag_suppresses_repeat(self):
        self._pending(notified=True)
        block = u.pending_update_block(self.cfg, NEXT, CURRENT)
        self.assertTrue(block.blocked)
        self.assertFalse(block.should_notify)

    def test_pending_attempts_is_robust(self):
        self.assertEqual(u.pending_attempts({"update_attempts": "abc"}), 0)
        self.assertEqual(u.pending_attempts({"update_attempts": None}), 0)
        self.assertEqual(u.pending_attempts({"update_attempts": -3}), 0)
        self.assertEqual(u.pending_attempts({"update_attempts": 2}), 2)
        self.assertEqual(u.pending_attempts({}), 0)

    def test_version_reached_numeric_comparison(self):
        self.assertTrue(u.version_reached("1.10.0", "1.9.9"))
        self.assertTrue(u.version_reached("1.0.0", "1.0.0"))
        self.assertFalse(u.version_reached("1.0.0", "1.0.1"))
        self.assertFalse(u.version_reached("lixo", "1.0.1"))


# --------------------------------------------------------------------------- #
# Bloco 3 — integração com UpdateManager e UpdateDialog (offscreen)
# --------------------------------------------------------------------------- #
class UpdateManagerAntiLoopTests(_TempDirMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.cfg = ConfigManager(str(self.tmp / "config.json"))
        self.mgr = u.UpdateManager(self.cfg, parent=None)

    def _set_pending(self, target=NEXT, **extra):
        pending = {
            "target": target,
            "from_version": CURRENT,
            "ts": 1.0,
            "installer": "x",
            "log_path": str(self.tmp / "installer-update.log"),
            "notified": False,
        }
        pending.update(extra)
        self.cfg.set("pending_update", pending)

    def test_auto_check_does_not_reopen_popup_on_failed_update(self):
        self._set_pending()
        self.cfg.set("update_attempts", 1)
        available, blocked = [], []
        self.mgr.update_available.connect(lambda r, m: available.append((r, m)))
        self.mgr.update_blocked.connect(lambda r, msg, m: blocked.append((r, msg, m)))
        with patch.object(u, "fetch_latest_release", return_value=_make_release(NEXT)):
            self.mgr._check_worker(manual=False)
        self.assertEqual(available, [])
        self.assertEqual(len(blocked), 1)
        self.assertFalse(blocked[0][2])  # manual=False
        self.assertIn("não foi concluída", blocked[0][1])

    def test_blocked_state_notifies_only_once(self):
        self._set_pending()
        blocked = []
        self.mgr.update_blocked.connect(lambda r, msg, m: blocked.append(msg))
        with patch.object(u, "fetch_latest_release", return_value=_make_release(NEXT)):
            self.mgr._check_worker(manual=False)
            self.mgr._check_worker(manual=False)
        self.assertEqual(len(blocked), 1)
        self.assertTrue(self.cfg.get("pending_update")["notified"])

    def test_manual_check_in_blocked_state_still_reports(self):
        self._set_pending(notified=True)
        blocked = []
        self.mgr.update_blocked.connect(lambda r, msg, m: blocked.append(m))
        available = []
        self.mgr.update_available.connect(lambda r, m: available.append(r))
        with patch.object(u, "fetch_latest_release", return_value=_make_release(NEXT)):
            self.mgr._check_worker(manual=True)
        self.assertEqual(available, [])
        self.assertEqual(blocked, [True])

    def test_reconcile_clears_pending_when_version_reached(self):
        self._set_pending(target="1.0.0")
        self.cfg.set("update_attempts", 2)
        available = []
        self.mgr.update_available.connect(lambda r, m: available.append(r))
        with patch.object(u, "fetch_latest_release", return_value=_make_release(NEXT)):
            self.mgr._check_worker(manual=False)
        self.assertIsNone(self.cfg.get("pending_update"))
        self.assertEqual(self.cfg.get("update_attempts"), 0)
        # Após reconciliar, a oferta volta a ser emitida normalmente.
        self.assertEqual(len(available), 1)

    def test_reconcile_keeps_pending_for_unfinished_target(self):
        self._set_pending()
        with patch.object(u, "fetch_latest_release", return_value=_make_release(NEXT)):
            self.mgr._check_worker(manual=False)
        self.assertIsNotNone(self.cfg.get("pending_update"))


class UpdateDialogBlockedTests(_TempDirMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_blocked_dialog_offers_release_page_only(self):
        from PySide6.QtWidgets import QLabel

        from ui import update_dialog as ud

        message = (
            f"A atualização para v{NEXT} não foi concluída: o BackSeatAI "
            f"continua na v{CURRENT}."
        )
        with patch.object(ud, "can_apply_in_place_update", return_value=(True, None)):
            dlg = ud.UpdateDialog(_make_release(NEXT), CURRENT, blocked_message=message)
        try:
            self.assertFalse(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Abrir página da Release")
            warnings = [
                w.text()
                for w in dlg.findChildren(QLabel)
                if w.objectName() == "warn"
            ]
            self.assertTrue(any("não foi concluída" in text for text in warnings))
        finally:
            dlg.close()

    def test_without_blocked_message_keeps_one_click_flow(self):
        from ui import update_dialog as ud

        with patch.object(ud, "can_apply_in_place_update", return_value=(True, None)):
            dlg = ud.UpdateDialog(_make_release(NEXT), CURRENT)
        try:
            self.assertTrue(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Atualizar agora")
        finally:
            dlg.close()

    # ------------------------------------------------------------------ #
    # Item 1 — botão "Abrir pasta de logs" (somente no estado bloqueado)
    # ------------------------------------------------------------------ #
    def test_blocked_dialog_offers_open_logs_button(self):
        from ui import update_dialog as ud

        with patch.object(ud, "can_apply_in_place_update", return_value=(True, None)):
            dlg = ud.UpdateDialog(
                _make_release(NEXT), CURRENT, blocked_message="falhou"
            )
        try:
            self.assertIsNotNone(dlg.btn_logs)
            self.assertEqual(dlg.btn_logs.text(), "Abrir pasta de logs")
            self.assertFalse(dlg.btn_logs.isHidden())
        finally:
            dlg.close()

    def test_open_logs_button_absent_outside_blocked_state(self):
        from ui import update_dialog as ud

        with patch.object(ud, "can_apply_in_place_update", return_value=(True, None)):
            dlg = ud.UpdateDialog(_make_release(NEXT), CURRENT)
        try:
            self.assertIsNone(dlg.btn_logs)
        finally:
            dlg.close()

    def test_open_logs_click_opens_log_directory(self):
        from PySide6.QtGui import QDesktopServices

        from ui import update_dialog as ud

        logs = self.tmp / "logs"
        with patch.object(ud, "can_apply_in_place_update", return_value=(True, None)):
            dlg = ud.UpdateDialog(
                _make_release(NEXT), CURRENT, blocked_message="falhou"
            )
        try:
            with patch.object(ud, "update_logs_dir", return_value=logs) as resolver, \
                    patch.object(QDesktopServices, "openUrl") as open_url:
                dlg.btn_logs.click()
            resolver.assert_called_once()
            open_url.assert_called_once()
            url = open_url.call_args.args[0]
            self.assertEqual(Path(url.toLocalFile()), logs)
        finally:
            dlg.close()

    def test_open_logs_is_noop_when_directory_unavailable(self):
        from PySide6.QtGui import QDesktopServices

        from ui import update_dialog as ud

        with patch.object(ud, "can_apply_in_place_update", return_value=(True, None)):
            dlg = ud.UpdateDialog(
                _make_release(NEXT), CURRENT, blocked_message="falhou"
            )
        try:
            with patch.object(ud, "update_logs_dir", return_value=None), \
                    patch.object(QDesktopServices, "openUrl") as open_url:
                dlg.btn_logs.click()
            open_url.assert_not_called()
        finally:
            dlg.close()


# --------------------------------------------------------------------------- #
# Item 1 — contador de tentativas por versão-alvo + pasta de logs
# --------------------------------------------------------------------------- #
class AttemptCounterTests(_TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg = ConfigManager(str(self.tmp / "config.json"))

    def _set_pending_target(self, target, attempts=1):
        self.cfg.set(
            "pending_update",
            {
                "target": target,
                "from_version": CURRENT,
                "ts": 1.0,
                "installer": "x",
                "log_path": "",
                "notified": False,
            },
        )
        self.cfg.set("update_attempts", attempts)

    def test_first_attempt_is_one(self):
        self.assertEqual(u.next_update_attempts(self.cfg, NEXT), 1)

    def test_same_target_increments(self):
        self._set_pending_target(NEXT, attempts=1)
        self.assertEqual(u.next_update_attempts(self.cfg, NEXT), 2)

    def test_new_target_resets_counter(self):
        self._set_pending_target("1.3.1", attempts=2)  # alvo antigo que falhou
        self.assertEqual(u.next_update_attempts(self.cfg, NEXT), 1)

    def test_target_comparison_ignores_v_prefix(self):
        self._set_pending_target(f"v{NEXT}", attempts=1)
        self.assertEqual(u.next_update_attempts(self.cfg, NEXT), 2)

    def test_empty_target_never_inherits_counter(self):
        self._set_pending_target(NEXT, attempts=2)
        self.assertEqual(u.next_update_attempts(self.cfg, ""), 1)


class UpdateLogsDirTests(_TempDirMixin, unittest.TestCase):
    def test_windows_uses_installer_log_parent(self):
        log_file = self.tmp / "logs" / "installer-update.log"
        with patch.object(u, "installer_log_path", return_value=log_file):
            result = u.update_logs_dir(platform_name="win32")
        self.assertEqual(result, log_file.parent)
        self.assertTrue(result.is_dir())

    def test_windows_returns_none_when_log_path_unavailable(self):
        with patch.object(u, "installer_log_path", return_value=None):
            self.assertIsNone(u.update_logs_dir(platform_name="win32"))

    def test_linux_uses_log_path_parent(self):
        log_file = self.tmp / "sub" / "linux-updater.log"
        result = u.update_logs_dir(platform_name="linux", log_path=log_file)
        self.assertEqual(result, log_file.parent)
        self.assertTrue(result.is_dir())

    def test_linux_accepts_existing_directory_as_log_path(self):
        directory = self.tmp / "logsdir"
        directory.mkdir()
        self.assertEqual(
            u.update_logs_dir(platform_name="linux", log_path=directory), directory
        )

    def test_linux_falls_back_to_update_dir(self):
        fallback = self.tmp / "BackSeatAI-Updater"
        with patch.object(u, "update_dir", return_value=fallback):
            result = u.update_logs_dir(platform_name="linux")
        self.assertEqual(result, fallback)
        self.assertTrue(result.is_dir())


class RecordUpdateAttemptTests(_TempDirMixin, unittest.TestCase):
    """``main.BackseatController._record_update_attempt`` (persistência síncrona)."""

    def test_attempts_reset_when_target_version_changes(self):
        from types import SimpleNamespace

        import main as main_module

        cfg = ConfigManager(str(self.tmp / "config.json"))
        controller = SimpleNamespace(
            config=cfg, _update_release=SimpleNamespace(version=NEXT)
        )
        record = main_module.BackseatController._record_update_attempt
        installer = "C:\\tmp\\BackSeatAI-Setup.exe"
        log_path = "C:\\logs\\installer-update.log"

        record(controller, installer, log_path)
        self.assertEqual(cfg.get("update_attempts"), 1)
        self.assertEqual(cfg.get("pending_update")["target"], NEXT)
        self.assertFalse(cfg.get("pending_update")["notified"])

        # Mesma versão-alvo falhando de novo: incrementa (1 -> 2).
        record(controller, installer, log_path)
        self.assertEqual(cfg.get("update_attempts"), 2)

        # Versão-alvo NOVA: nunca herda as falhas da versão anterior.
        newer = _next_version(NEXT)
        controller._update_release = SimpleNamespace(version=newer)
        record(controller, installer, log_path)
        self.assertEqual(cfg.get("update_attempts"), 1)
        self.assertEqual(cfg.get("pending_update")["target"], newer)

        # Persistido em disco (síncrono — sobrevive ao os._exit do fallback).
        reloaded = ConfigManager(cfg.config_path)
        self.assertEqual(reloaded.get("update_attempts"), 1)
        self.assertEqual(reloaded.get("pending_update")["target"], newer)


if __name__ == "__main__":
    unittest.main()
