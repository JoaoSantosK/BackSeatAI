from __future__ import annotations

import threading
import time
import traceback
import importlib
from typing import Any, List, Optional

from google import genai
from google.genai import types

DIRECT_RETURN_TOOLS = {
    "open_application", "open_workspace", "system_power_action", "control_media",
    "play_spotify", "take_screenshot", "control_system_audio",
    "toggle_microphone_mute", "set_stealth_mode", "create_timer", "cancel_timer",
    "control_stopwatch", "control_pomodoro", "save_quick_note", "web_search",
    "run_routine", "get_current_datetime",
}


class GeminiBrain:
    """Interface com o Google Gemini SDK oficial (generate_content) + Function Calling manual."""

    def __init__(self, config_manager, tools_registry):
        self.config = config_manager
        self.tools_registry = tools_registry
        self._lock = threading.Lock()
        self._client: Optional[genai.Client] = None
        self._history: List[types.Content] = []
        self._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
        self._model = self.config.get("gemini_model", "gemini-3.5-flash-lite")
        self._fallback_models: List[str] = self.config.get("gemini_fallback_models", [])
        self._create_client()

    # ------------------------------------------------------------------ #
    # Cliente / configuracao
    # ------------------------------------------------------------------ #
    def _create_client(self) -> None:
        api_key = self.config.get("gemini_api_key", "")
        if not api_key:
            self._client = None
            self._history = []
            self._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
            return
        http_options_args: dict[str, Any] = {"timeout": 15000}
        http_option_fields = getattr(types.HttpOptions, "model_fields", {})
        if "client_args" in http_option_fields:
            try:
                httpx_module = None
                for module_name in ("httpx2", "httpx"):
                    try:
                        httpx_module = importlib.import_module(module_name)
                        break
                    except ImportError:
                        continue
                transport_class = getattr(httpx_module, "HTTPTransport", None)
                if transport_class is not None:
                    http_options_args["client_args"] = {
                        "transport": transport_class(local_address="0.0.0.0")
                    }
                else:
                    print("[BackseatAI] Gemini: transporte IPv4 indisponível; usando transporte padrão.", flush=True)
            except (ImportError, TypeError, ValueError) as exc:
                print(f"[BackseatAI] Gemini: fallback de transporte padrão ({exc}).", flush=True)
        try:
            http_options = types.HttpOptions(**http_options_args)
        except (TypeError, ValueError) as exc:
            # Preserve o timeout quando a versão do SDK rejeitar argumentos de transporte.
            print(f"[BackseatAI] Gemini: opções HTTP avançadas indisponíveis ({exc}); usando timeout.", flush=True)
            http_options = types.HttpOptions(timeout=15000)
        try:
            self._client = genai.Client(api_key=api_key, http_options=http_options)
        except Exception as exc:
            if "client_args" not in http_options_args:
                raise
            print(f"[BackseatAI] Gemini: transporte IPv4 incompatível ({exc!r}); tentando transporte padrão.", flush=True)
            http_options_args.pop("client_args", None)
            self._client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=15000),
            )
        self._history = []
        self._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
        print(f"[BackseatAI] Gemini: cliente criado (modelo={self._model})", flush=True)

    def reload(self) -> None:
        """Recria o cliente quando a API key ou o modelo mudam."""
        with self._lock:
            self._model = self.config.get("gemini_model", "gemini-3.5-flash-lite")
            self._fallback_models = self.config.get("gemini_fallback_models", [])
            self._create_client()

    # ------------------------------------------------------------------ #
    # Instrucao de sistema
    # ------------------------------------------------------------------ #
    def _build_system_instruction(self) -> str:
        name = self.config.get("assistant_name", "BackseatAI")
        wake_word = self.config.get("wake_word", "backseat")
        return (
            f"Você é {name}, assistente pessoal de desktop. O usuário pode falar em Português do Brasil, "
            "em Inglês ou misturar ambos na mesma frase (incluindo nomes de músicas, projetos e termos técnicos); "
            "compreenda ambos com naturalidade. Se o usuário falar completamente em inglês ou pedir resposta em inglês, "
            "responda em inglês; caso contrário, responda em Português do Brasil, concisamente em 1 a 3 frases. "
            "O texto recebido vem de reconhecimento de voz em PT-BR e pode conter distorções fonéticas de nomes de apps "
            "ou termos em inglês (ex.: 'cromo'/'crone' = Google Chrome; 'vê esse code'/'vescode'/'best code' = VS Code; "
            "'de biver' = DBeaver; 'inteligei' = IntelliJ; 'spotifai' = Spotify). Interprete sempre pela intenção real "
            "e chame a ferramenta correta. "
            f"Ignore a palavra de ativação ('{wake_word}') se aparecer no começo do áudio e atenda diretamente ao comando. "
            "Use ferramentas quando aplicável e evite Markdown pesado."
        )

    def _strip_audio_from_history(self) -> None:
        """Substitui payloads inline (como áudio) por marcadores leves sem alterar turnos."""
        sanitized_history: List[types.Content] = []
        for content in self._history:
            parts = list(getattr(content, "parts", None) or [])
            if not any(getattr(part, "inline_data", None) is not None for part in parts):
                sanitized_history.append(content)
                continue

            sanitized_parts = [
                types.Part.from_text(text="[Comando de voz do usuário]")
                if getattr(part, "inline_data", None) is not None
                else part
                for part in parts
            ]
            sanitized_history.append(
                types.Content(role=content.role, parts=sanitized_parts)
            )
        self._history = sanitized_history

    def _replace_audio_turn_with_fallback_text(self, text: str) -> bool:
        """Troca o payload do último turno de áudio pela transcrição sem remover o turno."""
        for index in range(len(self._history) - 1, -1, -1):
            content = self._history[index]
            parts = list(getattr(content, "parts", None) or [])
            if content.role != "user" or not any(
                getattr(part, "inline_data", None) is not None for part in parts
            ):
                continue
            self._history[index] = types.Content(
                role="user",
                parts=[types.Part.from_text(text=text)],
            )
            return True
        return False

    # ------------------------------------------------------------------ #
    # Chamada com retry para erros transitórios
    # ------------------------------------------------------------------ #
    def _generate_with_retry(self, contents: List[types.Content], config: types.GenerateContentConfig, max_retries: int = 3):
        if self._client is None:
            return None
        models_to_try = [self._model] + self._fallback_models
        delays = [1.5, 3.0, 3.0]
        last_exc = None
        call_metrics = getattr(self, "_last_metrics", None)
        if call_metrics is None:
            call_metrics = self._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}

        def invalid_argument(error: Exception) -> bool:
            message = str(error).lower()
            code = str(getattr(error, "code", "")).lower()
            return "invalid_argument" in message or "invalid argument" in message or "400" in message or code in {"400", "invalid_argument"}

        for model_name in models_to_try:
            for attempt in range(max_retries):
                attempt_start = time.perf_counter()
                try:
                    response = self._client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                    elapsed_ms = (time.perf_counter() - attempt_start) * 1000.0
                    call_metrics["llm_ms"] += elapsed_ms
                    call_metrics["attempts"] += 1
                    print(f"[Gemini] modelo={model_name} tentativa={attempt + 1} tempo={elapsed_ms:.1f}ms sucesso", flush=True)
                    return response
                except Exception as exc:
                    elapsed_ms = (time.perf_counter() - attempt_start) * 1000.0
                    call_metrics["llm_ms"] += elapsed_ms
                    call_metrics["attempts"] += 1
                    last_exc = exc
                    msg = str(exc).lower()
                    print(f"[Gemini] modelo={model_name} tentativa={attempt + 1} tempo={elapsed_ms:.1f}ms erro={exc!r}", flush=True)
                    if "thinking" in msg and "thinking_config" in config.model_dump(exclude_none=True):
                        fallback_config = config.model_dump(exclude_none=True)
                        fallback_config.pop("thinking_config", None)
                        fallback_start = time.perf_counter()
                        try:
                            response = self._client.models.generate_content(
                                model=model_name,
                                contents=contents,
                                config=types.GenerateContentConfig(**fallback_config),
                            )
                            fallback_ms = (time.perf_counter() - fallback_start) * 1000.0
                            call_metrics["llm_ms"] += fallback_ms
                            call_metrics["attempts"] += 1
                            print(f"[Gemini] fallback sem thinking_config modelo={model_name} tempo={fallback_ms:.1f}ms sucesso", flush=True)
                            return response
                        except Exception as fallback_exc:
                            fallback_ms = (time.perf_counter() - fallback_start) * 1000.0
                            call_metrics["llm_ms"] += fallback_ms
                            call_metrics["attempts"] += 1
                            last_exc = fallback_exc
                            msg = str(fallback_exc).lower()
                            print(f"[Gemini] fallback sem thinking_config modelo={model_name} tempo={fallback_ms:.1f}ms erro={fallback_exc!r}", flush=True)
                            if invalid_argument(fallback_exc):
                                print("[Gemini] retry/fallback cancelado por INVALID_ARGUMENT.", flush=True)
                                return None
                    if invalid_argument(exc):
                        print(f"[Gemini] retry cancelado: erro de parâmetro inválido ({exc!r})", flush=True)
                        return None
                    retryable = (
                        "503" in msg or "unavailable" in msg or
                        "429" in msg or "500" in msg or
                        "model not found" in msg or "404" in msg
                    )
                    if not retryable or attempt == max_retries - 1:
                        break
                    print(f"[Gemini] retry em {delays[attempt] if attempt < len(delays) else 3.0:.1f}s; erro exato={exc!r}", flush=True)
                    time.sleep(delays[attempt] if attempt < len(delays) else 3.0)

        if last_exc:
            print(f"[BackseatAI] Gemini: erro após tentativas: {last_exc}", flush=True)
            traceback.print_exc()
        return None

    # ------------------------------------------------------------------ #
    # Loop manual de Function Calling (ate 5 rodadas)
    # ------------------------------------------------------------------ #
    # Loop manual de Function Calling (ate 5 rodadas)
    # ------------------------------------------------------------------ #
    def _ask_loop(
        self,
        user_text: str = "",
        is_audio: bool = False,
        wav_bytes: bytes = b"",
        fallback_text: str = "",
    ) -> str:
        if self._client is None:
            return "Chave da API do Gemini não configurada. Acesse Configurações > APIs."

        if user_text or is_audio:
            self._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}

        try:
            # Monta o conteúdo do usuário
            if is_audio and wav_bytes:
                wake_word = self.config.get("wake_word", "backseat")
                user_parts = [
                    types.Part.from_text(
                        text=(
                            "Atenda ao comando de voz. O usuário pode falar em Português do Brasil, "
                            "em Inglês ou misturar ambos; compreenda ambos naturalmente. Se falar completamente "
                            "em inglês ou pedir resposta em inglês, responda em inglês; caso contrário responda "
                            "em PT-BR. Os aplicativos suportados incluem Google Chrome, VS Code, IntelliJ, PyCharm, "
                            "DBeaver, pgAdmin, Spotify, Discord e Firefox. Transcreva e interprete termos técnicos "
                            "em inglês mesmo quando pronunciados com sotaque brasileiro. "
                            f"Ignore a palavra de ativação '{wake_word}' no começo do áudio "
                            "e execute as ferramentas necessárias."
                        )
                    ),
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                ]
            else:
                user_parts = [types.Part.from_text(text=user_text or "")]

            if not (getattr(self, "_reuse_last_user_turn", False) and self._history):
                self._history.append(types.Content(role="user", parts=user_parts))

            config_args = {
                "system_instruction": self._build_system_instruction(),
                "tools": self.tools_registry.get_tools(),
                "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
                "temperature": 0.35,
            }
            thinking_config = getattr(types, "ThinkingConfig", None)
            if thinking_config is not None and "flash-lite" not in str(self._model).lower():
                try:
                    thinking_fields = getattr(thinking_config, "model_fields", {})
                    if "thinking_level" in thinking_fields:
                        config_args["thinking_config"] = thinking_config(thinking_level="minimal")
                    elif "thinking_budget" in thinking_fields:
                        config_args["thinking_config"] = thinking_config(thinking_budget=0)
                except (TypeError, ValueError):
                    pass
            try:
                config = types.GenerateContentConfig(**config_args)
            except (TypeError, ValueError):
                config_args.pop("thinking_config", None)
                config = types.GenerateContentConfig(**config_args)

            for round_idx in range(5):
                response = self._generate_with_retry(self._history, config)
                if response is None:
                    if is_audio and fallback_text.strip():
                        replaced_audio_turn = self._replace_audio_turn_with_fallback_text(fallback_text.strip())
                        self._reuse_last_user_turn = replaced_audio_turn
                        try:
                            return self._ask_loop(user_text=fallback_text.strip(), is_audio=False)
                        finally:
                            self._reuse_last_user_turn = False
                    return "Desculpe, o servidor do Gemini está sobrecarregado ou indisponível no momento. Tente novamente em instantes."

                # Adiciona a resposta do candidato ao historico (preservando thought_signature)
                if response.candidates and len(response.candidates) > 0:
                    self._history.append(response.candidates[0].content)

                # Coleta function calls das partes da resposta
                function_calls = []
                if response.candidates and len(response.candidates) > 0:
                    for part in response.candidates[0].content.parts:
                        fc = getattr(part, "function_call", None)
                        if fc is not None:
                            function_calls.append(fc)

                if not function_calls:
                    # Sem mais tools: extrai texto final ignorando parts de thought
                    final_text = ""
                    if response.candidates and len(response.candidates) > 0:
                        for part in response.candidates[0].content.parts:
                            if getattr(part, "thought", False):
                                continue
                            txt = getattr(part, "text", None)
                            if txt:
                                final_text += txt
                    return final_text.strip() or "Sem resposta."

                # Executa cada funcao chamada
                response_parts = []
                direct_results = []
                for fc in function_calls:
                    name = getattr(fc, "name", "")
                    args = dict(getattr(fc, "args", {}) or {})
                    tool_start = time.perf_counter()
                    try:
                        result = self.tools_registry.execute(name, **args)
                        direct_results.append(str(result))
                        response_parts.append(
                            types.Part.from_function_response(
                                name=name,
                                response={"result": str(result)},
                            )
                        )
                    except Exception as exc:
                        direct_results.append(f"Erro em {name}: {exc}")
                        response_parts.append(
                            types.Part.from_function_response(
                                name=name,
                                response={"error": str(exc)},
                            )
                        )
                    finally:
                        tool_ms = (time.perf_counter() - tool_start) * 1000.0
                        self._last_metrics["tool_exec_ms"] = self._last_metrics.get("tool_exec_ms", 0.0) + tool_ms
                        print(f"[ToolExec] ferramenta={name} tempo={tool_ms:.1f}ms", flush=True)

                self._history.append(
                    types.Content(role="user", parts=response_parts)
                )
                if all(getattr(fc, "name", "") in DIRECT_RETURN_TOOLS for fc in function_calls):
                    return " ".join(text for text in direct_results if text).strip() or "Ação executada."

            # Limite de rodadas atingido
            return "Desculpe, não consegui processar sua solicitação após várias tentativas. Tente novamente."

        except Exception as exc:
            print(f"[BackseatAI] Gemini: excecao inesperada: {exc}", flush=True)
            traceback.print_exc()
            if is_audio and fallback_text.strip():
                replaced_audio_turn = self._replace_audio_turn_with_fallback_text(fallback_text.strip())
                self._reuse_last_user_turn = replaced_audio_turn
                try:
                    return self._ask_loop(user_text=fallback_text.strip(), is_audio=False)
                finally:
                    self._reuse_last_user_turn = False
            return "Desculpe, ocorreu um erro inesperado ao consultar o Gemini."
        finally:
            self._strip_audio_from_history()

    # ------------------------------------------------------------------ #
    # API pública: texto
    # ------------------------------------------------------------------ #
    def ask(self, user_text: str) -> str:
        with self._lock:
            return self._ask_loop(user_text, is_audio=False)

    # ------------------------------------------------------------------ #
    # API pública: áudio multimodal (Vosk + Gemini)
    # ------------------------------------------------------------------ #
    def ask_audio(self, wav_bytes: bytes, fallback_text: str = "") -> str:
        with self._lock:
            try:
                return self._ask_loop(
                    user_text="",
                    is_audio=True,
                    wav_bytes=wav_bytes,
                    fallback_text=fallback_text,
                )
            except Exception as exc:
                print(f"[BackseatAI] Gemini ask_audio: erro: {exc}", flush=True)
                traceback.print_exc()
                if fallback_text:
                    return self._ask_loop(fallback_text, is_audio=False)
                return "Desculpe, não consegui processar o áudio do seu comando."