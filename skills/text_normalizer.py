from __future__ import annotations

import difflib
import re
import unicodedata


OPEN_INTENT_RE = re.compile(
    r"^(?:abrir|abre|abra|iniciar|inicia|executar|open|launch|rodar|lancar)\b\s*",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
_LEADING_POLITENESS_RE = re.compile(r"^(?:(?:por favor)\s+)+", re.IGNORECASE)
_LEADING_ARTICLE_RE = re.compile(r"^(?:o|a|meu|minha)\s+", re.IGNORECASE)
_TRAILING_POLITENESS_RE = re.compile(
    r"\s+(?:por\s+favor|pra\s+mim|para\s+mim|aí|ai)$", re.IGNORECASE
)


def normalize_words(text: str) -> str:
    """Normaliza acentos e pontuação sem perder fronteiras entre palavras."""
    value = unicodedata.normalize("NFKD", str(text or "").casefold())
    value = "".join(char for char in value if unicodedata.category(char) != "Mn")
    value = _NON_WORD_RE.sub(" ", value)
    return _WHITESPACE_RE.sub(" ", value).strip()


def phonetic_key(text: str) -> str:
    """Chave fonética simples para variações comuns de transcrição PT-BR."""
    value = normalize_words(text).replace("ph", "f")
    value = value.replace("k", "c").replace("y", "i").replace("w", "u")
    # H inicial/final raramente é audível em empréstimos pronunciados em PT-BR.
    value = re.sub(r"(?<![cln])h", "", value)
    return _WHITESPACE_RE.sub(" ", value).strip()


APP_VARIANTS: dict[str, tuple[str, ...]] = {
    "chrome": (
        "google chrome", "chrome", "crome", "crôme", "cromo", "crone", "cron",
        "clome", "krome", "gugol crome", "gugou crome", "google crome",
        "google cromo", "navegador chrome",
    ),
    "vscode": (
        "vs code", "vscode", "v.s. code", "v s code", "v.s code",
        "visual studio code", "visual studio", "vescode", "vesse code",
        "ve esse code", "vê esse code", "vi es code", "vi esse code",
        "vê se code", "vezes code", "best code", "b s code", "fiescode",
        "ps code", "es code", "code",
    ),
    "spotify": (
        "spotify", "spotifai", "espotifai", "ispotifai", "spot fire", "spotfy",
    ),
    "intellij": (
        "intellij", "intellij idea", "inteli j", "inteligei", "inteli gei",
        "intelij", "intelli j",
    ),
    "dbeaver": (
        "dbeaver", "d beaver", "de biver", "d biver", "dibiver", "the beaver",
        "de beaver",
    ),
    "pycharm": ("pycharm", "py charm", "pai charme", "paicharme", "pie charm"),
    "pgadmin": (
        "pgadmin", "pg admin", "p g admin", "pege admin", "page admin", "pg admin 4",
    ),
    "discord": ("discord", "discorde", "discor"),
    "firefox": ("firefox", "fire fox", "fairefox", "raposa de fogo"),
    # O Riot Client é aberto como aplicativo (sem --launch-product) e também por
    # open_game/discover_launchers(); o STT costuma encurtar/errar o nome.
    "riot client": (
        "riot client", "cliente riot", "cliente da riot", "riot",
        "launcher da riot", "riot games launcher", "cliente da riot games",
    ),
}

_EXACT_VARIANTS: dict[str, str] = {}
_FUZZY_VARIANTS: list[tuple[str, str]] = []
for _canonical, _variants in APP_VARIANTS.items():
    for _variant in _variants:
        _key = normalize_words(_variant)
        _EXACT_VARIANTS[_key] = _canonical
        _EXACT_VARIANTS[phonetic_key(_variant)] = _canonical
        _FUZZY_VARIANTS.append((phonetic_key(_variant), _canonical))


# Aliases PT-BR para jogos populares (o STT costuma encurtar/errar o nome real).
GAME_VARIANTS: dict[str, tuple[str, ...]] = {
    "valorant": ("valorant", "vava", "vavá", "valo", "valoranti", "valorante"),
    "league of legends": ("league of legends", "lol", "lolzinho", "league"),
    "minecraft": ("minecraft", "mine", "mine craft", "main craft"),
    "roblox": ("roblox", "robos", "roblex"),
    "fortnite": ("fortnite", "fort nait", "fort night", "fortinet", "fortenait"),
    "rocket league": (
        "rocket league", "rocket ligue", "roquet league", "rocket", "rl",
        "rocketlegue", "roquet ligue",
    ),
    "riot client": (
        "riot client", "cliente riot", "cliente da riot", "riot",
        "launcher da riot", "riot games launcher",
    ),
    "counter-strike 2": ("counter strike 2", "counter strike", "cs2", "cs 2"),
    "grand theft auto v": ("grand theft auto v", "grand theft auto 5", "gta v", "gta 5", "gta"),
    "hollow knight": ("hollow knight", "holo knight"),
    "hollow knight: silksong": (
        "hollow knight silksong", "hollow knight silk song", "silksong", "silk song",
    ),
}

# Loja/launcher citado no comando ("abrir X na steam").
STORE_ALIASES: dict[str, str] = {
    "steam": "steam",
    "epic": "epic",
    "epic games": "epic",
    "epic games store": "epic",
    "epic store": "epic",
    "heroic": "heroic",
    "heroic games": "heroic",
    "heroic games launcher": "heroic",
    "lutris": "lutris",
    "riot": "riot",
    "riot games": "riot",
    "riot client": "riot",
    "ea": "ea",
    "ea app": "ea",
    "ea games": "ea",
    "origin": "ea",
    "battle net": "battlenet",
    "battlenet": "battlenet",
    "blizzard": "battlenet",
    "ubisoft": "ubisoft",
    "ubisoft connect": "ubisoft",
    "uplay": "ubisoft",
    "gog": "gog",
    "gog galaxy": "gog",
    "xbox": "xbox",
    "microsoft store": "xbox",
    "prism": "prism",
    "prism launcher": "prism",
    "minecraft launcher": "minecraft",
}

_GAME_EXACT: dict[str, str] = {}
for _game_canonical, _game_variants in GAME_VARIANTS.items():
    for _game_variant in _game_variants:
        _GAME_EXACT[normalize_words(_game_variant)] = _game_canonical

_STORE_TRAILING_RE = re.compile(
    r"^(?P<query>.+?)\s+(?:na|no|em|pela|pelo|da|do|de)\s+(?P<store>.+)$"
)


def _clean_open_target(text: str) -> str | None:
    value = normalize_words(text)
    value = _LEADING_POLITENESS_RE.sub("", value)
    intent = OPEN_INTENT_RE.match(value)
    if intent is None:
        return None
    target = value[intent.end():].strip()
    # Cortesias e artigos podem aparecer antes ou depois do nome do app.
    while True:
        cleaned = _LEADING_ARTICLE_RE.sub("", target).strip()
        cleaned = _TRAILING_POLITENESS_RE.sub("", cleaned).strip()
        if cleaned == target:
            return target
        target = cleaned


def canonicalize_app_name(
    app_name: str,
    discovered_names: tuple[str, ...] | list[str] = (),
    threshold: float = 0.72,
) -> str:
    """Retorna uma chave canônica conhecida ou o nome original normalizado."""
    target = normalize_words(app_name)
    if not target:
        return ""
    exact = _EXACT_VARIANTS.get(target) or _EXACT_VARIANTS.get(phonetic_key(target))
    if exact:
        return exact

    target_key = phonetic_key(target)
    candidates = list(_FUZZY_VARIANTS)
    for discovered in discovered_names:
        discovered_key = phonetic_key(discovered)
        if discovered_key:
            known = _EXACT_VARIANTS.get(discovered_key)
            candidates.append((discovered_key, known or normalize_words(discovered)))

    best_name = ""
    best_ratio = 0.0
    second_ratio = 0.0
    for candidate, canonical in candidates:
        ratio = difflib.SequenceMatcher(None, target_key, candidate).ratio()
        if ratio > best_ratio:
            if best_name and best_name != canonical:
                second_ratio = max(second_ratio, best_ratio)
            best_ratio = ratio
            best_name = canonical
        elif canonical != best_name and ratio > second_ratio:
            second_ratio = ratio
    if best_ratio >= threshold and (best_ratio - second_ratio >= 0.015 or best_ratio == 1.0):
        return best_name
    return target


def normalize_open_application_command(
    text: str,
    discovered_names: tuple[str, ...] | list[str] = (),
) -> str | None:
    """Detecta intenção explícita de abrir e retorna o alvo canônico."""
    target = _clean_open_target(text)
    if not target:
        return None
    result = canonicalize_app_name(target, discovered_names)
    known_targets = set(APP_VARIANTS)
    discovered_targets = {normalize_words(name) for name in discovered_names}
    if result in known_targets or normalize_words(result) in discovered_targets:
        return result or None
    return None


def expand_game_alias(name: str) -> str:
    """Se ``name`` for um alias de jogo conhecido, devolve o nome canônico.

    Caso contrário, devolve o próprio texto original (sem alterar a consulta),
    permitindo que a busca aproximada trabalhe com o nome real do jogo.
    """
    return _GAME_EXACT.get(normalize_words(name), name)


def is_known_game(name: str) -> bool:
    """Indica se o texto corresponde a um alias/nome de jogo reconhecido."""
    return normalize_words(name) in _GAME_EXACT


def split_store_query(text: str) -> tuple[str, str | None]:
    """Separa o nome do jogo da loja citada.

    ``"hollow knight silksong na steam"`` -> ``("hollow knight silksong", "steam")``.
    Sem loja reconhecida, devolve ``(texto, None)``.
    """
    value = normalize_words(text)
    match = _STORE_TRAILING_RE.match(value)
    if match:
        store = STORE_ALIASES.get(match.group("store").strip())
        if store:
            return match.group("query").strip(), store
    return value, None


def normalize_game_open_command(text: str) -> tuple[str, str | None] | None:
    """Detecta ``"abrir <jogo> [na <loja>]"`` e devolve ``(jogo_canônico, loja)``.

    A loja é ``None`` quando o usuário não a citou. Retorna ``None`` apenas se
    não houver intenção de abrir ou o alvo estiver vazio.
    """
    target = _clean_open_target(text)
    if not target:
        return None
    query, store = split_store_query(target)
    query = query.strip()
    if not query:
        return None
    return expand_game_alias(query), store
