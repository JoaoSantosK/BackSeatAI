"""Fonte única de verdade da versão e da identidade do repositório BackSeatAI.

Módulo ``stdlib-only`` (sem imports de terceiros) para poder ser lido tanto pelo
runtime da aplicação quanto por ``scripts/sync_version.py`` e pelo runtime do
auto-updater. O valor de ``__version__`` é reescrito pelo CI antes do build do
instalador (ver ``scripts/sync_version.py``), garantindo que ``core/version.py``,
``packaging/windows/version_info.txt`` e ``BackSeatAI-Setup.exe`` fiquem sempre
consistentes — isso impede o loop infinito de auto-update.
"""
from __future__ import annotations

__version__ = "1.0.0"

GITHUB_OWNER = "JoaoSantosK"
GITHUB_REPO = "BackSeatAI"
GITHUB_REPOSITORY = f"{GITHUB_OWNER}/{GITHUB_REPO}"
RELEASES_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
