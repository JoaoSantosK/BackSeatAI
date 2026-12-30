from __future__ import annotations

import io
import json
import re
import unicodedata
import wave

import numpy as np
import requests


# Faixas Unicode de scripts tipicamente alucinados quando o áudio é curto:
# Árabe/Persa, Devanagari, Cirílico, Kana, CJK e Hangul. Comparação por
# codepoint (sem regex) para evitar "bad escape \u".
_NON_LATIN_RANGES = (
    (0x0600, 0x06FF),  # Árabe
    (0x0750, 0x077F),  # Árabe estendido
    (0x08A0, 0x08FF),  # Árabe estendido-A
    (0xFB50, 0xFDFF),  # Árabe formas A
    (0xFE70, 0xFEFF),  # Árabe formas B
    (0x0900, 0x097F),  # Devanagari
    (0x0400, 0x04FF),  # Cirílico
    (0x3040, 0x30FF),  # Hiragana/Katakana
    (0x4E00, 0x9FFF),  # CJK ideogramas
    (0xAC00, 0xD7AF),  # Hangul
)


class GroqWhisperSTT:
    """Cliente opcional Groq Whisper com português fixo por padrão."""

    ENDPOINT = "https://api.groq.com/openai/v1/audio/transcriptions"
    PROMPT = (
        "Comandos em português do Brasil: abrir YouTube, Google, Gmail, Spotify, Chrome, "
        "Discord; abrir Fortnite, Rocket League; ativar modo estudo; aumentar e diminuir volume; "
        "pausar música; que dia é hoje; que horas são."
    )
    _HALLUCINATIONS = ("obrigado.", "legendado por", "amara.org")
    _KNOWN_WAKE_WORDS = ("hey jarvis", "ray jarvis", "jarvis", "jarves", "alexa", "hey mycroft")

    def __init__(self, config_manager):
        self.config = config_manager
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {str(config_manager.get('groq_api_key', '')).strip()}"})
        self._vosk_model = None

    def reload(self) -> None:
        """Recria a sessão HTTP aplicando a chave atual (ou removendo se vazia)."""
        self._session = requests.Session()
        api_key = str(self.config.get("groq_api_key", "") or "").strip()
        if api_key:
            self._session.headers.update({"Authorization": f"Bearer {api_key}"})

    def is_configured(self) -> bool:
        return bool(str(self.config.get("groq_api_key", "")).strip())

    def _build_prompt(self) -> str:
        """Prompt PT-BR do Whisper, enriquecido com os nomes das rotinas."""
        base = self.PROMPT
        try:
            routines = self.config.get("routines", {}) or {}
        except Exception:
            routines = {}
        if isinstance(routines, dict) and routines:
            names = [str(name).replace("_", " ").strip() for name in routines.keys()]
            names = [name for name in names if name]
            if names:
                base = f"{base} Rotinas: {', '.join(names)}."
        return base

    @staticmethod
    def _has_non_latin_script(text: str) -> bool:
        """Indica se o texto contém caracteres de scripts não-latinos.

        Protege contra alucinações do Whisper em áudios curtos (ex.: um comando
        em PT-BR transcrito em árabe). A checagem é feita por codepoint.
        """
        for char in str(text or ""):
            code = ord(char)
            for start, end in _NON_LATIN_RANGES:
                if start <= code <= end:
                    return True
        return False

    @staticmethod
    def normalize_text(text: str) -> str:
        value = unicodedata.normalize("NFKC", text or "").casefold()
        value = unicodedata.normalize("NFD", value)
        value = "".join(char for char in value if unicodedata.category(char) != "Mn")
        value = re.sub(r"[^\w\s'-]", " ", value, flags=re.UNICODE)
        return re.sub(r"\s+", " ", value).strip()

    def clean_transcript(self, text: str) -> str:
        normalized = self.normalize_text(text)
        if len(normalized) < 2:
            return ""
        configured = self.normalize_text(str(self.config.get("wake_word", "")))
        targets = set(self._KNOWN_WAKE_WORDS)
        if configured:
            targets.add(configured)
            if configured == "jarvis":
                targets.update(("hey jarvis", "ray jarvis", "jarves"))
        aliases = self.config.get("wake_word_aliases", []) or []
        targets.update(self.normalize_text(str(alias)) for alias in aliases if alias)
        if normalized in targets:
            return ""
        for wake in sorted(targets, key=len, reverse=True):
            if normalized.startswith(wake + " "):
                return normalized[len(wake):].strip()
        return text.strip()

    def _post_transcription(self, wav_bytes: bytes, model: str, api_key: str):
        """POST multipart com 1 retry imediato em socket keep-alive morto.

        Um keep-alive ocioso fechado pelo servidor provoca
        ``requests.ConnectionError`` (``RemoteDisconnected``) antes do envio do
        corpo: recriar a sessão e repetir 1x evita cair no fallback offline ou
        no Gemini multimodal. Erros HTTP (400/401/403/429) NÃO são repetidos —
        ``raise_for_status`` os converte em ``HTTPError`` e saem na hora.
        """
        data = {
            "model": model,
            "response_format": "json",
            "temperature": "0",
            "prompt": self._build_prompt(),
            # PT-BR travado por padrão; só é liberado quando o usuário
            # ativa explicitamente "Detectar idioma automaticamente".
            **({} if self.config.get("stt_auto_language", False) else {"language": "pt"}),
        }
        for attempt in range(2):
            try:
                response = self._session.post(
                    self.ENDPOINT,
                    files={"file": ("command.wav", wav_bytes, "audio/wav")},
                    data=data,
                    timeout=15,
                )
                response.raise_for_status()
                return response
            except requests.HTTPError:
                raise
            except requests.ConnectionError as exc:
                if attempt == 0:
                    print(
                        f"[Groq Whisper] Conexão caiu ({exc}); recriando sessão HTTP e repetindo 1x.",
                        flush=True,
                    )
                    self._session = requests.Session()
                    if api_key:
                        self._session.headers.update({"Authorization": f"Bearer {api_key}"})
                    continue
                raise

    def transcribe(self, wav_bytes: bytes, fallback_offline: bool = True) -> str | None:
        api_key = str(self.config.get("groq_api_key", "")).strip()
        if not wav_bytes:
            return ""
        if not api_key:
            return self._transcribe_vosk(wav_bytes) if fallback_offline else None
        selected_model = str(self.config.get("groq_whisper_model", "whisper-large-v3-turbo")).strip()
        allowed_models = {"whisper-large-v3", "whisper-large-v3-turbo"}
        if selected_model not in allowed_models:
            selected_model = "whisper-large-v3-turbo"
        models = [selected_model]
        if selected_model == "whisper-large-v3":
            models.append("whisper-large-v3-turbo")
        self._session.headers["Authorization"] = f"Bearer {api_key}"
        for model in models:
            try:
                response = self._post_transcription(wav_bytes, model, api_key)
                text = str(response.json().get("text", "")).strip()
                normalized = text.casefold()
                if not text or any(term in normalized for term in self._HALLUCINATIONS):
                    print(f"[Groq Whisper] Transcrição vazia/descartada: {text!r}", flush=True)
                    return self._transcribe_vosk(wav_bytes) if fallback_offline else None
                if self._has_non_latin_script(text):
                    # Áudio curto em PT-BR alucinado em outro idioma/alfabeto:
                    # descarta para não poluir o chat nem acionar o Gemini.
                    print(f"[STT] Alucinação não-latina descartada: {text!r}", flush=True)
                    return self._transcribe_vosk(wav_bytes) if fallback_offline else None
                cleaned = self.clean_transcript(text)
                print(f'[STT] Bruto: "{text}" -> Normalizado: "{cleaned}"', flush=True)
                return cleaned
            except requests.RequestException as exc:
                print(f"[Groq Whisper] Erro HTTP/rede ({model}): {exc}", flush=True)
            except (ValueError, KeyError, TypeError) as exc:
                print(f"[Groq Whisper] Resposta inválida ({model}): {exc}", flush=True)
        return self._transcribe_vosk(wav_bytes) if fallback_offline else None

    @staticmethod
    def _wav_to_16k_mono(wav_bytes: bytes) -> np.ndarray | None:
        """Converte um WAV (qualquer taxa/canais) para PCM 16 kHz mono int16.

        O Vosk exige exatamente 16 kHz mono. Antes, um WAV de 44.1/48 kHz ou
        estéreo (comum em microfones do Windows) era descartado com ``None``;
        agora é convertido em memória para não perder o comando.
        """
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
                channels = wav_file.getnchannels()
                width = wav_file.getsampwidth()
                rate = wav_file.getframerate()
                frames = wav_file.readframes(wav_file.getnframes())
        except (wave.Error, EOFError, OSError):
            return None
        if width != 2:
            return None
        samples = np.frombuffer(frames, dtype=np.int16)
        if channels > 1 and samples.size:
            samples = samples.reshape(-1, channels).mean(axis=1)
        if rate and rate != 16000 and samples.size:
            try:
                from math import gcd

                from scipy.signal import resample_poly

                divisor = gcd(16000, rate)
                converted = resample_poly(
                    samples.astype(np.float32), 16000 // divisor, rate // divisor
                )
                samples = np.clip(np.rint(converted), -32768, 32767).astype(np.int16)
            except Exception:
                return None
        return np.ascontiguousarray(samples, dtype=np.int16)

    def _transcribe_vosk(self, wav_bytes: bytes) -> str | None:
        """Fallback offline para filtrar wake-word e evitar enviar áudio vazio à nuvem."""
        try:
            pcm = self._wav_to_16k_mono(wav_bytes)
            if pcm is None or pcm.size == 0:
                return None
            if self._vosk_model is None:
                from vosk import Model
                model_path = self.config.resolve_vosk_model_path()
                self._vosk_model = Model(model_path)
            from vosk import KaldiRecognizer
            recognizer = KaldiRecognizer(self._vosk_model, 16000)
            recognizer.AcceptWaveform(pcm.tobytes())
            text = str(json.loads(recognizer.FinalResult()).get("text", "")).strip()
            cleaned = self.clean_transcript(text)
            if not text:
                return None
            print(f'[STT] Bruto: "{text}" -> Normalizado: "{cleaned}"', flush=True)
            if not cleaned:
                print("[BackseatAI] Apenas wake word detectada, ignorando.", flush=True)
            return cleaned
        except Exception as exc:
            print(f"[Vosk STT] Fallback offline indisponível: {exc}", flush=True)
            return None


class DeepgramSTT:
    """Cliente HTTP leve para transcrição multilíngue Deepgram Nova-3."""

    ENDPOINT = "https://api.deepgram.com/v1/listen"
    KEYTERMS = (
        "Spotify", "Chrome", "VS Code", "IntelliJ", "DBeaver", "PyCharm",
        "pgAdmin", "Discord", "Firefox", "Pomodoro",
    )

    def __init__(self, config_manager):
        self.config = config_manager
        self._session = requests.Session()
        self._cleaner = GroqWhisperSTT(config_manager)

    def reload(self) -> None:
        """Reaplica as credenciais atuais.

        O Deepgram envia o ``Authorization`` por requisição (lido do config em
        tempo real), então recriar a sessão e o limpador basta para refletir uma
        chave removida sem reiniciar o app.
        """
        self._session = requests.Session()
        self._cleaner.reload()

    def is_configured(self) -> bool:
        return bool(str(self.config.get("deepgram_api_key", "")).strip())

    def transcribe(self, wav_bytes: bytes) -> str | None:
        api_key = str(self.config.get("deepgram_api_key", "")).strip()
        if not api_key or not wav_bytes:
            return None
        auto_language = bool(self.config.get("stt_auto_language", False))
        params = [
            ("model", "nova-3"),
            # PT-BR travado por padrão; multi só quando o usuário libera a
            # auto-detecção de idioma.
            ("language", "multi" if auto_language else "pt-BR"),
            ("smart_format", "true"), ("punctuate", "true"),
        ]
        params.extend(("keyterm", term) for term in self.KEYTERMS)
        try:
            response = self._session.post(
                self.ENDPOINT,
                params=params,
                headers={"Authorization": f"Token {api_key}", "Content-Type": "audio/wav"},
                data=wav_bytes,
                timeout=20,
            )
            response.raise_for_status()
            result = response.json()["results"]["channels"][0]["alternatives"][0]["transcript"]
            text = str(result).strip()
            if not text:
                return None
            if self._cleaner._has_non_latin_script(text):
                # Mesma proteção do Groq: não deixa escrita árabe/persa/cirílica/
                # CJK chegar ao Gemini; tenta o fallback offline (16 kHz mono).
                print(f"[STT] Alucinação não-latina descartada (Deepgram): {text!r}", flush=True)
                return self._cleaner._transcribe_vosk(wav_bytes)
            return self._cleaner.clean_transcript(text)
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
            print(f"[Deepgram Nova-3] Falha na transcrição: {exc}", flush=True)
            return None


class STTRouter:
    """Tenta provedores configurados e retorna None para acionar Gemini Áudio."""

    def __init__(self, config_manager):
        self.config = config_manager
        self.groq = GroqWhisperSTT(config_manager)
        self.deepgram = DeepgramSTT(config_manager)

    def reload(self) -> None:
        """Recria os clientes STT para aplicar chaves alteradas sem reiniciar."""
        self.groq = GroqWhisperSTT(self.config)
        self.deepgram = DeepgramSTT(self.config)

    def clean_transcript(self, text: str) -> str:
        return self.groq.clean_transcript(text)

    def transcribe(self, wav_bytes: bytes) -> str | None:
        if not wav_bytes or self.config.get("stt_provider", "auto") == "gemini_audio":
            return None
        provider = str(self.config.get("stt_provider", "auto")).lower()
        preferred = {
            "deepgram": ["deepgram", "groq"],
            "groq": ["groq", "deepgram"],
            "auto": ["deepgram", "groq"],
        }.get(provider, ["deepgram", "groq"])
        for name in preferred:
            client = self.deepgram if name == "deepgram" else self.groq
            if not client.is_configured():
                continue
            try:
                text = client.transcribe(wav_bytes, fallback_offline=False) if name == "groq" else client.transcribe(wav_bytes)
                if text and text.strip():
                    return text.strip()
            except Exception as exc:
                print(f"[STT] {name} falhou; tentando próximo provedor: {exc}", flush=True)
        return None
