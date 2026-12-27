"""Testes do auto-updater Linux do BackSeatAI (zero-sudo, 1 clique).

Roda 100% offline e sem PyInstaller real: usa mocks de ``requests``, tarballs
falsos montados em diretórios temporários e um sandbox POSIX que executa o
helper real via ``/bin/sh`` (inclusive o rollback).
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core import updater as u
from core import updater_linux as ul

# Bits de execução/chmod e geteuid só existem no POSIX; no Windows os testes de
# permissão e de helper são pulados.
linux_only = unittest.skipUnless(
    sys.platform.startswith("linux"), "Requer Linux (bash/chmod/exec-bit)"
)
not_root = unittest.skipIf(
    getattr(os, "geteuid", lambda: 1)() == 0, "chmod não bloqueia root"
)

TARBALL_NAME = "BackSeatAI-Linux-x86_64.tar.gz"
VERSION = "1.2.0"


def _tarball_url(version: str = VERSION) -> str:
    return (
        "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
        f"v{version}/{TARBALL_NAME}"
    )


def _sums_url(version: str = VERSION) -> str:
    return (
        "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
        f"v{version}/SHA256SUMS.txt"
    )


def _exe_url(version: str = VERSION) -> str:
    return (
        "https://github.com/JoaoSantosK/BackSeatAI/releases/download/"
        f"v{version}/BackSeatAI-Setup.exe"
    )


class FakeResponse:
    """Resposta HTTP falsa compatível com o subconjunto usado pelo updater."""

    def __init__(self, status_code=200, json_data=None, text="", content=b"", url=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text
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


def _payload(assets, version: str = VERSION) -> dict:
    return {
        "tag_name": f"v{version}",
        "draft": False,
        "prerelease": False,
        "body": "Notas",
        "html_url": f"https://github.com/JoaoSantosK/BackSeatAI/releases/tag/v{version}",
        "assets": assets,
    }


def _linux_asset(version: str = VERSION) -> dict:
    return {"name": TARBALL_NAME, "browser_download_url": _tarball_url(version), "size": 123}


def _exe_asset(version: str = VERSION) -> dict:
    return {"name": "BackSeatAI-Setup.exe", "browser_download_url": _exe_url(version), "size": 456}


def _sums_asset(version: str = VERSION) -> dict:
    return {"name": "SHA256SUMS.txt", "browser_download_url": _sums_url(version), "size": 80}


def _linux_release(version: str = VERSION, installer_url=None, sums_url=None):
    return u.ReleaseInfo(
        version=version,
        tag_name=f"v{version}",
        notes="notas",
        html_url=f"https://github.com/JoaoSantosK/BackSeatAI/releases/tag/v{version}",
        installer_name=TARBALL_NAME,
        installer_url=installer_url if installer_url is not None else _tarball_url(version),
        installer_size=123,
        sha256_url=sums_url if sums_url is not None else _sums_url(version),
        asset_name=TARBALL_NAME,
    )


def _make_bundle(bundle_dir: Path, binary_content: str = "#!/bin/sh\necho v1\n") -> Path:
    """Cria um bundle BackSeatAI falso (binário executável + _internal)."""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    binary = bundle_dir / ul.LINUX_BINARY_NAME
    binary.write_text(binary_content, encoding="utf-8")
    binary.chmod(0o755)
    internal = bundle_dir / "_internal"
    internal.mkdir(exist_ok=True)
    (internal / "lib.so").write_bytes(b"so")
    return bundle_dir


def _make_tarball(
    tarball_path: Path,
    *,
    binary_content: str = "#!/bin/sh\necho v2\n",
    include_binary: bool = True,
    include_internal: bool = True,
) -> Path:
    """Monta um ``.tar.gz`` com a pasta raiz ``BackseatAI/``."""
    with tempfile.TemporaryDirectory() as tmp:
        bundle_root = Path(tmp) / ul.LINUX_BUNDLE_DIRNAME
        bundle_root.mkdir(parents=True)
        if include_binary:
            binary = bundle_root / ul.LINUX_BINARY_NAME
            binary.write_text(binary_content, encoding="utf-8")
            binary.chmod(0o755)
        if include_internal:
            (bundle_root / "_internal").mkdir()
            (bundle_root / "_internal" / "x").write_bytes(b"y")
        with tarfile.open(tarball_path, "w:gz") as tar:
            tar.add(bundle_root, arcname=ul.LINUX_BUNDLE_DIRNAME)
    return tarball_path


def _write_manual_tarball(tarball_path: Path, members) -> Path:
    """Escreve um tarball com membros crus (para testes anti-Tar Slip).

    ``members`` é uma lista de ``(name, type, linkname)``.
    """
    with tarfile.open(tarball_path, "w:gz") as tar:
        for name, member_type, linkname in members:
            info = tarfile.TarInfo(name=name)
            info.type = member_type
            info.linkname = linkname
            if member_type == tarfile.REGTYPE:
                data = b"x"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)
    return tarball_path


class ConstantsTests(unittest.TestCase):
    def test_contract_constants(self):
        self.assertEqual(ul.LINUX_TARBALL_NAME, "BackSeatAI-Linux-x86_64.tar.gz")
        self.assertEqual(ul.LINUX_BUNDLE_DIRNAME, "BackseatAI")
        self.assertEqual(ul.LINUX_BINARY_NAME, "BackseatAI")
        self.assertEqual(ul.SUPPORTED_LINUX_ARCHS, frozenset({"x86_64", "amd64"}))
        # core.updater expõe o mesmo nome (fonte única de verdade).
        self.assertEqual(u.LINUX_TARBALL_NAME, ul.LINUX_TARBALL_NAME)


class ArchTests(unittest.TestCase):
    def test_supported_and_unsupported(self):
        self.assertTrue(ul.is_supported_linux_arch("x86_64"))
        self.assertTrue(ul.is_supported_linux_arch("AMD64"))
        self.assertFalse(ul.is_supported_linux_arch("aarch64"))
        self.assertFalse(ul.is_supported_linux_arch("arm64"))
        self.assertFalse(ul.is_supported_linux_arch(""))

    def test_none_uses_platform_machine(self):
        self.assertIsInstance(ul.is_supported_linux_arch(None), bool)


class AssetSelectionTests(unittest.TestCase):
    def _fetch(self, payload, **kwargs):
        with patch.object(u.requests, "get", return_value=FakeResponse(200, json_data=payload)):
            return u.fetch_latest_release(**kwargs)

    def test_windows_selects_setup_exe(self):
        release = self._fetch(_payload([_exe_asset(), _sums_asset()]), platform_name="win32")
        self.assertEqual(release.installer_name, "BackSeatAI-Setup.exe")
        self.assertEqual(release.installer_url, _exe_url())
        self.assertEqual(release.asset_name, "BackSeatAI-Setup.exe")

    def test_default_keeps_windows_behavior(self):
        # Sem platform_name o comportamento histórico (Windows) é preservado.
        release = self._fetch(_payload([_exe_asset(), _sums_asset()]))
        self.assertEqual(release.installer_name, "BackSeatAI-Setup.exe")

    def test_linux_x86_64_selects_tarball(self):
        release = self._fetch(
            _payload([_exe_asset(), _linux_asset(), _sums_asset()]),
            platform_name="linux",
            machine="x86_64",
        )
        self.assertEqual(release.asset_name, TARBALL_NAME)
        self.assertEqual(release.installer_name, TARBALL_NAME)
        self.assertEqual(release.installer_url, _tarball_url())
        self.assertEqual(release.sha256_url, _sums_url())

    def test_linux_without_tarball_does_not_raise(self):
        # Release antiga/sem tarball: devolve a versão nova para a UI oferecer o
        # link, sem tratar como erro (diferente do Windows).
        release = self._fetch(
            _payload([_exe_asset(), _sums_asset()]), platform_name="linux", machine="x86_64"
        )
        self.assertEqual(release.version, VERSION)
        self.assertEqual(release.installer_url, "")
        self.assertEqual(release.asset_name, "")

    def test_windows_missing_installer_still_raises(self):
        with self.assertRaises(u.UpdateError):
            self._fetch(_payload([_sums_asset()]), platform_name="win32")

    def test_multi_os_sums_returns_correct_hash_per_asset(self):
        win_hash = "1" * 64
        linux_hash = "a" * 64
        sums = f"{win_hash}  BackSeatAI-Setup.exe\n{linux_hash}  {TARBALL_NAME}\n"
        self.assertEqual(u.parse_sha256_sums(sums, "BackSeatAI-Setup.exe"), win_hash)
        self.assertEqual(u.parse_sha256_sums(sums, TARBALL_NAME), linux_hash)


class DownloadVerifyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _patch_dir(self):
        return patch.object(u, "update_dir", return_value=self.tmp)

    def _get_factory(self, content, sums_text):
        def _get(url, **kwargs):
            if url.endswith("SHA256SUMS.txt"):
                return FakeResponse(200, text=sums_text, url=url)
            return FakeResponse(200, content=content, url=url)
        return _get

    def test_valid_tarball_saved_and_verified(self):
        data = b"tarball-bytes" * 500
        digest = hashlib.sha256(data).hexdigest()
        sums = f"{digest}  {TARBALL_NAME}\n"
        release = _linux_release()
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(data, sums)
        ):
            path = u.download_and_verify_installer(release)
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(path.name, f"BackSeatAI-Linux-{VERSION}.tar.gz")
        self.assertFalse((path.parent / (path.name + ".part")).exists())

    def test_hash_mismatch_removes_part_and_raises(self):
        data = b"tarball-bytes"
        sums = f"{'b' * 64}  {TARBALL_NAME}\n"
        release = _linux_release()
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(data, sums)
        ):
            with self.assertRaises(ValueError):
                u.download_and_verify_installer(release)
        self.assertFalse((self.tmp / f"BackSeatAI-Linux-{VERSION}.tar.gz").exists())
        self.assertFalse((self.tmp / f"BackSeatAI-Linux-{VERSION}.tar.gz.part").exists())

    def test_cancel_removes_part(self):
        import threading

        data = b"x" * 5000
        digest = hashlib.sha256(data).hexdigest()
        sums = f"{digest}  {TARBALL_NAME}\n"
        release = _linux_release()
        cancel = threading.Event()
        cancel.set()
        with self._patch_dir(), patch.object(
            u.requests, "get", side_effect=self._get_factory(data, sums)
        ):
            with self.assertRaises(u._DownloadCancelled):
                u.download_and_verify_installer(release, cancel_event=cancel)
        self.assertFalse((self.tmp / f"BackSeatAI-Linux-{VERSION}.tar.gz.part").exists())

    def test_cleanup_removes_old_tarballs(self):
        updater_dir = self.tmp / u.UPDATE_DIR_NAME
        updater_dir.mkdir(parents=True, exist_ok=True)
        (updater_dir / "BackSeatAI-Linux-1.0.0.tar.gz").write_bytes(b"old")
        (updater_dir / "BackSeatAI-Linux-1.0.1.tar.gz.part").write_bytes(b"part")
        (updater_dir / "keep.txt").write_text("keep")
        with patch.object(u.tempfile, "gettempdir", return_value=str(self.tmp)):
            u.cleanup_old_installers()
        self.assertFalse((updater_dir / "BackSeatAI-Linux-1.0.0.tar.gz").exists())
        self.assertFalse((updater_dir / "BackSeatAI-Linux-1.0.1.tar.gz.part").exists())
        self.assertTrue((updater_dir / "keep.txt").exists())


class TarSlipTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _extract(self, members):
        tarball = _write_manual_tarball(self.tmp / "evil.tar.gz", members)
        staging = self.tmp / "stage"
        return ul.extract_tarball_safe(tarball, staging)

    def test_rejects_absolute_path(self):
        with self.assertRaises(ul.LinuxUpdateError):
            self._extract([("/etc/passwd", tarfile.REGTYPE, "")])

    def test_rejects_parent_traversal(self):
        with self.assertRaises(ul.LinuxUpdateError):
            self._extract([("../evil", tarfile.REGTYPE, "")])

    def test_rejects_symlink_escape(self):
        with self.assertRaises(ul.LinuxUpdateError):
            self._extract([("BackseatAI/link", tarfile.SYMTYPE, "../../etc")])

    def test_rejects_absolute_symlink(self):
        with self.assertRaises(ul.LinuxUpdateError):
            self._extract([("BackseatAI/link", tarfile.SYMTYPE, "/etc")])

    def test_rejects_hardlink_escape(self):
        with self.assertRaises(ul.LinuxUpdateError):
            self._extract([("BackseatAI/hard", tarfile.LNKTYPE, "../../etc")])

    def test_rejects_device_node(self):
        with self.assertRaises(ul.LinuxUpdateError):
            self._extract([("BackseatAI/dev", tarfile.CHRTYPE, "")])

    def test_rejects_missing_binary(self):
        tarball = _make_tarball(self.tmp / "ok.tar.gz", include_binary=False)
        with self.assertRaises(ul.LinuxUpdateError):
            ul.extract_tarball_safe(tarball, self.tmp / "stage")

    def test_rejects_missing_internal(self):
        tarball = _make_tarball(self.tmp / "ok.tar.gz", include_internal=False)
        with self.assertRaises(ul.LinuxUpdateError):
            ul.extract_tarball_safe(tarball, self.tmp / "stage")

    def test_rejection_cleans_staging(self):
        tarball = _write_manual_tarball(
            self.tmp / "evil.tar.gz", [("../evil", tarfile.REGTYPE, "")]
        )
        staging = self.tmp / "stage"
        with self.assertRaises(ul.LinuxUpdateError):
            ul.extract_tarball_safe(tarball, staging)
        self.assertFalse(staging.exists())

    def test_valid_tarball_extracts_with_exec_bit(self):
        tarball = _make_tarball(self.tmp / "ok.tar.gz")
        app_dir = ul.extract_tarball_safe(tarball, self.tmp / "stage")
        self.assertTrue((app_dir / ul.LINUX_BINARY_NAME).is_file())
        self.assertTrue((app_dir / "_internal").is_dir())
        self.assertTrue(os.access(app_dir / ul.LINUX_BINARY_NAME, os.X_OK))


@linux_only
@not_root
class InstallDirValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_valid_bundle(self):
        bundle = _make_bundle(self.tmp / "app")
        self.assertEqual(ul.validate_linux_install_dir(bundle), (True, None))

    def test_missing_binary(self):
        bundle = _make_bundle(self.tmp / "app")
        (bundle / ul.LINUX_BINARY_NAME).unlink()
        self.assertEqual(ul.validate_linux_install_dir(bundle), (False, "invalid_install_dir"))

    def test_missing_internal(self):
        bundle = _make_bundle(self.tmp / "app")
        shutil.rmtree(bundle / "_internal")
        self.assertEqual(ul.validate_linux_install_dir(bundle), (False, "invalid_install_dir"))

    def test_not_a_directory(self):
        not_dir = self.tmp / "file"
        not_dir.write_text("x")
        self.assertEqual(ul.validate_linux_install_dir(not_dir), (False, "invalid_install_dir"))

    def test_no_write_permission_on_dir(self):
        bundle = _make_bundle(self.tmp / "app")
        bundle.chmod(0o500)
        self.addCleanup(bundle.chmod, 0o700)
        self.assertEqual(ul.validate_linux_install_dir(bundle), (False, "no_write_permission"))

    def test_no_write_permission_on_parent(self):
        parent = self.tmp / "ro_parent"
        parent.mkdir()
        bundle = _make_bundle(parent / "app")
        parent.chmod(0o500)
        self.addCleanup(parent.chmod, 0o700)
        self.assertEqual(ul.validate_linux_install_dir(bundle), (False, "no_write_permission"))


@linux_only
class CanApplyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_dev_mode(self):
        self.assertEqual(u.can_apply_in_place_update(frozen=False), (False, "dev_mode"))

    def test_windows_frozen(self):
        bundle = self.tmp / "win_bundle"
        bundle.mkdir()
        (bundle / "BackseatAI.exe").write_bytes(b"x")
        (bundle / "_internal").mkdir()
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="win32", frozen=True, install_dir=bundle
            ),
            (True, None),
        )

    def test_windows_invalid_dir(self):
        not_bundle = self.tmp / "not_bundle"
        not_bundle.mkdir()
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="win32", frozen=True, install_dir=not_bundle
            ),
            (False, "invalid_install_dir"),
        )

    def test_linux_valid(self):
        bundle = _make_bundle(self.tmp / "app")
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="linux", frozen=True, machine="x86_64", install_dir=bundle
            ),
            (True, None),
        )

    def test_linux_unsupported_arch(self):
        bundle = _make_bundle(self.tmp / "app")
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="linux", frozen=True, machine="aarch64", install_dir=bundle
            ),
            (False, "unsupported_arch"),
        )

    def test_linux_invalid_dir(self):
        not_bundle = self.tmp / "notbundle"
        not_bundle.mkdir()
        self.assertEqual(
            u.can_apply_in_place_update(
                platform_name="linux", frozen=True, machine="x86_64", install_dir=not_bundle
            ),
            (False, "invalid_install_dir"),
        )

    def test_other_os(self):
        self.assertEqual(
            u.can_apply_in_place_update(platform_name="darwin", frozen=True),
            (False, "unsupported_os"),
        )


class EnvSanitizeTests(unittest.TestCase):
    def test_restores_ld_library_path_from_orig(self):
        env = {"LD_LIBRARY_PATH": "/old", "LD_LIBRARY_PATH_ORIG": "/usr/lib", "PATH": "/bin"}
        clean = ul.build_clean_restart_env(env)
        self.assertEqual(clean["LD_LIBRARY_PATH"], "/usr/lib")
        self.assertNotIn("LD_LIBRARY_PATH_ORIG", clean)
        self.assertEqual(clean["PATH"], "/bin")

    def test_removes_ld_library_path_when_no_orig(self):
        clean = ul.build_clean_restart_env({"LD_LIBRARY_PATH": "/old"})
        self.assertNotIn("LD_LIBRARY_PATH", clean)

    def test_removes_ld_library_path_when_orig_empty(self):
        env = {"LD_LIBRARY_PATH": "/old", "LD_LIBRARY_PATH_ORIG": ""}
        clean = ul.build_clean_restart_env(env)
        self.assertNotIn("LD_LIBRARY_PATH", clean)
        self.assertNotIn("LD_LIBRARY_PATH_ORIG", clean)

    def test_removes_qt_python_and_meipass_vars(self):
        env = {
            "QT_PLUGIN_PATH": "/old/plugins",
            "QML2_IMPORT_PATH": "/old/qml",
            "QML_IMPORT_PATH": "/old/qml2",
            "QT_QPA_PLATFORM_PLUGIN_PATH": "/old/p",
            "PYTHONHOME": "/old/py",
            "PYTHONPATH": "/old/pp",
            "_MEIPASS": "/tmp/mei",
            "_MEIPASS2": "/tmp/mei2",
        }
        clean = ul.build_clean_restart_env(env)
        for var in env:
            self.assertNotIn(var, clean)

    def test_restores_qt_plugin_path_from_orig(self):
        env = {"QT_PLUGIN_PATH": "/old", "QT_PLUGIN_PATH_ORIG": "/usr/qt/plugins"}
        clean = ul.build_clean_restart_env(env)
        self.assertEqual(clean["QT_PLUGIN_PATH"], "/usr/qt/plugins")
        self.assertNotIn("QT_PLUGIN_PATH_ORIG", clean)

    def test_default_reads_os_environ(self):
        with patch.dict(
            os.environ, {"LD_LIBRARY_PATH": "x", "LD_LIBRARY_PATH_ORIG": "y"}, clear=False
        ):
            clean = ul.build_clean_restart_env()
        self.assertEqual(clean["LD_LIBRARY_PATH"], "y")


@linux_only
class HelperScriptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _run_helper(self, install_dir, staged_app_dir, staging_root, tarball, old_pid, script):
        log = self.tmp / "helper.log"
        return subprocess.run(
            [
                "/bin/sh",
                str(script),
                str(old_pid),
                str(install_dir),
                str(staged_app_dir),
                str(staging_root),
                str(tarball),
                str(log),
                str(script),
            ],
            capture_output=True,
            text=True,
        )

    def test_script_is_safe_and_valid_sh(self):
        script_text = ul.render_linux_updater_script()
        for token in ("sudo", "pkexec", "dpkg"):
            self.assertNotIn(token, script_text)
        script = self.tmp / "helper.sh"
        script.write_text(script_text, encoding="utf-8")
        check = subprocess.run(["/bin/sh", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_render_uses_only_positional_args(self):
        # Nenhum caminho deve ser interpolado literalmente no corpo do script.
        script_text = ul.render_linux_updater_script()
        self.assertIn('INSTALL_DIR="$2"', script_text)
        self.assertIn('STAGED_APP_DIR="$3"', script_text)

    def test_launch_helper_spawns_detached_and_returns_script(self):
        install_dir = _make_bundle(self.tmp / "app")
        tarball = _make_tarball(self.tmp / "pkg.tar.gz")
        with patch.object(ul.subprocess, "Popen") as popen:
            script = ul.launch_linux_updater_helper(
                tarball, install_dir, pid=1234, log_file=self.tmp / "l.log"
            )
        self.assertTrue(script.exists())
        self.assertTrue(script.name.endswith(".sh"))
        args, kwargs = popen.call_args
        self.assertEqual(args[0][0], "/bin/sh")
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])
        self.assertEqual(kwargs["env"], ul.build_clean_restart_env())
        # o staging preparado deve ser irmão do install_dir
        self.assertEqual(script.parent, install_dir.parent)

    def _dead_pid(self) -> int:
        finished = subprocess.Popen(["/bin/true"])
        finished.wait()
        return finished.pid

    def test_helper_applies_update_and_relaunches(self):
        install_dir = _make_bundle(self.tmp / "app", "#!/bin/sh\necho v1\n")
        marker = self.tmp / "started.txt"
        tarball = _make_tarball(
            self.tmp / "pkg.tar.gz",
            binary_content=f"#!/bin/sh\necho started > '{marker}'\n",
        )
        old_pid = self._dead_pid()
        staging_root, staged_app_dir = ul.prepare_linux_staging(tarball, install_dir, pid=old_pid)
        script = self.tmp / "helper.sh"
        script.write_text(ul.render_linux_updater_script(), encoding="utf-8")

        result = self._run_helper(install_dir, staged_app_dir, staging_root, tarball, old_pid, script)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("started", (install_dir / ul.LINUX_BINARY_NAME).read_text())
        self.assertFalse(staging_root.exists())
        self.assertFalse(tarball.exists())
        self.assertFalse(script.exists())
        self.assertFalse(any(p.name.startswith("app.bak-update") for p in self.tmp.iterdir()))
        for _ in range(60):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists())

    def test_helper_rolls_back_on_move_failure(self):
        install_dir = _make_bundle(self.tmp / "app", "#!/bin/sh\necho v1-original\n")
        tarball = _make_tarball(self.tmp / "pkg.tar.gz")
        # Força falha no 2o mv: o staging aponta para um caminho inexistente.
        staged_app_dir = self.tmp / "does-not-exist"
        staging_root = self.tmp / "staging-absent"
        old_pid = self._dead_pid()
        script = self.tmp / "helper.sh"
        script.write_text(ul.render_linux_updater_script(), encoding="utf-8")

        result = self._run_helper(install_dir, staged_app_dir, staging_root, tarball, old_pid, script)

        self.assertNotEqual(result.returncode, 0)
        # Bundle original restaurado intacto, sem backup residual.
        self.assertTrue(install_dir.is_dir())
        self.assertIn("v1-original", (install_dir / ul.LINUX_BINARY_NAME).read_text())
        self.assertFalse(any(p.name.startswith("app.bak-update") for p in self.tmp.iterdir()))
        self.assertFalse(script.exists())

    def test_helper_handles_paths_with_spaces(self):
        base = self.tmp / "My App Dir"
        base.mkdir()
        install_dir = _make_bundle(base / "app", "#!/bin/sh\necho v1\n")
        marker = base / "started.txt"
        tarball = _make_tarball(
            base / "pkg.tar.gz",
            binary_content=f"#!/bin/sh\necho ok > '{marker}'\n",
        )
        old_pid = self._dead_pid()
        staging_root, staged_app_dir = ul.prepare_linux_staging(tarball, install_dir, pid=old_pid)
        script = base / "helper.sh"
        script.write_text(ul.render_linux_updater_script(), encoding="utf-8")

        result = self._run_helper(install_dir, staged_app_dir, staging_root, tarball, old_pid, script)

        self.assertEqual(result.returncode, 0, result.stderr)
        for _ in range(60):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists())

    def test_helper_waits_for_live_process(self):
        install_dir = _make_bundle(self.tmp / "app", "#!/bin/sh\necho v1\n")
        marker = self.tmp / "started.txt"
        tarball = _make_tarball(
            self.tmp / "pkg.tar.gz",
            binary_content=f"#!/bin/sh\necho started > '{marker}'\n",
        )
        child = subprocess.Popen(["/bin/sh", "-c", "sleep 0.5"])
        old_pid = child.pid
        # Reap em paralelo: enquanto não for coletado, o PID fica zombie e o
        # helper o enxergaria como "vivo"; após ~0.5s ele sai de fato.
        reaper = threading.Thread(target=child.wait, daemon=True)
        reaper.start()
        self.addCleanup(reaper.join, 5.0)
        staging_root, staged_app_dir = ul.prepare_linux_staging(tarball, install_dir, pid=old_pid)
        script = self.tmp / "helper.sh"
        script.write_text(ul.render_linux_updater_script(), encoding="utf-8")

        result = self._run_helper(install_dir, staged_app_dir, staging_root, tarball, old_pid, script)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("started", (install_dir / ul.LINUX_BINARY_NAME).read_text())

    def test_config_dir_outside_bundle_preserved(self):
        config_dir = self.tmp / ".config" / "backseatai"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text('{"k": 1}')
        install_dir = _make_bundle(self.tmp / "app")
        tarball = _make_tarball(self.tmp / "pkg.tar.gz")
        old_pid = self._dead_pid()
        staging_root, staged_app_dir = ul.prepare_linux_staging(tarball, install_dir, pid=old_pid)
        script = self.tmp / "helper.sh"
        script.write_text(ul.render_linux_updater_script(), encoding="utf-8")

        self._run_helper(install_dir, staged_app_dir, staging_root, tarball, old_pid, script)

        self.assertEqual((config_dir / "config.json").read_text(), '{"k": 1}')


class UIIntegrationTests(unittest.TestCase):
    """Integração do UpdateDialog com can_apply_in_place_update (offscreen)."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _dialog(self, release, can_apply_result, platform_name="linux"):
        from ui import update_dialog as ud

        # UpdateDialog lê sys.platform (via ``_apply_warning_text``) ao montar a
        # UI, então o cenário precisa ser determinístico no runner (Linux x
        # windows-latest): patch explícito em sys.platform.
        with patch.object(sys, "platform", platform_name), patch.object(
            ud, "can_apply_in_place_update", return_value=can_apply_result
        ):
            return ud.UpdateDialog(release, VERSION)

    @staticmethod
    def _warn_texts(dlg):
        from PySide6.QtWidgets import QLabel

        return [w.text() for w in dlg.findChildren(QLabel) if w.objectName() == "warn"]

    def test_dev_mode_shows_release_button_and_hint(self):
        dlg = self._dialog(_linux_release(), (False, "dev_mode"), platform_name="linux")
        try:
            self.assertFalse(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Abrir página da Release")
            self.assertTrue(any("código-fonte" in text for text in self._warn_texts(dlg)))
        finally:
            dlg.close()

    def test_frozen_supported_shows_update_button(self):
        dlg = self._dialog(_linux_release(), (True, None), platform_name="linux")
        try:
            self.assertTrue(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Atualizar agora")
            joined = " ".join(self._warn_texts(dlg))
            self.assertNotIn("instalador Windows", joined)
            self.assertNotIn("SmartScreen", joined)  # Linux: sem texto de Windows
        finally:
            dlg.close()

    def test_no_write_permission_fallback(self):
        dlg = self._dialog(
            _linux_release(), (False, "no_write_permission"), platform_name="linux"
        )
        try:
            self.assertFalse(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Abrir página da Release")
            self.assertTrue(any("permissão" in text for text in self._warn_texts(dlg)))
        finally:
            dlg.close()

    def test_unsupported_arch_fallback(self):
        dlg = self._dialog(
            _linux_release(), (False, "unsupported_arch"), platform_name="linux"
        )
        try:
            self.assertFalse(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Abrir página da Release")
            self.assertTrue(any("Arquitetura" in text for text in self._warn_texts(dlg)))
        finally:
            dlg.close()

    def test_missing_asset_falls_back_to_release_link(self):
        release = _linux_release(installer_url="", sums_url="")
        dlg = self._dialog(release, (True, None), platform_name="linux")
        try:
            self.assertFalse(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Abrir página da Release")
        finally:
            dlg.close()

    def test_windows_shows_smartscreen_warning(self):
        # Cenário Windows explícito (independe do SO do runner): o aviso de
        # SmartScreen aparece e o botão de 1 clique fica habilitado.
        dlg = self._dialog(_linux_release(), (True, None), platform_name="win32")
        try:
            self.assertTrue(dlg._can_apply)
            self.assertEqual(dlg.btn_primary.text(), "Atualizar agora")
            self.assertTrue(any("SmartScreen" in text for text in self._warn_texts(dlg)))
        finally:
            dlg.close()

    def test_linux_warning_text_has_no_smartscreen(self):
        from ui import update_dialog as ud

        with patch.object(sys, "platform", "linux"):
            self.assertNotIn("SmartScreen", ud._apply_warning_text(sys.platform))
        with patch.object(sys, "platform", "win32"):
            self.assertIn("SmartScreen", ud._apply_warning_text(sys.platform))


if __name__ == "__main__":
    unittest.main()








