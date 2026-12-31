from __future__ import annotations

import json
import re
from pathlib import Path

import sounddevice as sd
from typing import Optional

import threading

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QColor, QFont, QKeyEvent, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QButtonGroup,
    QComboBox,
    QDoubleSpinBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

# Corrigir import invalido acima (HBoxLayout nao existe no Qt)
from PySide6.QtWidgets import QHBoxLayout  # noqa: E402  (reimport correto)

from core.hotkey_utils import (
    format_hotkey_string_as_label,
    is_modifier_only_event,
    is_single_key_hotkey,
    normalize_hotkey_string,
    qkeyevent_to_pynput_hotkey,
)
from ui.tray import load_assistant_icon
from ui.routine_dialog import RoutineEditorDialog
from audio.audio_engine import VOICE_PRESETS
from core.config_manager import CUSTOM_COLOR_SLOTS_COUNT
from core.version import __version__ as APP_VERSION
from core.theme import (
    COLOR_PRESETS,
    DEFAULT_PRIMARY_COLOR,
    DEFAULT_SECONDARY_COLOR,
    DEFAULT_UI_MODE,
    SETTINGS_DIALOG_QSS,
    VALID_UI_MODES,
    normalize_hex_color,
)
from skills.routines import normalize_routines


class HotkeyCaptureEdit(QLineEdit):
    """Campo somente-leitura que captura uma tecla/combo em modo de gravacao.

    Fluxo: :meth:`start_recording` -> usuário pressiona uma tecla ou combo ->
    ``hotkey_recorded`` (string pynput) e o modo de gravacao encerra. ``Esc`` ou
    perda de foco cancelam sem alterar (``canceled``). Modificadores sozinhos
    (Ctrl/Alt/Shift) sao ignorados para nao fechar a gravacao por engano.
    """

    hotkey_recorded = Signal(str)
    recording_changed = Signal(bool)
    canceled = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self._recording = False

    def is_recording(self) -> bool:
        return self._recording

    def start_recording(self) -> None:
        self._recording = True
        self.recording_changed.emit(True)

    def stop_recording(self) -> None:
        if self._recording:
            self._recording = False
            self.recording_changed.emit(False)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 (API Qt)
        if not self._recording:
            super().keyPressEvent(event)
            return

        if event.key() == Qt.Key_Escape:
            self.stop_recording()
            self.canceled.emit()
            event.accept()
            return

        # Segurar apenas Ctrl/Alt/Shift (ou AltGr) nao deve gravar um atalho.
        if is_modifier_only_event(event):
            event.accept()
            return

        hotkey = qkeyevent_to_pynput_hotkey(event)
        if hotkey:
            self.stop_recording()
            self.hotkey_recorded.emit(hotkey)
        event.accept()

    def focusOutEvent(self, event) -> None:  # noqa: N802 (API Qt)
        if self._recording:
            self.stop_recording()
            self.canceled.emit()
        super().focusOutEvent(event)


class SettingsDialog(QDialog):
    """Diálogo de configurações com 4 abas (dark mode)."""

    save_finished = Signal(str)
    input_devices_loaded = Signal(object)
    position_changed = Signal()
    style_changed = Signal()
    test_voice_requested = Signal(str)
    hotkey_recording_started = Signal()
    hotkey_recording_finished = Signal()
    check_updates_requested = Signal()

    def __init__(self, config_manager, os_adapter, parent=None):
        super().__init__(parent)
        self.config = config_manager
        self.os = os_adapter
        # Enquanto True, o carregamento inicial não deve limpar a posição custom.
        self._loading = False
        self._hotkey_pending = normalize_hotkey_string(
            self.config.get("manual_listen_hotkey", "<ctrl>+<space>")
        )
        self._hotkey_recording_original = self._hotkey_pending
        # Índice do slot de cor customizada selecionado em cada seção.
        self._selected_custom_slot = {"primary": None, "secondary": None}
        # Baseline de rollback (Cancelar / Esc / botão X) da aba Estilo:
        # SEMPRE cópias NOVAS, nunca referências compartilhadas com ``config``.
        self._snapshot_originals()
        self._saved_device_index = self.config.get("input_device_index", None)
        self.save_finished.connect(self._finish_save)
        self.input_devices_loaded.connect(self._populate_input_devices)
        self.setWindowTitle("Configurações - BackseatAI")
        self.setMinimumSize(680, 560)
        self.setStyleSheet(SETTINGS_DIALOG_QSS)
        self._build_ui()
        self._load_into_ui()

    # ------------------------------------------------------------------ #
    # Baseline de rollback da aba Estilo
    # ------------------------------------------------------------------ #
    def _snapshot_originals(self) -> None:
        """Captura o baseline de rollback a partir do ``config`` ATUAL.

        Todo valor é uma cópia NOVA (``list(...)`` / ``dict(...)``), jamais uma
        referência ao que está dentro de ``config``: sem isso o rollback de
        ``reject()`` compartilharia a mesma lista e o Cancelar viraria no-op.

        Deve ser chamado no ``__init__``, ao final de ``_on_save()`` (o estado
        recém-salvo vira a nova linha de base) e em ``reload_from_config()``.
        """
        self._original_island_position = self.config.get(
            "island_position", self.config.get("sidebar_position", "top_center")
        )
        self._original_sidebar_position = self.config.get(
            "sidebar_position", self._original_island_position
        )
        self._original_island_margin = int(self.config.get("island_top_margin", 14))
        ui_mode = self.config.get("ui_mode", DEFAULT_UI_MODE)
        self._original_ui_mode = ui_mode if ui_mode in VALID_UI_MODES else DEFAULT_UI_MODE
        self._original_primary_color = normalize_hex_color(
            self.config.get("island_color_primary", DEFAULT_PRIMARY_COLOR), fallback=DEFAULT_PRIMARY_COLOR
        )
        self._original_secondary_color = normalize_hex_color(
            self.config.get("island_color_secondary", DEFAULT_SECONDARY_COLOR), fallback=DEFAULT_SECONDARY_COLOR
        )
        # Posição livre (arraste) anterior: preservada no Cancelar (rollback).
        custom_position = self.config.get("island_custom_position")
        self._original_custom_position = (
            dict(custom_position) if isinstance(custom_position, dict) else None
        )
        # Slots de cores customizadas (``CUSTOM_COLOR_SLOTS_COUNT`` por seção):
        # ``_custom_slots`` já devolve uma lista nova e normalizada.
        self._original_custom_primary = self._custom_slots("primary")
        self._original_custom_secondary = self._custom_slots("secondary")

    # ------------------------------------------------------------------ #
    # Construcao da UI
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs)

        self._tab_geral = QScrollArea()
        self._tab_geral.setWidgetResizable(True)
        self._tab_geral.setFrameShape(QScrollArea.Shape.NoFrame)
        self._geral_content = QWidget()
        self._tab_geral.setWidget(self._geral_content)
        self._tab_estilo = QScrollArea()
        self._tab_estilo.setWidgetResizable(True)
        self._tab_estilo.setFrameShape(QScrollArea.Shape.NoFrame)
        self._estilo_content = QWidget()
        self._tab_estilo.setWidget(self._estilo_content)
        self._tab_apis = QWidget()
        self._tab_apps = QWidget()
        self._tab_rotinas = QWidget()

        self._tabs.addTab(self._tab_geral, "Geral")
        self._tabs.addTab(self._tab_estilo, "Estilo")
        self._tabs.addTab(self._tab_apis, "APIs")
        self._tabs.addTab(self._tab_apps, "Apps & Projetos")
        self._tabs.addTab(self._tab_rotinas, "Rotinas")

        self._build_geral()
        self._build_estilo()
        self._build_apis()
        self._build_apps()
        self._build_rotinas()

        botoes = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        save_button = botoes.button(QDialogButtonBox.Save)
        if save_button is not None:
            save_button.setStyleSheet("QPushButton { background:#FFFFFF; color:#09090B; border:1px solid #FFFFFF; border-radius:5px; padding:6px 14px; font-weight:600; } QPushButton:hover { background:#FFFFFF; color:#09090B; border-color:#FFFFFF; }")
        # Enter/Return no campo #HEX NUNCA deve acionar o botão padrão (que
        # fecharia o diálogo): desliga autoDefault/default em todos os botões.
        for _button in botoes.buttons():
            _button.setAutoDefault(False)
            _button.setDefault(False)
        botoes.accepted.connect(self._on_save)
        botoes.rejected.connect(self.reject)
        layout.addWidget(botoes)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (API Qt)
        """Consome Enter/Return no ``#HEX`` para confirmar a cor sem fechar a janela.

        Necessário porque o ``QDialog`` trata Return/Enter como "acionar o botão
        padrão" (fechar/salvar). Aqui a tecla é consumida e delegada a
        ``_confirm_color`` (que preenche/atualiza o slot selecionado se aplicável).
        """
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if obj is getattr(self, "edt_primary_color", None):
                self._confirm_color("primary")
                return True
            if obj is getattr(self, "edt_secondary_color", None):
                self._confirm_color("secondary")
                return True
        return super().eventFilter(obj, event)

    def _build_geral(self) -> None:
        v = QVBoxLayout(self._geral_content)

        grp = QGroupBox("Identidade do Assistente")
        f = QFormLayout(grp)
        self._configure_form(f)

        self.edt_name = QLineEdit()
        f.addRow("Nome do assistente:", self.edt_name)

        self.edt_icon = QLineEdit()
        self.edt_icon.setPlaceholderText("Caminho para .png, .ico, .svg ou .jpg")
        self.lbl_icon_prev = QLabel()
        self.lbl_icon_prev.setFixedSize(24, 24)
        self.lbl_icon_prev.setStyleSheet("border: 1px solid #333333; border-radius: 4px;")
        icon_row = self._create_file_picker_row(self.edt_icon, self._choose_icon, self._reset_icon, clear_text="Padrão")
        icon_row.layout().addWidget(self.lbl_icon_prev)
        f.addRow("Ícone personalizado:", icon_row)

        self.edt_voice = QLineEdit()
        self.edt_voice.setReadOnly(True)
        self.edt_voice.setToolTip("A voz é definida pelo perfil selecionado acima.")
        self.combo_voice_profile = QComboBox()
        for profile_id, preset in VOICE_PRESETS.items():
            self.combo_voice_profile.addItem(preset["label"], profile_id)
        self.btn_test_voice = QPushButton("Testar Voz")
        self.btn_test_voice.clicked.connect(self._test_selected_voice)
        voice_profile_row = QWidget()
        voice_profile_layout = QHBoxLayout(voice_profile_row)
        voice_profile_layout.setContentsMargins(0, 0, 0, 0)
        voice_profile_layout.addWidget(self.combo_voice_profile, 1)
        voice_profile_layout.addWidget(self.btn_test_voice)
        f.addRow("Perfil de voz (prioritário):", voice_profile_row)
        f.addRow("Voz neural selecionada:", self.edt_voice)
        self.combo_voice_profile.currentIndexChanged.connect(self._sync_voice_profile)
        self.edt_voice_en = QLineEdit()
        f.addRow("Voz neural (edge-tts Inglês):", self.edt_voice_en)
        self.spin_tts_rate = QSpinBox()
        self.spin_tts_rate.setRange(-10, 30)
        self.spin_tts_rate.setSingleStep(5)
        self.spin_tts_rate.setSuffix("%")
        self.spin_tts_rate.setToolTip(
            "Ritmo da fala (edge-tts). +15% soa mais ágil; -10% mais pausado. "
            "Alterar limpa o cache de voz e reaquece as frases fixas."
        )
        self.spin_tts_rate.valueChanged.connect(self._update_tts_rate_prefix)
        self._update_tts_rate_prefix(0)
        f.addRow("Velocidade da fala:", self.spin_tts_rate)

        voice_mode = QGroupBox("Wake Word e sensibilidade de voz")
        vf = QFormLayout(voice_mode)
        self._configure_form(vf)
        self._wake_form = vf
        self._wake_container = voice_mode
        self.combo_wake_engine = QComboBox()
        self.combo_wake_engine.addItem("Palavra Personalizada — Vosk Gramática", "vosk_grammar")
        self.combo_wake_engine.addItem("Modelo Neural ONNX — openWakeWord", "openwakeword")
        vf.addRow("Motor de Wake Word:", self.combo_wake_engine)

        self.edt_wake = QLineEdit()
        self.edt_wake.setPlaceholderText("Ex: jarvis, computador, ohana")
        self.lbl_vosk_word = QLabel("Palavra de Ativação:")
        vf.addRow(self.lbl_vosk_word, self.edt_wake)
        self.lbl_wake_help = QLabel()
        self.lbl_wake_help.setWordWrap(True)
        self.lbl_wake_help.setStyleSheet("color: #A1A1AA; font-size: 11px;")
        vf.addRow(self.lbl_wake_help)

        self.combo_oww_model = QComboBox()
        self.combo_oww_model.addItems(["hey_jarvis", "alexa", "hey_mycroft", "hey_rhasspy"])
        self.lbl_oww_model = QLabel("Modelo pronto openWakeWord:")
        vf.addRow(self.lbl_oww_model, self.combo_oww_model)
        self.edt_oww_custom = QLineEdit()
        self.edt_oww_custom.setPlaceholderText("Arquivo .onnx opcional")
        self.lbl_oww_custom = QLabel("Modelo personalizado (.onnx):")
        self.oww_picker = self._create_file_picker_row(self.edt_oww_custom, self._choose_oww_model, self.edt_oww_custom.clear)
        vf.addRow(self.lbl_oww_custom, self.oww_picker)
        self.spin_oww_threshold = QDoubleSpinBox()
        self.spin_oww_threshold.setRange(0.20, 0.90)
        self.spin_oww_threshold.setSingleStep(0.05)
        self.spin_oww_threshold.setValue(0.50)
        self.lbl_oww_threshold = QLabel("Sensibilidade openWakeWord:")
        vf.addRow(self.lbl_oww_threshold, self.spin_oww_threshold)
        self.spin_vad_threshold = QDoubleSpinBox()
        self.spin_vad_threshold.setRange(0.15, 0.85)
        self.spin_vad_threshold.setSingleStep(0.05)
        self.spin_vad_threshold.setToolTip("Menor = mais sensível à voz baixa; maior = ignora mais ruído")
        vf.addRow("Limiar do Silero VAD:", self.spin_vad_threshold)
        self.spin_vad_silence = QDoubleSpinBox()
        self.spin_vad_silence.setRange(0.40, 2.00)
        self.spin_vad_silence.setSingleStep(0.05)
        self.spin_vad_silence.setValue(0.70)
        self.spin_vad_silence.setToolTip(
            "Menor = resposta mais rápida após a fala (menos silêncio de espera); "
            "maior = não corta quem pausa no meio da frase."
        )
        vf.addRow("Silêncio pós-fala VAD (s):", self.spin_vad_silence)
        self.spin_mic_sensitivity = QDoubleSpinBox()
        self.spin_mic_sensitivity.setRange(0.4, 2.5)
        self.spin_mic_sensitivity.setSingleStep(0.1)
        self.spin_mic_sensitivity.setToolTip("Valores menores aumentam a sensibilidade para voz baixa")
        vf.addRow("Sensibilidade do microfone:", self.spin_mic_sensitivity)
        self.combo_input_device = QComboBox()
        self.combo_input_device.addItem("Padrão do sistema", None)
        vf.addRow("Microfone de entrada:", self.combo_input_device)
        threading.Thread(target=self._load_input_devices, daemon=True, name="BackseatInputDevices").start()
        v.addWidget(voice_mode)

        self.edt_notes = QLineEdit()
        notes_row = self._create_file_picker_row(self.edt_notes, self._choose_notes, self.edt_notes.clear,
                                                 clear_text="Limpar", browse_text="Selecionar...")
        f.addRow("Arquivo de notas (.md):", notes_row)

        v.addWidget(grp)

        # Opcoes
        grp2 = QGroupBox("Comportamento")
        f2 = QFormLayout(grp2)
        self._configure_form(f2)
        self.chk_ontop = QCheckBox("Always on Top")
        self.chk_stealth = QCheckBox("Modo Silencioso (Stealth)")
        self.chk_autostart = QCheckBox("Iniciar com o sistema")
        self.chk_activation_chime = QCheckBox("Som de confirmação ao ativar")
        self.chk_noise_reduction = QCheckBox("Redução de ruído de fundo (Noise Reduction)")
        self.chk_follow_up = QCheckBox("Permitir conversa contínua (follow-up)")
        self.chk_follow_up.setToolTip(
            "Quando ativado, o microfone reabre logo após a resposta para você continuar "
            "falando sem dizer a wake word. Desativado por padrão."
        )
        self.chk_barge_in = QCheckBox("Interromper a IA falando (stop-words / wake word)")
        self.chk_barge_in.setToolTip(
            "Enquanto a IA pensa ou fala, diga 'pare', 'chega' ou 'cancela' "
            "(ou a wake word) para cortar a resposta na hora. Ativado por padrão."
        )
        self.spin_chime_volume = QDoubleSpinBox()
        self.spin_chime_volume.setRange(0.05, 0.60)
        self.spin_chime_volume.setSingleStep(0.05)
        f2.addRow(self.chk_ontop)
        f2.addRow(self.chk_stealth)
        f2.addRow(self.chk_autostart)
        f2.addRow(self.chk_activation_chime)
        f2.addRow(self.chk_noise_reduction)
        f2.addRow(self.chk_follow_up)
        f2.addRow(self.chk_barge_in)
        f2.addRow("Volume do som de ativação:", self.spin_chime_volume)

        # --- Atalho de escuta manual (gravavel pelo usuario) ---
        self.edt_hotkey = HotkeyCaptureEdit()
        self.edt_hotkey.setMinimumHeight(32)
        self.edt_hotkey.setPlaceholderText("Clique em Alterar e pressione a tecla ou combinação")
        self.btn_change_hotkey = QPushButton("Alterar")
        self.btn_clear_hotkey = QPushButton("Desativar")
        for button in (self.btn_change_hotkey, self.btn_clear_hotkey):
            button.setFixedHeight(32)
            button.setCursor(Qt.PointingHandCursor)
        hotkey_row = QWidget()
        hotkey_layout = QHBoxLayout(hotkey_row)
        hotkey_layout.setContentsMargins(0, 0, 0, 0)
        hotkey_layout.setSpacing(8)
        hotkey_layout.addWidget(self.edt_hotkey, 1)
        hotkey_layout.addWidget(self.btn_change_hotkey, 0)
        hotkey_layout.addWidget(self.btn_clear_hotkey, 0)
        f2.addRow("Atalho de escuta manual:", hotkey_row)

        self.lbl_hotkey_warning = QLabel(
            "Aviso: uma tecla única sem modificador pode ativar a escuta "
            "enquanto você digita em outros aplicativos."
        )
        self.lbl_hotkey_warning.setWordWrap(True)
        self.lbl_hotkey_warning.setStyleSheet(
            "color: #F2C14E; font-size: 11px; padding-left: 2px;"
        )
        f2.addRow(self.lbl_hotkey_warning)

        v.addWidget(grp2)

        # --- Atualizações ---
        grp_upd = QGroupBox("Atualizações")
        f_upd = QFormLayout(grp_upd)
        self._configure_form(f_upd)
        self.lbl_version = QLabel(f"Versão atual: v{APP_VERSION}")
        f_upd.addRow(self.lbl_version)
        self.chk_auto_update = QCheckBox("Verificar atualizações automaticamente ao iniciar")
        f_upd.addRow(self.chk_auto_update)
        self.btn_check_updates = QPushButton("Verificar atualizações agora")
        self.btn_check_updates.setCursor(Qt.PointingHandCursor)
        self.btn_check_updates.clicked.connect(
            lambda checked=False: self.check_updates_requested.emit()
        )
        f_upd.addRow(self.btn_check_updates)
        self.lbl_update_status = QLabel("")
        self.lbl_update_status.setWordWrap(True)
        # Texto selecionável: o diagnóstico anti-loop cita caminhos de log e
        # mensagens do Inno Setup que o usuário precisa copiar para o suporte.
        self.lbl_update_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_update_status.setStyleSheet("color:#A1A1AA; font-size:11px;")
        f_upd.addRow(self.lbl_update_status)
        v.addWidget(grp_upd)

        v.addStretch()

        self.btn_change_hotkey.clicked.connect(self._on_change_hotkey)
        self.btn_clear_hotkey.clicked.connect(self._on_clear_hotkey)
        self.edt_hotkey.hotkey_recorded.connect(self._on_hotkey_recorded)
        self.edt_hotkey.recording_changed.connect(self._on_hotkey_recording_changed)
        self.edt_hotkey.canceled.connect(self._on_hotkey_canceled)
        self._refresh_hotkey_display()

        self.combo_wake_engine.currentIndexChanged.connect(self._toggle_wake_controls)
        self._toggle_wake_controls()

    def _build_estilo(self) -> None:
        """Aba Estilo: formato (Ilha/Gota), posição/margem e cores do tema."""
        v = QVBoxLayout(self._estilo_content)

        grp_mode = QGroupBox("Formato da Barra / Aparência")
        mv = QVBoxLayout(grp_mode)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        mode_row = QHBoxLayout()
        self.btn_mode_island = QPushButton("Ilha flutuante")
        self.btn_mode_drip = QPushButton("Gota / Notch")
        for button, mode in ((self.btn_mode_island, "island"), (self.btn_mode_drip, "drip")):
            button.setCheckable(True)
            button.setMinimumHeight(36)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda checked=False, m=mode: self._set_ui_mode(m))
            self._mode_group.addButton(button)
            mode_row.addWidget(button)
        mv.addLayout(mode_row)
        self.lbl_mode_help = QLabel()
        self.lbl_mode_help.setWordWrap(True)
        self.lbl_mode_help.setStyleSheet("color:#A1A1AA; font-size:11px;")
        mv.addWidget(self.lbl_mode_help)
        v.addWidget(grp_mode)

        grp_pos = QGroupBox("Posição na Tela")
        f = QFormLayout(grp_pos)
        self._configure_form(f)
        self.position_buttons = {}
        self._position_group = QButtonGroup(self)
        self._position_group.setExclusive(True)
        position_pad = QWidget()
        grid = QGridLayout(position_pad)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(4)
        positions = {
            (0, 0): ("top_left", "↖ Topo Esq"), (0, 1): ("top_center", "↑ Topo Centro"),
            (0, 2): ("top_right", "↗ Topo Dir"), (1, 0): ("middle_left", "← Esq Meio"),
            (1, 2): ("middle_right", "→ Dir Meio"), (2, 0): ("bottom_left", "↙ Esq Inf"),
            (2, 1): (None, "Área da barra fixa"), (2, 2): ("bottom_right", "↘ Dir Inf"),
        }
        for (row, col), (value, label) in positions.items():
            button = QPushButton(label)
            button.setMinimumHeight(32)
            if value is None:
                button.setEnabled(False)
                button.setStyleSheet("QPushButton:disabled { color:#6E6E7A; background:#16161A; border:1px dashed #2B2B33; }")
            else:
                button.setCheckable(True)
                button.clicked.connect(lambda checked=False, pos=value: self._set_pos(pos))
                self._position_group.addButton(button)
                self.position_buttons[value] = button
            grid.addWidget(button, row, col)
        f.addRow("Posição da ilha:", position_pad)
        self.spin_island_margin = QSpinBox()
        self.spin_island_margin.setRange(0, 120)
        self.spin_island_margin.valueChanged.connect(self._update_live_margin)
        f.addRow("Margem superior extra (px):", self.spin_island_margin)
        self.lbl_margin_note = QLabel(
            "A margem superior extra só se aplica ao modo Ilha (a Gota fica colada à borda da tela)."
        )
        self.lbl_margin_note.setWordWrap(True)
        self.lbl_margin_note.setStyleSheet("color:#A1A1AA; font-size:11px; padding-left:2px;")
        f.addRow(self.lbl_margin_note)
        self.lbl_drag_hint = QLabel(
            "Dica: segure o botão direito na barra para arrastar; clique rápido com o "
            "botão direito volta à posição padrão."
        )
        self.lbl_drag_hint.setWordWrap(True)
        self.lbl_drag_hint.setStyleSheet("color:#A1A1AA; font-size:11px; padding-left:2px;")
        f.addRow(self.lbl_drag_hint)
        v.addWidget(grp_pos)

        self._build_estilo_colors(v)

    def _build_estilo_colors(self, v: QVBoxLayout) -> None:
        """Bloco de cores (primária/secundária) + botão de restaurar padrão."""
        grp_primary = QGroupBox("Cor Primária (Fundo)")
        (self.primary_swatches, self.edt_primary_color,
         self.lbl_primary_preview, self.lbl_primary_warn) = self._build_color_selector(grp_primary, "primary")
        v.addWidget(grp_primary)

        grp_secondary = QGroupBox("Cor Secundária (Destaque)")
        (self.secondary_swatches, self.edt_secondary_color,
         self.lbl_secondary_preview, self.lbl_secondary_warn) = self._build_color_selector(grp_secondary, "secondary")
        v.addWidget(grp_secondary)

        self.btn_restore_style = QPushButton("Restaurar estilo padrão")
        self.btn_restore_style.setCursor(Qt.PointingHandCursor)
        self.btn_restore_style.setMinimumHeight(32)
        self.btn_restore_style.clicked.connect(self._restore_default_style)
        v.addWidget(self.btn_restore_style)
        v.addStretch()

    def _build_color_selector(self, group: QGroupBox, which: str):
        """Grade de swatches + campo #HEX + preview + 3 slots customizados.

        Os ``2 * CUSTOM_COLOR_SLOTS_COUNT`` bloquinhos (``CUSTOM_COLOR_SLOTS_COUNT``
        por seção: primária/secundária) ficam à direita do ``#HEX`` e do preview,
        no MESMO tamanho/raio dos presets (26x26, raio 6), organizados numa grade
        compacta 4 colunas x 2 linhas (``spacing=4``). O aviso ``warn`` vai numa
        linha própria ABAIXO, de modo que exibir/ocultar "HEX inválido" nunca
        empurra os bloquinhos lateralmente.
        """
        v = QVBoxLayout(group)
        swatch_container = QWidget()
        grid = QGridLayout(swatch_container)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(4)
        swatches = {}
        for index, (name, hex_value) in enumerate(COLOR_PRESETS):
            button = QPushButton()
            button.setFixedSize(26, 26)
            button.setToolTip(f"{name} ({hex_value})")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet(
                "QPushButton { background:%s; border:1px solid #454552; border-radius:6px; } "
                "QPushButton:checked { border:2px solid #FFFFFF; }" % hex_value
            )
            button.clicked.connect(
                lambda checked=False, h=hex_value, w=which: self._on_preset_clicked(w, h)
            )
            swatches[hex_value] = button
            grid.addWidget(button, index // 5, index % 5)

        row = QHBoxLayout()
        row.addWidget(swatch_container)
        line = QLineEdit()
        line.setPlaceholderText("#RRGGBB")
        line.setMaxLength(7)
        line.setFixedWidth(96)
        line.installEventFilter(self)
        line.textChanged.connect(lambda text, w=which: self._on_color_text(w, text))
        preview = QLabel()
        preview.setFixedSize(24, 24)
        preview.setStyleSheet("border:1px solid #454552; border-radius:4px; background:#000000;")
        row.addWidget(line)
        row.addWidget(preview)
        # Separador discreto + grade 4x2 de bloquinhos customizados à direita do
        # #HEX/preview (mesmo alinhamento; `warn` fica abaixo, em linha própria).
        row.addSpacing(10)
        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.VLine)
        separator.setFixedHeight(24)
        separator.setStyleSheet("color:#2B2B33;")
        row.addWidget(separator)
        row.addSpacing(6)
        slot_grid_widget = QWidget()
        slot_grid = QGridLayout(slot_grid_widget)
        slot_grid.setContentsMargins(0, 0, 0, 0)
        slot_grid.setSpacing(4)
        slot_buttons = []
        for index in range(CUSTOM_COLOR_SLOTS_COUNT):
            slot = QPushButton()
            slot.setFixedSize(26, 26)
            slot.setCheckable(True)
            slot.setCursor(Qt.PointingHandCursor)
            slot.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            slot.clicked.connect(
                lambda checked=False, w=which, i=index: self._on_slot_clicked(w, i)
            )
            slot.customContextMenuRequested.connect(
                lambda pos, w=which, i=index: self._clear_custom_slot(w, i)
            )
            slot_buttons.append(slot)
            # 8 bloquinhos em 2 linhas x 4 colunas.
            slot_grid.addWidget(slot, index // 4, index % 4)
        row.addWidget(slot_grid_widget)
        row.addStretch(1)
        v.addLayout(row)
        # Aviso em linha própria (abaixo): não desloca os bloquinhos ao aparecer.
        warn = QLabel("")
        warn.setStyleSheet("color:#EF4444; font-size:11px;")
        v.addWidget(warn)

        if which == "secondary":
            self.custom_secondary_slots = slot_buttons
        else:
            self.custom_primary_slots = slot_buttons
        for index, slot in enumerate(slot_buttons):
            self._style_custom_slot_button(slot, index, None)
        return swatches, line, preview, warn

    def _color_widgets(self, which: str):
        if which == "secondary":
            return self.secondary_swatches, self.edt_secondary_color, self.lbl_secondary_preview, self.lbl_secondary_warn
        return self.primary_swatches, self.edt_primary_color, self.lbl_primary_preview, self.lbl_primary_warn

    # ------------------------------------------------------------------ #
    # Slots de cores customizadas (``CUSTOM_COLOR_SLOTS_COUNT`` por seção)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _custom_slot_key(which: str) -> str:
        """Chave do ``config.json`` dos slots da seção (primária/secundária)."""
        return "custom_secondary_colors" if which == "secondary" else "custom_primary_colors"

    def _custom_slots(self, which: str) -> list:
        """Cópia normalizada (sempre ``CUSTOM_COLOR_SLOTS_COUNT`` itens) dos slots."""
        raw = self.config.get(
            self._custom_slot_key(which), [None] * CUSTOM_COLOR_SLOTS_COUNT
        )
        if not isinstance(raw, list):
            raw = []
        slots = []
        for index in range(CUSTOM_COLOR_SLOTS_COUNT):
            item = raw[index] if index < len(raw) else None
            slots.append(normalize_hex_color(item) if item else None)
        return slots

    def _store_custom_slots(self, which: str, slots) -> None:
        """Grava (em memória) os slots da seção como lista NOVA do tamanho canônico."""
        self.config.set(
            self._custom_slot_key(which), list(slots)[:CUSTOM_COLOR_SLOTS_COUNT]
        )

    def _custom_slot_buttons(self, which: str) -> list:
        if which == "secondary":
            return self.custom_secondary_slots
        return self.custom_primary_slots

    def _style_custom_slot_button(self, button: QPushButton, index: int, value) -> None:
        """Pinta o bloquinho: vazio (tracejado) x preenchido (cor sólida)."""
        if value:
            button.setStyleSheet(
                "QPushButton { background:%s; border:1px solid #454552; border-radius:6px; } "
                "QPushButton:checked { border:2px solid #FFFFFF; }" % value
            )
            button.setToolTip(
                f"Slot salvo {index + 1} ({value}) — clique para usar/editar; "
                "botão direito para limpar"
            )
        else:
            button.setStyleSheet(
                "QPushButton { background:#1E1E24; border:1px dashed #52525B; border-radius:6px; } "
                "QPushButton:checked { border:2px dashed #FFFFFF; }"
            )
            button.setToolTip(
                f"Slot salvo {index + 1} (vazio) — clique para selecionar e salvar um #HEX"
            )

    def _refresh_custom_slots(self, which: str) -> None:
        """Repinta os bloquinhos da seção (cor + ``:checked``) a partir da memória."""
        slots = self._custom_slots(which)
        selected = self._selected_custom_slot.get(which)
        for index, button in enumerate(self._custom_slot_buttons(which)):
            button.setChecked(index == selected)
            self._style_custom_slot_button(button, index, slots[index])

    def _uncheck_presets(self, which: str) -> None:
        """Desmarca os presets padrão da seção (o destaque passa a ser do slot)."""
        swatches = self._color_widgets(which)[0]
        for button in swatches.values():
            button.setChecked(False)

    def _select_custom_slot(self, which: str, index) -> None:
        """Marca (ou desmarca, com ``index=None``) o slot selecionado da seção."""
        self._selected_custom_slot[which] = index
        self._refresh_custom_slots(which)


    def _on_preset_clicked(self, which: str, hex_value: str) -> None:
        """Preset padrão: desmarca o slot customizado SEM sobrescrever o salvo."""
        self._selected_custom_slot[which] = None
        self._refresh_custom_slots(which)
        self._apply_color(which, hex_value)

    def _on_slot_clicked(self, which: str, index: int) -> None:
        """Seleciona o bloquinho; se preenchido, aplica a cor dele na barra."""
        value = self._custom_slots(which)[index]
        self._select_custom_slot(which, index)
        if value is None:
            return  # slot vazio: só seleciona, não muda a cor ativa
        self._apply_color(which, value)
        # Reforça o destaque do slot (um preset de mesma cor não deve 'roubar').
        self._refresh_custom_slots(which)
        self._uncheck_presets(which)

    def _clear_custom_slot(self, which: str, index: int) -> None:
        """Botão direito num bloquinho: limpa-o para ``None`` (sem fechar o diálogo)."""
        slots = self._custom_slots(which)
        slots[index] = None
        self._store_custom_slots(which, slots)
        if self._selected_custom_slot.get(which) == index:
            self._selected_custom_slot[which] = None
        self._refresh_custom_slots(which)

    def _update_selected_slot(self, which: str, index: int, value: str) -> None:
        """Atualiza em memória a cor do slot selecionado (com o #HEX válido atual)."""
        slots = self._custom_slots(which)
        if slots[index] == value:
            return
        slots[index] = value
        self._store_custom_slots(which, slots)
        self._refresh_custom_slots(which)

    def _confirm_color(self, which: str) -> None:
        """Enter/Return no #HEX: confirma a cor e preenche/atualiza o slot devido.

        - Slot selecionado: atualiza a cor dele (com o #HEX válido atual).
        - Sem slot selecionado e cor já salva: seleciona aquele slot (sem duplicar).
        - Sem slot selecionado e cor nova: salva no PRIMEIRO slot vazio e o seleciona.
        - Todos os 3 slots ocupados: avisa sem sobrescrever nada.
        """
        _swatches, line, _preview, warn = self._color_widgets(which)
        normalized = normalize_hex_color(line.text())
        if normalized is None:
            return  # _on_color_text já sinalizou o HEX inválido
        selected = self._selected_custom_slot.get(which)
        if selected is not None:
            self._update_selected_slot(which, selected, normalized)
            self._apply_color(which, normalized, sync_field=False)
            self._refresh_custom_slots(which)
            self._uncheck_presets(which)
            return
        slots = self._custom_slots(which)
        if normalized in slots:
            self._select_custom_slot(which, slots.index(normalized))
        elif None in slots:
            index = slots.index(None)
            slots[index] = normalized
            self._store_custom_slots(which, slots)
            self._select_custom_slot(which, index)
        else:
            warn.setStyleSheet("color:#F2C14E; font-size:11px;")
            warn.setText("Clique em um bloquinho para substituir")
            return
        self._apply_color(which, normalized, sync_field=False)
        self._refresh_custom_slots(which)
        self._uncheck_presets(which)

    def _on_color_text(self, which: str, text: str) -> None:
        """Feedback visual enquanto digita; um #HEX inválido não é aplicado na ilha."""
        _swatches, line, preview, warn = self._color_widgets(which)
        normalized = normalize_hex_color(text)
        if normalized is None:
            if not text.strip():
                # Campo vazio: volta ao estilo normal e restaura o preview para a cor
                # válida atual (antes ficava preso no vermelho de "HEX inválido").
                line.setStyleSheet("")
                warn.setText("")
                key = "island_color_secondary" if which == "secondary" else "island_color_primary"
                current = normalize_hex_color(self.config.get(key, ""))
                preview.setStyleSheet(
                    "border:1px solid #454552; border-radius:4px; background:%s;"
                    % (current or "#000000")
                )
                return
            line.setStyleSheet("QLineEdit { border:1.5px solid #EF4444; }")
            preview.setStyleSheet("border:2px solid #EF4444; border-radius:4px; background:#2A1414;")
            warn.setStyleSheet("color:#EF4444; font-size:11px;")
            warn.setText("HEX inválido")
            return
        warn.setStyleSheet("color:#EF4444; font-size:11px;")
        warn.setText("")
        # Com um slot selecionado, o #HEX válido (mesmo ao digitar) atualiza a cor
        # DAQUELE slot em memória; texto parcial/inválido nunca toca o slot salvo.
        selected = self._selected_custom_slot.get(which)
        if selected is not None:
            self._update_selected_slot(which, selected, normalized)
        self._apply_color(which, normalized, sync_field=False)
        if selected is not None:
            self._refresh_custom_slots(which)
            self._uncheck_presets(which)

    def _apply_color(self, which: str, hex_value: str, sync_field: bool = True) -> None:
        """Aplica uma cor válida ao config + preview + swatch, com live-preview."""
        normalized = normalize_hex_color(hex_value)
        if normalized is None:
            return
        key = "island_color_secondary" if which == "secondary" else "island_color_primary"
        self.config.set(key, normalized)
        swatches, line, preview, warn = self._color_widgets(which)
        if sync_field and line.text() != normalized:
            line.blockSignals(True)
            line.setText(normalized)
            line.blockSignals(False)
        line.setStyleSheet("")
        warn.setText("")
        preview.setStyleSheet("border:1px solid #454552; border-radius:4px; background:%s;" % normalized)
        for swatch_hex, button in swatches.items():
            button.setChecked(swatch_hex == normalized)
        self.style_changed.emit()

    def _set_ui_mode(self, mode: str) -> None:
        if mode not in VALID_UI_MODES:
            mode = DEFAULT_UI_MODE
        self.btn_mode_island.setChecked(mode == "island")
        self.btn_mode_drip.setChecked(mode == "drip")
        self.config.set("ui_mode", mode)
        is_drip = mode == "drip"
        self.spin_island_margin.setEnabled(not is_drip)
        self.lbl_margin_note.setVisible(is_drip)
        self.lbl_mode_help.setText(
            "A barra fica colada apenas à borda da tela (topo ou base), estilo 'notch'. "
            "A margem superior extra é ignorada neste modo."
            if is_drip else
            "Ilha flutuante com os quatro cantos arredondados, posicionada livremente na tela."
        )
        self.style_changed.emit()

    def _restore_default_style(self) -> None:
        """Volta para Ilha + #09090B + #FFFFFF (com preview ao vivo).

        PRESERVA os 6 slots salvos do usuário (``custom_primary_colors`` /
        ``custom_secondary_colors``): apenas desmarca o slot selecionado.
        """
        self._set_ui_mode(DEFAULT_UI_MODE)
        self._apply_color("primary", DEFAULT_PRIMARY_COLOR)
        self._apply_color("secondary", DEFAULT_SECONDARY_COLOR)
        # Restaurar o estilo também descarta a posição livre e volta aos presets.
        self.config.set("island_custom_position", None)
        # Desmarca os slots selecionados sem apagar as cores salvas neles.
        self._selected_custom_slot = {"primary": None, "secondary": None}
        self._refresh_custom_slots("primary")
        self._refresh_custom_slots("secondary")
        self.position_changed.emit()

    def _create_file_picker_row(self, line_edit: QLineEdit, browse_cb, clear_cb=None,
                                clear_text: str = "Limpar", browse_text: str = "Escolher...") -> QWidget:
        container = QWidget()
        container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        container.setMinimumHeight(34)
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        line_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        line_edit.setMinimumWidth(180)
        line_edit.setMinimumHeight(32)
        row.addWidget(line_edit, 1)
        for text, callback, width in ((browse_text, browse_cb, 90), (clear_text, clear_cb, 72)):
            if callback is None:
                continue
            button = QPushButton(text)
            button.clicked.connect(callback)
            button.setFixedHeight(32)
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet(
                "QPushButton { background:#24242B; color:#E4E4E7; border:1px solid #2B2B33; "
                "border-radius:5px; padding:4px 8px; }"
                "QPushButton:hover { background:#FFFFFF; color:#09090B; border-color:#FFFFFF; }"
            )
            button.setMinimumWidth(max(width, button.sizeHint().width() + 8))
            row.addWidget(button, 0)
            if line_edit is getattr(self, "edt_oww_custom", None) and text == browse_text:
                self._oww_browse_button = button
            elif line_edit is getattr(self, "edt_oww_custom", None) and text == clear_text:
                self._oww_clear_button = button
        return container

    def _toggle_wake_controls(self, *_args) -> None:
        is_vosk = self.combo_wake_engine.currentData() == "vosk_grammar"
        self._wake_form.setRowVisible(self.edt_wake, is_vosk)
        self.lbl_wake_help.setText(
            "Vosk Gramática: use uma palavra curta; o vocabulário do modelo local limita palavras fora do dicionário."
            if is_vosk else
            "openWakeWord: o modelo pronto hey_jarvis escuta ‘Hey Jarvis’; Alexa e Hey Mycroft também estão disponíveis."
        )
        for widget in (
            self.combo_oww_model,
            self.oww_picker,
            self.spin_oww_threshold,
        ):
            self._wake_form.setRowVisible(widget, not is_vosk)
        self._wake_container.updateGeometry()
        self._wake_form.activate()

    def _sync_voice_profile(self, *_args) -> None:
        preset = VOICE_PRESETS.get(self.combo_voice_profile.currentData())
        if preset is not None:
            self.edt_voice.setText(preset["voice"])

    def _update_tts_rate_prefix(self, value: int) -> None:
        """Exibe sinal explícito no spinbox: ``+15%``, ``0%``, ``-5%``."""
        self.spin_tts_rate.setPrefix("+" if int(value) > 0 else "")

    @staticmethod
    def _parse_tts_rate(value) -> int:
        """Converte ``"+15%"`` em ``15`` (clampado na faixa do spinbox)."""
        match = re.fullmatch(r"\s*([+-]?\d{1,3})\s*%?\s*", str(value or ""))
        if not match:
            return 15
        return max(-10, min(30, int(match.group(1))))

    def _test_selected_voice(self) -> None:
        profile_id = self.combo_voice_profile.currentData()
        if profile_id:
            self.test_voice_requested.emit(str(profile_id))

    @staticmethod
    def _configure_form(form: QFormLayout) -> None:
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    def _load_input_devices(self) -> None:
        try:
            devices = [(index, dict(device)) for index, device in enumerate(sd.query_devices())
                       if device.get("max_input_channels", 0) > 0]
            self.input_devices_loaded.emit(devices)
        except Exception as exc:
            print(f"[Settings] Não foi possível listar dispositivos de entrada: {exc}", flush=True)

    def _populate_input_devices(self, devices) -> None:
        for device_index, device in devices:
            self.combo_input_device.addItem(
                f"{device_index}: {device.get('name', 'Microfone')} ({device.get('default_samplerate', 0):.0f} Hz)",
                device_index,
            )
        index = self.combo_input_device.findData(self._saved_device_index)
        if index >= 0:
            self.combo_input_device.setCurrentIndex(index)

    def _set_pos(self, pos: str) -> None:
        pos = {"left": "middle_left", "right": "middle_right"}.get(pos, pos)
        for key, button in self.position_buttons.items():
            button.setChecked(key == pos)
        self.config.set("island_position", pos)
        # Selecionar um preset explícito volta a mandar na posição.
        if not self._loading:
            self.config.set("island_custom_position", None)
        self.position_changed.emit()

    def _update_live_margin(self, value: int) -> None:
        self.config.set("island_top_margin", value)
        self.position_changed.emit()

    # ------------------------------------------------------------------ #
    # Atalho de escuta manual (gravacao por deteccao de tecla)
    # ------------------------------------------------------------------ #
    def _refresh_hotkey_display(self) -> None:
        """Atualiza o texto do campo e o aviso de tecla unica."""
        label = format_hotkey_string_as_label(self._hotkey_pending)
        self.edt_hotkey.setText(label or "Desativado")
        self.lbl_hotkey_warning.setVisible(is_single_key_hotkey(self._hotkey_pending))
        self.btn_clear_hotkey.setEnabled(bool(self._hotkey_pending))

    def _set_hotkey_buttons_recording(self, recording: bool) -> None:
        self.btn_change_hotkey.setText("Gravando..." if recording else "Alterar")
        self.btn_change_hotkey.setEnabled(not recording)

    def _on_change_hotkey(self) -> None:
        """Entra em modo de gravacao: o proximo keyPress define o atalho."""
        if self.edt_hotkey.is_recording():
            return
        self._hotkey_recording_original = self._hotkey_pending
        self.edt_hotkey.setText("Pressione a tecla ou combinação...")
        self._set_hotkey_buttons_recording(True)
        self.edt_hotkey.start_recording()
        self.edt_hotkey.setFocus()

    def _on_clear_hotkey(self) -> None:
        """Desativa o atalho (string vazia em config.json)."""
        if self.edt_hotkey.is_recording():
            self.edt_hotkey.stop_recording()
        self._hotkey_pending = ""
        self._set_hotkey_buttons_recording(False)
        self._refresh_hotkey_display()

    def _on_hotkey_recorded(self, hotkey_str: str) -> None:
        """Recebe o atalho capturado (string pynput) e valida/normaliza."""
        normalized = normalize_hotkey_string(hotkey_str)
        if normalized:
            self._hotkey_pending = normalized
        self._set_hotkey_buttons_recording(False)
        self._refresh_hotkey_display()

    def _on_hotkey_canceled(self) -> None:
        """Esc (ou perda de foco) restaura o atalho anterior."""
        self._hotkey_pending = self._hotkey_recording_original
        self._set_hotkey_buttons_recording(False)
        self._refresh_hotkey_display()

    def _on_hotkey_recording_changed(self, recording: bool) -> None:
        """Notifica o controller para pausar/retomar o listener global."""
        if recording:
            self.hotkey_recording_started.emit()
        else:
            self.hotkey_recording_finished.emit()

    def _build_apis(self) -> None:
        v = QVBoxLayout(self._tab_apis)
        grp = QGroupBox("Chaves de API")
        f = QFormLayout(grp)
        self._configure_form(f)
        self.edt_gemini = QLineEdit()
        self.edt_gemini.setEchoMode(QLineEdit.Password)
        f.addRow("GEMINI_API_KEY:", self.edt_gemini)
        self.edt_groq = QLineEdit()
        self.edt_groq.setEchoMode(QLineEdit.Password)
        f.addRow("Groq API Key (opcional):", self.edt_groq)
        self.edt_deepgram = QLineEdit()
        self.edt_deepgram.setEchoMode(QLineEdit.Password)
        f.addRow("Deepgram API Key (Nova-3 Multi — opcional):", self.edt_deepgram)
        self.combo_stt_provider = QComboBox()
        self.combo_stt_provider.addItem("Automático (Deepgram → Groq → Gemini)", "auto")
        self.combo_stt_provider.addItem("Deepgram Nova-3 Multi", "deepgram")
        self.combo_stt_provider.addItem("Groq Whisper", "groq")
        self.combo_stt_provider.addItem("Gemini Áudio Direto", "gemini_audio")
        f.addRow("Motor de Transcrição (STT):", self.combo_stt_provider)
        self.chk_stt_auto_language = QCheckBox("Detectar idioma automaticamente no Groq")
        f.addRow(self.chk_stt_auto_language)
        self.combo_groq_model = QComboBox()
        self.combo_groq_model.addItem("Whisper large-v3 — máxima precisão", "whisper-large-v3")
        self.combo_groq_model.addItem("Whisper large-v3 Turbo — menor latência", "whisper-large-v3-turbo")
        f.addRow("Modelo Groq Whisper:", self.combo_groq_model)
        v.addWidget(grp)

        grp2 = QGroupBox("Spotify")
        f2 = QFormLayout(grp2)
        self._configure_form(f2)
        self.edt_spotify_id = QLineEdit()
        self.edt_spotify_secret = QLineEdit()
        self.edt_spotify_secret.setEchoMode(QLineEdit.Password)
        self.edt_spotify_redirect = QLineEdit()
        f2.addRow("Client ID:", self.edt_spotify_id)
        f2.addRow("Client Secret:", self.edt_spotify_secret)
        f2.addRow("Redirect URI:", self.edt_spotify_redirect)
        v.addWidget(grp2)

        self.btn_clear_keys = QPushButton("Limpar todas as chaves")
        self.btn_clear_keys.setToolTip(
            "Zera as chaves de API (Gemini, Groq, Deepgram e Spotify) do arquivo e da memória."
        )
        self.btn_clear_keys.clicked.connect(self._on_clear_api_keys)
        v.addWidget(self.btn_clear_keys)
        v.addStretch()

    def _on_clear_api_keys(self) -> None:
        """Zera os campos de API/segredos após confirmação e salva a limpeza."""
        from PySide6.QtWidgets import QMessageBox

        resposta = QMessageBox.question(
            self,
            "Limpar todas as chaves",
            "Isso remove as chaves de API (Gemini, Groq, Deepgram) e as credenciais "
            "do Spotify do config.json.\n\nDeseja continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if resposta != QMessageBox.StandardButton.Yes:
            return
        for widget in (
            self.edt_gemini,
            self.edt_groq,
            self.edt_deepgram,
            self.edt_spotify_id,
            self.edt_spotify_secret,
        ):
            widget.clear()
        # Persiste a limpeza imediatamente (grava "" no disco e aplica em memória).
        self._on_save()

    # ------------------------------------------------------------------ #
    # Abas Apps e Rotinas
    # ------------------------------------------------------------------ #
    def _build_apps(self) -> None:
        v = QVBoxLayout(self._tab_apps)
        grp = QGroupBox("Caminhos de Aplicativos (JSON)")
        f = QFormLayout(grp)
        self._configure_form(f)
        self.edt_apps = QPlainTextEdit()
        self.edt_apps.setMaximumHeight(200)
        self.edt_apps.setPlaceholderText('{\n  "vscode": "/usr/bin/code",\n  "chrome": ""\n}')
        f.addRow("apps:", self.edt_apps)
        v.addWidget(grp)

        grp2 = QGroupBox("Workspaces (JSON)")
        f2 = QFormLayout(grp2)
        self._configure_form(f2)
        self.edt_workspaces = QPlainTextEdit()
        self.edt_workspaces.setMaximumHeight(200)
        self.edt_workspaces.setPlaceholderText('{\n  "projeto": "/home/usuario/Projetos/meu-app"\n}')
        f2.addRow("workspaces:", self.edt_workspaces)
        v.addWidget(grp2)
        v.addStretch()

    def _build_rotinas(self) -> None:
        v = QVBoxLayout(self._tab_rotinas)
        grp = QGroupBox("Rotinas")
        g = QVBoxLayout(grp)
        self.lbl_routines_hint = QLabel(
            "Crie rotinas com apps e abas/sites e ative pela voz (ex.: "
            '"ativa o modo Estudo"). O 1º navegador listado nos Apps abre as abas.'
        )
        self.lbl_routines_hint.setStyleSheet("color:#A1A1AA; font-size:11px;")
        self.lbl_routines_hint.setWordWrap(True)
        g.addWidget(self.lbl_routines_hint)

        self.list_routines = QListWidget()
        self.list_routines.setMinimumHeight(220)
        self.list_routines.itemSelectionChanged.connect(self._refresh_routine_buttons)
        self.list_routines.itemDoubleClicked.connect(lambda *_: self._edit_routine())
        g.addWidget(self.list_routines)

        row = QHBoxLayout()
        self.btn_new_routine = QPushButton("Nova Rotina")
        self.btn_new_routine.clicked.connect(self._new_routine)
        self.btn_edit_routine = QPushButton("Editar")
        self.btn_edit_routine.clicked.connect(self._edit_routine)
        self.btn_delete_routine = QPushButton("Excluir")
        self.btn_delete_routine.clicked.connect(self._delete_routine)
        for button in (self.btn_new_routine, self.btn_edit_routine, self.btn_delete_routine):
            button.setCursor(Qt.PointingHandCursor)
            button.setAutoDefault(False)
            button.setDefault(False)
        row.addWidget(self.btn_new_routine)
        row.addWidget(self.btn_edit_routine)
        row.addWidget(self.btn_delete_routine)
        row.addStretch()
        g.addLayout(row)

        v.addWidget(grp)
        v.addStretch()
        # Rascunho em memória: só vai para o ``config`` no ``_on_save``.
        self._routines_draft = normalize_routines(self.config.get("routines", {}))
        self._refresh_routines_list()

    # ------------------------------------------------------------------ #
    # Aba Rotinas: lista + popup de criacao/edicao
    # ------------------------------------------------------------------ #
    def _routine_app_suggestions(self) -> list[str]:
        """Apps/navegadores descobertos para popular o seletor do popup.

        Usa o índice unificado do ``OSAdapter`` (``list_installed_apps``) com
        snapshot cacheado e espera curtíssima — a thread Qt nunca faz varredura
        de disco. Sem ``list_installed_apps`` (adapters legados/fakes de teste),
        cai de volta para ``_discovered_app_names``.
        """
        suggestions: list[str] = []
        listed = getattr(self.os, "list_installed_apps", None)
        if callable(listed):
            try:
                names = listed(max_wait=0.05)
            except TypeError:
                try:
                    names = listed()
                except Exception:
                    names = []
            except Exception:
                names = []
            suggestions.extend(str(name) for name in (names or []) if str(name).strip())
        else:
            discover = getattr(self.os, "_discovered_app_names", None)
            if callable(discover):
                try:
                    suggestions.extend(str(name) for name in (discover() or []))
                except Exception:
                    pass
        apps_cfg = self.config.get("apps", {}) or {}
        if isinstance(apps_cfg, dict):
            suggestions.extend(str(key) for key in apps_cfg.keys())
        return suggestions

    @staticmethod
    def _routine_item_label(name: str, data: dict) -> str:
        apps = len(data.get("apps") or [])
        tabs = len(data.get("tabs") or [])
        return f"{name} — {apps} app{'s' if apps != 1 else ''}, {tabs} aba{'s' if tabs != 1 else ''}"

    def _refresh_routines_list(self) -> None:
        """Redesenha a lista a partir de ``self._routines_draft``."""
        selected = self._selected_routine_name()
        self.list_routines.clear()
        for name, data in (self._routines_draft or {}).items():
            item = QListWidgetItem(self._routine_item_label(name, data))
            item.setData(Qt.ItemDataRole.UserRole, name)
            self.list_routines.addItem(item)
        if selected:
            self._select_routine(selected)
        self._refresh_routine_buttons()

    def _selected_routine_name(self) -> str:
        item = self.list_routines.currentItem() if hasattr(self, "list_routines") else None
        if item is None:
            return ""
        return str(item.data(Qt.ItemDataRole.UserRole) or "")

    def _select_routine(self, name: str) -> None:
        for index in range(self.list_routines.count()):
            item = self.list_routines.item(index)
            if str(item.data(Qt.ItemDataRole.UserRole) or "") == name:
                self.list_routines.setCurrentItem(item)
                return

    def _refresh_routine_buttons(self) -> None:
        has_selection = bool(self._selected_routine_name())
        self.btn_edit_routine.setEnabled(has_selection)
        self.btn_delete_routine.setEnabled(has_selection)

    def _new_routine(self) -> None:
        self._open_routine_editor(name="", data=None)

    def _edit_routine(self) -> None:
        name = self._selected_routine_name()
        if not name or name not in (self._routines_draft or {}):
            return
        self._open_routine_editor(name=name, data=self._routines_draft[name])

    def _open_routine_editor(self, name: str, data: dict | None) -> None:
        """Abre o popup (modal) e aplica o resultado no rascunho em memória."""
        dialog = RoutineEditorDialog(
            self,
            name=name,
            data=data,
            existing_names=list((self._routines_draft or {}).keys()),
            app_suggestions=self._routine_app_suggestions(),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        new_name = dialog.routine_name()
        if not new_name:
            return
        draft = dict(self._routines_draft or {})
        if name and name != new_name:
            draft.pop(name, None)
        draft[new_name] = dialog.routine_data()
        self._routines_draft = normalize_routines(draft)
        self._refresh_routines_list()
        self._select_routine(new_name)

    def _delete_routine(self) -> None:
        name = self._selected_routine_name()
        if not name or name not in (self._routines_draft or {}):
            return
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            self,
            "Excluir rotina",
            f'Excluir a rotina "{name}"?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._routines_draft.pop(name, None)
        self._refresh_routines_list()

    # ------------------------------------------------------------------ #
    # Acoes da aba Geral
    # ------------------------------------------------------------------ #
    def _choose_icon(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Escolher ícone",
            "",
            "Imagens (*.png *.ico *.svg *.jpg *.jpeg)",
        )
        if path:
            self.edt_icon.setText(path)
            self._update_icon_preview(path)

    def _reset_icon(self) -> None:
        self.edt_icon.clear()
        self._update_icon_preview("")

    def _update_icon_preview(self, path: str) -> None:
        pix = QPixmap(path) if path else QPixmap()
        if not pix.isNull():
            pix = pix.scaled(24, 24, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.lbl_icon_prev.setPixmap(pix)

    def _choose_notes(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Selecionar arquivo de notas",
            str(Path.home() / "Documents" / "BackseatAI_Notas.md"),
            "Markdown (*.md)",
        )
        if path:
            self.edt_notes.setText(path)

    def _choose_oww_model(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Selecionar modelo openWakeWord", "", "Modelo ONNX (*.onnx)")
        if path:
            self.edt_oww_custom.setText(path)

    # ------------------------------------------------------------------ #
    # Carregar dados do config.json nos campos
    # ------------------------------------------------------------------ #
    def _load_into_ui(self) -> None:
        self._loading = True
        self.edt_name.setText(self.config.get("assistant_name", "BackseatAI"))
        self.edt_icon.setText(self.config.get("custom_icon_path", ""))
        self._update_icon_preview(self.config.get("custom_icon_path", ""))
        self.edt_wake.setText(self.config.get("wake_word", "backseat"))
        # Controles da aba Estilo (modo, posição, margem, cores e bloquinhos).
        self._reload_style_controls()

        saved_voice = self.config.get("tts_voice", "pt-BR-AntonioNeural")
        saved_profile = self.config.get("tts_profile")
        if saved_profile not in VOICE_PRESETS:
            saved_profile = next(
                (key for key, preset in VOICE_PRESETS.items() if preset["voice"] == saved_voice),
                "male_natural",
            )
        self.combo_voice_profile.setCurrentIndex(max(0, self.combo_voice_profile.findData(saved_profile)))
        self._sync_voice_profile()
        self.edt_voice_en.setText(self.config.get("tts_voice_en", "en-US-AndrewNeural"))
        self.spin_tts_rate.setValue(self._parse_tts_rate(self.config.get("tts_rate", "+15%")))
        saved_wake_engine = str(self.config.get("wake_word_engine", "vosk_grammar")).lower()
        if saved_wake_engine == "vosk":
            saved_wake_engine = "vosk_grammar"
        elif saved_wake_engine == "auto":
            saved_wake_engine = "openwakeword"
        engine_index = self.combo_wake_engine.findData(saved_wake_engine)
        self.combo_wake_engine.setCurrentIndex(max(0, engine_index))
        self.edt_oww_custom.setText(self.config.get("oww_custom_model_path", ""))
        self.combo_oww_model.setCurrentText(self.config.get("oww_builtin_model", "hey_jarvis"))
        self.spin_oww_threshold.setValue(float(self.config.get("oww_threshold", 0.50)))
        self.spin_vad_threshold.setValue(float(self.config.get("vad_threshold", 0.45)))
        self.spin_vad_silence.setValue(max(0.40, float(self.config.get("vad_silence_seconds", 0.6))))
        self.spin_mic_sensitivity.setValue(float(self.config.get("mic_sensitivity", 1.0)))
        saved_device = self.config.get("input_device_index", None)
        self._saved_device_index = saved_device
        self.combo_input_device.setCurrentIndex(max(0, self.combo_input_device.findData(saved_device)))
        self.edt_notes.setText(str(self.config.get("notes_path", "") or ""))
        self.chk_ontop.setChecked(bool(self.config.get("always_on_top", True)))
        self.chk_stealth.setChecked(bool(self.config.get("stealth_mode", False)))
        self.chk_autostart.setChecked(bool(self.config.get("autostart", False)))
        self.chk_activation_chime.setChecked(bool(self.config.get("activation_chime_enabled", True)))
        self.chk_noise_reduction.setChecked(bool(self.config.get("enable_noise_reduction", True)))
        self.chk_follow_up.setChecked(bool(self.config.get("follow_up_enabled", False)))
        self.chk_barge_in.setChecked(bool(self.config.get("barge_in_enabled", True)))
        self.spin_chime_volume.setValue(float(self.config.get("activation_chime_volume", 0.20)))
        self.chk_auto_update.setChecked(bool(self.config.get("auto_check_updates", True)))
        self._hotkey_pending = normalize_hotkey_string(
            self.config.get("manual_listen_hotkey", "<ctrl>+<space>")
        )
        self._hotkey_recording_original = self._hotkey_pending
        self._refresh_hotkey_display()

        self.edt_gemini.setText(self.config.get("gemini_api_key", ""))
        self.edt_groq.setText(self.config.get("groq_api_key", ""))
        self.edt_deepgram.setText(self.config.get("deepgram_api_key", ""))
        provider_index = self.combo_stt_provider.findData(self.config.get("stt_provider", "auto"))
        self.combo_stt_provider.setCurrentIndex(max(0, provider_index))
        self.chk_stt_auto_language.setChecked(bool(self.config.get("stt_auto_language", False)))
        model_index = self.combo_groq_model.findData(self.config.get("groq_whisper_model", "whisper-large-v3"))
        self.combo_groq_model.setCurrentIndex(max(0, model_index))
        spotify = self.config.get("spotify", {})
        self.edt_spotify_id.setText(spotify.get("client_id", ""))
        self.edt_spotify_secret.setText(spotify.get("client_secret", ""))
        self.edt_spotify_redirect.setText(spotify.get("redirect_uri", ""))

        self.edt_apps.setPlainText(json.dumps(self.config.get("apps", {}), indent=2, ensure_ascii=False))
        self.edt_workspaces.setPlainText(json.dumps(self.config.get("workspaces", {}), indent=2, ensure_ascii=False))
        self._routines_draft = normalize_routines(self.config.get("routines", {}))
        self._refresh_routines_list()
        self._loading = False

    def _reload_style_controls(self) -> None:
        """Repõe os controles da aba Estilo a partir do baseline ``_original_*``.

        Cobre modo (Ilha/Gota), posição preset, margem superior, inputs ``#HEX``,
        previews/swatches e os bloquinhos de cor customizada. Deve ser chamado
        com ``self._loading = True`` (para ``_set_pos`` não limpar a posição
        livre) e desmarca qualquer bloquinho selecionado.
        """
        self._selected_custom_slot = {"primary": None, "secondary": None}
        self._set_pos(self._original_island_position)
        self.spin_island_margin.blockSignals(True)
        self.spin_island_margin.setValue(self._original_island_margin)
        self.spin_island_margin.blockSignals(False)
        self._set_ui_mode(self._original_ui_mode)
        self._apply_color("primary", self._original_primary_color)
        self._apply_color("secondary", self._original_secondary_color)
        self._refresh_custom_slots("primary")
        self._refresh_custom_slots("secondary")

    def reload_from_config(self) -> None:
        """Recarrega o diálogo (aba Estilo inclusa) a partir do ``config`` atual.

        Chamado por ``main.BackseatAI._open_settings()`` sempre que o diálogo é
        REABERTO (a instância é reutilizada, nunca recriada). Renova o baseline
        de rollback para que o que foi salvo na sessão anterior — ou alterado
        fora do diálogo (ex.: arrastar a barra gravando
        ``island_custom_position``) — nunca seja desfeito por um Cancelar
        posterior, e para que a UI mostre sempre o estado persistido.
        """
        self._loading = True
        try:
            self._snapshot_originals()
            self._reload_style_controls()
            # A aba Rotinas vive num rascunho em memória: recarrega do config
            # persistido para a lista nunca ficar defasada na reabertura.
            self._routines_draft = normalize_routines(self.config.get("routines", {}))
            self._refresh_routines_list()
        finally:
            self._loading = False

    # ------------------------------------------------------------------ #
    # Salvar (com validacao de JSON)
    # ------------------------------------------------------------------ #
    def _on_save(self) -> None:
        # Valida blocos JSON antes de gravar
        for key, widget in (
            ("apps", self.edt_apps),
            ("workspaces", self.edt_workspaces),
        ):
            texto = widget.toPlainText().strip()
            if texto:
                try:
                    json.loads(texto)
                except json.JSONDecodeError as exc:
                    from PySide6.QtWidgets import QMessageBox
                    QMessageBox.critical(self, "JSON inválido", f"O campo '{key}' contém JSON inválido:\n{exc}")
                    return

        self.config.set("assistant_name", self.edt_name.text().strip() or "BackseatAI")
        self.config.set("custom_icon_path", self.edt_icon.text().strip())
        self.config.set("wake_word", self.edt_wake.text().strip() or "jarvis")
        selected_position = next((pos for pos, button in self.position_buttons.items() if button.isChecked()), "top_center")
        self.config.set("island_position", selected_position)
        self.config.set("sidebar_position", selected_position)
        self.config.set("island_top_margin", self.spin_island_margin.value())
        # --- Aba Estilo: formato (Ilha/Gota) e cores do tema ---
        ui_mode = "drip" if self.btn_mode_drip.isChecked() else "island"
        if ui_mode not in VALID_UI_MODES:
            ui_mode = DEFAULT_UI_MODE
        self.config.set("ui_mode", ui_mode)
        for key, field, default in (
            ("island_color_primary", self.edt_primary_color, DEFAULT_PRIMARY_COLOR),
            ("island_color_secondary", self.edt_secondary_color, DEFAULT_SECONDARY_COLOR),
        ):
            # Hex inválido é ignorado: mantém-se o último valor válido (config atual).
            normalized_input = normalize_hex_color(field.text())
            self.config.set(key, normalized_input or normalize_hex_color(self.config.get(key, default), fallback=default))
        # Slots de cor customizados: garante em ``config`` a lista canônica
        # (``CUSTOM_COLOR_SLOTS_COUNT`` itens) que o snapshot persistido leva.
        self._store_custom_slots("primary", self._custom_slots("primary"))
        self._store_custom_slots("secondary", self._custom_slots("secondary"))
        self.config.set("tts_profile", self.combo_voice_profile.currentData() or "male_natural")
        self.config.set("tts_voice", self.edt_voice.text().strip() or "pt-BR-AntonioNeural")
        self.config.set("tts_voice_en", self.edt_voice_en.text().strip() or "en-US-AndrewNeural")
        self.config.set("tts_rate", f"{int(self.spin_tts_rate.value()):+d}%")
        self.config.set("wake_word_engine", self.combo_wake_engine.currentData() or "vosk_grammar")
        self.config.set("oww_custom_model_path", self.edt_oww_custom.text().strip())
        self.config.set("oww_builtin_model", self.combo_oww_model.currentText())
        self.config.set("oww_threshold", self.spin_oww_threshold.value())
        self.config.set("vad_threshold", self.spin_vad_threshold.value())
        self.config.set("vad_silence_seconds", self.spin_vad_silence.value())
        self.config.set("mic_sensitivity", self.spin_mic_sensitivity.value())
        self.config.set("input_device_index", self.combo_input_device.currentData())
        self.config.set("notes_path", self.edt_notes.text().strip())
        self.config.set("always_on_top", self.chk_ontop.isChecked())
        self.config.set("stealth_mode", self.chk_stealth.isChecked())
        self.config.set("autostart", self.chk_autostart.isChecked())
        self.config.set("activation_chime_enabled", self.chk_activation_chime.isChecked())
        self.config.set("enable_noise_reduction", self.chk_noise_reduction.isChecked())
        self.config.set("follow_up_enabled", self.chk_follow_up.isChecked())
        self.config.set("barge_in_enabled", self.chk_barge_in.isChecked())
        self.config.set("activation_chime_volume", self.spin_chime_volume.value())
        self.config.set("auto_check_updates", self.chk_auto_update.isChecked())
        self.config.set("manual_listen_hotkey", self._hotkey_pending)

        self.config.set("gemini_api_key", self.edt_gemini.text().strip())
        self.config.set("groq_api_key", self.edt_groq.text().strip())
        self.config.set("deepgram_api_key", self.edt_deepgram.text().strip())
        self.config.set("stt_provider", self.combo_stt_provider.currentData() or "auto")
        self.config.set("stt_auto_language", self.chk_stt_auto_language.isChecked())
        self.config.set("groq_whisper_model", self.combo_groq_model.currentData() or "whisper-large-v3")
        self.config.set("spotify", {
            "client_id": self.edt_spotify_id.text().strip(),
            "client_secret": self.edt_spotify_secret.text().strip(),
            "redirect_uri": self.edt_spotify_redirect.text().strip(),
        })
        self.config.set("apps", json.loads(self.edt_apps.toPlainText() or "{}"))
        self.config.set("workspaces", json.loads(self.edt_workspaces.toPlainText() or "{}"))
        # Rotinas (schema v2): rascunho da aba Rotinas, já normalizado (máx. 8
        # apps / 6 abas, sem entradas vazias e sem rotinas legadas).
        self.config.set("routines", normalize_routines(self._routines_draft or {}))

        self.setEnabled(False)
        autostart_enabled = bool(self.chk_autostart.isChecked())
        config_snapshot = json.loads(json.dumps(self.config._config))

        def persist_settings() -> None:
            error = ""
            try:
                path = Path(self.config.config_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(config_snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
                self.os.set_autostart(autostart_enabled)
            except Exception as exc:
                error = str(exc)
            self.save_finished.emit(error)

        threading.Thread(target=persist_settings, daemon=True, name="BackseatSettingsSave").start()

        # O estado recém-salvo passa a ser a NOVA linha de base de rollback.
        # Sem isto, o diálogo reutilizado (``main._open_settings``) manteria o
        # baseline da PRIMEIRA abertura e um Cancelar posterior reverteria — em
        # memória — slots/cores que já estão gravados no disco; o próximo
        # ``config.save()`` de qualquer outra origem (ex.: arrastar a barra)
        # apagaria de vez os bloquinhos salvos.
        self._snapshot_originals()

    def _finish_save(self, error: str) -> None:
        self.setEnabled(True)
        if error:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.critical(self, "Falha ao salvar", f"Não foi possível salvar as configurações:\n{error}")
            return
        self.accept()

    def set_update_status(self, text: str) -> None:
        """Atualiza o label de status de atualização na aba Geral."""
        self.lbl_update_status.setText(text or "")

    def reject(self) -> None:
        """Cancelar / Esc / botão X: rollback da aba Estilo SOMENTE em memória.

        NUNCA grava em disco (``config.save()`` é proibido aqui): o rollback é
        puramente em memória e cada valor recebe uma cópia NOVA (``list(...)`` /
        ``dict(...)``), jamais a mesma referência usada por outra origem.
        """
        if self.edt_hotkey.is_recording():
            self.edt_hotkey.stop_recording()
            self._hotkey_pending = self._hotkey_recording_original
        self.config.set("island_position", self._original_island_position)
        self.config.set("sidebar_position", self._original_sidebar_position)
        self.config.set("island_top_margin", self._original_island_margin)
        # Restaura o estilo salvo (modo + cores) e reaplica a preview na barra.
        self.config.set("ui_mode", self._original_ui_mode)
        self.config.set("island_color_primary", self._original_primary_color)
        self.config.set("island_color_secondary", self._original_secondary_color)
        # Rollback da posição livre (não perde o arraste anterior ao cancelar).
        self.config.set(
            "island_custom_position",
            dict(self._original_custom_position) if self._original_custom_position else None,
        )
        # Rollback completo dos slots customizados (sem gravar em disco).
        self.config.set("custom_primary_colors", list(self._original_custom_primary))
        self.config.set("custom_secondary_colors", list(self._original_custom_secondary))
        # Repõe os controles da aba Estilo a partir do baseline restaurado e
        # desmarca qualquer bloquinho selecionado (emite ``style_changed`` via
        # ``_set_ui_mode``/``_apply_color`` e ``position_changed`` no fim).
        self._loading = True
        try:
            self._reload_style_controls()
        finally:
            self._loading = False
        self.position_changed.emit()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        # Garante que o listener global retome caso a janela seja fechada
        # enquanto o usuario esta gravando um atalho.
        if self.edt_hotkey.is_recording():
            self.edt_hotkey.stop_recording()
        super().closeEvent(event)