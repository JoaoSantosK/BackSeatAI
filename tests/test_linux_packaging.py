"""Testes do empacotamento Linux (tarball + instalador zero-sudo) e CI multi-OS.

Roda 100% offline e sem PyInstaller real: monta bundles ``dist/BackseatAI``
falsos em diretórios temporários e executa os scripts ``install.sh`` /
``uninstall.sh`` com ``HOME``/``XDG_*`` redirecionados para um sandbox.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import build
from core import updater as u
from core import version as core_version

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "packaging" / "linux" / "install.sh"
UNINSTALL_SH = ROOT / "packaging" / "linux" / "uninstall.sh"

# Testes que dependem de bash, bits de execução POSIX ou caminhos XDG só rodam
# no Linux; são pulados (skip) no CI Windows para não quebrar o job.
linux_only = unittest.skipUnless(
    sys.platform.startswith("linux"), "Requer Linux (bash/exec-bit/XDG)"
)


def _write_executable(path: Path, content: bytes = b"#!/bin/sh\necho hi\n") -> None:
    path.write_bytes(content)
    path.chmod(0o755)


def _make_fake_bundle(dist_dir: Path, *, with_binary: bool = True, with_models: bool = True) -> Path:
    """Cria um ``dist/BackseatAI`` falso (binário + _internal/models)."""
    bundle = dist_dir / build.APP_NAME
    bundle.mkdir(parents=True, exist_ok=True)
    if with_binary:
        _write_executable(bundle / build.APP_NAME)
    if with_models:
        models = bundle / "_internal" / "models"
        models.mkdir(parents=True, exist_ok=True)
        (models / "dummy.onnx").write_bytes(b"onnx")
    return bundle


def _extract_fake_bundle(target: Path) -> Path:
    """Simula a extração do .tar.gz: pasta raiz ``BackseatAI/`` com o bundle."""
    bundle_root = target / build.LINUX_BUNDLE_DIRNAME
    bundle_root.mkdir(parents=True, exist_ok=True)
    _write_executable(bundle_root / build.APP_NAME)
    shutil.copy2(INSTALL_SH, bundle_root / "install.sh")
    os.chmod(bundle_root / "install.sh", 0o755)
    shutil.copy2(UNINSTALL_SH, bundle_root / "uninstall.sh")
    os.chmod(bundle_root / "uninstall.sh", 0o755)
    shutil.copy2(ROOT / "assets" / "backseat-icon.png", bundle_root / "backseat-icon.png")
    return bundle_root


def _sandbox_env(root: Path) -> dict:
    """Ambiente isolado com HOME/XDG_* apontando para ``root``."""
    home = root / "home"
    data = root / "xdg_data"
    config = root / "xdg_config"
    cache = root / "xdg_cache"
    for directory in (home, data, config, cache):
        directory.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "XDG_DATA_HOME": str(data),
            "XDG_CONFIG_HOME": str(config),
            "XDG_CACHE_HOME": str(cache),
        }
    )
    env.pop("XDG_BIN_HOME", None)  # usa $HOME/.local/bin (padrão)
    return env


def _run_script(script: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TarballNameContractTests(unittest.TestCase):
    def test_tarball_name_matches_contract(self):
        self.assertEqual(build.LINUX_TARBALL_NAME, "BackSeatAI-Linux-x86_64.tar.gz")

    def test_bundle_prefix_matches_contract(self):
        self.assertEqual(build.LINUX_BUNDLE_DIRNAME, "BackseatAI")


@linux_only
class PackageLinuxTarballTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _package(self, bundle_dir: Path) -> Path:
        output = self.tmp / build.LINUX_TARBALL_NAME
        return build.package_linux_tarball(dist_dir=bundle_dir, output_path=output)

    def test_tarball_structure_and_exec_bits(self):
        bundle = _make_fake_bundle(self.tmp / "dist")
        tarball = self._package(bundle)
        self.assertTrue(tarball.is_file())

        with tarfile.open(tarball) as tar:
            names = tar.getnames()
            self.assertIn("BackseatAI/BackseatAI", names)
            self.assertIn("BackseatAI/install.sh", names)
            self.assertIn("BackseatAI/uninstall.sh", names)
            self.assertIn("BackseatAI/backseat-icon.png", names)
            # Bit executável preservado para binário e scripts.
            for member in ("BackseatAI/BackseatAI", "BackseatAI/install.sh", "BackseatAI/uninstall.sh"):
                self.assertTrue(tar.getmember(member).mode & 0o111, member)
            # Sem path traversal nem caminhos absolutos.
            for name in names:
                self.assertFalse(name.startswith("/"), name)
                self.assertNotIn("..", Path(name).parts, name)

    def test_tarball_missing_binary_raises(self):
        bundle = _make_fake_bundle(self.tmp / "dist", with_binary=False)
        with self.assertRaises(FileNotFoundError):
            self._package(bundle)

    def test_tarball_missing_models_raises(self):
        bundle = _make_fake_bundle(self.tmp / "dist", with_models=False)
        with self.assertRaises(FileNotFoundError):
            self._package(bundle)

    def test_tarball_overwrites_previous(self):
        bundle = _make_fake_bundle(self.tmp / "dist")
        first = self._package(bundle)
        size_first = first.stat().st_size
        # Recria e reempacota: não deve acumular membros nem falhar.
        second = self._package(bundle)
        self.assertEqual(first, second)
        self.assertGreater(size_first, 0)
        with tarfile.open(second) as tar:
            self.assertEqual(
                tar.getnames().count("BackseatAI/install.sh"), 1
            )


@linux_only
class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.bundle_root = _extract_fake_bundle(self.tmp / "extract")
        self.env = _sandbox_env(self.tmp)
        self.data = Path(self.env["XDG_DATA_HOME"])
        self.home = Path(self.env["HOME"])
        self.install_dir = self.data / "BackSeatAI" / "app"

    def test_install_places_bundle_icon_desktop_and_symlink(self):
        result = _run_script(self.bundle_root / "install.sh", self.env)
        self.assertEqual(result.returncode, 0, result.stderr)

        binary = self.install_dir / build.APP_NAME
        self.assertTrue(binary.is_file())
        self.assertTrue(os.access(binary, os.X_OK))

        icon = self.data / "icons" / "hicolor" / "256x256" / "apps" / "backseatai.png"
        self.assertTrue(icon.is_file())

        desktop = self.data / "applications" / "backseatai.desktop"
        content = desktop.read_text(encoding="utf-8")
        self.assertIn(f'Exec="{binary}"', content)
        self.assertIn("Icon=backseatai", content)
        self.assertIn("Terminal=false", content)
        self.assertIn("StartupNotify=true", content)
        self.assertIn("Categories=Utility;AudioVideo;", content)

        link = self.home / ".local" / "bin" / "backseatai"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.path.realpath(link), os.path.realpath(binary))

    def test_install_is_idempotent_upgrade(self):
        first = _run_script(self.bundle_root / "install.sh", self.env)
        self.assertEqual(first.returncode, 0, first.stderr)
        (self.bundle_root / build.APP_NAME).write_bytes(b"v2-binary")
        os.chmod(self.bundle_root / build.APP_NAME, 0o755)
        second = _run_script(self.bundle_root / "install.sh", self.env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.install_dir / build.APP_NAME).read_bytes(), b"v2-binary")
        leftovers = [
            p.name
            for p in (self.data / "BackSeatAI").iterdir()
            if p.name.startswith(".app.")
        ]
        self.assertEqual(leftovers, [])

    def test_install_without_binary_fails(self):
        (self.bundle_root / build.APP_NAME).unlink()
        result = _run_script(self.bundle_root / "install.sh", self.env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERRO", result.stderr)


@linux_only
class BashSyntaxTests(unittest.TestCase):
    def test_scripts_are_valid_bash(self):
        result = subprocess.run(
            ["bash", "-n", str(INSTALL_SH), str(UNINSTALL_SH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_scripts_are_executable(self):
        for script in (INSTALL_SH, UNINSTALL_SH):
            mode = stat.S_IMODE(script.stat().st_mode)
            self.assertTrue(mode & 0o111, f"{script} não é executável ({oct(mode)})")

    def test_scripts_never_invoke_privileged_tools(self):
        # Garantia de "zero sudo": nenhum comando privilegiado é invocado.
        forbidden = ("sudo ", "sudo\t", "pkexec", "dpkg")
        for script in (INSTALL_SH, UNINSTALL_SH):
            text = script.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"{script.name} contém '{token}'")


@linux_only
class UninstallScriptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.bundle_root = _extract_fake_bundle(self.tmp / "extract")
        self.env = _sandbox_env(self.tmp)
        self.data = Path(self.env["XDG_DATA_HOME"])
        self.home = Path(self.env["HOME"])
        self.config_dir = Path(self.env["XDG_CONFIG_HOME"]) / "backseatai"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "config.json").write_text("{}", encoding="utf-8")
        self.assertEqual(
            _run_script(self.bundle_root / "install.sh", self.env).returncode, 0
        )

    def test_uninstall_removes_app_but_preserves_config(self):
        result = _run_script(self.bundle_root / "uninstall.sh", self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.data / "BackSeatAI").exists())
        self.assertFalse((self.home / ".local" / "bin" / "backseatai").exists())
        self.assertFalse((self.data / "applications" / "backseatai.desktop").exists())
        self.assertFalse(
            (self.data / "icons" / "hicolor" / "256x256" / "apps" / "backseatai.png").exists()
        )
        self.assertTrue((self.config_dir / "config.json").is_file())

    def test_uninstall_purge_config_removes_config(self):
        result = _run_script(
            self.bundle_root / "uninstall.sh", self.env, "--purge-config"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.config_dir.exists())

    def test_uninstall_noop_when_not_installed(self):
        _run_script(self.bundle_root / "uninstall.sh", self.env)
        second = _run_script(self.bundle_root / "uninstall.sh", self.env)
        self.assertEqual(second.returncode, 0, second.stderr)


class MainVersionFlagTests(unittest.TestCase):
    def test_version_flag_prints_version_without_gui(self):
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        result = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "--version"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout.strip()
        self.assertTrue(out.startswith("BackSeatAI "), out)
        self.assertEqual(out, f"BackSeatAI {core_version.__version__}")


class MultiOsSumsTests(unittest.TestCase):
    """``parse_sha256_sums`` deve ler o SHA256SUMS.txt multi-OS do CI."""

    def setUp(self):
        self.win_hash = "1" * 64
        self.linux_hash = "a" * 64
        self.sums = (
            f"{self.win_hash}  BackSeatAI-Setup.exe\n"
            f"{self.linux_hash}  BackSeatAI-Linux-x86_64.tar.gz\n"
        )

    def test_parses_windows_asset(self):
        self.assertEqual(
            u.parse_sha256_sums(self.sums, "BackSeatAI-Setup.exe"), self.win_hash
        )

    def test_parses_linux_asset(self):
        self.assertEqual(
            u.parse_sha256_sums(self.sums, "BackSeatAI-Linux-x86_64.tar.gz"),
            self.linux_hash,
        )

    def test_missing_asset_raises(self):
        with self.assertRaises(ValueError):
            u.parse_sha256_sums(self.sums, "Nonexistent.bin")


class BuildLinuxWorkflowTests(unittest.TestCase):
    """Contrato do job ``build-linux``: openwakeword sem ``tflite-runtime``.

    ``openwakeword==0.6.0`` declara ``tflite-runtime`` (sem wheel para o Python
    3.12 no Linux) como dependência. O BackSeatAI usa
    ``inference_framework="onnx"``, então o CI instala openwakeword com
    ``--no-deps``. Este teste evita regressão futura no passo de instalação.
    Roda em qualquer plataforma (lê o YAML como texto).
    """

    def setUp(self):
        workflow = (ROOT / ".github" / "workflows" / "windows-build.yml").read_text(
            encoding="utf-8"
        )
        # Isola o trecho do job build-linux (do cabeçalho do job até o release).
        self.linux_job = workflow[
            workflow.index("\n  build-linux:") : workflow.index("\n  release:")
        ]

    def test_installs_openwakeword_with_no_deps(self):
        self.assertIn(
            "pip install --no-deps -r /tmp/requirements-linux-oww.txt",
            self.linux_job,
        )

    def test_uses_dynamic_requirements_split(self):
        self.assertIn("requirements-linux-base.txt", self.linux_job)
        self.assertIn("requirements-linux-oww.txt", self.linux_job)

    def test_does_not_install_full_requirements_in_linux_job(self):
        # Instalar requirements.txt completo puxaria tflite-runtime no Linux.
        self.assertNotIn("pip install -r requirements.txt", self.linux_job)

    def test_has_dependency_sanity_check(self):
        self.assertIn("Linux deps OK", self.linux_job)
        self.assertIn("from openwakeword.model import Model", self.linux_job)

    def test_runs_tests_under_xvfb(self):
        # pynput precisa de um servidor X no runner headless: xvfb deve ser
        # instalado e a suíte executada sob xvfb-run (mantendo Qt offscreen).
        self.assertIn("xvfb", self.linux_job)
        self.assertIn(
            "xvfb-run -a python -X faulthandler -m unittest discover -s tests -v",
            self.linux_job,
        )
        # Crash nativo (SIGSEGV) tem de sair com pilha Python no log do CI.
        self.assertIn('PYTHONFAULTHANDLER: "1"', self.linux_job)


if __name__ == "__main__":
    unittest.main()

