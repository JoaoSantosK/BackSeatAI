from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

from core.theme import (
    DEFAULT_PRIMARY_COLOR,
    DEFAULT_SECONDARY_COLOR,
    DEFAULT_UI_MODE,
    VALID_UI_MODES,
    normalize_hex_color,
)
from core.geometry import validate_custom_position
from skills.routines import normalize_routines


def get_app_dir() -> str:
    """Retorna o diretorio da app, compatível com execução normal e executável congelado (PyInstaller)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return str(Path(__file__).resolve().parent.parent)


def resource_path(relative_path: str) -> str:
    """Caminho absoluto para um recurso somente-leitura (ícones, modelos ONNX...).

    Compatível com execução normal (``python main.py``) e com o executável
    empacotado pelo PyInstaller: quando congelado, os recursos embarcados são
    extraídos para ``sys._MEIPASS``; em desenvolvimento usamos a raiz do projeto.
    Nunca use este caminho para gravar arquivos (em ``_MEIPASS`` ele é temporário).
    """
    base_path = getattr(sys, "_MEIPASS", None)
    if not base_path:
        base_path = str(Path(__file__).resolve().parent.parent)
    return os.path.join(str(base_path), relative_path)


def get_config_dir() -> str:
    """Diretório gravável e persistente para ``config.json`` e afins.

    Em desenvolvimento mantém a raiz do projeto (compatível com o ``config.json``
    já existente). Em modo congelado escolhe um local persistente e jamais cai em
    ``sys._MEIPASS`` (que é uma pasta temporária):
      - Windows: ``%APPDATA%/BackseatAI`` (nunca ao lado do ``.exe``), garantindo
        isolamento por usuário e evitando vazar chaves ao zipar a pasta ``dist/``.
      - Linux/outros: ``~/.config/backseatai``.
    """
    if not getattr(sys, "frozen", False):
        return str(Path(__file__).resolve().parent.parent)
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return str(Path(appdata) / "BackseatAI")
    return str(Path.home() / ".config" / "backseatai")


def default_notes_path() -> str:
    """Caminho padrão do arquivo de notas, resolvido em tempo de execução.

    Deve ser usado apenas quando ``notes_path`` estiver vazio; nunca é gravado
    no ``DEFAULT_CONFIG`` para não persistir caminhos absolutos de uma máquina.
    """
    return str(Path.home() / "Documents" / "BackseatAI_Notas.md")


def get_persistent_config_path() -> str:
    """Caminho de ``config.json`` garantidamente gravável (nunca dentro de ``_MEIPASS``)."""
    config_dir = Path(get_config_dir())
    config_dir.mkdir(parents=True, exist_ok=True)
    return str(config_dir / "config.json")


#: Quantidade de slots customizáveis de cor por seção (primária/secundária).
#: Fonte ÚNICA de verdade compartilhada por ``DEFAULT_CONFIG``, a normalização
#: de ``load()`` e a UI (``ui/settings_dialog.py``), eliminando números mágicos.
CUSTOM_COLOR_SLOTS_COUNT = 8


DEFAULT_CONFIG: Dict[str, Any] = {
    "assistant_name": "BackseatAI",
    "custom_icon_path": "",
    "wake_word": "hey jarvis",
    "island_position": "top_center",
    "island_top_margin": 14,
    "island_edge_margin": 14,
    # Posição livre persistida por arraste (botão direito). None = o preset
    # `island_position` manda. Quando preenchida, é um dict validado:
    # {"x": int, "y": int, "orientation": "horizontal"|"vertical",
    #  "dock_edge": "top"|"bottom"|"left"|"right"|None}.
    "island_custom_position": None,
    # Formato visual da barra: "island" (ilha flutuante) ou "drip" (gota/notch).
    "ui_mode": "island",
    # Cores do tema (validadas no load; sempre #RRGGBB maiúsculo).
    "island_color_primary": "#09090B",
    "island_color_secondary": "#FFFFFF",
    # Slots de cores customizadas (``CUSTOM_COLOR_SLOTS_COUNT`` combinações
    # salvas pelo usuário) para as cores primária e secundária. Sempre uma lista
    # desse tamanho exato, onde cada item é um ``#RRGGBB`` válido ou ``None``
    # (slot vazio). Retrocompatível com o ``config.json`` da v1.3.0 (chaves
    # ausentes caem nos defaults; listas menores completam com ``None``).
    "custom_primary_colors": [None] * CUSTOM_COLOR_SLOTS_COUNT,
    "custom_secondary_colors": [None] * CUSTOM_COLOR_SLOTS_COUNT,
    "sidebar_position": "right",
    "activation_chime_enabled": True,
    "activation_chime_volume": 0.20,
    "always_on_top": True,
    "stealth_mode": False,
    "autostart": False,
    "auto_check_updates": True,
    "skipped_update_version": None,
    # Anti-loop do auto-update. ``pending_update`` é gravado de forma SÍNCRONA
    # antes de o app encerrar para o Setup e consumido no boot seguinte: se a
    # versão em execução não mudou depois de tentar a mesma versão-alvo, o
    # popup automático é suspenso e a UI mostra erro acionável com o resumo do
    # log do Inno. Formato (ou ``None``):
    # {"target": "1.3.2", "from_version": "1.3.1", "ts": 1767...,
    #  "installer": "C:\\...\\BackSeatAI-Setup-1.3.2.exe",
    #  "log_path": "C:\\...\\installer-update.log", "notified": False}
    "pending_update": None,
    # Nº de tentativas consecutivas de atualização para a mesma versão-alvo
    # (incrementado ao aplicar; zerado quando a versão atual alcança o alvo).
    "update_attempts": 0,
    "manual_listen_hotkey": "<ctrl>+<space>",
    "follow_up_enabled": False,
    "follow_up_seconds": 6,
    # Controle de energia (v1.4.0): confirmação por voz obrigatória, janela de
    # resposta e período de graça para fechar apps do usuário antes do SO.
    "power_confirm_timeout_seconds": 10,
    "power_app_grace_seconds": 4,
    "power_close_terminal_apps": False,
    # Fecha também apps de bandeja (sem janela mapeada) por allowlist estrita,
    # sempre com SIGTERM (Linux) / WM_CLOSE nas janelas do PID (Windows).
    "power_close_tray_apps": True,
    "tts_profile": "male_natural",
    "tts_voice": "pt-BR-AntonioNeural",
    "tts_voice_en": "en-US-AndrewNeural",
    # Ritmo da fala (edge-tts). +15% deixa a resposta perceptivelmente mais ágil
    # mantendo boa inteligibilidade em PT-BR (configurável na UI de Configurações).
    "tts_rate": "+15%",
    "gemini_api_key": "",
    "gemini_model": "gemini-3.5-flash-lite",
    "gemini_fallback_models": [],
    "use_multimodal_audio": True,
    "enable_noise_reduction": True,
    "mic_sensitivity": 1.0,
    "groq_api_key": "",
    "groq_whisper_model": "whisper-large-v3-turbo",
    "stt_provider": "auto",
    "stt_auto_language": False,
    "deepgram_api_key": "",
    "wake_word_aliases": [],
    "wake_word_engine": "openwakeword",
    "oww_builtin_model": "hey_jarvis",
    "oww_custom_model_path": "",
    "oww_threshold": 0.35,
    "vad_threshold": 0.30,
    # Silêncio necessário (s) para confirmar o fim da fala. Reduzido de 1.15s
    # para 0.6s: maior ganho de latência sem cortar comandos (o pre-roll de
    # 450 ms e a cauda de 250 ms preservam o começo/fim da fala).
    "vad_silence_seconds": 0.6,
    # Interrupção (barge-in): durante o raciocínio/TTS o microfone continua
    # ativo apenas para detectar stop-words diretas e a wake word.
    "barge_in_enabled": True,
    "stop_words": ["pare", "para", "chega", "cancela", "cancele"],
    "input_device_index": None,
    "notes_path": "",
    "vosk_model_path": "models/vosk-model-small-pt-0.3",
    "spotify": {
        "client_id": "",
        "client_secret": "",
        "redirect_uri": "http://127.0.0.1:8888/callback",
    },
    "apps": {
        "vscode": "",
        "intellij": "",
        "pycharm": "",
        "dbeaver": "",
        "pgadmin": "",
        "firefox": "",
        "chrome": "",
        "spotify": "",
        "discord": "",
    },
    # Overrides opcionais de jogos/launchers: {"hollow knight silksong": "steam://rungameid/1030300"}
    # têm prioridade sobre a descoberta automática (Steam/Epic/Heroic/Lutris/Riot...).
    "games": {},
    "workspaces": {},
    # Rotinas (v1.4.0, schema v2): lista 100% do usuário, criada na aba Rotinas.
    # Formato: {"Estudo": {"apps": ["firefox", "vscode"], "tabs": ["netflix"]}}
    # — máx. 8 apps e 6 abas por rotina (ver ``skills/routines.py``). Começa
    # VAZIA de propósito: nenhuma rotina pré-feita é herdada, e ``load()``
    # descarta as rotinas legadas (lista de passos) de configs antigos.
    "routines": {},
}


class ConfigManager:
    def __init__(self, config_path: str | None = None):
        self.config_path = config_path or get_persistent_config_path()
        self._config: Dict[str, Any] = {}
        self.load()

    def load(self) -> Dict[str, Any]:
        """Carrega config.json fazendo deep-merge com DEFAULT_CONFIG."""
        base = json.loads(json.dumps(DEFAULT_CONFIG))
        user_cfg: Dict[str, Any] = {}
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    user_cfg = json.load(f)
                if isinstance(user_cfg, dict):
                    self._config = self._deep_merge(base, user_cfg)
                else:
                    self._config = base
                    user_cfg = {}
            except (json.JSONDecodeError, OSError):
                self._config = base
        else:
            self._config = base
        # Migra preferências antigas sem sobrescrever uma âncora já escolhida.
        if "island_position" not in user_cfg and "sidebar_position" in user_cfg:
            old_position = self._config.get("sidebar_position", "right")
            self._config["island_position"] = {"left": "middle_left", "right": "middle_right"}.get(old_position, old_position)
        if self._config.get("island_position") not in {
            "top_left", "top_center", "top_right", "middle_left", "middle_right", "bottom_left", "bottom_right"
        }:
            self._config["island_position"] = "top_center"
        # Posição livre persistida por arraste: valida e cai com segurança para
        # None (preset) quando corrompida/incompatível com a v1.2.0.
        self._config["island_custom_position"] = validate_custom_position(
            self._config.get("island_custom_position")
        )
        # Rotinas (v1.4.0, schema v2): normaliza SEMPRE em memória — descarta
        # rotinas legadas (valores em lista de passos), limita a 8 apps / 6 abas
        # e remove entradas vazias. Nunca grava em disco aqui: o arquivo é
        # limpo no próximo ``save()`` (ex.: ao salvar Configurações).
        self._config["routines"] = normalize_routines(self._config.get("routines"))
        # Formato visual: apenas "island" ou "drip"; qualquer outro valor cai
        # para "island" (retrocompatível com config.json da v1.2.0).
        if self._config.get("ui_mode") not in VALID_UI_MODES:
            self._config["ui_mode"] = DEFAULT_UI_MODE
        # Cores do tema: normaliza #HEX inválido para os defaults, para que um
        # config.json editado à mão jamais corrompa a QSS da ilha.
        self._config["island_color_primary"] = normalize_hex_color(
            self._config.get("island_color_primary", DEFAULT_PRIMARY_COLOR),
            fallback=DEFAULT_PRIMARY_COLOR,
        )
        self._config["island_color_secondary"] = normalize_hex_color(
            self._config.get("island_color_secondary", DEFAULT_SECONDARY_COLOR),
            fallback=DEFAULT_SECONDARY_COLOR,
        )
        # Slots customizados (``CUSTOM_COLOR_SLOTS_COUNT`` por seção): normaliza
        # para sempre uma lista desse tamanho, onde cada item é ``#RRGGBB`` válido
        # ou ``None``. Tolerante a config.json ausente/corrompido da v1.3.0.
        for slots_key in ("custom_primary_colors", "custom_secondary_colors"):
            self._config[slots_key] = self._normalize_custom_color_slots(
                self._config.get(slots_key)
            )
        # Normaliza o atalho de escuta manual (ignora combinacoes invalidas
        # como apenas modificadores e grava a forma canonica).
        try:
            from core.hotkey_utils import normalize_hotkey_string
            raw_hotkey = self._config.get("manual_listen_hotkey", "<ctrl>+<space>")
            self._config["manual_listen_hotkey"] = normalize_hotkey_string(raw_hotkey)
        except Exception:
            self._config.setdefault("manual_listen_hotkey", "<ctrl>+<space>")
        return self._config

    @staticmethod
    def _normalize_custom_color_slots(value: Any) -> list:
        """Normaliza os slots customizados para ``[#RRGGBB|None]`` com 8 itens.

        Aceita qualquer entrada (lista, menor/maior que ``CUSTOM_COLOR_SLOTS_COUNT``,
        com itens inválidos, ``None`` ou tipo errado) e devolve SEMPRE uma lista
        NOVA de exatamente ``CUSTOM_COLOR_SLOTS_COUNT`` posições, onde cada item é
        um ``#RRGGBB`` canônico (via :func:`normalize_hex_color`) ou ``None`` para
        slot vazio/inválido. Listas parciais preservam os valores existentes nas
        primeiras posições e completam com ``None``; listas maiores são truncadas.
        Nunca muta ``value`` nem o ``DEFAULT_CONFIG``.
        """
        raw = value if isinstance(value, list) else []
        slots: list = []
        for index in range(CUSTOM_COLOR_SLOTS_COUNT):
            item = raw[index] if index < len(raw) else None
            slots.append(normalize_hex_color(item) if item else None)
        return slots

    @staticmethod
    def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        result: Dict[str, Any] = dict(base)
        for key, value in override.items():
            if (
                key in result
                and isinstance(result[key], dict)
                and isinstance(value, dict)
            ):
                result[key] = ConfigManager._deep_merge(result[key], value)
            else:
                result[key] = value
        return result

    def save(self) -> None:
        """Salva a configuracao atual em config.json (UTF-8, formatado)."""
        directory = os.path.dirname(self.config_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self._config, f, indent=2, ensure_ascii=False)

    def get(self, key: str, default: Any = None) -> Any:
        return self._config.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._config[key] = value

    def resolve_notes_path(self) -> str:
        """Caminho efetivo do arquivo de notas.

        Se o usuário não configurou um caminho (string vazia), resolve para o
        padrão da máquina em tempo de execução, sem persistir caminho absoluto.
        """
        value = str(self.get("notes_path", "") or "").strip()
        return value or default_notes_path()

    def key_is_set(self, key: str) -> bool:
        """Indica se um campo de chave/segredo possui valor não vazio em memória."""
        return bool(str(self.get(key, "") or "").strip())

    def clear_api_keys(self) -> None:
        """Zera em memória todas as chaves de API e credenciais sensíveis.

        Não grava no disco por si só; use :meth:`save` (ou o fluxo de salvar do
        diálogo) em seguida. Mantém as chaves Spotify aninhadas em ``""``.
        """
        for key in ("gemini_api_key", "groq_api_key", "deepgram_api_key"):
            self._config[key] = ""
        spotify = self._config.get("spotify")
        if not isinstance(spotify, dict):
            spotify = {}
            self._config["spotify"] = spotify
        spotify["client_id"] = ""
        spotify["client_secret"] = ""

    def resolve_vosk_model_path(self) -> str:
        """Resolve o caminho do modelo Vosk, priorizando o diretorio da app."""
        rel = self.get("vosk_model_path", "models/vosk-model-small-pt-0.3")
        p = Path(rel)
        if p.is_absolute():
            return str(p)
        # Procura primeiro ao lado do executável/projeto e depois entre os
        # recursos empacotados (_MEIPASS), cobrindo dev e build PyInstaller.
        for candidate in (Path(get_app_dir()) / rel, Path(resource_path(rel))):
            if candidate.exists():
                return str(candidate)
        return rel