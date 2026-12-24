from __future__ import annotations

import json
import os
import threading

import numpy as np


# Stop-words diretas aceitas durante o raciocínio (Gemini em voo) e a fala da
# IA. O reconhecimento usa uma gramática Vosk fechada, então o custo de CPU é
# baixo e a reação fica abaixo de ~250 ms, sem gastar nenhuma chamada de API.
DEFAULT_STOP_WORDS = ("pare", "para", "chega", "cancela", "cancele")


class StopWordDetector:
    """Detecção offline e leve de stop-words via Vosk (gramática restrita).

    Reutiliza o modelo Vosk já embarcado (o mesmo do wake word), mas com um
    ``KaldiRecognizer`` limitado ao vocabulário fechado de stop-words + ``[unk]``.
    Isso evita frases livres: qualquer coisa fora da gramática vira ``[unk]`` e é
    ignorada, mantendo falsos positivos baixos durante raciocínio/TTS.

    Quando o modelo Vosk não está disponível, ``available`` fica ``False`` e o
    chamador deve usar o fallback (wake word barge-in + atalho de teclado).
    """

    def __init__(self, config_manager, words=DEFAULT_STOP_WORDS, autoload: bool = True):
        self.config = config_manager
        raw_words = words
        if config_manager is not None:
            try:
                configured = config_manager.get("stop_words", words)
                if configured:
                    raw_words = configured
            except Exception:
                raw_words = words
        cleaned = []
        for word in raw_words or ():
            value = str(word).strip().lower()
            if value and value not in cleaned:
                cleaned.append(value)
        self.words = cleaned or list(DEFAULT_STOP_WORDS)
        self._model = None
        self._recognizer = None
        self._lock = threading.RLock()
        self.last_error = ""
        self.available = False
        if autoload:
            self.load()

    def _grammar(self) -> list[str]:
        return list(dict.fromkeys([*self.words, "[unk]"]))

    def load(self) -> None:
        """Carrega o modelo Vosk e o reconhecedor de gramática restrita."""
        with self._lock:
            self._recognizer = None
            try:
                from vosk import KaldiRecognizer, Model as VoskModel

                model_path = self.config.resolve_vosk_model_path()
                if not model_path or not os.path.isdir(model_path):
                    raise FileNotFoundError(f"Modelo Vosk não encontrado: {model_path}")
                self._model = VoskModel(model_path)
                self._recognizer = KaldiRecognizer(
                    self._model, 16000, json.dumps(self._grammar(), ensure_ascii=False)
                )
                self.available = True
                print(f"[StopWord] Vosk ativo; gramática={self._grammar()}", flush=True)
            except Exception as exc:
                self.available = False
                self.last_error = f"StopWord indisponível: {type(exc).__name__}: {exc}"
                print(f"[StopWord] {self.last_error}", flush=True)

    def reset(self) -> None:
        with self._lock:
            if self._recognizer is not None:
                try:
                    self._recognizer.Reset()
                except Exception:
                    pass

    def process_frame(self, pcm_int16_512: np.ndarray) -> bool:
        """Retorna ``True`` quando uma stop-word é reconhecida no frame."""
        frame = np.asarray(pcm_int16_512)
        if frame.dtype != np.int16 or frame.ndim != 1 or frame.size != 512:
            raise ValueError("StopWordDetector espera frame PCM mono int16 de 512 amostras")
        if not self.available or self._recognizer is None:
            return False
        words = set(self.words)
        with self._lock:
            try:
                raw = frame.tobytes()
                accepted = self._recognizer.AcceptWaveform(raw)
                payload = (
                    self._recognizer.Result() if accepted else self._recognizer.PartialResult()
                )
                text = str(json.loads(payload).get("text" if accepted else "partial", ""))
            except Exception as exc:
                self.last_error = f"Erro no StopWord Vosk: {type(exc).__name__}: {exc}"
                print(f"[StopWord] {self.last_error}", flush=True)
                try:
                    self._recognizer.Reset()
                except Exception:
                    pass
                return False
        hit = any(token in words for token in text.split())
        if hit:
            print(f"[StopWord] detectado: {text!r}", flush=True)
            # Reset sempre (parcial ou final) para não disparar duas vezes no
            # mesmo turno enquanto o recognizer ainda acumula o restante da frase.
            try:
                self._recognizer.Reset()
            except Exception:
                pass
        return hit

    def close(self) -> None:
        with self._lock:
            self._recognizer = None
            self._model = None
            self.available = False
