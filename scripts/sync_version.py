#!/usr/bin/env python3
"""Sincroniza a versão do BackSeatAI entre ``core/version.py`` e os metadados
Windows consumidos no build (``packaging/windows/version_info.txt``).

``stdlib-only`` e sem efeitos colaterais fora dos dois arquivos alvo. Uso:

    python scripts/sync_version.py --print            # imprime a versão atual
    python scripts/sync_version.py --version 1.0.1    # atualiza os dois arquivos

No CI, uma tag ``v1.0.1`` é embutida aqui ANTES do PyInstaller/Inno Setup, de
modo que ``core/version.py``, ``version_info.txt`` e ``BackSeatAI-Setup.exe``
fiquem sempre consistentes (evita loop de auto-update). O repositório mantém o
valor ``1.0.0`` para preservar os testes de empacotamento existentes.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_PY = ROOT / "core" / "version.py"
VERSION_INFO = ROOT / "packaging" / "windows" / "version_info.txt"

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def parse_version(version: str) -> tuple[int, int, int]:
    """Valida o formato SemVer ``X.Y.Z`` e devolve a tupla de inteiros."""
    match = _SEMVER_RE.match(str(version).strip())
    if not match:
        raise ValueError(f"Versao invalida (esperado X.Y.Z): {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def read_current_version(version_py: Path = VERSION_PY) -> str:
    """Lê ``__version__`` de ``core/version.py`` sem importar o módulo."""
    if not version_py.is_file():
        raise FileNotFoundError(f"core/version.py nao encontrado: {version_py}")
    pattern = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
    match = pattern.search(version_py.read_text(encoding="utf-8"))
    if not match:
        raise ValueError("__version__ nao encontrado em core/version.py")
    return match.group(1)


def update_version_py(version: str, version_py: Path = VERSION_PY) -> None:
    """Reescreve ``__version__`` em ``core/version.py``."""
    content = version_py.read_text(encoding="utf-8")
    new_content, count = re.subn(
        r'^__version__\s*=\s*["\'][^"\']+["\']',
        f'__version__ = "{version}"',
        content,
        count=1,
        flags=re.MULTILINE,
    )
    if count == 0:
        raise ValueError("__version__ nao encontrado para atualizar.")
    version_py.write_text(new_content, encoding="utf-8")


def update_version_info(version: str, version_info: Path = VERSION_INFO) -> None:
    """Atualiza ``filevers``/``prodvers``/``FileVersion``/``ProductVersion``.

    ``FileVersion`` usa o formato de quatro campos (``X.Y.Z.0``) e
    ``ProductVersion`` usa o formato de três campos (``X.Y.Z``).
    """
    x, y, z = parse_version(version)
    if not version_info.is_file():
        raise FileNotFoundError(f"version_info.txt nao encontrado: {version_info}")
    content = version_info.read_text(encoding="utf-8")
    content = re.sub(r"filevers=\([^)]*\)", f"filevers=({x}, {y}, {z}, 0)", content)
    content = re.sub(r"prodvers=\([^)]*\)", f"prodvers=({x}, {y}, {z}, 0)", content)
    content = re.sub(
        r"(StringStruct\('FileVersion',\s*')[^']*(')",
        rf"\g<1>{x}.{y}.{z}.0\g<2>",
        content,
    )
    content = re.sub(
        r"(StringStruct\('ProductVersion',\s*')[^']*(')",
        rf"\g<1>{version}\g<2>",
        content,
    )
    version_info.write_text(content, encoding="utf-8")


def sync(
    version: str,
    version_py: Path = VERSION_PY,
    version_info: Path = VERSION_INFO,
) -> tuple[int, int, int]:
    """Sincroniza ambos os arquivos; valida o formato antes de escrever."""
    parsed = parse_version(version)
    update_version_py(version, version_py)
    update_version_info(version, version_info)
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sincroniza a versao do BackSeatAI.")
    parser.add_argument("--version", help="Nova versao SemVer (X.Y.Z)")
    parser.add_argument(
        "--print",
        dest="print_version",
        action="store_true",
        help="Imprime a versao atual de core/version.py e encerra",
    )
    args = parser.parse_args(argv)

    if args.print_version:
        try:
            print(read_current_version())
        except (ValueError, FileNotFoundError) as exc:
            print(f"[sync_version] ERRO: {exc}", file=sys.stderr)
            return 1
        return 0

    if not args.version:
        parser.error("informe --version X.Y.Z ou --print")

    try:
        sync(args.version)
    except (ValueError, FileNotFoundError) as exc:
        print(f"[sync_version] ERRO: {exc}", file=sys.stderr)
        return 1
    print(f"[sync_version] Versao sincronizada: {args.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
