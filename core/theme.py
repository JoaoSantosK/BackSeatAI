"""Módulo puro e determinístico de tema (paleta + contraste WCAG).

``stdlib-only`` de propósito: **nunca** importa Qt para poder ser testado 100%
offline e reutilizado por qualquer camada (UI, CLI, testes). Todas as funções
são puras (sem estado global mutável) e tolerantes a entradas inválidas — o
objetivo é que um ``config.json`` editado à mão jamais corrompa a QSS da ilha.
"""
from __future__ import annotations

import colorsys
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Constantes e presets
# --------------------------------------------------------------------------- #

# Fundo padrão idêntico à v1.2.0 (preto quase absoluto do "island").
DEFAULT_PRIMARY_COLOR = "#09090B"
# Destaque/acento padrão idêntico à v1.2.0 (branco puro).
DEFAULT_SECONDARY_COLOR = "#FFFFFF"

# Formatos de barra suportados: Ilha flutuante x Gota/Notch.
VALID_UI_MODES: Tuple[str, str] = ("island", "drip")
DEFAULT_UI_MODE = "island"

# Presets nomeados em PT-BR (ordem fixa e determinística para as grades da UI).
COLOR_PRESETS: List[Tuple[str, str]] = [
    ("Preto", "#09090B"),
    ("Grafite", "#27272A"),
    ("Cinza", "#71717A"),
    ("Branco", "#F4F4F5"),
    ("Vermelho", "#EF4444"),
    ("Verde", "#22C55E"),
    ("Azul", "#3B82F6"),
    ("Roxo", "#8B5CF6"),
    ("Rosa", "#EC4899"),
    ("Âmbar", "#F59E0B"),
]

# Mapa nome -> hex (cômodo para buscas por nome nos testes/UI).
COLOR_PRESET_MAP: Dict[str, str] = {name: value for name, value in COLOR_PRESETS}

_HEX_DIGITS = set("0123456789ABCDEF")


# --------------------------------------------------------------------------- #
# Validação e normalização de #HEX
# --------------------------------------------------------------------------- #
def normalize_hex_color(value: str, fallback: Optional[str] = None) -> Optional[str]:
    """Normaliza um ``#HEX`` para o formato canônico ``#RRGGBB`` (maiúsculo).

    Aceita ``#RRGGBB`` e ``#RGB`` (expandido para ``#RRGGBB``), ignorando
    espaços extras e sem diferenciar maiúsculas/minúsculas. **Nunca** deixa
    passar uma string arbitrária (evita injeção em QSS): entradas inválidas
    retornam ``fallback`` (que, por sua vez, só é devolvido como veio).

    Args:
        value: string candidata (ex.: ``"#09090b"``, ``"#fff"``).
        fallback: valor devolvido quando ``value`` é inválido.

    Returns:
        ``"#RRGGBB"`` (maiúsculo) ou ``fallback`` se inválido.
    """
    if not isinstance(value, str):
        return fallback
    candidate = value.strip()
    if not candidate:
        return fallback
    if not candidate.startswith("#"):
        candidate = "#" + candidate
    body = candidate[1:]
    if len(body) == 3:
        body = "".join(ch * 2 for ch in body)
    if len(body) != 6:
        return fallback
    upper = body.upper()
    if any(ch not in _HEX_DIGITS for ch in upper):
        return fallback
    return "#" + upper


def is_valid_hex_color(value: str) -> bool:
    """Indica se ``value`` é um ``#HEX`` válido (``#RGB`` ou ``#RRGGBB``)."""
    return normalize_hex_color(value) is not None


# --------------------------------------------------------------------------- #
# Luminância e contraste (WCAG 2.1)
# --------------------------------------------------------------------------- #
def hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    """Converte um ``#HEX`` em ``(r, g, b)`` inteiros 0-255.

    Levanta ``ValueError`` para entradas inválidas — use
    :func:`normalize_hex_color` antes quando quiser tolerância.
    """
    normalized = normalize_hex_color(hex_color)
    if normalized is None:
        raise ValueError(f"Cor hexadecimal inválida: {hex_color!r}")
    body = normalized[1:]
    return int(body[0:2], 16), int(body[2:4], 16), int(body[4:6], 16)


def _linearize(channel_255: int) -> float:
    """Canal sRGB (0-255) -> componente linear (0.0-1.0) da fórmula WCAG."""
    c = channel_255 / 255.0
    if c <= 0.03928:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(hex_color: str) -> float:
    """Luminância relativa WCAG 2.1 de uma cor ``#HEX`` (0.0 = preto)."""
    r, g, b = hex_to_rgb(hex_color)
    return 0.2126 * _linearize(r) + 0.7152 * _linearize(g) + 0.0722 * _linearize(b)


def contrast_ratio(hex_a: str, hex_b: str) -> float:
    """Razão de contraste WCAG entre duas cores (1.0 a 21.0)."""
    lum_a = relative_luminance(hex_a)
    lum_b = relative_luminance(hex_b)
    lighter, darker = (lum_a, lum_b) if lum_a >= lum_b else (lum_b, lum_a)
    return (lighter + 0.05) / (darker + 0.05)


def pick_contrasting_foreground(
    bg_hex: str,
    light: str = "#F4F4F5",
    dark: str = "#09090B",
) -> str:
    """Escolhe entre ``light`` e ``dark`` a cor que mais contrasta com ``bg_hex``.

    Maximiza a razão de contraste WCAG, garantindo legibilidade automática
    sobre qualquer fundo (claro ou escuro).
    """
    safe_bg = normalize_hex_color(bg_hex, fallback=DEFAULT_PRIMARY_COLOR) or DEFAULT_PRIMARY_COLOR
    light = normalize_hex_color(light, fallback="#F4F4F5") or "#F4F4F5"
    dark = normalize_hex_color(dark, fallback="#09090B") or "#09090B"
    if contrast_ratio(safe_bg, light) >= contrast_ratio(safe_bg, dark):
        return light
    return dark


# --------------------------------------------------------------------------- #
# Paleta derivada
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ThemePalette:
    """Paleta totalmente derivada de (primária, secundária, modo)."""

    primary: str
    secondary: str
    foreground: str
    muted_foreground: str
    border_inactive: str
    surface_elevated: str
    ui_mode: str
    # Cor de texto/ícone garantidamente legível sobre ``secondary`` (botão de envio).
    on_secondary: str
    # Acento visível sobre ``primary``: a própria ``secondary`` quando contrasta
    # (>= 3:1) e, caso contrário, o ``foreground`` (WCAG >= 4.5:1). Nunca "some".
    accent_on_primary: str
    # Cor base da borda em repouso (deriva de ``accent_on_primary``) para que a
    # troca da cor secundária fique perceptível na casca mesmo quando ociosa.
    border_idle: str


def _to_rgb(hex_color: str) -> Tuple[int, int, int]:
    return hex_to_rgb(hex_color)


def _from_rgb(rgb: Tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(round(v)))) for v in rgb)
    return "#{:02X}{:02X}{:02X}".format(r, g, b)


def mix_colors(hex_a: str, hex_b: str, t: float) -> str:
    """Mistura linear ``hex_a`` -> ``hex_b`` por ``t`` (0.0-1.0), seguro."""
    t = max(0.0, min(1.0, float(t)))
    a = _to_rgb(normalize_hex_color(hex_a, fallback=DEFAULT_PRIMARY_COLOR) or DEFAULT_PRIMARY_COLOR)
    b = _to_rgb(normalize_hex_color(hex_b, fallback=DEFAULT_SECONDARY_COLOR) or DEFAULT_SECONDARY_COLOR)
    return _from_rgb(tuple(a[i] + (b[i] - a[i]) * t for i in range(3)))


def _is_dark(hex_color: str) -> bool:
    return relative_luminance(hex_color) < 0.5


# Limiar de saturação HLS a partir do qual a cor é considerada "cromática"
# (i.e., tem matiz a preservar). Abaixo disso tratamos como acromática.
CHROMATIC_SATURATION = 0.12
# Extremos de luminosidade usados ao ajustar uma cor cromática (fundo claro ->
# escurece; fundo escuro -> clareia).
_ACCENT_DARK_TARGET = 0.05
_ACCENT_LIGHT_TARGET = 0.95


def ensure_visible_accent(
    primary_hex: str,
    secondary_hex: str,
    min_contrast: float = 3.0,
) -> str:
    """Devolve um acento legível sobre ``primary_hex`` preservando a **matiz**.

    - Se ``secondary_hex`` já contrasta (>= ``min_contrast``), devolve-o **exatamente**
      como o usuário escolheu.
    - Caso contrário, e se a cor for cromática (``s >= 0.12``), mantém a matiz ``h`` e
      a saturação ``s`` e ajusta apenas a luminosidade ``l`` na direção que aumenta o
      contraste (escurece em fundo claro, clareia em fundo escuro) via busca binária
      de 12 passos entre ``l`` e ``0.05``/``0.95``. Assim verde sobre branco vira um
      verde legível (nunca preto) e azul-marinho sobre preto vira um azul luminoso
      (nunca branco).
    - Se a cor for acromática (``s < 0.12``: branco, preto, cinzas) ou o ajuste não
      atingir ``min_contrast``, cai para :func:`pick_contrasting_foreground`.
    """
    primary = normalize_hex_color(primary_hex, fallback=DEFAULT_PRIMARY_COLOR) or DEFAULT_PRIMARY_COLOR
    secondary = normalize_hex_color(secondary_hex, fallback=DEFAULT_SECONDARY_COLOR) or DEFAULT_SECONDARY_COLOR
    if contrast_ratio(primary, secondary) >= min_contrast:
        return secondary

    r, g, b = hex_to_rgb(secondary)
    hue, lightness, saturation = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    if saturation >= CHROMATIC_SATURATION:
        target_lightness = _ACCENT_LIGHT_TARGET if _is_dark(primary) else _ACCENT_DARK_TARGET
        low, high = lightness, target_lightness
        best: Optional[str] = None
        for _step in range(12):
            mid = (low + high) / 2.0
            mr, mg, mb = colorsys.hls_to_rgb(hue, mid, saturation)
            candidate = _from_rgb((mr * 255.0, mg * 255.0, mb * 255.0))
            if contrast_ratio(primary, candidate) >= min_contrast:
                best = candidate
                high = mid  # busca o menor desvio possível mantendo o contraste
            else:
                low = mid
        if best is not None:
            return best

    # Acromática (ou ajuste insuficiente): fallback WCAG automático.
    return pick_contrasting_foreground(primary)


def build_theme_palette(
    primary_hex: str,
    secondary_hex: str,
    ui_mode: str = DEFAULT_UI_MODE,
) -> ThemePalette:
    """Constrói uma :class:`ThemePalette` segura a partir das cores do usuário.

    Qualquer entrada inválida cai nos defaults da v1.2.0 (nunca propaga string
    arbitrária para a QSS). A legibilidade dos textos/ícones é garantida por
    contraste WCAG contra ``primary``.
    """
    primary = normalize_hex_color(primary_hex, fallback=DEFAULT_PRIMARY_COLOR) or DEFAULT_PRIMARY_COLOR
    secondary = normalize_hex_color(secondary_hex, fallback=DEFAULT_SECONDARY_COLOR) or DEFAULT_SECONDARY_COLOR
    mode = ui_mode if ui_mode in VALID_UI_MODES else DEFAULT_UI_MODE

    foreground = pick_contrasting_foreground(primary)

    # Texto/ícone secundário: mistura o foreground com o fundo e só aceita o
    # resultado se mantiver contraste confortável (>= 3:1) sobre ``primary``.
    muted = mix_colors(foreground, primary, 0.35)
    if contrast_ratio(muted, primary) < 3.0:
        muted = foreground

    # Borda inativa sutil: clareia um fundo escuro e escurece um fundo claro.
    if _is_dark(primary):
        border_inactive = mix_colors(primary, "#FFFFFF", 0.18)
        surface_elevated = mix_colors(primary, "#FFFFFF", 0.08)
    else:
        border_inactive = mix_colors(primary, "#000000", 0.15)
        surface_elevated = mix_colors(primary, "#000000", 0.06)

    on_secondary = pick_contrasting_foreground(secondary)

    # Acento realmente visível sobre o fundo PRESERVANDO a matiz da secundária:
    # respeita a cor escolhida quando contrasta; senão ajusta apenas a luminosidade
    # (verde continua verde, azul-marinho continua azul) e só cai no foreground
    # branco/preto quando a cor é acromática (branco sobre branco etc.).
    accent_on_primary = ensure_visible_accent(primary, secondary, 3.0)
    # A borda em repouso usa a MESMA cor-base do acento (o painel aplica alpha),
    # para a cor secundária refletir na casca mesmo quando ociosa.
    border_idle = accent_on_primary

    return ThemePalette(
        primary=primary,
        secondary=secondary,
        foreground=foreground,
        muted_foreground=muted,
        border_inactive=border_inactive,
        surface_elevated=surface_elevated,
        ui_mode=mode,
        on_secondary=on_secondary,
        accent_on_primary=accent_on_primary,
        border_idle=border_idle,
    )


# Cor de alerta do microfone mutado, sempre com contraste garantido em ``primary``.
MUTED_ALERT_COLOR = "#EF4444"
MUTED_ALERT_DARK = "#B91C1C"  # variação escura para fundos claros
MUTED_ALERT_LIGHT = "#FCA5A5"  # variação clara para fundos escuros/vermelhos


# --------------------------------------------------------------------------- #
# QSS compartilhada pelos diálogos (Configurações e editor de rotina)
# --------------------------------------------------------------------------- #
#: Tema escuro de alto contraste (monochrome/neon) usado por
#: ``ui/settings_dialog.SettingsDialog`` e ``ui/routine_dialog.RoutineEditorDialog``.
#: String pura (sem Qt): pode ser importada por qualquer camada/teste.
SETTINGS_DIALOG_QSS = (
    "QDialog { background:#09090B; color:#E4E4E7; } "
    "QTabWidget::pane { border:1px solid #2B2B33; background:#16161A; } "
    "QTabBar::tab { background:#1E1E24; color:#A1A1AA; padding:8px 16px; margin-right:4px; "
    "border-top-left-radius:6px; border-top-right-radius:6px; } "
    "QTabBar::tab:selected { background:#FFFFFF; color:#09090B; border:1px solid #FFFFFF; } "
    "QGroupBox { border:1px solid #2B2B33; border-radius:8px; margin-top:12px; padding-top:8px; } "
    "QGroupBox::title { color:#E4E4E7; font-weight:bold; } "
    "QLineEdit, QPlainTextEdit, QComboBox, QDoubleSpinBox, QSpinBox { background:#141418; "
    "color:#E4E4E7; border:1px solid #2B2B33; border-radius:5px; padding:4px; } "
    "QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, "
    "QSpinBox:focus { border:1.5px solid #FFFFFF; } "
    "QPushButton { background:#24242B; color:#E4E4E7; border:1px solid #2B2B33; "
    "border-radius:5px; padding:6px 12px; } "
    "QPushButton:hover { background:#FFFFFF; color:#09090B; border-color:#FFFFFF; } "
    "QPushButton:checked { background:#FFFFFF; color:#09090B; border:1px solid #FFFFFF; } "
    "QPushButton:disabled { color:#6E6E7A; background:#16161A; border:1px dashed #2B2B33; } "
    "QListWidget { background:#141418; color:#E4E4E7; border:1px solid #2B2B33; border-radius:6px; "
    "padding:4px; } "
    "QListWidget::item { padding:6px 8px; border-radius:4px; } "
    "QListWidget::item:selected { background:#FFFFFF; color:#09090B; } "
    "QCheckBox { color:#E4E4E7; }"
)


def muted_alert_color(primary_hex: str) -> str:
    """Cor de alerta (mic mutado) legível sobre ``primary_hex``.

    Usa ``#EF4444`` quando contrasta (>= 3:1); senão ``#B91C1C`` sobre fundo
    claro ou ``#FCA5A5`` sobre fundo escuro/vermelho.
    """
    primary = normalize_hex_color(primary_hex, fallback=DEFAULT_PRIMARY_COLOR) or DEFAULT_PRIMARY_COLOR
    if contrast_ratio(primary, MUTED_ALERT_COLOR) >= 3.0:
        return MUTED_ALERT_COLOR
    # Fundo claro -> vermelho escuro; fundo escuro/vermelho -> vermelho claro.
    return MUTED_ALERT_LIGHT if _is_dark(primary) else MUTED_ALERT_DARK


