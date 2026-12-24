from __future__ import annotations

import ast
import difflib
import math
import operator
import re
import unicodedata
from urllib.parse import urlparse

from skills.text_normalizer import (
    OPEN_INTENT_RE,
    is_known_game,
    normalize_game_open_command,
    normalize_open_application_command,
)


_WAKE_WORDS = ("backseat", "ohana", "pensar", "jarvis", "jarves", "alexa", "hey jarvis", "ray jarvis", "hey mycroft")
_LOCK_COMMAND_RE = re.compile(r"(?:bloquear (?:a )?tela|trava(?:r)? (?:a tela|o pc|o computador)|lock(?: screen)?)")
_MEDIA_TOGGLE_RE = re.compile(r"(?:pausar|pausa|play|continuar|tocar|pause|resume)(?: musica| spotify)?")
_MEDIA_NEXT_RE = re.compile(r"(?:proxima|pular|next)(?: musica| faixa)?")
_MEDIA_PREVIOUS_RE = re.compile(r"(?:anterior|voltar musica|previous)(?: faixa)?")
_SCREENSHOT_RE = re.compile(r"(?:tirar|tira|faz|fazer) (?:um )?(?:print|screenshot|captura de tela)")
_DATE_TIME_RE = re.compile(
    r"(?:que horas sao(?: agora)?|qual a hora(?: atual)?|qual o horario atual|"
    r"que dia e hoje|qual a data de hoje)"
)
_WEB_SEARCH_RE = re.compile(
    r"(?:pesquisa(?:r)?|pesquise|procura(?:r)?|procure|busca(?:r)?|busque|search)\s+(.+?)"
    r"(?:\s+(?:no|na|em)\s+(google|youtube|github))?"
)
_OPEN_SITE_RE = re.compile(
    r"(?:abre|abrir|abra|acessa|acessar|acesse|open)\s+(?:o\s+|a\s+)?site\s+(.+)"
)
_CALCULATION_RE = re.compile(r"(?:quanto (?:e|eh)\s+)?([0-9][0-9\s.,]*\s*(?:[+\-*/x×÷()]\s*[0-9][0-9\s.,()]*)+)[? ]*")
_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPERATORS = {ast.UAdd: operator.pos, ast.USub: operator.neg}

# Atalhos para sites muito usados: "abrir youtube", "abre o gmail" etc. são
# resolvidos localmente (sem Gemini) abrindo a URL diretamente. As chaves estão
# na forma normalizada (sem acentos, minúsculas).
_COMMON_SITES = {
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
    "chatgpt": "https://chat.openai.com",
    "gemini": "https://gemini.google.com",
    "maps": "https://maps.google.com",
    "drive": "https://drive.google.com",
    "outlook": "https://outlook.live.com",
    "amazon": "https://www.amazon.com",
    "mercado livre": "https://www.mercadolivre.com.br",
}

# ""abre/abrir/abra/... [o|a|no|na] <site>"" -> captura o alvo do site.
_COMMON_SITE_INTENT_RE = re.compile(
    r"^(?:abre|abrir|abra|abri|acessa|acessar|acesse|open|entra|entrar|inicia|iniciar)"
    r"\s+(?:o\s+|a\s+|no\s+|na\s+|em\s+)?(?P<target>.+?)\s*$"
)
_SITE_TRAILING_COURTESY_RE = re.compile(
    r"\s+(?:por favor|pra mim|para mim|aí|ai)$"
)



# Prefixos conversacionais em PT-BR (já sem acentos), removidos em camadas
# antes de comparar o comando com o nome de uma rotina. Inclui cortesias,
# pedidos indiretos e verbos de ação ("ativi", "inicia", "liga", "roda"...).
_ROUTINE_PREFIX_RE = re.compile(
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


def _normalize_phrase(text: str) -> str:
    """Normaliza frases para comparação: sem acentos, ``_`` viram espaço.

    Mantém apenas letras/dígitos/espaços para que ``"modo_estudo"`` e
    ``"Modo Estudo"`` comparem como iguais.
    """
    value = unicodedata.normalize("NFKD", str(text or "").casefold())
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Mn")
    value = value.replace("_", " ")
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _strip_conversational_prefixes(text: str) -> str:
    """Remove, em camadas, verbos/cortesias iniciais de um comando PT-BR."""
    cleaned = text
    previous = None
    while cleaned and cleaned != previous:
        previous = cleaned
        cleaned = _ROUTINE_PREFIX_RE.sub("", cleaned).strip()
    return cleaned


def _safe_calculate(expression: str) -> int | float | None:
    """Avalia somente aritmética simples; não executa código Python arbitrário."""
    if len(expression) > 100:
        return None
    expression = expression.replace("×", "*").replace("÷", "/").replace("x", "*")
    expression = expression.replace(",", ".")
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError):
        return None

    def evaluate(node: ast.AST, depth: int = 0) -> int | float:
        if depth > 12:
            raise ValueError("expression too deep")
        if isinstance(node, ast.Expression):
            return evaluate(node.body, depth + 1)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if abs(node.value) > 1_000_000_000:
                raise ValueError("number too large")
            return node.value
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPERATORS:
            return _UNARY_OPERATORS[type(node.op)](evaluate(node.operand, depth + 1))
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPERATORS:
            left = evaluate(node.left, depth + 1)
            right = evaluate(node.right, depth + 1)
            if isinstance(node.op, ast.Pow) and abs(right) > 10:
                raise ValueError("exponent too large")
            result = _BINARY_OPERATORS[type(node.op)](left, right)
            if not math.isfinite(result) or abs(result) > 1_000_000_000:
                raise ValueError("result too large")
            return result
        raise ValueError("unsupported syntax")

    try:
        return evaluate(tree)
    except (ArithmeticError, TypeError, ValueError, OverflowError):
        return None


def _format_calculation(value: int | float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return f"{value:.10g}" if isinstance(value, float) else str(value)

class FastCommandRouter:
    """Executa comandos inequívocos localmente antes de consultar o modelo."""

    _APP_MAP = {
        "spotify": "spotify",
        "vs code": "vscode",
        "vscode": "vscode",
        "visual studio code": "vscode",
        "visual studio": "vscode",
        "intellij": "intellij",
        "intellij idea": "intellij",
        "pycharm": "pycharm",
        "dbeaver": "dbeaver",
        "pgadmin": "pgadmin",
        "pg admin": "pgadmin",
        "pg admin 4": "pgadmin",
        "pgadmin 4": "pgadmin",
        "firefox": "firefox",
        "chrome": "chrome",
        "google chrome": "chrome",
        "discord": "discord",
    }

    def __init__(self, tools_registry, config_manager=None):
        self.tools = tools_registry
        self.config = config_manager

    def normalize(self, text: str) -> str:
        value = unicodedata.normalize("NFKC", text or "").casefold().strip()
        wake_words = list(_WAKE_WORDS)
        if self.config is not None:
            configured = str(self.config.get("wake_word", "")).strip()
            aliases = self.config.get("wake_word_aliases", []) or []
            wake_words = [configured, *(str(alias) for alias in aliases), *wake_words]
        prefixes = "|".join(re.escape(item.casefold()) for item in sorted(set(wake_words), key=len, reverse=True) if item)
        if prefixes:
            value = re.sub(rf"^(?:{prefixes})\b[\s,:;.!?-]*", "", value)
        value = unicodedata.normalize("NFD", value)
        value = "".join(ch for ch in value if unicodedata.category(ch) != "Mn")
        value = re.sub(r"[\.,!?;:]+", " ", value)
        return re.sub(r"\s+", " ", value).strip()

    def route(self, text: str) -> tuple[bool, str, bool]:
        command = self.normalize(text)
        if not command:
            return False, "", False

        calculation = _CALCULATION_RE.fullmatch(command)
        if calculation:
            value = _safe_calculate(calculation.group(1))
            if value is not None:
                return True, _format_calculation(value), False

        app = normalize_open_application_command(command)
        if app is None and OPEN_INTENT_RE.match(command):
            os_adapter = getattr(self.tools, "os", None)
            discover = getattr(os_adapter, "_discovered_app_names", None)
            discovered_names = discover() if callable(discover) else ()
            app = normalize_open_application_command(command, discovered_names)
        if app:
            return True, self.tools.execute("open_application", app_name=app), False

        site_response = self._route_common_site(command)
        if site_response is not None:
            return site_response

        game_response = self._route_game(command)
        if game_response is not None:
            return True, game_response, False

        if _LOCK_COMMAND_RE.fullmatch(command):
            return True, self.tools.execute("system_power_action", action="lock"), True

        if _MEDIA_TOGGLE_RE.fullmatch(command):
            return True, self.tools.execute("control_media", action="play_pause"), True
        if _MEDIA_NEXT_RE.fullmatch(command):
            return True, self.tools.execute("control_media", action="next"), True
        if _MEDIA_PREVIOUS_RE.fullmatch(command):
            return True, self.tools.execute("control_media", action="previous"), True

        if re.fullmatch(r"(?:aumentar|subir) (?:o )?volume", command):
            return True, self.tools.execute("control_system_audio", action="up"), True
        if re.fullmatch(r"(?:diminuir|abaixar|baixar) (?:o )?volume", command):
            return True, self.tools.execute("control_system_audio", action="down"), True
        match = re.fullmatch(r"(?:mutar|silenciar|desmutar) (?:o )?(?:audio|som|volume)", command)
        if match:
            action = "unmute" if command.startswith("desmutar") else "mute"
            return True, self.tools.execute("control_system_audio", action=action), True
        if re.fullmatch(r"mutar (?:o )?(?:mic|microfone)", command):
            return True, self.tools.execute("toggle_microphone_mute", mode="mute"), True
        if re.fullmatch(r"desmutar (?:o )?(?:mic|microfone)", command):
            return True, self.tools.execute("toggle_microphone_mute", mode="unmute"), True

        if _SCREENSHOT_RE.fullmatch(command):
            return True, self.tools.execute("take_screenshot"), False
        if _DATE_TIME_RE.fullmatch(command):
            return True, self.tools.execute("get_current_datetime"), False

        raw_command = unicodedata.normalize("NFKC", text or "").casefold().strip()
        wake_words = list(_WAKE_WORDS)
        if self.config is not None:
            configured = str(self.config.get("wake_word", "")).strip()
            aliases = self.config.get("wake_word_aliases", []) or []
            wake_words = [configured, *(str(alias) for alias in aliases), *wake_words]
        wake_prefixes = "|".join(
            re.escape(item.casefold())
            for item in sorted(set(wake_words), key=len, reverse=True)
            if item
        )
        if wake_prefixes:
            raw_command = re.sub(
                rf"^(?:{wake_prefixes})\b[\s,:;.!?-]*", "", raw_command
            )

        site_match = _OPEN_SITE_RE.fullmatch(raw_command)
        if site_match:
            site = site_match.group(1).strip()
            candidate_url = site if "://" in site else f"https://{site}"
            parsed_url = urlparse(candidate_url)
            host = parsed_url.hostname or ""
            if (
                parsed_url.scheme in {"http", "https"}
                and host
                and "." in host
                and not any(char.isspace() for char in site)
            ):
                os_adapter = getattr(self.tools, "os", None)
                open_url = getattr(os_adapter, "open_url", None)
                if callable(open_url):
                    open_url(candidate_url)
                    return True, f"Abrindo {candidate_url}.", False

        search_match = _WEB_SEARCH_RE.fullmatch(command)
        if search_match:
            query = search_match.group(1).strip()
            engine = search_match.group(2) or "google"
            if query:
                return True, self.tools.execute("web_search", query=query, engine=engine), False

        routine_name = self._detect_routine(command)
        if routine_name is not None:
            return True, self.tools.execute("run_routine", routine_name=routine_name), False
        return False, "", False

    # ------------------------------------------------------------------ #
    # Rotinas cadastradas em config["routines"]
    # ------------------------------------------------------------------ #
    def _detect_routine(self, command: str) -> str | None:
        """Detecta um pedido de rotina em linguagem natural PT-BR.

        Compara o comando normalizado e sem prefixos conversacionais
        ("eu quero que você", "pode", "ativa", "roda"...) contra o nome
        normalizado de cada rotina cadastrada em ``config["routines"]``.

        Retorna a chave exata presente no ``config`` (ex.: ``"modo estudo"``)
        ou ``None`` quando não houver match inequívoco.
        """
        if self.config is None:
            return None
        routines = self.config.get("routines", {}) or {}
        if not isinstance(routines, dict) or not routines:
            return None

        cleaned = _strip_conversational_prefixes(_normalize_phrase(self.normalize(command)))
        if not cleaned:
            return None

        # Chaves normalizadas (ex.: "modo_estudo" -> "modo estudo").
        normalized_keys: list[tuple[str, str]] = []
        for key in routines:
            norm_key = _normalize_phrase(key)
            if norm_key:
                normalized_keys.append((key, norm_key))
        if not normalized_keys:
            return None

        # 1) Match exato.
        for key, norm_key in normalized_keys:
            if cleaned == norm_key:
                return key

        # 2) Sufixo claro: comando termina com o nome da rotina.
        for key, norm_key in normalized_keys:
            if cleaned.endswith(" " + norm_key):
                return key

        # 3) Fuzzy seguro e não ambíguo (>= 0.85 com margem clara do 2º).
        best_key = None
        best_ratio = 0.0
        second_ratio = 0.0
        for key, norm_key in normalized_keys:
            ratio = difflib.SequenceMatcher(None, cleaned, norm_key).ratio()
            if ratio > best_ratio:
                second_ratio = best_ratio
                best_ratio = ratio
                best_key = key
            elif ratio > second_ratio:
                second_ratio = ratio
        if best_ratio >= 0.85 and (best_ratio - second_ratio) >= 0.05:
            return best_key
        return None

    # ------------------------------------------------------------------ #
    # Sites comuns (atalhos locais)
    # ------------------------------------------------------------------ #
    def _route_common_site(self, command: str) -> tuple[bool, str, bool] | None:
        """Resolve ``"abrir youtube"``/``"abre o gmail"`` abrindo a URL local.

        Retorna ``None`` quando o alvo não é um site conhecido, deixando o
        comando seguir para jogos, busca na web ou o modelo.
        """
        match = _COMMON_SITE_INTENT_RE.match(command)
        if not match:
            return None
        target = _SITE_TRAILING_COURTESY_RE.sub("", match.group("target").strip()).strip()
        url = _COMMON_SITES.get(target)
        if not url:
            return None
        os_adapter = getattr(self.tools, "os", None)
        open_url = getattr(os_adapter, "open_url", None)
        if not callable(open_url):
            return None
        open_url(url)
        return True, f"Abrindo {target.title()}.", False

    # ------------------------------------------------------------------ #
    # Jogos / launchers
    # ------------------------------------------------------------------ #
    def _route_game(self, command: str) -> str | None:
        """Roteia ``"abrir <jogo> [na <loja>]"`` para a tool de jogos.

        Só assume o comando quando a loja foi citada, o nome é um jogo conhecido
        ou há um jogo instalado correspondente -- evitando capturar alvos que o
        modelo (ex.: um site ou projeto) deveria tratar.
        """
        if not OPEN_INTENT_RE.match(command):
            return None
        request = normalize_game_open_command(command)
        if request is None:
            return None
        name, store = request
        if store or is_known_game(name) or self._has_installed_game(name, store):
            return self.tools.execute("open_game", game_name=name, store=store or "")
        return None

    def _has_installed_game(self, name: str, store: str | None) -> bool:
        os_adapter = getattr(self.tools, "os", None)
        search = getattr(os_adapter, "search_games", None)
        if not callable(search):
            return False
        try:
            return bool(search(name, store))
        except Exception:
            return False
