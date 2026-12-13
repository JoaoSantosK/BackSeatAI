from __future__ import annotations

import numpy as np


class NeuralVAD:
    """Silero VAD via silero-vad-lite; fallback adaptativo por RMS."""

    def __init__(self, sample_rate: int = 16000, model_path: str | None = None):
        self.sample_rate = sample_rate
        self._vad = None
        self._noise = 0.008
        try:
            from silero_vad_lite import SileroVAD
            self._vad = SileroVAD(sample_rate=sample_rate, model_path=model_path)
            self.engine = "Silero ONNX"
        except Exception as exc:
            self.engine = "RMS fallback"
            print(f"[VAD] Silero indisponível, usando RMS fallback: {exc}", flush=True)
        print(f"[VAD] Motor ativo: {self.engine}", flush=True)

    def is_speech_prob(self, pcm_int16: np.ndarray) -> float:
        frame = np.asarray(pcm_int16)
        if frame.dtype != np.int16 or frame.ndim != 1 or frame.size != 512:
            raise ValueError("NeuralVAD espera exatamente 512 amostras mono int16 a 16 kHz")
        if self._vad is not None:
            try:
                # silero-vad-lite aceita 512 amostras float32 em [-1, 1],
                # não PCM int16. process mantém o estado entre frames.
                normalized = (frame.astype(np.float32) / 32768.0).copy()
                return float(np.clip(self._vad.process(normalized), 0.0, 1.0))
            except Exception as exc:
                print(f"[VAD] Erro Silero, fallback RMS: {exc}", flush=True)
                self._vad = None
                self.engine = "RMS fallback"
                print("[VAD] Motor ativo: RMS fallback", flush=True)
        rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) / 32768.0
        if rms < self._noise * 1.7:
            self._noise = 0.98 * self._noise + 0.02 * rms
        threshold = max(self._noise * 2.2, 0.012)
        return float(np.clip((rms - threshold) / max(threshold * 2.0, 1e-6), 0.0, 1.0))

    def update_noise_floor(self, pcm_int16: np.ndarray) -> None:
        frame = np.asarray(pcm_int16, dtype=np.int16)
        if frame.size != 512:
            raise ValueError("noise floor espera 512 amostras")
        rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) / 32768.0
        if rms < max(self._noise * 1.7, 0.02):
            self._noise = 0.995 * self._noise + 0.005 * rms

    def reset(self) -> None:
        self._noise = 0.008
        if self._vad is not None:
            self._vad.reset()
