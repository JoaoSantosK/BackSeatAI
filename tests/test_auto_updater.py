"""Testes do auto-updater do BackSeatAI.

Roda 100% no Linux, sem internet e sem Windows: usa mocks de ``requests``,
diretórios temporários e ``patch.object(sys, "platform", ...)``.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from core import updater as u
from core.config_manager import DEFAULT_CONFIG, ConfigManager

ROOT = Path(__file__).resolve().parent.parent


def _load_sync_version():
    """Importa ``scripts/sync_version.py`` sem depender de pacote ``scripts``."""
    spec = importlib.util.spec_from_file_location(
        "sync_version_under_test", ROOT / "scripts" / "sync_version.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


sync_version = _load_sync_version()


class FakeResponse:
    """Resposta HTTP falsa compatível com o subconjunto usado pelo updater."""

    def __init__(
        self,
        status_code: int = 200,
        json_data=None,
        text: str = "",
        headers=None,
        content: bytes = b"",
        url: str = "",
    ) -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.headers = headers or {}
        self.content = content
        self.url = url

    def json(self):
        if self._json is None:
            raise ValueError("sem JSON")
        return self._json

    def iter_content(self, chunk_size: int = 65536):
        for index in range(0, len(self.content), chunk_size):
            yield self.content[index : index + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _installer_url(version: str = "1.0.1") -> str:
    return (
        "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
        f"v{version}/BackSeatAI-Setup.exe"
    )


def _sums_url(version: str = "1.0.1") -> str:
    return (
        "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
        f"v{version}/SHA256SUMS.txt"
    )


def _api_payload(
    version: str = "1.0.1",
    *,
    draft: bool = False,
    prerelease: bool = False,
    include_installer: bool = True,
    include_sums: bool = True,
    installer_url: str | None = None,
) -> dict:
    assets = []
    if include_installer:
        assets.append(
            {
                "name": "BackSeatAI-Setup.exe",
                "browser_download_url": installer_url or _installer_url(version),
                "size": 2048,
            }
        )
    if include_sums:
        assets.append(
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": _sums_url(version),
                "size": 80,
            }
        )
    return {
        "tag_name": f"v{version}",
        "draft": draft,
        "prerelease": prerelease,
        "body": "Notas de versao",
        "html_url": f"https://github.com/JoaoSantosK/BackSeatAI/releases/tag/v{version}",
        "assets": assets,
    }


class SemVerTests(unittest.TestCase):
    def test_parse_strips_prefix_and_suffix(self):
        self.assertEqual(u.parse_semver("v1.10.0"), (1, 10, 0))
        self.assertEqual(u.parse_semver("V2.3.4"), (2, 3, 4))
        self.assertEqual(u.parse_semver("1.0.0-rc1"), (1, 0, 0))
        self.assertEqual(u.parse_semver("1.0.0+build.5"), (1, 0, 0))
        self.assertEqual(u.parse_semver("1.2"), (1, 2, 0))

    def test_parse_invalid_raises(self):
        with self.assertRaises(ValueError):
            u.parse_semver("1.x.0")
        with self.assertRaises(ValueError):
            u.parse_semver("")

    def test_numeric_comparison_not_string(self):
        self.assertTrue(u.is_newer_version("1.10.0", "1.9.0"))
        self.assertTrue(u.is_newer_version("2.0.0", "1.99.99"))
        self.assertFalse(u.is_newer_version("1.9.0", "1.10.0"))
        self.assertFalse(u.is_newer_version("1.0.0", "1.0.0"))
        self.assertTrue(u.is_newer_version("v1.0.1", "1.0.0"))


class TrustedUrlTests(unittest.TestCase):
    def test_accepts_trusted_https(self):
        for url in (
            "https://api.github.com/repos/x/y",
            "https://github.com/x/y/releases/download/v1/f.exe",
            "https://objects.githubusercontent.com/x",
            "https://release-assets.githubusercontent.com/x",
            "https://raw.githubusercontent.com/x",
        ):
            self.assertTrue(u.is_trusted_github_url(url), url)

    def test_rejects_untrusted(self):
        for url in (
            "",
            "http://github.com/x",
            "https://github.com.evil.com/x",
            "https://evil.com/x",
            "https://githubusercontent.com.evil.com/x",
            "ftp://github.com/x",
        ):
            self.assertFalse(u.is_trusted_github_url(url), url)


class ParseSumsTests(unittest.TestCase):
    def setUp(self):
        self.digest = "a" * 64

    def test_standard_two_spaces(self):
        content = f"{self.digest}  BackSeatAI-Setup.exe\n"
        self.assertEqual(u.parse_sha256_sums(content), self.digest)

    def test_binary_star_marker(self):
        content = f"{self.digest} *BackSeatAI-Setup.exe\n"
        self.assertEqual(u.parse_sha256_sums(content), self.digest)

    def test_case_insensitive_and_paths(self):
        content = f"{self.digest}  dist/backseatai-setup.EXE\n"
        self.assertEqual(u.parse_sha256_sums(content), self.digest)

    def test_extra_lines_and_invalid_ignored(self):
        content = f"linha invalida\n{self.digest}  outro.exe\n{self.digest}  BackSeatAI-Setup.exe\n"
        self.assertEqual(u.parse_sha256_sums(content), self.digest)

    def test_missing_raises(self):
        with self.assertRaises(ValueError):
            u.parse_sha256_sums("x  y\n")


class FetchLatestReleaseTests(unittest.TestCase):
    def test_success(self):
        payload = _api_payload("1.0.1")
        with patch.object(u.requests, "get", return_value=FakeResponse(200, json_data=payload, url=u.API_LATEST_RELEASE)):
            release = u.fetch_latest_release()
        self.assertEqual(release.version, "1.0.1")
        self.assertEqual(release.tag_name, "v1.0.1")
        self.assertEqual(release.installer_name, "BackSeatAI-Setup.exe")
        self.assertEqual(release.installer_url, _installer_url("1.0.1"))
        self.assertEqual(release.sha256_url, _sums_url("1.0.1"))
        self.assertEqual(release.installer_size, 2048)
        self.assertIn("Notas", release.notes)

    def test_http_404_no_release(self):
        with patch.object(u.requests, "get", return_value=FakeResponse(404)):
            with self.assertRaises(u.NoReleaseError):
                u.fetch_latest_release()

    def test_http_403_rate_limit(self):
        response = FakeResponse(403, headers={"X-RateLimit-Remaining": "0"})
        with patch.object(u.requests, "get", return_value=response):
            with self.assertRaises(u.RateLimitError):
                u.fetch_latest_release()

    def test_http_403_without_rate_limit(self):
        response = FakeResponse(403, headers={"X-RateLimit-Remaining": "42"})
        with patch.object(u.requests, "get", return_value=response):
            with self.assertRaises(u.UpdateError) as ctx:
                u.fetch_latest_release()
        self.assertNotIsInstance(ctx.exception, u.RateLimitError)

    def test_http_429_rate_limit(self):
        with patch.object(u.requests, "get", return_value=FakeResponse(429)):
            with self.assertRaises(u.RateLimitError):
                u.fetch_latest_release()

    def test_timeout_is_clean_error(self):
        with patch.object(u.requests, "get", side_effect=requests.exceptions.Timeout()):
            with self.assertRaises(u.UpdateError) as ctx:
                u.fetch_latest_release()
        self.assertNotIsInstance(ctx.exception, u.NoReleaseError)

    def test_offline_is_clean_error(self):
        with patch.object(u.requests, "get", side_effect=requests.exceptions.ConnectionError()):
            with self.assertRaises(u.UpdateError):
                u.fetch_latest_release()

    def test_draft_ignored(self):
        payload = _api_payload(draft=True)
        with patch.object(u.requests, "get", return_value=FakeResponse(200, json_data=payload)):
            with self.assertRaises(u.NoReleaseError):
                u.fetch_latest_release()

    def test_prerelease_ignored(self):
        payload = _api_payload(prerelease=True)
        with patch.object(u.requests, "get", return_value=FakeResponse(200, json_data=payload)):
            with self.assertRaises(u.NoReleaseError):
                u.fetch_latest_release()

    def test_missing_installer_asset(self):
        payload = _api_payload(include_installer=False)
        with patch.object(u.requests, "get", return_value=FakeResponse(200, json_data=payload)):
            with self.assertRaises(u.UpdateError):
                u.fetch_latest_release()

    def test_untrusted_installer_url_rejected(self):
        payload = _api_payload(installer_url="http://evil.com/BackSeatAI-Setup.exe")
        with patch.object(u.requests, "get", return_value=FakeResponse(200, json_data=payload)):
            with self.assertRaises(u.UpdateError):
                u.fetch_latest_release()


def _make_release(version="1.0.1", installer_url=None, sums_url=None, size=0):
    return u.ReleaseInfo(
        version=version,
        tag_name=f"v{version}",
        notes="notas",
        html_url=f"https://github.com/JoaoSantosK/BackSeatAI/releases/tag/v{version}",
        installer_name="BackSeatAI-Setup.exe",
        installer_url=installer_url or _installer_url(version),
        installer_size=size,
        sha256_url=sums_url if sums_url is not None else _sums_url(version),
    )


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _patch_dir(self):
        return patch.object(u, "update_dir", return_value=self.tmp)

    def _get_factory(self, installer_bytes, sums_text, installer_final_url=None):
        def _get(url, **kwargs):
            if url.endswith("SHA256SUMS.txt"):
                return FakeResponse(200, text=sums_text, url=url)
            return FakeResponse(
                200, content=installer_bytes, url=installer_final_url or url
            )
        return _get

    def test_valid_download_saves_and_verifies(self):
        data = b"installer-bytes" * 1000
        digest = hashlib.sha256(data).hexdigest()
        sums = f"{digest}  BackSeatAI-Setup.exe\n"
        release = _make_release(size=len(data))
        progress = []
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(data, sums)
        ):
            path = u.download_and_verify_installer(
                release, progress_callback=lambda d, t: progress.append((d, t))
            )
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(path.name, "BackSeatAI-Setup-1.0.1.exe")
        self.assertFalse((path.parent / (path.name + ".part")).exists())
        self.assertTrue(progress)
        self.assertEqual(progress[-1][0], len(data))

    def test_hash_mismatch_removes_part_and_raises(self):
        data = b"installer-bytes"
        sums = f"{'b' * 64}  BackSeatAI-Setup.exe\n"
        release = _make_release(size=len(data))
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(data, sums)
        ):
            with self.assertRaises(ValueError):
                u.download_and_verify_installer(release)
        self.assertFalse((self.tmp / "BackSeatAI-Setup-1.0.1.exe").exists())
        self.assertFalse((self.tmp / "BackSeatAI-Setup-1.0.1.exe.part").exists())

    def test_cancel_removes_part(self):
        data = b"x" * 5000
        digest = hashlib.sha256(data).hexdigest()
        sums = f"{digest}  BackSeatAI-Setup.exe\n"
        release = _make_release(size=len(data))
        cancel = threading.Event()
        cancel.set()
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(data, sums)
        ):
            with self.assertRaises(u._DownloadCancelled):
                u.download_and_verify_installer(release, cancel_event=cancel)
        self.assertFalse((self.tmp / "BackSeatAI-Setup-1.0.1.exe.part").exists())
        self.assertFalse((self.tmp / "BackSeatAI-Setup-1.0.1.exe").exists())

    def test_untrusted_sums_url_blocked(self):
        release = _make_release(sums_url="https://evil.com/SHA256SUMS.txt")
        with self._patch_dir():
            with self.assertRaises(u.UpdateError):
                u.download_and_verify_installer(release)

    def test_untrusted_redirect_blocked(self):
        data = b"x"
        digest = hashlib.sha256(data).hexdigest()
        sums = f"{digest}  BackSeatAI-Setup.exe\n"
        release = _make_release(size=len(data))
        with self._patch_dir(), patch.object(
            u.requests,
            "get",
            side_effect=self._get_factory(
                data, sums, installer_final_url="https://evil.com/x.exe"
            ),
        ):
            with self.assertRaises(u.UpdateError):
                u.download_and_verify_installer(release)

    def test_missing_sums_hash_raises(self):
        release = _make_release(size=1)
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(b"x", "lixo\n")
        ):
            with self.assertRaises(u.UpdateError):
                u.download_and_verify_installer(release)


class CleanupTests(unittest.TestCase):
    def test_cleanup_removes_old_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / u.UPDATE_DIR_NAME
            directory.mkdir()
            (directory / "BackSeatAI-Setup-1.0.0.exe").write_bytes(b"old")
            (directory / "BackSeatAI-Setup-1.0.1.exe.part").write_bytes(b"part")
            (directory / "notas.txt").write_text("keep", encoding="utf-8")
            with patch.object(u.tempfile, "gettempdir", return_value=tmp):
                u.cleanup_old_installers()
            self.assertFalse((directory / "BackSeatAI-Setup-1.0.0.exe").exists())
            self.assertFalse((directory / "BackSeatAI-Setup-1.0.1.exe.part").exists())
            self.assertTrue((directory / "notas.txt").exists())

    def test_cleanup_absent_dir_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(u.tempfile, "gettempdir", return_value=tmp):
                u.cleanup_old_installers()


class LaunchInstallerTests(unittest.TestCase):
    def test_linux_refuses(self):
        with patch.object(u.sys, "platform", "linux"):
            with self.assertRaises(RuntimeError):
                u.launch_silent_installer("/tmp/x.exe")

    def test_missing_installer_raises(self):
        with patch.object(u.sys, "platform", "win32"):
            with self.assertRaises(FileNotFoundError):
                u.launch_silent_installer("/tmp/does-not-exist-xyz.exe")

    def test_windows_launches_detached(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer = Path(tmp) / "BackSeatAI-Setup.exe"
            installer.write_bytes(b"x")
            log_file = Path(tmp) / "logs" / "installer-update.log"
            with patch.object(u.sys, "platform", "win32"), patch.object(
                u, "installer_log_path", return_value=log_file
            ), patch.object(
                u.subprocess, "Popen"
            ) as popen, patch.object(
                u.subprocess, "DETACHED_PROCESS", 0x8, create=True
            ), patch.object(
                u.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True
            ):
                result = u.launch_silent_installer(installer)
            self.assertTrue(result)
            popen.assert_called_once()
            args, kwargs = popen.call_args
            self.assertEqual(
                args[0],
                [
                    str(installer),
                    "/SILENT",
                    "/SUPPRESSMSGBOXES",
                    "/NORESTART",
                    "/CLOSEAPPLICATIONS",
                    "/FORCECLOSEAPPLICATIONS",
                    "/SP-",
                    f"/LOG={log_file}",
                ],
            )
            self.assertEqual(kwargs["creationflags"], 0x8 | 0x200)
            self.assertTrue(kwargs["close_fds"])
            # Env sanitizado (anti-herança do bootloader PyInstaller antigo).
            self.assertIn("env", kwargs)
            self.assertNotIn("_MEIPASS", kwargs["env"])
            self.assertNotIn("_MEIPASS2", kwargs["env"])

    def test_windows_explicit_log_path_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer = Path(tmp) / "BackSeatAI-Setup.exe"
            installer.write_bytes(b"x")
            explicit = Path(tmp) / "custom-installer.log"
            with patch.object(u.sys, "platform", "win32"), patch.object(
                u.subprocess, "Popen"
            ) as popen:
                u.launch_silent_installer(installer, log_path=explicit)
            args, _ = popen.call_args
            self.assertIn(f"/LOG={explicit}", args[0])

    def test_windows_omits_log_when_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer = Path(tmp) / "BackSeatAI-Setup.exe"
            installer.write_bytes(b"x")
            with patch.object(u.sys, "platform", "win32"), patch.object(
                u, "installer_log_path", return_value=None
            ), patch.object(u.subprocess, "Popen") as popen:
                u.launch_silent_installer(installer)
            args, _ = popen.call_args
            self.assertFalse(any(str(a).startswith("/LOG") for a in args[0]))

    def test_installer_log_path_under_config_logs_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("core.config_manager.get_config_dir", return_value=tmp):
                path = u.installer_log_path()
            self.assertIsNotNone(path)
            self.assertEqual(path, Path(tmp) / "logs" / "installer-update.log")
            self.assertTrue(path.parent.is_dir())


class SyncVersionTests(unittest.TestCase):
    def test_print_reads_version(self):
        self.assertEqual(sync_version.read_current_version(), "1.0.0")

    def test_sync_updates_both_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version_py = root / "version.py"
            version_info = root / "version_info.txt"
            version_py.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
            version_info.write_text(
                "VSVersionInfo(\n"
                "  ffi=FixedFileInfo(\n"
                "    filevers=(1, 0, 0, 0),\n"
                "    prodvers=(1, 0, 0, 0),\n"
                "  ),\n"
                "  kids=[StringStruct('FileVersion', '1.0.0.0'),"
                " StringStruct('ProductVersion', '1.0.0')]\n"
                ")\n",
                encoding="utf-8",
            )
            sync_version.sync("1.2.3", version_py=version_py, version_info=version_info)
            self.assertIn('__version__ = "1.2.3"', version_py.read_text(encoding="utf-8"))
            info = version_info.read_text(encoding="utf-8")
            self.assertIn("filevers=(1, 2, 3, 0)", info)
            self.assertIn("prodvers=(1, 2, 3, 0)", info)
            self.assertIn("'FileVersion', '1.2.3.0'", info)
            self.assertIn("'ProductVersion', '1.2.3'", info)

    def test_rejects_invalid_version(self):
        with self.assertRaises(ValueError):
            sync_version.parse_version("1.2")
        with self.assertRaises(ValueError):
            sync_version.parse_version("abc")

    def test_repo_files_are_synced_at_1_0_0(self):
        # O ARQUIVO-fonte mantém o placeholder "1.0.0" (reescrito pelo CI antes do
        # build). O valor de runtime pode ser resolvido pela tag Git fora do pacote
        # congelado (ver ``core.version.resolve_source_version``), então checamos o
        # TEXTO do arquivo — não o atributo do módulo, que muda em modo dev/Linux.
        self.assertEqual(sync_version.read_current_version(), "1.0.0")
        info = (ROOT / "packaging" / "windows" / "version_info.txt").read_text(
            encoding="utf-8"
        )
        self.assertIn("filevers=(1, 0, 0, 0)", info)
        self.assertIn("prodvers=(1, 0, 0, 0)", info)
        self.assertIn("'FileVersion', '1.0.0.0'", info)
        self.assertIn("'ProductVersion', '1.0.0'", info)


class SourceVersionTests(unittest.TestCase):
    """Versão resolvida por tag Git ao rodar do código-fonte (Linux/dev)."""

    def test_resolves_git_tag_stripping_v_prefix(self):
        from core import version as core_version

        repo = Path(tempfile.mkdtemp())
        (repo / ".git").mkdir()
        completed = SimpleNamespace(returncode=0, stdout="v1.1.0\n")
        with patch("core.version.subprocess.run", return_value=completed) as run:
            self.assertEqual(core_version.resolve_source_version(repo_dir=repo), "1.1.0")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["git", "describe", "--tags", "--abbrev=0"])
        self.assertLessEqual(kwargs.get("timeout", 99.0), 1.0)

    def test_returns_placeholder_without_git_dir(self):
        from core import version as core_version

        repo = Path(tempfile.mkdtemp())
        with patch("core.version.subprocess.run") as run:
            self.assertEqual(core_version.resolve_source_version(repo_dir=repo), "1.0.0")
        run.assert_not_called()

    def test_falls_back_when_git_missing(self):
        from core import version as core_version

        repo = Path(tempfile.mkdtemp())
        (repo / ".git").mkdir()
        with patch("core.version.subprocess.run", side_effect=FileNotFoundError("git ausente")):
            self.assertEqual(core_version.resolve_source_version(repo_dir=repo), "1.0.0")

    def test_falls_back_on_git_error_exit(self):
        from core import version as core_version

        repo = Path(tempfile.mkdtemp())
        (repo / ".git").mkdir()
        completed = SimpleNamespace(returncode=128, stdout="")
        with patch("core.version.subprocess.run", return_value=completed):
            self.assertEqual(core_version.resolve_source_version(repo_dir=repo), "1.0.0")

    def test_frozen_build_is_not_overridden(self):
        from core import version as core_version

        # Em build empacotado a versão injetada pelo CI nunca é sobrescrita e o
        # Git nem chega a ser consultado.
        with patch.object(sys, "frozen", True, create=True), \
                patch("core.version.subprocess.run",
                      side_effect=AssertionError("git não deve rodar em frozen")):
            reloaded = importlib.reload(core_version)
            self.assertEqual(reloaded.__version__, "1.0.0")
        importlib.reload(core_version)  # restaura o comportamento de runtime


class ConfigKeysTests(unittest.TestCase):
    def test_default_config_has_update_keys(self):
        self.assertIn("auto_check_updates", DEFAULT_CONFIG)
        self.assertIn("skipped_update_version", DEFAULT_CONFIG)
        self.assertTrue(DEFAULT_CONFIG["auto_check_updates"])
        self.assertIsNone(DEFAULT_CONFIG["skipped_update_version"])

    def test_config_roundtrip_persists_skipped_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cm = ConfigManager(str(cfg_path))
            self.assertTrue(cm.get("auto_check_updates"))
            self.assertIsNone(cm.get("skipped_update_version"))
            cm.set("skipped_update_version", "1.5.0")
            cm.set("auto_check_updates", False)
            cm.save()
            cm2 = ConfigManager(str(cfg_path))
            self.assertEqual(cm2.get("skipped_update_version"), "1.5.0")
            self.assertFalse(cm2.get("auto_check_updates"))


class UpdateManagerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = ConfigManager(str(Path(self._tmp.name) / "config.json"))
        self.mgr = u.UpdateManager(self.cfg, parent=None)

    def test_update_available_emitted(self):
        received = []
        self.mgr.update_available.connect(lambda r, m: received.append((r, m)))
        with patch.object(u, "fetch_latest_release", return_value=_make_release("2.0.0")):
            self.mgr._check_worker(manual=False)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0].version, "2.0.0")
        self.assertFalse(received[0][1])

    def test_up_to_date_emitted(self):
        received = []
        self.mgr.up_to_date.connect(lambda c, m: received.append((c, m)))
        with patch.object(
            u, "fetch_latest_release", return_value=_make_release(u.CURRENT_VERSION)
        ):
            self.mgr._check_worker(manual=False)
        self.assertTrue(received)

    def test_check_failed_emitted(self):
        received = []
        self.mgr.check_failed.connect(lambda msg, m: received.append((msg, m)))
        with patch.object(u, "fetch_latest_release", side_effect=u.UpdateError("boom")):
            self.mgr._check_worker(manual=False)
        self.assertEqual(received, [("boom", False)])

    def test_auto_check_disabled_skips_network(self):
        self.cfg.set("auto_check_updates", False)
        calls = []
        with patch.object(u, "fetch_latest_release", side_effect=lambda: calls.append(1)):
            self.mgr._check_worker(manual=False)
        self.assertEqual(calls, [])

    def test_skipped_version_suppressed_on_auto(self):
        self.cfg.set("skipped_update_version", "2.0.0")
        received = []
        self.mgr.update_available.connect(lambda r, m: received.append(r))
        with patch.object(u, "fetch_latest_release", return_value=_make_release("2.0.0")):
            self.mgr._check_worker(manual=False)
        self.assertEqual(received, [])

    def test_skipped_version_still_reported_on_manual(self):
        self.cfg.set("skipped_update_version", "2.0.0")
        received = []
        self.mgr.update_available.connect(lambda r, m: received.append(r))
        with patch.object(u, "fetch_latest_release", return_value=_make_release("2.0.0")):
            self.mgr._check_worker(manual=True)
        self.assertEqual(len(received), 1)

    def test_newer_than_skipped_still_reported_on_auto(self):
        self.cfg.set("skipped_update_version", "2.0.0")
        received = []
        self.mgr.update_available.connect(lambda r, m: received.append(r))
        with patch.object(u, "fetch_latest_release", return_value=_make_release("2.1.0")):
            self.mgr._check_worker(manual=False)
        self.assertEqual(len(received), 1)

    def test_download_finished_emits_path(self):
        received = []
        expected = Path("/tmp/fake-setup.exe")
        self.mgr.download_finished.connect(lambda p: received.append(p))
        with patch.object(
            u, "download_and_verify_installer", return_value=expected
        ):
            self.mgr._download_worker(_make_release("2.0.0"))
        self.assertEqual(received, [str(expected)])

    def test_download_failed_emits_message(self):
        received = []
        self.mgr.download_failed.connect(lambda m: received.append(m))
        with patch.object(
            u, "download_and_verify_installer", side_effect=ValueError("hash ruim")
        ):
            self.mgr._download_worker(_make_release("2.0.0"))
        self.assertTrue(received)


if __name__ == "__main__":
    unittest.main()





