"""Motor puro de geometria, snap e histerese da barra (v1.3.0 PR#2).

``stdlib-only`` de propósito: **nunca** importa Qt, para que 100% da matemática
de orientação, snap de borda, histerese anti-flicker, arraste preso à borda
(Modo Gota) e abertura do Painel de Log seja testável offline, sem display.

Todas as funções são puras (sem estado global mutável) e tolerantes a entradas
inválidas, para que um ``Rect``/``Point`` estranho jamais quebre a UI.

Convenções de coordenadas
-------------------------
Todos os ``Rect``/``Point`` usam as **mesmas coordenadas de tela** (globais ou
locais, desde que consistentes entre barra e ``bounds``). As distâncias de snap
são sempre calculadas em relação às 4 bordas de ``bounds``:

    dist_left   = bar.left   - bounds.left
    dist_right  = bounds.right  - bar.right
    dist_top    = bar.top    - bounds.top
    dist_bottom = bounds.bottom - bar.bottom

``right``/``bottom`` são **exclusivos** (``x + width``), de modo que uma barra
totalmente contida tem ``dist_* >= 0``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

# --------------------------------------------------------------------------- #
# Constantes de geometria e snap
# --------------------------------------------------------------------------- #
#: Distância (px) da borda da tela que aciona o snap.
SNAP_THRESHOLD_PX = 16
#: Distância (px) mínima para *sair* da orientação/borda atual (anti-flicker).
UNSNAP_HYSTERESIS_PX = 48
#: Margem APERTADA (px) do **cursor** à borda para ativar a orientação (Modo Ilha).
EDGE_SNAP_CURSOR_PX = 18
#: Cooldown (s) após cada troca de orientação durante o arraste (anti-flicker).
ORIENTATION_FLIP_COOLDOWN_S = 0.22
#: Dimensões colapsadas da barra horizontal (largura x altura) — iguais à v1.2.0.
DEFAULT_BAR_LONG = 270
DEFAULT_BAR_SHORT = 50
#: Faixa (px) próxima aos cantos que dispara a troca suave de borda no Modo Gota.
CORNER_SWITCH_PX = 24

VALID_ORIENTATIONS: Tuple[str, str] = ("horizontal", "vertical")
VALID_EDGES: Tuple[str, str, str, str] = ("top", "bottom", "left", "right")


# --------------------------------------------------------------------------- #
# Tipos puros
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Point:
    """Ponto inteiro em coordenadas de tela."""

    x: int
    y: int


@dataclass(frozen=True)
class Rect:
    """Retângulo inteiro com ``right``/``bottom`` exclusivos (``x + width``)."""

    x: int
    y: int
    width: int
    height: int

    @property
    def left(self) -> int:
        return self.x

    @property
    def top(self) -> int:
        return self.y

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2.0


def _clamp(value: int, low: int, high: int) -> int:
    """Limita ``value`` ao intervalo ``[low, high]`` (tolerante a ``low > high``)."""
    if low > high:
        return low
    return max(low, min(value, high))



# --------------------------------------------------------------------------- #
# Orientação
# --------------------------------------------------------------------------- #
def orientation_for_position(position: str) -> str:
    """Orienta a barra a partir de uma posição pré-setada.

    - ``middle_left`` / ``middle_right`` -> ``"vertical"`` (modo coluna).
    - ``top_*`` / ``bottom_*`` (e qualquer valor desconhecido) -> ``"horizontal"``.
    """
    if position in ("middle_left", "middle_right"):
        return "vertical"
    return "horizontal"


def orientation_for_edge(edge: Optional[str]) -> str:
    """Orienta a barra a partir da borda encostada.

    - ``left`` / ``right`` -> ``"vertical"``.
    - ``top`` / ``bottom`` / ``None`` -> ``"horizontal"``.
    """
    if edge in ("left", "right"):
        return "vertical"
    return "horizontal"


# --------------------------------------------------------------------------- #
# Snap de borda com histerese (Modo Ilha)
# --------------------------------------------------------------------------- #
def _edge_distances(bar_rect: Rect, bounds: Rect) -> dict:
    """Distâncias positivas da barra às 4 bordas de ``bounds``."""
    return {
        "left": bar_rect.left - bounds.left,
        "right": bounds.right - bar_rect.right,
        "top": bar_rect.top - bounds.top,
        "bottom": bounds.bottom - bar_rect.bottom,
    }


def _nearest_edge_within(dist: dict, snap_threshold: int) -> Optional[str]:
    """Borda mais próxima dentro do limiar de snap (ou ``None``)."""
    candidates = [edge for edge in VALID_EDGES if dist[edge] <= snap_threshold]
    if not candidates:
        return None
    return min(candidates, key=lambda edge: dist[edge])


def detect_snap_edge(
    bar_rect: Rect,
    bounds: Rect,
    current_orientation: str,
    current_edge: Optional[str] = None,
    *,
    snap_threshold: int = SNAP_THRESHOLD_PX,
    hysteresis: int = UNSNAP_HYSTERESIS_PX,
) -> Tuple[Optional[str], str]:
    """Detecta a borda de snap e a nova orientação com histerese anti-flicker.

    Núcleo do arraste livre (Modo Ilha):

    - Barra ``"horizontal"`` encostando em ``left``/``right`` ->
      ``("left"|"right", "vertical")``.
    - Barra ``"vertical"`` encostando em ``top``/``bottom`` ->
      ``("top"|"bottom", "horizontal")``.

    **Anti-flicker (histerese):** quando já existe uma trava em uma borda
    (``current_edge``), só se permite a transição para a orientação
    perpendicular depois de a barra se afastar dessa borda por mais de
    ``hysteresis`` px. Isso quebra o loop ``horizontal<->vertical`` que ocorreria
    num canto (onde as duas bordas ficam dentro do ``snap_threshold``). A trava
    é estabelecida pela própria borda retornada, então a 1ª transição (sem
    ``current_edge``) é imediata e as seguintes já entram protegidas.

    Returns:
        ``(edge, orientation)`` — ``edge`` pode ser ``None`` (Ilha livre longe
        de qualquer borda) e ``orientation`` é sempre ``"horizontal"`` ou
        ``"vertical"``.
    """
    dist = _edge_distances(bar_rect, bounds)

    if current_orientation == "vertical":
        side = current_edge if current_edge in ("left", "right") else None
        if side is not None:
            side_dist = dist[side]
            # Só libera o snap para topo/base depois de afastar-se da lateral.
            if side_dist > hysteresis:
                if dist["top"] <= snap_threshold:
                    return ("top", "horizontal")
                if dist["bottom"] <= snap_threshold:
                    return ("bottom", "horizontal")
                return (None, "vertical")  # solta a trava: Ilha livre vertical
            return (side, "vertical")
        # Sem trava lateral: a borda mais próxima dentro do limiar decide a
        # orientação (evita ambiguidade/flicker em cantos).
        nearest = _nearest_edge_within(dist, snap_threshold)
        return (nearest, orientation_for_edge(nearest))

    # current_orientation == "horizontal"
    horiz = current_edge if current_edge in ("top", "bottom") else None
    if horiz is not None:
        horiz_dist = dist[horiz]
        # Só libera o snap para as laterais depois de afastar-se do topo/base.
        if horiz_dist > hysteresis:
            if dist["left"] <= snap_threshold:
                return ("left", "vertical")
            if dist["right"] <= snap_threshold:
                return ("right", "vertical")
            return (None, "horizontal")  # solta a trava: Ilha livre horizontal
        return (horiz, "horizontal")
    nearest = _nearest_edge_within(dist, snap_threshold)
    return (nearest, orientation_for_edge(nearest))


def _cursor_edge_distances(cursor: Point, bounds: Rect) -> dict:
    """Distâncias do cursor às 4 bordas de ``bounds`` (>= 0 dentro da tela)."""
    return {
        "left": cursor.x - bounds.left,
        "right": bounds.right - cursor.x,
        "top": cursor.y - bounds.top,
        "bottom": bounds.bottom - cursor.y,
    }


def detect_snap_edge_for_cursor(
    cursor: Point,
    bounds: Rect,
    current_orientation: str,
    current_edge: Optional[str] = None,
    *,
    edge_px: int = EDGE_SNAP_CURSOR_PX,
    hysteresis: int = UNSNAP_HYSTERESIS_PX,
) -> Tuple[Optional[str], str]:
    """Detecta borda/orientação pela posição do **cursor** (Modo Ilha).

    Regras (eliminam 100% do flicker):

    - **Ativação estrita:** só vira ``"vertical"``/``"horizontal"`` quando o
      **cursor** entra na faixa ``edge_px`` (18 px) de uma borda lateral (para
      vertical) ou superior/inferior (para horizontal). Assim a barra de 270 px
      não gira cedo só porque a *ponta* dela tocou a borda enquanto o cursor
      ainda está no meio da tela.
    - **Prioridade de canto:** se o cursor estiver simultaneamente perto de duas
      bordas perpendiculares (canto da tela), **mantém** a orientação atual —
      nenhuma alternância até o cursor sair claramente de uma delas.
    - **Histerese:** para inverter a partir de uma trava, o cursor precisa estar
      perto da borda perpendicular **e** já ter se afastado da borda travada por
      mais de ``hysteresis`` px.

    Returns:
        ``(edge, orientation)`` — ``edge`` é ``None`` quando o cursor está longe
        de todas as bordas (Ilha livre).
    """
    dist = _cursor_edge_distances(cursor, bounds)
    near = {edge: dist[edge] <= edge_px for edge in VALID_EDGES}
    near_horizontal = near["left"] or near["right"]
    near_vertical = near["top"] or near["bottom"]

    # Canto (duas bordas perpendiculares próximas): mantém a orientação atual.
    if near_horizontal and near_vertical:
        keep = current_edge if current_edge in VALID_EDGES else None
        return (keep, current_orientation)

    if near_horizontal:
        edge = "left" if dist["left"] <= dist["right"] else "right"
        if current_orientation == "vertical" and current_edge in ("left", "right"):
            return (current_edge, "vertical")
        # Histerese: só sai de uma trava superior/inferior após afastar-se dela.
        if current_edge in ("top", "bottom") and dist[current_edge] <= hysteresis:
            return (current_edge, "horizontal")
        return (edge, "vertical")

    if near_vertical:
        edge = "top" if dist["top"] <= dist["bottom"] else "bottom"
        if current_orientation == "horizontal" and current_edge in ("top", "bottom"):
            return (current_edge, "horizontal")
        if current_edge in ("left", "right") and dist[current_edge] <= hysteresis:
            return (current_edge, "vertical")
        return (edge, "horizontal")

    # Longe de todas as bordas: Ilha livre — mantém a orientação e solta a trava.
    return (None, current_orientation)


def recenter_on_cursor(
    cursor: Point,
    new_w: int,
    new_h: int,
    bounds: Rect,
    locked_edge: Optional[str],
) -> Point:
    """Recalcula o topo-esquerdo ao trocar de dimensão, sem saltos nem loops.

    Mantém a barra **ancorada sob o cursor** e, quando há uma borda travada
    (``locked_edge``), **colada** nela. O eixo livre é centrado no cursor e
    limitado a ``bounds``. É isso que elimina o "pulo" e o loop de flip quando
    ``270x50`` vira ``50x270`` (e vice-versa).
    """
    new_w = max(1, int(new_w))
    new_h = max(1, int(new_h))
    max_x = bounds.right - new_w
    max_y = bounds.bottom - new_h

    if locked_edge == "left":
        return Point(bounds.left, _clamp(cursor.y - new_h // 2, bounds.top, max_y))
    if locked_edge == "right":
        return Point(_clamp(bounds.right - new_w, bounds.left, max_x),
                     _clamp(cursor.y - new_h // 2, bounds.top, max_y))
    if locked_edge == "top":
        return Point(_clamp(cursor.x - new_w // 2, bounds.left, max_x), bounds.top)
    if locked_edge == "bottom":
        return Point(_clamp(cursor.x - new_w // 2, bounds.left, max_x),
                     _clamp(bounds.bottom - new_h, bounds.top, max_y))
    return Point(
        _clamp(cursor.x - new_w // 2, bounds.left, max_x),
        _clamp(cursor.y - new_h // 2, bounds.top, max_y),
    )


# --------------------------------------------------------------------------- #
# Arraste preso à borda (Modo Gota)
# --------------------------------------------------------------------------- #
def _drip_geometry(edge: str, bar_long: int, bar_short: int) -> Tuple[int, int]:
    """Dimensões ``(width, height)`` da barra presa a ``edge``."""
    if edge in ("top", "bottom"):
        return int(bar_long), int(bar_short)
    return int(bar_short), int(bar_long)


def constrain_drip_drag(
    cursor: Point,
    drag_offset: Point,
    bounds: Rect,
    current_edge: str,
    bar_long: int = DEFAULT_BAR_LONG,
    bar_short: int = DEFAULT_BAR_SHORT,
    corner_switch_px: int = CORNER_SWITCH_PX,
    allow_edge_switch: bool = True,
) -> Tuple[Point, str, str]:
    """Move a "Gota" **sempre colada** à borda, deslizando e trocando nos cantos.

    A barra nunca se desprende: ``top`` -> ``y = bounds.top``, ``bottom`` ->
    ``y = bounds.bottom - h + 1``, ``left`` -> ``x = bounds.left``, ``right`` ->
    ``x = bounds.right - w + 1``. No eixo livre a barra segue o cursor menos o
    ``drag_offset`` (o "ponto de pega"), limitado a ``bounds``.

    **Transição de canto:** ao deslizar no topo/base e o cursor entrar na faixa
    ``corner_switch_px`` de uma lateral **e** afastar-se da borda horizontal por
    mais de ``corner_switch_px``, transita para ``left``/``right`` (vertical).
    O inverso vale para ``left``/``right`` -> ``top``/``bottom`` (horizontal).

    Returns:
        ``(top_left, edge, orientation)``.
    """
    edge = current_edge if current_edge in VALID_EDGES else "top"
    bounds_r = bounds.right
    bounds_b = bounds.bottom
    cursor_x, cursor_y = cursor.x, cursor.y

    if allow_edge_switch and edge in ("top", "bottom"):
        inward = (cursor_y - bounds.top) if edge == "top" else (bounds_b - cursor_y)
        if inward >= corner_switch_px:
            if cursor_x <= bounds.left + corner_switch_px:
                edge = "left"  # topo/base -> esquerda (vertical)
            elif cursor_x >= bounds_r - 1 - corner_switch_px:
                edge = "right"
    if allow_edge_switch and edge in ("left", "right"):
        inward = (cursor_x - bounds.left) if edge == "left" else (bounds_r - cursor_x)
        if inward >= corner_switch_px:
            if cursor_y <= bounds.top + corner_switch_px:
                edge = "top"  # esquerda/direita -> topo (horizontal)
            elif cursor_y >= bounds_b - 1 - corner_switch_px:
                edge = "bottom"

    width, height = _drip_geometry(edge, bar_long, bar_short)

    if edge == "top":
        x = _clamp(cursor_x - drag_offset.x, bounds.left, bounds.right - width)
        y = bounds.top
    elif edge == "bottom":
        x = _clamp(cursor_x - drag_offset.x, bounds.left, bounds.right - width)
        y = bounds_b - height + 1
    elif edge == "left":
        x = bounds.left
        y = _clamp(cursor_y - drag_offset.y, bounds.top, bounds_b - height + 1)
    else:  # right
        x = bounds_r - width + 1
        y = _clamp(cursor_y - drag_offset.y, bounds.top, bounds_b - height + 1)

    return (Point(x, y), edge, orientation_for_edge(edge))



# --------------------------------------------------------------------------- #
# Abertura do Painel de Log (sempre dentro da tela)
# --------------------------------------------------------------------------- #
def compute_expanded_rect(
    collapsed_rect: Rect,
    bounds: Rect,
    orientation: str,
    dock_edge: Optional[str],
    panel_width: int,
    panel_height: int,
) -> Rect:
    """Retângulo final da barra + Painel de Log, **sempre 100% em ``bounds``**.

    Direções de abertura:

    - **Horizontal** (topo / não perto do fundo): expande **para baixo**,
      mantendo ``x`` e ``top`` alinhados.
    - **Horizontal** (``dock_edge == "bottom"`` ou barra na metade inferior):
      expande **para cima**, mantendo ``bottom`` alinhado.
    - **Vertical à esquerda** (``dock_edge == "left"`` ou barra na metade
      esquerda): expande **para a direita**, mantendo ``x`` fixo.
    - **Vertical à direita**: expande **para a esquerda**, mantendo ``right``
      fixo.

    ``y``/``x`` livres ficam centralizados na barra e limitados a ``bounds``.
    Se o retângulo pedido for maior que a tela, é reduzido a ``bounds``.
    """
    panel_width = max(0, int(panel_width))
    panel_height = max(0, int(panel_height))

    if orientation == "vertical":
        total_w = collapsed_rect.width + panel_width
        total_h = max(collapsed_rect.height, panel_height)
        dock_left = dock_edge == "left" or (
            dock_edge is None and collapsed_rect.center_x <= bounds.center_x
        )
        x = collapsed_rect.left if dock_left else collapsed_rect.right - total_w
        y = int(round(collapsed_rect.center_y - total_h / 2.0))
    else:
        total_w = max(collapsed_rect.width, panel_width)
        total_h = collapsed_rect.height + panel_height
        dock_top = not (
            dock_edge == "bottom"
            or (dock_edge is None and collapsed_rect.center_y > bounds.center_y)
        )
        x = collapsed_rect.left
        y = collapsed_rect.top if dock_top else collapsed_rect.bottom - total_h

    # Garantia absoluta: nunca maior que a tela e sempre contido.
    total_w = min(total_w, bounds.width)
    total_h = min(total_h, bounds.height)
    x = _clamp(int(x), bounds.left, bounds.right - total_w)
    y = _clamp(int(y), bounds.top, bounds.bottom - total_h)
    return Rect(x, y, total_w, total_h)


# --------------------------------------------------------------------------- #
# Posição do popup (ClosePopup) — sempre dentro da tela
# --------------------------------------------------------------------------- #
def compute_popup_position(
    anchor_rect: Rect,
    popup_size: Tuple[int, int],
    bounds: Rect,
    *,
    orientation: str = "horizontal",
    dock_edge: Optional[str] = None,
    gap: int = 8,
) -> Point:
    """Posição (topo-esquerdo) do popup de forma que ele **nunca saia da tela**.

    ``anchor_rect`` é o retângulo global da barra (ou do botão). Regras:

    - **Barra à direita** (``dock_edge == "right"`` ou o popup estouraria a
      direita): abre à **esquerda** da barra (``x = anchor.left - pw - gap``).
    - **Barra à esquerda**: abre à **direita** da barra (``x = anchor.right + gap``).
    - **Vertical**: popup ao lado, alinhado ao topo da barra.
    - **Horizontal**: popup **abaixo** (``y = anchor.bottom + gap``) ou **acima**
      (``y = anchor.top - ph - gap``) quando a barra está na base/sem espaço.

    Invariante final: o retângulo ``[x, x+pw] x [y, y+ph]`` fica **100% contido**
    em ``bounds`` (clamp em X e Y), cobrindo top_right/middle_right/bottom_right,
    top_left/middle_left/bottom_left e qualquer canto arrastado.
    """
    pw = max(0, int(popup_size[0]))
    ph = max(0, int(popup_size[1]))
    margin = max(0, int(gap))
    vertical = orientation == "vertical"

    # Lado horizontal: à esquerda quando encosta/está perto da direita ou estoura.
    opens_left = dock_edge == "right" or (anchor_rect.right + margin + pw > bounds.right)
    if opens_left and (anchor_rect.left - margin - pw) < bounds.left:
        opens_left = False

    # Lado vertical: acima quando encosta/está perto da base ou estoura embaixo.
    opens_up = dock_edge == "bottom" or (anchor_rect.bottom + margin + ph > bounds.bottom)
    if opens_up and (anchor_rect.top - margin - ph) < bounds.top:
        opens_up = False

    if vertical:
        x = anchor_rect.left - margin - pw if opens_left else anchor_rect.right + margin
        y = anchor_rect.top
    else:
        y = anchor_rect.top - margin - ph if opens_up else anchor_rect.bottom + margin
        # Alinhado à borda esquerda da barra (botão X); recua/avança se estourar.
        x = anchor_rect.left
        if x + pw > bounds.right:
            x = bounds.right - pw - margin
        if x < bounds.left:
            x = bounds.left + margin

    # Garantia absoluta: 100% contido em bounds.
    x = _clamp(int(x), bounds.left, bounds.right - pw)
    y = _clamp(int(y), bounds.top, bounds.bottom - ph)
    return Point(x, y)


# --------------------------------------------------------------------------- #
# Helpers de persistência (validados) para `island_custom_position`
# --------------------------------------------------------------------------- #
def make_custom_position(x: int, y: int, orientation: str, dock_edge: Optional[str]) -> dict:
    """Monta o dict canônico persistido em ``island_custom_position``."""
    edge = dock_edge if dock_edge in VALID_EDGES else None
    return {
        "x": int(x),
        "y": int(y),
        "orientation": orientation if orientation in VALID_ORIENTATIONS else "horizontal",
        "dock_edge": edge,
    }


def validate_custom_position(value: object) -> Optional[dict]:
    """Valida/normaliza o ``island_custom_position`` vindo do ``config.json``.

    Retorna ``None`` para qualquer entrada inválida (não-dict, ``x``/``y``
    ausentes ou não-inteiros, ``orientation`` inválida). ``dock_edge`` inválido é
    apenas coagido para ``None`` (não invalida a posição). Isso garante fallback
    seguro e retrocompatível com o ``config.json`` da v1.2.0.
    """
    if not isinstance(value, dict):
        return None
    x, y = value.get("x"), value.get("y")
    if isinstance(x, bool) or not isinstance(x, int):
        return None
    if isinstance(y, bool) or not isinstance(y, int):
        return None
    orientation = value.get("orientation")
    if orientation not in VALID_ORIENTATIONS:
        return None
    return make_custom_position(x, y, orientation, value.get("dock_edge"))

