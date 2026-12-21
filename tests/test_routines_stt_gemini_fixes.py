from __future__ import annotations

import unittest
from unittest.mock import patch

from audio.stt_client import GroqWhisperSTT
from brain.gemini_client import GeminiBrain
from skills.fast_router import FastCommandRouter
from skills.spotify_skill import SpotifySkill


class _FakeError(Exception):
    """Exceção de teste compatível com erros do SDK (atributo ``code``)."""

    def __init__(self, message: str, code: object | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


# ----------------------------------------------------------------------------
# 1. Classificação de erros do Gemini e resposta final por categoria
# ----------------------------------------------------------------------------
class GeminiErrorClassificationTests(unittest.TestCase):
    @staticmethod
    def _brain():
        brain = object.__new__(GeminiBrain)
        brain._client = object()
        brain._model = "gemini-test"
        brain._fallback_models = []
        brain._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
        brain._last_error = {"type": None, "detail": ""}
        return brain

    def test_classify_error_categories(self):
        cases = {
            "invalid_key": [
                _FakeError("API_KEY_INVALID: API key not valid. Please pass a valid API key.", code=400),
                _FakeError("403 PERMISSION_DENIED: caller does not have permission", code=403),
                _FakeError("401 UNAUTHENTICATED", code=401),
            ],
            "bad_request": [
                _FakeError("400 INVALID_ARGUMENT: schema validation failed", code=400),
            ],
            "rate_limited": [
                _FakeError("429 RESOURCE_EXHAUSTED: quota exceeded", code=429),
            ],
            "server_overload": [
                _FakeError("503 UNAVAILABLE: the model is overloaded", code=503),
                _FakeError("500 INTERNAL: server error", code=500),
            ],
            "model_unavailable": [
                _FakeError("404 NOT_FOUND: model not found", code=404),
            ],
        }
        for expected, errs in cases.items():
            for err in errs:
                with self.subTest(expected=expected, err=str(err)):
                    self.assertEqual(GeminiBrain._classify_error(err), expected)

    def test_api_key_invalid_wins_over_generic_400(self):
        # API_KEY_INVALID também carrega código 400: deve ser tratado como
        # credencial, nunca como erro de parâmetro.
        err = _FakeError("400 API_KEY_INVALID: API key not valid", code=400)
        self.assertEqual(GeminiBrain._classify_error(err), "invalid_key")

    def test_error_messages_reflect_real_error(self):
        overloaded = GeminiBrain._error_message("server_overload")
        expectations = {
            "invalid_key": "chave",
            "bad_request": "400",
            "rate_limited": "cota",
            "model_unavailable": "modelo",
        }
        for kind, needle in expectations.items():
            message = GeminiBrain._error_message(kind)
            with self.subTest(kind=kind):
                self.assertNotEqual(message, overloaded)
                self.assertIn(needle, message.lower())
        # O tipo padrão/desconhecido mantém a mensagem de servidor sobrecarregado.
        self.assertEqual(GeminiBrain._error_message(None), overloaded)
        self.assertEqual(GeminiBrain._error_message("unknown"), overloaded)

    def test_generate_with_retry_propagates_invalid_key_without_retry(self):
        class Models:
            calls = 0

            def generate_content(self, **_kwargs):
                self.calls += 1
                raise _FakeError("400 API_KEY_INVALID: API key not valid", code=400)

        class Client:
            models = Models()

        brain = self._brain()
        brain._client = Client()
        config = type("Config", (), {"model_dump": lambda self, **_kwargs: {}})()

        with patch("brain.gemini_client.time.sleep") as sleep:
            self.assertIsNone(brain._generate_with_retry([], config))

        self.assertEqual(brain._client.models.calls, 1)
        sleep.assert_not_called()
        self.assertEqual(brain._last_error["type"], "invalid_key")

    def test_generate_with_retry_skips_unavailable_model_to_fallback(self):
        class Models:
            def __init__(self):
                self.models = []

            def generate_content(self, model=None, **_kwargs):
                self.models.append(model)
                if model == "primary":
                    raise _FakeError("404 NOT_FOUND: model not found", code=404)
                return "OK"

        class Client:
            def __init__(self):
                self.models = Models()

        brain = self._brain()
        brain._client = Client()
        brain._model = "primary"
        brain._fallback_models = ["fallback"]
        config = type("Config", (), {"model_dump": lambda self, **_kwargs: {}})()

        with patch("brain.gemini_client.time.sleep") as sleep:
            result = brain._generate_with_retry([], config)

        self.assertEqual(result, "OK")
        self.assertEqual(brain._client.models.models, ["primary", "fallback"])
        sleep.assert_not_called()

    def test_ask_loop_reports_specific_error_instead_of_overloaded(self):
        class Config:
            def get(self, key, default=None):
                return {"wake_word": "hey jarvis", "assistant_name": "BackseatAI"}.get(key, default)

        class Tools:
            def get_tools(self):
                return []

        brain = object.__new__(GeminiBrain)
        brain._client = object()
        brain.config = Config()
        brain.tools_registry = Tools()
        brain._history = []
        brain._model = "gemini-3.5-flash-lite"
        brain._fallback_models = []
        brain._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
        brain._last_error = {"type": None, "detail": ""}

        def generate(_contents, _config):
            brain._last_error = {"type": "invalid_key", "detail": "401"}
            return None

        brain._generate_with_retry = generate

        response = brain._ask_loop(user_text="inicie o modo estudo")

        self.assertNotEqual(response, GeminiBrain._error_message("server_overload"))
        self.assertIn("chave", response.lower())


# ----------------------------------------------------------------------------
# 2. FastRouter: roteamento local de rotinas em linguagem natural
# ----------------------------------------------------------------------------
class _RoutineTools:
    def __init__(self):
        self.calls = []
        self.os = None

    def execute(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return "ok"


class _RoutineConfig:
    def __init__(self, routines):
        self._routines = routines

    def get(self, key, default=None):
        if key == "routines":
            return self._routines
        if key == "wake_word":
            return ""
        if key == "wake_word_aliases":
            return []
        return default


class FastRouterRoutineTests(unittest.TestCase):
    _ROUTINES = {
        "modo estudo": [{"action": "open_app", "app_name": "vscode"}],
        "modo foco": [{"action": "start_pomodoro", "focus_minutes": 25}],
    }

    def test_natural_language_phrasings_route_to_run_routine(self):
        tools = _RoutineTools()
        router = FastCommandRouter(tools, _RoutineConfig(self._ROUTINES))
        phrases = [
            "modo estudo",
            "ativa o modo estudo",
            "ativar modo estudo",
            "Eu quero que você ative o modo estudo",
            "pode iniciar o modo estudo",
            "liga o modo estudo",
            "roda o modo estudo",
        ]
        for utterance in phrases:
            with self.subTest(utterance=utterance):
                handled, response, _skip_tts = router.route(utterance)
                self.assertTrue(handled)
                self.assertEqual(response, "ok")
                self.assertEqual(tools.calls[-1], ("run_routine", {"routine_name": "modo estudo"}))

    def test_underscore_routine_key_matches_spoken_space(self):
        tools = _RoutineTools()
        router = FastCommandRouter(
            tools,
            _RoutineConfig({"modo_estudo": [{"action": "open_app", "app_name": "vscode"}]}),
        )
        handled, _response, _skip_tts = router.route("ativar modo estudo")
        self.assertTrue(handled)
        self.assertEqual(tools.calls[-1], ("run_routine", {"routine_name": "modo_estudo"}))

    def test_common_phrases_do_not_trigger_routines(self):
        tools = _RoutineTools()
        router = FastCommandRouter(tools, _RoutineConfig(self._ROUTINES))
        for utterance in (
            "qual a capital do japao",
            "o que e uma funcao em python",
            "me conta uma piada",
            "como funciona o pomodoro",
        ):
            with self.subTest(utterance=utterance):
                before = len(tools.calls)
                router.route(utterance)
                triggered = any(call[0] == "run_routine" for call in tools.calls[before:])
                self.assertFalse(triggered, f"rotina disparada por engano: {utterance!r}")

    def test_app_open_still_precedes_routines(self):
        tools = _RoutineTools()
        router = FastCommandRouter(tools, _RoutineConfig(self._ROUTINES))
        router.route("abrir vscode")
        self.assertEqual(tools.calls[-1][0], "open_application")


# ----------------------------------------------------------------------------
# 3. STT: idioma PT-BR travado + guarda contra alucinação não-latina
# ----------------------------------------------------------------------------
class GroqSttNonLatinTests(unittest.TestCase):
    @staticmethod
    def _stt(routines=None):
        class Config:
            def get(self, key, default=None):
                if key == "routines":
                    return routines if routines is not None else {}
                return {"groq_api_key": "test-key", "groq_whisper_model": "whisper-large-v3-turbo"}.get(key, default)

        return GroqWhisperSTT(Config())

    def test_has_non_latin_script_detection(self):
        stt = self._stt()
        self.assertTrue(stt._has_non_latin_script("ما دوش تودو"))
        self.assertFalse(stt._has_non_latin_script("modo estudo"))
        self.assertFalse(stt._has_non_latin_script("abrir VS Code"))

    def test_transcribe_discards_non_latin_hallucination(self):
        stt = self._stt()

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": "ما دوش تودو"}

        with patch.object(stt._session, "post", return_value=Response()):
            result = stt.transcribe(b"wav", fallback_offline=False)
        self.assertIsNone(result)

    def test_transcribe_keeps_valid_portuguese(self):
        stt = self._stt()

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": "abrir VS Code"}

        with patch.object(stt._session, "post", return_value=Response()):
            result = stt.transcribe(b"wav", fallback_offline=False)
        self.assertEqual(result, "abrir VS Code")

    def test_language_is_locked_to_pt_by_default(self):
        stt = self._stt()

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": "abrir VS Code"}

        with patch.object(stt._session, "post", return_value=Response()) as post:
            stt.transcribe(b"wav", fallback_offline=False)
        self.assertEqual(post.call_args.kwargs["data"]["language"], "pt")

    def test_build_prompt_includes_routine_names(self):
        stt = self._stt(routines={"modo estudo": [], "modo_foco": []})
        prompt = stt._build_prompt()
        self.assertIn("modo estudo", prompt)
        self.assertIn("modo foco", prompt)


# ----------------------------------------------------------------------------
# 4. Spotify: query "playlist" prioriza tipo playlist e limpa o sufixo
# ----------------------------------------------------------------------------
class SpotifyPlaylistTests(unittest.TestCase):
    @staticmethod
    def _skill():
        skill = SpotifySkill.__new__(SpotifySkill)
        skill.config = None
        skill._oauth = None

        class OS:
            def open_url(self, _url):
                return None

        skill.os = OS()
        return skill

    def test_playlist_query_switches_type_and_strips_word(self):
        skill = self._skill()
        captured = {}

        class Sp:
            def search(self, q, type=None, limit=1):  # noqa: A002 (assinatura spotipy)
                captured["q"] = q
                captured["type"] = type
                return {f"{type}s": {"items": [{"uri": "spotify:playlist:1", "name": "Supremacy"}]}}

            def start_playback(self, uris=None):
                captured["uris"] = uris

        skill._sp = Sp()

        result = skill.play("supremacy playlist")

        self.assertEqual(captured["type"], "playlist")
        self.assertEqual(captured["q"], "supremacy")
        self.assertIn("Supremacy", result)

    def test_explicit_search_type_is_respected(self):
        skill = self._skill()
        captured = {}

        class Sp:
            def search(self, q, type=None, limit=1):  # noqa: A002 (assinatura spotipy)
                captured["q"] = q
                captured["type"] = type
                return {f"{type}s": {"items": [{"uri": "u", "name": "n", "artists": [{"name": "a"}]}]}}

            def start_playback(self, uris=None):
                captured["uris"] = uris

        skill._sp = Sp()

        skill.play("supremacy playlist", "track")

        self.assertEqual(captured["type"], "track")
        self.assertEqual(captured["q"], "supremacy playlist")


if __name__ == "__main__":
    unittest.main()
