from __future__ import annotations

import ast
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
        return False, "", False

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
