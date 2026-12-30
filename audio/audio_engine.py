from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import math
import importlib
import io
import os
import queue
import re
import socket
import threading
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
import sounddevice as sd
from PySide6.QtCore import QObject, QTimer, Signal

import aiohttp
import edge_tts
import miniaudio
from audio.vad_engine import NeuralVAD
from audio.wake_word_engine import WakeWordDetector
from audio.stop_word_engine import StopWordDetector

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512

VOICE_PRESETS = {
    "female_natural": {
        "label": "Feminina (Natural)",
        "voice": "pt-BR-FranciscaNeural",
        "rate": "+0%",
        "pitch": "+0Hz",
        "fallback": "pt-BR-ThalitaMultilingualNeural",
    },
    "male_natural": {
        "label": "Masculina (Natural)",
        "voice": "pt-BR-AntonioNeural",
        "rate": "+0%",
        "pitch": "+0Hz",
        "fallback": "pt-BR-FranciscaNeural",
    },
    "jarvis": {
        "label": "Estilo J.A.R.V.I.S.",
        "voice": "pt-BR-AntonioNeural",
        "rate": "-8%",
        "pitch": "-4Hz",
        "fallback": "pt-BR-FranciscaNeural",
    },
    "vision": {
        "label": "Estilo Visão",
        "voice": "pt-BR-FranciscaNeural",
        "rate": "-5%",
        "pitch": "+2Hz",
        "fallback": "pt-BR-AntonioNeural",
    },
}


def pcm_to_wav(pcm: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(np.asarray(pcm, dtype=np.int16).tobytes())
    return buffer.getvalue()


class AudioEngine(QObject):
    state_changed = Signal(str)
    mute_changed = Signal(bool)
    audio_level_changed = Signal(float)
    command_recognized = Signal(str)
    # Payload: PCM int16 bruto (np.ndarray) capturado pelo motor, ou bytes de um
    # WAV já pronto (chamadores legados/testes). O pré-processamento pesado
    # (noise reduction/passa-alta) roda no worker do controller, nunca na thread
    # de captura.
    audio_command_captured = Signal(object, str)
    status_message = Signal(str)
    speaking_finished = Signal()
    # Emitido no finally de _tts_thread SOMENTE quando o turno ainda é o atual e
    # a fala terminou sem cancelamento/erro, com a geração do TTS. Usado pela
    # confirmação de energia (não altera speaking_finished nem cancel_tts).
    speaking_completed = Signal(int)
    follow_up_open_requested = Signal(int)
    # Emitido quando uma stop-word direta ou a wake word interrompe o raciocínio
    # (Gemini em voo) ou a fala (TTS). O controller usa isso para descartar a
    # resposta em andamento.
    interrupt_requested = Signal()
    # Emitido quando o 1º áudio do TTS começa a tocar: (ttfa_ms, "hit"|"miss").
    first_audio_played = Signal(int, str)

    # Curto cooldown (s) armado no detector de wake word após o término do TTS,
    # evitando que o eco residual da resposta dispare uma nova escuta.
    POST_TTS_WAKE_COOLDOWN = 0.5
    # Guarda anti-bipe (s) após abrir a escuta: o chime dura ~85 ms
    # (35 ms + 50 ms em ``play_chime``); 120 ms evita que o bipe dispare o VAD
    # sem atrasar o começo da fala (os frames seguem preservados no pre-roll).
    _CHIME_GUARD_SECONDS = 0.120
    # Pico int16 abaixo disto = áudio praticamente silencioso (descarta antes do STT).
    _MIN_STT_PEAK = 60
    # Limite de entradas no cache de TTS em disco (LRU real por mtime, tocado
    # no hit por ``os.utime``). 150 slots comportam o warmup (~47 frases) e
    # ainda deixam folga para as respostas dinâmicas do modelo.
    _TTS_CACHE_MAX = 150
    # Timeouts/retry do edge-tts (v1.4.0): ``connect_timeout``/``receive_timeout``
    # curtos falham rápido em socket morto. ``max_retries=0`` desliga o retry
    # INTERNO (silencioso, sem log) do edge-tts: o retry de conexão fica 100%
    # visível no laço externo de ``_render_sentence_mp3``, que ainda descarta o
    # connector antes de repetir na mesma voz.
    _TTS_CONNECT_TIMEOUT_SECONDS = 4
    _TTS_RECEIVE_TIMEOUT_SECONDS = 10
    _TTS_MAX_RETRIES = 0
    _TTS_RETRY_DELAY_SECONDS = 0.25
    # Timeouts curtos do warmup (background): limitam o tempo que o warmup
    # consegue segurar ``_tts_synth_lock`` se o servidor ficar mudo.
    _TTS_WARMUP_CONNECT_TIMEOUT_SECONDS = 2
    _TTS_WARMUP_RECEIVE_TIMEOUT_SECONDS = 4
    # Circuit breaker por (voz, rate): após N falhas seguidas de
    # ``ConnectionClosedBeforeAudio`` o par entra em cooldown e é PULADO nas
    # próximas falas (evita queimar 4-6,5s de retry em toda frase).
    _TTS_BREAKER_FAILURES = 2
    _TTS_BREAKER_COOLDOWN_SECONDS = 180.0
    # Cadência segura do warmup: evita rajada de ~4 req/s na Microsoft logo
    # após ``invalidate_tts_cache()`` (rate-limit -> close code 1006).
    _TTS_WARMUP_RESTART_DELAY_SECONDS = 5.0
    _TTS_WARMUP_HOT_GAP_SECONDS = 0.40
    _TTS_WARMUP_HOT_PHRASES = 12
    _TTS_WARMUP_GAP_SECONDS = 0.75
    _TTS_WARMUP_BATCH = 6
    _TTS_WARMUP_BATCH_PAUSE_SECONDS = 2.0
    _TTS_WARMUP_MAX_CONSECUTIVE_FAILURES = 2
    # Teto de espera por frase (síntese e fila de resultados): falha mais rápido
    # que os 30s antigos sem cortar respostas longas do Gemini.
    _TTS_SENTENCE_TIMEOUT_SECONDS = 15.0
    # Quebra da 1ª frase longa (v1.1.1): acima de ``_FIRST_CLAUSE_SPLIT_CHARS``
    # sem pontuação final, divide na 1ª cláusula (``;``,``:``,travessão,vírgula)
    # após ``_FIRST_CLAUSE_MIN_CHARS`` caracteres para o áudio começar mais cedo.
    _FIRST_CLAUSE_SPLIT_CHARS = 110
    _FIRST_CLAUSE_MIN_CHARS = 45
    # Rótulos de origem usados nos logs para sabermos o que abriu o microfone.
    ORIGIN_TAGS = {
        "wakeword": "[WakeWord]",
        "follow_up": "[FollowUp]",
        "hotkey": "[Hotkey]",
        "ui": "[UI]",
        "manual": "[Audio]",
        "barge_in": "[BargeIn]",
        "confirm": "[Confirm]",
    }

    def __init__(self, config_manager):
        super().__init__()
        self.config = config_manager
        self._state = "idle"
        self._muted = False
        self._stream = None
        self._stop_event = threading.Event()
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._thread: threading.Thread | None = None
        self._wake = WakeWordDetector(config_manager, autoload=False)
        self._stop = StopWordDetector(config_manager, autoload=False)
        self._barge_in_enabled = bool(config_manager.get("barge_in_enabled", True))
        self._vad: NeuralVAD | None = None
        self._vad_threshold = float(config_manager.get("vad_threshold", 0.30))
        self._vad_silence_seconds = max(0.40, float(config_manager.get("vad_silence_seconds", 0.6)))
        self._mic_sensitivity = float(config_manager.get("mic_sensitivity", 1.0))
        self._pre_roll = collections.deque(maxlen=math.ceil(0.450 * SAMPLE_RATE / FRAME_SAMPLES))  # >=450 ms
        self._recording: list[np.ndarray] = []
        self._started_speech = False
        self._silence_frames = 0
        self._wait_frames = 0
        self._speech_candidate_frames = 0
        self._capture_after = 0.0
        self._wake_reload_requested = threading.Event()
        self._wake_lock = threading.Lock()
        self._vad_reset_requested = threading.Event()
        self._max_wait_frames = round(float(config_manager.get("follow_up_seconds", 6)) * SAMPLE_RATE / FRAME_SAMPLES)
        self._followup = False
        # Origem da escuta atual ("manual", "hotkey", "ui", "follow_up" ou "confirm").
        self._listen_origin = "manual"
        self._rms_candidate_frames = 0
        self._attempt_peak = 0
        self._attempt_max_vad_prob = 0.0
        self._attempt_has_signal = False
        self._attempt_audio: list[np.ndarray] = []
        self._resample_input_count = 0
        self._resample_output_count = 0
        self._tts_busy = threading.Event()
        self._tts_lock = threading.RLock()
        self._tts_generation = 0
        self._state_lock = threading.RLock()
        self._follow_up_timer = QTimer(self)
        self._follow_up_timer.setSingleShot(True)
        self._follow_up_timer.timeout.connect(lambda: self.trigger_listening(is_follow_up=True, origin="follow_up"))
        self._input_device_index = config_manager.get("input_device_index", None)
        self._input_rate = SAMPLE_RATE
        self._stream_rate = SAMPLE_RATE
        self._native_fallback = False
        self._output_pending = np.empty(0, dtype=np.int16)
        self._ambient_noise_frames: collections.deque[np.ndarray] = collections.deque(
            maxlen=math.ceil(SAMPLE_RATE / FRAME_SAMPLES) + 1
        )
        self._ambient_noise_sample = np.empty(0, dtype=np.int16)
        self._noise_floor = 0.008
        self._last_audio_encode_ms = 0.0
        # Métricas de latência por etapa (consolidadas no log [Perf]).
        self._last_vad_ms = 0.0
        self._listen_started_at = 0.0
        self._speech_started_at = 0.0
        self._last_ttfa_ms = 0.0
        self._last_tts_cache = "miss"
        # Loop asyncio dedicado + connector IPv4 do edge-tts (v1.1.1). Criados
        # sob demanda DENTRO do loop, nunca no __init__ (evita
        # "RuntimeError: no running event loop").
        self._tts_loop: asyncio.AbstractEventLoop | None = None
        self._tts_loop_thread: threading.Thread | None = None
        self._tts_loop_lock = threading.Lock()
        self._tts_loop_ready = threading.Event()
        self._tts_connector: aiohttp.TCPConnector | None = None
        # Refcount + aposentadoria de connectors (gerenciados SOMENTE na thread
        # do loop ``BackseatTtsLoop``): impedem que ``_reset_tts_connector_async``
        # feche um connector que outra corrotina ainda está usando (origem do
        # ``ClientConnectionError: Connector is closed.`` em concorrência).
        self._tts_connector_refs: dict[int, int] = {}
        self._tts_retired_connectors: list[tuple[int, aiohttp.TCPConnector]] = []
        # Exclusão estrita warmup x live (apenas em cache MISS; o cache hit
        # nunca toca neste lock para manter o TTFA < 30 ms).
        self._tts_synth_lock = threading.Lock()
        # Future da síntese de warmup em voo: cancelado por speak/cancel_tts
        # (sem adquirir ``_tts_synth_lock``) para o live nunca esperar.
        self._tts_warmup_future = None
        self._tts_warmup_future_lock = threading.Lock()
        # Circuit breaker por (voz, rate).
        self._tts_breaker_lock = threading.Lock()
        self._tts_breaker_fails: dict[tuple[str, str], int] = {}
        self._tts_breaker_until: dict[tuple[str, str], float] = {}
        # Canal thread-local para o candidato vencedor (chave de escrita do
        # cache = voz/rate que REALMENTE gerou o áudio; nunca envenena o cache
        # da voz primária com áudio de fallback).
        self._tts_render_tls = threading.local()
        # Telemetria granular do TTS (logada em cache miss).
        self._last_tts_first_chunk_ms = 0.0
        self._last_tts_download_ms = 0.0
        self._last_tts_decode_ms = 0.0
        # Tentativas reais por frase e tempo total gasto em tentativas falhas
        # (inclui o reset do connector). Deixa o retry visível no [TTS]/[Perf].
        self._last_tts_attempts = 0
        self._last_tts_retry_ms = 0.0
        # Warmup silencioso do cache de TTS (daemon, ~2s após start()).
        self._warmup_thread: threading.Thread | None = None
        self._warmup_stop = threading.Event()
        self._warmup_lock = threading.Lock()
        # Geração do warmup: invalidar o cache incrementa e encerra
        # cooperativamente qualquer warmup anterior (nunca 2 concorrentes).
        self._warmup_generation = 0
        # Reaquecimento pendente: quando ``invalidate_tts_cache`` roda com um
        # warmup antigo ainda vivo, o ``finally`` dele dispara o novo ciclo —
        # nunca 2 threads de warmup e nunca cache vazio sem reaquecer.
        self._warmup_restart_pending = False

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        muted = bool(muted)
        if self._muted == muted:
            return

        if muted:
            self._muted = True
            self._discard_queued_audio()
            self._output_pending = np.empty(0, dtype=np.int16)
            self._resample_input_count = 0
            self._resample_output_count = 0
            self._reset_capture()
            self._set_state("muted")
            print("[Audio] Assistente MUTADO (escuta pausada).", flush=True)
        else:
            # Descartar qualquer amostra do período silencioso e rearmar os
            # detectores para evitar estado/cooldown herdado da captura anterior.
            self._discard_queued_audio()
            self._output_pending = np.empty(0, dtype=np.int16)
            self._resample_input_count = 0
            self._resample_output_count = 0
            self._reset_wake_detector()
            if self._vad is not None:
                self._vad.reset()
            self._capture_after = 0.0
            self._reset_capture()
            self._vad_reset_requested.clear()
            self._muted = False
            self._ensure_capture_active()
            self._set_state("idle")
            print("[Audio] Assistente DESMUTADO (escuta retomada em estado=idle).", flush=True)

        self.mute_changed.emit(muted)

    def _reset_wake_detector(self, cooldown: float = 0.0) -> None:
        # WakeWordDetector ainda não expõe reset(); ressincroniza aqui o estado
        # transitório equivalente sem recarregar nem destruir os modelos.
        # `cooldown` > 0 arma um período em que o detector ignora frames (antieco).
        with self._wake_lock:
            detector_lock = getattr(self._wake, "_lock", None)
            if detector_lock is not None:
                detector_lock.acquire()
            try:
                model = getattr(self._wake, "_oww_model", None)
                if model is not None:
                    model.reset()
                self._wake._oww_pending = np.empty(0, dtype=np.int16)
                cooldown = max(0.0, float(cooldown))
                self._wake._cooldown_until = (time.monotonic() + cooldown) if cooldown > 0 else 0.0
                self._wake._vosk_frames.clear()
                self._wake._last_partial = ""
                self._wake._debug_frames = 0
            finally:
                if detector_lock is not None:
                    detector_lock.release()

    def toggle_mute(self) -> bool:
        self.set_muted(not self._muted)
        return self._muted

    def _ensure_capture_active(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self.start()
            return

        stream = self._stream
        if stream is not None:
            try:
                if stream.active:
                    return
                if not getattr(stream, "closed", False):
                    stream.start()
                    return
            except Exception as exc:
                print(f"[Audio] Reiniciando stream de entrada: {exc}", flush=True)

        # Um stream fechado não pode ser reativado; recriá-lo preservando a
        # taxa/dispositivo que já foram negociados pelo loop de captura.
        try:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            device_info = (sd.query_devices(self._input_device_index)
                           if self._input_device_index is not None
                           else sd.query_devices(kind="input"))
            self._open_stream(self._input_rate, self._input_device_index, device_info)
        except Exception as exc:
            self.status_message.emit(f"Falha ao reativar microfone: {exc}")
            print(f"[Audio] Falha ao reativar stream de entrada: {exc}", flush=True)

    def _set_state(self, value: str) -> None:
        with self._state_lock:
            if self._muted and value != "muted":
                return
            if self._state != value:
                self._state = value
                self.state_changed.emit(value)

    def reload_engines(self) -> None:
        new_device = self.config.get("input_device_index", None)
        device_changed = new_device != self._input_device_index
        self._input_device_index = new_device
        self._wake_reload_requested.set()
        self._vad_threshold = float(self.config.get("vad_threshold", 0.30))
        self._vad_silence_seconds = max(0.5, float(self.config.get("vad_silence_seconds", 0.7)))
        self._mic_sensitivity = float(self.config.get("mic_sensitivity", 1.0))
        self._barge_in_enabled = bool(self.config.get("barge_in_enabled", True))
        if device_changed and self._thread is not None and self._thread.is_alive():
            self._stop_event.set()
            threading.Thread(target=self._restart_capture_after_device_change, daemon=True,
                             name="BackseatAudioRestart").start()

    def _restart_capture_after_device_change(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception as exc:
                print(f"[Audio] Erro fechando dispositivo anterior: {exc}", flush=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._queue = queue.Queue(maxsize=64)
        self._output_pending = np.empty(0, dtype=np.int16)
        self._stop_event.clear()
        self.start()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._capture_loop, daemon=True, name="BackseatAudio")
        self._thread.start()
        # Pré-aquece o cache de TTS em background (~2s após o boot) para que os
        # comandos estáticos mais comuns já saiam em cache=hit na 1ª execução.
        with self._warmup_lock:
            if self._warmup_thread is None or not self._warmup_thread.is_alive():
                self._warmup_stop.clear()
                warmup_generation = self._warmup_generation
                self._warmup_thread = threading.Thread(
                    target=self._warmup_tts_cache,
                    args=(warmup_generation,),
                    daemon=True,
                    name="BackseatTtsWarmup",
                )
                self._warmup_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._warmup_stop.set()
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception as exc:
                print(f"[Audio] Erro fechando stream: {exc}", flush=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._wake.close()
        if self._stop is not None:
            self._stop.close()
        self._shutdown_tts_loop()

    def _capture_loop(self) -> None:
        try:
            self._vad = NeuralVAD(SAMPLE_RATE)
            device_index = self._input_device_index
            device_info = sd.query_devices(device_index) if device_index is not None else sd.query_devices(kind="input")
            try:
                self._stream_rate = SAMPLE_RATE
                self._native_fallback = False
                self._open_stream(SAMPLE_RATE, device_index, device_info)
            except Exception as first_error:
                self._input_rate = int(device_info.get("default_samplerate", 48000))
                self._stream_rate = self._input_rate
                self._native_fallback = True
                print(f"[Audio] 16 kHz não aceito ({first_error}); fallback {self._input_rate} Hz", flush=True)
                self._open_stream(self._input_rate, device_index, device_info)
        except Exception as exc:
            self.status_message.emit(f"Falha ao abrir microfone: {exc}")
            print(f"[Audio] Falha ao abrir microfone: {exc}", flush=True)
            return
        self._load_wake_engine()
        self._load_stop_word_engine()
        self._wake_reload_requested.clear()
        self._discard_queued_audio()
        if self._wake._engine == "openwakeword":
            active_model = self._wake._model_name.removesuffix("_v0.1")
            self.status_message.emit(f"Wake Word ativa: openWakeWord — {active_model}")
        elif self._wake._engine == "vosk":
            self.status_message.emit(f"Wake Word ativa: Vosk Gramática — {self.config.get('wake_word', 'jarvis')}")
        if self._wake.last_error:
            self.status_message.emit(self._wake.last_error)
        while not self._stop_event.is_set():
            if self._wake_reload_requested.is_set():
                self._load_wake_engine()
                self._load_stop_word_engine()
                self._discard_queued_audio()
                if self._wake._engine == "openwakeword":
                    self.status_message.emit(f"Wake Word ativa: openWakeWord — {self._wake._model_name.removesuffix('_v0.1')}")
                elif self._wake._engine == "vosk":
                    self.status_message.emit(f"Wake Word ativa: Vosk Gramática — {self.config.get('wake_word', 'jarvis')}")
                if self._wake.last_error:
                    self.status_message.emit(self._wake.last_error)
            try:
                raw = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if self._muted:
                continue
            try:
                frames = self._convert_to_frames(raw)
                for frame in frames:
                    if self._stop_event.is_set():
                        break
                    if self._muted:
                        break
                    self._process_frame(frame)
            except Exception as exc:
                message = f"Erro no pipeline de áudio/wake word: {exc}"
                print(f"[Audio] {message}", flush=True)
                self.status_message.emit(message)

    def _open_stream(self, rate: int, device_index=None, device_info=None) -> None:
        device = device_info or (sd.query_devices(device_index) if device_index is not None else sd.query_devices(kind="input"))
        self._input_rate = rate
        self._resample_input_count = 0
        self._resample_output_count = 0
        self._output_pending = np.empty(0, dtype=np.int16)
        print(f"[Audio] Entrada: index={device.get('index')} name={device.get('name', 'padrão')} | Taxa ativa: {rate} Hz", flush=True)
        self._stream = sd.RawInputStream(device=device_index, samplerate=rate, blocksize=FRAME_SAMPLES if rate == SAMPLE_RATE else 0,
                                         dtype="int16", channels=1, callback=self._callback)
        self._stream.start()

    def _load_wake_engine(self) -> None:
        with self._wake_lock:
            self._wake.reload()
            self._wake_reload_requested.clear()

    def _callback(self, indata, frames, time_info, status) -> None:
        if self._muted:
            return
        if self._state in ("processing", "speaking") or self._tts_busy.is_set():
            # Interrupção (barge-in): mantém o áudio fluindo para detectar
            # stop-words diretas e a wake word durante o raciocínio/TTS.
            if not self._barge_in_enabled:
                return
        try:
            self._queue.put_nowait(bytes(indata))
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(bytes(indata))
            except queue.Empty:
                pass

    def _convert_to_frames(self, raw: bytes) -> list[np.ndarray]:
        samples = np.frombuffer(raw, dtype=np.int16)
        if self._input_rate != SAMPLE_RATE:
            from scipy.signal import resample_poly
            from math import gcd

            numerator = SAMPLE_RATE
            denominator = self._input_rate
            divisor = gcd(numerator, denominator)
            converted = resample_poly(samples.astype(np.float32), numerator // divisor, denominator // divisor)
            self._resample_input_count += samples.size
            target_total = (self._resample_input_count * SAMPLE_RATE) // self._input_rate
            count = target_total - self._resample_output_count
            if count <= 0:
                return []
            # resample_poly usa arredondamento por bloco; ajuste para a contagem
            # cumulativa exata, evitando deriva de duração em streams contínuos.
            if converted.size > count:
                converted = converted[:count]
            elif converted.size < count:
                if converted.size:
                    converted = np.pad(converted, (0, count - converted.size), mode="edge")
                else:
                    converted = np.zeros(count, dtype=np.float32)
            samples = np.clip(np.rint(converted), -32768, 32767).astype(np.int16)
            self._resample_output_count = target_total
        samples = np.concatenate((self._output_pending, samples))
        complete = samples.size // FRAME_SAMPLES
        used = complete * FRAME_SAMPLES
        self._output_pending = samples[used:].copy()
        frames = [samples[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES] for i in range(complete)]
        return frames

    def _process_frame(self, original: np.ndarray) -> None:
        if self._state in ("processing", "speaking") or self._tts_busy.is_set():
            # Interrupção: apenas stop-words diretas + wake word são avaliadas
            # durante o raciocínio/TTS. Nenhum estado de captura é alterado aqui.
            if self._barge_in_enabled:
                self._maybe_interrupt(np.asarray(original, dtype=np.int16))
            return
        if not hasattr(self, "_logged_frame_format"):
            rms_in = float(np.sqrt(np.mean(original.astype(np.float64) ** 2)))
            print(f"[Audio] Wake input: dtype={original.dtype}, shape={original.shape}, min={int(original.min())}, max={int(original.max())}, rms={rms_in:.1f}", flush=True)
            self._logged_frame_format = True
        frame = np.asarray(original, dtype=np.int16)
        if self._state == "idle":
            if self._vad_reset_requested.is_set() and self._vad is not None:
                self._vad.reset()
                self._vad_reset_requested.clear()
            with self._wake_lock:
                detected, _ = self._wake.process_frame(frame)
            if detected:
                print("[WakeWord] Wake word detectada; iniciando captura multimodal", flush=True)
                self._capture_after = time.monotonic() + self._CHIME_GUARD_SECONDS
                self._discard_queued_audio()
                self._begin_listening(is_follow_up=False, keep_preroll=False)
                self.play_chime()
                return
            # Calibra o ruído ambiente apenas quando Silero considera o frame silêncio.
            rms_idle = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) / 32768.0
            idle_prob = self._vad.is_speech_prob(frame) if self._vad is not None else 0.0
            if self._vad is None or idle_prob < 0.15:
                self._ambient_noise_frames.append(frame.copy())
                if self._vad is None or idle_prob < 0.10:
                    self._noise_floor = 0.95 * self._noise_floor + 0.05 * rms_idle
                    if self._vad is not None:
                        self._vad.update_noise_floor(frame)
            elif rms_idle < max(getattr(self._vad, "_noise", self._noise_floor) * 1.7, 0.02):
                self._vad.update_noise_floor(frame)
            return
        if self._state != "listening":
            return
        if self._vad_reset_requested.is_set() and self._vad is not None:
            self._vad.reset()
            self._vad_reset_requested.clear()
        # Os frames são imutáveis após conversão; manter referências evita cópias
        # redundantes no caminho contínuo do VAD.
        self._pre_roll.append(frame)
        self._attempt_audio.append(frame)
        rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)) / 32768.0)
        peak = int(np.max(np.abs(frame.astype(np.int32)))) if frame.size else 0
        self._attempt_peak = max(self._attempt_peak, peak)
        self._attempt_has_signal = self._attempt_has_signal or peak > 0
        self.audio_level_changed.emit(min(1.0, rms * 8.0))
        self._wait_frames += 1
        if time.monotonic() < self._capture_after:
            return
        prob = self._vad.is_speech_prob(frame) if self._vad is not None else 0.0
        if prob < 0.10:
            self._noise_floor = 0.95 * self._noise_floor + 0.05 * rms
            if self._vad is not None:
                self._vad.update_noise_floor(frame)
        self._attempt_max_vad_prob = max(self._attempt_max_vad_prob, prob)
        effective_threshold = max(0.05, min(0.95, self._vad_threshold * max(self._mic_sensitivity, 0.1)))
        # O guarda deixa o beep sair, mas os frames continuam no pre-roll para
        # preservar o começo da fala. Nenhum áudio capturado é descartado aqui.
        noise_floor = getattr(self._vad, "_noise", self._noise_floor) if self._vad is not None else self._noise_floor
        rms_speech = (self._vad is None or prob >= 0.12) and rms > max(noise_floor * 3.5, 0.045)
        self._rms_candidate_frames = self._rms_candidate_frames + 1 if rms_speech else 0
        rms_trigger = self._rms_candidate_frames >= 3
        silero_trigger = prob >= effective_threshold
        if rms_trigger and not self._started_speech and not silero_trigger:
            print(f"[VAD] Disparado por energia RMS (silero_prob={prob:.2f})", flush=True)
        if silero_trigger or rms_trigger:
            if not self._started_speech:
                self._speech_candidate_frames += 1
                if self._speech_candidate_frames >= 2 or rms_trigger:
                    self._recording = list(self._pre_roll)
                    self._started_speech = True
                    self._speech_started_at = time.monotonic()
                    print(f"[Audio] Taxa ativa: {self._stream_rate} Hz | Ruído ambiente: {getattr(self._vad, '_noise', 0.0):.4f} | Limiar: {self._vad_threshold:.2f}", flush=True)
            else:
                self._recording.append(frame)
            self._silence_frames = 0
        else:
            if not self._started_speech:
                self._speech_candidate_frames = 0
            else:
                self._recording.append(frame)
                self._silence_frames += 1

        if self._started_speech and (self._silence_frames >= round(self._vad_silence_seconds * SAMPLE_RATE / FRAME_SAMPLES)
                                     or len(self._recording) * FRAME_SAMPLES >= 15 * SAMPLE_RATE):
            self._finish_capture()
        elif not self._started_speech and self._wait_frames >= self._max_wait_frames:
            if self._attempt_has_signal:
                self._save_debug_capture(np.concatenate(self._attempt_audio) if self._attempt_audio else np.empty(0, dtype=np.int16))
            print(f"[Audio] Timeout listening: peak_int16={self._attempt_peak} | max_vad_prob={self._attempt_max_vad_prob:.2f}", flush=True)
            self._set_state("idle")
            self._reset_capture()
            self.status_message.emit("Não detectei fala. Tente novamente.")

    def _begin_listening(
        self,
        is_follow_up: bool,
        keep_preroll: bool = True,
        wait_seconds: float | None = None,
        origin: str = "manual",
    ) -> None:
        self._followup = is_follow_up
        self._listen_origin = origin
        self._set_state("listening")
        self._listen_started_at = time.monotonic()
        self._speech_started_at = 0.0
        self._vad_reset_requested.set()
        self._pre_roll.clear()
        self._recording.clear()
        self._started_speech = False
        self._silence_frames = 0
        self._wait_frames = 0
        if wait_seconds is not None:
            seconds = max(0.5, float(wait_seconds))
        else:
            seconds = int(self.config.get("follow_up_seconds", 6)) if is_follow_up else 6.5
        self._max_wait_frames = max(1, round(seconds * SAMPLE_RATE / FRAME_SAMPLES))
        self._speech_candidate_frames = 0
        self._rms_candidate_frames = 0
        self._attempt_peak = 0
        self._attempt_max_vad_prob = 0.0
        self._attempt_has_signal = False
        self._attempt_audio.clear()
        self.status_message.emit("Ouvindo...")

    def _discard_queued_audio(self) -> None:
        with self._queue.mutex:
            self._queue.queue.clear()
            self._queue.not_full.notify_all()
        self._pre_roll.clear()
        self._recording.clear()

    def trigger_listening(
        self,
        is_follow_up: bool = False,
        origin: str = "manual",
        wait_seconds: float | None = None,
        chime: bool = True,
    ) -> None:
        if self._muted:
            return
        if self._state in ("processing", "speaking"):
            return
        tag = self.ORIGIN_TAGS.get(origin, "[Audio]")
        print(f"{tag} Escuta iniciada (origem={origin}, follow_up={is_follow_up})", flush=True)
        self._capture_after = time.monotonic() + self._CHIME_GUARD_SECONDS
        self._discard_queued_audio()
        self._begin_listening(
            is_follow_up=is_follow_up,
            keep_preroll=False,
            wait_seconds=wait_seconds,
            origin=origin,
        )
        if chime:
            self.play_chime()

    # ------------------------------------------------------------------ #
    # Interrupcao (stop-words diretas + wake word barge-in)
    # ------------------------------------------------------------------ #
    def _maybe_interrupt(self, frame: np.ndarray) -> None:
        """Avalia stop-words diretas e wake word para cortar a resposta em voo."""
        stop = getattr(self, "_stop", None)
        if stop is not None and getattr(stop, "available", False):
            try:
                if stop.process_frame(frame):
                    self._trigger_interrupt("stop_word")
                    return
            except Exception as exc:
                print(f"[BargeIn] Falha na detecção de stop-word: {exc}", flush=True)
        with self._wake_lock:
            detected, _ = self._wake.process_frame(frame)
        if detected:
            # Wake word durante raciocínio/TTS: corta e já entra em escuta.
            self._trigger_interrupt("wake_word")
            self._capture_after = time.monotonic() + self._CHIME_GUARD_SECONDS
            self._begin_listening(is_follow_up=False, keep_preroll=False)
            self.play_chime()

    def _trigger_interrupt(self, reason: str) -> None:
        """Cancela a fala/TTS em andamento e volta ao estado ocioso."""
        print(f"[BargeIn] Interrupção solicitada ({reason}).", flush=True)
        with self._tts_lock:
            self._tts_generation += 1
            self._cancel_warmup_future()
            self._tts_busy.clear()
            try:
                sd.stop()
            except Exception as exc:
                print(f"[Audio] Não foi possível interromper o TTS: {exc}", flush=True)
        stop = getattr(self, "_stop", None)
        if stop is not None:
            try:
                stop.reset()
            except Exception:
                pass
        self._reset_wake_detector()
        self._reset_capture()
        self._discard_queued_audio()
        self._set_state("idle")
        self.interrupt_requested.emit()

    def _load_stop_word_engine(self) -> None:
        if not self._barge_in_enabled or self._stop is None:
            return
        if not getattr(self._stop, "available", False):
            self._stop.load()
        if self._stop.available:
            self.status_message.emit("Interrupção ativa: stop-words via Vosk")
        elif self._stop.last_error:
            print(f"[BargeIn] {self._stop.last_error}; usando apenas wake word/atalho.", flush=True)

    def _finish_capture(self) -> None:
        if not self._recording:
            self._set_state("idle")
            self._reset_capture()
            return
        # Mantenha cerca de 250 ms após o último frame de voz, não todo o
        # intervalo de silêncio usado pelo VAD para confirmar o fim da fala.
        tail_frames = math.ceil(0.250 * SAMPLE_RATE / FRAME_SAMPLES)
        speech_end = max(1, len(self._recording) - self._silence_frames)
        keep_until = min(len(self._recording), speech_end + tail_frames)
        pcm = np.concatenate(self._recording[:keep_until]).astype(np.int16, copy=False)
        # VAD/latência: tempo entre o início da fala e a confirmação do fim.
        base = self._speech_started_at or self._listen_started_at
        self._last_vad_ms = (time.monotonic() - base) * 1000.0 if base else 0.0
        # Trim leve de silêncio nas pontas (margem de 120 ms) antes do STT.
        pcm = self._trim_silence_edges(pcm, margin_ms=120)
        peak = int(np.max(np.abs(pcm.astype(np.int32)))) if pcm.size else 0
        if self._started_speech and peak < self._MIN_STT_PEAK:
            print(f"[Audio] Áudio praticamente silencioso (peak={peak}); descartando antes do STT.", flush=True)
            self.status_message.emit("Não detectei fala. Tente novamente.")
            self._set_state("idle")
            self._reset_capture()
            return
        seconds = pcm.size / SAMPLE_RATE
        rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)) / 32768.0) if pcm.size else 0.0
        print(f"[Audio] Capturado: {seconds:.1f}s | rate={SAMPLE_RATE} | peak_int16={peak} | rms={rms:.2f} | max_vad_prob={self._attempt_max_vad_prob:.2f}", flush=True)
        self._set_state("processing")
        # Entrega o PCM BRUTO: noise reduction, passa-alta, ganho, padding e
        # WAV rodam no worker do controller (``prepare_wav_for_stt``), nunca na
        # thread de captura — assim o retorno ao estado ocioso/barge-in não
        # espera ~660 ms de import frio do noisereduce nem ~25 ms de DSP.
        self.audio_command_captured.emit(pcm, "")
        self._reset_capture()

    def prepare_wav_for_stt(self, pcm_audio) -> bytes:
        """Noise reduction + passa-alta + ganho + padding + WAV para o STT.

        Executa fora da thread de captura (worker ``BackseatVoiceCommand``).
        Aceita o PCM int16 bruto entregue por ``_finish_capture``.
        """
        pcm = np.asarray(pcm_audio, dtype=np.int16)
        audio_float = pcm.astype(np.float32) / 32768.0
        if self.config.get("enable_noise_reduction", True):
            try:
                import noisereduce as nr

                if self._ambient_noise_frames:
                    noise_frames = np.concatenate(tuple(self._ambient_noise_frames))
                    self._ambient_noise_sample = noise_frames[-SAMPLE_RATE:].copy()
                if self._ambient_noise_sample.size:
                    noise_float = self._ambient_noise_sample.astype(np.float32) / 32768.0
                    audio_float = nr.reduce_noise(
                        y=audio_float, sr=SAMPLE_RATE, y_noise=noise_float,
                        stationary=True, prop_decrease=0.82, n_jobs=1,
                    )
                else:
                    audio_float = nr.reduce_noise(
                        y=audio_float, sr=SAMPLE_RATE, stationary=True,
                        prop_decrease=0.82, n_jobs=1,
                    )
            except Exception as exc:
                print(f"[Audio] Noise reduction indisponível; usando áudio original: {exc}", flush=True)
                audio_float = pcm.astype(np.float32) / 32768.0
        try:
            from scipy.signal import butter, sosfiltfilt

            highpass = butter(4, 85, btype="highpass", fs=SAMPLE_RATE, output="sos")
            audio_float = sosfiltfilt(highpass, audio_float).astype(np.float32, copy=False)
        except Exception as exc:
            print(f"[Audio] Filtro passa-alta indisponível: {exc}", flush=True)
        audio_float = np.nan_to_num(audio_float, nan=0.0, posinf=0.0, neginf=0.0)
        pcm = np.clip(np.rint(audio_float * 32768.0), -32768, 32767).astype(np.int16)
        peak = int(np.max(np.abs(pcm.astype(np.int32)))) if pcm.size else 0
        if peak:
            gain = min((0.70 * 32767.0) / peak, 5.0)
            pcm = np.clip(np.rint(pcm.astype(np.float32) * gain), -32768, 32767).astype(np.int16)
        padding = np.zeros(round(0.150 * SAMPLE_RATE), dtype=np.int16)
        pcm = np.concatenate((padding, pcm, padding))
        encode_start = time.perf_counter()
        wav_bytes = pcm_to_wav(pcm)
        self._last_audio_encode_ms = (time.perf_counter() - encode_start) * 1000.0
        print(f"[AudioEncode] WAV={self._last_audio_encode_ms:.1f}ms", flush=True)
        return wav_bytes

    @staticmethod
    def _trim_silence_edges(pcm: np.ndarray, margin_ms: int = 120) -> np.ndarray:
        """Remove silêncio nas pontas mantendo uma margem (default 120 ms).

        Se nenhuma amostra superar o piso, devolve o PCM intacto (o descarte de
        áudio praticamente silencioso é feito separadamente em ``_finish_capture``).
        """
        pcm = np.asarray(pcm, dtype=np.int16)
        if pcm.size == 0:
            return pcm
        mask = np.abs(pcm.astype(np.int32)) > 150
        if not mask.any():
            return pcm
        first = int(np.argmax(mask))
        last = pcm.size - int(np.argmax(mask[::-1]))
        margin = int(round(margin_ms / 1000.0 * SAMPLE_RATE))
        start = max(0, first - margin)
        end = min(pcm.size, last + margin)
        return pcm[start:end]

    @staticmethod
    def _save_debug_capture(pcm) -> None:
        """Grava o último comando em ``debug_last_command.wav`` (best-effort).

        Aceita tanto o WAV já pronto (``bytes`` devolvido por
        ``prepare_wav_for_stt``) quanto PCM int16 bruto (compatibilidade com
        chamadores/testes antigos). Nunca roda na thread de captura.
        """
        # Nunca gravar dentro de _MEIPASS (temporário); usa o diretório
        # persistente de config (raiz do projeto em dev).
        try:
            from core.config_manager import get_config_dir

            base_dir = Path(get_config_dir())
        except Exception:
            base_dir = Path(__file__).resolve().parent.parent
        path = base_dir / "debug_last_command.wav"
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
            if isinstance(pcm, (bytes, bytearray, memoryview)):
                path.write_bytes(bytes(pcm))
            else:
                path.write_bytes(pcm_to_wav(np.asarray(pcm, dtype=np.int16)))
        except OSError as exc:
            print(f"[Audio] Não foi possível salvar {path.name}: {exc}", flush=True)

    def _reset_capture(self) -> None:
        self._recording.clear()
        self._pre_roll.clear()
        self._started_speech = False
        self._silence_frames = 0
        self._wait_frames = 0
        self._speech_candidate_frames = 0
        self._rms_candidate_frames = 0
        self._attempt_peak = 0
        self._attempt_max_vad_prob = 0.0
        self._attempt_has_signal = False
        self._attempt_audio.clear()
        self._vad_reset_requested.set()

    def speak(self, text: str, open_follow_up: bool = True, profile_id: str | None = None) -> int:
        """Fala ``text`` e devolve a geração do TTS (``0`` quando nada é falado)."""
        if self.config.get("stealth_mode", False):
            return 0
        clean = self._clean_tts(text)
        if not clean:
            return 0
        self._follow_up_timer.stop()
        with self._tts_lock:
            self._tts_generation += 1
            generation = self._tts_generation
            # Warmup em voo perde a vez na hora (sem lock de síntese).
            self._cancel_warmup_future()
            self._tts_busy.set()
            try:
                sd.stop()
            except Exception as exc:
                print(f"[Audio] Não foi possível interromper o TTS anterior: {exc}", flush=True)
        self._set_state("speaking")
        try:
            threading.Thread(
                target=self._tts_thread,
                args=(clean, open_follow_up, generation, profile_id),
                daemon=True,
                name="BackseatTTS",
            ).start()
        except Exception as exc:
            # Nunca deixa a UI presa em "speaking" se a thread nem iniciar.
            print(f"[Audio] Falha ao iniciar o TTS: {exc}", flush=True)
            self.cancel_tts()
            return 0
        return generation

    @staticmethod
    def _clean_tts(text: str) -> str:
        text = re.sub(r"```.*?```", " ", text or "", flags=re.DOTALL)
        text = re.sub(r"```.*$", " ", text, flags=re.DOTALL)
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        text = re.sub(r"https?://\S+|www\.\S+", " ", text, flags=re.IGNORECASE)
        text = re.sub(r"[*#`_~]", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > 500:
            clipped = text[:500]
            sentence_ends = list(re.finditer(r"[.!?](?=\s|$)", clipped))
            if sentence_ends:
                text = clipped[: sentence_ends[-1].end()].strip()
            else:
                last_space = clipped.rfind(" ")
                text = clipped[:last_space].rstrip(" ,;:") if last_space > 0 else clipped.rstrip(" ,;:")
        return text

    @staticmethod
    def _is_english(text: str) -> bool:
        lower = f" {text.lower()} "
        en = sum(lower.count(f" {word} ") for word in ("the", "is", "are", "your", "you", "hello", "here", "with", "can", "will", "this"))
        pt = sum(lower.count(f" {word} ") for word in (" de ", " que ", " para ", " você ", " está ", " com ", " uma ", " não ", " hoje "))
        return en >= 2 and en > pt

    # ------------------------------------------------------------------ #
    # TTS: voz, cache em disco, pipeline por frase e playback
    # ------------------------------------------------------------------ #
    @staticmethod
    def _normalize_rate(rate) -> str:
        """Garante um ``rate`` válido do edge-tts (ex.: ``+10%``); senão ``+10%``."""
        value = "" if rate is None else str(rate).strip()
        if re.fullmatch(r"[+-]\d{1,3}%", value):
            return value
        return "+10%"

    def _resolve_voice(self, text: str, profile_id: str | None) -> tuple[str, str, str, str]:
        """Resolve ``(voice, rate, pitch, fallback)`` para o texto atual."""
        if self._is_english(text) and profile_id is None:
            return (
                self.config.get("tts_voice_en", "en-US-AndrewNeural"),
                "+0%", "+0Hz", "en-US-AriaNeural",
            )
        selected_profile = profile_id or self.config.get("tts_profile", "male_natural")
        preset = VOICE_PRESETS.get(selected_profile, VOICE_PRESETS["male_natural"])
        voice = preset["voice"]
        rate, pitch, fallback = preset["rate"], preset["pitch"], preset["fallback"]
        if profile_id is None:
            voice = self.config.get("tts_voice", voice)
            # Ritmo configurável (default +10%): normalizado defensivamente para
            # nunca enviar um valor inválido ao edge-tts (config antiga/nula).
            rate = self.config.get("tts_rate", rate)
        return voice, self._normalize_rate(rate), pitch, fallback

    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        """Divide em frases curtas preservando decimais/versões (ex.: ``1.0.4``).

        Quando a 1ª frase ultrapassa ``_FIRST_CLAUSE_SPLIT_CHARS`` sem ``.!?``
        internos, quebra na primeira cláusula (``;``, ``:``, travessão ou
        vírgula) após ``_FIRST_CLAUSE_MIN_CHARS`` caracteres, para o áudio
        começar a falar mais cedo em respostas longas sem picotar frases curtas.
        """
        if not text:
            return []
        protected = re.sub(r"(\d)\.(\d)", "\\1\u0000\\2", text)  # protege 1.0.4 / 3.5
        sentences = []
        for part in re.split(r"(?<=[.!?])\s+", protected):
            value = part.replace("\u0000", ".").strip()
            if value:
                sentences.append(value)
        if not sentences:
            return [text]
        first = sentences[0]
        if len(first) > AudioEngine._FIRST_CLAUSE_SPLIT_CHARS:
            for match in re.finditer(r"[;:]\s|,\s|\u2014|\u2013", first):
                if match.start() >= AudioEngine._FIRST_CLAUSE_MIN_CHARS:
                    head = first[: match.start()].rstrip(" ,;:\u2014\u2013")
                    tail = first[match.end():].strip()
                    if head and tail:
                        sentences = [head, tail, *sentences[1:]]
                    break
        return sentences

    def _tts_cache_dir(self) -> Path | None:
        try:
            from core.config_manager import get_config_dir

            cache_dir = Path(get_config_dir()) / "tts_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            return cache_dir
        except Exception:
            return None

    @staticmethod
    def _tts_cache_key(text: str, voice: str, rate: str, pitch: str) -> str:
        import hashlib

        raw = f"{voice}|{rate}|{pitch}|{text}".encode("utf-8")
        return hashlib.sha1(raw).hexdigest()

    def _prune_tts_cache(self, cache_dir: Path) -> None:
        try:
            files = sorted(cache_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        for old in files[self._TTS_CACHE_MAX:]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Loop asyncio dedicado + connector IPv4 do edge-tts (v1.1.1)
    # ------------------------------------------------------------------ #
    def _ensure_tts_loop(self) -> asyncio.AbstractEventLoop:
        """Garante um loop asyncio persistente numa thread daemon dedicada.

        Reutilizar o loop (em vez de um ``asyncio.run`` por frase) elimina a
        recriação do event loop a cada sentença. É inicializado sob demanda e
        encerrado de forma limpa em ``stop()``.
        """
        with self._tts_loop_lock:
            loop = self._tts_loop
            thread = self._tts_loop_thread
            if loop is not None and not loop.is_closed() and thread is not None and thread.is_alive():
                return loop
            self._tts_loop_ready.clear()
            self._tts_loop_thread = threading.Thread(
                target=self._run_tts_loop, daemon=True, name="BackseatTtsLoop"
            )
            self._tts_loop_thread.start()
        self._tts_loop_ready.wait(timeout=5.0)
        return self._tts_loop  # type: ignore[return-value]

    def _run_tts_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._tts_loop = loop
        self._tts_loop_ready.set()
        try:
            loop.run_forever()
        finally:
            # Cancela tarefas pendentes e fecha o connector antes de sair,
            # evitando "Task was destroyed but it is pending" e warnings.
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            connector = self._tts_connector
            if connector is not None and not connector.closed:
                try:
                    loop.run_until_complete(connector.close())
                except Exception:
                    pass
            self._tts_connector = None
            # Connectors aposentados por ``_reset_tts_connector_async`` (que
            # ainda tinham corrotinas usando) são drenados aqui.
            for _retired_id, retired in list(self._tts_retired_connectors):
                if retired is not None and not retired.closed:
                    try:
                        loop.run_until_complete(retired.close())
                    except Exception:
                        pass
            self._tts_retired_connectors.clear()
            self._tts_connector_refs.clear()
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    def _shutdown_tts_loop(self) -> None:
        """Encerra o warmup e o loop asyncio do TTS sem deixar tarefas pendentes."""
        self._warmup_stop.set()
        loop = self._tts_loop
        thread = self._tts_loop_thread
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        # ``_run_tts_loop`` já fechou/drenou os connectors ao sair; aqui só
        # limpamos as referências para não deixar estado pendurado.
        self._tts_retired_connectors.clear()
        self._tts_connector_refs.clear()
        with self._tts_loop_lock:
            self._tts_loop = None
            self._tts_loop_thread = None
            self._tts_connector = None

    def _get_tts_connector(self) -> aiohttp.TCPConnector:
        """Connector IPv4, criado DENTRO do loop asyncio.

        ``family=socket.AF_INET`` evita a tentativa de IPv6 antes de IPv4 para
        ``speech.platform.bing.com`` (Windows), que soma 2-4s por chamada. Como
        o ``edge_tts`` instancia a ``ClientSession`` com ``connector_owner=False``
        quando recebemos um ``connector``, ele permanece aberto entre frases.

        ``force_close=True`` (sem ``keepalive_timeout``, mutuamente exclusivo):
        o Edge TTS encerra sockets ociosos no servidor e reutilizar do pool
        somava 4-6s de ``first_chunk`` + ``ConnectionClosedBeforeAudio``. Uma
        conexão TLS nova custa ~130ms, muito menos que o socket morto.
        """
        connector = self._tts_connector
        if connector is None or connector.closed:
            connector = aiohttp.TCPConnector(
                family=socket.AF_INET,
                force_close=True,
                ttl_dns_cache=300,
            )
            self._tts_connector = connector
        return connector

    def _acquire_tts_connector(self) -> aiohttp.TCPConnector:
        """Obtém o connector ativo e conta uma referência (thread do loop).

        O refcount é o que impede ``_reset_tts_connector_async`` de fechar um
        connector que ainda tem corrotinas usando (origem do
        ``ClientConnectionError: Connector is closed.`` em concorrência).
        """
        connector = self._get_tts_connector()
        key = id(connector)
        self._tts_connector_refs[key] = self._tts_connector_refs.get(key, 0) + 1
        return connector

    async def _release_tts_connector(self, connector: aiohttp.TCPConnector | None) -> None:
        """Solta a referência e fecha o connector se ele já foi aposentado."""
        if connector is None:
            return
        key = id(connector)
        remaining = self._tts_connector_refs.get(key, 0) - 1
        if remaining > 0:
            self._tts_connector_refs[key] = remaining
            return
        self._tts_connector_refs.pop(key, None)
        retired: aiohttp.TCPConnector | None = None
        for index, (retired_id, candidate) in enumerate(self._tts_retired_connectors):
            if retired_id == key:
                retired = self._tts_retired_connectors.pop(index)[1]
                break
        if retired is not None and not retired.closed:
            try:
                await retired.close()
            except (Exception, asyncio.CancelledError):
                pass

    def _reset_tts_connector_async(self) -> None:
        """Aposenta o connector TTS no loop dedicado SEM derrubar corrotinas vivas.

        Chamado após erro de conexão para que a reconexão use um connector novo.
        Se o connector ainda tem referências (outra corrotina sintetizando em
        paralelo), ele **não** é fechado: vai para ``_tts_retired_connectors`` e
        é fechado no último ``_release_tts_connector``. Executa a corrotina
        dentro de ``BackseatTtsLoop``.
        """
        async def _reset() -> None:
            connector = self._tts_connector
            self._tts_connector = None
            if connector is None or connector.closed:
                return
            key = id(connector)
            if self._tts_connector_refs.get(key, 0) > 0:
                # Em uso: apenas aposenta. Fechar aqui abortava o transporte da
                # outra corrotina (1006/Connector is closed).
                self._tts_retired_connectors.append((key, connector))
                return
            self._tts_connector_refs.pop(key, None)
            try:
                await connector.close()
            except (Exception, asyncio.CancelledError):
                pass

        try:
            loop = self._ensure_tts_loop()
            future = asyncio.run_coroutine_threadsafe(_reset(), loop)
            future.result(timeout=5.0)
        except Exception as exc:
            print(f"[Audio] Falha ao recriar connector TTS: {exc}", flush=True)

    # ------------------------------------------------------------------ #
    # Circuit breaker por (voz, rate) + candidatos de síntese
    # ------------------------------------------------------------------ #
    def _tts_candidates(
        self, voice: str, rate: str, fallback_voice: str | None
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """Ordem de candidatos ``(voz, rate)`` respeitando o circuit breaker.

        Ordem base (sem duplicatas): principal → fallback de voz → principal
        ``+0%``. Pares em cooldown (``_tts_breaker_until``) são filtrados e
        devolvidos em ``pulados``. Se TODOS estiverem em cooldown, a ordem
        original é devolvida — nunca ficamos sem candidato.
        """
        ordered: list[tuple[str, str]] = [(voice, rate)]
        if fallback_voice and fallback_voice != voice:
            ordered.append((fallback_voice, rate))
        if rate != "+0%":
            ordered.append((voice, "+0%"))
        deduped: list[tuple[str, str]] = []
        for pair in ordered:
            if pair not in deduped:
                deduped.append(pair)
        now = time.monotonic()
        active: list[tuple[str, str]] = []
        skipped: list[tuple[str, str]] = []
        with self._tts_breaker_lock:
            for pair in deduped:
                if self._tts_breaker_until.get(pair, 0.0) > now:
                    skipped.append(pair)
                else:
                    active.append(pair)
        if not active:
            return deduped, []
        return active, skipped

    def _is_tts_candidate_cooling(self, voice: str, rate: str) -> bool:
        with self._tts_breaker_lock:
            return self._tts_breaker_until.get((voice, rate), 0.0) > time.monotonic()

    @staticmethod
    def _is_connection_closed_before_audio(exc: Exception) -> bool:
        return any(
            klass.__name__ == "ConnectionClosedBeforeAudio" for klass in type(exc).__mro__
        )

    def _note_tts_candidate_failure(self, voice: str, rate: str, exc: Exception) -> None:
        """Abre o breaker do par (voz, rate) após N falhas seguidas de 1006.

        Só ``ConnectionClosedBeforeAudio`` conta (cancelamento, timeout e
        respostas vazias não abrem o breaker).
        """
        if not self._is_connection_closed_before_audio(exc):
            return
        pair = (voice, rate)
        opened = False
        with self._tts_breaker_lock:
            fails = self._tts_breaker_fails.get(pair, 0) + 1
            if fails >= self._TTS_BREAKER_FAILURES:
                self._tts_breaker_fails[pair] = 0
                self._tts_breaker_until[pair] = (
                    time.monotonic() + self._TTS_BREAKER_COOLDOWN_SECONDS
                )
                opened = True
            else:
                self._tts_breaker_fails[pair] = fails
        if opened:
            print(
                f"[Audio] Circuit breaker TTS aberto por "
                f"{int(self._TTS_BREAKER_COOLDOWN_SECONDS)}s para ({voice}, {rate})",
                flush=True,
            )

    def _note_tts_candidate_success(self, voice: str, rate: str) -> None:
        pair = (voice, rate)
        with self._tts_breaker_lock:
            self._tts_breaker_fails.pop(pair, None)
            self._tts_breaker_until.pop(pair, None)

    def _clear_tts_breaker(self) -> None:
        with self._tts_breaker_lock:
            self._tts_breaker_fails.clear()
            self._tts_breaker_until.clear()

    # ------------------------------------------------------------------ #
    # Cancelamento cooperativo do warmup em voo
    # ------------------------------------------------------------------ #
    def _set_warmup_future(self, future) -> None:
        with self._tts_warmup_future_lock:
            self._tts_warmup_future = future

    def _clear_warmup_future(self, future=None) -> None:
        with self._tts_warmup_future_lock:
            if future is None or self._tts_warmup_future is future:
                self._tts_warmup_future = None

    def _cancel_warmup_future(self) -> None:
        """Cancela a síntese de warmup em voo (chamado por speak/cancel/invalidate).

        Não adquire ``_tts_synth_lock``: apenas pede cancelamento ao future, então
        ``cancel_tts()``/barge-in continuam instantâneos.
        """
        with self._tts_warmup_future_lock:
            future = self._tts_warmup_future
            self._tts_warmup_future = None
        if future is not None:
            try:
                future.cancel()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Warmup silencioso do cache (respostas reais do FastCommandRouter)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _warmup_phrases() -> list[str]:
        """Strings EXATAS que o FastCommandRouter/tools retornam ao TTS.

        Fontes: ``skills/fast_router.py`` (sites comuns -> ``"Abrindo X."``) e
        ``skills/tools_registry.py`` (apps -> ``"Aplicativo 'x' iniciado."``,
        volume/mídia/mute/sistema). Não são comandos do usuário: são respostas.
        """
        return [
            # ---- Bloco "hot-first" (primeiras _TTS_WARMUP_HOT_PHRASES frases) ----
            # Controle de energia (PowerController): 8 frases estáticas — respostas
            # interativas, sensíveis a latência (usuário aguardando confirmação).
            "Tem certeza de que deseja desligar o computador?",
            "Tem certeza de que deseja reiniciar o computador?",
            "Confirmado. Fechando aplicativos e desligando o computador.",
            "Confirmado. Fechando aplicativos e reiniciando o computador.",
            "Certo, desligamento cancelado.",
            "Certo, reinício cancelado.",
            "Não recebi uma resposta a tempo. Comando cancelado por segurança.",
            "Não entendi uma confirmação clara. Comando cancelado por segurança.",
            # Atalhos de site mais usados (FastCommandRouter._route_common_site).
            "Abrindo Youtube.",
            "Abrindo Google.",
            "Abrindo Gmail.",
            "Abrindo Github.",
            # ---- Demais frases (gap maior) ----
            # Controle de energia: as 10 perguntas paramétricas mais comuns
            # (durações usuais). As demais durações continuam dinâmicas (miss).
            "Tem certeza de que deseja desligar o computador em 1 minuto?",
            "Tem certeza de que deseja desligar o computador em 5 minutos?",
            "Tem certeza de que deseja desligar o computador em 10 minutos?",
            "Tem certeza de que deseja desligar o computador em 15 minutos?",
            "Tem certeza de que deseja desligar o computador em 30 minutos?",
            "Tem certeza de que deseja reiniciar o computador em 1 minuto?",
            "Tem certeza de que deseja reiniciar o computador em 5 minutos?",
            "Tem certeza de que deseja reiniciar o computador em 10 minutos?",
            "Tem certeza de que deseja reiniciar o computador em 15 minutos?",
            "Tem certeza de que deseja reiniciar o computador em 30 minutos?",
            # Sites comuns restantes.
            "Abrindo Whatsapp.",
            "Abrindo Instagram.",
            "Abrindo Facebook.",
            "Abrindo Twitter.",
            "Abrindo Netflix.",
            "Abrindo Twitch.",
            "Abrindo Spotify Web.",
            # Aplicativos (ToolsRegistry.open_application).
            "Aplicativo 'chrome' iniciado.",
            "Aplicativo 'firefox' iniciado.",
            "Aplicativo 'spotify' iniciado.",
            "Aplicativo 'discord' iniciado.",
            "Aplicativo 'vscode' iniciado.",
            # Áudio/mídia/mute (ToolsRegistry).
            "Volume aumentado.",
            "Volume diminuído.",
            "Áudio do sistema mutado.",
            "Áudio do sistema ativado.",
            "Microfone mutado.",
            "Microfone ativado.",
            "Mídia executada: play_pause.",
            "Mídia executada: next.",
            "Mídia executada: previous.",
            # Sistema/stealth/timers (ToolsRegistry).
            "Travando a sessão.",
            "Modo silencioso ativado.",
            "Modo silencioso desativado.",
            "Nenhum timer ativo.",
        ]

    def _warmup_tts_cache(
        self, warmup_generation: int | None = None, restart: bool = False
    ) -> None:
        """Pré-sintetiza (sem tocar) as confirmações estáticas mais usadas.

        Roda em thread daemon (~2s após ``start()``; com ``restart=True`` espera
        ``_TTS_WARMUP_RESTART_DELAY_SECONDS``) e cede a vez quando o TTS real
        está ocupado. A síntese em si acontece em ``_synthesize_sentence``
        (``is_warmup=True``), que só sintetiza com ``_tts_synth_lock`` livre e
        re-checa ``_tts_busy`` lá dentro — nunca disputa rede/latência com a
        resposta ao vivo. Cadência: gap curto no bloco hot-first, gap maior no
        resto e micro-pausa por lote (evita rate-limit/1006 na Microsoft).

        ``warmup_generation`` (``_warmup_generation``) encerra cooperativamente
        este warmup quando o cache é invalidado. No ``finally``, se
        ``_warmup_restart_pending`` estiver ligado, o novo ciclo é disparado
        aqui — no máximo 1 thread de warmup e o reaquecimento nunca se perde.
        """
        try:
            # Pré-importa o DSP pesado já no boot (thread de warmup) para tirar o
            # import frio (~660 ms do noisereduce) do caminho do 1º comando de voz.
            for module_name in ("noisereduce", "scipy.signal"):
                try:
                    importlib.import_module(module_name)
                except Exception:
                    pass
            initial_delay = (
                self._TTS_WARMUP_RESTART_DELAY_SECONDS if restart else 2.0
            )
            if self._warmup_stop.wait(initial_delay):
                return
            phrases = list(self._warmup_phrases())
            index = 0
            consecutive_failures = 0
            batch_count = 0
            while index < len(phrases):
                if self._warmup_stop.is_set():
                    return
                if warmup_generation is not None and warmup_generation != self._warmup_generation:
                    return
                if self._tts_busy.is_set():
                    # Resposta ao vivo em andamento: PAUSA sem sintetizar em
                    # paralelo (nunca disputa rede/latência com o usuário).
                    if self._warmup_stop.wait(0.25):
                        return
                    continue
                phrase = phrases[index]
                index += 1
                try:
                    clean = self._clean_tts(phrase)
                    if not clean:
                        continue
                    voice, rate, pitch, fallback = self._resolve_voice(clean, None)
                    if self._is_tts_candidate_cooling(voice, rate):
                        # Voz primária em cooldown do breaker: NÃO aquecer 47
                        # frases com a voz de fallback (agravaria o rate-limit e
                        # poluiria o cache com outra voz).
                        print(
                            "[Audio] Warmup pausado: voz primária em cooldown do circuit breaker.",
                            flush=True,
                        )
                        return
                    candidates, _skipped = self._tts_candidates(voice, rate, fallback)
                    cache_dir = self._tts_cache_dir()
                    cache_path = (
                        cache_dir / f"{self._tts_cache_key(clean, voice, rate, pitch)}.mp3"
                        if cache_dir
                        else None
                    )
                    if cache_path is not None and cache_path.is_file() and cache_path.stat().st_size > 0:
                        continue  # já aquecido
                    generation = self._tts_generation
                    result = self._synthesize_sentence(
                        clean, candidates, pitch, generation, is_warmup=True
                    )
                    if result:
                        consecutive_failures = 0
                    elif (
                        self._warmup_stop.is_set()
                        or self._tts_busy.is_set()
                        or generation != self._tts_generation
                    ):
                        # Cedeu ao live / cancelado: não é falha de rede.
                        continue
                    else:
                        consecutive_failures += 1
                        if consecutive_failures >= self._TTS_WARMUP_MAX_CONSECUTIVE_FAILURES:
                            print(
                                "[Audio] Warmup pausado após falhas consecutivas de conexão TTS.",
                                flush=True,
                            )
                            return
                except Exception as exc:
                    print(f"[Audio] Warmup TTS ignorou '{phrase}': {exc}", flush=True)
                batch_count += 1
                if batch_count >= self._TTS_WARMUP_BATCH:
                    batch_count = 0
                    gap = self._TTS_WARMUP_BATCH_PAUSE_SECONDS
                elif (index - 1) < self._TTS_WARMUP_HOT_PHRASES:
                    gap = self._TTS_WARMUP_HOT_GAP_SECONDS
                else:
                    gap = self._TTS_WARMUP_GAP_SECONDS
                if self._warmup_stop.wait(gap):
                    return
        finally:
            self._finish_warmup_cycle()

    def _start_warmup_thread_locked(
        self, warmup_generation: int | None, restart: bool = True
    ) -> None:
        """Cria/inicia a thread de warmup (chamador deve segurar ``_warmup_lock``)."""
        self._warmup_restart_pending = False
        self._warmup_stop.clear()
        self._warmup_thread = threading.Thread(
            target=self._warmup_tts_cache,
            args=(warmup_generation,),
            kwargs={"restart": restart},
            daemon=True,
            name="BackseatTtsWarmup",
        )
        self._warmup_thread.start()

    def _finish_warmup_cycle(self) -> None:
        """Dispara o reaquecimento pendente (se houver) ao fim de um ciclo."""
        with self._warmup_lock:
            if self._stop_event.is_set():
                self._warmup_restart_pending = False
                return
            if not self._warmup_restart_pending:
                return
            self._start_warmup_thread_locked(self._warmup_generation, restart=True)

    def invalidate_tts_cache(self, restart_warmup: bool = True) -> None:
        """Descarta o cache de TTS em disco e (opcionalmente) reaquece.

        Chamado quando ``tts_rate``/voz mudam (a chave do cache inclui voz,
        rate e pitch, então todas as entradas antigas viram lixo). Um contador
        de geração encerra cooperativamente qualquer warmup em andamento e o
        circuit breaker é zerado (voz/rate novos começam limpos). Se a thread
        antiga não morrer no join, ``_warmup_restart_pending`` faz o ``finally``
        dela subir o novo ciclo — nunca 2 warmups e nunca cache vazio sem
        reaquecer. A remoção dos ``*.mp3`` é best-effort (tolera ``OSError``).
        """
        with self._warmup_lock:
            self._warmup_generation += 1
            new_generation = self._warmup_generation
            previous_thread = self._warmup_thread
            self._warmup_stop.set()
        self._cancel_warmup_future()  # acorda a thread antiga imediatamente
        self._clear_tts_breaker()
        if (
            previous_thread is not None
            and previous_thread.is_alive()
            and previous_thread is not threading.current_thread()
        ):
            previous_thread.join(timeout=2.0)
        removed = 0
        cache_dir = self._tts_cache_dir()
        if cache_dir is not None:
            for old in cache_dir.glob("*.mp3"):
                try:
                    old.unlink()
                    removed += 1
                except OSError:
                    pass
        print(f"[Audio] Cache de TTS invalidado ({removed} arquivo(s)).", flush=True)
        if not restart_warmup or self._stop_event.is_set():
            return
        with self._warmup_lock:
            if (
                previous_thread is not None
                and previous_thread.is_alive()
                and previous_thread is not threading.current_thread()
            ):
                # Thread antiga ainda viva: o finally dela dispara o novo ciclo.
                self._warmup_restart_pending = True
                return
            already_restarted = (
                self._warmup_thread is not None
                and self._warmup_thread is not previous_thread
                and self._warmup_thread.is_alive()
            )
            if not already_restarted:
                self._start_warmup_thread_locked(new_generation, restart=True)

    @classmethod
    def _build_tts_communicate(cls, sentence, voice, rate, pitch, connector, is_warmup: bool = False):
        """Cria o ``edge_tts.Communicate`` com timeouts curtos e retry no laço.

        ``connect_timeout``/``receive_timeout`` curtos falham rápido em socket
        morto (e são ainda mais curtos no warmup). ``max_retries=0`` desliga o
        retry interno (silencioso) do edge-tts: o retry de conexão fica visível
        em ``_render_sentence_mp3``, que aposenta o connector antes de repetir
        na mesma voz. Fakes/legados de teste que não aceitam os kwargs novos
        continuam funcionando via ``TypeError``.
        """
        base_kwargs = {
            "voice": voice,
            "rate": rate,
            "pitch": pitch,
            "connector": connector,
        }
        fast_kwargs = {
            "connect_timeout": (
                cls._TTS_WARMUP_CONNECT_TIMEOUT_SECONDS
                if is_warmup
                else cls._TTS_CONNECT_TIMEOUT_SECONDS
            ),
            "receive_timeout": (
                cls._TTS_WARMUP_RECEIVE_TIMEOUT_SECONDS
                if is_warmup
                else cls._TTS_RECEIVE_TIMEOUT_SECONDS
            ),
            "max_retries": cls._TTS_MAX_RETRIES,
            "retry_delay": cls._TTS_RETRY_DELAY_SECONDS,
        }
        try:
            return edge_tts.Communicate(sentence, **base_kwargs, **fast_kwargs)
        except TypeError:
            return edge_tts.Communicate(sentence, **base_kwargs)

    @staticmethod
    def _is_connection_tts_error(exc: Exception) -> bool:
        """True para erros de conexão/stream em que vale reconectar e retentar."""
        names = {klass.__name__ for klass in type(exc).__mro__}
        if names & {
            "ConnectionClosedBeforeAudio",
            "NoAudioReceived",
            "ClientError",
            "ClientConnectionError",
            "ServerDisconnectedError",
            "ClientOSError",
            "WSServerHandshakeError",
        }:
            return True
        return isinstance(exc, (aiohttp.ClientError, TimeoutError, OSError))

    def _render_sentence_mp3(
        self, sentence, candidates, pitch, generation, is_warmup: bool = False
    ) -> bytes | None:
        """Sintetiza UMA frase testando cada candidato ``(voz, rate)``.

        Executa no loop asyncio persistente (``_ensure_tts_loop``) com
        ``TCPConnector`` IPv4 ``force_close`` (conexão nova por frase: sockets
        ociosos do Edge TTS somavam 4-6s e disparavam
        ``ConnectionClosedBeforeAudio``). Em erro de conexão, aposenta o
        connector (sem derrubar corrotinas vivas) e faz 1 reconexão limpa na
        MESMA voz antes de cair para o próximo candidato/fallback. Cada
        candidato em cooldown do circuit breaker é registrado/limpo aqui.
        Retorna os bytes MP3 ou ``None`` (cancelado/erro).
        """
        self._tts_render_tls.winner = None

        async def synth(selected_voice: str, selected_rate: str):
            output = bytearray()
            started = time.perf_counter()
            first_chunk_ms: float | None = None
            connector = self._acquire_tts_connector()
            try:
                communicator = self._build_tts_communicate(
                    sentence, selected_voice, selected_rate, pitch, connector,
                    is_warmup=is_warmup,
                )
                # ``aclosing`` fecha a WebSocket na hora em saída antecipada por
                # mudança de geração (antes ficava para o GC consumir quota).
                async with contextlib.aclosing(communicator.stream()) as stream:
                    async for chunk in stream:
                        if not self._is_current_tts(generation):
                            return b"", None, None
                        if chunk.get("type") == "audio":
                            if first_chunk_ms is None:
                                first_chunk_ms = (time.perf_counter() - started) * 1000.0
                            output.extend(chunk["data"])
            finally:
                await self._release_tts_connector(connector)
            download_ms = (time.perf_counter() - started) * 1000.0
            return bytes(output), first_chunk_ms, download_ms

        loop = self._ensure_tts_loop()
        last_error: Exception | None = None
        # Telemetria por frase: nº real de tentativas e tempo gasto em falhas
        # (inclui o reset do connector). Antes o retry interno do edge-tts era
        # silencioso e inflava ``first_chunk`` sem deixar rastro.
        attempts_used = 0
        retry_ms = 0.0
        for selected_voice, selected_rate in candidates:
            if not self._is_current_tts(generation):
                return None
            attempts = 2  # 1 tentativa + 1 reconexão limpa na MESMA voz
            for attempt in range(attempts):
                future = None
                attempt_started = time.perf_counter()
                try:
                    future = asyncio.run_coroutine_threadsafe(
                        synth(selected_voice, selected_rate), loop
                    )
                    if is_warmup:
                        self._set_warmup_future(future)
                    mp3, first_chunk_ms, download_ms = future.result(
                        timeout=self._TTS_SENTENCE_TIMEOUT_SECONDS
                    )
                except (asyncio.CancelledError, concurrent.futures.CancelledError):
                    # Cancelado porque o live/stop assumiu: sai quieto — SEM log
                    # de falha, SEM resetar connector, SEM retry e SEM breaker.
                    return None
                except Exception as exc:
                    if future is not None:
                        future.cancel()
                    last_error = exc
                    attempts_used += 1
                    print(
                        f"[Audio] TTS falhou voz={selected_voice} "
                        f"rate={selected_rate} tentativa={attempt + 1}: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    self._note_tts_candidate_failure(selected_voice, selected_rate, exc)
                    if attempt + 1 < attempts and self._is_connection_tts_error(exc):
                        self._reset_tts_connector_async()
                        retry_ms += (time.perf_counter() - attempt_started) * 1000.0
                        continue
                    retry_ms += (time.perf_counter() - attempt_started) * 1000.0
                    break
                finally:
                    if is_warmup:
                        self._clear_warmup_future(future)
                attempts_used += 1
                if not self._is_current_tts(generation):
                    return None
                if mp3:
                    self._last_tts_first_chunk_ms = first_chunk_ms or 0.0
                    self._last_tts_download_ms = download_ms or 0.0
                    self._last_tts_attempts = attempts_used
                    self._last_tts_retry_ms = retry_ms
                    # Vencedor real: a chave de ESCRITA do cache usa esta voz/rate
                    # (nunca a do candidato primário → sem veneno de fallback).
                    self._tts_render_tls.winner = (selected_voice, selected_rate)
                    self._note_tts_candidate_success(selected_voice, selected_rate)
                    return mp3
                if first_chunk_ms is None and download_ms is None:
                    # Cancelado durante a síntese: não tenta outras vozes.
                    return None
                last_error = RuntimeError("edge-tts retornou áudio vazio")
                break
        self._last_tts_attempts = attempts_used
        self._last_tts_retry_ms = retry_ms
        if last_error is not None:
            print(f"[Audio] TTS: todas as tentativas falharam: {last_error}", flush=True)
        return None

    def _synthesize_sentence(self, sentence, candidates, pitch, generation, is_warmup: bool = False):
        """Devolve ``(mp3_bytes, cache_hit)``; bytes ``None`` em caso de falha.

        O MP3 é decodificado em memória depois (sem arquivos temporários no
        Windows). O disco serve apenas como cache opcional de bytes válidos.

        Cache HIT acontece ANTES de qualquer lock (o caminho real de ``speak()``
        continua < 30 ms e nunca toca em ``_tts_synth_lock``). Só o cache MISS
        entra no lock: o live adquire bloqueante; o warmup tenta sem bloquear e
        desiste — e, ao adquirir, re-checa ``_tts_busy``/``_warmup_stop``
        (duplo check que fecha o TOCTOU warmup x live). A chave de ESCRITA usa
        o candidato vencedor real (``_tts_render_tls.winner``), então áudio de
        voz de fallback nunca é gravado sob a chave da voz primária.
        """
        cache_dir = self._tts_cache_dir()
        voice, rate = candidates[0]
        path = cache_dir / f"{self._tts_cache_key(sentence, voice, rate, pitch)}.mp3" if cache_dir else None
        if path is not None and path.is_file():
            try:
                cached = path.read_bytes()
            except OSError:
                cached = b""
            if cached:
                # LRU real: a poda usa mtime, então o hit precisa "tocar" o
                # arquivo (read_bytes não atualiza mtime). Best-effort: nunca
                # derruba o cache hit (< 30 ms) por causa de um OSError.
                try:
                    os.utime(path, None)
                except OSError:
                    pass
                return cached, True
            # Cache corrompido/vazio (0 bytes): descarta e ressintetiza.
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        # Cache MISS: única parte que pega o lock de síntese. O live adquire
        # bloqueante; o warmup tenta sem bloquear e desiste (não disputa rede).
        if is_warmup:
            if not self._tts_synth_lock.acquire(blocking=False):
                return None
        else:
            self._tts_synth_lock.acquire()
        try:
            if is_warmup and (self._tts_busy.is_set() or self._warmup_stop.is_set()):
                # Duplo check: fecha o TOCTOU entre o gate do warmup e o lock.
                return None
            self._tts_render_tls.winner = None
            mp3 = self._render_sentence_mp3(
                sentence, candidates, pitch, generation, is_warmup=is_warmup
            )
            if not mp3:
                return None
            winner = getattr(self._tts_render_tls, "winner", None) or candidates[0]
            store_voice, store_rate = winner
            store_path = (
                cache_dir / f"{self._tts_cache_key(sentence, store_voice, store_rate, pitch)}.mp3"
                if cache_dir
                else None
            )
            if store_path is not None:
                tmp = store_path.with_name(store_path.name + ".part")
                try:
                    tmp.write_bytes(mp3)
                    tmp.replace(store_path)
                    self._prune_tts_cache(cache_dir)
                except OSError:
                    try:
                        store_path.write_bytes(mp3)
                    except OSError:
                        pass
                    finally:
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
            return mp3, False
        finally:
            self._tts_synth_lock.release()

    def _wait_playback(self, generation: int) -> None:
        while self._is_current_tts(generation):
            try:
                stream = sd.get_stream()
                if stream is None or not stream.active:
                    break
            except Exception:
                break
            time.sleep(0.03)

    def _tts_thread(
        self,
        text: str,
        open_follow_up: bool,
        generation: int | None = None,
        profile_id: str | None = None,
    ) -> None:
        generation = self._tts_generation if generation is None else generation
        cancelled = False
        speak_start = time.perf_counter()
        first_audio_done = False
        try:
            voice, rate, pitch, fallback = self._resolve_voice(text, profile_id)
            # Candidatos (voz, rate): principal → fallback de voz → principal +0%,
            # já filtrados pelo circuit breaker (pares em cooldown são pulados).
            candidates, skipped_candidates = self._tts_candidates(voice, rate, fallback)
            skipped_labels = [
                f"{cand_voice}{cand_rate}" for cand_voice, cand_rate in skipped_candidates
            ]
            sentences = self._split_sentences(text) or [text]
            results: queue.Queue = queue.Queue()
            winner_box: dict[str, str] = {}

            def synth_worker() -> None:
                for sentence in sentences:
                    if not self._is_current_tts(generation):
                        results.put(None)
                        return
                    try:
                        item = self._synthesize_sentence(sentence, candidates, pitch, generation)
                    except Exception as exc:
                        print(f"[Audio] Erro TTS na frase: {exc}", flush=True)
                        results.put(None)
                        return
                    winner = getattr(self._tts_render_tls, "winner", None)
                    if winner:
                        winner_box["label"] = f"{winner[0]}{winner[1]}"
                    results.put(item)

            threading.Thread(target=synth_worker, daemon=True, name="BackseatTtsSynth").start()
            for _ in sentences:
                try:
                    item = results.get(timeout=self._TTS_SENTENCE_TIMEOUT_SECONDS)
                except queue.Empty:
                    print("[Audio] TTS: timeout aguardando a síntese; abortando.", flush=True)
                    cancelled = True
                    break
                if item is None or not self._is_current_tts(generation):
                    cancelled = True
                    break
                mp3, hit = item
                decode_start = time.perf_counter()
                try:
                    # Decodificação em memória: nenhum arquivo temporário no Windows.
                    samples, sample_rate = self._decode_tts_bytes(mp3)
                except Exception as exc:
                    print(f"[Audio] Falha ao decodificar o áudio do TTS: {exc}", flush=True)
                    cancelled = True
                    break
                self._last_tts_decode_ms = (time.perf_counter() - decode_start) * 1000.0
                if not self._is_current_tts(generation):
                    cancelled = True
                    break
                newly_first = False
                with self._tts_lock:
                    if generation != self._tts_generation:
                        cancelled = True
                        break
                    sd.play(samples, sample_rate, blocking=False)
                    if not first_audio_done:
                        first_audio_done = True
                        newly_first = True
                        self._last_ttfa_ms = (time.perf_counter() - speak_start) * 1000.0
                        self._last_tts_cache = "hit" if hit else "miss"
                if newly_first:
                    if self._last_tts_cache == "hit":
                        print(f"[TTS] ttfa={self._last_ttfa_ms:.1f}ms cache=hit", flush=True)
                    else:
                        # Tentativas reais + tempo perdido em falhas: distingue
                        # "servidor lento" de "retry silencioso".
                        retry_part = (
                            f" retry={self._last_tts_retry_ms:.0f}ms"
                            if self._last_tts_retry_ms > 0
                            else ""
                        )
                        winner_label = winner_box.get("label") or f"{voice}{rate}"
                        skipped_part = (
                            f" breaker=skip:{','.join(skipped_labels)}"
                            if skipped_labels
                            else ""
                        )
                        print(
                            f"[TTS] ttfa={self._last_ttfa_ms:.1f}ms "
                            f"first_chunk={self._last_tts_first_chunk_ms:.1f}ms "
                            f"download={self._last_tts_download_ms:.1f}ms "
                            f"decode={self._last_tts_decode_ms:.1f}ms "
                            f"attempts={self._last_tts_attempts}{retry_part}"
                            f" cand={winner_label}{skipped_part} cache=miss",
                            flush=True,
                        )
                    self.first_audio_played.emit(int(self._last_ttfa_ms), self._last_tts_cache)
                self._wait_playback(generation)
                if not self._is_current_tts(generation):
                    cancelled = True
                    break
        except Exception as exc:
            print(f"[Audio] Erro TTS: {exc}", flush=True)
            self.status_message.emit(f"Erro TTS: {exc}")
            cancelled = True
        finally:
            # NUNCA deixa o estado preso em "speaking": se este turno ainda é o
            # atual, limpa o busy e devolve a UI ao ocioso mesmo em erro/cancel.
            with self._tts_lock:
                is_current = generation == self._tts_generation
                if is_current:
                    self._tts_busy.clear()
            if is_current:
                self._set_state("idle")
                # Descarta amostras residuais e arma um curto cooldown no detector
                # de wake word, para o eco da própria resposta não disparar uma nova
                # escuta imediatamente após o término do TTS.
                self._discard_queued_audio()
                self._reset_wake_detector(cooldown=self.POST_TTS_WAKE_COOLDOWN)
                self.speaking_finished.emit()
                # Só sinaliza fala "completa" quando o turno terminou de fato
                # (sem cancelamento/erro); usado pela confirmação de energia.
                if not cancelled:
                    self.speaking_completed.emit(int(generation))
                if open_follow_up and not cancelled and not self.config.get("stealth_mode", False):
                    self.follow_up_open_requested.emit(int(self.config.get("follow_up_seconds", 6)))

    def _is_current_tts(self, generation: int) -> bool:
        with self._tts_lock:
            return generation == self._tts_generation

    def cancel_tts(self) -> None:
        """Invalida qualquer síntese/reprodução e devolve o estado ao repouso."""
        with self._tts_lock:
            self._tts_generation += 1
            self._cancel_warmup_future()
            self._tts_busy.clear()
            try:
                sd.stop()
            except Exception as exc:
                print(f"[Audio] Não foi possível cancelar o TTS: {exc}", flush=True)
        if self._state == "speaking":
            self._set_state("idle")

    @staticmethod
    def _decode_tts_bytes(mp3_bytes: bytes) -> tuple[np.ndarray, int]:
        """Decodifica MP3 em memória (sem arquivos → sem locks no Windows)."""
        decoded = miniaudio.decode(mp3_bytes, output_format=miniaudio.SampleFormat.SIGNED16)
        samples = np.frombuffer(decoded.samples, dtype=np.int16).copy()
        if decoded.nchannels > 1:
            samples = samples.reshape(-1, decoded.nchannels)
        return samples, decoded.sample_rate

    def play_chime(self) -> None:
        if not self.config.get("activation_chime_enabled", True):
            return
        try:
            sample_rate = 44100
            first_count = int(sample_rate * 0.035)
            second_count = int(sample_rate * 0.050)
            volume = max(0.05, min(0.60, float(self.config.get("activation_chime_volume", 0.20))))

            def tone(frequency: float, count: int, offset: int = 0) -> np.ndarray:
                t = np.arange(count, dtype=np.float32) / sample_rate
                fade_in = 1.0 - np.exp(-t / 0.0015)
                fade_in = np.clip(fade_in, 0.0, 1.0)
                remaining = np.arange(count - 1, -1, -1, dtype=np.float32) / sample_rate
                fade_out = 1.0 - np.exp(-remaining / 0.009)
                envelope = np.minimum(fade_in, fade_out)
                return (volume * envelope * np.sin(2 * np.pi * frequency * (t + offset / sample_rate))).astype(np.float32)

            samples = np.concatenate((tone(740.0, first_count), tone(1108.0, second_count, first_count)))

            def play() -> None:
                try:
                    sd.play(samples, sample_rate, blocking=False)
                except Exception as exc:
                    print(f"[Audio] Chime indisponível: {exc}", flush=True)

            threading.Thread(target=play, daemon=True, name="BackseatChime").start()
        except Exception as exc:
            print(f"[Audio] Chime indisponível: {exc}", flush=True)

    def play_alert_melody(self) -> None:
        try:
            notes = [(523.25, 0.15), (659.25, 0.15), (783.99, 0.15), (1046.50, 0.3)]
            parts = [0.12 * np.sin(2 * np.pi * f * np.arange(int(SAMPLE_RATE * d)) / SAMPLE_RATE) for f, d in notes]
            sd.play(np.concatenate(parts).astype(np.float32), SAMPLE_RATE, blocking=True)
        except Exception as exc:
            print(f"[Audio] Alerta sonoro indisponível: {exc}", flush=True)
