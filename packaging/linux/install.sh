#!/usr/bin/env bash
# Instalador Linux do BackSeatAI — 100% no espaço do usuário, SEM sudo/root.
#
# Extraia o tarball oficial e rode este script de dentro da pasta extraída:
#
#   tar -xzf BackSeatAI-Linux-x86_64.tar.gz
#   cd BackseatAI
#   ./install.sh
#
# O que é instalado (tudo dentro de $HOME):
#   - Bundle (PyInstaller --onedir): ${XDG_DATA_HOME:-$HOME/.local/share}/BackSeatAI/app
#   - Ícone 256x256:                 ${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/256x256/apps/backseatai.png
#   - Atalho de menu:                ${XDG_DATA_HOME:-$HOME/.local/share}/applications/backseatai.desktop
#   - Comando no terminal:           $HOME/.local/bin/backseatai -> <install_dir>/BackseatAI
#
# Configurações, chaves, logs e cache de TTS vivem FORA do bundle
# (~/.config/backseatai / ~/.cache/backseatai), então sobrevivem a atualizações.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

APP_BINARY_NAME="BackseatAI"
APP_DIR_NAME="BackSeatAI"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN_HOME="${XDG_BIN_HOME:-$HOME/.local/bin}"

APP_ROOT="$DATA_HOME/$APP_DIR_NAME"
INSTALL_DIR="$APP_ROOT/app"
ICON_DIR="$DATA_HOME/icons/hicolor/256x256/apps"
ICON_PATH="$ICON_DIR/backseatai.png"
DESKTOP_DIR="$DATA_HOME/applications"
DESKTOP_PATH="$DESKTOP_DIR/backseatai.desktop"

log() { printf '[install] %s\n' "$*"; }
fail() { printf '[install] ERRO: %s\n' "$*" >&2; exit 1; }

# --- 1. Validações de entrada ---------------------------------------------- #
if [ ! -f "$SCRIPT_DIR/$APP_BINARY_NAME" ]; then
    fail "binário '$APP_BINARY_NAME' não encontrado em '$SCRIPT_DIR'. Execute o script de dentro da pasta extraída do .tar.gz."
fi
# Garante o bit executável (o tar preserva, mas nunca custa ter certeza).
chmod +x "$SCRIPT_DIR/$APP_BINARY_NAME" 2>/dev/null || true
if [ ! -x "$SCRIPT_DIR/$APP_BINARY_NAME" ]; then
    fail "binário '$SCRIPT_DIR/$APP_BINARY_NAME' não é executável."
fi

# --- 2. Bundle: troca atômica (install_dir -> backup -> staging -> install) - #
mkdir -p "$APP_ROOT"
STAGING_DIR="$APP_ROOT/.app.staging.$$"
BACKUP_DIR="$APP_ROOT/.app.backup.$$"
rm -rf "$STAGING_DIR" "$BACKUP_DIR"
mkdir -p "$STAGING_DIR"

log "Copiando bundle para área de staging..."
cp -a "$SCRIPT_DIR/." "$STAGING_DIR/"

log "Aplicando troca atômica do bundle..."
if [ -e "$INSTALL_DIR" ]; then
    mv "$INSTALL_DIR" "$BACKUP_DIR"
fi
if mv "$STAGING_DIR" "$INSTALL_DIR"; then
    rm -rf "$BACKUP_DIR"
else
    # Rollback: restaura a instalação anterior e limpa o staging parcial.
    rm -rf "$INSTALL_DIR"
    if [ -d "$BACKUP_DIR" ]; then
        mv "$BACKUP_DIR" "$INSTALL_DIR"
    fi
    fail "falha ao mover o bundle; instalação anterior restaurada."
fi

BINARY_PATH="$INSTALL_DIR/$APP_BINARY_NAME"
chmod +x "$BINARY_PATH" 2>/dev/null || true
log "Bundle instalado em: $INSTALL_DIR"

# --- 3. Ícone -------------------------------------------------------------- #
mkdir -p "$ICON_DIR"
if [ -f "$SCRIPT_DIR/backseat-icon.png" ]; then
    cp -f "$SCRIPT_DIR/backseat-icon.png" "$ICON_PATH"
    log "Ícone instalado em: $ICON_PATH"
else
    log "Aviso: 'backseat-icon.png' não encontrado no pacote; o atalho usará o ícone padrão."
fi

# --- 4. Atalho de menu (.desktop) ------------------------------------------ #
mkdir -p "$DESKTOP_DIR"
cat > "$DESKTOP_PATH" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=BackseatAI
Comment=Assistente pessoal por voz
Exec="$BINARY_PATH"
Icon=backseatai
Terminal=false
StartupNotify=true
Categories=Utility;AudioVideo;
EOF
chmod 644 "$DESKTOP_PATH"
log "Atalho instalado em: $DESKTOP_PATH"

# --- 5. Comando no terminal (symlink) -------------------------------------- #
mkdir -p "$BIN_HOME"
ln -sfn "$BINARY_PATH" "$BIN_HOME/backseatai"
log "Comando instalado em: $BIN_HOME/backseatai"

# --- 6. Atualização de caches (best-effort, nunca falha) ------------------- #
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [ -d "$DATA_HOME/icons/hicolor" ]; then
    gtk-update-icon-cache -q -t -f "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
fi

cat <<EOF

[install] BackSeatAI instalado com sucesso.
  Binário: $BINARY_PATH
  Atalho : $DESKTOP_PATH
  Comando: $BIN_HOME/backseatai

Nenhum privilégio de administrador (sudo) foi necessário.
Se '$BIN_HOME' não estiver no seu PATH, adicione-o para usar o comando 'backseatai'.
EOF
