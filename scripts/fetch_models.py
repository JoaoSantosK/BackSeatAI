#!/usr/bin/env python3
"""Garante os modelos offline (Vosk PT-BR + openWakeWord) em ``models/``.

Script CLI cross-platform, idempotente e **somente stdlib** (usa ``urllib`` e
``zipfile``). Roda antes do build no CI para que o PyInstaller embuta os
modelos ONNX/Kaldi sem depender de arquivos versionados no Git (``models/`` é
ignorado no ``.gitignore``).

Uso:
    python scripts/fetch_models.py
    python scripts/fetch_models.py --verify-only
    python scripts/fetch_models.py --models-dir /caminho/para/models

As funções são puras/injetáveis (recebem ``downloader``/``logger``) para
permitir testes com mocks, sem acesso à internet.
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS_DIR = ROOT / "models"

# --- Vosk PT-BR --------------------------------------------------------- #
VOSK_MODEL_NAME = "vosk-model-small-pt-0.3"
VOSK_URL = "https://alphacephei.com/vosk/models/vosk-model-small-pt-0.3.zip"
# Arquivos indispensáveis para o ``vosk.Model`` carregar de fato.
VOSK_REQUIRED_FILES = ("final.mdl", "mfcc.conf")

# --- openWakeWord ------------------------------------------------------- #
OPENWAKEWORD_DIR_NAME = "openwakeword"
# Os 6 arquivos ONNX usados pelo app em ``audio/wake_word_engine.py``.
OPENWAKEWORD_FILES = (
    "melspectrogram.onnx",
    "embedding_model.onnx",
    "hey_jarvis_v0.1.onnx",
    "alexa_v0.1.onnx",
    "hey_mycroft_v0.1.onnx",
    "hey_rhasspy_v0.1.onnx",
)
# Fallback determinístico caso o pacote ``openwakeword`` não esteja instalado.
OPENWAKEWORD_RELEASE_BASE = (
    "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1"
)

Downloader = Callable[[str, Path], None]
Logger = Callable[[str], None]


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def _log(message: str) -> None:
    print(message, flush=True)


def download_file(url: str, dest: Path, *, timeout: float = 120.0) -> None:
    """Baixa ``url`` para ``dest`` de forma atômica (arquivo ``.part``)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=timeout) as response, open(tmp, "wb") as handle:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            handle.write(chunk)
    os.replace(tmp, dest)


def _is_within(base: Path, candidate: Path) -> bool:
    """True quando ``candidate`` está dentro de ``base`` (evita zip-slip)."""
    try:
        candidate.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def safe_extract_zip(archive: Path, dest_dir: Path) -> None:
    """Extrai ``archive`` em ``dest_dir`` rejeitando qualquer caminho zip-slip."""
    dest_dir = dest_dir.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.namelist():
            target = dest_dir / member
            if not _is_within(dest_dir, target):
                raise ValueError(f"Zip-slip detectado no arquivo '{member}'")
        zf.extractall(dest_dir)


def _file_ok(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


# --------------------------------------------------------------------------- #
# openWakeWord: resolução de URLs
# --------------------------------------------------------------------------- #
def openwakeword_urls() -> Dict[str, str]:
    """Mapeia ``<arquivo.onnx>`` -> URL de download.

    Resolve dinamicamente a partir de ``openwakeword.FEATURE_MODELS``/``MODELS``
    (convertendo ``.tflite`` -> ``.onnx``) e usa a release oficial ``v0.5.1``
    como fallback para qualquer arquivo ausente.
    """
    urls: Dict[str, str] = {}
    try:
        import openwakeword  # type: ignore  # noqa: PLC0415

        sources: List[dict] = []
        sources.extend((getattr(openwakeword, "FEATURE_MODELS", {}) or {}).values())
        sources.extend((getattr(openwakeword, "MODELS", {}) or {}).values())
        for entry in sources:
            if not isinstance(entry, dict):
                continue
            download_url = str(entry.get("download_url", "") or "")
            if not download_url.endswith(".tflite"):
                continue
            onnx_url = download_url[: -len(".tflite")] + ".onnx"
            urls[onnx_url.rsplit("/", 1)[-1]] = onnx_url
    except Exception:
        urls = {}
    for name in OPENWAKEWORD_FILES:
        urls.setdefault(name, f"{OPENWAKEWORD_RELEASE_BASE}/{name}")
    return urls


# --------------------------------------------------------------------------- #
# Verificação
# --------------------------------------------------------------------------- #
def verify_models(models_dir: Path) -> List[str]:
    """Retorna a lista de problemas (vazia quando tudo está presente)."""
    models_dir = Path(models_dir)
    problems: List[str] = []
    vosk_dir = models_dir / VOSK_MODEL_NAME
    for filename in VOSK_REQUIRED_FILES:
        if not _file_ok(vosk_dir / filename):
            problems.append(f"Vosk: {vosk_dir / filename} ausente ou vazio")
    oww_dir = models_dir / OPENWAKEWORD_DIR_NAME
    for filename in OPENWAKEWORD_FILES:
        if not _file_ok(oww_dir / filename):
            problems.append(f"openWakeWord: {oww_dir / filename} ausente ou vazio")
    return problems


# --------------------------------------------------------------------------- #
# Garantia dos modelos
# --------------------------------------------------------------------------- #
def ensure_vosk_model(
    models_dir: Path,
    *,
    url: str = VOSK_URL,
    downloader: Optional[Downloader] = None,
    logger: Logger = _log,
) -> None:
    """Baixa e extrai o modelo Vosk PT-BR se ainda não estiver válido."""
    models_dir = Path(models_dir)
    downloader = downloader or download_file
    target_dir = models_dir / VOSK_MODEL_NAME
    if all(_file_ok(target_dir / name) for name in VOSK_REQUIRED_FILES):
        logger(f"[fetch_models] Vosk já presente: {target_dir}")
        return

    logger(f"[fetch_models] Baixando Vosk PT-BR: {url}")
    archive = models_dir / f"{VOSK_MODEL_NAME}.zip"
    downloader(url, archive)
    try:
        safe_extract_zip(archive, models_dir)
    finally:
        archive.unlink(missing_ok=True)

    missing = [name for name in VOSK_REQUIRED_FILES if not _file_ok(target_dir / name)]
    if missing:
        raise RuntimeError(f"Vosk incompleto após extração; faltando: {missing}")


def ensure_openwakeword_models(
    models_dir: Path,
    *,
    urls: Optional[Dict[str, str]] = None,
    downloader: Optional[Downloader] = None,
    logger: Logger = _log,
) -> None:
    """Garante os 6 arquivos ONNX do openWakeWord (idempotente)."""
    models_dir = Path(models_dir)
    oww_dir = models_dir / OPENWAKEWORD_DIR_NAME
    oww_dir.mkdir(parents=True, exist_ok=True)
    urls = urls if urls is not None else openwakeword_urls()
    downloader = downloader or download_file

    for name in OPENWAKEWORD_FILES:
        target = oww_dir / name
        if _file_ok(target):
            logger(f"[fetch_models] openWakeWord já presente: {name}")
            continue
        url = urls.get(name)
        if not url:
            raise RuntimeError(f"Sem URL conhecida para o modelo openWakeWord '{name}'")
        logger(f"[fetch_models] Baixando openWakeWord: {name}")
        downloader(url, target)
        if not _file_ok(target):
            raise RuntimeError(f"Falha ao baixar/validar openWakeWord '{name}'")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Baixa/valida os modelos offline do BackSeatAI.")
    parser.add_argument(
        "--models-dir",
        default=str(DEFAULT_MODELS_DIR),
        help="Diretório de modelos (padrão: ./models).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Apenas valida os arquivos presentes; nunca baixa nada.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    models_dir = Path(args.models_dir).resolve()
    models_dir.mkdir(parents=True, exist_ok=True)

    if not args.verify_only:
        try:
            ensure_vosk_model(models_dir)
            ensure_openwakeword_models(models_dir)
        except Exception as exc:  # noqa: BLE001 - reportar e falhar com código claro
            print(f"[fetch_models] Erro ao garantir modelos: {exc}", file=sys.stderr, flush=True)
            return 1

    problems = verify_models(models_dir)
    if problems:
        for problem in problems:
            print(f"[fetch_models] {problem}", file=sys.stderr, flush=True)
        return 1

    print(f"[fetch_models] Modelos offline OK em {models_dir}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
