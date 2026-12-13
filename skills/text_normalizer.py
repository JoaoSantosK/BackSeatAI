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
}

_EXACT_VARIANTS: dict[str, str] = {}
_FUZZY_VARIANTS: list[tuple[str, str]] = []
for _canonical, _variants in APP_VARIANTS.items():
    for _variant in _variants:
        _key = normalize_words(_variant)
        _EXACT_VARIANTS[_key] = _canonical
        _EXACT_VARIANTS[phonetic_key(_variant)] = _canonical
        _FUZZY_VARIANTS.append((phonetic_key(_variant), _canonical))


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