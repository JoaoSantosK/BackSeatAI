from __future__ import annotations

import os
import sys
import re
import threading
import time
import traceback

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from core.config_manager import ConfigManager, get_app_dir
from core.os_adapter import OSAdapter
from core.power_controller import PowerController
from core.power_service import PowerService
from core.hotkey_utils import normalize_hotkey_string
from audio.audio_engine import AudioEngine, VOICE_PRESETS
from audio.stt_client import STTRouter
from brain.gemini_client import GeminiBrain
from skills.timer_manager import TimerManager
from skills.spotify_skill import SpotifySkill
from skills.tools_registry import ToolsRegistry
from skills.fast_router import FastCommandRouter
from ui.sidebar import SidebarWindow
from ui.tray import TrayManager
from ui.settings_dialog import SettingsDialog
from ui.update_dialog import UpdateDialog
from core.updater import (
    UpdateManager,
    apply_downloaded_update_asset,
    cleanup_old_installers,
    installer_log_path,
    log_update_event,
    next_update_attempts,
    windows_install_dir,
)
from core.version import __version__ as CURRENT_VERSION


# Cooldown curto (ms) após o término do TTS antes de reabrir o microfone no
# follow-up, para não captar o eco residual da própria resposta.
FOLLOW_UP_COOLDOWN_MS = 400


def _power_controller_of(controller):
    """``PowerController`` do controller (``None`` em fakes/legado de testes)."""
    return getattr(controller, "power", None)


def _cancel_pending_power_of(controller, reason: str) -> None:
    """Cancela confirmação de energia pendente sem quebrar fakes parciais."""
    power = getattr(controller, "power", None)
    if power is None:
        return
    try:
        if power.cancel_pending(reason, speak_feedback=False):
            print(f"[Power] Confirmação pendente cancelada ({reason}).", flush=True)
            update = getattr(controller, "update_response", None)
            if update is not None:
                update.emit("Confirmação de energia cancelada.")
    except Exception as exc:  # nunca bloqueia nova escuta
        print(f"[Power] Falha ao cancelar confirmação pendente: {exc}", flush=True)


def _save_config_safe(config) -> None:
    """``config.save()`` a partir de thread daemon sem derrubá-la por falha de I/O.

    Usado como ``target`` de ``threading.Thread``: qualquer exceção (disco cheio,
    diretório somente leitura, etc.) é logada e jamais escapa, evitando que a
    thread morra silenciosamente sem aviso.
    """
    try:
        config.save()
    except Exception as exc:  # noqa: BLE001 - best effort, nunca mata a thread
        print(f"[BackseatAI] Falha ao salvar config.json: {exc}", flush=True)


def _enable_faulthandler() -> None:
    """Habilita o ``faulthandler`` (stack trace de segfault C++/Qt no stderr/log).

    Best-effort: nunca quebra o boot se o stream não tiver ``fileno`` ou estiver
    indisponível.
    """
    try:
        import faulthandler

        faulthandler.enable()
    except Exception as exc:  # noqa: BLE001 - diagnóstico nunca pode derrubar o boot
        try:
            print(f"[BackseatAI] faulthandler indisponível: {exc}", flush=True)
        except Exception:
            pass


def _install_dev_excepthook() -> None:
    """Blindagem de dev (não congelado): stderr + ``logs/backseatai.log``.

    Instala um ``sys.excepthook`` leve que imprime o traceback normalmente no
    ``stderr`` e tenta registrá-lo no log persistente. Tudo é best-effort: uma
    falha de I/O no diretório de log nunca quebra o startup nem esconde o erro
    original do console. Em build congelado é no-op (o ``win_runtime`` já cuida).
    """
    if getattr(sys, "frozen", False):
        return

    def _dev_excepthook(exc_type, exc_value, exc_tb) -> None:  # noqa: ANN001
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            stream = sys.stderr if sys.stderr is not None else sys.__stderr__
            if stream is not None:
                stream.write(text)
                stream.flush()
        except Exception:  # noqa: BLE001 - nunca engolir o erro por falha de stream
            pass
        try:
            from core import win_runtime

            path = win_runtime.log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", errors="replace") as handle:
                handle.write(text + "\n")
        except Exception:  # noqa: BLE001 - diretório indisponível: segue sem log
            pass

    sys.excepthook = _dev_excepthook


def _log_event(message: str) -> None:
    """``[FastPath]``/telemetria: stdout (quando existe) **e** ``logs/backseatai.log``.

    Garante rastro persistente da execução real (build ``--windowed`` não tem
    console). Nunca deve receber chaves/segredos — só eventos operacionais.
    """
    try:
        if sys.stdout is not None:
            print(message, flush=True)
    except Exception:  # noqa: BLE001 - stream fechado nunca derruba a execução
        pass
    try:
        from core.win_runtime import append_log_line  # noqa: PLC0415

        append_log_line(message)
    except Exception:  # noqa: BLE001 - log best-effort
        pass


def should_show_log(command: str = "", response: str = "", informative_tool: bool = False, typed_command: bool = False) -> bool:
    """Decide se a interação exige leitura visual ou foi solicitada manualmente."""
    if typed_command or informative_tool:
        return True
    prompt = (command or "").casefold()
    if any(tool in prompt for tool in ("read_clipboard", "get_system_resources", "get_timers_status")):
        return True
    keywords = (
        "mostre", "mostrar", "exiba", "exibir", "escreva", "resuma", "traduza", "explique",
        "código", "codigo", "lista", "leia", "log", "histórico", "historico", "clipboard",
        "copiei", "erro", "status do sistema", "timers", "temporizador", "recursos do sistema",
        "uso de memória", "uso de memoria", "uso de cpu",
    )
    if any(word in prompt for word in keywords):
        return True
    answer = response or ""
    return (
        len(answer) > 160 or "\n" in answer or "```" in answer
        or any(re.match(r"^\s*(?:[-*]\s+|\d+\.\s+)", line) for line in answer.splitlines())
    )


class BackseatController(QObject):
    """Orquestra todos os componentes do BackseatAI."""

    command_text = Signal(str)
    show_sidebar = Signal()
    hide_sidebar = Signal()
    update_response = Signal(str)
    update_state = Signal(str)
    notify_tray = Signal(str, str)

    _busy = False

    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app

        # --- Core ---
        self.config = ConfigManager()
        self.os = OSAdapter(self.config)
        # Aquece o índice de apps/jogos em thread daemon: a thread Qt nunca
        # varre disco ao abrir Configurações/Rotinas (cache hit < 30 ms).
        prefetch_app_index = getattr(self.os, "prefetch_app_index", None)
        if callable(prefetch_app_index):
            try:
                prefetch_app_index()
            except Exception:  # noqa: BLE001 - prefetch nunca derruba o boot
                pass

        # --- Skills ---
        self.timers = TimerManager()
        self.spotify = SpotifySkill(self.config, self.os)
        # Controle de energia: confirmação obrigatória por voz + timer interno.
        self.power_service = PowerService(config_manager=self.config)
        self.power = PowerController(self.power_service, self.config, parent=self)
        self.tools = ToolsRegistry(
            self.config, self.os, self.timers, self.spotify, brain=None,
            power_controller=self.power,
        )
        self.tools.set_stealth_callback(self._on_stealth_changed)
        self.fast_router = FastCommandRouter(self.tools, self.config)

        # --- Brain (Gemini) ---
        self.brain = GeminiBrain(self.config, self.tools)
        self.tools.brain = self.brain

        # --- Audio ---
        self.audio = AudioEngine(self.config)
        # AudioEngine só existe depois do PowerController (que é usado pelo
        # ToolsRegistry/FastCommandRouter); conecta agora.
        self.power.set_audio(self.audio)
        self.stt = STTRouter(self.config)
        # Assinatura voz/ritmo aplicada: se mudar em Configurações, o cache de
        # TTS (cuja chave inclui voz+rate+pitch) é invalidado e reaquecido.
        self._applied_tts_signature = self._tts_signature()

        # --- UI ---
        self.sidebar = SidebarWindow(self.config, self.os)
        self.tray = TrayManager(self.config)
        self._settings_dialog = None  # referencia forte para o dialog de configuracoes
        self._last_command_text = ""
        self._last_command_typed = False
        # Token de turno: incrementado a cada interrupção; um worker cujo turno
        # ficou obsoleto descarta a resposta (nunca dispara TTS tardio).
        self._turn_id = 0
        # Métricas por comando, consolidadas numa única linha [Perf] quando o
        # 1º áudio do TTS toca (ou imediatamente se não houver TTS).
        self._perf_metrics: dict = {}
        self._shutdown_started = False
        self._update_dialog = None  # referencia forte para o UpdateDialog
        self._update_release = None  # ReleaseInfo da última oferta (anti-loop)
        # Último status de atualização (ex.: diagnóstico anti-loop) — reaplicado
        # no label de Configurações quando o diálogo é aberto depois do evento.
        self._last_update_status = ""

        # --- Auto-update (limpeza de temporarios + motor de atualizacao) ---
        threading.Thread(
            target=cleanup_old_installers, daemon=True, name="BackseatUpdateCleanup"
        ).start()
        self.updater = UpdateManager(self.config, parent=self)
        self._connect_update_signals()

        # Timer de follow-up
        self._follow_up_timer = QTimer()
        self._follow_up_timer.setSingleShot(True)
        self._follow_up_timer.timeout.connect(self._follow_up_stop)

        # Atalho global de escuta manual (configuravel em config.json)
        self._hotkey_thread = None
        self._hotkeys = None
        self._hotkeys_paused = False
        self._start_hotkeys()

        # --- Ligacao de sinais ---
        self._connect_signals()

        # Conexões já instaladas: iniciar captura após conectar todos os sinais.
        self.audio.start()

        # Aplicar configuracoes iniciais
        self._apply_initial_settings()
        self.sidebar.set_muted(self.audio.is_muted)
        self.tray.set_muted(self.audio.is_muted)

        # Checagem automática assíncrona no boot (não bloqueia a inicialização).
        QTimer.singleShot(5000, lambda: self.updater.check_for_updates(manual=False))

    # ------------------------------------------------------------------ #
    # Sinais
    # ------------------------------------------------------------------ #
    def _connect_signals(self) -> None:
        self.audio.state_changed.connect(self._on_audio_state)
        self.audio.mute_changed.connect(self.sidebar.set_muted)
        self.audio.mute_changed.connect(self.tray.set_muted)
        self.audio.audio_level_changed.connect(self.sidebar._visualizer.set_level)
        self.audio.command_recognized.connect(self._on_command_voice)
        self.audio.audio_command_captured.connect(self._on_audio_command_captured)
        self.audio.speaking_finished.connect(self._on_audio_speaking_finished)
        self.audio.follow_up_open_requested.connect(self._schedule_follow_up)
        self.audio.interrupt_requested.connect(self._on_interrupt_requested)
        self.audio.first_audio_played.connect(self._on_first_audio_played)
        # Confirmação de energia: fim REAL do TTS da pergunta → escuta de 10 s.
        self.audio.speaking_completed.connect(self.power.on_prompt_completed)
        # Fim de qualquer fala (inclusive cancelada/erro) libera a execução que
        # aguardava a frase "Confirmado.../Desligando agora." (com teto de 3.5s).
        self.audio.speaking_finished.connect(self.power.on_speech_finished)
        self.power.speak_requested.connect(self._on_power_speak_requested)

        self.timers.alert_triggered.connect(self._on_timer_alert)

        self.tray.show_requested.connect(self.sidebar.expand)
        self.tray.settings_requested.connect(self._on_tray_settings)
        self.tray.quit_requested.connect(self.shutdown)
        self.tray.stealth_toggled.connect(self._on_stealth_tray)
        self.tray.mute_requested.connect(self.audio.toggle_mute)
        self.tray.update_requested.connect(self._request_update_check)

        # Sinais da sidebar — interatividade completa
        self.sidebar.settings_clicked.connect(self._on_sidebar_settings)
        self.sidebar.stealth_toggled.connect(self._on_sidebar_stealth)
        self.sidebar.command_submitted.connect(self._on_sidebar_command)
        self.sidebar.mic_clicked.connect(self._on_sidebar_mic)
        self.sidebar.mute_clicked.connect(self.audio.toggle_mute)
        self.sidebar.close_confirmed.connect(self.shutdown)

        self.command_text.connect(self._process_command)
        self.show_sidebar.connect(self.sidebar.expand)
        self.hide_sidebar.connect(self.sidebar.collapse)
        self.update_response.connect(self.sidebar.set_response)
        self.update_state.connect(self.sidebar.set_state)
        self.notify_tray.connect(self.tray.notify)
        self.audio.status_message.connect(self._on_audio_status)

    def _on_audio_status(self, message: str) -> None:
        print(f"[BackseatAI] Audio status: {message}", flush=True)
        self.update_response.emit(message)
        if "Wake Word" in message or "openWakeWord" in message or "Erro" in message:
            self.notify_tray.emit(self.config.get("assistant_name", "BackseatAI"), message)

    # ------------------------------------------------------------------ #
    # Inicializacao
    # ------------------------------------------------------------------ #
    def _apply_initial_settings(self) -> None:
        name = self.config.get("assistant_name", "BackseatAI")
        self.app.setApplicationName(name)
        self.app.setWindowIcon(self.tray._current_icon())
        self._sync_api_keys_to_environment()
        self.tray.apply_settings()
        self.sidebar.set_muted(self.audio.is_muted)
        self.tray.set_muted(self.audio.is_muted)
        self.spotify.reset_client()
        self.sidebar.set_state("idle")

    def _sync_api_keys_to_environment(self) -> None:
        """Alinha ``os.environ`` com as chaves atuais do config.

        Remove as variáveis quando a chave está vazia, para que nenhum processo
        filho ou biblioteca continue usando uma credencial já apagada na UI.
        """
        for env_var, config_key in (
            ("GEMINI_API_KEY", "gemini_api_key"),
            ("GROQ_API_KEY", "groq_api_key"),
            ("DEEPGRAM_API_KEY", "deepgram_api_key"),
        ):
            value = str(self.config.get(config_key, "") or "").strip()
            if value:
                os.environ[env_var] = value
            else:
                os.environ.pop(env_var, None)

    # ------------------------------------------------------------------ #
    # Abertura de Configuracoes (tray / sidebar)
    # ------------------------------------------------------------------ #
    def _on_tray_settings(self) -> None:
        print("[BackseatAI] Menu da bandeja: 'Configuracoes' clicado.", flush=True)
        QTimer.singleShot(0, self._open_settings)

    def _on_sidebar_settings(self) -> None:
        print("[BackseatAI] Sidebar: botao 'Configuracoes' clicado.", flush=True)
        QTimer.singleShot(0, self._open_settings)

    def _open_settings(self) -> None:
        try:
            print("[BackseatAI] _open_settings: entrada.", flush=True)
            # Se ja existe e esta visivel, traz para frente
            if self._settings_dialog is not None:
                print("[BackseatAI] _open_settings: dialog ja existe, trazendo para frente.", flush=True)
                # A instância é REUTILIZADA: recarrega o estado persistido (e o
                # baseline de rollback) antes de exibir. Sem isto, um Cancelar
                # na reabertura reverteria, em memória, slots/cores salvos na
                # sessão anterior - e o próximo ``config.save()`` de outra
                # origem apagaria de vez os bloquinhos salvos.
                self._settings_dialog.reload_from_config()
                self._settings_dialog.show()
                self._settings_dialog.raise_()
                self._settings_dialog.activateWindow()
                return

            # Cria novo dialog (parent=None para nao ficar preso ao tray)
            print("[BackseatAI] _open_settings: criando novo SettingsDialog.", flush=True)
            dlg = SettingsDialog(self.config, self.os, parent=None)
            dlg.setWindowFlags(Qt.Window | Qt.WindowStaysOnTopHint)
            dlg.position_changed.connect(self.sidebar.apply_settings)
            # Hot-reload do tema (modo Ilha/Gota + cores) enquanto o usuário ajusta.
            dlg.style_changed.connect(self.sidebar.apply_settings)
            dlg.test_voice_requested.connect(self._test_voice_profile)
            # Pausa/retoma o listener global enquanto o usuario grava o atalho.
            dlg.hotkey_recording_started.connect(self._pause_hotkeys)
            dlg.hotkey_recording_finished.connect(self._resume_hotkeys)
            # Botao "Verificar atualizacoes agora" na aba Geral.
            dlg.check_updates_requested.connect(
                lambda: self._request_update_check(manual=True)
            )
            # Conecta accepted para aplicar as alteracoes apos salvar
            dlg.accepted.connect(self.apply_settings)
            self._settings_dialog = dlg  # referencia forte para nao ser coletado pelo GC
            # Reaplica o último status de atualização (ex.: diagnóstico anti-loop
            # gerado antes de o diálogo existir).
            if self._last_update_status and hasattr(dlg, "set_update_status"):
                dlg.set_update_status(self._last_update_status)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            print("[BackseatAI] _open_settings: SettingsDialog exibido.", flush=True)
        except Exception:
            print("[BackseatAI] _open_settings: ERRO ao abrir configuracoes.", flush=True)
            traceback.print_exc()

    # ------------------------------------------------------------------ #
    # Handlers da sidebar (interatividade)
    # ------------------------------------------------------------------ #
    def _on_sidebar_stealth(self, checked: bool) -> None:
        print(f"[BackseatAI] Sidebar: stealth toggled -> {checked}", flush=True)
        self.config.set("stealth_mode", bool(checked))
        if checked:
            self.audio.cancel_tts()
        threading.Thread(
            target=_save_config_safe, args=(self.config,), daemon=True, name="BackseatConfigSave"
        ).start()
        # Atualiza o botão da bandeja se estiver checkable
        if self.tray.act_stealth is not None:
            self.tray.act_stealth.setChecked(bool(checked))
        self.update_state.emit("idle")

    def _on_sidebar_command(self, text: str) -> None:
        print(f"[BackseatAI] Sidebar: comando digitado -> {text}", flush=True)
        self._last_command_typed = True
        self._process_command(text)

    def _on_sidebar_mic(self) -> None:
        print("[BackseatAI] Sidebar: botão microfone clicado.", flush=True)
        self.command_text.emit("__MIC__")

    # ------------------------------------------------------------------ #
    # Atalho global de escuta manual (configuravel)
    # ------------------------------------------------------------------ #
    def _start_hotkeys(self) -> None:
        """Inicia o ``GlobalHotKeys`` com o atalho definido em config.json.

        String vazia desativa o listener; ``<alt>+<space>`` hardcoded foi
        removido -- apenas o atalho escolhido pelo usuario e registrado.
        """
        hotkey_str = normalize_hotkey_string(
            self.config.get("manual_listen_hotkey", "<ctrl>+<space>")
        )
        if not hotkey_str:
            print("[BackseatAI] Atalho de escuta manual desativado.", flush=True)
            return

        def run():
            try:
                from pynput.keyboard import GlobalHotKeys

                hotkeys = GlobalHotKeys({hotkey_str: self._on_hotkey})
                self._hotkeys = hotkeys
                with hotkeys:
                    hotkeys.join()
            except Exception as exc:
                self.notify_tray.emit("BackseatAI", f"Erro no atalho global: {exc}")

        self._hotkey_thread = threading.Thread(target=run, daemon=True)
        self._hotkey_thread.start()
        print(f"[BackseatAI] Atalho de escuta manual registrado: {hotkey_str}", flush=True)

    def _reload_hotkeys(self) -> None:
        """Para o listener antigo com seguranca e inicia o novo (sem reiniciar)."""
        if self._hotkeys is not None:
            try:
                self._hotkeys.stop()
            except Exception:
                pass
        if self._hotkey_thread is not None and self._hotkey_thread.is_alive():
            self._hotkey_thread.join(timeout=1.0)
        self._hotkeys = None
        self._hotkey_thread = None
        self._hotkeys_paused = False
        self._start_hotkeys()

    def _pause_hotkeys(self) -> None:
        """Ignora disparos do atalho enquanto o usuario grava um novo combo."""
        self._hotkeys_paused = True
        print("[BackseatAI] Listener de atalho pausado (gravacao de atalho).", flush=True)

    def _resume_hotkeys(self) -> None:
        self._hotkeys_paused = False

    def _on_hotkey(self) -> None:
        if self._hotkeys_paused:
            return
        self.command_text.emit("__HOTKEY__")

    # ------------------------------------------------------------------ #
    # Processamento de comando (voz ou texto)
    # ------------------------------------------------------------------ #
    def _power_controller(self):
        """``PowerController`` (ausente em fakes/legado de testes)."""
        return _power_controller_of(self)

    def _cancel_pending_power(self, reason: str) -> None:
        """Cancela confirmação de energia pendente ao abrir nova escuta."""
        _cancel_pending_power_of(self, reason)

    def _on_command_voice(self, text: str) -> None:
        if text == "__HOTKEY__":
            _cancel_pending_power_of(self, "hotkey")
            self.audio.trigger_listening(is_follow_up=False, origin="hotkey")
            return
        if text == "__MIC__":
            _cancel_pending_power_of(self, "mic_button")
            self.audio.trigger_listening(is_follow_up=False, origin="ui")
            return
        self._process_command(text)

    def _on_audio_command_captured(self, wav_payload, fallback_text: str = "") -> None:
        """Inicia a transcrição no worker, sem enviar wake-word isolada ao modelo."""
        self._process_audio_command(wav_payload, fallback_text)

    def _process_audio_command(self, wav_payload, fallback_text: str = "") -> None:
        """Processa o comando de voz capturado.

        ``wav_payload`` pode ser o PCM int16 bruto entregue por
        ``AudioEngine._finish_capture`` (pré-processado aqui, no worker) ou um
        WAV ``bytes`` já pronto (chamadores legados/testes) — retrocompatível.
        """
        self._last_command_text = ""
        self._last_command_typed = False
        self.update_state.emit("processing")

        def worker():
            BackseatController._busy = True
            turn_id = self._turn_id
            command_start = time.perf_counter()
            prep_ms = 0.0
            stt_ms = 0.0
            router_ms = 0.0
            llm_ms = 0.0
            tool_exec_ms = 0.0
            llm_attempts = 0
            skip_tts = False
            wav_bytes = b""
            try:
                if isinstance(wav_payload, (bytes, bytearray, memoryview)):
                    wav_bytes = bytes(wav_payload)
                else:
                    # Noise reduction + passa-alta + ganho + padding + WAV saem
                    # da thread de captura e passam a ser medidos aqui.
                    prep_start = time.perf_counter()
                    try:
                        wav_bytes = self.audio.prepare_wav_for_stt(wav_payload) or b""
                    except Exception as prep_exc:
                        print(f"[Audio] Falha no pré-processamento do áudio: {prep_exc}", flush=True)
                        wav_bytes = b""
                    prep_ms = (time.perf_counter() - prep_start) * 1000.0
                    if wav_bytes:
                        # Gravação de debug em best-effort, já fora da captura.
                        try:
                            self.audio._save_debug_capture(wav_bytes)
                        except Exception:
                            pass
                stt_start = time.perf_counter()
                transcript = self.stt.transcribe(wav_bytes)
                stt_ms = (time.perf_counter() - stt_start) * 1000.0
                if transcript is not None:
                    transcript = self.stt.clean_transcript(transcript)
                    power = _power_controller_of(self)
                    if power is not None and power.awaiting_answer():
                        # Resposta da confirmação de energia: NUNCA vai ao
                        # FastCommandRouter nem ao Gemini (parser estrito).
                        consumed = power.handle_transcript(transcript or "")
                        if transcript:
                            self._last_command_text = transcript.strip()
                            self.update_response.emit(f"Você: {transcript.strip()}")
                        if self.audio.state == "processing":
                            self.audio._set_state("idle")
                            self.audio._reset_capture()
                        if consumed:
                            return
                    if not transcript:
                        print("[BackseatAI] Apenas wake word detectada, ignorando.", flush=True)
                        self.audio._set_state("idle")
                        self.audio._reset_capture()
                        return
                if transcript and transcript.strip():
                    transcript = transcript.strip()
                    self._last_command_text = transcript
                    self._last_command_typed = False
                    print(f"[STT] Transcrição: {transcript}", flush=True)
                    self.update_response.emit(f"Você: {transcript}")
                    route_start = time.perf_counter()
                    handled, resposta, skip_tts = self.fast_router.route(transcript)
                    router_ms = (time.perf_counter() - route_start) * 1000.0
                    if handled:
                        _log_event(f"[FastPath] Executado localmente em {router_ms:.1f}ms")
                    else:
                        llm_start = time.perf_counter()
                        resposta = self.brain.ask(transcript)
                        llm_ms = float(self.brain._last_metrics.get("llm_ms", (time.perf_counter() - llm_start) * 1000.0))
                        llm_attempts = int(self.brain._last_metrics.get("attempts", 0))
                        tool_exec_ms = float(self.brain._last_metrics.get("tool_exec_ms", 0.0))
                elif transcript is None:
                    power = _power_controller_of(self)
                    if power is not None and power.awaiting_answer():
                        # Sem transcrição durante a confirmação (ex.: STT
                        # multimodal/desligado): cancela por segurança.
                        power.handle_transcript(None)
                        if self.audio.state == "processing":
                            self.audio._set_state("idle")
                            self.audio._reset_capture()
                        return
                    route_start = time.perf_counter()
                    if (self.config.get("stt_provider", "auto") in {"auto", "deepgram", "groq", "gemini_audio"}
                            or self.config.get("use_multimodal_audio", True)) and str(self.config.get("gemini_api_key", "")).strip():
                        llm_start = time.perf_counter()
                        resposta = self.brain.ask_audio(wav_bytes, fallback_text=fallback_text)
                        llm_ms = float(self.brain._last_metrics.get("llm_ms", (time.perf_counter() - llm_start) * 1000.0))
                        llm_attempts = int(self.brain._last_metrics.get("attempts", 0))
                        tool_exec_ms = float(self.brain._last_metrics.get("tool_exec_ms", 0.0))
                    else:
                        resposta = "Não consegui transcrever o comando de voz. Tente novamente."
                else:
                    return
            except Exception as exc:
                print(f"[BackseatAI] Falha no pipeline de voz: {exc}", flush=True)
                traceback.print_exc()
                resposta = "Não consegui transcrever o comando de voz. Tente novamente."
            finally:
                BackseatController._busy = False
                self._perf_metrics = {
                    "vad_ms": float(getattr(self.audio, "_last_vad_ms", 0.0)),
                    "prep_ms": prep_ms,
                    "encode_ms": float(getattr(self.audio, "_last_audio_encode_ms", 0.0)),
                    "stt_ms": stt_ms,
                    "route_ms": router_ms,
                    "llm_ms": llm_ms,
                    "tool_exec_ms": tool_exec_ms,
                    "attempts": llm_attempts,
                    "start": command_start,
                }
            if turn_id != self._turn_id:
                print("[BackseatAI] Turno interrompido; resposta de voz descartada.", flush=True)
                return
            self.command_response_ready.emit(resposta, skip_tts)

        threading.Thread(target=worker, daemon=True, name="BackseatVoiceCommand").start()

    def _process_command(self, user_text: str) -> None:
        if user_text == "__HOTKEY__":
            _cancel_pending_power_of(self, "hotkey")
            self.audio.trigger_listening(is_follow_up=False, origin="hotkey")
            return
        if user_text == "__MIC__":
            _cancel_pending_power_of(self, "mic_button")
            self.audio.trigger_listening(is_follow_up=False, origin="ui")
            return
        if not user_text:
            return
        power = _power_controller_of(self)
        if power is not None and power.cancel_pending("typed_input", speak_feedback=False):
            # Confirmação de energia é obrigatoriamente por VOZ: texto digitado
            # cancela por segurança (e nunca é interpretado como "sim").
            self.update_response.emit(f"Você: {user_text}")
            self._on_brain_response(
                "Confirmação por voz cancelada. Se ainda quiser desligar ou "
                "reiniciar, peça novamente.",
                False,
            )
            return
        self.audio._last_audio_encode_ms = 0.0
        self._last_command_text = user_text
        if not self._last_command_typed:
            self.update_response.emit(f"Você: {user_text}")
        self.update_state.emit("processing")

        def worker():
            BackseatController._busy = True
            turn_id = self._turn_id
            command_start = time.perf_counter()
            router_ms = 0.0
            llm_ms = 0.0
            tool_exec_ms = 0.0
            llm_attempts = 0
            skip_tts = False
            try:
                route_start = time.perf_counter()
                handled, resposta, skip_tts = self.fast_router.route(user_text)
                router_ms = (time.perf_counter() - route_start) * 1000.0
                if handled:
                    _log_event(f"[FastPath] Executado localmente em {router_ms:.1f}ms")
                else:
                    llm_start = time.perf_counter()
                    resposta = self.brain.ask(user_text)
                    llm_ms = float(self.brain._last_metrics.get("llm_ms", (time.perf_counter() - llm_start) * 1000.0))
                    llm_attempts = int(self.brain._last_metrics.get("attempts", 0))
                    tool_exec_ms = float(self.brain._last_metrics.get("tool_exec_ms", 0.0))
            except Exception as exc:  # pragma: no cover
                resposta = f"Erro: {exc}"
            finally:
                BackseatController._busy = False
                self._perf_metrics = {
                    "vad_ms": 0.0,
                    "encode_ms": float(getattr(self.audio, "_last_audio_encode_ms", 0.0)),
                    "stt_ms": 0.0,
                    "route_ms": router_ms,
                    "llm_ms": llm_ms,
                    "tool_exec_ms": tool_exec_ms,
                    "attempts": llm_attempts,
                    "start": command_start,
                }
            if turn_id != self._turn_id:
                print("[BackseatAI] Turno interrompido; resposta descartada.", flush=True)
                return
            self.command_response_ready.emit(resposta, skip_tts)

        threading.Thread(target=worker, daemon=True).start()

    command_response_ready = Signal(str, bool)

    def _on_brain_response(self, resposta: str, skip_tts: bool = False) -> None:
        self.update_response.emit(resposta)
        if should_show_log(self._last_command_text, resposta, typed_command=self._last_command_typed):
            self.sidebar.show_log()
        self._last_command_typed = False
        stealth = bool(self.config.get("stealth_mode", False))
        power = _power_controller_of(self)
        prompt_pending = power is not None and power.has_unarmed_prompt()
        if stealth:
            self.notify_tray.emit(
                self.config.get("assistant_name", "BackseatAI"), resposta
            )
            self._print_perf()
            # Stealth não fala: ``speak()`` retorna 0 sem passar por
            # "speaking"/``speaking_finished``, então nada devolveria a UI ao
            # ocioso e a sanfona ficaria presa em "processing" (pensando) até o
            # usuário falar "pare". Espelha o ramo de ``skip_tts`` abaixo.
            if getattr(self.audio, "state", "idle") == "processing":
                self.audio._set_state("idle")
            if getattr(self.audio, "state", "idle") != "speaking":
                self.update_state.emit("idle")
            if prompt_pending:
                # Sem fala não há confirmação por voz: cancela por segurança.
                power.arm_prompt_generation(0)
        elif not skip_tts:
            # Durante a pergunta de confirmação de energia o follow-up fica
            # desligado: quem abre a escuta (10 s, sem wake-word) é o
            # PowerController, via speaking_completed.
            open_follow_up = (
                bool(self.config.get("follow_up_enabled", False)) and not prompt_pending
            )
            generation = self.audio.speak(resposta, open_follow_up=open_follow_up)
            if prompt_pending:
                power.arm_prompt_generation(generation)
        else:
            self._print_perf()
            if prompt_pending:
                power.arm_prompt_generation(0)
            if self.audio.state != "speaking":
                self.update_state.emit("idle")

    def _on_power_speak_requested(self, text: str) -> None:
        """Falas curtas do controle de energia (feedback/agendamento/erro)."""
        if not text:
            return
        self.update_response.emit(text)
        if self.config.get("stealth_mode", False):
            self.notify_tray.emit(
                self.config.get("assistant_name", "BackseatAI"), text
            )
            return
        self.audio.speak(text, open_follow_up=False)

    def _test_voice_profile(self, profile_id: str) -> None:
        if profile_id not in VOICE_PRESETS:
            return
        if self.config.get("stealth_mode", False):
            self.notify_tray.emit(
                self.config.get("assistant_name", "BackseatAI"),
                "Desative o Modo Silencioso para testar a voz.",
            )
            return
        self.audio.speak(
            "Olá, sistemas operacionais. Testando este perfil de voz.",
            open_follow_up=False,
            profile_id=profile_id,
        )

    def _on_audio_state(self, state: str) -> None:
        self.update_state.emit(state)
        if state == "speaking":
            self._follow_up_timer.stop()

    def _on_audio_speaking_finished(self) -> None:
        self.update_state.emit("idle")

    def _on_interrupt_requested(self) -> None:
        """Descarta a resposta em voo (Gemini/TTS) quando o usuário interrompe.

        Incrementa o token de turno: o worker que estiver sintetizando/consultando
        o modelo percebe que ficou obsoleto e nunca dispara TTS tardio.
        """
        self._turn_id += 1
        self._follow_up_timer.stop()
        power = _power_controller_of(self)
        if power is not None:
            try:
                power.on_interrupt()
            except Exception as exc:
                print(f"[Power] Falha ao cancelar confirmação no barge-in: {exc}", flush=True)
        print("[BackseatAI] Interrupção: resposta em voo descartada.", flush=True)
        self.update_state.emit("idle")

    def _print_perf(self, tts_ttfa_ms: float = 0.0, total_to_audio_ms: float | None = None,
                    tts_cache: str = "miss") -> None:
        """Imprime uma linha [Perf] única e completa por comando."""
        metrics = getattr(self, "_perf_metrics", None)
        if not metrics:
            return
        self._perf_metrics = {}
        total = f"{total_to_audio_ms:.0f}ms" if total_to_audio_ms is not None else "n/a"
        audio = getattr(self, "audio", None)
        tts_attempts = int(getattr(audio, "_last_tts_attempts", 0) or 0)
        tts_retry_ms = float(getattr(audio, "_last_tts_retry_ms", 0.0) or 0.0)
        tts_detail = f"tts_attempts={tts_attempts}"
        if tts_retry_ms > 0:
            tts_detail += f"/retry={tts_retry_ms:.0f}ms"
        print(
            f"[Perf] vad={metrics.get('vad_ms', 0.0):.0f}ms | prep={metrics.get('prep_ms', 0.0):.0f}ms | "
            f"encode={metrics.get('encode_ms', 0.0):.0f}ms | "
            f"stt={metrics.get('stt_ms', 0.0):.0f}ms | route={metrics.get('route_ms', 0.0):.0f}ms | "
            f"llm={metrics.get('llm_ms', 0.0):.0f}ms | tool={metrics.get('tool_exec_ms', 0.0):.0f}ms | "
            f"tts_ttfa={tts_ttfa_ms:.0f}ms | total_to_audio={total} | tts_cache={tts_cache} | "
            f"{tts_detail}",
            flush=True,
        )

    def _on_first_audio_played(self, ttfa_ms: int, cache: str) -> None:
        """Consolida o [Perf] no momento em que o 1º áudio do TTS começa a tocar."""
        metrics = getattr(self, "_perf_metrics", None) or {}
        start = metrics.get("start")
        total = (time.perf_counter() - start) * 1000.0 if start else None
        self._print_perf(tts_ttfa_ms=float(ttfa_ms), total_to_audio_ms=total, tts_cache=cache)

    def _on_speaking_finished(self) -> None:
        if not self.config.get("stealth_mode", False):
            self._schedule_follow_up(int(self.config.get("follow_up_seconds", 6)))
        self.update_state.emit("idle")

    def _follow_up_stop(self) -> None:
        if not self.config.get("follow_up_enabled", False):
            return
        power = _power_controller_of(self)
        if power is not None and power.awaiting_confirmation():
            return  # a escuta de confirmação é exclusiva do PowerController
        self.audio.trigger_listening(is_follow_up=True, origin="follow_up")

    def _schedule_follow_up(self, seconds: int = 0) -> None:
        if not self.config.get("follow_up_enabled", False):
            return
        # O follow-up abre o microfone logo após o TTS (com um curto cooldown
        # antieco), em vez de esperar `follow_up_seconds` para só então ouvir.
        # `follow_up_seconds` é aplicado como tempo máximo de espera por fala
        # em AudioEngine._begin_listening.
        self._follow_up_timer.start(FOLLOW_UP_COOLDOWN_MS)

    # ------------------------------------------------------------------ #
    # Alertas de timer / pomodoro
    # ------------------------------------------------------------------ #
    def _on_timer_alert(self, tipo: str, mensagem: str) -> None:
        threading.Thread(target=self.audio.play_alert_melody, daemon=True, name="BackseatTimerAlertAudio").start()
        self.update_response.emit(mensagem)
        if should_show_log("timers", mensagem, informative_tool=True):
            self.sidebar.show_log()

    # ------------------------------------------------------------------ #
    # Stealth
    # ------------------------------------------------------------------ #
    def _on_stealth_changed(self, enabled: bool) -> None:
        if enabled:
            self.audio.cancel_tts()
        self.update_state.emit("idle")

    def _on_stealth_tray(self, checked: bool) -> None:
        self.config.set("stealth_mode", checked)
        if checked:
            self.audio.cancel_tts()
        threading.Thread(
            target=_save_config_safe, args=(self.config,), daemon=True, name="BackseatConfigSave"
        ).start()

    # ------------------------------------------------------------------ #
    # Aplicacao de configuracoes (salvo no SettingsDialog)
    # ------------------------------------------------------------------ #
    def _tts_signature(self) -> tuple[str, str, str]:
        """Identidade da voz/ritmo aplicados (chave do cache de TTS)."""
        return (
            str(self.config.get("tts_voice", "") or ""),
            str(self.config.get("tts_profile", "") or ""),
            str(self.config.get("tts_rate", "") or ""),
        )

    def apply_settings(self) -> None:
        name = self.config.get("assistant_name", "BackseatAI")
        self.app.setApplicationName(name)
        self.app.setWindowIcon(self.tray._current_icon())
        self._sync_api_keys_to_environment()
        self.brain.reload()
        self.stt.reload()
        self.spotify.reset_client()
        self.audio.reload_engines()
        self._reload_hotkeys()
        tts_signature = self._tts_signature()
        if tts_signature != self._applied_tts_signature:
            self._applied_tts_signature = tts_signature
            try:
                self.audio.invalidate_tts_cache(restart_warmup=True)
            except Exception as exc:
                print(f"[Audio] Falha ao invalidar o cache de TTS: {exc}", flush=True)
        if self.config.get("stealth_mode", False):
            self.audio.cancel_tts()
        self.sidebar.apply_settings()
        self.tray.apply_settings()
        self.audio.state_changed.emit(self.audio.state)
        self.notify_tray.emit(
            name, f"Configuracoes aplicadas. Assistente: {name}"
        )

    # ------------------------------------------------------------------ #
    # Auto-update
    # ------------------------------------------------------------------ #
    def _connect_update_signals(self) -> None:
        self.updater.update_available.connect(self._on_update_available)
        self.updater.up_to_date.connect(self._on_up_to_date)
        self.updater.check_failed.connect(self._on_check_failed)
        self.updater.update_blocked.connect(self._on_update_blocked)

    def _request_update_check(self, manual: bool = True) -> None:
        self.updater.check_for_updates(manual=manual)

    def _log(self, message: str) -> None:
        print(f"[BackseatAI] {message}", flush=True)

    def _on_update_available(self, release, manual: bool) -> None:
        self._update_release = release
        try:
            self.tray.set_update_available(release.version)
        except Exception:
            pass
        if manual:
            self._set_settings_update_status(f"Nova versão disponível: v{release.version}")
        self._log(f"Atualização disponível: v{release.version}")
        self._open_update_dialog(release)

    def _on_up_to_date(self, current_version: str, manual: bool) -> None:
        # Check automatico: silencioso (apenas log). Manual: feedback na UI.
        self._log(f"Versão atual (v{current_version}) é a mais recente.")
        if manual:
            self._set_settings_update_status(
                f"Você já está na versão mais recente (v{current_version})."
            )
            self.notify_tray.emit(
                "BackseatAI", f"Você já está na versão mais recente (v{current_version})."
            )

    def _on_check_failed(self, message: str, manual: bool) -> None:
        # Check automatico: apenas log (sem popup de erro / spam na bandeja).
        self._log(f"Verificação de atualizações: {message}")
        if manual:
            self._set_settings_update_status(message)
            self.notify_tray.emit("BackseatAI", f"Atualizações: {message}")

    def _on_update_blocked(self, release, message: str, manual: bool) -> None:
        """Trava anti-loop: a tentativa anterior não mudou a versão em execução.

        Nunca reabre o popup automaticamente (isso alimentaria o loop baixar →
        fechar → reabrir → popup). Sempre registra/loga e mostra o diagnóstico;
        no check manual abre o diálogo em modo bloqueado (só Release).
        """
        self._update_release = release
        self._log(message)
        self._set_settings_update_status(message)
        self.notify_tray.emit("BackseatAI", message)
        if manual:
            self._open_update_dialog(release, blocked_message=message)

    def _set_settings_update_status(self, text: str) -> None:
        self._last_update_status = str(text or "")
        dlg = self._settings_dialog
        if dlg is not None and hasattr(dlg, "set_update_status"):
            try:
                dlg.set_update_status(text)
            except Exception:
                pass

    def _open_update_dialog(self, release, blocked_message: str = "") -> None:
        # Se o dialogo ja estiver aberto, apenas o traz para frente.
        if self._update_dialog is not None:
            try:
                self._update_dialog.show()
                self._update_dialog.raise_()
                self._update_dialog.activateWindow()
                return
            except Exception:
                self._update_dialog = None

        dlg = UpdateDialog(
            release,
            self.updater.current_version,
            parent=None,
            blocked_message=blocked_message,
        )
        dlg.setWindowFlags(Qt.Window | Qt.WindowStaysOnTopHint)
        dlg.download_requested.connect(lambda: self.updater.download(release))
        dlg.cancel_requested.connect(self.updater.cancel_download)
        dlg.skip_requested.connect(lambda: self._skip_update(release.version))
        dlg.apply_requested.connect(self._apply_downloaded_update)
        self.updater.download_progress.connect(dlg.set_download_progress)
        self.updater.download_finished.connect(dlg.on_download_finished)
        self.updater.download_failed.connect(dlg.on_download_failed)
        self._update_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _skip_update(self, version: str) -> None:
        self.config.set("skipped_update_version", version)
        threading.Thread(
            target=_save_config_safe, args=(self.config,), daemon=True, name="BackseatConfigSave"
        ).start()
        self._log(f"Atualização v{version} ignorada pelo usuário.")

    def _apply_downloaded_update(self, asset_path: str) -> None:
        """Encerra recursos sincronamente e aplica o update já verificado.

        Libera microfone/threads/DLLs antes da substituição e sai limpo. No
        Windows o Inno Setup (desacoplado) inicia a atualização silenciosa; no
        Linux o helper POSIX desacoplado espera este PID encerrar, troca o
        bundle atomicamente (com rollback) e relança o novo binário.
        """
        self._log(f"Aplicando atualização a partir de {asset_path}")
        self._shutdown_started = True
        try:
            self._follow_up_timer.stop()
        except Exception:
            pass
        try:
            if self._hotkeys is not None:
                self._hotkeys.stop()
        except Exception:
            pass
        try:
            if self._hotkey_thread is not None and self._hotkey_thread.is_alive():
                self._hotkey_thread.join(timeout=1.0)
        except Exception:
            pass
        try:
            self.timers.shutdown()
        except Exception:
            pass
        try:
            power = _power_controller_of(self)
            if power is not None:
                power.shutdown()
        except Exception:
            pass
        try:
            self.audio.stop()
        except Exception:
            pass
        try:
            if self.tray._tray is not None:
                self.tray._tray.hide()
        except Exception:
            pass
        try:
            self.sidebar.close()
        except Exception:
            pass

        # Windows: alvo explícito (/DIR) = pasta do executável em execução (paridade
        # com o helper Linux) e log do Inno no diretório persistente de logs. No
        # Linux mantém-se exatamente o comportamento anterior (log no tmp).
        if sys.platform == "win32":
            install_dir = windows_install_dir()
            log_path = installer_log_path()
        else:
            install_dir = None
            log_path = None
        try:
            apply_downloaded_update_asset(
                asset_path, log_path=log_path, install_dir=install_dir
            )
        except Exception as exc:
            self._log(f"Falha ao aplicar a atualização: {exc}")
            log_update_event(f"falha ao disparar o instalador: {exc}")
            return

        # Trava anti-loop: registra a tentativa de forma SÍNCRONA antes de
        # encerrar. Se o app reabrir na MESMA versão, o boot seguinte não reabre
        # o popup e mostra o diagnóstico com o resumo do log do Inno.
        self._record_update_attempt(asset_path, log_path)

        # O instalador (Windows) / helper (Linux) já foi disparado de forma
        # desacoplada. NUNCA encerramos o processo ANTES do lançamento (isso
        # mataria o processo antes de iniciar o update). Agora agendamos um
        # fallback de encerramento forçado (caso threads de áudio/VAD/
        # openWakeWord/pynput segurem o processo após o quit) e saímos do loop
        # gráfico. No Linux, o helper só troca o bundle depois que este PID
        # morre de fato, liberando áudio/microfone/Qt/lock.
        self._schedule_force_exit()
        self.app.quit()

    def _record_update_attempt(self, asset_path, log_path=None) -> None:
        """Grava ``pending_update``/``update_attempts`` ANTES de encerrar.

        Precisa ser síncrono: o fallback ``os._exit`` mata o processo em até 2 s,
        então uma gravação assíncrona (thread) poderia se perder. A persistência
        é o insumo da trava anti-loop de ``core.updater.pending_update_block``.
        """
        target = str(getattr(self._update_release, "version", "") or "")
        # Reinicia o contador ao trocar de versão-alvo (falhas antigas nunca
        # acumulam para a versão nova); cresce só para a MESMA versão-alvo.
        attempts = next_update_attempts(self.config, target)
        self.config.set(
            "pending_update",
            {
                "target": target,
                "from_version": CURRENT_VERSION,
                "ts": time.time(),
                "installer": str(asset_path),
                "log_path": str(log_path) if log_path else "",
                "notified": False,
            },
        )
        self.config.set("update_attempts", attempts)
        _save_config_safe(self.config)
        log_update_event(
            f"pending_update recorded: from={CURRENT_VERSION} target={target or '?'} "
            f"attempts={attempts} installer={asset_path} log={log_path or '-'}"
        )

    def _schedule_force_exit(self, delay_seconds: float = 2.0) -> None:
        """Agenda encerramento forçado do processo APÓS lançar o instalador.

        ``QApplication.quit()`` apenas sai do loop de eventos; se threads
        daemon de áudio/VAD/openWakeWord/pynput mantiverem o processo vivo, o
        ``BackseatAI.exe`` continuaria travando arquivos para o Inno Setup. Este
        fallback encerra o processo com ``os._exit(0)`` — e só age em binário
        congelado (``sys.frozen``), para nunca derrubar a suíte ``unittest``.
        """
        if not getattr(sys, "frozen", False):
            return
        try:
            timer = threading.Timer(delay_seconds, os._exit, args=(0,))
            timer.daemon = True
            timer.start()
        except Exception as exc:  # noqa: BLE001 - best effort, nunca trava o update
            self._log(f"Falha ao agendar encerramento forçado: {exc}")

    # ------------------------------------------------------------------ #
    # Encerramento ordenado
    # ------------------------------------------------------------------ #
    def shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        # Cancela download ativo do updater, se houver.
        try:
            if getattr(self.updater, "is_downloading", False):
                self.updater.cancel_download()
        except Exception:
            pass
        self._follow_up_timer.stop()
        if self.tray._tray is not None:
            self.tray._tray.hide()
        self.sidebar.close()

        # Fechamento de streams e joins podem bloquear a thread gráfica; mova
        # a finalização para um worker daemon e encerre o Qt ao terminar.
        def cleanup() -> None:
            if self._hotkeys is not None:
                self._hotkeys.stop()
            self.timers.shutdown()
            try:
                power = _power_controller_of(self)
                if power is not None:
                    power.shutdown()
            except Exception:
                pass
            self.audio.stop()
            if self._hotkey_thread is not None and self._hotkey_thread.is_alive():
                self._hotkey_thread.join(timeout=1.0)
            self.app.quit()

        threading.Thread(target=cleanup, daemon=True, name="BackseatShutdown").start()

def main() -> None:
    # Smoke test do binário congelado (usado no CI headless Linux/Windows):
    # imprime a versão e sai SEM inicializar QApplication/áudio/tray. Precisa
    # ficar antes de qualquer import pesado de UI para rodar sem display.
    if "--version" in sys.argv[1:]:
        from core.version import __version__

        # Build ``--windowed`` no Windows pode ter ``sys.stdout`` em ``None``
        # (sem console): nunca deixar o smoke test estourar ``AttributeError``.
        if sys.stdout is not None:
            print(f"BackSeatAI {__version__}")
        raise SystemExit(0)

    from core import win_runtime

    # Windows: define a identidade do app (Menu Iniciar / barra de tarefas)
    # ANTES de criar o QApplication.
    win_runtime.set_app_user_model_id()
    # Build ``--windowed``: sem console, ``stdout``/``stderr`` vêm None; redireciona
    # para um log persistente (evita ``print`` em stream fechado).
    log_stream = win_runtime.redirect_standard_streams()
    # Diagnóstico de crash: um segfault C++/Qt futuro imprime o stack completo no
    # stderr (ou no log em ``--windowed``) em vez de morrer silenciosamente.
    _enable_faulthandler()
    # Exceções não tratadas: log + aviso nativo (apenas quando congelado).
    win_runtime.install_excepthook(log_stream)
    # Blindagem de dev: em modo não congelado instala um hook leve que imprime o
    # traceback no stderr e tenta registrá-lo em ``logs/backseatai.log``.
    _install_dev_excepthook()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    controller = BackseatController(app)
    # Referência forte para evitar GC desconectar sinais entre componentes
    app._controller = controller  # type: ignore[attr-defined]

    # Conecta resposta do brain ao manipulador de UI
    controller.command_response_ready.connect(controller._on_brain_response)

    # Abre a sidebar ao iniciar
    controller.sidebar.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()