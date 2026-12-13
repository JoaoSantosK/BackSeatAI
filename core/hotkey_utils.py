"""Utilidades de conversao de atalhos de teclado.

Converte entre tres representacoes:

* ``QKeyEvent`` (PySide6) -- evento capturado pelo widget de gravacao;
* string ``pynput`` (ex.: ``"<ctrl>+<space>"``, ``"<alt>+<f8>"``, ``"z"``,
  ``"<ctrl>+\\"``) -- formato persistido em ``config.json`` e consumido pelo
  ``pynput.keyboard.GlobalHotKeys``;
* rotulo legivel para a UI (ex.: ``"Ctrl + Space"``, ``"Alt + F8"``, ``"Z"``).

Toda a logica e pura e testavel (sem dependencia de UI alem de ``QKeyEvent``),
o que permite cobrir os casos de Linux Mint e Windows com testes unitarios.
"""

from __future__ import annotations

from typing import Dict, Optional, Set, Tuple

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent


# --------------------------------------------------------------------------- #
# Tabelas de conversao
# --------------------------------------------------------------------------- #

# Nome (minusculo) -> caractere/simbolo aceito pelo pynput como "key".
# pynput representa teclas normais pela propria string do caractere, por isso
# letras e digitos mapeiam para eles mesmos.
_SIMPLE_KEYS: Dict[str, str] = {
    **{chr(code): chr(code) for code in range(ord("a"), ord("z") + 1)},
    **{str(digit): str(digit) for digit in range(0, 10)},
}

# Teclas especiais/nomeadas aceitas pelo pynput. O valor e a string usada na
# string do hotkey (``<nome>``) e na resolucao via ``pynput.keyboard.Key``.
# Importante: pynput exige a forma ``<nome>`` (ex.: ``<f8>``, ``<esc>``) para
# teclas nomeadas e o caractere cru (ex.: ``\\``, ``;``) apenas para simbolos.
_NAMED_KEYS: Dict[str, str] = {
    "space": "space",
    "enter": "enter",
    "return": "enter",
    "backspace": "backspace",
    "tab": "tab",
    "esc": "esc",
    "escape": "esc",
    "delete": "delete",
    "insert": "insert",
    "home": "home",
    "end": "end",
    "page_up": "page_up",
    "page_down": "page_down",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "caps_lock": "caps_lock",
    "shift": "shift",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "meta": "cmd",
    "cmd": "cmd",
    **{f"f{num}": f"f{num}" for num in range(1, 36)},
}

# Modificadores reconhecidos (nao podem ser o gatilho por si so).
_MODIFIER_ALIASES: Dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "shift": "shift",
    "cmd": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
}

# Nome pynput -> rotulo legivel na UI.
_READABLE_KEYS: Dict[str, str] = {
    **{chr(code): chr(code).upper() for code in range(ord("a"), ord("z") + 1)},
    **{str(digit): str(digit) for digit in range(0, 10)},
    "space": "Espaco",
    "enter": "Enter",
    "backspace": "Backspace",
    "tab": "Tab",
    "esc": "Esc",
    "delete": "Del",
    "insert": "Ins",
    "home": "Home",
    "end": "End",
    "page_up": "PgUp",
    "page_down": "PgDn",
    "up": "\u2191",
    "down": "\u2193",
    "left": "\u2190",
    "right": "\u2192",
    "caps_lock": "Caps Lock",
    **{f"f{num}": f"F{num}" for num in range(1, 25)},
}

_READABLE_MODIFIERS: Dict[str, str] = {
    "ctrl": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "cmd": "Cmd",
}


def _normalize_token(token: str) -> str:
    """Remove os delimitadores ``<`` ``>`` e normaliza para minusculo."""
    return token.strip().strip("<>").strip().lower()


def _fkey_from_qt_code(key_code: int) -> Optional[str]:
    """Trata ``Qt.Key_F1`` ate ``Qt.Key_F35`` no Linux/Windows."""
    if Qt.Key_F1 <= key_code <= Qt.Key_F35:
        return f"f{key_code - Qt.Key_F1 + 1}"
    return None


# --------------------------------------------------------------------------- #
# String pynput -> (modificadores, tecla)
# --------------------------------------------------------------------------- #
def parse_hotkey_string(hotkey_str: Optional[str]) -> Tuple[Set[str], Optional[str]]:
    """Interpreta uma string de atalho e devolve ``(modificadores, tecla)``.

    Exemplos::

        parse_hotkey_string("<ctrl>+<space>")  # ({"ctrl"}, "space")
        parse_hotkey_string("<alt>+<f8>")       # ({"alt"}, "f8")
        parse_hotkey_string("z")                # (set(), "z")
        parse_hotkey_string("")                 # (set(), None)

    Um modificador isolado (ex.: ``"<ctrl>"``) e devolvido no conjunto de
    modificadores com ``tecla`` igual a ``None`` -- isso nunca deve ser tratado
    como atalho valido.
    """
    if not hotkey_str or not str(hotkey_str).strip():
        return set(), None

    modifiers: Set[str] = set()
    key: Optional[str] = None

    # Divide em tokens por "+", preservando combinacoes com "<...>".
    for raw_token in str(hotkey_str).split("+"):
        token = _normalize_token(raw_token)
        if not token:
            continue

        if token in _MODIFIER_ALIASES:
            modifiers.add(_MODIFIER_ALIASES[token])
            continue

        if token in _NAMED_KEYS:
            key = _NAMED_KEYS[token]
            continue

        if token in _SIMPLE_KEYS:
            key = _SIMPLE_KEYS[token]
            continue

        # F-teclas e qualquer tecla desconhecida: usada literalmente.
        key = token

    return modifiers, key


# --------------------------------------------------------------------------- #
# (modificadores, tecla) -> string pynput
# --------------------------------------------------------------------------- #
def build_hotkey_string(modifiers: Set[str], key: Optional[str]) -> str:
    """Monta a string pynput a partir de modificadores + tecla.

    Retorna ``""`` quando nao ha tecla (apenas modificadores ou vazio).
    """
    if not key:
        return ""

    parts = []
    for mod in ("ctrl", "alt", "shift", "cmd"):
        if mod in modifiers:
            parts.append(f"<{mod}>")
    # Modificadores extras desconhecidos (defensivo).
    for mod in sorted(modifiers.difference({"ctrl", "alt", "shift", "cmd"})):
        parts.append(f"<{mod}>")

    if key in _NAMED_KEYS.values():
        # Teclas nomeadas (space, enter, f8, esc, ...) usam <...>.
        parts.append(f"<{key}>")
    elif len(key) == 1:
        # Letras, digitos e simbolos crus ('\\', ';', '/', ...) vao sem <...>.
        parts.append(key)
    else:
        # Fallback defensivo para nomes compostos desconhecidos.
        parts.append(f"<{key}>")

    return "+".join(parts)


# --------------------------------------------------------------------------- #
# (modificadores, tecla) -> rotulo legivel
# --------------------------------------------------------------------------- #
def format_hotkey_label(modifiers: Set[str], key: Optional[str]) -> str:
    """Formata o atalho para exibicao.

    Ex.: ``({"ctrl"}, "p")`` -> ``"Ctrl + P"``; ``(set(), "z")`` -> ``"Z"``;
    ``({"alt"}, "space")`` -> ``"Alt + Espaco"``.
    """
    if not key:
        return ""

    key_label = _READABLE_KEYS.get(key, key.upper() if len(key) == 1 else key)
    mod_labels = [
        _READABLE_MODIFIERS[mod]
        for mod in ("ctrl", "alt", "shift", "cmd")
        if mod in modifiers
    ]
    if mod_labels:
        return " + ".join(mod_labels + [key_label])
    return key_label


def format_hotkey_string_as_label(hotkey_str: Optional[str]) -> str:
    """Atalho: parse de string + formatacao para a UI."""
    modifiers, key = parse_hotkey_string(hotkey_str)
    return format_hotkey_label(modifiers, key)


# --------------------------------------------------------------------------- #
# QKeyEvent -> (modificadores, tecla)
# --------------------------------------------------------------------------- #
def modifiers_from_qevent(event: QKeyEvent) -> Set[str]:
    """Extrai o conjunto de modificadores ativos no ``QKeyEvent``."""
    modifiers: Set[str] = set()
    if event.modifiers() & Qt.ControlModifier:
        modifiers.add("ctrl")
    if event.modifiers() & Qt.AltModifier:
        modifiers.add("alt")
    # AltGr aparece no Linux como Alt+Ctrl; nao o tratamos como "alt" proprio
    # para nao confundir `<alt>` com teclas compostas de layout.
    if event.modifiers() & Qt.ShiftModifier:
        modifiers.add("shift")
    if event.modifiers() & Qt.MetaModifier:
        modifiers.add("cmd")
    return modifiers


def key_from_qevent(event: QKeyEvent) -> Optional[str]:
    """Extrai o nome pynput da tecla principal do ``QKeyEvent``.

    Retorna ``None`` quando o evento corresponde apenas a um modificador.
    """
    key_code = event.key()

    # Modificadores puros nunca sao tecla de gatilho.
    if key_code in {
        Qt.Key_Control,
        Qt.Key_Alt,
        Qt.Key_AltGr,
        Qt.Key_Shift,
        Qt.Key_Meta,
    }:
        return None

    fkey = _fkey_from_qt_code(key_code)
    if fkey is not None:
        return fkey

    special_by_code: Dict[int, str] = {
        Qt.Key_Space: "space",
        Qt.Key_Return: "enter",
        Qt.Key_Enter: "enter",
        Qt.Key_Backspace: "backspace",
        Qt.Key_Tab: "tab",
        Qt.Key_Escape: "esc",
        Qt.Key_Delete: "delete",
        Qt.Key_Insert: "insert",
        Qt.Key_Home: "home",
        Qt.Key_End: "end",
        Qt.Key_PageUp: "page_up",
        Qt.Key_PageDown: "page_down",
        Qt.Key_Up: "up",
        Qt.Key_Down: "down",
        Qt.Key_Left: "left",
        Qt.Key_Right: "right",
        Qt.Key_CapsLock: "caps_lock",
    }
    if key_code in special_by_code:
        return special_by_code[key_code]

    # Letras e digitos: usa o key code (independente de Shift).
    if Qt.Key_A <= key_code <= Qt.Key_Z:
        return chr(key_code).lower()
    if Qt.Key_0 <= key_code <= Qt.Key_9:
        return chr(key_code)

    # Punctuacao/simbolos: prioriza o texto do evento (ex.: '\', ';', '/').
    text = event.text()
    if text and text.strip():
        candidate = text.strip()
        if len(candidate) == 1 and candidate.isprintable():
            return candidate.lower()

    # Fallback: alguns layouts enviam o simbolo sem texto utilizavel.
    if text == " ":
        return "space"

    return None


def key_from_qevent_for_display(event: QKeyEvent) -> Tuple[Set[str], Optional[str]]:
    """Devolve ``(modificadores, tecla)`` prontos para build/format."""
    return modifiers_from_qevent(event), key_from_qevent(event)


def qkeyevent_to_pynput_hotkey(event: QKeyEvent) -> str:
    """``QKeyEvent`` -> string pynput (ex.: ``"<ctrl>+p"``, ``"z"``).

    Retorna ``""`` se o evento contiver apenas modificadores.
    """
    modifiers, key = key_from_qevent_for_display(event)
    return build_hotkey_string(modifiers, key)


def is_modifier_only_event(event: QKeyEvent) -> bool:
    """``True`` se o evento tem somente modificador(es) e nenhuma tecla real.

    Evita "disparar"/gravar um atalho apenas ao segurar ``Ctrl``.
    """
    return key_from_qevent(event) is None


def is_single_key_hotkey(hotkey_str: Optional[str]) -> bool:
    """``True`` se o atalho for uma tecla unica sem modificador.

    Usado para exibir o aviso discreto na UI (teclas unicas podem disparar a
    escuta enquanto o usuario digita em outros aplicativos).
    """
    if not hotkey_str or not str(hotkey_str).strip():
        return False
    modifiers, key = parse_hotkey_string(hotkey_str)
    return bool(key) and not modifiers


def is_valid_pynput_hotkey(hotkey_str: Optional[str]) -> bool:
    """``True`` se a string for um atalho que o ``pynput`` consegue parsear."""
    if not hotkey_str or not str(hotkey_str).strip():
        return False
    try:
        from pynput.keyboard import HotKey

        HotKey.parse(hotkey_str)
        return True
    except Exception:
        return False


def normalize_hotkey_string(hotkey_str: Optional[str]) -> str:
    """Normaliza/revalida uma string de atalho vinda de config ou captura.

    Retorna a forma canonica (ex.: ``"<ctrl>+<space>"``) ou ``""`` se a string
    nao representar um atalho valido para o ``pynput`` (apenas modificadores,
    vazio, simbolo incorreto, etc.).
    """
    modifiers, key = parse_hotkey_string(hotkey_str)
    candidate = build_hotkey_string(modifiers, key)
    if candidate and is_valid_pynput_hotkey(candidate):
        return candidate
    return ""


# --------------------------------------------------------------------------- #
# Auto-teste rapido
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover - utilitario de depuracao
    assert parse_hotkey_string("<ctrl>+<space>") == ({"ctrl"}, "space")
    assert parse_hotkey_string("<alt>+<f8>") == ({"alt"}, "f8")
    assert parse_hotkey_string("z") == (set(), "z")
    assert parse_hotkey_string("<ctrl>+\\") == ({"ctrl"}, "\\")
    assert parse_hotkey_string("") == (set(), None)
    assert format_hotkey_label({"ctrl"}, "p") == "Ctrl + P"
    assert format_hotkey_label(set(), "z") == "Z"
    assert format_hotkey_label({"alt"}, "space") == "Alt + Espaco"
    # Simbolos crus nao levam <...> (pynput rejeita <\>).
    assert build_hotkey_string({"ctrl"}, "\\") == "<ctrl>+\\"
    assert build_hotkey_string({"ctrl"}, "f8") == "<ctrl>+<f8>"
    assert is_single_key_hotkey("z") is True
    assert is_single_key_hotkey("<ctrl>+z") is False
    assert normalize_hotkey_string("<ctrl>") == ""
    assert normalize_hotkey_string("<ctrl>+\\") == "<ctrl>+\\"
    assert is_valid_pynput_hotkey("<ctrl>+<space>") is True
    assert is_valid_pynput_hotkey("<ctrl>+<\\>") is False
    print("hotkey_utils: OK")
