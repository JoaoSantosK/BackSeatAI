from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODELS_SRC = ROOT / "models"


def main() -> None:
    cmd = [
        "pyinstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
        "--name",
        "BackseatAI",
        "--collect-all",
        "vosk",
        "--collect-all",
        "edge_tts",
        "--collect-all",
        "miniaudio",
        "--collect-all",
        "openwakeword",
        "--collect-all",
        "onnxruntime",
        "--collect-all",
        "silero_vad_lite",
    ]

    if sys.platform.startswith("linux"):
        cmd += ["--hidden-import", "pynput._xorg"]
    elif sys.platform == "win32":
        cmd += ["--hidden-import", "pynput._win32"]

    cmd.append(str(ROOT / "main.py"))

    print(">>> Executando PyInstaller:", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))

    # Copia a pasta models/ para dentro de dist/BackseatAI/models/ após o build
    dist_models = ROOT / "dist" / "BackseatAI" / "models"
    if MODELS_SRC.exists():
        dist_models.mkdir(parents=True, exist_ok=True)
        for item in MODELS_SRC.iterdir():
            dst = dist_models / item.name
            if item.is_dir():
                shutil.copytree(item, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dst)
        print(f">>> Modelos copiados para {dist_models}")
    else:
        print(">>> Aviso: pasta models/ nao encontrada. Adicione o modelo Vosk antes de distribuir.")

    onnx_models_src = MODELS_SRC / "openwakeword"
    onnx_models_dst = dist_models / "openwakeword"
    if onnx_models_src.exists():
        onnx_models_dst.mkdir(parents=True, exist_ok=True)
        for model_file in onnx_models_src.glob("*.onnx"):
            shutil.copy2(model_file, onnx_models_dst / model_file.name)


if __name__ == "__main__":
    main()