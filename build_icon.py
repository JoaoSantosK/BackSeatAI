#!/usr/bin/env python3
"""Gera ``assets/icon.ico`` multi-resolução (Windows) a partir de ``assets/backseat-icon.png``.

Uso:
    python build_icon.py

As resoluções produzidas (16/32/48/64/128/256) cobrem a barra de tarefas, o
menu Iniciar e o ícone do executável no Windows, mantendo o PNG original como
fonte única de verdade para o Linux.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent
SOURCE_PNG = ROOT / "assets" / "backseat-icon.png"
OUTPUT_ICO = ROOT / "assets" / "icon.ico"
ICON_SIZES = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def main() -> None:
    if not SOURCE_PNG.is_file():
        raise SystemExit(f"[ERRO] Ícone de origem não encontrado: {SOURCE_PNG}")

    image = Image.open(SOURCE_PNG).convert("RGBA")
    OUTPUT_ICO.parent.mkdir(parents=True, exist_ok=True)
    image.save(OUTPUT_ICO, format="ICO", sizes=ICON_SIZES)
    sizes = ", ".join(f"{w}x{h}" for w, h in ICON_SIZES)
    print(f"[OK] {OUTPUT_ICO} gerado ({sizes})")


if __name__ == "__main__":
    main()
