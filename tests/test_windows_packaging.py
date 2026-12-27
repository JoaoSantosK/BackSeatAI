"""Testes do empacotamento Windows (PyInstaller + Inno Setup + CI).

Roda 100% no Linux, sem internet e sem dependências Windows: usa mocks, diretórios
temporários e ``patch.object(sys, "platform", ...)``.
"""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import build
from core import win_runtime

ROOT = Path(__file__).resolve().parent.parent


def _load_fetch_models():
    """Importa ``scripts/fetch_models.py`` sem depender de pacote ``scripts``."""
    spec = importlib.util.spec_from_file_location(
        "fetch_models_under_test", ROOT / "scripts" / "fetch_models.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


fetch_models = _load_fetch_models()


class BuildCommandTests(unittest.TestCase):
    def test_has_onedir_windowed_noupx(self):
        cmd = " ".join(build.build_command(target_platform="linux"))
        self.assertIn("--onedir", cmd)
        self.assertIn("--windowed", cmd)
        self.assertIn("--noupx", cmd)

    def test_windows_adds_version_file(self):
        cmd = build.build_command(target_platform="win32")
        self.assertIn("--version-file", cmd)
        index = cmd.index("--version-file")
        self.assertEqual(cmd[index + 1], str(build.VERSION_FILE))

    def test_linux_has_no_version_file(self):
        cmd = build.build_command(target_platform="linux")
        self.assertNotIn("--version-file", cmd)

    def test_default_arguments_backwards_compatible(self):
        # Chamada sem argumentos continua funcionando.
        self.assertIsInstance(build.build_command(), list)


class RequireModelsTests(unittest.TestCase):
    def test_missing_reports_all_when_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = build.missing_required_models(Path(tmp))
        self.assertEqual(sorted(missing), sorted(build.REQUIRED_MODEL_FILES))

    def test_missing_empty_with_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in build.REQUIRED_MODEL_FILES:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"model-bytes")
            self.assertEqual(build.missing_required_models(root), [])

    def test_run_build_exits_when_models_missing(self):
        with patch.object(build, "missing_required_models", return_value=["models/x"]):
            with self.assertRaises(SystemExit):
                build.run_build(require_models=True)

    def test_run_build_proceeds_when_models_complete(self):
        with patch.object(build, "missing_required_models", return_value=[]), \
                patch.object(build, "ensure_ico") as ico, \
                patch.object(build, "build_command", return_value=["python", "-m", "PyInstaller"]), \
                patch.object(build.subprocess, "run") as run:
            build.run_build(require_models=True)
        ico.assert_called_once()
        run.assert_called_once()


class EnsureIcoTests(unittest.TestCase):
    def test_regenerates_when_png_is_newer(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            png = tmp_path / "backseat-icon.png"
            ico = tmp_path / "icon.ico"
            Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(png)
            ico.write_bytes(b"stale")
            stale = png.stat().st_mtime - 60
            os.utime(ico, (stale, stale))
            with patch.object(build, "DEFAULT_PNG", png), patch.object(build, "ICON_ICO", ico):
                with patch("builtins.print"):
                    build.ensure_ico()
            self.assertTrue(ico.read_bytes().startswith(b"\x00\x00\x01\x00"))

    def test_keeps_existing_ico_when_it_is_newer(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            png = tmp_path / "backseat-icon.png"
            ico = tmp_path / "icon.ico"
            Image.new("RGBA", (64, 64), (0, 255, 0, 255)).save(png)
            ico.write_bytes(b"KEEPME")
            newer = png.stat().st_mtime + 60
            os.utime(ico, (newer, newer))
            with patch.object(build, "DEFAULT_PNG", png), patch.object(build, "ICON_ICO", ico):
                build.ensure_ico()
            self.assertEqual(ico.read_bytes(), b"KEEPME")


class ResourcePathTests(unittest.TestCase):
    def test_frozen_uses_meipass(self):
        import core.config_manager as cm

        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "_MEIPASS", "/tmp/fake_meipass", create=True):
            result = cm.resource_path("assets/backseat-icon.png")
        self.assertEqual(
            Path(result), Path("/tmp/fake_meipass") / "assets" / "backseat-icon.png"
        )

    def test_dev_uses_project_root(self):
        import core.config_manager as cm

        with patch.object(sys, "frozen", False, create=True), \
                patch.object(sys, "_MEIPASS", None, create=True):
            result = cm.resource_path("assets/backseat-icon.png")
        expected = Path(cm.__file__).resolve().parent.parent / "assets" / "backseat-icon.png"
        self.assertEqual(Path(result), expected)


class FetchModelsTests(unittest.TestCase):
    def test_verify_reports_missing_when_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            problems = fetch_models.verify_models(Path(tmp))
        self.assertEqual(
            len(problems),
            len(fetch_models.VOSK_REQUIRED_FILES) + len(fetch_models.OPENWAKEWORD_FILES),
        )

    def test_verify_ok_with_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vosk = root / fetch_models.VOSK_MODEL_NAME
            oww = root / "openwakeword"
            vosk.mkdir(parents=True)
            oww.mkdir(parents=True)
            for name in fetch_models.VOSK_REQUIRED_FILES:
                (vosk / name).write_bytes(b"x")
            for name in fetch_models.OPENWAKEWORD_FILES:
                (oww / name).write_bytes(b"x")
            self.assertEqual(fetch_models.verify_models(root), [])

    def test_safe_extract_zip_rejects_zip_slip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "evil.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../evil.txt", "x")
            dest = tmp_path / "out"
            dest.mkdir()
            with self.assertRaises(ValueError):
                fetch_models.safe_extract_zip(archive, dest)

    def test_safe_extract_zip_extracts_valid_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "ok.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("model/final.mdl", "data")
            dest = tmp_path / "out"
            dest.mkdir()
            fetch_models.safe_extract_zip(archive, dest)
            self.assertEqual((dest / "model" / "final.mdl").read_text(), "data")

    def test_ensure_openwakeword_downloads_missing_and_is_idempotent(self):
        calls = []

        def fake_download(url, dest):
            calls.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"onnx")

        urls = {name: f"https://example/{name}" for name in fetch_models.OPENWAKEWORD_FILES}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fetch_models.ensure_openwakeword_models(
                root, urls=urls, downloader=fake_download, logger=lambda _m: None
            )
            fetch_models.ensure_openwakeword_models(
                root, urls=urls, downloader=fake_download, logger=lambda _m: None
            )
            for name in fetch_models.OPENWAKEWORD_FILES:
                self.assertTrue((root / "openwakeword" / name).is_file())
        self.assertEqual(len(calls), len(fetch_models.OPENWAKEWORD_FILES))

    def test_ensure_vosk_downloads_and_extracts(self):
        def fake_download(url, dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(dest, "w") as zf:
                for name in fetch_models.VOSK_REQUIRED_FILES:
                    zf.writestr(f"{fetch_models.VOSK_MODEL_NAME}/{name}", "data")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fetch_models.ensure_vosk_model(root, downloader=fake_download, logger=lambda _m: None)
            for name in fetch_models.VOSK_REQUIRED_FILES:
                self.assertTrue((root / fetch_models.VOSK_MODEL_NAME / name).is_file())

    def test_openwakeword_urls_cover_all_required_files(self):
        urls = fetch_models.openwakeword_urls()
        for name in fetch_models.OPENWAKEWORD_FILES:
            self.assertIn(name, urls)
            self.assertTrue(urls[name].endswith(".onnx"))


class WinRuntimeTests(unittest.TestCase):
    def test_app_user_model_id_noop_on_non_windows(self):
        with patch.object(win_runtime.sys, "platform", "linux"):
            self.assertFalse(win_runtime.set_app_user_model_id())

    def test_app_user_model_id_calls_ctypes_on_windows(self):
        setter = MagicMock()
        fake_ctypes = SimpleNamespace(
            windll=SimpleNamespace(shell32=SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=setter))
        )
        with patch.object(win_runtime.sys, "platform", "win32"), \
                patch.dict(sys.modules, {"ctypes": fake_ctypes}):
            self.assertTrue(win_runtime.set_app_user_model_id("BackSeatAI.Desktop.App"))
        setter.assert_called_once_with("BackSeatAI.Desktop.App")

    def test_redirect_streams_none_when_not_frozen(self):
        with patch.object(win_runtime, "is_frozen", return_value=False):
            self.assertIsNone(win_runtime.redirect_standard_streams())

    def test_redirect_streams_when_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "backseatai.log"
            with patch.object(win_runtime, "is_frozen", return_value=True), \
                    patch.object(win_runtime, "log_path", return_value=log_file), \
                    patch.object(sys, "stdout", None), \
                    patch.object(sys, "stderr", None):
                stream = win_runtime.redirect_standard_streams()
                self.assertIsNotNone(stream)
                self.assertIs(sys.stdout, stream)
                self.assertIs(sys.stderr, stream)
                stream.write("hello\n")
                stream.flush()
                stream.close()
            self.assertTrue(log_file.is_file())
            self.assertIn("hello", log_file.read_text(encoding="utf-8"))

    def test_install_excepthook_noop_when_not_frozen(self):
        original = sys.excepthook
        with patch.object(win_runtime, "is_frozen", return_value=False):
            win_runtime.install_excepthook()
        self.assertIs(sys.excepthook, original)

    def test_install_excepthook_writes_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "backseatai.log"
            original = sys.excepthook
            try:
                with patch.object(win_runtime, "is_frozen", return_value=True), \
                        patch.object(win_runtime.sys, "platform", "linux"), \
                        patch.object(win_runtime, "log_path", return_value=log_file):
                    win_runtime.install_excepthook(log_stream=None)
                    try:
                        raise ValueError("boom")
                    except ValueError:
                        info = sys.exc_info()
                        with patch.object(win_runtime.sys, "stderr", io.StringIO()):
                            sys.excepthook(*info)
            finally:
                sys.excepthook = original
            written = log_file.read_text(encoding="utf-8")
            self.assertIn("ValueError", written)
            self.assertIn("boom", written)


class PackagingArtifactsTests(unittest.TestCase):
    def test_version_info_file(self):
        content = (ROOT / "packaging" / "windows" / "version_info.txt").read_text(encoding="utf-8")
        self.assertIn("VSVersionInfo(", content)
        for token in (
            "CompanyName", "BackSeatAI", "FileDescription", "FileVersion", "1.0.0.0",
            "InternalName", "BackseatAI", "OriginalFilename", "BackseatAI.exe",
            "ProductName", "ProductVersion", "1.0.0",
        ):
            self.assertIn(token, content)

    def test_inno_setup_script(self):
        content = (ROOT / "packaging" / "windows" / "BackSeatAI.iss").read_text(encoding="utf-8")
        for token in (
            "PrivilegesRequired=lowest",
            "DefaultDirName={localappdata}\\Programs\\BackSeatAI",
            "OutputBaseFilename=BackSeatAI-Setup",
            "AppId={{9F4C2E7B-6D1A-4E8B-A3C5-72D9F0B4E612}",
            "AppUserModelID",
            "[Icons]",
            "[Registry]",
            "[Files]",
            "[Tasks]",
            "[Code]",
            "autostart",
        ):
            self.assertIn(token, content)
        # Só a chave de abertura é duplicada no Inno Setup; o ``}}`` final geraria
        # uma chave extra no AppId literal.
        self.assertNotIn("72D9F0B4E612}}", content)
        self.assertNotIn("{pf32}", content)
        self.assertNotIn("HKLM", content)
        # Reabertura automática após atualização silenciosa (auto-updater).
        self.assertIn("skipifnotsilent", content)
        self.assertIn("skipifsilent", content)
        self.assertIn("CloseApplicationsFilter=*.exe,*.dll", content)
        # Blindagem do auto-updater (v1.0.3): fecha à força o processo antigo
        # ANTES da cópia, substitui todos os arquivos e não deixa travas.
        self.assertIn("CloseApplications=force", content)
        self.assertIn("PrepareToInstall", content)
        self.assertIn("taskkill.exe", content)
        # /T proibido: o Setup é filho do BackseatAI.exe, então matar a árvore
        # derruba o próprio processo de instalação (loop de update sem efeito).
        self.assertIn("/F /IM", content)
        self.assertNotIn("/F /T", content)
        # Tempo para o processo pai encerrar limpo antes do kill + folga pós-kill.
        self.assertIn("Sleep(1200)", content)
        self.assertIn("Sleep(500)", content)
        # Pasta anterior da mesma AppId é reaproveitada explicitamente.
        self.assertIn("UsePreviousAppDir=yes", content)
        # AppMutex quebraria o auto-update silencioso; restartreplace adiaria a
        # troca para reboot (fora do fluxo de update em 1 clique).
        self.assertNotIn("AppMutex", content)
        self.assertNotIn("restartreplace", content)
        # ignoreversion em TODAS as entradas de [Files] (exe principal + _internal).
        self.assertIn("BackseatAI.exe\"; DestDir: \"{app}\"; Flags: ignoreversion", content)
        self.assertIn("_internal\\*", content)
        self.assertIn("recursesubdirs createallsubdirs", content)

    def test_workflow(self):
        content = (ROOT / ".github" / "workflows" / "windows-build.yml").read_text(encoding="utf-8")
        for token in (
            "windows-latest",
            "python-version",
            "pull_request",
            "fetch_models.py",
            "--require-models",
            "ISCC.exe",
            "upload-artifact",
            "action-gh-release",
            "startsWith(github.ref, 'refs/tags/v')",
            "PYTHONUTF8",
            "scripts/sync_version.py",
            "SHA256SUMS.txt",
        ):
            self.assertIn(token, content)

    def test_workflow_syncs_version_before_pyinstaller(self):
        """Regressão do Bug 1: a versão DEVE ser sincronizada antes do PyInstaller.

        Se ``Sync version into sources`` vier depois de ``Build with PyInstaller``,
        o binário PyInstaller empacota o ``core/version.py`` antigo (1.0.0) e o
        auto-updater entra em loop v1.0.0 -> v1.0.1.
        """
        content = (ROOT / ".github" / "workflows" / "windows-build.yml").read_text(encoding="utf-8")
        sync_index = content.index("Sync version into sources")
        verify_index = content.index("Verify synced version")
        pyinstaller_index = content.index("Build with PyInstaller")
        installer_index = content.index("Build installer")
        # Ordem estrita: sync < guarda < PyInstaller < Inno Setup.
        self.assertLess(sync_index, verify_index)
        self.assertLess(verify_index, pyinstaller_index)
        self.assertLess(pyinstaller_index, installer_index)
        # A guarda de versão usa o código pedido (assert de igualdade exata).
        self.assertIn("from core.version import __version__", content)
        self.assertIn("assert __version__ == v", content)

    def test_workflow_smoke_tests_frozen_pe_version_before_installer(self):
        """O binário ``--windowed`` não tem stdout: a versão é checada no PE.

        Regressão do loop de auto-update: se o PyInstaller empacotar
        ``core/version.py`` antigo, o update "funciona" mas o app reabre na
        versão anterior e o popup volta. O step precisa rodar DEPOIS do
        PyInstaller e ANTES do Inno Setup.
        """
        content = (ROOT / ".github" / "workflows" / "windows-build.yml").read_text(
            encoding="utf-8"
        )
        pyinstaller_index = content.index("Build with PyInstaller")
        smoke_index = content.index("Smoke test frozen PE version")
        installer_index = content.index("Build installer")
        self.assertLess(pyinstaller_index, smoke_index)
        self.assertLess(smoke_index, installer_index)
        # Lê a versão do PE (não de stdout) e compara com a versão resolvida.
        self.assertIn("VersionInfo.FileVersion", content)
        self.assertIn("VersionInfo.ProductVersion", content)
        self.assertIn("dist\\BackseatAI\\BackseatAI.exe", content)
        self.assertIn("${{ steps.version.outputs.version }}", content)
        self.assertIn('Write-Error "Versao do binario Windows', content)

    def test_fetch_models_script_is_stdlib_only(self):
        content = (ROOT / "scripts" / "fetch_models.py").read_text(encoding="utf-8")
        for forbidden in ("import requests", "import tqdm", "from tqdm"):
            self.assertNotIn(forbidden, content)


if __name__ == "__main__":
    unittest.main()


