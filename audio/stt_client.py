from __future__ import annotations

import io
import json
import re
import sys
import unicodedata
import wave

import requests


def _safe_print(message: str) -> None:
    """``print`` à prova de ``UnicodeEncodeError`` (ex.: Windows ``cp1252``).

    No Windows o ``sys.stdout`` costuma usar ``cp1252``; ao imprimir a
    transcrição retornada pelo STT (``repr``/``str`` de texto Árabe/Persa) o
    ``print`` dispara
    ``UnicodeEncodeError: 'charmap' codec can't encode characters`` e derruba o
    fluxo de áudio. Este helper tenta o ``print`` normal e, quando o stream
    atual não consegue representar algum codepoint, degrada a mensagem para a
    codificação do stream com ``errors="replace"`` — nunca propagando erro de
    encoding. Para textos de transcrição prefira ``f"{text!a}"`` (``ascii``),
    que preserva os codepoints legíveis em ASCII puro.
    """
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            safe = str(message).encode(encoding, errors="replace").decode(encoding, errors="replace")
        except (LookupError, UnicodeDecodeError):
            safe = str(message).encode("ascii", errors="backslashreplace").decode("ascii")
        try:
            print(safe, flush=True)
        except UnicodeEncodeError:
            print(str(message).encode("ascii", errors="backslashreplace").decode("ascii"), flush=True)


# Faixas Unicode de scripts tipicamente alucinados quando o áudio é curto:
# Árabe/Persa (incluindo as *presentation forms* 0xFB50-0xFEFF), Devanagari,
# Cirílico, Kana, CJK e Hangul. Comparação por codepoint (sem regex) para
# evitar "bad escape \u".
_NON_LATIN_RANGES = (
    (0x0590, 0x06FF),  # Hebraico + Árabe
    (0x0750, 0x077F),  # Árabe estendido
    (0x0870, 0x08FF),  # Árabe estendido-A/B
    (0xFB50, 0xFDFF),  # Árabe presentation forms-A
    (0xFE70, 0xFEFF),  # Árabe presentation forms-B
    (0x0900, 0x097F),  # Devanagari
    (0x0400, 0x04FF),  # Cirílico
    (0x3040, 0x30FF),  # Hiragana/Katakana
    (0x4E00, 0x9FFF),  # CJK ideogramas
    (0xAC00, 0xD7AF),  # Hangul
)


def has_non_latin_script(text: str) -> bool:
    """Indica se ``text`` contém caracteres de scripts não-latinos.

    Cobre Árabe/Persa (incluindo as *presentation forms* ``0xFB50-0xFEFF``),
    Devanagari, Cirílico, Kana, CJK e Hangul. É a guarda compartilhada por todos
    os provedores de STT (:class:`GroqWhisperSTT` e :class:`DeepgramSTT`) e pelo
    :class:`STTRouter`, evitando que o Whisper/Deepgram alucinem texto em outro
    alfabeto em áudios curtos em PT-BR.
    """
    for char in str(text or ""):
        code = ord(char)
        for start, end in _NON_LATIN_RANGES:
            if start <= code <= end:
                return True
    return False


class GroqWhisperSTT:
    """Cliente opcional Groq Whisper com português fixo por padrão."""

    ENDPOINT = "https://api.groq.com/openai/v1/audio/transcriptions"
    PROMPT = (
        "Abrir Google Chrome, abrir VS Code, Visual Studio Code, IntelliJ IDEA, PyCharm, "
        "DBeaver, pgAdmin, Spotify, Discord, Firefox. Criar timer, iniciar Pomodoro, "
        "pausar música, próxima música, bloquear tela, tirar print, ler área de transferência."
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

        Delega para a guarda compartilhada :func:`has_non_latin_script`, cobrindo
        árabes/persas, cirílico, kana, CJK, hangul e devanagari. Protege contra
        alucinações do Whisper em áudios curtos (ex.: um comando em PT-BR
        transcrito em árabe).
        """
        return has_non_latin_script(text)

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

    def _post_transcription(self, model: str, wav_bytes: bytes, language: str | None) -> str:
        """Uma requisição de transcrição; ``language=None`` habilita auto-detecção."""
        data = {
            "model": model,
            "response_format": "json",
            "temperature": "0",
            "prompt": self._build_prompt(),
        }
        if language:
            data["language"] = language
        response = self._session.post(
            self.ENDPOINT,
            files={"file": ("command.wav", wav_bytes, "audio/wav")},
            data=data,
            timeout=15,
        )
        response.raise_for_status()
        return str(response.json().get("text", "")).strip()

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
        auto_language = bool(self.config.get("stt_auto_language", False))
        # PT-BR travado por padrão; só é liberado quando o usuário ativa
        # explicitamente "Detectar idioma automaticamente".
        default_language = None if auto_language else "pt"
        for model in models:
            try:
                text = self._post_transcription(model, wav_bytes, default_language)
            except requests.RequestException as exc:
                _safe_print(f"[Groq Whisper] Erro HTTP/rede ({model}): {exc}")
                continue
            except (ValueError, KeyError, TypeError) as exc:
                _safe_print(f"[Groq Whisper] Resposta inválida ({model}): {exc}")
                continue
            normalized = text.casefold()
            if not text or any(term in normalized for term in self._HALLUCINATIONS):
                _safe_print(f"[Groq Whisper] Transcrição vazia/descartada: {text!a}")
                return self._transcribe_vosk(wav_bytes) if fallback_offline else None
            if has_non_latin_script(text):
                if auto_language:
                    # 1 retry rápido forçando PT antes de desistir do provedor.
                    _safe_print("[STT] Groq retornou script não-latino; repetindo com language='pt'...")
                    try:
                        retry = self._post_transcription(model, wav_bytes, "pt")
                    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                        _safe_print(f"[STT] Retry PT do Groq falhou: {exc}")
                        retry = ""
                    if retry and not has_non_latin_script(retry):
                        text = retry
                    else:
                        # Persistindo não-latino: cai no Vosk offline PT-BR.
                        _safe_print(f"[STT] Alucinação não-latina persistente descartada: {text!a}")
                        return self._transcribe_vosk(wav_bytes) if fallback_offline else None
                else:
                    _safe_print(f"[STT] Alucinação não-latina descartada: {text!a}")
                    return self._transcribe_vosk(wav_bytes) if fallback_offline else None
            cleaned = self.clean_transcript(text)
            _safe_print(f'[STT] Bruto: "{text}" -> Normalizado: "{cleaned}"')
            return cleaned
        return self._transcribe_vosk(wav_bytes) if fallback_offline else None

    def _transcribe_vosk(self, wav_bytes: bytes) -> str | None:
        """Fallback offline para filtrar wake-word e evitar enviar áudio vazio à nuvem."""
        try:
            if self._vosk_model is None:
                from vosk import Model
                model_path = self.config.resolve_vosk_model_path()
                self._vosk_model = Model(model_path)
            from vosk import KaldiRecognizer
            with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
                if wav_file.getnchannels() != 1 or wav_file.getsampwidth() != 2 or wav_file.getframerate() != 16000:
                    return None
                recognizer = KaldiRecognizer(self._vosk_model, 16000)
                recognizer.AcceptWaveform(wav_file.readframes(wav_file.getnframes()))
                text = str(json.loads(recognizer.FinalResult()).get("text", "")).strip()
            cleaned = self.clean_transcript(text)
            if not text:
                return None
            _safe_print(f'[STT] Bruto: "{text}" -> Normalizado: "{cleaned}"')
            if not cleaned:
                _safe_print("[BackseatAI] Apenas wake word detectada, ignorando.")
            return cleaned
        except Exception as exc:
            _safe_print(f"[Vosk STT] Fallback offline indisponível: {exc}")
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

    def _request(self, wav_bytes: bytes, api_key: str, language: str) -> str:
        """Executa uma requisição ao Deepgram e devolve o transcript (pode ser vazio)."""
        params = [
            ("model", "nova-3"), ("language", language),
            ("smart_format", "true"), ("punctuate", "true"),
        ]
        params.extend(("keyterm", term) for term in self.KEYTERMS)
        response = self._session.post(
            self.ENDPOINT,
            params=params,
            headers={"Authorization": f"Token {api_key}", "Content-Type": "audio/wav"},
            data=wav_bytes,
            timeout=20,
        )
        response.raise_for_status()
        result = response.json()["results"]["channels"][0]["alternatives"][0]["transcript"]
        return str(result).strip()

    def transcribe(self, wav_bytes: bytes) -> str | None:
        api_key = str(self.config.get("deepgram_api_key", "")).strip()
        if not api_key or not wav_bytes:
            return None
        auto_language = bool(self.config.get("stt_auto_language", False))
        # "multi" só quando a detecção automática está ativa; caso contrário, PT-BR
        # travado (evita árabe/persa alucinado em áudios curtos).
        language = "multi" if auto_language else "pt-BR"
        try:
            text = self._request(wav_bytes, api_key, language)
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
            _safe_print(f"[Deepgram Nova-3] Falha na transcrição: {exc}")
            return None
        if text and has_non_latin_script(text):
            if auto_language:
                # 1 retry rápido forçando PT-BR antes de desistir do provedor.
                _safe_print("[STT] Deepgram retornou script não-latino; repetindo com language='pt-BR'...")
                try:
                    retry = self._request(wav_bytes, api_key, "pt-BR")
                except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
                    _safe_print(f"[STT] Retry PT-BR do Deepgram falhou: {exc}")
                    retry = ""
                if retry and not has_non_latin_script(retry):
                    text = retry
                else:
                    _safe_print(f"[STT] Deepgram: alucinação não-latina persistente descartada: {text!a}")
                    return None
            else:
                _safe_print(f"[STT] Deepgram: script não-latino descartado: {text!a}")
                return None
        return self._cleaner.clean_transcript(text) if text else None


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
        leaked_non_latin = False
        for name in preferred:
            client = self.deepgram if name == "deepgram" else self.groq
            if not client.is_configured():
                continue
            try:
                text = client.transcribe(wav_bytes, fallback_offline=False) if name == "groq" else client.transcribe(wav_bytes)
            except Exception as exc:
                _safe_print(f"[STT] {name} falhou; tentando próximo provedor: {exc}")
                continue
            if not text or not text.strip():
                continue
            text = text.strip()
            # Guarda centralizada: nenhum provedor pode devolver script não-latino
            # (árabe/persa etc.), mesmo que a checagem do provedor tenha falhado.
            if has_non_latin_script(text):
                leaked_non_latin = True
                _safe_print(f"[STT] {name} retornou script não-latino; descartando transcrição.")
                continue
            return text
        # Fallback offline (Vosk PT-BR, que só produz texto latino) apenas quando
        # algum provedor online vazou outro alfabeto. Só retorna None se o Vosk
        # não estiver disponível ou retornar vazio.
        if leaked_non_latin:
            vosk_text = self.groq._transcribe_vosk(wav_bytes)
            if vosk_text and vosk_text.strip():
                return vosk_text.strip()
        return None
