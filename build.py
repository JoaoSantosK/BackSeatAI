#!/usr/bin/env python3
"""Script de build do BackseatAI com PyInstaller (``--onedir``).

Prioriza inicialização rápida e baixo consumo: gera uma pasta ``dist/BackseatAI``
com o binário + dependências em vez de um único arquivo.

Uso:
    python build.py                 # gera dist/BackseatAI/
    python build.py --install-desktop   # também cria atalho no menu (Linux)

Requisitos na .venv: ``pyinstaller`` e ``Pillow`` (para o ícone .ico).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS_DIR = ROOT / "assets"
MODELS_DIR = ROOT / "models"
DEFAULT_PNG = ASSETS_DIR / "backseat-icon.png"
ICON_ICO = ASSETS_DIR / "icon.ico"
APP_NAME = "BackseatAI"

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
    """Gera ``assets/icon.ico`` a partir do PNG, se ainda não existir."""
    if ICON_ICO.is_file():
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


def build_command() -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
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

    # Collect de dados/binários nativos.
    for package in COLLECT_ALL:
        cmd += ["--collect-all", package]

    # Hidden imports.
    for module in HIDDEN_IMPORTS:
        cmd += ["--hidden-import", module]

    # Backend do pynput por plataforma.
    if sys.platform.startswith("linux"):
        cmd += ["--hidden-import", "pynput._xorg"]
    elif sys.platform == "win32":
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


def run_build() -> None:
    ensure_ico()
    cmd = build_command()
    print(">>> PyInstaller:", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))
    exe = ROOT / "dist" / APP_NAME / (f"{APP_NAME}.exe" if sys.platform == "win32" else APP_NAME)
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


def main() -> None:
    install = "--install-desktop" in sys.argv
    if install and "--skip-build" not in sys.argv:
        run_build()
    elif not install:
        run_build()
    if install:
        install_desktop()


if __name__ == "__main__":
    main()
