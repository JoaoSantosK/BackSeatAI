#!/usr/bin/env bash
# Desinstalador Linux do BackSeatAI — 100% no espaço do usuário, SEM sudo/root.
#
#   ./uninstall.sh                 # remove o app, atalho, ícone e comando
#   ./uninstall.sh --purge-config  # também remove ~/.config/backseatai
#
# Por padrão as configurações, chaves de API, logs e cache de TTS em
# ~/.config/backseatai são PRESERVADOS. Use --purge-config para apagá-los.
set -euo pipefail

PURGE_CONFIG=0
for arg in "$@"; do
    case "$arg" in
        --purge-config) PURGE_CONFIG=1 ;;
        -h|--help)
            printf 'Uso: %s [--purge-config]\n' "$0"
            exit 0
            ;;
        *)
            printf '[uninstall] Aviso: argumento desconhecido ignorado: %s\n' "$arg" >&2
            ;;
    esac
done

APP_DIR_NAME="BackSeatAI"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
BIN_HOME="${XDG_BIN_HOME:-$HOME/.local/bin}"

APP_ROOT="$DATA_HOME/$APP_DIR_NAME"
DESKTOP_PATH="$DATA_HOME/applications/backseatai.desktop"
ICON_PATH="$DATA_HOME/icons/hicolor/256x256/apps/backseatai.png"
BIN_LINK="$BIN_HOME/backseatai"
CONFIG_DIR="$CONFIG_HOME/backseatai"
CACHE_DIR="$CACHE_HOME/backseatai"
AUTOSTART_PATH="$CONFIG_HOME/autostart/backseatai.desktop"

log() { printf '[uninstall] %s\n' "$*"; }

# Remove o bundle inteiro (app/, incluindo staging/backup residuais).
if [ -e "$APP_ROOT" ]; then
    rm -rf "$APP_ROOT"
    log "Bundle removido: $APP_ROOT"
fi

# Symlink do comando de terminal.
if [ -L "$BIN_LINK" ] || [ -e "$BIN_LINK" ]; then
    rm -f "$BIN_LINK"
    log "Comando removido: $BIN_LINK"
fi

# Atalho de menu.
if [ -e "$DESKTOP_PATH" ]; then
    rm -f "$DESKTOP_PATH"
    log "Atalho removido: $DESKTOP_PATH"
fi

# Ícone.
if [ -e "$ICON_PATH" ]; then
    rm -f "$ICON_PATH"
    log "Ícone removido: $ICON_PATH"
fi

# Entrada de autostart (caso o usuário tenha habilitado iniciar com o sistema).
if [ -e "$AUTOSTART_PATH" ]; then
    rm -f "$AUTOSTART_PATH"
    log "Entrada de autostart removida: $AUTOSTART_PATH"
fi

# --- Configurações / cache ------------------------------------------------- #
if [ "$PURGE_CONFIG" -eq 1 ]; then
    rm -rf "$CONFIG_DIR"
    rm -rf "$CACHE_DIR"
    log "Configurações e cache removidos: $CONFIG_DIR, $CACHE_DIR"
else
    if [ -d "$CONFIG_DIR" ] || [ -d "$CACHE_DIR" ]; then
        log "Configurações/cache preservados em: $CONFIG_DIR, $CACHE_DIR"
        log "Rode novamente com --purge-config para removê-los."
    fi
fi

# --- Atualização de caches (best-effort) ----------------------------------- #
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA_HOME/applications" >/dev/null 2>&1 || true
fi

printf '\n[uninstall] BackSeatAI desinstalado com sucesso.\n'
