"""Executor 100% offline das rotinas (schema v2).

Roda na thread worker do ``BackseatController`` (``BackseatVoiceCommand``), por
isso faz o trabalho de forma **síncrona**, sem criar threads extras.

Prioridade do navegador: as abas/sites da rotina são despachadas para o
**primeiro navegador listado nos Apps da rotina** (``OSAdapter.open_urls``),
em um único processo — o navegador abre todas as abas na mesma janela/instância
sem ``sleep`` e sem 6 janelas separadas. O navegador padrão do SO (``open_url``
aba por aba, com pacing curto) só é usado quando **nenhum** navegador dos Apps
consegue receber o lote.

Falhas são toleradas: um app ausente ou uma aba inválida nunca interrompem o
restante da rotina; o resultado vira um relatório curto e claro.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from skills.routines import (
    find_routine,
    is_browser_app,
    normalize_routines,
    resolve_tab_url,
)

#: Pacing entre abas abertas pelo navegador PADRÃO (fallback via ``open_url``):
#: evita disparar 6 processos antes de o navegador criar a primeira janela.
TAB_PACING_SECONDS = 0.15


def _short_list(items: list[str], limit: int = 3) -> str:
    """Lista curta para o relatório falado (até ``limit`` itens + contagem)."""
    shown = [str(item) for item in items[:limit] if str(item).strip()]
    text = ", ".join(shown)
    remaining = len(items) - len(shown)
    if remaining > 0:
        text = f"{text} e mais {remaining}"
    return text


class RoutineRunner:
    """Executa ``config["routines"]`` sem depender de Gemini/LLM."""

    def __init__(
        self,
        config,
        os_adapter,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.os = os_adapter
        self._sleep = sleep

    # ------------------------------------------------------------------ #
    # API pública
    # ------------------------------------------------------------------ #
    def run(self, routine_name: str) -> str:
        """Executa a rotina e devolve um relatório curto (pronto para TTS)."""
        routines = normalize_routines(self._raw_routines())
        found = find_routine(routines, routine_name)
        if found is None:
            return f"Rotina '{routine_name}' não encontrada."
        name, routine = found

        apps = [str(app) for app in (routine.get("apps") or [])]
        tabs = [str(tab) for tab in (routine.get("tabs") or [])]

        urls: list[str] = []
        invalid_tabs: list[str] = []
        for tab in tabs:
            url = resolve_tab_url(tab)
            if url:
                urls.append(url)
            else:
                invalid_tabs.append(tab)

        browser_indices = [index for index, app in enumerate(apps) if is_browser_app(app)]
        failed_apps: list[str] = []
        failed_indices: set[int] = set()
        tab_host_index: int | None = None

        # 1) Abas primeiro: o 1º navegador dos Apps recebe TODAS as URLs em um
        #    único processo (já sobe com as abas). Se não houver executável
        #    direto para ele, tenta o próximo navegador da lista.
        if urls and browser_indices:
            for index in browser_indices:
                result = self._open_urls(urls, apps[index])
                if result is True:
                    tab_host_index = index
                    break
                if result is None:
                    # Adaptador sem ``open_urls`` (legado/fake): não culpa o
                    # navegador — ele será iniciado como app e as abas vão pelo
                    # fallback do navegador padrão.
                    break
                failed_indices.add(index)
                failed_apps.append(apps[index])

        # 2) Apps restantes (tolerante a falhas: continua sempre).
        launched = 0
        for index, app in enumerate(apps):
            if index == tab_host_index:
                launched += 1  # iniciado junto com o lote de abas
                continue
            if index in failed_indices:
                continue
            if self._launch_app(app):
                launched += 1
            else:
                failed_apps.append(app)

        # 3) Fallback: nenhum navegador dos Apps aceitou o lote -> navegador
        #    padrão do SO, uma aba por vez, com pacing curto.
        failed_open: list[str] = []
        if urls and tab_host_index is None:
            for position, url in enumerate(urls):
                if not self._open_url(url):
                    failed_open.append(url)
                if position < len(urls) - 1:
                    try:
                        self._sleep(TAB_PACING_SECONDS)
                    except Exception:
                        pass

        opened_tabs = len(urls) - len(failed_open)
        return self._report(
            name,
            launched,
            failed_apps,
            invalid_tabs + failed_open,
            opened_tabs,
        )

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _raw_routines(self) -> Any:
        if self.config is None:
            return {}
        try:
            return self.config.get("routines", {}) or {}
        except Exception:
            return {}

    def _launch_app(self, app: str) -> bool:
        launcher = getattr(self.os, "launch_app", None)
        if not callable(launcher):
            return False
        try:
            return bool(launcher(app))
        except Exception as exc:
            print(f"[Rotina] Falha ao abrir app '{app}': {exc}", flush=True)
            return False

    def _open_urls(self, urls: list[str], browser: str) -> bool | None:
        """Lote de abas no navegador informado (1 processo).

        ``True`` = lote despachado; ``False`` = o navegador não tem executável
        utilizável; ``None`` = o adaptador não implementa ``open_urls`` (segue
        para o fallback sem marcar o navegador como ausente).
        """
        opener = getattr(self.os, "open_urls", None)
        if not callable(opener):
            return None
        try:
            result = opener(list(urls), browser=browser)
        except Exception as exc:
            print(f"[Rotina] Falha no lote de abas em '{browser}': {exc}", flush=True)
            return False
        if isinstance(result, tuple):
            return bool(result[0]) if result else False
        return bool(result)

    def _open_url(self, url: str) -> bool:
        opener = getattr(self.os, "open_url", None)
        if not callable(opener):
            return False
        try:
            opener(url)
            return True
        except Exception as exc:
            print(f"[Rotina] Falha ao abrir aba '{url}': {exc}", flush=True)
            return False

    @staticmethod
    def _report(
        name: str,
        launched: int,
        failed_apps: list[str],
        failed_tabs: list[str],
        opened_tabs: int,
    ) -> str:
        """Relatório curto e falado: "Rotina X ativada. Não encontrei: Y."."""
        parts: list[str] = []
        if launched or opened_tabs:
            parts.append(f"Rotina {name} ativada.")
        else:
            parts.append(f"Rotina {name}: não consegui abrir nada.")
        if failed_apps:
            parts.append(f"Não encontrei: {_short_list(failed_apps)}.")
        if failed_tabs:
            count = len(failed_tabs)
            parts.append(f"{count} aba{'s' if count > 1 else ''} não abriu.")
        return " ".join(parts)
