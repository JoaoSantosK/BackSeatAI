from __future__ import annotations

import difflib
import json
import os
import sys
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np
from vosk import KaldiRecognizer, Model as VoskModel, SetLogLevel

SetLogLevel(-1)


def _phonetic(text: str) -> str:
    value = unicodedata.normalize("NFD", text.lower())
    value = "".join(c for c in value if unicodedata.category(c) != "Mn")
    value = value.replace("ph", "f").replace("rr", "r").replace("ss", "s")
    for a, b in (("y", "i"), ("w", "u"), ("k", "c")):
        value = value.replace(a, b)
    out = []
    for i, c in enumerate(value):
        if c == "h" and (i == 0 or value[i - 1] not in "cln"):
            continue
        if not out or out[-1] != c:
            out.append(c)
    return "".join(out)


class WakeWordDetector:
    """Detecção offline com openWakeWord ONNX e fallback opcional para Vosk."""

    OPENWAKEWORD_SAMPLES = 1280
    COOLDOWN_SECONDS = 1.5

    def __init__(self, config_manager, autoload: bool = True):
        self.config = config_manager
        self._oww_model = None
        self._vosk_model = None
        self._recognizer = None
        self._vosk_frames: list[np.ndarray] = []
        self._engine = ""
        self._requested_engine = "openwakeword"
        self._model_name = ""
        self._model_key = ""
        self.last_error = ""
        self._oww_pending = np.empty(0, dtype=np.int16)
        self._last_partial = ""
        self._debug_frames = 0
        self._last_score_log = 0.0
        self._cooldown_until = 0.0
        self._lock = threading.RLock()
        if autoload:
            self.reload()

    def reload(self) -> None:
        with self._lock:
            self._close_unlocked()
            self._oww_pending = np.empty(0, dtype=np.int16)
            self._cooldown_until = 0.0
            self.last_error = ""
            mode = str(self.config.get("wake_word_engine", "vosk_grammar")).lower()
            if mode == "vosk":
                mode = "vosk_grammar"
            elif mode == "auto":
                mode = "auto"
            if mode not in {"auto", "openwakeword", "vosk_grammar"}:
                mode = "vosk_grammar"
            self._requested_engine = mode
            if mode != "vosk_grammar":
                try:
                    self._load_openwakeword()
                    return
                except Exception as exc:
                    self.last_error = f"openWakeWord indisponível: {type(exc).__name__}: {exc}"
                    print(f"[WakeWord] {self.last_error}", flush=True)
                    if mode == "openwakeword":
                        self._engine = "none"
                        return
            self._load_vosk(grammar=(mode == "vosk_grammar"))

    def _load_openwakeword(self) -> None:
        from openwakeword.model import Model
        from core.config_manager import resource_path

        package_models_dir = Path(__import__("openwakeword").__file__).resolve().parent / "resources" / "models"
        # Em dev: raiz do projeto. Congelado: _MEIPASS (embarcado via --add-data)
        # e também ao lado do executável (caso os modelos sejam copiados depois).
        candidate_dirs = [Path(resource_path("models")) / "openwakeword"]
        if getattr(sys, "frozen", False):
            candidate_dirs.append(Path(sys.executable).resolve().parent / "models" / "openwakeword")
        feature_dir = next(
            (d for d in candidate_dirs if (d / "melspectrogram.onnx").is_file()),
            package_models_dir,
        )
        feature_kwargs = {
            "melspec_model_path": str(feature_dir / "melspectrogram.onnx"),
            "embedding_model_path": str(feature_dir / "embedding_model.onnx"),
        }
        custom_path = str(self.config.get("oww_custom_model_path", "")).strip()
        if custom_path and Path(custom_path).is_file() and custom_path.lower().endswith(".onnx"):
            models = [custom_path]
            self._model_name = Path(custom_path).stem
            self._model_key = self._model_name
            self._oww_model = Model(wakeword_models=models, inference_framework="onnx", **feature_kwargs)
        else:
            self._model_name = str(self.config.get("oww_builtin_model", "hey_jarvis")).strip().lower()
            if self._model_name not in {"hey_jarvis", "alexa", "hey_mycroft", "hey_rhasspy"}:
                self._model_name = "hey_jarvis"
            bundled_model = next(
                (d / f"{self._model_name}_v0.1.onnx" for d in candidate_dirs
                 if (d / f"{self._model_name}_v0.1.onnx").is_file()),
                None,
            )
            if bundled_model is not None:
                model_path = str(bundled_model)
            else:
                package_model = package_models_dir / f"{self._model_name}_v0.1.onnx"
                if not package_model.is_file():
                    raise FileNotFoundError(f"Modelo ONNX não encontrado: {self._model_name}_v0.1.onnx")
                model_path = str(package_model)
            self._model_key = Path(model_path).stem
            self._oww_model = Model(wakeword_models=[model_path], inference_framework="onnx", **feature_kwargs)
        self._engine = "openwakeword"
        self._oww_pending = np.empty(0, dtype=np.int16)
        threshold = float(self.config.get("oww_threshold", 0.35))
        print(f"[WakeWord] openWakeWord ativo: {self._model_name.removesuffix('_v0.1')} (threshold={threshold:.2f})", flush=True)

    def _grammar_words(self, wake_word: str) -> list[str]:
        word = " ".join(str(wake_word).strip().lower().split())
        if not word:
            word = "jarvis"
        words = [word]
        variations = {
            "jarvis": ["jarves", "jarvis."],
            "computador": ["computador."],
        }
        words.extend(variations.get(word, []))
        words.extend(str(alias).strip().lower() for alias in self.config.get("wake_word_aliases", []) or [] if str(alias).strip())
        words.append("[unk]")
        return list(dict.fromkeys(words))

    def _load_vosk(self, grammar: bool = True) -> None:
        try:
            model_path = self.config.resolve_vosk_model_path()
            if not model_path or not os.path.isdir(model_path):
                raise FileNotFoundError(f"Modelo Vosk não encontrado: {model_path}")
            self._vosk_model = VoskModel(model_path)
            wake = str(self.config.get("wake_word", "jarvis"))
            grammar_words = self._grammar_words(wake)
            self._recognizer = KaldiRecognizer(self._vosk_model, 16000, json.dumps(grammar_words, ensure_ascii=False)) if grammar else KaldiRecognizer(self._vosk_model, 16000)
            self._engine = "vosk"
            aliases = self.config.get("wake_word_aliases", []) or []
            mode_name = "gramática" if grammar else "compatibilidade"
            print(f"[WakeWord] Vosk {mode_name} ativo; wake_word={wake!r}; grammar={grammar_words if grammar else 'vocabulário aberto'}; aliases={aliases!r}; sample_rate=16000; frame=512 int16", flush=True)
        except Exception as exc:
            self._engine = "none"
            self.last_error = f"Vosk indisponível: {exc}"
            print(f"[WakeWord] {self.last_error}", flush=True)

    @staticmethod
    def _match_text(text: str, targets: list[str]) -> bool:
        words = text.lower().split()
        candidates = ["".join(words[i:i+n]) for n in (1, 2, 3) for i in range(max(0, len(words)-n+1))]
        candidates.append("".join(words))
        for candidate in candidates:
            norm = _phonetic(candidate)
            for target in targets:
                target_norm = _phonetic(target)
                if len(norm) >= 3 and (norm == target_norm or difflib.SequenceMatcher(None, norm, target_norm).ratio() >= 0.78):
                    return True
        return False

    def process_frame(self, pcm_int16_512: np.ndarray) -> tuple[bool, str]:
        frame = np.asarray(pcm_int16_512)
        if frame.dtype != np.int16 or frame.ndim != 1 or frame.size != 512:
            raise ValueError("WakeWordDetector espera frame PCM mono int16 de 512 amostras")
        with self._lock:
            if self._engine == "openwakeword" and self._oww_model is not None:
                if time.monotonic() < self._cooldown_until:
                    return False, ""
                self._oww_pending = np.concatenate((self._oww_pending, frame))
                while self._oww_pending.size >= self.OPENWAKEWORD_SAMPLES:
                    chunk = self._oww_pending[:self.OPENWAKEWORD_SAMPLES].copy()
                    self._oww_pending = self._oww_pending[self.OPENWAKEWORD_SAMPLES:].copy()
                    try:
                        scores = self._oww_model.predict(chunk)
                        threshold = float(self.config.get("oww_threshold", 0.35))
                        model_score = scores.get(self._model_key, scores.get(self._model_name, 0.0))
                        if isinstance(model_score, dict):
                            model_score = max((float(score) for score in model_score.values()), default=0.0)
                        active_score = float(model_score)
                        now = time.monotonic()
                        if active_score > 0.15 and now - self._last_score_log >= 1.0:
                            print(f"[WakeWord] score {self._model_name.removesuffix('_v0.1')}={active_score:.2f} (threshold={threshold:.2f})", flush=True)
                            self._last_score_log = now
                        if active_score >= threshold:
                            self._oww_pending = np.empty(0, dtype=np.int16)
                            self._oww_model.reset()
                            self._cooldown_until = time.monotonic() + self.COOLDOWN_SECONDS
                            return True, ""
                    except Exception as exc:
                        self.last_error = f"Erro processando openWakeWord: {type(exc).__name__}: {exc}"
                        print(f"[WakeWord] {self.last_error}", flush=True)
                        self._close_unlocked()
                        if self._requested_engine == "auto":
                            self._load_vosk()
                        else:
                            self._engine = "none"
                        break
                if self._engine == "openwakeword":
                    return False, ""
            if self._recognizer is None:
                return False, ""
            self._vosk_frames.append(frame.copy())
            self._debug_frames += 1
            if self._debug_frames == 1:
                rms = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))
                print(f"[WakeWord] Entrada Vosk: dtype={frame.dtype}, samples={frame.size}, min={int(frame.min())}, max={int(frame.max())}, rms={rms:.1f}, bytes={frame.nbytes}", flush=True)
            if len(self._vosk_frames) > 125:
                self._vosk_frames = self._vosk_frames[-125:]
                self._recognizer.Reset()
            raw = frame.tobytes()
            if len(raw) != 1024:
                raise ValueError(f"Frame Vosk inválido: {len(raw)} bytes; esperado 1024")
            try:
                accepted = self._recognizer.AcceptWaveform(raw)
                text = json.loads(self._recognizer.Result() if accepted else self._recognizer.PartialResult()).get("text" if accepted else "partial", "")
            except Exception as exc:
                self.last_error = f"Erro no Vosk: {type(exc).__name__}: {exc}"
                print(f"[WakeWord] {self.last_error}", flush=True)
                self._recognizer.Reset()
                return False, ""
            if not text:
                return False, ""
            if text != self._last_partial:
                print(f"[WakeWord] Vosk {('final' if accepted else 'parcial')}: {text}", flush=True)
                self._last_partial = text
            targets = [str(self.config.get("wake_word", "jarvis"))]
            targets.extend(self.config.get("wake_word_aliases", []) or [])
            assistant_name = str(self.config.get("assistant_name", "")).strip()
            if assistant_name and assistant_name.casefold() not in {item.casefold() for item in targets}:
                targets.append(assistant_name)
            if self._match_text(text, targets):
                self._recognizer.Reset()
                self._vosk_frames.clear()
                return True, ""
            return False, ""

    def _close_unlocked(self) -> None:
        if self._oww_model is not None:
            try:
                self._oww_model = None
            except Exception as exc:
                print(f"[WakeWord] Erro liberando openWakeWord: {exc}", flush=True)
        self._recognizer = None
        self._vosk_model = None
        self._vosk_frames.clear()

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()