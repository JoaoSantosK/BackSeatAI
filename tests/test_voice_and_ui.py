from __future__ import annotations

import ctypes
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton

from audio.audio_engine import AudioEngine, FRAME_SAMPLES, SAMPLE_RATE, VOICE_PRESETS
from audio.stt_client import DeepgramSTT, GroqWhisperSTT, STTRouter
from audio.stop_word_engine import DEFAULT_STOP_WORDS, StopWordDetector
from brain.gemini_client import GeminiBrain
from core.config_manager import (
    ConfigManager,
    DEFAULT_CONFIG,
    default_notes_path,
    get_config_dir,
    get_persistent_config_path,
    resource_path,
)
from core.hotkey_utils import (
    build_hotkey_string,
    format_hotkey_label,
    format_hotkey_string_as_label,
    is_modifier_only_event,
    is_single_key_hotkey,
    normalize_hotkey_string,
    parse_hotkey_string,
    qkeyevent_to_pynput_hotkey,
)
from core.os_adapter import OSAdapter, SystemAudioError
from skills.fast_router import FastCommandRouter
from skills.text_normalizer import normalize_open_application_command
from skills.tools_registry import ToolsRegistry
from ui.sidebar import CircularCloseButton, ClosePopup, SidebarWindow
from ui.settings_dialog import HotkeyCaptureEdit, SettingsDialog

import main as main_module
from main import BackseatController


APP = QApplication.instance() or QApplication([])


class FakeConfig:
    def __init__(self):
        self.values = {"wake_word": "", "wake_word_aliases": []}

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeSTTConfig:
    def get(self, key, default=None):
        return {"groq_api_key": "test-key", "groq_whisper_model": "whisper-large-v3"}.get(key, default)


class FakeTools:
    def __init__(self):
        self.calls = []
        self.os = SimpleNamespace(open_url=lambda _url: None)

    def execute(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return "ok"


class _FakeFollowUpTimer:
    def __init__(self):
        self.started = []

    def start(self, ms):
        self.started.append(ms)

    def stop(self):
        pass


class _FakeTriggerAudio:
    def __init__(self):
        self.trigger_calls = []

    def trigger_listening(self, is_follow_up=False, origin="manual"):
        self.trigger_calls.append({"is_follow_up": is_follow_up, "origin": origin})


class VoiceAndUITests(unittest.TestCase):
    def test_voice_app_commands_route_to_canonical_apps(self):
        tools = FakeTools()
        router = FastCommandRouter(tools, FakeConfig())
        cases = {
            "abrir chrome": "chrome",
            "abre o crome": "chrome",
            "abrir google cromo": "chrome",
            "abre o crone aí": "chrome",
            "abrir vscode": "vscode",
            "abrir vs code": "vscode",
            "abre o vê esse code": "vscode",
            "abrir vescode": "vscode",
            "abre o best code por favor": "vscode",
        }
        for utterance, expected in cases.items():
            with self.subTest(utterance=utterance):
                handled, response, _skip_tts = router.route(utterance)
                self.assertTrue(handled)
                self.assertEqual(response, "ok")
                self.assertEqual(tools.calls[-1], ("open_application", {"app_name": expected}))
                self.assertEqual(normalize_open_application_command(utterance), expected)

    def test_unknown_open_targets_are_not_mistaken_for_apps(self):
        self.assertIsNone(normalize_open_application_command("abrir meu projeto novo"))

    def test_current_time_fast_route_keeps_tts_enabled(self):
        router = FastCommandRouter(FakeTools())
        handled, response, skip_tts = router.route("Qual o horário atual?")
        self.assertTrue(handled)
        self.assertEqual(response, "ok")
        self.assertFalse(skip_tts)

    def test_fast_router_calculates_simple_arithmetic_safely(self):
        router = FastCommandRouter(FakeTools())
        handled, response, skip_tts = router.route("Quanto é 15 + 15?")
        self.assertTrue(handled)
        self.assertEqual(response, "30")
        self.assertFalse(skip_tts)

        handled, response, _skip_tts = router.route("12 / 4 + 2")
        self.assertTrue(handled)
        self.assertEqual(response, "5")

    def test_fast_router_rejects_non_arithmetic_python_expressions(self):
        router = FastCommandRouter(FakeTools())
        handled, _response, _skip_tts = router.route("__import__('os').system('echo unsafe')")
        self.assertFalse(handled)

    def test_fast_router_searches_locally_on_google_youtube_and_github(self):
        tools = FakeTools()
        router = FastCommandRouter(tools, FakeConfig())
        cases = {
            "pesquisa clima em são paulo": ("clima em sao paulo", "google"),
            "procura lo-fi no youtube": ("lo-fi", "youtube"),
            "busca projeto no github": ("projeto", "github"),
        }
        for utterance, expected in cases.items():
            with self.subTest(utterance=utterance):
                handled, response, skip_tts = router.route(utterance)
                self.assertTrue(handled)
                self.assertEqual(response, "ok")
                self.assertFalse(skip_tts)
                self.assertEqual(tools.calls[-1], ("web_search", {"query": expected[0], "engine": expected[1]}))

    def test_fast_router_opens_a_site_without_losing_url_punctuation(self):
        tools = FakeTools()
        opened = []
        tools.os.open_url = opened.append
        router = FastCommandRouter(tools, FakeConfig())

        handled, response, skip_tts = router.route("hey jarvis abre o site https://example.com/docs")

        self.assertTrue(handled)
        self.assertEqual(response, "Abrindo https://example.com/docs.")
        self.assertFalse(skip_tts)
        self.assertEqual(opened, ["https://example.com/docs"])

    def test_gemini_audio_history_is_replaced_with_light_text_and_keeps_turn_order(self):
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
        model_content = __import__("google.genai", fromlist=["types"]).types.Content(
            role="model", parts=[__import__("google.genai", fromlist=["types"]).types.Part.from_text(text="Entendido.")]
        )
        histories_sent = []

        def generate(contents, _config):
            histories_sent.append(list(contents))
            return SimpleNamespace(candidates=[SimpleNamespace(content=model_content)])

        brain._generate_with_retry = generate

        response = brain._ask_loop(is_audio=True, wav_bytes=b"fake wav data")

        self.assertEqual(response, "Entendido.")
        self.assertEqual([turn.role for turn in brain._history], ["user", "model"])
        self.assertTrue(all(
            getattr(part, "inline_data", None) is None
            for turn in brain._history
            for part in turn.parts
        ))
        user_text = [part.text for part in brain._history[0].parts if getattr(part, "text", None)]
        self.assertEqual(len(user_text), 2)
        self.assertEqual(user_text[-1], "[Comando de voz do usuário]")

        self.assertEqual(brain._ask_loop(user_text="pergunta de follow-up"), "Entendido.")
        self.assertEqual([turn.role for turn in histories_sent[-1]], ["user", "model", "user"])
        self.assertTrue(all(
            getattr(part, "inline_data", None) is None
            for turn in histories_sent[-1]
            for part in turn.parts
        ))

    def test_groq_defaults_to_turbo_model(self):
        class Config:
            def get(self, key, default=None):
                return {"groq_api_key": "test-key"}.get(key, default)

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": "abrir VS Code"}

        stt = GroqWhisperSTT(Config())
        with patch.object(stt._session, "post", return_value=Response()) as post:
            self.assertEqual(stt.transcribe(b"wav"), "abrir VS Code")
        self.assertEqual(post.call_args.kwargs["data"]["model"], "whisper-large-v3-turbo")

    def test_gemini_invalid_argument_does_not_sleep_or_retry(self):
        class InvalidArgumentError(Exception):
            code = 400

        class Models:
            calls = 0

            def generate_content(self, **_kwargs):
                self.calls += 1
                raise InvalidArgumentError("400 INVALID_ARGUMENT: bad parameter")

        class Client:
            models = Models()

        brain = object.__new__(GeminiBrain)
        brain._client = Client()
        brain._model = "gemini-test"
        brain._fallback_models = ["gemini-fallback"]
        brain._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
        config = type("Config", (), {"model_dump": lambda self, **_kwargs: {}})()

        with patch("brain.gemini_client.time.sleep") as sleep:
            self.assertIsNone(brain._generate_with_retry([], config))
        self.assertEqual(brain._client.models.calls, 1)
        sleep.assert_not_called()

    def test_groq_falls_back_from_large_v3_to_turbo(self):
        class Response:
            def __init__(self, text="", error=False):
                self.text = text
                self.error = error

            def raise_for_status(self):
                if self.error:
                    import requests
                    raise requests.HTTPError("rate limit")

            def json(self):
                return {"text": self.text}

        stt = GroqWhisperSTT(FakeSTTConfig())
        models = []

        def post(*_args, **kwargs):
            model = kwargs["data"]["model"]
            models.append(model)
            return Response(error=model == "whisper-large-v3") if len(models) == 1 else Response("abrir VS Code")

        with patch.object(stt._session, "post", side_effect=post):
            self.assertEqual(stt.transcribe(b"wav"), "abrir VS Code")
        self.assertEqual(models, ["whisper-large-v3", "whisper-large-v3-turbo"])

    def test_close_button_matches_mute_and_opens_confirmation_popup(self):
        config = ConfigManager("/dev/null/backseatai-test-config.json")
        config._config = dict(DEFAULT_CONFIG)
        config._config["island_position"] = "top_center"
        sidebar = SidebarWindow(config, object())
        self.assertIsInstance(sidebar._close_btn, CircularCloseButton)
        self.assertEqual(sidebar._close_btn.size(), sidebar._mute_btn.size())
        self.assertEqual(sidebar._close_btn.width(), sidebar._close_btn.height())

        sidebar._close_btn.click()
        APP.processEvents()
        popup = sidebar._close_popup
        self.assertIsInstance(popup, ClosePopup)
        self.assertEqual(popup.findChild(QLabel).text(), "Deseja fechar?")
        clicked = []
        popup.confirmed.connect(lambda: clicked.append(True))
        yes_button = next(button for button in popup.findChildren(QPushButton) if button.text() == "Sim")
        yes_button.click()
        APP.processEvents()
        self.assertEqual(clicked, [True])
        sidebar.close()

    def test_settings_dialog_exposes_and_loads_both_whisper_models(self):
        config = ConfigManager("/dev/null/backseatai-test-config.json")
        config._config = dict(DEFAULT_CONFIG)
        config._config["groq_whisper_model"] = "whisper-large-v3-turbo"
        dialog = SettingsDialog(config, object())
        self.assertEqual(dialog.combo_groq_model.count(), 2)
        self.assertEqual(dialog.combo_groq_model.currentData(), "whisper-large-v3-turbo")
        dialog.close()

    def test_settings_dialog_exposes_barge_in_and_reduced_vad_default(self):
        config = ConfigManager("/dev/null/backseatai-test-config.json")
        config._config = dict(DEFAULT_CONFIG)
        dialog = SettingsDialog(config, object())
        try:
            # Interrupção ativa por padrão e VAD de silêncio reduzido (< 1s).
            self.assertTrue(dialog.chk_barge_in.isChecked())
            self.assertLessEqual(dialog.spin_vad_silence.value(), 0.8)
        finally:
            dialog.close()

        config.set("barge_in_enabled", False)
        dialog2 = SettingsDialog(config, object())
        try:
            self.assertFalse(dialog2.chk_barge_in.isChecked())
        finally:
            dialog2.close()

    def test_voice_profiles_sync_and_test_uses_current_selection(self):
        config = ConfigManager("/dev/null/backseatai-test-config.json")
        config._config = dict(DEFAULT_CONFIG)
        dialog = SettingsDialog(config, object())
        self.assertEqual(dialog.combo_voice_profile.count(), 4)
        requested = []
        dialog.test_voice_requested.connect(requested.append)
        dialog.combo_voice_profile.setCurrentIndex(dialog.combo_voice_profile.findData("vision"))
        self.assertEqual(dialog.edt_voice.text(), VOICE_PRESETS["vision"]["voice"])
        dialog.btn_test_voice.click()
        self.assertEqual(requested, ["vision"])
        dialog.close()

    def test_clean_tts_removes_markdown_urls_and_truncates_on_sentence(self):
        clean = AudioEngine._clean_tts(
            "**Olá** [mundo](https://example.com) https://example.org #teste `código`"
        )
        self.assertEqual(clean, "Olá mundo teste código")
        long_text = "Primeira frase completa. " + ("palavra " * 100) + " Última frase."
        clipped = AudioEngine._clean_tts(long_text)
        self.assertLessEqual(len(clipped), 500)
        self.assertTrue(clipped.endswith("."))

    def test_stealth_blocks_speak_and_cancel_invalidates_tts_generation(self):
        config = FakeConfig()
        config.values["stealth_mode"] = True
        engine = AudioEngine(config)
        with patch("audio.audio_engine.sd.stop") as stop:
            engine.speak("Não deve falar")
            self.assertEqual(engine._tts_generation, 0)
            config.values["stealth_mode"] = False
            engine.cancel_tts()
        self.assertEqual(engine._tts_generation, 1)
        stop.assert_called_once()
        engine._wake.close()

    def test_audio_engine_preroll_and_final_wav_padding(self):
        with patch.object(AudioEngine, "_save_debug_capture", staticmethod(lambda _pcm: None)):
            engine = AudioEngine(FakeConfig())
            self.assertGreaterEqual(engine._pre_roll.maxlen * FRAME_SAMPLES / SAMPLE_RATE, 0.450)

            engine._recording = [np.full(FRAME_SAMPLES, 1000, dtype=np.int16) for _ in range(60)]
            engine._silence_frames = 25
            captured = []
            engine.audio_command_captured.connect(lambda payload, _text: captured.append(payload))
            engine._finish_capture()
            self.assertEqual(len(captured), 1)
            # A thread de captura entrega PCM bruto; o WAV final (noise
            # reduction/ganho/padding) é montado no worker por prepare_wav_for_stt.
            self.assertIsInstance(captured[0], np.ndarray)
            wav_bytes = engine.prepare_wav_for_stt(captured[0])
            with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
                self.assertEqual(wav_file.getframerate(), SAMPLE_RATE)
                pcm = np.frombuffer(wav_file.readframes(wav_file.getnframes()), dtype=np.int16)
            pad_samples = round(0.150 * SAMPLE_RATE)
            self.assertTrue(np.all(pcm[:pad_samples] == 0))
            self.assertTrue(np.all(pcm[-pad_samples:] == 0))
            self.assertLessEqual(int(np.max(np.abs(pcm.astype(np.int32)))), round(0.75 * 32767))
            engine._wake.close()

    def test_fast_router_web_search_natural_phrasings_and_conversational_safety(self):
        tools = FakeTools()
        router = FastCommandRouter(tools, FakeConfig())
        positives = {
            "pesquisa python no google": ("python", "google"),
            "busca python no google": ("python", "google"),
            "procura python no google": ("python", "google"),
            "pesquisa lo-fi no youtube": ("lo-fi", "youtube"),
            "busca musica no youtube": ("musica", "youtube"),
            "procura video no youtube": ("video", "youtube"),
            "pesquisar receita de bolo": ("receita de bolo", "google"),
        }
        for utterance, expected in positives.items():
            with self.subTest(utterance=utterance):
                handled, response, skip_tts = router.route(utterance)
                self.assertTrue(handled)
                self.assertEqual(response, "ok")
                self.assertFalse(skip_tts)
                self.assertEqual(
                    tools.calls[-1],
                    ("web_search", {"query": expected[0], "engine": expected[1]}),
                )

        # Perguntas conversacionais comuns não devem virar busca automática.
        for utterance in (
            "como pesquisar em python",
            "o que e busca binaria",
            "voce pode pesquisar isso",
        ):
            with self.subTest(negative=utterance):
                handled, _response, _skip_tts = router.route(utterance)
                self.assertFalse(handled)

    def test_groq_stt_reuses_http_session_with_bounded_timeout(self):
        import requests as _requests

        class Config:
            def get(self, key, default=None):
                return {"groq_api_key": "test-key"}.get(key, default)

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": "abrir VS Code"}

        stt = GroqWhisperSTT(Config())
        # Conexão reutilizada (keep-alive) em vez de abrir socket por requisição.
        self.assertIsInstance(stt._session, _requests.Session)
        with patch.object(stt._session, "post", return_value=Response()) as post:
            self.assertEqual(stt.transcribe(b"wav"), "abrir VS Code")
        timeout = post.call_args.kwargs["timeout"]
        self.assertGreaterEqual(timeout, 10)
        self.assertLessEqual(timeout, 15)

    def test_gemini_strips_audio_history_even_when_generation_fails(self):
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
        # Força o caminho de retorno antecipado (servidor indisponível) para
        # validar que o bloco finally limpa o áudio mesmo sem sucesso.
        brain._generate_with_retry = lambda _contents, _config: None

        response = brain._ask_loop(is_audio=True, wav_bytes=b"fake wav data", fallback_text="")

        self.assertIn("Gemini", response)
        self.assertEqual([turn.role for turn in brain._history], ["user"])
        self.assertTrue(all(
            getattr(part, "inline_data", None) is None
            for turn in brain._history
            for part in turn.parts
        ))
        texts = [part.text for part in brain._history[0].parts if getattr(part, "text", None)]
        self.assertIn("[Comando de voz do usuário]", texts)

    # ------------------------------------------------------------------ #
    # Follow-up pós-TTS, origens de escuta e cooldown de wake word
    # ------------------------------------------------------------------ #
    def test_follow_up_disabled_by_default(self):
        self.assertIn("follow_up_enabled", DEFAULT_CONFIG)
        self.assertFalse(DEFAULT_CONFIG["follow_up_enabled"])

    def test_follow_up_not_scheduled_when_disabled(self):
        controller = SimpleNamespace(
            config=FakeConfig(),
            audio=_FakeTriggerAudio(),
            _follow_up_timer=_FakeFollowUpTimer(),
        )
        # JSON/deep-merge já garante o default, mas o gate explícito também vale.
        controller.config.values["follow_up_enabled"] = False
        BackseatController._schedule_follow_up(controller, 6)
        self.assertEqual(controller._follow_up_timer.started, [])
        BackseatController._follow_up_stop(controller)
        self.assertEqual(controller.audio.trigger_calls, [])

    def test_follow_up_opens_after_short_cooldown_when_enabled(self):
        config = FakeConfig()
        config.values["follow_up_enabled"] = True
        controller = SimpleNamespace(
            config=config,
            audio=_FakeTriggerAudio(),
            _follow_up_timer=_FakeFollowUpTimer(),
        )
        BackseatController._schedule_follow_up(controller, 6)
        # Abre a escuta após um curto cooldown antieco, NUNCA esperando follow_up_seconds.
        self.assertEqual(controller._follow_up_timer.started, [main_module.FOLLOW_UP_COOLDOWN_MS])
        self.assertLess(main_module.FOLLOW_UP_COOLDOWN_MS, 6000)
        BackseatController._follow_up_stop(controller)
        self.assertEqual(
            controller.audio.trigger_calls,
            [{"is_follow_up": True, "origin": "follow_up"}],
        )

    def test_hotkey_and_ui_listening_origins_are_distinguished(self):
        controller = SimpleNamespace(config=FakeConfig(), audio=_FakeTriggerAudio())
        BackseatController._process_command(controller, "__HOTKEY__")
        BackseatController._process_command(controller, "__MIC__")
        self.assertEqual(
            [call["origin"] for call in controller.audio.trigger_calls],
            ["hotkey", "ui"],
        )
        self.assertTrue(all(call["is_follow_up"] is False for call in controller.audio.trigger_calls))

    def test_trigger_listening_logs_origin_tag(self):
        cases = {"hotkey": "[Hotkey]", "ui": "[UI]", "follow_up": "[FollowUp]", "manual": "[Audio]"}
        for origin, tag in cases.items():
            with self.subTest(origin=origin):
                engine = AudioEngine(FakeConfig())
                try:
                    with patch.object(engine, "play_chime"):
                        with patch("sys.stdout", new_callable=io.StringIO) as out:
                            engine.trigger_listening(is_follow_up=(origin == "follow_up"), origin=origin)
                    log = out.getvalue()
                    self.assertIn(tag, log)
                    self.assertIn(f"origem={origin}", log)
                    self.assertEqual(engine.state, "listening")
                finally:
                    engine._wake.close()

    def test_wake_detector_cooldown_is_armed_after_reset(self):
        engine = AudioEngine(FakeConfig())
        try:
            self.assertGreater(AudioEngine.POST_TTS_WAKE_COOLDOWN, 0.0)
            engine._reset_wake_detector(cooldown=AudioEngine.POST_TTS_WAKE_COOLDOWN)
            self.assertGreater(engine._wake._cooldown_until, time.monotonic())
            # Sem cooldown o reset continua limpando o estado (uso no unmute).
            engine._reset_wake_detector()
            self.assertEqual(engine._wake._cooldown_until, 0.0)
        finally:
            engine._wake.close()


class _FakeEndpointVolumeInterface(ctypes.Structure):
    """Substituto de ``IAudioEndpointVolume`` compatível com ``ctypes.POINTER``."""

    _fields_: list = []
    _iid_ = "FAKE-ENDPOINT-VOLUME-IID"


class _NewPycawDevice:
    """Dispositivo do pycaw recente, que expõe ``.EndpointVolume``."""

    def __init__(self, endpoint_volume):
        self.EndpointVolume = endpoint_volume


class _OldPycawDevice:
    """Dispositivo do pycaw antigo, que só oferece ``.Activate``."""

    def __init__(self, interface):
        self._interface = interface
        self.activate_args = None

    def Activate(self, iid, clsctx, reserved):
        self.activate_args = (iid, clsctx, reserved)
        return self._interface


class _FakeVolumeOS:
    """Fake de ``OSAdapter`` para testar o ``ToolsRegistry`` sem tocar no SO."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def set_system_volume(self, action, level=-1):
        self.calls.append((action, level))
        if self.error is not None:
            raise self.error


class SystemAudioWindowsTests(unittest.TestCase):
    """Cobre ``_volume_windows`` (pycaw/comtypes) com mocks - roda no Linux."""

    def _make_adapter(self):
        # Evita instanciar o Controller real do pynput em ambiente headless.
        with patch("core.os_adapter.Controller", MagicMock()):
            return OSAdapter(FakeConfig())

    @staticmethod
    def _fake_modules(device, endpoint_class=_FakeEndpointVolumeInterface):
        comtypes = ModuleType("comtypes")
        comtypes.CLSCTX_ALL = 23
        comtypes.CoInitialize = MagicMock()
        comtypes.CoUninitialize = MagicMock()
        pycaw = ModuleType("pycaw")
        pycaw_pycaw = ModuleType("pycaw.pycaw")
        audio_utilities = MagicMock()
        audio_utilities.GetSpeakers.return_value = device
        pycaw_pycaw.AudioUtilities = audio_utilities
        pycaw_pycaw.IAudioEndpointVolume = endpoint_class
        modules = {"comtypes": comtypes, "pycaw": pycaw, "pycaw.pycaw": pycaw_pycaw}
        return modules, comtypes

    def _registry(self, os_adapter):
        return ToolsRegistry(FakeConfig(), os_adapter, SimpleNamespace(), SimpleNamespace())

    # ---------------------- adapter: caminhos felizes --------------- #
    def test_windows_volume_set_uses_scalar_and_manages_com(self):
        adapter = self._make_adapter()
        endpoint = MagicMock()
        modules, comtypes = self._fake_modules(_NewPycawDevice(endpoint))
        with patch.dict(sys.modules, modules):
            adapter._volume_windows("set", 50)
        endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(0.5, None)
        comtypes.CoInitialize.assert_called_once_with()
        comtypes.CoUninitialize.assert_called_once_with()

    def test_windows_volume_up_and_down_step_by_five_percent(self):
        adapter = self._make_adapter()
        for action, expected in (("up", 0.35), ("down", 0.25)):
            with self.subTest(action=action):
                endpoint = MagicMock()
                endpoint.GetMasterVolumeLevelScalar.return_value = 0.30
                modules, _ = self._fake_modules(_NewPycawDevice(endpoint))
                with patch.dict(sys.modules, modules):
                    adapter._volume_windows(action, -1)
                value = endpoint.SetMasterVolumeLevelScalar.call_args.args[0]
                self.assertAlmostEqual(value, expected)

    def test_windows_volume_up_clamps_at_one(self):
        adapter = self._make_adapter()
        endpoint = MagicMock()
        endpoint.GetMasterVolumeLevelScalar.return_value = 0.99
        modules, _ = self._fake_modules(_NewPycawDevice(endpoint))
        with patch.dict(sys.modules, modules):
            adapter._volume_windows("up", -1)
        self.assertAlmostEqual(endpoint.SetMasterVolumeLevelScalar.call_args.args[0], 1.0)

    def test_windows_volume_mute_and_unmute_toggle_setmute(self):
        adapter = self._make_adapter()
        for action, expected in (("mute", 1), ("unmute", 0)):
            with self.subTest(action=action):
                endpoint = MagicMock()
                modules, _ = self._fake_modules(_NewPycawDevice(endpoint))
                with patch.dict(sys.modules, modules):
                    adapter._volume_windows(action, -1)
                endpoint.SetMute.assert_called_once_with(expected, None)

    def test_windows_volume_uses_activate_for_old_pycaw(self):
        adapter = self._make_adapter()
        endpoint = MagicMock()
        device = _OldPycawDevice(interface=object())
        modules, comtypes = self._fake_modules(device)
        with patch.dict(sys.modules, modules), patch(
            "ctypes.cast", return_value=endpoint
        ) as fake_cast:
            adapter._volume_windows("set", 25)
        self.assertEqual(device.activate_args[0], _FakeEndpointVolumeInterface._iid_)
        self.assertEqual(device.activate_args[1], 23)
        self.assertIsNone(device.activate_args[2])
        fake_cast.assert_called_once()
        endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(0.25, None)
        comtypes.CoUninitialize.assert_called_once_with()

    # ---------------------- adapter: falhas ------------------------- #
    def test_windows_volume_raises_when_dependencies_missing(self):
        adapter = self._make_adapter()
        with patch.object(adapter, "media_action") as media_action, patch.dict(
            sys.modules, {"comtypes": None, "pycaw": None, "pycaw.pycaw": None}
        ):
            with self.assertRaises(SystemAudioError) as ctx:
                adapter._volume_windows("set", 50)
        self.assertIn("pycaw", str(ctx.exception))
        media_action.assert_not_called()

    def test_windows_volume_failure_raises_and_cleans_up_com(self):
        adapter = self._make_adapter()
        modules, comtypes = self._fake_modules(MagicMock())
        modules["pycaw.pycaw"].AudioUtilities.GetSpeakers.side_effect = RuntimeError("boom")
        with patch.object(adapter, "media_action") as media_action, patch.dict(
            sys.modules, modules
        ):
            with self.assertRaises(SystemAudioError) as ctx:
                adapter._volume_windows("set", 50)
        self.assertIn("boom", str(ctx.exception))
        comtypes.CoInitialize.assert_called_once_with()
        comtypes.CoUninitialize.assert_called_once_with()
        media_action.assert_not_called()

    def test_windows_volume_invalid_action_raises(self):
        adapter = self._make_adapter()
        endpoint = MagicMock()
        modules, _ = self._fake_modules(_NewPycawDevice(endpoint))
        with patch.dict(sys.modules, modules):
            with self.assertRaises(SystemAudioError):
                adapter._volume_windows("boost", -1)
        endpoint.SetMasterVolumeLevelScalar.assert_not_called()

    def test_windows_volume_set_out_of_range_is_rejected(self):
        adapter = self._make_adapter()
        endpoint = MagicMock()
        modules, _ = self._fake_modules(_NewPycawDevice(endpoint))
        with patch.dict(sys.modules, modules):
            with self.assertRaises(SystemAudioError):
                adapter._volume_windows("set", 150)
        endpoint.SetMasterVolumeLevelScalar.assert_not_called()

    # ---------------------- registry: mensagens/erros -------------- #
    def test_control_system_audio_returns_success_messages(self):
        os_adapter = _FakeVolumeOS()
        registry = self._registry(os_adapter)
        cases = [
            ("set", 75, "Volume definido para 75%."),
            ("up", -1, "Volume aumentado."),
            ("down", -1, "Volume diminuído."),
            ("mute", -1, "Áudio do sistema mutado."),
            ("unmute", -1, "Áudio do sistema ativado."),
        ]
        for action, level, expected in cases:
            with self.subTest(action=action):
                self.assertEqual(registry.control_system_audio(action, level), expected)
        self.assertEqual(os_adapter.calls, [(action, level) for action, level, _ in cases])

    def test_control_system_audio_repasses_backend_error(self):
        os_adapter = _FakeVolumeOS(
            error=SystemAudioError(
                "Controle de áudio indisponível: instale 'pycaw' e 'comtypes' no Windows."
            )
        )
        registry = self._registry(os_adapter)
        result = registry.control_system_audio("set", 50)
        self.assertIn("pycaw", result)
        self.assertNotIn("Volume definido", result)

    def test_execute_reports_audio_error_without_fake_success(self):
        os_adapter = _FakeVolumeOS(error=SystemAudioError("Falha no backend de áudio."))
        registry = self._registry(os_adapter)
        result = registry.execute("control_system_audio", action="mute")
        self.assertIn("Falha no backend de áudio.", result)
        self.assertNotIn("mutado", result)


def _key_event(key, modifiers=Qt.KeyboardModifier.NoModifier, text=""):
    """Constroi um ``QKeyEvent`` de KeyPress para os testes de captura."""
    return QKeyEvent(QEvent.Type.KeyPress, key, modifiers, text)


class _FakeSignal:
    def __init__(self):
        self.emitted = []

    def emit(self, value=None):
        self.emitted.append(value)


class _FakeGlobalHotKeys:
    instances = []

    def __init__(self, mapping):
        self.mapping = mapping
        self.stopped = False
        _FakeGlobalHotKeys.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def join(self):
        return None

    def stop(self):
        self.stopped = True


class _SyncThread:
    """Thread fake que executa o target de forma sincrona (sem bloquear)."""

    def __init__(self, target=None, daemon=None, name=None, **_kwargs):
        self._target = target

    def start(self):
        if self._target is not None:
            self._target()

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


class HotkeyConfigTests(unittest.TestCase):
    # ------------------------ conversao pura ------------------------- #
    def test_default_config_has_manual_listen_hotkey(self):
        self.assertIn("manual_listen_hotkey", DEFAULT_CONFIG)
        self.assertEqual(DEFAULT_CONFIG["manual_listen_hotkey"], "<ctrl>+<space>")

    def test_parse_build_and_label_round_trip(self):
        cases = {
            "<ctrl>+<space>": ({"ctrl"}, "space"),
            "<alt>+<f8>": ({"alt"}, "f8"),
            "<ctrl>+p": ({"ctrl"}, "p"),
            "<ctrl>+\\": ({"ctrl"}, "\\"),
            "z": (set(), "z"),
            "": (set(), None),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                parsed = parse_hotkey_string(raw)
                self.assertEqual(parsed, expected)
                self.assertEqual(build_hotkey_string(*parsed), raw)

    def test_symbols_use_raw_char_and_named_keys_use_angle_brackets(self):
        # pynput rejeita <\>; simbolos crus vao sem <...>.
        self.assertEqual(build_hotkey_string({"ctrl"}, "\\"), "<ctrl>+\\")
        self.assertEqual(build_hotkey_string({"ctrl"}, "f8"), "<ctrl>+<f8>")
        self.assertEqual(build_hotkey_string({"ctrl"}, ""), "")
        self.assertEqual(build_hotkey_string({"alt"}, "space"), "<alt>+<space>")

    def test_readable_labels(self):
        self.assertEqual(format_hotkey_label({"ctrl"}, "p"), "Ctrl + P")
        self.assertEqual(format_hotkey_label(set(), "z"), "Z")
        self.assertEqual(format_hotkey_label({"alt"}, "space"), "Alt + Espaco")
        self.assertEqual(format_hotkey_label({"ctrl", "shift"}, "k"), "Ctrl + Shift + K")
        self.assertEqual(format_hotkey_string_as_label("<ctrl>+<space>"), "Ctrl + Espaco")
        self.assertEqual(format_hotkey_string_as_label(""), "")
        self.assertEqual(format_hotkey_string_as_label("<f8>"), "F8")

    def test_qkeyevent_conversion_single_key_and_combos(self):
        cases = [
            (_key_event(Qt.Key_P, Qt.KeyboardModifier.ControlModifier, "p"), "<ctrl>+p"),
            (_key_event(Qt.Key_Z, Qt.KeyboardModifier.NoModifier, "z"), "z"),
            (_key_event(Qt.Key_Backslash, Qt.KeyboardModifier.ControlModifier, "\\"), "<ctrl>+\\"),
            (_key_event(Qt.Key_F8, Qt.KeyboardModifier.NoModifier, ""), "<f8>"),
            (_key_event(Qt.Key_Space, Qt.KeyboardModifier.AltModifier, " "), "<alt>+<space>"),
            (
                _key_event(
                    Qt.Key_K,
                    Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
                    "K",
                ),
                "<ctrl>+<shift>+k",
            ),
        ]
        for event, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(qkeyevent_to_pynput_hotkey(event), expected)

    def test_qkeyevent_uses_keycode_when_ctrl_text_is_control_char(self):
        # Em eventos reais com Ctrl o text() pode vir como char de controle; o
        # mapeamento deve cair no key code (Qt.Key_P -> 'p').
        event = _key_event(Qt.Key_P, Qt.KeyboardModifier.ControlModifier, "\x10")
        self.assertEqual(qkeyevent_to_pynput_hotkey(event), "<ctrl>+p")

    def test_modifier_only_events_are_not_hotkeys(self):
        for key in (Qt.Key_Control, Qt.Key_Alt, Qt.Key_Shift, Qt.Key_AltGr):
            with self.subTest(key=key):
                self.assertTrue(
                    is_modifier_only_event(_key_event(key, Qt.KeyboardModifier.ControlModifier, ""))
                )
        self.assertFalse(
            is_modifier_only_event(_key_event(Qt.Key_P, Qt.KeyboardModifier.ControlModifier, "p"))
        )

    def test_normalize_rejects_invalid_and_modifier_only(self):
        self.assertEqual(normalize_hotkey_string("<ctrl>+<space>"), "<ctrl>+<space>")
        self.assertEqual(normalize_hotkey_string("<ctrl>+\\"), "<ctrl>+\\")
        self.assertEqual(normalize_hotkey_string("z"), "z")
        # Apenas modificador -> invalido (desativado).
        self.assertEqual(normalize_hotkey_string("<ctrl>"), "")
        self.assertEqual(normalize_hotkey_string(""), "")
        self.assertEqual(normalize_hotkey_string(None), "")

    def test_is_single_key_hotkey(self):
        self.assertTrue(is_single_key_hotkey("z"))
        self.assertTrue(is_single_key_hotkey("f8"))
        self.assertFalse(is_single_key_hotkey("<ctrl>+z"))
        self.assertFalse(is_single_key_hotkey(""))

    # ------------------------ UI: SettingsDialog -------------------- #
    def _make_dialog(self, hotkey="<ctrl>+<space>", os_adapter=None):
        config = ConfigManager(os.path.join(tempfile.gettempdir(), "backseatai_hotkey_test.json"))
        config._config = dict(DEFAULT_CONFIG)
        config._config["manual_listen_hotkey"] = hotkey
        return SettingsDialog(config, os_adapter if os_adapter is not None else object())

    def test_hotkey_widget_reports_recording_state(self):
        dialog = self._make_dialog()
        started, finished = [], []
        dialog.hotkey_recording_started.connect(lambda: started.append(True))
        dialog.hotkey_recording_finished.connect(lambda: finished.append(True))
        dialog.btn_change_hotkey.click()
        APP.processEvents()
        self.assertTrue(dialog.edt_hotkey.is_recording())
        self.assertEqual(started, [True])
        dialog.edt_hotkey.keyPressEvent(
            _key_event(Qt.Key_P, Qt.KeyboardModifier.ControlModifier, "p")
        )
        self.assertFalse(dialog.edt_hotkey.is_recording())
        self.assertEqual(finished, [True])
        dialog.close()

    def test_hotkey_capture_combo_single_key_and_display(self):
        dialog = self._make_dialog()
        dialog._on_change_hotkey()
        dialog.edt_hotkey.keyPressEvent(
            _key_event(Qt.Key_P, Qt.KeyboardModifier.ControlModifier, "p")
        )
        self.assertEqual(dialog._hotkey_pending, "<ctrl>+p")
        self.assertEqual(dialog.edt_hotkey.text(), "Ctrl + P")
        # Tecla unica -> salva e mostra o aviso discreto.
        dialog._on_change_hotkey()
        dialog.edt_hotkey.keyPressEvent(
            _key_event(Qt.Key_Z, Qt.KeyboardModifier.NoModifier, "z")
        )
        self.assertEqual(dialog._hotkey_pending, "z")
        self.assertEqual(dialog.edt_hotkey.text(), "Z")
        self.assertFalse(dialog.lbl_hotkey_warning.isHidden())
        dialog.close()

    def test_hotkey_escape_cancels_without_change(self):
        dialog = self._make_dialog(hotkey="<ctrl>+p")
        dialog._on_change_hotkey()
        dialog.edt_hotkey.keyPressEvent(
            _key_event(Qt.Key_Escape, Qt.KeyboardModifier.NoModifier, "")
        )
        self.assertEqual(dialog._hotkey_pending, "<ctrl>+p")
        self.assertEqual(dialog.edt_hotkey.text(), "Ctrl + P")
        self.assertFalse(dialog.edt_hotkey.is_recording())
        dialog.close()

    def test_hotkey_clear_disables_and_hides_warning(self):
        dialog = self._make_dialog(hotkey="z")
        self.assertFalse(dialog.lbl_hotkey_warning.isHidden())
        dialog.btn_clear_hotkey.click()
        self.assertEqual(dialog._hotkey_pending, "")
        self.assertEqual(dialog.edt_hotkey.text(), "Desativado")
        self.assertTrue(dialog.lbl_hotkey_warning.isHidden())
        self.assertFalse(dialog.btn_clear_hotkey.isEnabled())
        dialog.close()

    def test_hotkey_modifier_only_press_keeps_recording(self):
        dialog = self._make_dialog()
        dialog._on_change_hotkey()
        dialog.edt_hotkey.keyPressEvent(
            _key_event(Qt.Key_Control, Qt.KeyboardModifier.ControlModifier, "")
        )
        self.assertTrue(dialog.edt_hotkey.is_recording())
        self.assertEqual(dialog.edt_hotkey.text(), "Pressione a tecla ou combinação...")
        dialog.close()

    def test_hotkey_persisted_to_config_on_save(self):
        class _FakeOS:
            def set_autostart(self, _enabled):
                return None

        dialog = self._make_dialog(os_adapter=_FakeOS())
        dialog._hotkey_pending = "<alt>+<f8>"
        dialog._on_save()
        self.assertEqual(dialog.config.get("manual_listen_hotkey"), "<alt>+<f8>")
        dialog.close()

    def test_backslash_combo_round_trips_through_dialog(self):
        dialog = self._make_dialog()
        dialog._on_change_hotkey()
        dialog.edt_hotkey.keyPressEvent(
            _key_event(Qt.Key_Backslash, Qt.KeyboardModifier.ControlModifier, "\\")
        )
        self.assertEqual(dialog._hotkey_pending, "<ctrl>+\\")
        self.assertEqual(dialog.edt_hotkey.text(), "Ctrl + \\")
        dialog.close()

    # ------------------------ controller (main.py) ------------------ #
    def _make_controller(self, hotkey):
        config = FakeConfig()
        config.values["manual_listen_hotkey"] = hotkey
        controller = SimpleNamespace(
            config=config,
            notify_tray=_FakeSignal(),
            command_text=_FakeSignal(),
            _hotkeys=None,
            _hotkey_thread=None,
            _hotkeys_paused=False,
            _on_hotkey=lambda: None,
        )
        controller._start_hotkeys = lambda: BackseatController._start_hotkeys(controller)
        return controller

    def test_controller_hotkey_pause_blocks_trigger(self):
        controller = SimpleNamespace(_hotkeys_paused=False, command_text=_FakeSignal())
        BackseatController._pause_hotkeys(controller)
        BackseatController._on_hotkey(controller)
        self.assertEqual(controller.command_text.emitted, [])
        BackseatController._resume_hotkeys(controller)
        BackseatController._on_hotkey(controller)
        self.assertEqual(controller.command_text.emitted, ["__HOTKEY__"])

    def test_controller_start_hotkeys_disabled_on_empty(self):
        controller = self._make_controller("")
        BackseatController._start_hotkeys(controller)
        self.assertIsNone(controller._hotkey_thread)
        self.assertIsNone(controller._hotkeys)

    def test_controller_registers_only_chosen_hotkey(self):
        _FakeGlobalHotKeys.instances = []
        controller = self._make_controller("<ctrl>+p")
        with patch("pynput.keyboard.GlobalHotKeys", _FakeGlobalHotKeys), patch.object(
            main_module.threading, "Thread", _SyncThread
        ):
            BackseatController._start_hotkeys(controller)
        self.assertEqual(list(_FakeGlobalHotKeys.instances[-1].mapping.keys()), ["<ctrl>+p"])

    def test_controller_reload_stops_previous_and_registers_new(self):
        _FakeGlobalHotKeys.instances = []
        controller = self._make_controller("<ctrl>+p")
        with patch("pynput.keyboard.GlobalHotKeys", _FakeGlobalHotKeys), patch.object(
            main_module.threading, "Thread", _SyncThread
        ):
            BackseatController._start_hotkeys(controller)
            first = controller._hotkeys
            controller.config.values["manual_listen_hotkey"] = "<alt>+<f8>"
            BackseatController._reload_hotkeys(controller)
        self.assertTrue(first.stopped)
        self.assertIsNot(first, controller._hotkeys)
        self.assertEqual(list(controller._hotkeys.mapping.keys()), ["<alt>+<f8>"])
    def test_schedule_force_exit_noop_when_not_frozen(self):
        controller = SimpleNamespace(_log=lambda message: None)
        with patch.object(main_module.sys, "frozen", False, create=True), \
                patch.object(main_module.threading, "Timer") as timer:
            BackseatController._schedule_force_exit(controller)
        timer.assert_not_called()

    def test_schedule_force_exit_arms_daemon_timer_when_frozen(self):
        controller = SimpleNamespace(_log=lambda message: None)
        recorded = {}

        def _fake_timer(interval, function, args=None, kwargs=None):
            recorded["interval"] = interval
            recorded["function"] = function
            recorded["args"] = args
            return SimpleNamespace(
                daemon=False,
                start=lambda: recorded.__setitem__("started", True),
            )

        with patch.object(main_module.sys, "frozen", True, create=True), \
                patch.object(main_module.threading, "Timer", _fake_timer):
            BackseatController._schedule_force_exit(controller, delay_seconds=1.5)
        self.assertEqual(recorded["interval"], 1.5)
        self.assertEqual(recorded["function"], main_module.os._exit)
        self.assertEqual(recorded["args"], (0,))
        self.assertTrue(recorded.get("started"))

    def test_apply_update_launches_installer_then_force_exit(self):
        events = []
        forwarded = {}
        controller = SimpleNamespace(
            _shutdown_started=False,
            _log=lambda message: None,
            _follow_up_timer=SimpleNamespace(stop=lambda: None),
            _hotkeys=None,
            _hotkey_thread=None,
            timers=SimpleNamespace(shutdown=lambda: None),
            audio=SimpleNamespace(stop=lambda: None),
            tray=SimpleNamespace(_tray=None),
            sidebar=SimpleNamespace(close=lambda: None),
            app=SimpleNamespace(quit=lambda: events.append("app.quit")),
            _schedule_force_exit=lambda: events.append("force_exit"),
            _record_update_attempt=lambda *a, **k: events.append("record"),
        )

        def _fake_launch(path, **kwargs):
            forwarded["path"] = path
            forwarded.update(kwargs)
            events.append("launch")

        with patch.object(main_module.sys, "platform", "win32"), patch.object(
            main_module, "windows_install_dir", return_value="/tmp/bundle"
        ), patch.object(
            main_module, "installer_log_path", return_value="/tmp/installer-update.log"
        ), patch.object(
            main_module, "apply_downloaded_update_asset", side_effect=_fake_launch
        ):
            BackseatController._apply_downloaded_update(
                controller, "/tmp/BackSeatAI-Setup.exe"
            )
        # O asset é disparado ANTES do fallback de encerramento e do quit e a
        # tentativa é persistida (anti-loop) logo após o launch; nunca há
        # taskkill antes do launch (o processo precisa estar vivo).
        self.assertEqual(events, ["launch", "record", "force_exit", "app.quit"])
        # Windows: /DIR (pasta do executável) e log do Inno são repassados.
        self.assertEqual(forwarded["install_dir"], "/tmp/bundle")
        self.assertEqual(forwarded["log_path"], "/tmp/installer-update.log")
        self.assertTrue(controller._shutdown_started)

    def test_apply_update_returns_without_quit_when_launch_fails(self):
        events = []
        controller = SimpleNamespace(
            _shutdown_started=False,
            _log=lambda message: None,
            _follow_up_timer=SimpleNamespace(stop=lambda: None),
            _hotkeys=None,
            _hotkey_thread=None,
            timers=SimpleNamespace(shutdown=lambda: None),
            audio=SimpleNamespace(stop=lambda: None),
            tray=SimpleNamespace(_tray=None),
            sidebar=SimpleNamespace(close=lambda: None),
            app=SimpleNamespace(quit=lambda: events.append("app.quit")),
            _schedule_force_exit=lambda: events.append("force_exit"),
            _record_update_attempt=lambda *a, **k: events.append("record"),
        )
        with patch.object(main_module.sys, "platform", "win32"), patch.object(
            main_module, "windows_install_dir", return_value="/tmp/bundle"
        ), patch.object(
            main_module, "installer_log_path", return_value="/tmp/installer-update.log"
        ), patch.object(
            main_module, "apply_downloaded_update_asset",
            side_effect=OSError("boom"),
        ):
            BackseatController._apply_downloaded_update(
                controller, "/tmp/BackSeatAI-Setup.exe"
            )
        # Em falha do launch não persiste tentativa, não agenda encerramento
        # forçado e não sai do app (nada de popup/loop).
        self.assertEqual(events, [])




class ApiKeyCleanupTests(unittest.TestCase):
    """Limpeza real de chaves de API em disco, memória e componentes ativos."""

    _KEY_ENV_VARS = ("GEMINI_API_KEY", "GROQ_API_KEY", "DEEPGRAM_API_KEY")

    class _KeyConfig:
        """Config fake que COMPARTILHA o dict (mutações ficam visíveis)."""

        def __init__(self, values):
            # Mantém a referência (sem cópia) para que '' atribuído no teste
            # seja observado por reload()/is_configured() dos componentes.
            self.values = values

        def get(self, key, default=None):
            return self.values.get(key, default)

    def setUp(self):
        # Isola as variáveis de ambiente de chaves entre testes.
        self._saved_env = {var: os.environ.get(var) for var in self._KEY_ENV_VARS}
        for var in self._KEY_ENV_VARS:
            os.environ.pop(var, None)

    def tearDown(self):
        for var, value in self._saved_env.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value

    def _make_config(self, **overrides):
        config = ConfigManager(os.path.join(tempfile.mkdtemp(), "config.json"))
        config._config = json.loads(json.dumps(DEFAULT_CONFIG))
        config._config.update(overrides)
        return config

    def _make_dialog(self, config):
        class _FakeOS:
            def set_autostart(self, _enabled):
                return None

        return SettingsDialog(config, _FakeOS())

    def test_clearing_key_fields_persists_empty_and_clears_memory(self):
        config = self._make_config(
            gemini_api_key="old-gemini",
            groq_api_key="old-groq",
            deepgram_api_key="old-deepgram",
            spotify={"client_id": "cid", "client_secret": "sec", "redirect_uri": "http://127.0.0.1:8888/callback"},
        )
        dialog = self._make_dialog(config)
        self.assertEqual(dialog.edt_gemini.text(), "old-gemini")
        self.assertEqual(dialog.edt_groq.text(), "old-groq")

        # Usuário apaga os campos e clica em Salvar.
        dialog.edt_gemini.clear()
        dialog.edt_groq.clear()
        dialog.edt_deepgram.clear()
        dialog.edt_spotify_id.clear()
        dialog.edt_spotify_secret.clear()
        with patch("ui.settings_dialog.threading.Thread", _SyncThread):
            dialog._on_save()

        # Memória imediatamente limpa (sem merge preservando o valor antigo).
        self.assertEqual(config.get("gemini_api_key"), "")
        self.assertEqual(config.get("groq_api_key"), "")
        self.assertEqual(config.get("deepgram_api_key"), "")
        self.assertEqual(config.get("spotify")["client_id"], "")
        self.assertEqual(config.get("spotify")["client_secret"], "")

        # Disco realmente limpo.
        on_disk = json.loads(Path(config.config_path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["gemini_api_key"], "")
        self.assertEqual(on_disk["groq_api_key"], "")
        self.assertEqual(on_disk["deepgram_api_key"], "")
        self.assertEqual(on_disk["spotify"]["client_id"], "")
        self.assertEqual(on_disk["spotify"]["client_secret"], "")
        dialog.close()

    def test_clear_all_keys_button_clears_fields_and_config(self):
        config = self._make_config(
            gemini_api_key="g",
            groq_api_key="kr",
            deepgram_api_key="d",
            spotify={"client_id": "cid", "client_secret": "sec", "redirect_uri": "http://127.0.0.1:8888/callback"},
        )
        dialog = self._make_dialog(config)
        self.assertTrue(hasattr(dialog, "btn_clear_keys"))
        with (
            patch("PySide6.QtWidgets.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes),
            patch("ui.settings_dialog.threading.Thread", _SyncThread),
        ):
            dialog.btn_clear_keys.click()

        self.assertEqual(dialog.edt_gemini.text(), "")
        self.assertEqual(config.get("gemini_api_key"), "")
        self.assertEqual(config.get("groq_api_key"), "")
        self.assertEqual(config.get("deepgram_api_key"), "")
        self.assertEqual(config.get("spotify")["client_id"], "")
        on_disk = json.loads(Path(config.config_path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["gemini_api_key"], "")
        dialog.close()

    def test_clear_all_keys_button_aborts_on_no(self):
        config = self._make_config(gemini_api_key="keep-me")
        dialog = self._make_dialog(config)
        with patch("PySide6.QtWidgets.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
            dialog.btn_clear_keys.click()
        self.assertEqual(dialog.edt_gemini.text(), "keep-me")
        self.assertEqual(config.get("gemini_api_key"), "keep-me")
        dialog.close()

    def test_sync_api_keys_to_environment_sets_and_removes(self):
        controller = SimpleNamespace(
            config=self._KeyConfig(
                {"gemini_api_key": "g-key", "groq_api_key": "", "deepgram_api_key": "d-key"}
            )
        )
        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "stale", "GROQ_API_KEY": "stale", "DEEPGRAM_API_KEY": "stale"},
        ):
            BackseatController._sync_api_keys_to_environment(controller)
            self.assertEqual(os.environ["GEMINI_API_KEY"], "g-key")
            self.assertNotIn("GROQ_API_KEY", os.environ)
            self.assertEqual(os.environ["DEEPGRAM_API_KEY"], "d-key")

    def test_brain_reload_drops_client_when_key_cleared(self):
        values = {
            "gemini_api_key": "old-key",
            "gemini_model": "gemini-3.5-flash-lite",
            "gemini_fallback_models": [],
        }
        brain = object.__new__(GeminiBrain)
        brain.config = self._KeyConfig(values)
        brain.tools_registry = SimpleNamespace(get_tools=lambda: [])
        brain._lock = threading.Lock()
        brain._client = object()
        brain._model = "gemini-3.5-flash-lite"
        brain._fallback_models = []
        brain._history = []
        brain._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}

        values["gemini_api_key"] = ""
        brain.reload()
        self.assertIsNone(brain._client)

    def test_stt_router_reload_drops_cleared_keys_immediately(self):
        values = {"groq_api_key": "gk", "deepgram_api_key": "dk"}
        router = STTRouter(self._KeyConfig(values))
        self.assertTrue(router.groq.is_configured())
        self.assertTrue(router.deepgram.is_configured())

        values["groq_api_key"] = ""
        values["deepgram_api_key"] = ""
        router.reload()
        self.assertFalse(router.groq.is_configured())
        self.assertFalse(router.deepgram.is_configured())

    def test_config_clear_api_keys_method_clears_all(self):
        config = self._make_config(
            gemini_api_key="g",
            groq_api_key="kr",
            deepgram_api_key="d",
            spotify={"client_id": "cid", "client_secret": "sec", "redirect_uri": "http://127.0.0.1:8888/callback"},
        )
        config.clear_api_keys()
        self.assertEqual(config.get("gemini_api_key"), "")
        self.assertEqual(config.get("groq_api_key"), "")
        self.assertEqual(config.get("deepgram_api_key"), "")
        self.assertEqual(config.get("spotify")["client_id"], "")
        self.assertEqual(config.get("spotify")["client_secret"], "")
        # redirect_uri e demais campos não-sensíveis são preservados.
        self.assertEqual(config.get("spotify")["redirect_uri"], "http://127.0.0.1:8888/callback")


class PackagingPathTests(unittest.TestCase):
    """Caminhos de recursos e config compatíveis com dev e PyInstaller."""

    def test_resource_path_dev_points_to_project_root(self):
        path = resource_path("assets/backseat-icon.png")
        self.assertTrue(os.path.isfile(path))
        self.assertNotIn("_MEIPASS", path)

    def test_resource_path_prefers_meipass_when_frozen(self):
        with patch.object(sys, "_MEIPASS", "/tmp/_frozen_bundle", create=True):
            self.assertEqual(
                resource_path("models/openwakeword/hey_jarvis_v0.1.onnx"),
                os.path.join("/tmp/_frozen_bundle", "models/openwakeword/hey_jarvis_v0.1.onnx"),
            )

    def test_config_dir_dev_is_project_root(self):
        self.assertEqual(get_config_dir(), str(Path(__file__).resolve().parent.parent))

    def test_persistent_config_path_dev_ends_with_config_json(self):
        path = get_persistent_config_path()
        self.assertTrue(path.endswith(os.sep + "config.json"))
        self.assertNotIn("_MEIPASS", path)

    def test_config_dir_frozen_linux_never_uses_meipass(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "platform", "linux"),
            patch.object(sys, "_MEIPASS", "/tmp/_frozen_bundle", create=True),
        ):
            result = get_config_dir()
        self.assertEqual(result, str(Path.home() / ".config" / "backseatai"))
        self.assertNotIn("_MEIPASS", result)

    def test_config_dir_frozen_windows_always_uses_appdata_not_exec_dir(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "executable", "/opt/BackseatAI/BackseatAI"),
            patch("core.config_manager.os.access", return_value=True),
            patch.dict(os.environ, {"APPDATA": "/home/user/AppData/Roaming"}),
        ):
            result = get_config_dir()
        self.assertEqual(result, str(Path("/home/user/AppData/Roaming") / "BackseatAI"))
        self.assertNotEqual(result, "/opt/BackseatAI")
        self.assertNotIn("_MEIPASS", result)

    def test_config_dir_frozen_windows_falls_back_to_home_appdata(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "executable", "/opt/BackseatAI/BackseatAI"),
            patch.dict(os.environ, {"APPDATA": ""}),
        ):
            result = get_config_dir()
        self.assertEqual(result, str(Path.home() / "AppData" / "Roaming" / "BackseatAI"))

    def test_config_dir_frozen_windows_falls_back_to_appdata(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "executable", "/opt/readonly/BackseatAI"),
            patch("core.config_manager.os.access", return_value=False),
            patch.dict(os.environ, {"APPDATA": "/home/user/AppData/Roaming"}),
        ):
            result = get_config_dir()
        self.assertEqual(result, str(Path("/home/user/AppData/Roaming") / "BackseatAI"))

    def test_default_config_is_neutral_without_keys_or_personal_paths(self):
        dumped = json.dumps(DEFAULT_CONFIG)
        self.assertEqual(DEFAULT_CONFIG["notes_path"], "")
        self.assertEqual(DEFAULT_CONFIG["gemini_api_key"], "")
        self.assertEqual(DEFAULT_CONFIG["groq_api_key"], "")
        self.assertEqual(DEFAULT_CONFIG["deepgram_api_key"], "")
        self.assertEqual(DEFAULT_CONFIG["custom_icon_path"], "")
        self.assertEqual(DEFAULT_CONFIG["spotify"]["client_id"], "")
        self.assertEqual(DEFAULT_CONFIG["spotify"]["client_secret"], "")
        self.assertNotIn("kaizen", dumped)
        for value in DEFAULT_CONFIG.values():
            if isinstance(value, str):
                self.assertNotIn("/home/", value)
                self.assertNotIn("C:\\Users", value)

    def test_first_run_without_config_uses_neutral_defaults(self):
        missing = Path(tempfile.mkdtemp()) / "no-such-dir" / "config.json"
        self.assertFalse(missing.exists())
        config = ConfigManager(str(missing))
        self.assertEqual(config.get("gemini_api_key"), "")
        self.assertEqual(config.get("groq_api_key"), "")
        self.assertEqual(config.get("deepgram_api_key"), "")
        self.assertEqual(config.get("notes_path"), "")
        # Resolve dinamicamente sem persistir caminho absoluto no DEFAULT_CONFIG.
        self.assertEqual(config.resolve_notes_path(), default_notes_path())
        self.assertEqual(config.resolve_notes_path(), str(Path.home() / "Documents" / "BackseatAI_Notas.md"))

    def test_custom_notes_path_is_used_when_present(self):
        config = ConfigManager(os.path.join(tempfile.gettempdir(), "backseatai_notes_test.json"))
        config._config = dict(DEFAULT_CONFIG)
        config.set("notes_path", "/tmp/minhas_notas.md")
        self.assertEqual(config.resolve_notes_path(), "/tmp/minhas_notas.md")


# ---------------------------------------------------------------------------- #
# Atalhos de sites comuns + latência (VAD)
# ---------------------------------------------------------------------------- #
class CommonSiteShortcutTests(unittest.TestCase):
    """``"Abrir YouTube"`` e afins devem abrir a URL local, sem chamar o Gemini."""

    def test_open_common_sites_routes_locally(self):
        tools = FakeTools()
        opened = []
        tools.os.open_url = opened.append
        router = FastCommandRouter(tools, FakeConfig())
        cases = {
            "abrir youtube": "https://www.youtube.com",
            "abre o youtube": "https://www.youtube.com",
            "abrir google": "https://www.google.com",
            "abre o gmail": "https://mail.google.com",
            "abrir github": "https://github.com",
            "abre o whatsapp por favor": "https://web.whatsapp.com",
        }
        for utterance, expected_url in cases.items():
            with self.subTest(utterance=utterance):
                handled, response, skip_tts = router.route(utterance)
                self.assertTrue(handled)
                self.assertFalse(skip_tts)
                self.assertIn("Abrindo", response)
                self.assertEqual(opened[-1], expected_url)
                self.assertNotIn("web_search", [call[0] for call in tools.calls])

    def test_unknown_open_target_is_not_treated_as_site(self):
        tools = FakeTools()
        router = FastCommandRouter(tools, FakeConfig())
        handled, _response, _skip_tts = router.route("abrir meu projeto novo")
        self.assertFalse(handled)

    def test_open_site_still_handles_explicit_url(self):
        tools = FakeTools()
        opened = []
        tools.os.open_url = opened.append
        router = FastCommandRouter(tools, FakeConfig())
        handled, response, _skip_tts = router.route("hey jarvis abre o site https://example.com/docs")
        self.assertTrue(handled)
        self.assertEqual(response, "Abrindo https://example.com/docs.")
        self.assertEqual(opened, ["https://example.com/docs"])


class LatencyPresetTests(unittest.TestCase):
    """O silêncio do VAD foi encurtado para reduzir a latência ponta a ponta."""

    def test_vad_silence_default_is_reduced(self):
        self.assertIn("vad_silence_seconds", DEFAULT_CONFIG)
        self.assertLessEqual(DEFAULT_CONFIG["vad_silence_seconds"], 0.8)
        self.assertGreaterEqual(DEFAULT_CONFIG["vad_silence_seconds"], 0.4)

    def test_engine_allows_sub_second_silence(self):
        engine = AudioEngine(FakeConfig())
        try:
            # Default reduzido e piso liberado (antes ficava travado em 1.0s).
            self.assertLess(engine._vad_silence_seconds, 1.0)
        finally:
            engine._wake.close()


# ---------------------------------------------------------------------------- #
# Interrupção: stop-words diretas + wake word barge-in
# ---------------------------------------------------------------------------- #
class StopWordDetectorTests(unittest.TestCase):
    @staticmethod
    def _no_model_config():
        class Config:
            def get(self, key, default=None):
                return default

            def resolve_vosk_model_path(self):
                return "/caminho/inexistente"

        return Config()

    def test_grammar_lists_stop_words_and_unknown(self):
        detector = StopWordDetector(self._no_model_config())
        self.assertFalse(detector.available)  # sem modelo -> graceful
        grammar = detector._grammar()
        for word in DEFAULT_STOP_WORDS:
            self.assertIn(word, grammar)
        self.assertIn("[unk]", grammar)

    def test_unavailable_detector_never_triggers(self):
        detector = StopWordDetector(self._no_model_config())
        self.assertFalse(detector.available)
        self.assertFalse(detector.process_frame(np.zeros(512, dtype=np.int16)))

    def test_process_frame_rejects_wrong_shape(self):
        detector = StopWordDetector(self._no_model_config())
        with self.assertRaises(ValueError):
            detector.process_frame(np.zeros(256, dtype=np.int16))


class BargeInInterruptionTests(unittest.TestCase):
    def test_stop_word_interrupt_cancels_speaking_and_emits_signal(self):
        engine = AudioEngine(FakeConfig())
        try:
            class FakeStop:
                available = True

                def process_frame(self, _frame):
                    return True

                def reset(self):
                    pass

            engine._stop = FakeStop()
            engine._barge_in_enabled = True
            engine._set_state("speaking")
            engine._tts_busy.set()

            triggered = []
            engine.interrupt_requested.connect(lambda: triggered.append(True))
            with patch("audio.audio_engine.sd.stop"):
                engine._process_frame(np.zeros(FRAME_SAMPLES, dtype=np.int16))

            self.assertEqual(triggered, [True])
            self.assertEqual(engine.state, "idle")
            self.assertFalse(engine._tts_busy.is_set())
        finally:
            engine._wake.close()

    def test_no_interrupt_when_barge_in_disabled(self):
        engine = AudioEngine(FakeConfig())
        try:
            engine._barge_in_enabled = False
            engine._set_state("speaking")
            engine._tts_busy.set()
            triggered = []
            engine.interrupt_requested.connect(lambda: triggered.append(True))
            with patch("audio.audio_engine.sd.stop"):
                engine._process_frame(np.zeros(FRAME_SAMPLES, dtype=np.int16))
            self.assertEqual(triggered, [])
        finally:
            engine._wake.close()


# ---------------------------------------------------------------------------- #
# Endurecimento do STT (PT-BR travado, prompt, 16 kHz mono e guarda não-latina)
# ---------------------------------------------------------------------------- #
class SttHardeningTests(unittest.TestCase):
    @staticmethod
    def _groq_config():
        class Config:
            def get(self, key, default=None):
                return {
                    "groq_api_key": "test-key",
                    "groq_whisper_model": "whisper-large-v3-turbo",
                }.get(key, default)

            def resolve_vosk_model_path(self):
                return "/caminho/inexistente"

        return Config()

    def test_groq_sends_temperature_zero_and_pt_br_prompt(self):
        stt = GroqWhisperSTT(self._groq_config())

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": "abrir youtube"}

        with patch.object(stt._session, "post", return_value=Response()) as post:
            stt.transcribe(b"wav", fallback_offline=False)
        data = post.call_args.kwargs["data"]
        self.assertEqual(data["temperature"], "0")
        self.assertEqual(data["language"], "pt")
        self.assertIn("YouTube", data["prompt"])

    def test_deepgram_defaults_to_pt_br_language(self):
        class Config:
            def get(self, key, default=None):
                return {"deepgram_api_key": "dk"}.get(key, default)

        stt = DeepgramSTT(Config())

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"results": {"channels": [{"alternatives": [{"transcript": "abra o chrome"}]}]}}

        with patch.object(stt._session, "post", return_value=Response()) as post:
            result = stt.transcribe(b"wav")
        self.assertIn(("language", "pt-BR"), post.call_args.kwargs["params"])
        self.assertEqual(result, "abra o chrome")

    def test_deepgram_discards_non_latin_and_falls_back_to_vosk(self):
        class Config:
            def get(self, key, default=None):
                return {"deepgram_api_key": "dk"}.get(key, default)

        stt = DeepgramSTT(Config())
        stt._cleaner._transcribe_vosk = lambda _wav: "fallback-vosk"

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"results": {"channels": [{"alternatives": [{"transcript": "ما دوش"}]}]}}

        with patch.object(stt._session, "post", return_value=Response()):
            result = stt.transcribe(b"wav")
        self.assertEqual(result, "fallback-vosk")

    def test_wav_to_16k_mono_converts_48k_stereo(self):
        rate, channels, seconds = 48000, 2, 0.5
        frames = int(rate * seconds)
        t = np.arange(frames, dtype=np.float32) / rate
        tone = (np.sin(2 * np.pi * 440 * t) * 8000).astype(np.int16)
        stereo = np.repeat(tone[:, None], channels, axis=1).reshape(-1)
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(stereo.tobytes())
        pcm = GroqWhisperSTT._wav_to_16k_mono(buffer.getvalue())
        self.assertIsNotNone(pcm)
        self.assertEqual(pcm.dtype, np.int16)
        self.assertAlmostEqual(pcm.size, int(16000 * seconds), delta=200)

    def test_transcribe_vosk_handles_non_16k_input(self):
        stt = GroqWhisperSTT(self._groq_config())
        stt._vosk_model = object()  # evita carregar o modelo real

        class FakeRecognizer:
            def __init__(self, *_a, **_k):
                pass

            def AcceptWaveform(self, _data):
                return True

            def FinalResult(self):
                return json.dumps({"text": "abrir youtube"})

        rate = 44100
        pcm = np.full(rate // 2, 3000, dtype=np.int16)
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(pcm.tobytes())

        with patch("vosk.KaldiRecognizer", FakeRecognizer):
            result = stt._transcribe_vosk(buffer.getvalue())
        self.assertEqual(result, "abrir youtube")


# ---------------------------------------------------------------------------- #
# Stop-words: reação por PartialResult + Reset
# ---------------------------------------------------------------------------- #
class StopWordPartialResetTests(unittest.TestCase):
    @staticmethod
    def _detector():
        class Config:
            def get(self, key, default=None):
                return default

        detector = StopWordDetector(Config())
        detector.available = True
        return detector

    def test_partial_result_triggers_and_resets(self):
        detector = self._detector()

        class FakeRecognizer:
            def __init__(self):
                self.resets = 0

            def AcceptWaveform(self, _frame):
                return False  # parcial

            def PartialResult(self):
                return json.dumps({"partial": "pare"})

            def Result(self):
                return json.dumps({"text": ""})

            def Reset(self):
                self.resets += 1

        fake = FakeRecognizer()
        detector._recognizer = fake
        self.assertTrue(detector.process_frame(np.zeros(512, dtype=np.int16)))
        self.assertGreaterEqual(fake.resets, 1)

    def test_final_result_triggers_and_resets(self):
        detector = self._detector()

        class FakeRecognizer:
            def __init__(self):
                self.resets = 0

            def AcceptWaveform(self, _frame):
                return True

            def Result(self):
                return json.dumps({"text": "cancele"})

            def PartialResult(self):
                return json.dumps({"partial": ""})

            def Reset(self):
                self.resets += 1

        fake = FakeRecognizer()
        detector._recognizer = fake
        self.assertTrue(detector.process_frame(np.zeros(512, dtype=np.int16)))
        self.assertGreaterEqual(fake.resets, 1)

    def test_unknown_token_does_not_trigger(self):
        detector = self._detector()

        class FakeRecognizer:
            def AcceptWaveform(self, _frame):
                return False

            def PartialResult(self):
                return json.dumps({"partial": "qualquer outra coisa"})

            def Result(self):
                return json.dumps({"text": ""})

            def Reset(self):
                pass

        detector._recognizer = FakeRecognizer()
        self.assertFalse(detector.process_frame(np.zeros(512, dtype=np.int16)))


# ---------------------------------------------------------------------------- #
# TTS: tts_rate, cache em disco, frases e cancelamento no meio da fila
# ---------------------------------------------------------------------------- #
class TtsAccelerationTests(unittest.TestCase):
    def test_tts_rate_default_is_plus_15_percent(self):
        self.assertEqual(DEFAULT_CONFIG.get("tts_rate"), "+15%")

    def test_resolve_voice_applies_configured_rate(self):
        config = ConfigManager(os.path.join(tempfile.gettempdir(), "bst_tts_rate.json"))
        config._config = dict(DEFAULT_CONFIG)
        engine = AudioEngine(config)
        try:
            voice, rate, _pitch, _fallback = engine._resolve_voice("abra o youtube", None)
            self.assertEqual(rate, "+15%")
            self.assertEqual(voice, "pt-BR-AntonioNeural")
        finally:
            engine._wake.close()

    def test_split_sentences_preserves_versions_and_decimals(self):
        sentences = AudioEngine._split_sentences(
            "A versão 1.0.4 foi lançada. Custa R$ 10,50 no total."
        )
        self.assertEqual(sentences, ["A versão 1.0.4 foi lançada.", "Custa R$ 10,50 no total."])

    def test_split_sentences_breaks_long_first_clause_only(self):
        # 1ª frase longa (>110 chars) sem ".!?" é dividida na 1ª cláusula.
        long_first = (
            "Esta é uma resposta bastante longa do modelo que continua por muitos "
            "caracteres sem ponto final até aqui, e só depois termina de verdade"
        )
        self.assertGreater(len(long_first), AudioEngine._FIRST_CLAUSE_SPLIT_CHARS)
        parts = AudioEngine._split_sentences(long_first)
        self.assertEqual(len(parts), 2)
        self.assertTrue(parts[0].endswith("aqui"))
        self.assertTrue(parts[1].startswith("e só depois"))
        # Frases curtas NÃO são picotadas.
        self.assertEqual(
            AudioEngine._split_sentences("Hoje é quinta-feira, 24 de dezembro de 2026."),
            ["Hoje é quinta-feira, 24 de dezembro de 2026."],
        )
        # Vírgula decimal (R$ 10,50) e horário (12:30) não provocam quebra.
        self.assertEqual(
            AudioEngine._split_sentences("Custa R$ 10,50 e o horário é 12:30."),
            ["Custa R$ 10,50 e o horário é 12:30."],
        )

    def test_warmup_phrases_are_real_router_responses(self):
        phrases = AudioEngine._warmup_phrases()
        self.assertIn("Abrindo Youtube.", phrases)
        self.assertIn("Aplicativo 'chrome' iniciado.", phrases)
        self.assertIn("Aplicativo 'discord' iniciado.", phrases)
        self.assertIn("Volume aumentado.", phrases)
        self.assertIn("Mídia executada: play_pause.", phrases)
        self.assertIn("Travando a sessão.", phrases)
        # Nunca são comandos do usuário.
        for command in ("abrir youtube", "que horas são", "15 + 15", "que dia é hoje"):
            self.assertNotIn(command, phrases)

    def test_warmup_synthesizes_cleaned_real_responses(self):
        # O warmup DEVE limpar a frase (_clean_tts) antes de sintetizar, para que a
        # chave do cache bata com a do speak() real (ex.: "play_pause" -> "playpause").
        engine = AudioEngine(FakeConfig())
        captured: list = []
        fake_stop = MagicMock()
        fake_stop.wait.return_value = False
        fake_stop.is_set.return_value = False
        try:
            cache = Path(tempfile.mkdtemp())
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_synthesize_sentence",
                        lambda sentence, candidates, pitch, generation, is_warmup=False: (
                            captured.append(sentence) or (b"mp3", False)
                        ),
                    ):
                engine._warmup_tts_cache()
        finally:
            engine._wake.close()
        self.assertEqual(len(captured), len(engine._warmup_phrases()))
        self.assertIn("Abrindo Youtube.", captured)
        self.assertIn("Mídia executada: playpause.", captured)
        self.assertNotIn("Mídia executada: play_pause.", captured)

    def test_tts_telemetry_fields_initialized_and_lazy_loop(self):
        engine = AudioEngine(FakeConfig())
        try:
            # Sem criar loop/connector no __init__ (evita "no running event loop").
            self.assertIsNone(engine._tts_loop)
            self.assertIsNone(engine._tts_connector)
            self.assertEqual(engine._last_tts_first_chunk_ms, 0.0)
            self.assertEqual(engine._last_tts_download_ms, 0.0)
            self.assertEqual(engine._last_tts_decode_ms, 0.0)
        finally:
            engine._wake.close()

    def test_tts_cache_hit_skips_synthesis(self):
        engine = AudioEngine(FakeConfig())
        try:
            cache = Path(tempfile.mkdtemp())
            with patch.object(engine, "_tts_cache_dir", lambda: cache):
                key = engine._tts_cache_key("Abrindo YouTube.", "v", "+10%", "+0Hz")
                (cache / f"{key}.mp3").write_bytes(b"cached-mp3")
                calls = {"n": 0}

                def boom(*_a, **_k):
                    calls["n"] += 1
                    return b"fresh"

                with patch.object(engine, "_render_sentence_mp3", boom):
                    data, hit = engine._synthesize_sentence(
                        "Abrindo YouTube.", [("v", "+10%")], "+0Hz", engine._tts_generation
                    )
            self.assertTrue(hit)
            self.assertEqual(data, b"cached-mp3")
            self.assertEqual(calls["n"], 0)
        finally:
            engine._wake.close()

    def test_tts_persistent_loop_reuses_ipv4_connector(self):
        engine = AudioEngine(FakeConfig())
        created: list = []

        class _FakeCommunicate:
            def __init__(self, text, voice=None, rate=None, pitch=None, connector=None, **_kw):
                self.connector = connector
                created.append(self)

            async def stream(self):
                yield {"type": "audio", "data": b"\x00\x01\x02"}

        try:
            with patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate):
                gen = engine._tts_generation
                a = engine._render_sentence_mp3(
                    "Frase A.", [("pt-BR-AntonioNeural", "+0%")], "+0Hz", gen)
                b = engine._render_sentence_mp3(
                    "Frase B.", [("pt-BR-AntonioNeural", "+0%")], "+0Hz", gen)
            self.assertEqual(a, b"\x00\x01\x02")
            self.assertEqual(b, b"\x00\x01\x02")
            # 2 sínteses seguidas NÃO recriam o connector (nada de "Connector is closed").
            self.assertEqual(len(created), 2)
            self.assertIs(created[0].connector, created[1].connector)
            self.assertIsNotNone(engine._tts_loop)
            self.assertFalse(engine._tts_connector.closed)
            # IPv4 forçado no connector (evita a penalidade de tentar IPv6 antes).
            self.assertEqual(engine._tts_connector._family, socket.AF_INET)
            # Telemetria de 1º chunk preenchida (tempo interno real).
            self.assertGreaterEqual(engine._last_tts_first_chunk_ms, 0.0)
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()

    def test_tts_connector_uses_force_close(self):
        import asyncio

        engine = AudioEngine(FakeConfig())
        try:
            loop = engine._ensure_tts_loop()

            async def _get():
                return engine._get_tts_connector()

            connector = asyncio.run_coroutine_threadsafe(_get(), loop).result(timeout=5.0)
            # force_close elimina o socket ocioso que somava 4-6s no first_chunk.
            self.assertTrue(connector.force_close)
            self.assertEqual(connector._family, socket.AF_INET)
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()

    def test_build_tts_communicate_passes_short_timeouts(self):
        captured = {}

        class _FakeCommunicate:
            def __init__(self, text, **kwargs):
                captured["text"] = text
                captured.update(kwargs)

        with patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate):
            AudioEngine._build_tts_communicate(
                "Frase.", "pt-BR-AntonioNeural", "+10%", "+0Hz", None
            )
        self.assertEqual(captured["connect_timeout"], 4)
        self.assertEqual(captured["receive_timeout"], 10)
        # Retry interno do edge-tts desligado: o retry real é o laço externo
        # (visível em telemetria e com reset do connector).
        self.assertEqual(captured["max_retries"], 0)
        self.assertEqual(captured["retry_delay"], 0.25)

    def test_build_tts_communicate_falls_back_for_legacy_fake(self):
        class _LegacyCommunicate:
            def __init__(self, text, voice=None, rate=None, pitch=None, connector=None):
                self.text = text

        with patch("audio.audio_engine.edge_tts.Communicate", _LegacyCommunicate):
            obj = AudioEngine._build_tts_communicate("Frase.", "v", "+0%", "+0Hz", None)
        self.assertIsInstance(obj, _LegacyCommunicate)

    def test_render_sentence_mp3_resets_connector_and_retries_same_voice(self):
        engine = AudioEngine(FakeConfig())
        calls: list = []
        resets: list = []

        class ConnectionClosedBeforeAudio(Exception):
            pass

        class _FakeCommunicate:
            def __init__(self, text, voice=None, rate=None, pitch=None, connector=None, **_kw):
                self.voice = voice
                calls.append(voice)

            async def stream(self):
                if len(calls) == 1:
                    raise ConnectionClosedBeforeAudio("The service closed the connection")
                yield {"type": "audio", "data": b"mp3-bytes"}

        try:
            with patch.object(
                engine, "_reset_tts_connector_async", lambda: resets.append(1)
            ), patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate):
                result = engine._render_sentence_mp3(
                    "Frase.",
                    [("pt-BR-AntonioNeural", "+10%"), ("pt-BR-FallbackNeural", "+10%")],
                    "+0Hz",
                    engine._tts_generation,
                )
            self.assertEqual(result, b"mp3-bytes")
            # 1 retry na MESMA voz (não cai para o fallback) + reset do connector.
            self.assertEqual(calls, ["pt-BR-AntonioNeural", "pt-BR-AntonioNeural"])
            self.assertEqual(resets, [1])
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()

    def test_warmup_phrases_include_power_controller_static_responses(self):
        phrases = AudioEngine._warmup_phrases()
        for expected in (
            "Tem certeza de que deseja desligar o computador?",
            "Tem certeza de que deseja reiniciar o computador?",
            "Confirmado. Fechando aplicativos e desligando o computador.",
            "Confirmado. Fechando aplicativos e reiniciando o computador.",
            "Certo, desligamento cancelado.",
            "Certo, reinício cancelado.",
            "Não recebi uma resposta a tempo. Comando cancelado por segurança.",
            "Não entendi uma confirmação clara. Comando cancelado por segurança.",
        ):
            self.assertIn(expected, phrases)
        # As 10 durações mais comuns de energia agora são pré-sintetizadas.
        for verb in ("desligar", "reiniciar"):
            self.assertIn(f"Tem certeza de que deseja {verb} o computador em 1 minuto?", phrases)
            for minutes in (5, 10, 15, 30):
                self.assertIn(
                    f"Tem certeza de que deseja {verb} o computador em {minutes} minutos?",
                    phrases,
                )
        # Durações fora do conjunto comum continuam dinâmicas (miss de cache).
        self.assertFalse(any("em 45 minutos" in phrase for phrase in phrases))
        self.assertFalse(any("em 2 horas" in phrase for phrase in phrases))

    def test_warmup_pauses_while_tts_busy_and_never_synthesizes_in_parallel(self):
        engine = AudioEngine(FakeConfig())
        calls: list = []
        fake_stop = MagicMock()
        # wait(): 2x False (busy) e depois True (para o warmup).
        fake_stop.wait.side_effect = [False, False, True]
        fake_stop.is_set.return_value = False
        try:
            engine._tts_busy.set()
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch.object(
                        engine,
                        "_synthesize_sentence",
                        lambda *a, **k: calls.append(a) or (b"x", False),
                    ):
                engine._warmup_tts_cache()
        finally:
            engine._tts_busy.clear()
            engine._wake.close()
        self.assertEqual(calls, [])

    def test_tts_loop_shutdown_is_clean(self):
        engine = AudioEngine(FakeConfig())
        try:
            loop = engine._ensure_tts_loop()
            thread = engine._tts_loop_thread
            self.assertTrue(loop.is_running())
            self.assertTrue(thread.is_alive())
            engine._shutdown_tts_loop()
            self.assertIsNone(engine._tts_loop)
            self.assertIsNone(engine._tts_loop_thread)
            self.assertIsNone(engine._tts_connector)
            self.assertFalse(thread.is_alive())
        finally:
            engine._wake.close()

    def test_engine_stop_terminates_tts_loop_without_hanging(self):
        engine = AudioEngine(FakeConfig())
        stopped = False
        try:
            loop = engine._ensure_tts_loop()
            thread = engine._tts_loop_thread
            self.assertTrue(loop.is_running())
            engine.stop()  # encerra captura + warmup + loop TTS sem travar
            stopped = True
            self.assertIsNone(engine._tts_loop)
            self.assertIsNone(engine._tts_connector)
            self.assertFalse(thread.is_alive())
        finally:
            if not stopped:
                engine._wake.close()

    def test_warmup_skips_items_already_cached(self):
        engine = AudioEngine(FakeConfig())
        fake_stop = MagicMock()
        fake_stop.wait.return_value = False
        fake_stop.is_set.return_value = False
        calls: list = []
        try:
            cache = Path(tempfile.mkdtemp())
            # Pré-popula o cache de TODAS as frases de warmup.
            for phrase in engine._warmup_phrases():
                clean = engine._clean_tts(phrase)
                voice, rate, pitch, _fb = engine._resolve_voice(clean, None)
                key = engine._tts_cache_key(clean, voice, rate, pitch)
                (cache / f"{key}.mp3").write_bytes(b"cached")
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(engine, "_synthesize_sentence",
                                 lambda *a, **k: calls.append(a) or (b"x", False)), \
                    patch.object(engine, "_render_sentence_mp3",
                                 side_effect=AssertionError("rede não deveria ser tocada")):
                engine._warmup_tts_cache()
        finally:
            engine._wake.close()
        # Nenhuma frase precisou ser sintetizada: todas já estavam em cache.
        self.assertEqual(calls, [])

    def test_warmup_responses_match_real_router_output(self):
        warmup = AudioEngine._warmup_phrases()
        # (a) Resposta produzida pelo próprio FastCommandRouter (atalho de site).
        router_tools = SimpleNamespace(
            os=SimpleNamespace(open_url=lambda _url: None),
            execute=lambda name, **kwargs: "ok",
        )
        router = FastCommandRouter(router_tools, FakeConfig())
        ok, response, _tts = router.route("abrir youtube")
        self.assertTrue(ok)
        self.assertIn(response, warmup)  # "Abrindo Youtube."

        # (b) Respostas reais do ToolsRegistry (áudio/mídia/mic/energia).
        class _FakeOS:
            def set_system_volume(self, action, level=-1):
                pass

            def media_action(self, action):
                pass

            def toggle_mic_mute(self, mode="toggle"):
                pass

            def power_action(self, action, delay=0):
                pass

        registry = ToolsRegistry(FakeConfig(), _FakeOS(), None, None)
        for produced in (
            registry.control_system_audio("up"),
            registry.control_system_audio("down"),
            registry.control_system_audio("mute"),
            registry.control_system_audio("unmute"),
            registry.toggle_microphone_mute("mute"),
            registry.toggle_microphone_mute("unmute"),
            registry.system_power_action("lock"),
            registry.control_media("play_pause"),
        ):
            self.assertIn(produced, warmup)

    def test_tts_miss_log_has_granular_timings(self):
        engine = AudioEngine(FakeConfig())
        try:
            with patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch.object(engine, "_render_sentence_mp3", lambda *_a, **_k: b"mp3"), \
                    patch.object(engine, "_decode_tts_bytes",
                                 lambda _b: (np.zeros(240, dtype=np.int16), 24000)), \
                    patch("audio.audio_engine.sd.play"), \
                    patch("audio.audio_engine.sd.get_stream", return_value=None), \
                    patch("audio.audio_engine.sd.stop"), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                generation = engine._tts_generation + 1
                engine._tts_generation = generation
                engine._tts_busy.set()
                engine._tts_thread("Uma frase curta.", False, generation, None)
            log = out.getvalue()
        finally:
            engine._wake.close()
        self.assertIn("[TTS] ttfa=", log)
        self.assertIn("first_chunk=", log)
        self.assertIn("download=", log)
        self.assertIn("decode=", log)
        self.assertIn("cache=miss", log)

    def test_tts_pipeline_cancels_between_sentences(self):
        engine = AudioEngine(FakeConfig())
        try:
            played = []

            def fake_play(_samples, _rate, blocking=False):
                played.append(True)
                engine.cancel_tts()

            with patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch.object(engine, "_render_sentence_mp3", lambda *_a, **_k: b"mp3"), \
                    patch.object(engine, "_decode_tts_bytes", lambda _b: (np.zeros(240, dtype=np.int16), 24000)), \
                    patch("audio.audio_engine.sd.play", side_effect=fake_play), \
                    patch("audio.audio_engine.sd.get_stream", return_value=None), \
                    patch("audio.audio_engine.sd.stop"):
                generation = engine._tts_generation + 1
                engine._tts_generation = generation
                engine._tts_busy.set()
                engine._tts_thread("Primeira frase. Segunda frase.", False, generation, None)
            self.assertEqual(len(played), 1)
        finally:
            engine._wake.close()

    def test_normalize_rate_fallback_for_invalid_values(self):
        self.assertEqual(AudioEngine._normalize_rate(None), "+10%")
        self.assertEqual(AudioEngine._normalize_rate(""), "+10%")
        self.assertEqual(AudioEngine._normalize_rate("None"), "+10%")
        self.assertEqual(AudioEngine._normalize_rate(0), "+10%")
        self.assertEqual(AudioEngine._normalize_rate("+15%"), "+15%")
        self.assertEqual(AudioEngine._normalize_rate("-8%"), "-8%")

    def test_decode_tts_bytes_from_memory(self):
        # Um áudio em memória é decodificado sem arquivo temporário (fix Windows).
        rate = 24000
        t = np.arange(rate // 4, dtype=np.float32) / rate
        tone = (np.sin(2 * np.pi * 440 * t) * 8000).astype(np.int16)
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(tone.tobytes())
        samples, sample_rate = AudioEngine._decode_tts_bytes(buffer.getvalue())
        self.assertEqual(samples.dtype, np.int16)
        self.assertGreater(samples.size, 0)
        self.assertGreater(sample_rate, 0)

    def test_tts_failure_resets_state_to_idle(self):
        engine = AudioEngine(FakeConfig())
        try:
            with patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch.object(engine, "_render_sentence_mp3", lambda *_a, **_k: None), \
                    patch("audio.audio_engine.sd.stop"):
                generation = engine._tts_generation + 1
                engine._tts_generation = generation
                engine._tts_busy.set()
                engine._set_state("speaking")
                engine._tts_thread("Uma frase.", False, generation, None)
            # Mesmo com falha total de síntese, a UI volta a ocioso (pontos cinza).
            self.assertEqual(engine.state, "idle")
            self.assertFalse(engine._tts_busy.is_set())
        finally:
            engine._wake.close()

    def test_wait_playback_exits_promptly_on_interrupt(self):
        engine = AudioEngine(FakeConfig())
        try:
            generation = engine._tts_generation
            active_stream = SimpleNamespace(active=True)
            # Simula a stop-word chegando no meio da frase (muda a geração).
            interrupt = threading.Timer(0.05, engine.cancel_tts)
            interrupt.start()
            start = time.perf_counter()
            with patch("audio.audio_engine.sd.get_stream", return_value=active_stream), \
                    patch("audio.audio_engine.sd.stop"):
                engine._wait_playback(generation)
            elapsed = time.perf_counter() - start
            interrupt.cancel()
            # Sem o cancelamento o loop seria infinito (stream sempre ativo);
            # a saída rápida prova o corte por geração a cada ~30 ms.
            self.assertLess(elapsed, 0.5)
        finally:
            engine._wake.close()


# ---------------------------------------------------------------------------- #
    # -- concorrência / circuit breaker / cache (v1.5.1) -------------------- #
    def test_tts_candidates_order_dedup_and_breaker_filter(self):
        engine = AudioEngine(FakeConfig())
        try:
            active, skipped = engine._tts_candidates(
                "pt-BR-AntonioNeural", "+15%", "pt-BR-FranciscaNeural"
            )
            self.assertEqual(
                active,
                [
                    ("pt-BR-AntonioNeural", "+15%"),
                    ("pt-BR-FranciscaNeural", "+15%"),
                    ("pt-BR-AntonioNeural", "+0%"),
                ],
            )
            self.assertEqual(skipped, [])
            # +0% não gera candidato duplicado.
            active0, _ = engine._tts_candidates(
                "pt-BR-AntonioNeural", "+0%", "pt-BR-FranciscaNeural"
            )
            self.assertEqual(
                active0,
                [("pt-BR-AntonioNeural", "+0%"), ("pt-BR-FranciscaNeural", "+0%")],
            )
            # fallback == voz principal não duplica.
            same, _ = engine._tts_candidates(
                "pt-BR-FranciscaNeural", "+0%", "pt-BR-FranciscaNeural"
            )
            self.assertEqual(same, [("pt-BR-FranciscaNeural", "+0%")])
            # Par em cooldown é pulado; restantes mantêm a ordem.
            with engine._tts_breaker_lock:
                engine._tts_breaker_until[("pt-BR-AntonioNeural", "+15%")] = (
                    time.monotonic() + 60.0
                )
            active2, skipped2 = engine._tts_candidates(
                "pt-BR-AntonioNeural", "+15%", "pt-BR-FranciscaNeural"
            )
            self.assertEqual(
                active2,
                [("pt-BR-FranciscaNeural", "+15%"), ("pt-BR-AntonioNeural", "+0%")],
            )
            self.assertEqual(skipped2, [("pt-BR-AntonioNeural", "+15%")])
            self.assertTrue(engine._is_tts_candidate_cooling("pt-BR-AntonioNeural", "+15%"))
            # TODOS em cooldown -> devolve a ordem original (nunca zero candidatos).
            with engine._tts_breaker_lock:
                engine._tts_breaker_until[("pt-BR-FranciscaNeural", "+15%")] = (
                    time.monotonic() + 60.0
                )
                engine._tts_breaker_until[("pt-BR-AntonioNeural", "+0%")] = (
                    time.monotonic() + 60.0
                )
            active3, skipped3 = engine._tts_candidates(
                "pt-BR-AntonioNeural", "+15%", "pt-BR-FranciscaNeural"
            )
            self.assertEqual(len(active3), 3)
            self.assertEqual(skipped3, [])
        finally:
            engine._wake.close()

    def test_circuit_breaker_opens_after_two_failures_and_skips_candidate(self):
        engine = AudioEngine(FakeConfig())
        calls: list = []

        class ConnectionClosedBeforeAudio(Exception):
            pass

        class _FakeCommunicate:
            def __init__(self, text, voice=None, rate=None, pitch=None, connector=None, **_kw):
                self.voice = voice
                calls.append(voice)

            async def stream(self):
                if self.voice == "pt-BR-AntonioNeural":
                    raise ConnectionClosedBeforeAudio("close code 1006")
                yield {"type": "audio", "data": b"mp3-fallback"}

        try:
            with patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate), \
                    patch.object(engine, "_reset_tts_connector_async", lambda: None):
                candidates, _ = engine._tts_candidates(
                    "pt-BR-AntonioNeural", "+15%", "pt-BR-FranciscaNeural"
                )
                result = engine._render_sentence_mp3(
                    "Certo, desligamento cancelado.",
                    candidates, "+0Hz", engine._tts_generation,
                )
                self.assertEqual(result, b"mp3-fallback")
                # 2 tentativas no candidato 1 + 1 no vencedor = 3 chamadas.
                self.assertEqual(
                    calls,
                    ["pt-BR-AntonioNeural", "pt-BR-AntonioNeural", "pt-BR-FranciscaNeural"],
                )
                self.assertTrue(engine._is_tts_candidate_cooling("pt-BR-AntonioNeural", "+15%"))
                self.assertEqual(
                    getattr(engine._tts_render_tls, "winner", None),
                    ("pt-BR-FranciscaNeural", "+15%"),
                )
                # Próxima fala: candidato em cooldown é PULADO (não queima retry).
                calls.clear()
                candidates2, skipped2 = engine._tts_candidates(
                    "pt-BR-AntonioNeural", "+15%", "pt-BR-FranciscaNeural"
                )
                self.assertEqual(skipped2, [("pt-BR-AntonioNeural", "+15%")])
                result2 = engine._render_sentence_mp3(
                    "Outra frase.", candidates2, "+0Hz", engine._tts_generation
                )
                self.assertEqual(result2, b"mp3-fallback")
                self.assertEqual(calls, ["pt-BR-FranciscaNeural"])
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()
    def test_circuit_breaker_success_clears_failures_and_recovers(self):
        engine = AudioEngine(FakeConfig())

        class ConnectionClosedBeforeAudio(Exception):
            pass

        try:
            pair = ("pt-BR-AntonioNeural", "+15%")
            engine._note_tts_candidate_failure(pair[0], pair[1], ConnectionClosedBeforeAudio("x"))
            self.assertFalse(engine._is_tts_candidate_cooling(*pair))
            engine._note_tts_candidate_success(pair[0], pair[1])
            engine._note_tts_candidate_failure(pair[0], pair[1], ConnectionClosedBeforeAudio("x"))
            # 1 falha + sucesso + 1 falha NÃO abre o breaker.
            self.assertFalse(engine._is_tts_candidate_cooling(*pair))
            # Erro que não é ConnectionClosedBeforeAudio nunca conta.
            engine._note_tts_candidate_failure(pair[0], pair[1], TimeoutError("t"))
            self.assertFalse(engine._is_tts_candidate_cooling(*pair))
            # Cooldown vencido devolve o par à frente da lista.
            with engine._tts_breaker_lock:
                engine._tts_breaker_until[pair] = time.monotonic() - 1.0
            active, skipped = engine._tts_candidates(pair[0], pair[1], "pt-BR-FranciscaNeural")
            self.assertEqual(active[0], pair)
            self.assertEqual(skipped, [])
        finally:
            engine._wake.close()

    def test_connector_reset_does_not_close_in_use_connector(self):
        import asyncio

        engine = AudioEngine(FakeConfig())
        try:
            loop = engine._ensure_tts_loop()

            async def _acquire():
                return engine._acquire_tts_connector()

            held = asyncio.run_coroutine_threadsafe(_acquire(), loop).result(timeout=5.0)
            # Com refcount > 0 o reset apenas APOSENTA (não fecha o transporte).
            engine._reset_tts_connector_async()
            self.assertFalse(held.closed)
            fresh = asyncio.run_coroutine_threadsafe(_acquire(), loop).result(timeout=5.0)
            self.assertIsNot(fresh, held)
            self.assertFalse(fresh.closed)

            async def _release_two():
                await engine._release_tts_connector(fresh)
                await engine._release_tts_connector(held)

            asyncio.run_coroutine_threadsafe(_release_two(), loop).result(timeout=5.0)
            # O último release do connector aposentado fecha de fato.
            self.assertTrue(held.closed)
            self.assertFalse(fresh.closed)
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()



    def test_cache_hit_does_not_touch_synth_lock(self):
        engine = AudioEngine(FakeConfig())
        try:
            cache = Path(tempfile.mkdtemp())
            key = engine._tts_cache_key("Frase.", "pt-BR-AntonioNeural", "+15%", "+0Hz")
            (cache / f"{key}.mp3").write_bytes(b"cached-mp3")
            # Com o lock de síntese preso por outra thread, o cache hit (< 30 ms)
            # precisa devolver na hora — prova que NÃO toca em _tts_synth_lock.
            self.assertTrue(engine._tts_synth_lock.acquire(blocking=False))
            start = time.perf_counter()
            with patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_render_sentence_mp3",
                        side_effect=AssertionError("não deveria sintetizar"),
                    ):
                data, hit = engine._synthesize_sentence(
                    "Frase.", [("pt-BR-AntonioNeural", "+15%")], "+0Hz",
                    engine._tts_generation,
                )
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            self.assertTrue(hit)
            self.assertEqual(data, b"cached-mp3")
            self.assertLess(elapsed_ms, 30.0)
        finally:
            engine._tts_synth_lock.release()
            engine._wake.close()

    def test_fallback_audio_is_not_cached_under_primary_key(self):
        engine = AudioEngine(FakeConfig())
        try:
            cache = Path(tempfile.mkdtemp())
            primary_key = engine._tts_cache_key(
                "Certo, desligamento cancelado.", "pt-BR-AntonioNeural", "+15%", "+0Hz"
            )
            fallback_key = engine._tts_cache_key(
                "Certo, desligamento cancelado.", "pt-BR-FranciscaNeural", "+15%", "+0Hz"
            )

            def _fake_render(sentence, candidates, pitch, generation, is_warmup=False):
                engine._tts_render_tls.winner = candidates[1]
                return b"mp3-fallback"

            with patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(engine, "_render_sentence_mp3", _fake_render):
                mp3, hit = engine._synthesize_sentence(
                    "Certo, desligamento cancelado.",
                    [("pt-BR-AntonioNeural", "+15%"), ("pt-BR-FranciscaNeural", "+15%")],
                    "+0Hz",
                    engine._tts_generation,
                )
            self.assertEqual(mp3, b"mp3-fallback")
            self.assertFalse(hit)
            # Sem veneno: a chave da voz primária NÃO recebe o áudio da fallback.
            self.assertFalse((cache / f"{primary_key}.mp3").exists())
            self.assertTrue((cache / f"{fallback_key}.mp3").is_file())
        finally:
            engine._wake.close()

    def test_warmup_synthesis_skips_when_busy_after_lock_and_when_lock_busy(self):
        engine = AudioEngine(FakeConfig())
        render_calls: list = []
        try:
            cache = Path(tempfile.mkdtemp())
            candidates = [("pt-BR-AntonioNeural", "+15%")]
            with patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_render_sentence_mp3",
                        lambda *a, **k: render_calls.append(a) or b"mp3",
                    ):
                # (1) Lock livre, mas o busy subiu DEPOIS do gate do warmup:
                # o duplo check dentro do lock impede a síntese paralela.
                engine._tts_busy.set()
                self.assertIsNone(
                    engine._synthesize_sentence(
                        "Frase.", candidates, "+0Hz", engine._tts_generation, is_warmup=True
                    )
                )
                engine._tts_busy.clear()
                # (2) Lock ocupado pelo live: warmup desiste sem esperar.
                self.assertTrue(engine._tts_synth_lock.acquire(blocking=False))
                try:
                    self.assertIsNone(
                        engine._synthesize_sentence(
                            "Frase.", candidates, "+0Hz", engine._tts_generation, is_warmup=True
                        )
                    )
                finally:
                    engine._tts_synth_lock.release()
            self.assertEqual(render_calls, [])
            self.assertFalse(engine._tts_synth_lock.locked())
        finally:
            engine._tts_busy.clear()
            engine._wake.close()


    def test_cancelled_warmup_future_is_silent_and_has_no_side_effects(self):
        engine = AudioEngine(FakeConfig())
        resets: list = []

        class _FakeCommunicate:
            def __init__(self, text, voice=None, rate=None, pitch=None, connector=None, **_kw):
                pass

            async def stream(self):
                import asyncio

                await asyncio.sleep(5)
                yield {"type": "audio", "data": b"late"}

        try:
            with patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate), \
                    patch.object(
                        engine, "_reset_tts_connector_async", lambda: resets.append(1)
                    ), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                timer = threading.Timer(0.05, engine._cancel_warmup_future)
                timer.start()
                result = engine._render_sentence_mp3(
                    "Frase.", [("pt-BR-AntonioNeural", "+15%")], "+0Hz",
                    engine._tts_generation, is_warmup=True,
                )
                timer.cancel()
            self.assertIsNone(result)
            # Cancelamento do live/stop: sem log de falha, sem reset, sem breaker.
            self.assertEqual(resets, [])
            self.assertNotIn("[Audio] TTS falhou", out.getvalue())
            self.assertEqual(engine._tts_breaker_fails, {})
            self.assertFalse(engine._is_tts_candidate_cooling("pt-BR-AntonioNeural", "+15%"))
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()

    def test_speak_and_cancel_cancel_inflight_warmup_without_synth_lock(self):
        engine = AudioEngine(FakeConfig())

        class _FakeFuture:
            def __init__(self):
                self.cancelled = False

            def cancel(self):
                self.cancelled = True
                return True

        fake_future = _FakeFuture()
        try:
            engine._set_warmup_future(fake_future)
            with patch("audio.audio_engine.sd.stop"), \
                    patch.object(engine, "_tts_thread", lambda *a, **k: None):
                engine.speak("Olá.", open_follow_up=False)
            self.assertTrue(fake_future.cancelled)
            self.assertIsNone(engine._tts_warmup_future)
            # cancel_tts NÃO espera o _tts_synth_lock (barge-in instantâneo).
            self.assertTrue(engine._tts_synth_lock.acquire(blocking=False))
            try:
                second = _FakeFuture()
                engine._set_warmup_future(second)
                start = time.perf_counter()
                with patch("audio.audio_engine.sd.stop"):
                    engine.cancel_tts()
                elapsed = time.perf_counter() - start
                self.assertTrue(second.cancelled)
                self.assertLess(elapsed, 0.2)
            finally:
                engine._tts_synth_lock.release()
        finally:
            engine._tts_busy.clear()
            engine._wake.close()


    def test_warmup_pauses_when_primary_in_breaker_cooldown(self):
        engine = AudioEngine(FakeConfig())
        fake_stop = MagicMock()
        fake_stop.wait.return_value = False
        fake_stop.is_set.return_value = False
        calls: list = []
        try:
            cache = Path(tempfile.mkdtemp())
            # FakeConfig não define tts_rate -> preset male_natural (+0%).
            with engine._tts_breaker_lock:
                engine._tts_breaker_until[("pt-BR-AntonioNeural", "+0%")] = (
                    time.monotonic() + 180.0
                )
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_synthesize_sentence",
                        lambda *a, **k: calls.append(a) or (b"mp3", False),
                    ), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                engine._warmup_tts_cache()
            # NÃO aquece 47 frases com a voz de fallback quando a primária caiu.
            self.assertEqual(calls, [])
            self.assertIn("cooldown do circuit breaker", out.getvalue())
        finally:
            engine._wake.close()

    def test_warmup_stops_after_consecutive_connection_failures(self):
        engine = AudioEngine(FakeConfig())
        fake_stop = MagicMock()
        fake_stop.wait.return_value = False
        fake_stop.is_set.return_value = False
        calls: list = []
        try:
            cache = Path(tempfile.mkdtemp())
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_synthesize_sentence",
                        lambda *a, **k: calls.append(a) or None,
                    ), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                engine._warmup_tts_cache()
            # 2 falhas consecutivas interrompem a rodada (não 47 tentativas).
            self.assertEqual(len(calls), AudioEngine._TTS_WARMUP_MAX_CONSECUTIVE_FAILURES)
            self.assertIn("Warmup pausado após falhas consecutivas", out.getvalue())
        finally:
            engine._wake.close()

    def test_warmup_cadence_uses_restart_delay_hot_gap_and_batch_pause(self):
        engine = AudioEngine(FakeConfig())
        waits: list = []
        fake_stop = MagicMock()
        fake_stop.wait.side_effect = lambda delay, *a, **k: waits.append(delay) or False
        fake_stop.is_set.return_value = False
        try:
            cache = Path(tempfile.mkdtemp())
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_synthesize_sentence", lambda *a, **k: (b"mp3", False)
                    ):
                engine._warmup_tts_cache(restart=True)
        finally:
            engine._wake.close()
        # 1ª espera = atraso de reinício pós-invalidação.
        self.assertAlmostEqual(
            waits[0], AudioEngine._TTS_WARMUP_RESTART_DELAY_SECONDS, places=3
        )
        self.assertEqual(len(waits), 1 + len(engine._warmup_phrases()))
        self.assertIn(AudioEngine._TTS_WARMUP_HOT_GAP_SECONDS, waits)
        self.assertIn(AudioEngine._TTS_WARMUP_GAP_SECONDS, waits)
        self.assertIn(AudioEngine._TTS_WARMUP_BATCH_PAUSE_SECONDS, waits)


    def test_invalidate_clears_breaker_and_starts_single_restart_warmup(self):
        engine = AudioEngine(FakeConfig())
        created: list = []

        class _FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, name=None, daemon=None, **_k):
                self.kwargs = kwargs or {}
                self.started = False
                created.append(self)

            def start(self):
                self.started = True

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        try:
            with engine._tts_breaker_lock:
                engine._tts_breaker_fails[("pt-BR-AntonioNeural", "+15%")] = 1
                engine._tts_breaker_until[("pt-BR-AntonioNeural", "+15%")] = (
                    time.monotonic() + 60.0
                )
            engine._warmup_thread = None
            with patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch("audio.audio_engine.threading.Thread", _FakeThread):
                engine.invalidate_tts_cache(restart_warmup=True)
            self.assertEqual(len(created), 1)
            self.assertTrue(created[0].started)
            self.assertTrue(created[0].kwargs.get("restart"))
            self.assertEqual(engine._tts_breaker_fails, {})
            self.assertEqual(engine._tts_breaker_until, {})
        finally:
            engine._warmup_stop.clear()
            engine._wake.close()

    def test_warmup_finally_starts_pending_restart_cycle(self):
        engine = AudioEngine(FakeConfig())
        created: list = []
        fake_stop = MagicMock()
        fake_stop.wait.return_value = True  # sai no primeiro wait
        fake_stop.is_set.return_value = False

        class _FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, **_k):
                self.kwargs = kwargs or {}
                self.started = False
                created.append(self)

            def start(self):
                self.started = True

            def is_alive(self):
                return False

        try:
            engine._warmup_restart_pending = True
            with patch.object(engine, "_warmup_stop", fake_stop), \
                    patch("audio.audio_engine.threading.Thread", _FakeThread):
                engine._warmup_tts_cache()
            self.assertEqual(len(created), 1)
            self.assertTrue(created[0].started)
            self.assertTrue(created[0].kwargs.get("restart"))
            self.assertFalse(engine._warmup_restart_pending)
        finally:
            engine._warmup_stop.clear()
            engine._wake.close()

    def test_render_closes_stream_when_generation_changes(self):
        engine = AudioEngine(FakeConfig())
        closed = {"n": 0}
        checks = {"n": 0}

        class _FakeCommunicate:
            def __init__(self, text, **kwargs):
                pass

            async def stream(self):
                try:
                    yield {"type": "audio", "data": b"a"}
                    yield {"type": "audio", "data": b"b"}
                finally:
                    closed["n"] += 1

        def _is_current(_generation):
            checks["n"] += 1
            return checks["n"] <= 2

        try:
            with patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate), \
                    patch.object(engine, "_is_current_tts", _is_current):
                result = engine._render_sentence_mp3(
                    "Frase.", [("pt-BR-AntonioNeural", "+0%")], "+0Hz",
                    engine._tts_generation,
                )
            self.assertIsNone(result)
            # ``aclosing`` fecha a WebSocket na saída antecipada (não fica p/ GC).
            self.assertEqual(closed["n"], 1)
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()

    def test_tts_miss_log_reports_candidate_and_breaker_skip(self):
        engine = AudioEngine(FakeConfig())
        try:
            with engine._tts_breaker_lock:
                engine._tts_breaker_until[("pt-BR-AntonioNeural", "+0%")] = (
                    time.monotonic() + 180.0
                )

            def _fake_render(*_a, **_k):
                engine._tts_render_tls.winner = ("pt-BR-FranciscaNeural", "+0%")
                return b"mp3"

            with patch.object(engine, "_tts_cache_dir", lambda: None), \
                    patch.object(engine, "_render_sentence_mp3", _fake_render), \
                    patch.object(engine, "_decode_tts_bytes",
                                 lambda _b: (np.zeros(240, dtype=np.int16), 24000)), \
                    patch("audio.audio_engine.sd.play"), \
                    patch("audio.audio_engine.sd.get_stream", return_value=None), \
                    patch("audio.audio_engine.sd.stop"), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                generation = engine._tts_generation + 1
                engine._tts_generation = generation
                engine._tts_busy.set()
                engine._tts_thread("Uma frase curta.", False, generation, None)
            log = out.getvalue()
        finally:
            engine._wake.close()
        self.assertIn("cand=pt-BR-FranciscaNeural+0%", log)
        self.assertIn("breaker=skip:pt-BR-AntonioNeural+0%", log)



# Otimizações de latência v1.5.0: FastCommandRouter (volume/mídia/lock/energia)
# ---------------------------------------------------------------------------- #
class FastRouterNaturalLanguageExpansionTests(unittest.TestCase):
    @staticmethod
    def _router():
        tools = FakeTools()
        return FastCommandRouter(tools, FakeConfig()), tools

    def test_volume_absolute_level_routes_to_set(self):
        router, tools = self._router()
        cases = {
            "diminua o volume para 50%": 50,
            "abaixa o volume pra 50": 50,
            "aumenta o volume para 80%": 80,
            "sobe o volume para 70": 70,
            "baixa o som para 20%": 20,
            "coloca o volume no 30": 30,
            "deixa o volume em 50%": 50,
            "define o volume para 40%": 40,
            "bota o som em 60%": 60,
            "volume 50": 50,
            "volume 50%": 50,
        }
        for phrase, level in cases.items():
            tools.calls.clear()
            handled, _resp, skip_tts = router.route(phrase)
            self.assertTrue(handled, phrase)
            self.assertTrue(skip_tts, phrase)
            self.assertEqual(
                tools.calls,
                [("control_system_audio", {"action": "set", "level": level})],
                phrase,
            )

    def test_volume_level_is_clamped_to_0_100(self):
        router, tools = self._router()
        handled, _resp, _skip = router.route("coloca o volume no 150")
        self.assertTrue(handled)
        self.assertEqual(
            tools.calls,
            [("control_system_audio", {"action": "set", "level": 100})],
        )

    def test_volume_relative_and_mute_conjugations(self):
        router, tools = self._router()
        cases = {
            "aumenta o som": "up",
            "sobe o volume": "up",
            "abaixa o som": "down",
            "desce o volume": "down",
            "muta o som": "mute",
            "silencia o som": "mute",
            "tira o som": "mute",
            "desmuta o som": "unmute",
            "liga o som": "unmute",
            "aumentar o volume": "up",
            "diminuir o volume": "down",
        }
        for phrase, action in cases.items():
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertTrue(handled, phrase)
            self.assertEqual(
                tools.calls,
                [("control_system_audio", {"action": action})],
                phrase,
            )

    def test_relative_volume_delta_never_becomes_absolute_set(self):
        # "aumenta o volume em 10" é delta relativo: NUNCA pode virar set(10).
        router, tools = self._router()
        for phrase in (
            "aumenta o volume em 10",
            "diminui o volume em 20",
            "aumenta o volume em 10%",
            "diminui o volume em 20%",
        ):
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertFalse(handled, phrase)
            self.assertEqual(tools.calls, [], phrase)
            self.assertNotIn(
                ("control_system_audio", {"action": "set", "level": 10}), tools.calls
            )
            self.assertNotIn(
                ("control_system_audio", {"action": "set", "level": 20}), tools.calls
            )

    def test_media_phrases_with_articles_and_pronouns(self):
        router, tools = self._router()
        for phrase in ("pausa a musica", "pausar a musica", "para a musica",
                       "continuar a musica", "despausa", "pausar"):
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertTrue(handled, phrase)
            self.assertEqual(tools.calls, [("control_media", {"action": "play_pause"})], phrase)
        for phrase in ("proxima musica", "pula essa", "toca a proxima"):
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertTrue(handled, phrase)
            self.assertEqual(tools.calls, [("control_media", {"action": "next"})], phrase)
        for phrase in ("anterior", "voltar musica", "volta a faixa anterior", "volta a anterior"):
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertTrue(handled, phrase)
            self.assertEqual(tools.calls, [("control_media", {"action": "previous"})], phrase)

    def test_lock_imperative_phrases(self):
        router, tools = self._router()
        for phrase in ("bloqueia a tela", "bloqueia o pc", "bloqueia o computador",
                       "trava a tela", "bloquear a tela", "lock"):
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertTrue(handled, phrase)
            self.assertEqual(
                tools.calls, [("system_power_action", {"action": "lock"})], phrase
            )

    def test_power_duration_without_object_requires_explicit_delay(self):
        router, tools = self._router()
        handled, _resp, _skip = router.route("reinicia em 10 minutos")
        self.assertTrue(handled)
        self.assertEqual(
            tools.calls,
            [("system_power_action", {"action": "restart", "delay_minutes": 10})],
        )
        tools.calls.clear()
        handled, _resp, _skip = router.route("desliga em 5 minutos")
        self.assertTrue(handled)
        self.assertEqual(
            tools.calls,
            [("system_power_action", {"action": "shutdown", "delay_minutes": 5})],
        )

    def test_power_routes_keep_blocking_non_machine_objects(self):
        router, tools = self._router()
        for phrase in ("reinicia o spotify", "desliga o monitor", "desligar o som",
                       "desliga a musica", "cancela o alarme"):
            tools.calls.clear()
            handled, _resp, _skip = router.route(phrase)
            self.assertFalse(handled, phrase)
            self.assertEqual(tools.calls, [], phrase)


# ---------------------------------------------------------------------------- #
# Otimizações de latência v1.5.0: pré-processamento fora da thread de captura
# ---------------------------------------------------------------------------- #
class AudioPrepOffCriticalPathTests(unittest.TestCase):
    def test_finish_capture_emits_raw_pcm_without_dsp_or_disk_io(self):
        engine = AudioEngine(FakeConfig())
        saved = []
        try:
            engine._recording = [np.full(FRAME_SAMPLES, 1000, dtype=np.int16) for _ in range(60)]
            engine._silence_frames = 25
            captured = []
            engine.audio_command_captured.connect(lambda payload, _text: captured.append(payload))
            with patch.object(
                AudioEngine, "_save_debug_capture", staticmethod(lambda payload: saved.append(payload))
            ), patch.object(
                engine, "prepare_wav_for_stt", side_effect=AssertionError("DSP na thread de captura")
            ), patch(
                "audio.audio_engine.pcm_to_wav", side_effect=AssertionError("WAV na thread de captura")
            ):
                engine._finish_capture()
            self.assertEqual(len(captured), 1)
            self.assertIsInstance(captured[0], np.ndarray)
            self.assertEqual(saved, [])
        finally:
            engine._wake.close()

    def test_prepare_wav_for_stt_builds_padded_normalized_wav(self):
        config = FakeConfig()
        config.values["enable_noise_reduction"] = False
        engine = AudioEngine(config)
        try:
            pcm = np.full(FRAME_SAMPLES * 20, 1000, dtype=np.int16)
            wav_bytes = engine.prepare_wav_for_stt(pcm)
            with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
                self.assertEqual(wav_file.getframerate(), SAMPLE_RATE)
                self.assertEqual(wav_file.getnchannels(), 1)
                decoded = np.frombuffer(
                    wav_file.readframes(wav_file.getnframes()), dtype=np.int16
                )
            padding = round(0.150 * SAMPLE_RATE)
            self.assertTrue(np.all(decoded[:padding] == 0))
            self.assertTrue(np.all(decoded[-padding:] == 0))
            self.assertLessEqual(
                int(np.max(np.abs(decoded.astype(np.int32)))), round(0.75 * 32767)
            )
        finally:
            engine._wake.close()

    def test_save_debug_capture_accepts_ready_wav_bytes(self):
        engine = AudioEngine(FakeConfig())
        tmp_dir = Path(tempfile.mkdtemp())
        try:
            with patch("core.config_manager.get_config_dir", lambda: str(tmp_dir)):
                AudioEngine._save_debug_capture(b"RIFF-fake-wav")
            self.assertEqual((tmp_dir / "debug_last_command.wav").read_bytes(), b"RIFF-fake-wav")
        finally:
            engine._wake.close()


    def test_process_audio_command_accepts_pcm_and_legacy_wav_bytes(self):
        prepared = []

        class _AudioStub:
            state = "processing"

            def prepare_wav_for_stt(self, pcm):
                prepared.append("pcm")
                return b"RIFF-from-pcm"

            def _save_debug_capture(self, wav):
                prepared.append(("debug", wav))

            def _set_state(self, value):
                self.state = value

            def _reset_capture(self):
                pass

        def _run(payload, audio):
            received = []
            fake = SimpleNamespace(
                power=None,
                audio=audio,
                stt=SimpleNamespace(
                    transcribe=lambda wav: received.append(wav) or "que horas sao",
                    clean_transcript=lambda text: text,
                ),
                config=FakeConfig(),
                fast_router=SimpleNamespace(route=lambda _t: (True, "São 10h.", False)),
                brain=SimpleNamespace(ask=lambda _t: "LLM", _last_metrics={}),
                update_state=SimpleNamespace(emit=lambda *_: None),
                update_response=SimpleNamespace(emit=lambda *_: None),
                command_response_ready=SimpleNamespace(emit=lambda *_: None),
                _last_command_text="",
                _last_command_typed=False,
                _turn_id=0,
                _perf_metrics={},
            )
            BackseatController._process_audio_command(fake, payload)
            deadline = time.time() + 3.0
            while time.time() < deadline and (not received or not fake._perf_metrics):
                time.sleep(0.01)
            return received, fake

        # 1) PCM bruto: pré-processa no worker e expõe prep_ms.
        received, fake = _run(np.zeros(FRAME_SAMPLES, dtype=np.int16), _AudioStub())
        self.assertEqual(received, [b"RIFF-from-pcm"])
        self.assertEqual(prepared, ["pcm", ("debug", b"RIFF-from-pcm")])
        self.assertIn("prep_ms", fake._perf_metrics)
        self.assertGreaterEqual(fake._perf_metrics["prep_ms"], 0.0)

        # 2) WAV bytes legado: usado direto, sem chamar prepare_wav_for_stt.
        prepared.clear()
        received, fake = _run(b"RIFF-legacy", _AudioStub())
        self.assertEqual(received, [b"RIFF-legacy"])
        self.assertEqual(prepared, [])
        self.assertEqual(fake._perf_metrics.get("prep_ms"), 0.0)


# ---------------------------------------------------------------------------- #
# Otimizações de latência v1.5.0: telemetria, LRU e invalidação do cache TTS
# ---------------------------------------------------------------------------- #
class TtsTelemetryAndCacheTests(unittest.TestCase):
    def test_render_tts_records_attempts_and_retry_time(self):
        engine = AudioEngine(FakeConfig())
        voices = []

        class ConnectionClosedBeforeAudio(Exception):
            pass

        class _FakeCommunicate:
            def __init__(self, text, voice=None, rate=None, pitch=None, connector=None, **_kw):
                voices.append(voice)

            async def stream(self):
                if len(voices) == 1:
                    raise ConnectionClosedBeforeAudio("fechou antes do áudio")
                yield {"type": "audio", "data": b"mp3-bytes"}

        try:
            with patch.object(engine, "_reset_tts_connector_async", lambda: None), \
                    patch("audio.audio_engine.edge_tts.Communicate", _FakeCommunicate):
                result = engine._render_sentence_mp3(
                    "Frase.",
                    [("pt-BR-AntonioNeural", "+15%"), ("pt-BR-FallbackNeural", "+15%")],
                    "+0Hz",
                    engine._tts_generation,
                )
            self.assertEqual(result, b"mp3-bytes")
            # Retry na MESMA voz, agora visível na telemetria.
            self.assertEqual(voices, ["pt-BR-AntonioNeural", "pt-BR-AntonioNeural"])
            self.assertEqual(engine._last_tts_attempts, 2)
            self.assertGreater(engine._last_tts_retry_ms, 0.0)
        finally:
            engine._shutdown_tts_loop()
            engine._wake.close()


    def test_tts_cache_hit_touches_mtime_for_real_lru(self):
        self.assertGreaterEqual(AudioEngine._TTS_CACHE_MAX, 150)
        engine = AudioEngine(FakeConfig())
        try:
            cache = Path(tempfile.mkdtemp())
            with patch.object(engine, "_tts_cache_dir", lambda: cache):
                key = engine._tts_cache_key("Frase.", "v", "+15%", "+0Hz")
                path = cache / f"{key}.mp3"
                path.write_bytes(b"cached")
                old = time.time() - 5000
                os.utime(path, (old, old))
                data, hit = engine._synthesize_sentence(
                    "Frase.", [("v", "+15%")], "+0Hz", engine._tts_generation
                )
            self.assertTrue(hit)
            self.assertEqual(data, b"cached")
            self.assertGreater(path.stat().st_mtime, old + 1)
        finally:
            engine._wake.close()

    def test_invalidate_tts_cache_removes_files_and_bumps_generation(self):
        engine = AudioEngine(FakeConfig())
        try:
            cache = Path(tempfile.mkdtemp())
            (cache / "a.mp3").write_bytes(b"x")
            (cache / "b.mp3").write_bytes(b"y")
            started = []
            before = engine._warmup_generation
            with patch.object(engine, "_tts_cache_dir", lambda: cache), \
                    patch.object(
                        engine, "_warmup_tts_cache", side_effect=lambda *a, **k: started.append(a)
                    ):
                engine.invalidate_tts_cache(restart_warmup=False)
                self.assertEqual(engine._warmup_generation, before + 1)
                self.assertEqual(list(cache.glob("*.mp3")), [])
                self.assertEqual(started, [])
                engine.invalidate_tts_cache(restart_warmup=True)
                self.assertEqual(engine._warmup_generation, before + 2)
                if engine._warmup_thread is not None:
                    engine._warmup_thread.join(timeout=2.0)
            self.assertEqual(started, [(before + 2,)])
        finally:
            engine._wake.close()

    def test_warmup_generation_aborts_stale_warmup(self):
        engine = AudioEngine(FakeConfig())
        calls = []
        try:
            with patch.object(engine, "_tts_cache_dir", lambda: Path(tempfile.mkdtemp())), \
                    patch.object(
                        engine, "_synthesize_sentence",
                        lambda *a, **k: calls.append(a) or (b"mp3", False),
                    ), patch.object(
                        engine, "_warmup_stop",
                        MagicMock(wait=MagicMock(return_value=False), is_set=MagicMock(return_value=False)),
                    ):
                engine._warmup_generation = 5
                engine._warmup_tts_cache(warmup_generation=4)
                self.assertEqual(calls, [])
                engine._warmup_tts_cache(warmup_generation=5)
            self.assertGreater(len(calls), 0)
        finally:
            engine._wake.close()


# ---------------------------------------------------------------------------- #
# Otimizações de latência v1.5.0: UI (rate/vad) e invalidação no controller
# ---------------------------------------------------------------------------- #
class TtsRateAndVadUiTests(unittest.TestCase):
    def test_vad_silence_default_is_point_six_and_clamped_at_0_40(self):
        self.assertEqual(DEFAULT_CONFIG.get("vad_silence_seconds"), 0.6)
        config = ConfigManager("/dev/null/backseatai-test-config.json")
        config._config = dict(DEFAULT_CONFIG)
        config.set("vad_silence_seconds", 0.45)
        dialog = SettingsDialog(config, object())
        try:
            # Antes o carregamento usava max(0.5, ...) e descartava 0.40-0.49.
            self.assertAlmostEqual(dialog.spin_vad_silence.value(), 0.45, places=2)
        finally:
            dialog.close()
        low = ConfigManager("/dev/null/backseatai-test-config.json")
        low._config = dict(DEFAULT_CONFIG)
        low.set("vad_silence_seconds", 0.1)
        dialog2 = SettingsDialog(low, object())
        try:
            self.assertAlmostEqual(dialog2.spin_vad_silence.value(), 0.40, places=2)
        finally:
            dialog2.close()

    def test_audio_engine_clamps_vad_silence_to_0_40(self):
        config = FakeConfig()
        config.values["vad_silence_seconds"] = 0.1
        engine = AudioEngine(config)
        try:
            self.assertAlmostEqual(engine._vad_silence_seconds, 0.40, places=2)
        finally:
            engine._wake.close()

    def test_chime_guard_is_reduced_to_120ms(self):
        self.assertAlmostEqual(AudioEngine._CHIME_GUARD_SECONDS, 0.120, places=3)
        engine = AudioEngine(FakeConfig())
        try:
            with patch.object(engine, "play_chime"), patch.object(engine, "_discard_queued_audio"):
                before = time.monotonic()
                engine.trigger_listening(is_follow_up=False, origin="manual")
                self.assertLessEqual(engine._capture_after - before, 0.2)
        finally:
            engine._wake.close()

    def test_settings_dialog_exposes_tts_rate_spinbox(self):
        config = ConfigManager("/dev/null/backseatai-test-config.json")
        config._config = dict(DEFAULT_CONFIG)
        dialog = SettingsDialog(config, object())
        try:
            self.assertEqual(dialog.spin_tts_rate.minimum(), -10)
            self.assertEqual(dialog.spin_tts_rate.maximum(), 30)
            self.assertEqual(dialog.spin_tts_rate.singleStep(), 5)
            self.assertEqual(dialog.spin_tts_rate.value(), 15)
            self.assertEqual(dialog.spin_tts_rate.text(), "+15%")
            dialog.spin_tts_rate.setValue(-5)
            self.assertEqual(dialog.spin_tts_rate.text(), "-5%")
            dialog.spin_tts_rate.setValue(0)
            self.assertEqual(dialog.spin_tts_rate.text(), "0%")
        finally:
            dialog.close()

    def test_settings_dialog_saves_tts_rate_with_sign(self):
        class _FakeOS:
            def set_autostart(self, _enabled):
                return None

        config = ConfigManager(os.path.join(tempfile.gettempdir(), "bst_tts_rate_ui.json"))
        config._config = dict(DEFAULT_CONFIG)
        dialog = SettingsDialog(config, _FakeOS())
        try:
            # _SyncThread: evita a thread de persistência emitindo sinais depois
            # (que abriria um QMessageBox modal em testes posteriores).
            with patch("ui.settings_dialog.threading.Thread", _SyncThread):
                dialog.spin_tts_rate.setValue(20)
                dialog._on_save()
                self.assertEqual(config.get("tts_rate"), "+20%")
                dialog.spin_tts_rate.setValue(-10)
                dialog._on_save()
                self.assertEqual(config.get("tts_rate"), "-10%")
        finally:
            dialog.close()


    def test_apply_settings_invalidates_tts_cache_only_on_voice_or_rate_change(self):
        invalidations = []
        config = FakeConfig()
        config.values.update({
            "tts_voice": "pt-BR-AntonioNeural",
            "tts_profile": "male_natural",
            "tts_rate": "+15%",
        })
        fake = SimpleNamespace(
            config=config,
            app=SimpleNamespace(setApplicationName=lambda *_: None, setWindowIcon=lambda *_: None),
            tray=SimpleNamespace(_current_icon=lambda: None, apply_settings=lambda: None),
            _sync_api_keys_to_environment=lambda: None,
            brain=SimpleNamespace(reload=lambda: None),
            stt=SimpleNamespace(reload=lambda: None),
            spotify=SimpleNamespace(reset_client=lambda: None),
            audio=SimpleNamespace(
                reload_engines=lambda: None,
                invalidate_tts_cache=lambda restart_warmup=True: invalidations.append(restart_warmup),
                state_changed=SimpleNamespace(emit=lambda *_: None),
                state="idle",
            ),
            sidebar=SimpleNamespace(apply_settings=lambda: None),
            _reload_hotkeys=lambda: None,
            notify_tray=SimpleNamespace(emit=lambda *_: None),
        )
        fake._tts_signature = lambda: BackseatController._tts_signature(fake)
        fake._applied_tts_signature = BackseatController._tts_signature(fake)
        BackseatController.apply_settings(fake)
        self.assertEqual(invalidations, [])
        config.values["tts_rate"] = "+20%"
        BackseatController.apply_settings(fake)
        self.assertEqual(invalidations, [True])
        # Sem nova mudança não invalida de novo.
        BackseatController.apply_settings(fake)
        self.assertEqual(invalidations, [True])
        config.values["tts_voice"] = "pt-BR-FranciscaNeural"
        BackseatController.apply_settings(fake)
        self.assertEqual(invalidations, [True, True])


# ---------------------------------------------------------------------------- #
# Otimizações de latência v1.5.0: STT resiliente e poda do histórico Gemini
# ---------------------------------------------------------------------------- #
class GroqSttConnectionRetryTests(unittest.TestCase):
    def test_retries_once_with_new_session_on_connection_error(self):
        import requests as _requests

        created = []

        class _FakeSession:
            def __init__(self):
                self.headers = {}
                self.post_calls = []
                created.append(self)

            def post(self, url, **kwargs):
                self.post_calls.append(kwargs)
                if self is created[0] and len(self.post_calls) == 1:
                    raise _requests.ConnectionError("RemoteDisconnected")
                response = MagicMock()
                response.raise_for_status.return_value = None
                response.json.return_value = {"text": "abrir o youtube"}
                return response

        with patch("audio.stt_client.requests.Session", _FakeSession):
            stt = GroqWhisperSTT(FakeSTTConfig())
            text = stt.transcribe(b"RIFF-wav", fallback_offline=False)
        self.assertEqual(text, "abrir o youtube")
        self.assertEqual(len(created), 2)  # sessão recriada no retry
        self.assertIs(stt._session, created[1])
        self.assertEqual(created[1].post_calls[0]["timeout"], 15)
        self.assertEqual(created[1].post_calls[0]["data"]["language"], "pt")

    def test_does_not_retry_http_errors(self):
        import requests as _requests

        created = []

        class _TurboConfig:
            def get(self, key, default=None):
                return {
                    "groq_api_key": "test-key",
                    "groq_whisper_model": "whisper-large-v3-turbo",
                }.get(key, default)

        class _FakeSession:
            def __init__(self):
                self.headers = {}
                self.post_calls = []
                created.append(self)

            def post(self, url, **kwargs):
                self.post_calls.append(kwargs)
                response = MagicMock()
                response.raise_for_status.side_effect = _requests.HTTPError("401")
                return response

        with patch("audio.stt_client.requests.Session", _FakeSession):
            stt = GroqWhisperSTT(_TurboConfig())
            text = stt.transcribe(b"RIFF-wav", fallback_offline=False)
        self.assertIsNone(text)
        self.assertEqual(len(created), 1)
        self.assertEqual(len(created[0].post_calls), 1)


class GeminiHistoryPruneTests(unittest.TestCase):
    @staticmethod
    def _brain():
        from google.genai import types

        class Tools:
            def get_tools(self):
                return []

        brain = object.__new__(GeminiBrain)
        brain._client = object()
        brain.config = FakeConfig()
        brain.tools_registry = Tools()
        brain._history = []
        brain._model = "gemini-3.5-flash-lite"
        brain._fallback_models = []
        brain._last_metrics = {"llm_ms": 0.0, "attempts": 0, "tool_exec_ms": 0.0}
        return brain, types

    @staticmethod
    def _turn(types, index: int):
        user = types.Content(role="user", parts=[types.Part.from_text(text=f"comando {index}")])
        call = types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(
                name="control_system_audio", args={"action": "up"}
            ))],
        )
        function_response = types.Content(
            role="user",
            parts=[types.Part(function_response=types.FunctionResponse(
                name="control_system_audio", response={"result": "ok"}
            ))],
        )
        final = types.Content(
            role="model", parts=[types.Part.from_text(text=f"resposta {index}")]
        )
        return [user, call, function_response, final]

    def test_prune_keeps_last_complete_turns_without_orphans(self):
        brain, types = self._brain()
        history = []
        for index in range(12):
            history.extend(self._turn(types, index))
        brain._history = history
        brain._prune_history()
        # 8 turnos completos × 4 entradas (user, call, function_response, model).
        self.assertEqual(len(brain._history), 8 * 4)
        self.assertEqual(brain._history[0].role, "user")
        self.assertIsNone(brain._history[0].parts[0].function_response)
        self.assertEqual(brain._history[0].parts[0].text, "comando 4")
        # Último turno preservado integralmente.
        self.assertEqual(brain._history[-1].parts[0].text, "resposta 11")
        # Nenhum function_response órfão: todo function_response é precedido por model.
        for index, content in enumerate(brain._history):
            for part in content.parts:
                if getattr(part, "function_response", None) is not None:
                    self.assertEqual(brain._history[index - 1].role, "model")

    def test_prune_drops_orphan_prefix(self):
        brain, types = self._brain()
        call = types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(
                name="control_system_audio", args={"action": "up"}
            ))],
        )
        function_response = types.Content(
            role="user",
            parts=[types.Part(function_response=types.FunctionResponse(
                name="control_system_audio", response={"result": "ok"}
            ))],
        )
        brain._history = [
            call,
            function_response,
            types.Content(role="user", parts=[types.Part.from_text(text="oi")]),
            types.Content(role="model", parts=[types.Part.from_text(text="olá")]),
        ]
        brain._prune_history()
        self.assertEqual(len(brain._history), 2)
        self.assertEqual(brain._history[0].role, "user")
        self.assertIsNone(brain._history[0].parts[0].function_response)

    def test_prune_runs_in_ask_loop_finally(self):
        brain, _types = self._brain()
        brain._generate_with_retry = lambda _contents, _config: None
        pruned = []
        original = brain._prune_history
        brain._prune_history = (
            lambda max_turns=8: pruned.append(len(brain._history)) or original(max_turns)
        )
        response = brain._ask_loop(user_text="oi")
        self.assertIn("Gemini", response)
        self.assertEqual(len(pruned), 1)
        # Histórico com 1 turno de usuário continua íntegro após a poda.
        self.assertEqual([turn.role for turn in brain._history], ["user"])


if __name__ == "__main__":
    unittest.main()
