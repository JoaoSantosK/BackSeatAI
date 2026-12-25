#!/usr/bin/env python3
"""Script de build do BackseatAI com PyInstaller (``--onedir``).

Prioriza inicialização rápida e baixo consumo: gera uma pasta ``dist/BackseatAI``
com o binário + dependências em vez de um único arquivo.

Uso:
    python build.py                     # gera dist/BackseatAI/
    python build.py --require-models    # falha se os modelos offline estiverem ausentes
    python build.py --install-desktop   # também cria atalho no menu (Linux)
    python build.py --package-tarball   # também gera dist/BackSeatAI-Linux-x86_64.tar.gz (Linux)

Requisitos na .venv: ``pyinstaller`` e ``Pillow`` (para o ícone .ico).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS_DIR = ROOT / "assets"
MODELS_DIR = ROOT / "models"
DEFAULT_PNG = ASSETS_DIR / "backseat-icon.png"
ICON_ICO = ASSETS_DIR / "icon.ico"
APP_NAME = "BackseatAI"

# --- Empacotamento Linux (.tar.gz) ----------------------------------------- #
# Nome oficial do asset Linux publicado na Release (não alterar sem alinhar o
# auto-updater e o workflow de CI).
LINUX_TARBALL_NAME = "BackSeatAI-Linux-x86_64.tar.gz"
# Pasta raiz DENTRO do .tar.gz (o usuário final extrai e roda ./BackseatAI/install.sh).
LINUX_BUNDLE_DIRNAME = "BackseatAI"
# Scripts/ícone que acompanham o bundle na raiz do tarball (nome, modo).
LINUX_BUNDLE_EXTRAS = (
    (Path("packaging") / "linux" / "install.sh", "install.sh", 0o755),
    (Path("packaging") / "linux" / "uninstall.sh", "uninstall.sh", 0o755),
    (Path("assets") / "backseat-icon.png", "backseat-icon.png", 0o644),
)

# Metadados Windows opcionais (--version-file do PyInstaller).
VERSION_FILE = ROOT / "packaging" / "windows" / "version_info.txt"

# Modelos offline obrigatórios quando o build usa ``--require-models``.
# Caminhos relativos à raiz do projeto; falha claro se algum estiver ausente.
REQUIRED_MODEL_FILES = (
    "models/openwakeword/melspectrogram.onnx",
    "models/openwakeword/embedding_model.onnx",
    "models/openwakeword/hey_jarvis_v0.1.onnx",
    "models/openwakeword/alexa_v0.1.onnx",
    "models/openwakeword/hey_mycroft_v0.1.onnx",
    "models/openwakeword/hey_rhasspy_v0.1.onnx",
    "models/vosk-model-small-pt-0.3/final.mdl",
    "models/vosk-model-small-pt-0.3/mfcc.conf",
)


# Módulos que o PyInstaller não descobre sozinho (carregados dinamicamente).
HIDDEN_IMPORTS = [
    "core.game_launcher",
    "openwakeword",
    "openwakeword.model",
    "onnxruntime",
    "sounddevice",
    "edge_tts",
    "pynput",
    "numpy",
    "scipy",
    "scipy.signal",
    "vosk",
    "miniaudio",
    "noisereduce",
    "silero_vad_lite",
    "sklearn",
    "pkg_resources",
]

# Pacotes cujos dados/binários nativos precisam ser coletados inteiros.
# Obs.: silero_vad_lite fica de fora daqui de propósito -- seu .so/.onnx são
# embarcados explicitamente via _native_data_dirs() (o --collect-all não copia
# o .so dentro da subpasta data/, quebrando o carregamento por ctypes).
COLLECT_ALL = [
    "openwakeword",
    "onnxruntime",
    "vosk",
    "miniaudio",
    "edge_tts",
]


def ensure_ico() -> None:
    """Gera (ou regenera) ``assets/icon.ico`` a partir do PNG oficial.

    Regenera quando o ``.ico`` não existe ou quando o PNG é mais recente
    (``mtime``), mantendo as resoluções 16..256 px.
    """
    if ICON_ICO.is_file():
        if not DEFAULT_PNG.is_file():
            return
        if ICON_ICO.stat().st_mtime >= DEFAULT_PNG.stat().st_mtime:
            return
    try:
        from PIL import Image  # noqa: PLC0415

        if not DEFAULT_PNG.is_file():
            print(f"[build] Aviso: {DEFAULT_PNG} não encontrado; sem .ico para Windows.")
            return
        image = Image.open(DEFAULT_PNG).convert("RGBA")
        image.save(ICON_ICO, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        print(f"[build] assets/icon.ico gerado a partir de {DEFAULT_PNG.name}")
    except Exception as exc:  # pragma: no cover - best effort
        print(f"[build] Aviso: não foi possível gerar icon.ico ({exc}).")


def missing_required_models(root: Path = ROOT) -> list[str]:
    """Lista os modelos offline obrigatórios ausentes/vazios (caminhos relativos)."""
    missing: list[str] = []
    for relative in REQUIRED_MODEL_FILES:
        path = root / relative
        if not path.is_file() or path.stat().st_size <= 0:
            missing.append(relative)
    return missing


def native_data_dirs() -> list[tuple[Path, str]]:
    """Dados nativos que os hooks do PyInstaller não copiam sozinhos.

    O ``silero_vad_lite`` carrega ``data/silero_vad_lite.so`` via ``ctypes`` em
    tempo de execução; sem esse arquivo o VAD cai para o fallback RMS.
    """
    extras: list[tuple[Path, str]] = []
    try:
        import silero_vad_lite  # noqa: PLC0415

        data_dir = Path(silero_vad_lite.__file__).resolve().parent / "data"
        if data_dir.is_dir():
            extras.append((data_dir, "silero_vad_lite/data"))
    except Exception as exc:  # pragma: no cover - best effort
        print(f"[build] Aviso: silero_vad_lite nativo não localizado ({exc}).")
    return extras


def build_command(target_platform: str | None = None, require_models: bool = False) -> list[str]:
    """Monta o comando do PyInstaller.

    ``target_platform`` permite testar o ramo Windows no Linux; quando ``None``
    usa ``sys.platform``. ``require_models`` é aceito por compatibilidade com o
    fluxo do CI (a validação em si é feita em :func:`run_build`).
    """
    platform = target_platform or sys.platform
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
        "--noupx",
        "--name",
        APP_NAME,
    ]

    # Recursos somente-leitura embarcados (nunca o config.json!).
    add_data: list[tuple[Path, str]] = []
    if DEFAULT_PNG.is_file():
        add_data.append((DEFAULT_PNG, "assets"))
    if ICON_ICO.is_file():
        add_data.append((ICON_ICO, "assets"))
    if MODELS_DIR.is_dir():
        add_data.append((MODELS_DIR, "models"))
    else:
        print("[build] Aviso: pasta models/ ausente; os modelos Vosk/openWakeWord não serão embarcados.")
    add_data.extend(native_data_dirs())
    for source, dest in add_data:
        cmd += ["--add-data", f"{source}{os.pathsep}{dest}"]

    # Ícone do executável (Windows usa .ico; Linux é apenas cosmético).
    icon = ICON_ICO if ICON_ICO.is_file() else DEFAULT_PNG
    if icon.is_file():
        cmd += ["--icon", str(icon)]

    # Metadados de versão do Windows (Company/FileDescription/ProductVersion...).
    if platform == "win32" and VERSION_FILE.is_file():
        cmd += ["--version-file", str(VERSION_FILE)]

    # Collect de dados/binários nativos.
    for package in COLLECT_ALL:
        cmd += ["--collect-all", package]

    # Hidden imports.
    for module in HIDDEN_IMPORTS:
        cmd += ["--hidden-import", module]

    # Backend do pynput por plataforma.
    if platform.startswith("linux"):
        cmd += ["--hidden-import", "pynput._xorg"]
    elif platform == "win32":
        cmd += ["--hidden-import", "pynput._win32"]
        # Controle de volume via Windows Core Audio (pycaw/comtypes). Esses
        # módulos são importados dinamicamente em runtime dentro de
        # core.os_adapter._volume_windows, então o PyInstaller não os encontra
        # sozinho. Só afeta o build no Windows (no Linux nem são instalados).
        for module in ("pycaw", "pycaw.pycaw", "comtypes", "comtypes.client"):
            cmd += ["--hidden-import", module]
        cmd += ["--collect-submodules", "pycaw"]

    cmd.append(str(ROOT / "main.py"))
    return cmd


def run_build(target_platform: str | None = None, require_models: bool = False) -> None:
    platform = target_platform or sys.platform
    if require_models:
        missing = missing_required_models()
        if missing:
            print("[build] ERRO: modelos offline obrigatórios ausentes.", file=sys.stderr)
            for relative in missing:
                print(f"[build]   - {relative}", file=sys.stderr)
            print("[build] Rode: python scripts/fetch_models.py", file=sys.stderr)
            sys.exit(1)
    ensure_ico()
    cmd = build_command(target_platform=target_platform, require_models=require_models)
    print(">>> PyInstaller:", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))
    exe = ROOT / "dist" / APP_NAME / (f"{APP_NAME}.exe" if platform == "win32" else APP_NAME)
    print(f">>> Build concluído: {exe}")


def install_desktop() -> None:
    """Cria atalho no menu de aplicativos do usuário (Linux)."""
    if not sys.platform.startswith("linux"):
        print("[desktop] Ignorado: disponível apenas no Linux.")
        return
    exe = ROOT / "dist" / APP_NAME / APP_NAME
    if not exe.is_file():
        print(f"[desktop] Binário não encontrado ({exe}). Rode o build primeiro.")
        return
    icon = DEFAULT_PNG if DEFAULT_PNG.is_file() else (ICON_ICO if ICON_ICO.is_file() else Path(""))
    desktop_dir = Path.home() / ".local" / "share" / "applications"
    desktop_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = desktop_dir / "backseatai.desktop"
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=BackseatAI\n"
        "Comment=Assistente pessoal por voz\n"
        f'Exec="{exe}"\n'
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Utility;AudioVideo;\n"
        "StartupNotify=false\n"
    )
    desktop_file.write_text(content, encoding="utf-8")
    print(f"[desktop] Atalho criado: {desktop_file}")


def _bundle_contains_models(bundle_dir: Path) -> bool:
    """True quando há modelos offline dentro do bundle ``--onedir``.

    O PyInstaller com ``--add-data models:models`` coloca os modelos em
    ``_internal/models`` (layout atual) ou ``models`` (layouts antigos).
    """
    return any(
        (bundle_dir / candidate).is_dir()
        for candidate in ("_internal/models", "models")
    )


def _linux_tarball_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Normaliza metadados dos membros do tarball (dono/grupo e caminho).

    Nunca empacota caminhos absolutos e zera o dono/grupo para não vazar o
    usuário local do runner de CI. As permissões (incluindo o bit executável)
    são preservadas por :func:`tarfile.TarFile.add`.
    """
    info.name = info.name.lstrip("/")
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def package_linux_tarball(
    dist_dir: Path | None = None,
    output_path: Path | None = None,
    bundle_dirname: str = LINUX_BUNDLE_DIRNAME,
    root: Path = ROOT,
) -> Path:
    """Empacota o bundle Linux ``--onedir`` no tarball oficial da Release.

    Estrutura gerada (pasta raiz ``BackseatAI/``): binário ``BackseatAI``,
    ``_internal/`` (com modelos offline), ``install.sh``, ``uninstall.sh`` e
    ``backseat-icon.png``. Preserva o bit executável do binário e dos scripts.

    Somente Linux: nunca embute bibliotecas críticas da glibc/libstdc++ (o
    PyInstaller já coleta o necessário via ``--collect-all``). Retorna o
    caminho do ``.tar.gz`` gerado.
    """
    bundle_dir = Path(dist_dir) if dist_dir is not None else root / "dist" / APP_NAME
    output = Path(output_path) if output_path is not None else root / "dist" / LINUX_TARBALL_NAME

    binary = bundle_dir / APP_NAME
    if not binary.is_file():
        raise FileNotFoundError(
            f"Binário Linux não encontrado: {binary}. "
            "Rode 'python build.py' (PyInstaller) antes de --package-tarball."
        )
    # Garante o bit executável (o PyInstaller já o marca, mas nunca custa).
    os.chmod(binary, binary.stat().st_mode | 0o111)

    if not _bundle_contains_models(bundle_dir):
        raise FileNotFoundError(
            f"Modelos offline ausentes em {bundle_dir} (esperado _internal/models). "
            "Rode 'python scripts/fetch_models.py' antes do build."
        )

    # Copia scripts + ícone para a raiz do bundle com as permissões corretas.
    for relative, name, mode in LINUX_BUNDLE_EXTRAS:
        source = root / relative
        if not source.is_file():
            raise FileNotFoundError(f"Arquivo obrigatório do bundle ausente: {source}")
        destination = bundle_dir / name
        shutil.copy2(source, destination)
        os.chmod(destination, mode)

    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()

    with tarfile.open(output, "w:gz") as tar:
        tar.add(bundle_dir, arcname=bundle_dirname, filter=_linux_tarball_filter)

    size_mb = output.stat().st_size / (1024 * 1024)
    print(f"[package] Tarball Linux gerado: {output} ({size_mb:.1f} MiB)")
    return output


def main() -> None:
    install = "--install-desktop" in sys.argv
    package_tarball = "--package-tarball" in sys.argv
    require_models = "--require-models" in sys.argv
    skip_build = "--skip-build" in sys.argv

    # O build roda por padrão. ``--skip-build`` evita o PyInstaller quando já
    # existe ``dist/BackseatAI`` (útil ao só reempacotar o tarball/atalho).
    if not (skip_build and (install or package_tarball)):
        run_build(require_models=require_models)
    if install:
        install_desktop()
    if package_tarball:
        package_linux_tarball()


if __name__ == "__main__":
    main()
