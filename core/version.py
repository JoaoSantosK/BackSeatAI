"""Fonte única de verdade da versão e da identidade do repositório BackSeatAI.

Módulo ``stdlib-only`` (sem imports de terceiros) para poder ser lido tanto pelo
runtime da aplicação quanto por ``scripts/sync_version.py`` e pelo runtime do
auto-updater. O valor de ``__version__`` é reescrito pelo CI antes do build do
instalador (ver ``scripts/sync_version.py``), garantindo que ``core/version.py``,
``packaging/windows/version_info.txt`` e ``BackSeatAI-Setup.exe`` fiquem sempre
consistentes — isso impede o loop infinito de auto-update.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

__version__ = "1.0.0"

GITHUB_OWNER = "JoaoSantosK"
GITHUB_REPO = "BackSeatAI"
GITHUB_REPOSITORY = f"{GITHUB_OWNER}/{GITHUB_REPO}"
RELEASES_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"


def resolve_source_version(
    placeholder: str = "1.0.0",
    repo_dir: str | Path | None = None,
) -> str:
    """Resolve a versão a partir da tag Git ao rodar do código-fonte.

    Retorna a tag mais recente (``git describe --tags --abbrev=0``) **sem** o
    prefixo ``v``/``V``, usando um ``timeout`` curto (1s). Cai de volta no
    ``placeholder`` quando o repositório não tem ``.git``, o ``git`` não existe
    ou falha/expira. Nunca é usado em builds empacotados (``sys.frozen``), onde o
    CI já injeta a versão real via ``scripts/sync_version.py``.

    ``repo_dir`` é parametrizável para os testes; por padrão usa a raiz do
    repositório (pai do pacote ``core``).
    """
    base = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parent.parent
    if not (base / ".git").exists():
        return placeholder
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--abbrev=0"],
            cwd=str(base),
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return placeholder
    tag = (result.stdout or "").strip()
    if result.returncode != 0 or not tag:
        return placeholder
    return tag[1:] if tag.startswith(("v", "V")) else tag


# Em execução via código-fonte (dev/Linux) fora do pacote congelado, o valor
# literal acima pode continuar no placeholder "1.0.0". Nesse caso resolvemos a
# versão real pela tag Git, para que as Configurações e o auto-updater não
# exibam um falso aviso de atualização. Builds empacotados (``sys.frozen``) usam
# a versão injetada pelo CI (``scripts/sync_version.py``) e NÃO são alterados.
if not getattr(sys, "frozen", False) and __version__ == "1.0.0":
    __version__ = resolve_source_version()
