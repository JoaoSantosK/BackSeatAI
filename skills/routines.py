"""Núcleo 100% offline da aba Rotinas (v1.4.0, schema v2).

Este módulo é **stdlib pura** (sem Qt, sem SDK, sem rede) e concentra:

* o schema v2 das rotinas (``{"Nome": {"apps": [...], "tabs": [...]}}``) e sua
  sanitização (:func:`normalize_routines`);
* a detecção de navegadores (:func:`is_browser_app`), usada para dar prioridade
  ao 1º navegador listado nos Apps da rotina;
* a resolução de abas: **nome simples** (ex.: ``"netflix"`` -> home do site) ou
  **URL completa/parcial** (ex.: ``"https://github.com/a/b"``,
  ``"netflix.com/browse"`` -> aberta EXATAMENTE como informada, nunca forçada
  para a home) (:func:`resolve_tab_url`);
* o matcher de ativação por voz (:func:`match_routine_name`) com
  ``difflib.SequenceMatcher``, tolerante a variações/erros de STT e protegido
  contra falsos positivos em comandos/perguntas comuns.

Nada aqui depende de Gemini/LLM: a ativação de rotinas é resolvida localmente
pelo ``FastCommandRouter`` (``skills/fast_router.py``).
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from pathlib import Path
from typing import Any, Sequence

#: Teto de apps por rotina (validado na UI, no ``config.json`` e no runner).
MAX_ROUTINE_APPS = 8
#: Teto de abas/sites por rotina.
MAX_ROUTINE_TABS = 6

#: Atalhos para sites muito usados: ``"abrir youtube"`` e o campo Aba/Site da
#: rotina são resolvidos localmente (sem Gemini) abrindo a URL diretamente.
#: As chaves estão na forma normalizada (sem acentos, minúsculas).
COMMON_SITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "github": "https://github.com",
    "whatsapp": "https://web.whatsapp.com",
    "whats": "https://web.whatsapp.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "twitter": "https://twitter.com",
    "x": "https://twitter.com",
    "netflix": "https://www.netflix.com",
    "twitch": "https://www.twitch.tv",
    "linkedin": "https://www.linkedin.com",
    "reddit": "https://www.reddit.com",
    "discord": "https://discord.com/app",
    "spotify web": "https://open.spotify.com",
    "telegram": "https://web.telegram.org",
    "steam": "https://store.steampowered.com",
    "chatgpt": "https://chatgpt.com",
    "gemini": "https://gemini.google.com",
    "claude": "https://claude.ai",
    "maps": "https://maps.google.com",
    "drive": "https://drive.google.com",
    "calendar": "https://calendar.google.com",
    "google calendar": "https://calendar.google.com",
    "agenda": "https://calendar.google.com",
    "meet": "https://meet.google.com",
    "google meet": "https://meet.google.com",
    "docs": "https://docs.google.com",
    "google docs": "https://docs.google.com",
    "sheets": "https://sheets.google.com",
    "google sheets": "https://sheets.google.com",
    "planilhas": "https://sheets.google.com",
    "stackoverflow": "https://stackoverflow.com",
    "stack overflow": "https://stackoverflow.com",
    "notion": "https://www.notion.so",
    "trello": "https://trello.com",
    "figma": "https://www.figma.com",
    "canva": "https://www.canva.com",
    "outlook": "https://outlook.live.com",
    "amazon": "https://www.amazon.com",
    "mercado livre": "https://www.mercadolivre.com.br",
}

# Prefixos conversacionais em PT-BR (já sem acentos), removidos em camadas
# antes de comparar o comando com o nome de uma rotina. Inclui cortesias,
# pedidos indiretos e verbos de ação ("ativi", "inicia", "liga", "roda"...).
# IMPORTANTE: ``modo``/``rotina``/``perfil``/``preset`` NÃO entram aqui — eles
# são *marcadores* tratados à parte (:data:`ROUTINE_MARKERS`), senão
# ``"modo estudo"`` deixaria de casar consigo mesmo.
ROUTINE_PREFIX_RE = re.compile(
    r"^(?:"
    r"eu quero que voce|quero que voce|voce pode|vc pode|voc pode|"
    r"eu quero|quero|pode|por favor|favor|"
    r"ative|ativa|ativar|ativ|"
    r"inicie|inicia|iniciar|"
    r"ligue|liga|ligar|"
    r"rode|roda|rodar|"
    r"execute|executa|executar|"
    r"cola|coloca|colocar|"
    r"entro|entre|entra|entrar|"
    r"abri|abre|abra|abrir|"
    r"nos|nas|no|na|os|as|o|a|um|uma|meu|minha"
    r")\b[\s,]*"
)

#: Marcadores explícitos de "modo/rotina" reconhecidos na ativação por voz.
ROUTINE_MARKERS = ("modo", "rotina", "perfil", "preset")
_MARKER_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(ROUTINE_MARKERS) + r")(?:\s+(?:de|do|da))?\s+"
)
_MARKER_CONNECTORS = frozenset({"de", "do", "da"})

# Perguntas livres seguem para o Gemini: nunca disparam rotina.
_INTERROGATIVE_RE = re.compile(
    r"^(?:qual|quais|o que|que|como|quem|quando|onde|por que|porque|quantos|quantas)\b"
)

_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*):", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_routine_name(name: str) -> str:
    """Normaliza nomes/frases: sem acentos, ``_`` viram espaço, minúsculas.

    Mantém apenas letras/dígitos/espaços para que ``"modo_estudo"``,
    ``"Modo Estudo"`` e ``"modo estudo"`` comparem como iguais.
    """
    value = unicodedata.normalize("NFKD", str(name or "").casefold())
    value = "".join(char for char in value if unicodedata.category(char) != "Mn")
    value = value.replace("_", " ")
    value = _NON_ALNUM_RE.sub(" ", value)
    return _WHITESPACE_RE.sub(" ", value).strip()


def strip_marker_prefix(text: str) -> str:
    """Remove um marcador inicial (``modo|rotina|perfil|preset`` + ``de|do|da``)."""
    value = str(text or "").strip()
    if not value:
        return ""
    return _MARKER_PREFIX_RE.sub("", value).strip()


def strip_conversational_prefixes(text: str) -> str:
    """Remove, em camadas, verbos/cortesias iniciais de um comando PT-BR."""
    cleaned = str(text or "").strip()
    previous = None
    while cleaned and cleaned != previous:
        previous = cleaned
        cleaned = ROUTINE_PREFIX_RE.sub("", cleaned).strip()
    return cleaned


# --- Navegadores reconhecidos ------------------------------------------------
#: Apelidos canônicos (comparados já normalizados por :func:`normalize_routine_name`).
_BROWSER_ALIASES = frozenset(
    normalize_routine_name(alias)
    for alias in (
        "chrome", "google chrome", "google-chrome", "google chrome stable",
        "chromium", "chromium browser",
        "firefox", "mozilla firefox",
        "edge", "microsoft edge", "msedge",
        "brave", "brave browser", "brave-browser", "brave-browser-stable",
        "opera",
        "vivaldi", "vivaldi stable",
    )
)
#: Executáveis (stem do binário/arquivo) de navegadores em Linux e Windows.
_BROWSER_EXECUTABLE_STEMS = frozenset({
    "chrome", "google-chrome", "google-chrome-stable",
    "chromium", "chromium-browser",
    "firefox",
    "msedge", "microsoft-edge", "microsoft-edge-stable",
    "brave", "brave-browser", "brave-browser-stable",
    "opera",
    "vivaldi", "vivaldi-stable",
})
#: IDs Flatpak de navegadores (``flatpak run <app_id>``).
_BROWSER_FLATPAK_IDS = frozenset({
    "com.google.chrome", "org.chromium.chromium", "org.mozilla.firefox",
    "com.brave.browser", "com.microsoft.edge", "com.opera.opera",
    "com.vivaldi.vivaldi",
})


def is_browser_app(name: str) -> bool:
    """Indica se ``name`` (nome, id Flatpak ou caminho) é um navegador suportado.

    Aceita ``"chrome"``, ``"Google Chrome"``, ``"firefox"``, ``"edge"``,
    ``"msedge"``, ``"brave"``, ``"brave-browser"``, ``"opera"``, ``"vivaldi"``,
    IDs Flatpak (``com.google.Chrome``...), comandos completos
    ``"flatpak run com.google.Chrome"`` e caminhos absolutos/relativos
    (``/usr/bin/brave-browser``, ``C:\\...\\msedge.exe``,
    ``/var/lib/flatpak/.../com.google.Chrome.desktop``).
    """
    raw = str(name or "").strip()
    if not raw:
        return False

    # 1) Comando flatpak explícito: "flatpak run <app_id>" (com ou sem caminho).
    tokens = [token for token in re.split(r"\s+", raw) if token]
    if (
        len(tokens) >= 3
        and Path(tokens[0].replace("\\", "/")).name.casefold() == "flatpak"
        and tokens[1].casefold() == "run"
    ):
        return tokens[2].casefold() in _BROWSER_FLATPAK_IDS

    # 2) Caminho de arquivo (Linux/Windows/.desktop de Flatpak).
    if "/" in raw or "\\" in raw:
        stem = Path(raw.replace("\\", "/")).stem.casefold()
        return stem in _BROWSER_EXECUTABLE_STEMS or stem in _BROWSER_FLATPAK_IDS

    # 3) Nome simples: apelido canônico, id Flatpak ou executável com ".exe".
    lowered = raw.casefold()
    if lowered in _BROWSER_FLATPAK_IDS:
        return True
    if lowered.endswith(".exe") and lowered[:-4] in _BROWSER_EXECUTABLE_STEMS:
        return True
    return normalize_routine_name(raw) in _BROWSER_ALIASES



# --------------------------------------------------------------------------- #
# Schema v2
# --------------------------------------------------------------------------- #
def _sanitize_apps(value: Any) -> list[str]:
    """Sanitiza a lista de apps (``<= MAX_ROUTINE_APPS``, dedupe case-insensitive)."""
    if not isinstance(value, (list, tuple)):
        return []
    apps: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        apps.append(text)
        if len(apps) >= MAX_ROUTINE_APPS:
            break
    return apps


def _sanitize_tabs(value: Any) -> list[str]:
    """Sanitiza a lista de abas (``<= MAX_ROUTINE_TABS``, dedupe exato)."""
    if not isinstance(value, (list, tuple)):
        return []
    tabs: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        tabs.append(text)
        if len(tabs) >= MAX_ROUTINE_TABS:
            break
    return tabs


def normalize_routines(raw: Any) -> dict[str, dict]:
    """Normaliza ``config["routines"]`` para o schema v2.

    Regras (idempotentes):

    * **Valores que não são ``dict`` são descartados** — isso limpa 100% das
      rotinas legadas v1 (lista de passos ``[{"action": ...}]``) e garante que
      ``config.json`` antigos comecem vazios, sem migração;
    * nome vazio é descartado;
    * rotina sem nenhum app e sem nenhuma aba é descartada;
    * ``apps``/``tabs`` viram ``list[str]`` sem vazios, com ``strip()``, dedupe
      preservando a ordem e truncados em :data:`MAX_ROUTINE_APPS` /
      :data:`MAX_ROUTINE_TABS`;
    * em colisão **case-insensitive** de nome, o primeiro vence.

    Nunca muta o dicionário de entrada.
    """
    if not isinstance(raw, dict):
        return {}
    routines: dict[str, dict] = {}
    seen_names: set[str] = set()
    for name, value in raw.items():
        if not isinstance(value, dict):
            continue
        display = str(name or "").strip()
        norm_name = normalize_routine_name(display)
        if not display or not norm_name or norm_name in seen_names:
            continue
        apps = _sanitize_apps(value.get("apps"))
        tabs = _sanitize_tabs(value.get("tabs"))
        if not apps and not tabs:
            continue
        seen_names.add(norm_name)
        routines[display] = {"apps": apps, "tabs": tabs}
    return routines


def routine_names(routines: Any) -> list[str]:
    """Lista os nomes (chaves) de rotinas já normalizadas, preservando a ordem."""
    if not isinstance(routines, dict):
        return []
    return [str(name) for name in routines.keys()]


def find_routine(routines: Any, routine_name: str) -> tuple[str, dict] | None:
    """Localiza uma rotina por chave exata ou por nome normalizado (case-insensitive)."""
    if not isinstance(routines, dict):
        return None
    if routine_name in routines and isinstance(routines[routine_name], dict):
        return routine_name, routines[routine_name]
    target = normalize_routine_name(routine_name)
    if not target:
        return None
    for name, value in routines.items():
        if isinstance(value, dict) and normalize_routine_name(name) == target:
            return str(name), value
    return None



# --------------------------------------------------------------------------- #
# Abas / sites
# --------------------------------------------------------------------------- #
def resolve_tab_url(entry: str) -> str | None:
    """Resolve o campo Aba/Site para uma URL pronta para abrir (ou ``None``).

    Aceita **ambos**:

    * **URL completa/parcial** — ``"https://github.com/a/b"`` é devolvida
      EXATAMENTE como informada (path/query/fragment preservados, **nunca**
      forçada para a home); ``"netflix.com/browse"`` vira
      ``"https://netflix.com/browse"``; ``"docs.python.org/3/"`` vira
      ``"https://docs.python.org/3/"``;
    * **nome simples** — ``"netflix"`` -> ``"https://www.netflix.com"`` via
      :data:`COMMON_SITES`; ``"chat gpt"`` -> ``"https://chatgpt.com"``; nomes
      alfanuméricos desconhecidos caem em ``"https://www.<slug>.com"``;
    * **dev local** — ``"localhost:3000"``/``"127.0.0.1:8000/x"`` recebem
      ``http://``.

    Esquemas não-HTTP(S) (``javascript:``, ``file:``, ``data:``, ``ftp:``...)
    são rejeitados explicitamente (``None``).
    """
    raw = str(entry or "").strip()
    if not raw:
        return None

    lowered = raw.casefold()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        return raw
    if raw.startswith("//"):
        return "https:" + raw

    host_part = raw.split("/", 1)[0]
    host_is_local = False
    if host_part and not any(char.isspace() for char in host_part):
        host_lower = host_part.casefold()
        host_is_local = (
            host_lower == "localhost"
            or host_lower.startswith("localhost:")
            or host_lower.startswith("127.0.0.1")
        )
    if host_is_local:
        return "http://" + raw

    scheme = _SCHEME_RE.match(raw)
    if scheme and scheme.group(1).casefold() not in {"http", "https"}:
        return None

    if host_part and not any(char.isspace() for char in host_part) and "." in host_part:
        return "https://" + raw

    key = normalize_routine_name(raw)
    if not key:
        return None
    site = COMMON_SITES.get(key) or COMMON_SITES.get(key.replace(" ", ""))
    if site:
        return site
    slug = re.sub(r"[^a-z0-9]", "", key)
    if slug:
        return f"https://www.{slug}.com"
    return None


# --------------------------------------------------------------------------- #
# Matcher offline (ativação por voz)
# --------------------------------------------------------------------------- #
def _command_has_marker(cleaned: str) -> bool:
    tokens = cleaned.split()
    return bool(tokens) and tokens[0] in ROUTINE_MARKERS


def _marker_suffix_ok(cleaned: str, norm_name: str) -> bool:
    """Sufixo SEGURO: o trecho imediatamente anterior ao nome tem de ser marcador.

    Aceita ``"inicia rotina trabalho"`` (marcador ``rotina``) e
    ``"coloca no modo jogo"``, mas **nunca** sufixo arbitrário de 1 palavra como
    ``"fecha o jogo"`` ou ``"fala sobre trabalho"``.
    """
    if not norm_name or not cleaned.endswith(" " + norm_name):
        return False
    prefix = cleaned[: -(len(norm_name) + 1)].strip()
    if not prefix:
        return False
    tokens = prefix.split()
    if tokens and tokens[-1] in _MARKER_CONNECTORS:
        tokens = tokens[:-1]
    return bool(tokens) and tokens[-1] in ROUTINE_MARKERS



def match_routine_name(command: str, names: Sequence[str]) -> str | None:
    """Encontra o nome de rotina citado em ``command`` (100% offline).

    Devolve a chave **original** de ``names`` ou ``None`` quando não houver
    match inequívoco. Níveis:

    1. **exato** — igualdade entre as variantes (com/sem marcador inicial) do
       comando normalizado e do nome da rotina;
    2. **sufixo seguro** — só quando o token anterior ao nome é um marcador
       explícito (``modo|rotina|perfil|preset``), ou quando o nome tem ``>= 2``
       tokens e já começa com marcador;
    3. **fuzzy** (``difflib.SequenceMatcher``) — com marcador explícito no
       comando: ``ratio >= 0.85`` e margem ``>= 0.05`` sobre o 2º melhor; sem
       marcador: exige nome com ``>= 2`` tokens, ``ratio >= 0.90``, margem
       ``>= 0.08`` e diferença de contagem de tokens ``<= 1`` (nome de 1 token
       sem marcador só casa no nível 1 exato).
    """
    cleaned_raw = normalize_routine_name(command)
    if not cleaned_raw or _INTERROGATIVE_RE.match(cleaned_raw):
        return None

    cleaned = strip_conversational_prefixes(cleaned_raw)
    if not cleaned:
        return None

    candidates: list[tuple[str, str, str]] = []
    for name in names:
        norm_name = normalize_routine_name(name)
        if not norm_name:
            continue
        candidates.append((str(name), norm_name, strip_marker_prefix(norm_name)))
    if not candidates:
        return None

    stripped_command = strip_marker_prefix(cleaned)
    command_variants = [cleaned, stripped_command]

    # 1) Exato (variantes mais específicas primeiro).
    for command_variant in command_variants:
        if not command_variant:
            continue
        for key, norm_name, _marker_stripped in candidates:
            if command_variant == norm_name:
                return key
    for key, _norm_name, marker_stripped in candidates:
        if marker_stripped and marker_stripped in command_variants:
            return key

    # 2) Sufixo seguro (nunca sufixo arbitrário de 1 palavra).
    for key, norm_name, marker_stripped in candidates:
        if _marker_suffix_ok(cleaned, norm_name):
            return key
        if (
            len(norm_name.split()) >= 2
            and _command_has_marker(norm_name)
            and marker_stripped
            and _marker_suffix_ok(cleaned, marker_stripped)
        ):
            return key

    # 3) Fuzzy não ambíguo.
    command_has_marker = _command_has_marker(cleaned)
    scored: list[tuple[float, str, str]] = []
    for key, norm_name, marker_stripped in candidates:
        best = 0.0
        for command_variant in {cleaned, stripped_command}:
            if not command_variant:
                continue
            for name_variant in {norm_name, marker_stripped}:
                if not name_variant:
                    continue
                ratio = difflib.SequenceMatcher(None, command_variant, name_variant).ratio()
                best = max(best, ratio)
        scored.append((best, key, norm_name))
    scored.sort(key=lambda item: item[0], reverse=True)
    best_ratio, best_key, best_name = scored[0]
    second_ratio = scored[1][0] if len(scored) > 1 else 0.0
    margin = best_ratio - second_ratio

    if command_has_marker:
        threshold, min_margin = 0.85, 0.05
    else:
        name_tokens = best_name.split()
        command_tokens = cleaned.split()
        if len(name_tokens) < 2:
            return None
        if abs(len(command_tokens) - len(name_tokens)) > 1:
            return None
        threshold, min_margin = 0.90, 0.08

    if best_ratio >= threshold and margin >= min_margin:
        return best_key
    return None

