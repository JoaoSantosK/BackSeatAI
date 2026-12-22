from __future__ import annotations

import asyncio
import collections
import math
import io
import queue
import re
import threading
import tempfile
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import sounddevice as sd
from PySide6.QtCore import QObject, QTimer, Signal

import edge_tts
import miniaudio
from audio.vad_engine import NeuralVAD
from audio.wake_word_engine import WakeWordDetector

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512
# --- Ajustes de latência do TTS ------------------------------------------------ #
TTS_CACHE_MAX_ENTRIES = 64      # Cache LRU de áudio para respostas curtas.
TTS_CACHE_MAX_TEXT = 90         # Só cacheia textos curtos (<= 90 chars).
TTS_SHORT_TEXT_LIMIT = 120      # Textos curtos viram 1 único bloco de síntese.
TTS_MIN_SENTENCE_CHARS = 25     # Frases menores são agrupadas (evita excesso de requests).
_TTS_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def _split_tts_sentences(text: str) -> list[str]:
    """Divide um texto em frases naturais para sintetizar/tocar em pipeline.

    - Textos curtos (``<= TTS_SHORT_TEXT_LIMIT`` chars) permanecem intactos.
    - Textos longos são quebrados em pontuação final (``. ! ?``) ou quebras de linha.
    - Trechos curtíssimos (< ``TTS_MIN_SENTENCE_CHARS``) são agrupados ao vizinho,
      evitando requisições pequenas em excesso ao edge-tts.
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= TTS_SHORT_TEXT_LIMIT:
        return [text]
    parts = [part.strip() for part in _TTS_SENTENCE_SPLIT_RE.split(text)]
    parts = [part for part in parts if part]
    if not parts:
        return [text]
    merged: list[str] = []
    for part in parts:
        if merged and (
            len(part) < TTS_MIN_SENTENCE_CHARS or len(merged[-1]) < TTS_MIN_SENTENCE_CHARS
        ):
            merged[-1] = f"{merged[-1]} {part}".strip()
        else:
            merged.append(part)
    return merged or [text]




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
    audio_command_captured = Signal(bytes, str)
    status_message = Signal(str)
    speaking_finished = Signal()
    follow_up_open_requested = Signal(int)

    # Curto cooldown (s) armado no detector de wake word após o término do TTS,
    # evitando que o eco residual da resposta dispare uma nova escuta.
    POST_TTS_WAKE_COOLDOWN = 0.5
    # Rótulos de origem usados nos logs para sabermos o que abriu o microfone.
    ORIGIN_TAGS = {
        "wakeword": "[WakeWord]",
        "follow_up": "[FollowUp]",
        "hotkey": "[Hotkey]",
        "ui": "[UI]",
        "manual": "[Audio]",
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
        self._vad: NeuralVAD | None = None
        self._vad_threshold = float(config_manager.get("vad_threshold", 0.30))
        self._vad_silence_seconds = max(1.0, float(config_manager.get("vad_silence_seconds", 1.15)))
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
        # Cache LRU (thread-safe) de áudio sintetizado para textos curtos e
        # determinísticos (ex.: "Abrindo Steam"), evitando re-síntese via edge-tts.
        self._tts_cache: collections.OrderedDict = collections.OrderedDict()
        self._tts_cache_lock = threading.Lock()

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
        # A voz/configuração pode ter mudado: descarta o cache de TTS.
        self._clear_tts_cache()
        self._wake_reload_requested.set()
        self._vad_threshold = float(self.config.get("vad_threshold", 0.30))
        self._vad_silence_seconds = max(1.0, float(self.config.get("vad_silence_seconds", 1.15)))
        self._mic_sensitivity = float(self.config.get("mic_sensitivity", 1.0))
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

    def stop(self) -> None:
        self._stop_event.set()
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception as exc:
                print(f"[Audio] Erro fechando stream: {exc}", flush=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._wake.close()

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
                self._capture_after = time.monotonic() + 0.200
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

    def _begin_listening(self, is_follow_up: bool, keep_preroll: bool = True) -> None:
        self._followup = is_follow_up
        self._set_state("listening")
        self._vad_reset_requested.set()
        self._pre_roll.clear()
        self._recording.clear()
        self._started_speech = False
        self._silence_frames = 0
        self._wait_frames = 0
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

    def trigger_listening(self, is_follow_up: bool = False, origin: str = "manual") -> None:
        if self._muted:
            return
        if self._state in ("processing", "speaking"):
            return
        tag = self.ORIGIN_TAGS.get(origin, "[Audio]")
        print(f"{tag} Escuta iniciada (origem={origin}, follow_up={is_follow_up})", flush=True)
        self._capture_after = time.monotonic() + 0.200
        self._discard_queued_audio()
        self._begin_listening(is_follow_up=is_follow_up, keep_preroll=False)
        self.play_chime()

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
        seconds = pcm.size / SAMPLE_RATE
        peak = int(np.max(np.abs(pcm.astype(np.int32)))) if pcm.size else 0
        self._save_debug_capture(pcm)
        rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)) / 32768.0) if pcm.size else 0.0
        print(f"[Audio] Capturado: {seconds:.1f}s | rate={SAMPLE_RATE} | peak_int16={peak} | rms={rms:.2f} | max_vad_prob={self._attempt_max_vad_prob:.2f}", flush=True)
        self._set_state("processing")
        self.audio_command_captured.emit(wav_bytes, "")
        self._reset_capture()

    @staticmethod
    def _save_debug_capture(pcm: np.ndarray) -> None:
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

    def speak(self, text: str, open_follow_up: bool = True, profile_id: str | None = None) -> None:
        if self.config.get("stealth_mode", False):
            return
        clean = self._clean_tts(text)
        if not clean:
            return
        self._follow_up_timer.stop()
        with self._tts_lock:
            self._tts_generation += 1
            generation = self._tts_generation
            self._tts_busy.set()
            try:
                sd.stop()
            except Exception as exc:
                print(f"[Audio] Não foi possível interromper o TTS anterior: {exc}", flush=True)
        self._set_state("speaking")
        threading.Thread(
            target=self._tts_thread,
            args=(clean, open_follow_up, generation, profile_id),
            daemon=True,
            name="BackseatTTS",
        ).start()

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

    @staticmethod
    def _tts_cache_key(text: str, voice: str, rate: str, pitch: str) -> tuple[str, str, str, str]:
        normalized = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
        return (normalized, voice, rate, pitch)

    def _tts_cache_get(self, key):
        with self._tts_cache_lock:
            value = self._tts_cache.get(key)
            if value is not None:
                self._tts_cache.move_to_end(key)
            return value

    def _tts_cache_put(self, key, value) -> None:
        with self._tts_cache_lock:
            self._tts_cache[key] = value
            self._tts_cache.move_to_end(key)
            while len(self._tts_cache) > TTS_CACHE_MAX_ENTRIES:
                self._tts_cache.popitem(last=False)

    def _clear_tts_cache(self) -> None:
        with self._tts_cache_lock:
            self._tts_cache.clear()

    def _synthesize_sentence(
        self,
        text: str,
        voice: str,
        rate: str,
        pitch: str,
        fallback: str,
        generation: int,
    ) -> tuple[np.ndarray, int] | None:
        """Sintetiza (ou recupera do cache) uma frase: ``(samples, sample_rate)``.

        Retorna ``None`` quando a geração foi cancelada. Levanta exceção em falhas
        reais de síntese/decodificação, para o ``_tts_thread`` logar o erro.
        """
        cache_key = self._tts_cache_key(text, voice, rate, pitch)
        cacheable = len(cache_key[0]) <= TTS_CACHE_MAX_TEXT
        if cacheable:
            cached = self._tts_cache_get(cache_key)
            if cached is not None:
                print(f"[TTS] cache_hit=True texto={text!r}", flush=True)
                return cached

        async def synthesize(selected_voice: str) -> bytes:
            output = bytearray()
            communicator = edge_tts.Communicate(text, voice=selected_voice, rate=rate, pitch=pitch)
            synthesis_start = time.perf_counter()
            first_audio_ms = None
            async for chunk in communicator.stream():
                if not self._is_current_tts(generation):
                    return b""
                if chunk.get("type") == "audio":
                    if first_audio_ms is None:
                        first_audio_ms = (time.perf_counter() - synthesis_start) * 1000.0
                        print(f"[TTS] primeira_amostra={first_audio_ms:.1f}ms voz={selected_voice}", flush=True)
                    output.extend(chunk["data"])
            if not output:
                raise RuntimeError(f"edge-tts não retornou áudio para {selected_voice}")
            synthesis_ms = (time.perf_counter() - synthesis_start) * 1000.0
            print(f"[TTS] sintese={synthesis_ms:.1f}ms primeira_amostra={first_audio_ms:.1f}ms cache_hit=False texto={text!r}", flush=True)
            print(f"[Perf] TTS sintese={synthesis_ms:.1f}ms | 1º áudio={first_audio_ms:.1f}ms", flush=True)
            return bytes(output)

        try:
            mp3 = asyncio.run(synthesize(voice))
        except Exception as primary_error:
            if not self._is_current_tts(generation):
                return None
            if not fallback or fallback == voice:
                raise
            print(f"[Audio] Voz {voice} falhou; tentando fallback {fallback}: {primary_error}", flush=True)
            mp3 = asyncio.run(synthesize(fallback))
        if not self._is_current_tts(generation):
            return None
        decoded = self._decode_tts_bytes(mp3)
        if decoded is None:
            raise RuntimeError("Falha ao decodificar o áudio do TTS.")
        samples, sample_rate = decoded
        if cacheable:
            self._tts_cache_put(cache_key, (samples, sample_rate))
        return samples, sample_rate


    def _tts_thread(
        self,
        text: str,
        open_follow_up: bool,
        generation: int | None = None,
        profile_id: str | None = None,
    ) -> None:
        generation = self._tts_generation if generation is None else generation
        cancelled = False
        executor: ThreadPoolExecutor | None = None
        try:
            if self._is_english(text) and profile_id is None:
                voice = self.config.get("tts_voice_en", "en-US-AndrewNeural")
                rate, pitch, fallback = "+0%", "+0Hz", "en-US-AriaNeural"
            else:
                selected_profile = profile_id or self.config.get("tts_profile", "male_natural")
                preset = VOICE_PRESETS.get(selected_profile, VOICE_PRESETS["male_natural"])
                voice = preset["voice"]
                rate, pitch, fallback = preset["rate"], preset["pitch"], preset["fallback"]
                if profile_id is None:
                    voice = self.config.get("tts_voice", voice)

            sentences = _split_tts_sentences(text)
            if not sentences:
                cancelled = True
                return
            # Pipelining: sintetiza a frase seguinte enquanto a atual é reproduzida.
            # ``max_workers=1`` preserva a ordem e evita sintetizar tudo de uma vez.
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="BackseatTTSPrefetch")
            pending = None
            for index, sentence in enumerate(sentences):
                if not self._is_current_tts(generation):
                    cancelled = True
                    return
                if pending is not None:
                    future = pending
                    pending = None
                else:
                    future = executor.submit(
                        self._synthesize_sentence, sentence, voice, rate, pitch, fallback, generation
                    )
                if index + 1 < len(sentences):
                    pending = executor.submit(
                        self._synthesize_sentence, sentences[index + 1],
                        voice, rate, pitch, fallback, generation,
                    )
                result = future.result()
                if result is None or not self._is_current_tts(generation):
                    cancelled = True
                    return
                samples, sample_rate = result
                with self._tts_lock:
                    if generation != self._tts_generation:
                        cancelled = True
                        return
                    sd.play(samples, sample_rate, blocking=False)
                while self._is_current_tts(generation):
                    try:
                        stream = sd.get_stream()
                        if stream is None or not stream.active:
                            break
                    except Exception:
                        # sounddevice pode invalidar o stream ao terminar a reprodução.
                        break
                    time.sleep(0.02)
                if not self._is_current_tts(generation):
                    try:
                        sd.stop()
                    except Exception:
                        pass
                    cancelled = True
                    return
        except Exception as exc:
            if self._is_current_tts(generation):
                print(f"[Audio] Erro TTS: {exc}", flush=True)
                self.status_message.emit(f"Erro TTS: {exc}")
        finally:
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            with self._tts_lock:
                is_current = generation == self._tts_generation
                if is_current:
                    self._tts_busy.clear()
            if is_current and not cancelled:
                self._set_state("idle")
                # Descarta amostras residuais e arma um curto cooldown no detector
                # de wake word, para o eco da própria resposta não disparar uma nova
                # escuta imediatamente após o término do TTS.
                self._discard_queued_audio()
                self._reset_wake_detector(cooldown=self.POST_TTS_WAKE_COOLDOWN)
                self.speaking_finished.emit()
                if open_follow_up and not self.config.get("stealth_mode", False):
                    self.follow_up_open_requested.emit(int(self.config.get("follow_up_seconds", 6)))

    def _is_current_tts(self, generation: int) -> bool:
        with self._tts_lock:
            return generation == self._tts_generation

    def cancel_tts(self) -> None:
        """Invalida qualquer síntese/reprodução e devolve o estado ao repouso."""
        with self._tts_lock:
            self._tts_generation += 1
            self._tts_busy.clear()
            try:
                sd.stop()
            except Exception as exc:
                print(f"[Audio] Não foi possível cancelar o TTS: {exc}", flush=True)
        if self._state == "speaking":
            self._set_state("idle")

    @staticmethod
    def _decode_tts_bytes(mp3_bytes: bytes) -> tuple[np.ndarray, int] | None:
        """Decodifica MP3 100% em memória (evita I/O e o scan do Defender em temp).

        Usa ``miniaudio.decode`` sobre os bytes; só recorre a um arquivo temporário
        se o decode em memória lançar uma exceção inesperada. Retorna ``None`` se
        ambas as formas falharem.
        """
        try:
            decoded = miniaudio.decode(
                bytes(mp3_bytes), output_format=miniaudio.SampleFormat.SIGNED16
            )
        except Exception as exc:
            print(
                f"[Audio] miniaudio.decode em memória falhou ({exc}); usando fallback em disco.",
                flush=True,
            )
            return AudioEngine._decode_tts_file_fallback(mp3_bytes)
        samples = np.frombuffer(decoded.samples, dtype=np.int16)
        if decoded.nchannels > 1:
            samples = samples.reshape(-1, decoded.nchannels)
        return samples, decoded.sample_rate

    @staticmethod
    def _decode_tts_file_fallback(mp3_bytes: bytes) -> tuple[np.ndarray, int] | None:
        """Fallback raro: grava um temp file e decodifica via ``decode_file``."""
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as temp_file:
                temp_file.write(mp3_bytes)
                temp_path = temp_file.name
            return AudioEngine._decode_tts_file(temp_path)
        except Exception as exc:
            print(f"[Audio] Decodificação TTS (fallback em disco) falhou: {exc}", flush=True)
            return None
        finally:
            if temp_path:
                try:
                    Path(temp_path).unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _decode_tts_file(mp3_path: str) -> tuple[np.ndarray, int]:
        decoded = miniaudio.decode_file(mp3_path, output_format=miniaudio.SampleFormat.SIGNED16)
        samples = np.frombuffer(decoded.samples, dtype=np.int16)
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
