"""Testes offline do controle de energia (v1.4.0).

NENHUM teste aqui executa shutdown/reboot/poweroff real, fecha processos reais
ou chama APIs nativas de verdade: tudo é injetado/mockado (subprocess, psutil,
win_api, wmctrl, QTimers via chamadas diretas aos slots). Roda em Linux e
Windows no CI com QT_QPA_PLATFORM=offscreen.
"""
from __future__ import annotations

import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtWidgets import QApplication

import audio.audio_engine as audio_engine_module
from audio.audio_engine import FRAME_SAMPLES, SAMPLE_RATE, AudioEngine
from core.config_manager import DEFAULT_CONFIG
from core.os_adapter import OSAdapter
from core.power_controller import (
    NO_PHRASES,
    STATE_AWAITING_ANSWER,
    STATE_IDLE,
    STATE_SCHEDULED,
    STATE_WAITING_SPEECH,
    YES_PHRASES,
    PowerController,
    format_duration_pt,
    parse_confirmation,
)
from core.power_service import (
    CloseReport,
    PowerService,
    WINDOWS_PROCESS_DENYLIST,
    WINDOWS_WINDOW_CLASS_DENYLIST,
)
from skills.fast_router import FastCommandRouter, parse_ptbr_duration
from skills.tools_registry import ToolsRegistry

import main as main_module
from main import BackseatController

APP = QApplication.instance() or QApplication([])


def _wait_until(condition, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    APP.processEvents()
    return bool(condition())


def _shutdown_controller(controller) -> None:
    """``shutdown()`` determinístico + dreno dos eventos Qt enfileirados.

    O controlador recebe ``_ui_command`` postados por threads worker
    (``BackseatVoiceCommand``/``BackseatPowerExec``). Drenar com
    ``processEvents()`` logo após o ``shutdown()`` garante que nenhum evento
    atrasado caia no teste seguinte (origem do SIGSEGV no CI Linux).
    """
    controller.shutdown()
    APP.processEvents()


class _FakeConfig:
    def __init__(self, **values):
        base = {
            "wake_word": "",
            "wake_word_aliases": [],
            "follow_up_enabled": False,
            "follow_up_seconds": 6,
            "stealth_mode": False,
            "power_confirm_timeout_seconds": 10,
            "power_app_grace_seconds": 4,
            "power_close_terminal_apps": False,
            "power_close_tray_apps": True,
        }
        base.update(values)
        self.values = base

    def get(self, key, default=None):
        return self.values.get(key, default)


class _FakeAudio:
    def __init__(self, state: str = "idle", muted: bool = False, next_generation: int = 1):
        self.state = state
        self._muted = muted
        self.next_generation = next_generation
        self.trigger_calls: list[dict] = []
        self.speak_calls: list[str] = []
        self.speak_args: list[dict] = []
        self.reset_captures = 0

    @property
    def is_muted(self) -> bool:
        return self._muted

    def trigger_listening(self, is_follow_up=False, origin="manual", wait_seconds=None, chime=True):
        self.trigger_calls.append(
            {
                "is_follow_up": is_follow_up,
                "origin": origin,
                "wait_seconds": wait_seconds,
                "chime": chime,
            }
        )

    def speak(self, text, open_follow_up=True, profile_id=None):
        self.speak_calls.append(text)
        self.speak_args.append({"text": text, "open_follow_up": open_follow_up})
        return self.next_generation

    def _set_state(self, value: str) -> None:
        self.state = value

    def _reset_capture(self) -> None:
        self.reset_captures += 1


class _FakePowerService:
    def __init__(self, ok: bool = True, remaining=None, closed: int = 0):
        self.ok = ok
        self.remaining = list(remaining or [])
        self.closed = closed
        self.close_calls: list[float] = []
        self.execute_calls: list[str] = []
        self.cancel_calls = 0

    def close_user_apps(self, grace_seconds: float = 4.0) -> CloseReport:
        self.close_calls.append(grace_seconds)
        return CloseReport(closed=self.closed, remaining=list(self.remaining))

    def execute(self, action: str) -> tuple[bool, str]:
        self.execute_calls.append(action)
        if self.ok:
            return True, f"ok:{action}"
        return False, "código 1: erro simulado"

    def cancel_os_schedule(self) -> tuple[bool, str]:
        self.cancel_calls += 1
        return True, "cancelado"


class _FakeProc:
    """Processo psutil falso: registra terminate/kill sem tocar em nada real."""

    def __init__(self, pid, name, uid=1000, exe="", cmdline=None, stay_alive=False):
        self.pid = pid
        self._name = name
        self._uids = SimpleNamespace(real=uid)
        self._exe = exe
        self._cmdline = list(cmdline or ([exe] if exe else []))
        self.info = {
            "pid": pid,
            "name": name,
            "uids": self._uids,
            "exe": exe,
            "cmdline": self._cmdline,
        }
        self.terminated = False
        self.killed = False
        self._running = True
        self._stay_alive = stay_alive

    def name(self):
        return self._name

    def uids(self):
        return self._uids

    def parents(self):
        return []

    def exe(self):
        return self._exe

    def terminate(self):
        self.terminated = True
        if not self._stay_alive:
            self._running = False

    def kill(self):
        self.killed = True
        self._running = False

    def is_running(self):
        return self._running

    def status(self):
        return "running" if self._running else "zombie"


class _FakePsutil:
    def __init__(self, procs):
        self._procs = {p.pid: p for p in procs}

    def Process(self, pid):
        if pid not in self._procs:
            raise ProcessLookupError(pid)
        return self._procs[pid]

    def process_iter(self, attrs=None):
        return list(self._procs.values())


class _FakeWinAPI:
    def __init__(self, windows, alive_after=None):
        self.windows = list(windows)
        self.posted: list[int] = []
        self.is_window_calls: list[int] = []
        self.alive_after = dict(alive_after or {})

    def _get(self, hwnd):
        for window in self.windows:
            if int(window["hwnd"]) == int(hwnd):
                return window
        return None

    def enum_windows(self):
        return [int(w["hwnd"]) for w in self.windows]

    def is_window_visible(self, hwnd):
        window = self._get(hwnd)
        return bool(window and window.get("visible", True))

    def get_window_owner(self, hwnd):
        window = self._get(hwnd)
        return 0 if window is None else int(window.get("owner", 0))

    def get_window_text(self, hwnd):
        window = self._get(hwnd)
        return "" if window is None else str(window.get("title", ""))

    def get_window_class(self, hwnd):
        window = self._get(hwnd)
        return "" if window is None else str(window.get("class", "Chrome_WidgetWin_1"))

    def get_window_pid(self, hwnd):
        window = self._get(hwnd)
        return 0 if window is None else int(window.get("pid", 0))

    def is_window(self, hwnd):
        self.is_window_calls.append(int(hwnd))
        if hwnd in self.alive_after:
            return bool(self.alive_after[hwnd])
        return hwnd not in self.posted

    def post_close(self, hwnd):
        self.posted.append(int(hwnd))
        return True


class _FakeRunner:
    """Runner de subprocess falso (substitui ``subprocess.run``)."""

    def __init__(self, handler=None):
        self.calls: list[tuple[list[str], dict]] = []
        self._handler = handler

    def __call__(self, argv, **kwargs):
        args = list(argv)
        self.calls.append((args, dict(kwargs)))
        if self._handler is not None:
            result = self._handler(args, kwargs)
            if result is not None:
                return result
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    @property
    def argvs(self):
        return [args for args, _kwargs in self.calls]



class DurationAndConfirmationParsingTests(unittest.TestCase):
    def test_duration_parser_digits_and_units(self):
        cases = {
            "em 5 minutos": 300,
            "5minutos": 300,
            "5 min": 300,
            "30s": 30,
            "1h": 3600,
            "1h30min": 5400,
            "daqui a 10 minutos": 600,
            "depois de 2 horas": 7200,
            "agora": 0,
            "ja": 0,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_ptbr_duration(text), expected)

    def test_duration_parser_composites_and_spelled_numbers(self):
        cases = {
            "1 minuto e 30 segundos": 90,
            "meia hora": 1800,
            "em meia hora": 1800,
            "um minuto": 60,
            "uma hora": 3600,
            "dois minutos": 120,
            "cinco minutos": 300,
            "dez segundos": 10,
            "quinze minutos": 900,
            "vinte minutos": 1200,
            "trinta segundos": 30,
            "quarenta e cinco minutos": 2700,
            "vinte e cinco minutos": 1500,
            "cinquenta minutos": 3000,
            "sessenta segundos": 60,
            "um minuto e trinta segundos": 90,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_ptbr_duration(text), expected)

    def test_duration_parser_invalid_and_clamp(self):
        for text in ("", "  ", "rapidamente", "5", "abc", "em", "5 minutos e", "meia"):
            with self.subTest(text=text):
                self.assertIsNone(parse_ptbr_duration(text))
        self.assertEqual(parse_ptbr_duration("999999 horas"), 86400)

    def test_confirmation_parser_yes_is_strict(self):
        for text in (
            "Sim", "sim!", "SIM.", "  Sim  ", "sim por favor", "sim pode",
            "sim confirma", "sim confirmo", "confirmo", "pode sim",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_confirmation(text), "YES")
        # Curtos/ambíguos NÃO confirmam.
        for text in ("ok", "okay", "beleza", "isso", "claro", "manda ver", "uhum"):
            with self.subTest(text=text):
                self.assertEqual(parse_confirmation(text), "AMBIGUOUS")
        self.assertNotIn("ok", YES_PHRASES)
        self.assertNotIn("beleza", YES_PHRASES)

    def test_confirmation_parser_no_is_broad(self):
        for text in (
            "não", "Nao", "n", "não obrigado", "não quero", "não precisa",
            "negativo", "cancela", "cancelar", "cancele", "para", "pare",
            "aborta", "abortar", "deixa", "deixa pra lá", "melhor não",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_confirmation(text), "NO")
        self.assertIn("cancela", NO_PHRASES)

    def test_confirmation_parser_ambiguous_and_wake_word(self):
        for text in ("sim mas espera", "sim não", "talvez", "", "   ", "yeah", "sim sim"):
            with self.subTest(text=text):
                self.assertEqual(parse_confirmation(text), "AMBIGUOUS")
        self.assertEqual(parse_confirmation("backseat sim"), "YES")
        self.assertEqual(parse_confirmation("jarvis não", ["jarvis"]), "NO")
        self.assertEqual(parse_confirmation("jarvis", ["jarvis"]), "AMBIGUOUS")

    def test_format_duration_pt(self):
        self.assertEqual(format_duration_pt(0), "0 segundos")
        self.assertEqual(format_duration_pt(60), "1 minuto")
        self.assertEqual(format_duration_pt(300), "5 minutos")
        self.assertEqual(format_duration_pt(90), "1 minuto e 30 segundos")
        self.assertEqual(format_duration_pt(1800), "30 minutos")
        self.assertEqual(format_duration_pt(3600), "1 hora")
        self.assertEqual(format_duration_pt(3660), "1 hora e 1 minuto")

    def test_default_config_power_keys(self):
        self.assertEqual(DEFAULT_CONFIG["power_confirm_timeout_seconds"], 10)
        self.assertEqual(DEFAULT_CONFIG["power_app_grace_seconds"], 4)
        self.assertIs(DEFAULT_CONFIG["power_close_terminal_apps"], False)



class _FakeRouterTools:
    def __init__(self):
        self.calls = []
        self.os = SimpleNamespace(open_url=lambda _url: None)

    def execute(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return "ok"

    def request_power_action(self, action, delay_seconds=0):
        self.calls.append(
            ("request_power_action", {"action": action, "delay_seconds": delay_seconds})
        )
        return f"pergunta:{action}:{delay_seconds}"

    def cancel_scheduled_power(self):
        self.calls.append(("cancel_scheduled_power", {}))
        return "Desligamento agendado cancelado."


class FastRouterPowerTests(unittest.TestCase):
    def _router(self):
        tools = _FakeRouterTools()
        return FastCommandRouter(tools, _FakeConfig()), tools

    def test_power_routes_use_request_power_action(self):
        cases = {
            "desliga o computador": ("shutdown", 0),
            "desligue o computador em 5 minutos": ("shutdown", 300),
            "desligar o pc em 5minutos": ("shutdown", 300),
            "desliga o sistema em meia hora": ("shutdown", 1800),
            "desligar o notebook em 1 minuto e 30 segundos": ("shutdown", 90),
            "desliga a maquina em vinte e cinco minutos": ("shutdown", 1500),
            "desliga o computador agora": ("shutdown", 0),
            "reinicia o computador": ("restart", 0),
            "reinicie o computador em 10 minutos": ("restart", 600),
            "reiniciar o note em 30s": ("restart", 30),
            "reiniciar o pc em 1h30min": ("restart", 5400),
        }
        for utterance, (action, delay) in cases.items():
            with self.subTest(utterance=utterance):
                router, tools = self._router()
                handled, response, skip_tts = router.route(utterance)
                self.assertTrue(handled)
                self.assertFalse(skip_tts)
                self.assertEqual(response, f"pergunta:{action}:{delay}")
                self.assertEqual(
                    tools.calls[-1],
                    ("request_power_action", {"action": action, "delay_seconds": delay}),
                )

    def test_cancel_power_routes(self):
        for utterance in (
            "cancela o desligamento",
            "cancelar reinicio",
            "cancele o desligamento agendado",
            "aborta o timer de desligar",
            "abortar o reinicio agendado",
            # Sucessos naturais que antes vazavam para o Gemini.
            "Cancele o desligamento em 10 minutos.",
            "cancela o desligamento de 5 minutos",
            "cancela o desligamento do computador",
            "cancela o reinício agendado",
            "desmarca o desligamento",
            "esquece o desligamento",
            "cancela o desligar",
        ):
            with self.subTest(utterance=utterance):
                router, tools = self._router()
                handled, response, _skip = router.route(utterance)
                self.assertTrue(handled)
                self.assertEqual(response, "Desligamento agendado cancelado.")
                self.assertEqual(tools.calls[-1], ("cancel_scheduled_power", {}))

    def test_power_routes_accept_politeness_and_immediate_adverbs(self):
        cases = {
            "pode desligar o computador": ("shutdown", 0),
            "desliga o computador por favor": ("shutdown", 0),
            "desliga o pc agora": ("shutdown", 0),
            "desliga o pc aí": ("shutdown", 0),
            "reinicia o pc aí": ("restart", 0),
            "reinicia aí": ("restart", 0),
            "quero reiniciar o computador": ("restart", 0),
            "desliga agora mesmo": ("shutdown", 0),
        }
        for utterance, (action, delay) in cases.items():
            with self.subTest(utterance=utterance):
                router, tools = self._router()
                handled, response, _skip = router.route(utterance)
                self.assertTrue(handled)
                self.assertEqual(response, f"pergunta:{action}:{delay}")
                self.assertEqual(
                    tools.calls[-1],
                    ("request_power_action", {"action": action, "delay_seconds": delay}),
                )

    def test_non_power_phrases_are_not_captured(self):
        for utterance in (
            "desliga o monitor",
            "desligar o som",
            "desliga a música",
            "reinicia o spotify",
            "desliga o computador rapidamente",
            "cancela o alarme",
            "cancela o spotify",
            "desliga o microfone",
        ):
            with self.subTest(utterance=utterance):
                router, tools = self._router()
                handled, _response, _skip = router.route(utterance)
                self.assertFalse(handled)
                self.assertEqual(tools.calls, [])



class PowerControllerStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0

    def tearDown(self):
        # Drena eventos Qt enfileirados por threads worker antes do próximo teste.
        APP.processEvents()

    def _make_controller(self, service=None, config=None, audio=None):
        service = service or _FakePowerService()
        config = config or _FakeConfig()
        audio = audio or _FakeAudio()
        controller = PowerController(
            service, config, audio=audio, clock=lambda: self.now
        )
        spoken: list[str] = []
        controller.speak_requested.connect(spoken.append)
        return controller, service, audio, spoken

    def _to_awaiting_answer(self, controller, action="shutdown", delay=0):
        controller.request(action, delay)
        controller.arm_prompt_generation(1)
        controller.on_prompt_completed(1)
        # Cooldown anti-eco (400 ms) armado; simula o disparo do QTimer.
        controller._cooldown_timer.stop()
        controller._run_ui_command("listen", None)

    def test_request_question_and_state(self):
        controller, _service, _audio, _spoken = self._make_controller()
        try:
            self.assertEqual(
                controller.request("shutdown"),
                "Tem certeza de que deseja desligar o computador?",
            )
            self.assertEqual(controller.state, STATE_WAITING_SPEECH)
            self.assertTrue(controller.has_unarmed_prompt())
            self.assertEqual(
                controller.request("restart", 300),
                "Tem certeza de que deseja reiniciar o computador em 5 minutos?",
            )
            self.assertIn("não suportada", controller.request("format", 0))
        finally:
            _shutdown_controller(controller)

    def test_prompt_completed_arms_cooldown_then_confirm_listen(self):
        controller, _service, audio, _spoken = self._make_controller(
            config=_FakeConfig(follow_up_enabled=False)
        )
        try:
            controller.request("shutdown")
            controller.arm_prompt_generation(7)
            self.assertFalse(controller.has_unarmed_prompt())
            controller.on_prompt_completed(7)
            self.assertTrue(controller._cooldown_timer.isActive())
            self.assertEqual(controller._cooldown_timer.interval(), 400)
            controller._cooldown_timer.stop()
            controller._run_ui_command("listen", None)
            self.assertEqual(controller.state, STATE_AWAITING_ANSWER)
            self.assertEqual(
                audio.trigger_calls,
                [
                    {
                        "is_follow_up": False,
                        "origin": "confirm",
                        "wait_seconds": 10.0,
                        "chime": False,
                    }
                ],
            )
            self.assertTrue(controller._confirm_watchdog.isActive())
            self.assertEqual(controller._confirm_watchdog.interval(), 10000)
        finally:
            _shutdown_controller(controller)

    def test_stale_or_missing_generation_does_not_arm(self):
        controller, _service, _audio, _spoken = self._make_controller()
        other, _svc2, audio2, _sp2 = self._make_controller()
        try:
            controller.request("shutdown")
            controller.arm_prompt_generation(3)
            controller.on_prompt_completed(2)  # TTS antigo/obsoleto
            self.assertFalse(controller._cooldown_timer.isActive())
            self.assertEqual(controller.state, STATE_WAITING_SPEECH)
            controller.on_prompt_completed(3)
            self.assertTrue(controller._cooldown_timer.isActive())
            other.request("shutdown")
            other.on_prompt_completed(1)  # prompt nunca armado
            self.assertFalse(other._cooldown_timer.isActive())
            self.assertEqual(audio2.trigger_calls, [])
        finally:
            _shutdown_controller(controller)
            _shutdown_controller(other)

    def test_interrupt_cancels_pending_without_listening(self):
        controller, _service, audio, spoken = self._make_controller()
        try:
            controller.request("shutdown")
            controller.arm_prompt_generation(1)
            controller.on_interrupt()
            self.assertEqual(controller.state, STATE_IDLE)
            controller.on_prompt_completed(1)
            self.assertFalse(controller._cooldown_timer.isActive())
            self.assertEqual(audio.trigger_calls, [])
            self.assertEqual(spoken, [])
        finally:
            _shutdown_controller(controller)

    def test_on_interrupt_never_speaks_feedback(self):
        controller, service, audio, spoken = self._make_controller()
        try:
            controller.request("shutdown")
            controller.arm_prompt_generation(1)
            controller.on_interrupt()
            self.assertEqual(controller.state, STATE_IDLE)
            # Silencioso por decisão: não atropela o novo comando do usuário.
            self.assertEqual(spoken, [])
            self.assertEqual(audio.speak_calls, [])
            self.assertEqual(service.execute_calls, [])
        finally:
            _shutdown_controller(controller)

    def test_execute_waits_for_confirmation_speech_with_cap(self):
        service = _FakePowerService()
        controller, service, _audio, spoken = self._make_controller(service=service)
        try:
            self._to_awaiting_answer(controller)
            with patch("core.power_controller.CONFIRM_SPEECH_WAIT_SECONDS", 0.25):
                started = time.monotonic()
                controller.handle_transcript("Sim")
                # Sem sinal de fim de fala, só executa depois do teto.
                self.assertTrue(
                    _wait_until(lambda: bool(service.execute_calls), timeout=3.0)
                )
                elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.2)
            self.assertLess(elapsed, 2.5)
            self.assertEqual(service.execute_calls, ["shutdown"])
            self.assertTrue(any("Confirmado" in text for text in spoken))
        finally:
            _shutdown_controller(controller)

    def test_execute_releases_immediately_when_speech_finishes(self):
        service = _FakePowerService()
        controller, service, _audio, _spoken = self._make_controller(service=service)
        try:
            self._to_awaiting_answer(controller)
            started = time.monotonic()
            controller.handle_transcript("Sim")
            controller.on_speech_finished()
            self.assertTrue(
                _wait_until(lambda: bool(service.execute_calls), timeout=2.0)
            )
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual(service.execute_calls, ["shutdown"])
        finally:
            _shutdown_controller(controller)

    def test_arm_zero_generation_or_muted_cancels(self):
        controller, _service, audio, spoken = self._make_controller()
        try:
            controller.request("shutdown")
            controller.arm_prompt_generation(0)  # stealth/skip_tts
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertEqual(spoken, [])
            audio._muted = True
            controller.request("shutdown")
            controller.arm_prompt_generation(5)
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(any("mutado" in text for text in spoken))
        finally:
            _shutdown_controller(controller)


    def test_handle_transcript_yes_executes_immediately(self):
        service = _FakePowerService(remaining=["Bloco de Notas"], closed=2)
        controller, service, _audio, spoken = self._make_controller(service=service)
        try:
            self._to_awaiting_answer(controller)
            self.assertTrue(controller.handle_transcript("Sim"))
            # A execução aguarda a fala "Confirmado..." terminar (Evento
            # sinalizado por speaking_finished/speaking_completed).
            controller.on_speech_finished()
            self.assertTrue(_wait_until(lambda: bool(service.execute_calls)))
            # Fecha apps (4 s de graça) e prossegue mesmo com janela remanescente.
            self.assertEqual(service.close_calls, [4.0])
            self.assertEqual(service.execute_calls, ["shutdown"])
            self.assertTrue(any("Confirmado" in text for text in spoken))
            self.assertTrue(_wait_until(lambda: controller.state == STATE_IDLE))
            self.assertFalse(controller._confirm_watchdog.isActive())
        finally:
            _shutdown_controller(controller)

    def test_handle_transcript_no_cancels(self):
        controller, service, _audio, spoken = self._make_controller()
        try:
            self._to_awaiting_answer(controller)
            self.assertTrue(controller.handle_transcript("não"))
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertEqual(service.execute_calls, [])
            self.assertIn("Certo, desligamento cancelado.", spoken)
            self.assertFalse(controller._confirm_watchdog.isActive())
        finally:
            _shutdown_controller(controller)

    def test_handle_transcript_ambiguous_none_and_empty(self):
        controller, service, audio, spoken = self._make_controller()
        try:
            self._to_awaiting_answer(controller)
            self.assertTrue(controller.handle_transcript("sim mas espera"))
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(
                any("Não entendi uma confirmação clara" in t for t in spoken)
            )
            spoken.clear()
            self._to_awaiting_answer(controller)
            self.assertTrue(controller.handle_transcript(None))
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertTrue(
                any("Não consegui entender sua confirmação" in t for t in spoken)
            )
            spoken.clear()
            self._to_awaiting_answer(controller)
            audio.state = "listening"
            self.assertTrue(controller.handle_transcript("   "))
            self.assertEqual(controller.state, STATE_AWAITING_ANSWER)
            audio.state = "processing"
            self.assertTrue(controller.handle_transcript(""))
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertEqual(service.execute_calls, [])
        finally:
            _shutdown_controller(controller)

    def test_handle_transcript_ignored_outside_awaiting_answer(self):
        controller, _service, _audio, _spoken = self._make_controller()
        try:
            controller.request("shutdown")
            self.assertFalse(controller.handle_transcript("Sim"))
            self.assertEqual(controller.state, STATE_WAITING_SPEECH)
        finally:
            _shutdown_controller(controller)


    def test_yes_with_delay_schedules_and_cancel(self):
        controller, service, _audio, spoken = self._make_controller()
        try:
            self._to_awaiting_answer(controller, action="restart", delay=600)
            self.assertTrue(controller.handle_transcript("sim"))
            self.assertEqual(controller.state, STATE_SCHEDULED)
            self.assertTrue(controller._schedule_timer.isActive())
            self.assertEqual(controller._schedule_timer.interval(), 600000)
            self.assertTrue(controller._warn_timer.isActive())
            self.assertEqual(controller._warn_timer.interval(), (600 - 30) * 1000)
            self.assertTrue(
                any("Reinício agendado para daqui a 10 minutos" in t for t in spoken)
            )
            reply = controller.request("shutdown")
            self.assertIn("Já existe um reinício agendado em 10 minutos", reply)
            self.assertEqual(controller.state, STATE_SCHEDULED)
            controller._on_warn_fired()
            self.assertTrue(any("Reiniciando em 30 segundos" in t for t in spoken))
            self.assertEqual(
                controller.cancel_scheduled(), "Reinício agendado cancelado."
            )
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertFalse(controller._schedule_timer.isActive())
            self.assertFalse(controller._warn_timer.isActive())
            self.assertEqual(service.cancel_calls, 1)
            self.assertEqual(
                controller.cancel_scheduled(),
                "Não há nenhum desligamento ou reinício agendado.",
            )
            self.assertEqual(service.execute_calls, [])
        finally:
            _shutdown_controller(controller)

    def test_schedule_fired_executes(self):
        service = _FakePowerService()
        controller, service, _audio, spoken = self._make_controller(service=service)
        try:
            self._to_awaiting_answer(controller, action="shutdown", delay=120)
            self.assertTrue(controller.handle_transcript("Sim"))
            self.assertEqual(controller.state, STATE_SCHEDULED)
            controller._schedule_timer.stop()
            controller._on_schedule_fired()
            # "Desligando o computador agora." terminou (fim do TTS).
            controller.on_speech_finished()
            self.assertTrue(_wait_until(lambda: bool(service.execute_calls)))
            self.assertEqual(service.execute_calls, ["shutdown"])
            self.assertTrue(any("Desligando o computador agora" in t for t in spoken))
        finally:
            _shutdown_controller(controller)

    def test_timeout_watchdog_cancels(self):
        controller, service, _audio, spoken = self._make_controller()
        try:
            self._to_awaiting_answer(controller)
            controller._on_confirm_timeout()
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertFalse(controller._confirm_watchdog.isActive())
            self.assertTrue(
                any("Não recebi uma resposta a tempo" in t for t in spoken)
            )
            self.assertEqual(service.execute_calls, [])
        finally:
            _shutdown_controller(controller)

    def test_execute_failure_reports_real_error(self):
        service = _FakePowerService(ok=False)
        controller, service, _audio, spoken = self._make_controller(service=service)
        try:
            self._to_awaiting_answer(controller)
            controller.handle_transcript("Sim")
            controller.on_speech_finished()
            self.assertTrue(_wait_until(lambda: bool(service.execute_calls)))
            self.assertTrue(
                _wait_until(
                    lambda: any("Não consegui desligar o computador" in t for t in spoken)
                )
            )
            self.assertTrue(_wait_until(lambda: controller.state == STATE_IDLE))
        finally:
            _shutdown_controller(controller)

    def test_handle_transcript_from_worker_thread_is_thread_safe(self):
        controller, service, _audio, spoken = self._make_controller()
        try:
            self._to_awaiting_answer(controller)
            worker = threading.Thread(target=lambda: controller.handle_transcript("não"))
            worker.start()
            worker.join(timeout=2.0)
            APP.processEvents()
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertFalse(controller._confirm_watchdog.isActive())
            self.assertTrue(
                _wait_until(lambda: any("desligamento cancelado" in t for t in spoken))
            )
            self.assertEqual(service.execute_calls, [])
        finally:
            _shutdown_controller(controller)
        APP.processEvents()

    def test_post_ui_from_worker_thread_defers_qt_commands_to_process_events(self):
        """``_post_ui`` de uma ``threading.Thread`` nunca toca QTimer na worker."""
        controller, _service, _audio, _spoken = self._make_controller()
        try:
            self._to_awaiting_answer(controller)
            self.assertTrue(controller._confirm_watchdog.isActive())
            worker = threading.Thread(
                target=lambda: controller._post_ui("stop_all_timers", None)
            )
            worker.start()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            # O comando ficou enfileirado: nada de QTimer.stop() fora da thread Qt.
            self.assertTrue(controller._confirm_watchdog.isActive())
            APP.processEvents()
            self.assertFalse(controller._confirm_watchdog.isActive())
        finally:
            _shutdown_controller(controller)

    def test_shutdown_joins_exec_threads_and_blocks_late_post_ui(self):
        """``shutdown()`` faz join da execução em voo e ignora ``_post_ui`` tardio."""
        release = threading.Event()

        class _SlowService(_FakePowerService):
            def close_user_apps(self, grace_seconds=4.0):
                self.close_calls.append(grace_seconds)
                release.wait(timeout=1.0)
                return CloseReport(closed=0, remaining=[])

        controller, service, _audio, spoken = self._make_controller(
            service=_SlowService()
        )
        self._to_awaiting_answer(controller)
        self.assertTrue(controller.handle_transcript("Sim"))
        threads = list(controller._exec_threads)
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].is_alive())
        release.set()
        # shutdown() acorda a espera de fala, para timers e faz join fora do lock.
        _shutdown_controller(controller)
        self.assertFalse(threads[0].is_alive())
        self.assertEqual(controller._exec_threads, set())
        self.assertEqual(service.execute_calls, ["shutdown"])
        # Comandos tardios depois do shutdown são descartados sem erro.
        controller._post_ui("speak", "tarde demais")
        controller._post_ui("stop_all_timers", None)
        APP.processEvents()
        self.assertNotIn("tarde demais", spoken)

    def test_stress_worker_confirm_and_shutdown_no_crash(self):
        """20 ciclos worker -> confirmação -> exec -> shutdown sem crash/vazamento."""
        def _live_exec_threads():
            return [t for t in threading.enumerate() if t.name == "BackseatPowerExec"]

        for _ in range(20):
            controller, service, _audio, _spoken = self._make_controller()
            self._to_awaiting_answer(controller)
            worker = threading.Thread(
                target=lambda: controller.handle_transcript("Sim")
            )
            worker.start()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            controller.on_speech_finished()
            self.assertTrue(_wait_until(lambda: bool(service.execute_calls)))
            _shutdown_controller(controller)
            self.assertEqual(service.execute_calls, ["shutdown"])
            self.assertTrue(_wait_until(lambda: not _live_exec_threads()))
        self.assertEqual(_live_exec_threads(), [])

    def test_typed_input_cancel_pending_and_shutdown_stops_scheduled(self):
        controller, service, _audio, spoken = self._make_controller()
        try:
            controller.request("shutdown")
            self.assertTrue(controller.cancel_pending("typed_input", speak_feedback=False))
            self.assertEqual(controller.state, STATE_IDLE)
            self.assertEqual(spoken, [])
            self.assertFalse(
                controller.cancel_pending("typed_input", speak_feedback=False)
            )
        finally:
            _shutdown_controller(controller)
        # Agendamento cancelado limpo no fechamento do app.
        controller2, service2, _audio2, _sp2 = self._make_controller()
        self._to_awaiting_answer(controller2, action="shutdown", delay=600)
        self.assertTrue(controller2.handle_transcript("Sim"))
        self.assertEqual(controller2.state, STATE_SCHEDULED)
        _shutdown_controller(controller2)
        self.assertEqual(controller2.state, STATE_IDLE)
        self.assertFalse(controller2._schedule_timer.isActive())
        self.assertFalse(controller2._warn_timer.isActive())
        self.assertEqual(service2.execute_calls, [])



class MainIntegrationPowerTests(unittest.TestCase):
    """Interceptação na transcrição (antes do router/LLM) e fiação do main.py."""

    def setUp(self):
        self.now = 0.0

    def tearDown(self):
        # Drena eventos Qt enfileirados por threads worker antes do próximo teste.
        APP.processEvents()

    def _awaiting_power_controller(self, action="shutdown", delay=0):
        service = _FakePowerService()
        controller = PowerController(
            service, _FakeConfig(), audio=None, clock=lambda: self.now
        )
        controller.request(action, delay)
        controller.arm_prompt_generation(1)
        controller.on_prompt_completed(1)
        controller._cooldown_timer.stop()
        controller._run_ui_command("listen", None)
        self.assertEqual(controller.state, STATE_AWAITING_ANSWER)
        return controller, service

    def _fake_voice_controller(self, power, transcribe):
        audio = _FakeAudio(state="processing")
        calls = {"router": 0, "brain": 0, "ask_audio": 0}
        responses: list = []

        def _route(text):
            calls["router"] += 1
            return True, "ROUTED", False

        def _ask(text):
            calls["brain"] += 1
            return "LLM"

        def _ask_audio(*_args, **_kwargs):
            calls["ask_audio"] += 1
            return "AUDIO_LLM"

        fake = SimpleNamespace(
            power=power,
            audio=audio,
            stt=SimpleNamespace(transcribe=transcribe, clean_transcript=lambda t: t),
            config=_FakeConfig(),
            fast_router=SimpleNamespace(route=_route),
            brain=SimpleNamespace(ask=_ask, ask_audio=_ask_audio, _last_metrics={}),
            update_state=SimpleNamespace(emit=lambda *a: None),
            update_response=SimpleNamespace(emit=lambda *a: None),
            command_response_ready=SimpleNamespace(emit=lambda *a: responses.append(a)),
            _last_command_text="",
            _last_command_typed=False,
            _turn_id=0,
            _perf_metrics={},
        )
        return fake, calls, responses, audio

    def test_voice_confirmation_yes_never_reaches_router_or_llm(self):
        power, service = self._awaiting_power_controller()
        fake, calls, responses, audio = self._fake_voice_controller(
            power, transcribe=lambda _wav: "Sim"
        )
        try:
            BackseatController._process_audio_command(fake, b"wav")
            self.assertTrue(_wait_until(lambda: bool(service.execute_calls)))
            self.assertEqual(calls, {"router": 0, "brain": 0, "ask_audio": 0})
            self.assertEqual(responses, [])
            self.assertEqual(service.execute_calls, ["shutdown"])
            self.assertTrue(_wait_until(lambda: power.state == STATE_IDLE))
            self.assertTrue(_wait_until(lambda: audio.state == "idle"))
        finally:
            _shutdown_controller(power)

    def test_voice_confirmation_no_cancels_without_llm(self):
        power, service = self._awaiting_power_controller(action="restart", delay=600)
        fake, calls, responses, _audio = self._fake_voice_controller(
            power, transcribe=lambda _wav: "não"
        )
        try:
            BackseatController._process_audio_command(fake, b"wav")
            self.assertTrue(_wait_until(lambda: power.state == STATE_IDLE))
            self.assertEqual(calls, {"router": 0, "brain": 0, "ask_audio": 0})
            self.assertEqual(responses, [])
            self.assertEqual(service.execute_calls, [])
        finally:
            _shutdown_controller(power)


    def test_voice_confirmation_none_transcript_cancels(self):
        power, service = self._awaiting_power_controller()
        fake, calls, responses, audio = self._fake_voice_controller(
            power, transcribe=lambda _wav: None
        )
        try:
            BackseatController._process_audio_command(fake, b"wav")
            self.assertTrue(_wait_until(lambda: power.state == STATE_IDLE))
            self.assertEqual(calls, {"router": 0, "brain": 0, "ask_audio": 0})
            self.assertEqual(responses, [])
            self.assertEqual(service.execute_calls, [])
            self.assertTrue(_wait_until(lambda: audio.reset_captures >= 1))
            self.assertEqual(audio.state, "idle")
        finally:
            _shutdown_controller(power)

    def test_typed_input_cancels_pending_confirmation(self):
        power, service = self._awaiting_power_controller()
        replies: list[str] = []
        fake = SimpleNamespace(
            power=power,
            audio=_FakeAudio(),
            config=_FakeConfig(),
            update_response=SimpleNamespace(emit=lambda *a: None),
            _on_brain_response=lambda resposta, skip_tts=False: replies.append(resposta),
        )
        try:
            BackseatController._process_command(fake, "sim")
            self.assertEqual(power.state, STATE_IDLE)
            self.assertEqual(service.execute_calls, [])
            self.assertTrue(replies and "Confirmação por voz cancelada" in replies[0])
        finally:
            _shutdown_controller(power)

    def test_hotkey_cancels_pending_and_starts_listening(self):
        power, _service = self._awaiting_power_controller()
        audio = _FakeAudio()
        fake = SimpleNamespace(
            power=power,
            audio=audio,
            config=_FakeConfig(),
            update_response=SimpleNamespace(emit=lambda *a: None),
        )
        try:
            BackseatController._process_command(fake, "__HOTKEY__")
            self.assertEqual(power.state, STATE_IDLE)
            self.assertEqual(audio.trigger_calls[-1]["origin"], "hotkey")
        finally:
            _shutdown_controller(power)

    def test_interrupt_requested_cancels_pending_confirmation(self):
        power, _service = self._awaiting_power_controller()
        fake = SimpleNamespace(
            power=power,
            _turn_id=0,
            _follow_up_timer=SimpleNamespace(stop=lambda: None),
            update_state=SimpleNamespace(emit=lambda *a: None),
        )
        try:
            BackseatController._on_interrupt_requested(fake)
            self.assertEqual(power.state, STATE_IDLE)
            self.assertEqual(fake._turn_id, 1)
        finally:
            _shutdown_controller(power)

    def test_on_brain_response_arms_prompt_without_follow_up(self):
        service = _FakePowerService()
        audio = _FakeAudio(next_generation=42)
        config = _FakeConfig(follow_up_enabled=True)
        power = PowerController(service, config, audio=audio, clock=lambda: self.now)
        question = power.request("shutdown")
        fake = SimpleNamespace(
            power=power,
            audio=audio,
            config=config,
            sidebar=SimpleNamespace(show_log=lambda: None),
            update_response=SimpleNamespace(emit=lambda *a: None),
            update_state=SimpleNamespace(emit=lambda *a: None),
            _last_command_text="",
            _last_command_typed=False,
            _perf_metrics={},
        )
        try:
            BackseatController._on_brain_response(fake, question, False)
            self.assertEqual(audio.speak_calls, [question])
            # Mesmo com follow_up habilitado, a pergunta desliga o follow-up.
            self.assertFalse(audio.speak_args[-1]["open_follow_up"])
            self.assertTrue(power._prompt_armed)
            self.assertEqual(power._prompt_tts_generation, 42)
        finally:
            _shutdown_controller(power)

    def test_on_brain_response_stealth_cancels_unarmed_prompt(self):
        service = _FakePowerService()
        config = _FakeConfig(stealth_mode=True)
        power = PowerController(service, config, audio=None, clock=lambda: self.now)
        power.request("shutdown")
        fake = SimpleNamespace(
            power=power,
            audio=_FakeAudio(),
            config=config,
            sidebar=SimpleNamespace(show_log=lambda: None),
            update_response=SimpleNamespace(emit=lambda *a: None),
            update_state=SimpleNamespace(emit=lambda *a: None),
            notify_tray=SimpleNamespace(emit=lambda *a: None),
            _last_command_text="",
            _last_command_typed=False,
            _perf_metrics={},
            _print_perf=lambda: None,
        )
        try:
            BackseatController._on_brain_response(fake, "Tem certeza?", False)
            self.assertEqual(power.state, STATE_IDLE)
        finally:
            _shutdown_controller(power)

    def test_power_speak_requested_uses_audio_without_follow_up(self):
        audio = _FakeAudio()
        fake = SimpleNamespace(
            config=_FakeConfig(),
            audio=audio,
            update_response=SimpleNamespace(emit=lambda *a: None),
        )
        BackseatController._on_power_speak_requested(fake, "Desligamento cancelado.")
        self.assertEqual(audio.speak_calls, ["Desligamento cancelado."])
        self.assertFalse(audio.speak_args[-1]["open_follow_up"])



class PowerServiceWindowsTests(unittest.TestCase):
    def _service(self, **kwargs):
        defaults = {
            "config_manager": _FakeConfig(),
            "platform_fn": lambda: "win32",
            "sleep": lambda _s: None,
            "getpid_fn": lambda: 100,
        }
        defaults.update(kwargs)
        return PowerService(**defaults)

    def test_close_apps_filters_and_posts_single_wm_close(self):
        procs = [
            _FakeProc(100, "BackseatAI.exe"),
            _FakeProc(200, "explorer.exe"),
            _FakeProc(300, "notepad.exe"),
            _FakeProc(400, "chrome.exe"),
            _FakeProc(500, "dwm.exe"),
            _FakeProc(600, "Discord.exe"),
        ]
        windows = [
            {"hwnd": 1, "pid": 300, "title": "Sem título - Bloco de Notas", "class": "Notepad"},
            {"hwnd": 2, "pid": 200, "title": "Program Manager", "class": "Progman"},
            {"hwnd": 3, "pid": 400, "title": "Chrome", "class": "Chrome_WidgetWin_1"},
            {"hwnd": 4, "pid": 300, "title": "", "class": "Notepad"},
            {"hwnd": 5, "pid": 400, "title": "Popup", "class": "Chrome_WidgetWin_1", "owner": 3},
            {"hwnd": 6, "pid": 500, "title": "DWM", "class": "ApplicationFrameWindow"},
            {"hwnd": 7, "pid": 100, "title": "BackSeatAI", "class": "Qt5QWindowIcon"},
            {"hwnd": 8, "pid": 600, "title": "Discord", "class": "Chrome_WidgetWin_1", "visible": False},
        ]
        api = _FakeWinAPI(windows, alive_after={1: True})
        service = self._service(
            win_api=api,
            psutil_module=_FakePsutil(procs),
            config_manager=_FakeConfig(power_close_tray_apps=False),
        )
        report = service.close_user_apps(4.0)
        # Só as janelas de apps do usuário recebem WM_CLOSE (1 única passada).
        self.assertEqual(api.posted, [1, 3])
        self.assertEqual(api.posted.count(1), 1)
        self.assertEqual(report.closed, 1)
        self.assertEqual(report.remaining, ["Sem título - Bloco de Notas"])
        # Polling limitado por grace_seconds (4 s / 0,25 s = 16 ticks x 2 hwnds).
        self.assertLessEqual(len(api.is_window_calls), 2 * 16)
        self.assertGreater(len(api.is_window_calls), 0)

    def test_close_apps_windows_tray_allowlist_posts_only_allowlisted_pids(self):
        procs = [
            _FakeProc(100, "BackseatAI.exe"),
            _FakeProc(300, "notepad.exe"),
            _FakeProc(600, "Discord.exe"),
            _FakeProc(800, "obsidian.exe"),
            _FakeProc(700, "audiohelper.exe"),
        ]
        windows = [
            {"hwnd": 1, "pid": 300, "title": "Sem título - Bloco de Notas", "class": "Notepad"},
            {"hwnd": 8, "pid": 600, "title": "", "class": "Chrome_WidgetWin_1", "visible": False},
            {"hwnd": 9, "pid": 800, "title": "", "class": "Chrome_WidgetWin_1", "visible": False},
            {"hwnd": 10, "pid": 700, "title": "", "class": "AudioHelper", "visible": False},
        ]
        api = _FakeWinAPI(windows)
        service = self._service(win_api=api, psutil_module=_FakePsutil(procs))
        service.close_user_apps(0.25)
        # Janela visível do bloco de notas + janela oculta do Discord (allowlist).
        # Janelas invisíveis de processos arbitrários NUNCA recebem WM_CLOSE.
        self.assertEqual(api.posted, [1, 8])
        self.assertNotIn(9, api.posted)
        self.assertNotIn(10, api.posted)

    def test_denylists_cover_shell_and_session_processes(self):
        for name in ("explorer", "dwm", "sihost", "csrss", "applicationframehost", "msmpeng"):
            self.assertIn(name, WINDOWS_PROCESS_DENYLIST)
        for cls in ("progman", "workerw", "shell_traywnd", "traynotifywnd", "windows.ui.core.corewindow"):
            self.assertIn(cls, WINDOWS_WINDOW_CLASS_DENYLIST)

    def test_execute_uses_separate_tokens_and_never_force(self):
        runner = _FakeRunner()
        service = self._service(
            subprocess_runner=runner,
            path_exists=lambda _p: True,
        )
        expected_exe = os.path.join(
            os.environ.get("SystemRoot") or r"C:\Windows", "System32", "shutdown.exe"
        )
        ok, msg = service.execute("shutdown")
        self.assertTrue(ok)
        self.assertEqual(runner.argvs[-1], [expected_exe, "/s", "/t", "0"])
        self.assertIn("shutdown.exe", msg)
        kwargs = runner.calls[-1][1]
        self.assertTrue(kwargs["check"] is False)
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertTrue(kwargs["close_fds"])
        self.assertIn("creationflags", kwargs)
        self.assertNotIn("/f", runner.argvs[-1])
        self.assertNotIn("/t 0", runner.argvs[-1])

        ok, _msg = service.execute("restart")
        self.assertTrue(ok)
        self.assertEqual(runner.argvs[-1], [expected_exe, "/r", "/t", "0"])

    def test_execute_failure_returns_real_error(self):
        runner = _FakeRunner(
            lambda _argv, _kw: SimpleNamespace(
                returncode=1, stdout="", stderr="Invalid syntax"
            )
        )
        service = self._service(subprocess_runner=runner, path_exists=lambda _p: True)
        ok, msg = service.execute("shutdown")
        self.assertFalse(ok)
        self.assertIn("código 1", msg)
        self.assertIn("Invalid syntax", msg)

    def test_cancel_os_schedule_has_no_empty_argument(self):
        runner = _FakeRunner()
        service = self._service(subprocess_runner=runner, path_exists=lambda _p: True)
        ok, _msg = service.cancel_os_schedule()
        self.assertTrue(ok)
        expected_exe = os.path.join(
            os.environ.get("SystemRoot") or r"C:\Windows", "System32", "shutdown.exe"
        )
        self.assertEqual(runner.argvs[-1], [expected_exe, "/a"])

    def test_elevation_tokens_are_blocked(self):
        runner = _FakeRunner()
        service = self._service(subprocess_runner=runner)
        ok, msg = service._run_power_command(["sudo", "poweroff"])
        self.assertFalse(ok)
        self.assertIn("bloqueado", msg)
        self.assertEqual(runner.calls, [])



class PowerServiceLinuxTests(unittest.TestCase):
    def _service(self, runner, which_names, procs=None, **kwargs):
        defaults = {
            "config_manager": _FakeConfig(),
            "platform_fn": lambda: "linux",
            "subprocess_runner": runner,
            "which": lambda name: f"/usr/bin/{name}" if name in which_names else None,
            "sleep": lambda _s: None,
            "getpid_fn": lambda: 100,
            "getuid_fn": lambda: 1000,
            "psutil_module": _FakePsutil(procs or [_FakeProc(100, "python3")]),
        }
        defaults.update(kwargs)
        return PowerService(**defaults)

    def test_shutdown_and_reboot_prefer_systemctl_synchronous_chain(self):
        runner = _FakeRunner()
        # cinnamon-session-quit instalado, mas NÃO pode ser preferido: rc=0 dele
        # é fire-and-forget (pedido assíncrono ao session manager).
        service = self._service(runner, {"cinnamon-session-quit", "systemctl"})
        ok, _msg = service.execute("shutdown")
        self.assertTrue(ok)
        self.assertEqual(runner.argvs, [["systemctl", "poweroff", "--no-wall"]])
        kwargs = runner.calls[0][1]
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertNotIn("creationflags", kwargs)

        runner2 = _FakeRunner()
        service2 = self._service(runner2, {"cinnamon-session-quit", "systemctl"})
        ok, _msg = service2.execute("restart")
        self.assertTrue(ok)
        self.assertEqual(runner2.argvs, [["systemctl", "reboot", "--no-wall"]])

    def test_linux_chain_order_and_no_session_manager_in_success_chain(self):
        for action in ("shutdown", "restart"):
            commands = PowerService._linux_power_chain(action)
            self.assertEqual(
                [command[0] for command in commands],
                ["systemctl", "loginctl", "dbus-send", "/sbin/shutdown"],
            )
            for forbidden in (
                "cinnamon-session-quit",
                "gnome-session-quit",
                "xfce4-session-logout",
            ):
                self.assertNotIn(forbidden, [command[0] for command in commands])

    def test_session_manager_is_only_absolute_last_resort(self):
        runner = _FakeRunner()
        service = self._service(runner, {"cinnamon-session-quit"})
        ok, msg = service.execute("shutdown")
        self.assertTrue(ok)
        self.assertEqual(
            runner.argvs, [["cinnamon-session-quit", "--power-off", "--no-prompt"]]
        )
        self.assertIn("não verificável", msg)

        runner2 = _FakeRunner()
        service2 = self._service(runner2, {"cinnamon-session-quit"})
        ok, msg2 = service2.execute("restart")
        self.assertTrue(ok)
        self.assertEqual(
            runner2.argvs, [["cinnamon-session-quit", "--reboot", "--no-prompt"]]
        )
        self.assertIn("não verificável", msg2)

    def test_linux_sync_failure_reports_inhibitor_diagnostics(self):
        inhibit_table = (
            "WHO UID USER PID COMM WHAT WHY MODE\n"
            "code 1000 kaizen 3093 code shutdown Ensure a clean shutdown delay\n"
        )

        def handler(argv, _kwargs):
            if argv[0] == "systemctl":
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="Operation inhibited by \"code\" (PID 3093)",
                )
            if argv[0] == "systemd-inhibit":
                return SimpleNamespace(returncode=0, stdout=inhibit_table, stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="Access denied")

        runner = _FakeRunner(handler)
        service = self._service(
            runner, {"systemctl", "loginctl", "cinnamon-session-quit", "systemd-inhibit"}
        )
        ok, msg = service.execute("shutdown")
        self.assertFalse(ok)
        self.assertIn("código 1", msg)
        self.assertIn("Operation inhibited", msg)
        self.assertIn("inibidores:", msg)
        self.assertIn("Ensure a clean shutdown", msg)
        # Session manager fire-and-forget NUNCA é tentado depois de uma falha
        # real (evita mascarar o erro com rc=0).
        self.assertNotIn(
            "cinnamon-session-quit", [args[0] for args in runner.argvs]
        )
        inhibit_calls = [
            args for args in runner.argvs if args[:2] == ["systemd-inhibit", "--list"]
        ]
        self.assertEqual(inhibit_calls, [["systemd-inhibit", "--list", "--no-pager"]])

    def test_chain_uses_systemctl_then_loginctl_and_advances_on_failure(self):
        def handler(argv, _kwargs):
            if argv[0] == "systemctl":
                return SimpleNamespace(returncode=1, stdout="", stderr="Access denied")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = _FakeRunner(handler)
        service = self._service(runner, {"systemctl", "loginctl"})
        ok, _msg = service.execute("shutdown")
        self.assertTrue(ok)
        self.assertEqual(
            runner.argvs,
            [
                ["systemctl", "poweroff", "--no-wall"],
                ["loginctl", "poweroff"],
            ],
        )

    def test_dbus_and_legacy_shutdown_fallbacks(self):
        runner = _FakeRunner()
        service = self._service(runner, {"dbus-send"})
        ok, _msg = service.execute("shutdown")
        self.assertTrue(ok)
        argv = runner.argvs[-1]
        self.assertEqual(argv[0], "dbus-send")
        self.assertIn("--system", argv)
        self.assertIn("--print-reply", argv)
        self.assertIn("--dest=org.freedesktop.login1", argv)
        self.assertIn("org.freedesktop.login1.Manager.PowerOff", argv)
        self.assertIn("boolean:false", argv)

        ok, _msg = service.execute("restart")
        self.assertTrue(ok)
        self.assertIn("org.freedesktop.login1.Manager.Reboot", runner.argvs[-1])

        runner2 = _FakeRunner()
        service2 = self._service(runner2, {"/sbin/shutdown"})
        ok, _msg = service2.execute("shutdown")
        self.assertTrue(ok)
        self.assertEqual(runner2.argvs[-1], ["/sbin/shutdown", "-h", "now"])
        ok, _msg = service2.execute("restart")
        self.assertTrue(ok)
        self.assertEqual(runner2.argvs[-1], ["/sbin/shutdown", "-r", "now"])

    def test_no_available_command_and_failures_report_error(self):
        runner = _FakeRunner()
        service = self._service(runner, set())
        ok, msg = service.execute("shutdown")
        self.assertFalse(ok)
        self.assertIn("nenhum comando de energia disponível", msg)
        self.assertEqual(runner.calls, [])

        failing = _FakeRunner(
            lambda _argv, _kw: SimpleNamespace(
                returncode=1, stdout="", stderr="Access denied"
            )
        )
        service2 = self._service(failing, {"systemctl"})
        ok, msg = service2.execute("shutdown")
        self.assertFalse(ok)
        self.assertIn("Access denied", msg)
        self.assertIn("systemctl", msg)

    def test_linux_chain_never_contains_sudo_or_pkexec(self):
        for action in ("shutdown", "restart"):
            for command in (
                PowerService._linux_power_chain(action)
                + PowerService._linux_session_fallback_chain(action)
            ):
                with self.subTest(action=action, command=command):
                    self.assertNotIn("sudo", command)
                    self.assertNotIn("pkexec", command)


    def test_close_apps_prefers_wmctrl_and_skips_desktop_windows(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(300, "firefox"),
            _FakeProc(200, "cinnamon"),
            _FakeProc(500, "Xorg"),
        ]
        wmctrl_out = (
            "0x01000001  0 300 Navigator.firefox host Firefox - Mozilla\n"
            "0x01000002  0 200 cinnamon.Cinnamon host Painel do Cinnamon\n"
            "0x01000003  0 100 backseatai.BackseatAI host BackSeatAI\n"
            "0x01000004  0 500 xorg.Xorg host Xorg\n"
        )

        def handler(argv, _kwargs):
            if argv[:2] == ["wmctrl", "-lpx"]:
                return SimpleNamespace(returncode=0, stdout=wmctrl_out, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = _FakeRunner(handler)
        service = self._service(runner, {"wmctrl"}, procs=procs)
        report = service.close_user_apps(4.0)
        ic_calls = [args for args in runner.argvs if args[:2] == ["wmctrl", "-ic"]]
        self.assertEqual(ic_calls, [["wmctrl", "-ic", "0x01000001"]])
        by_pid = {p.pid: p for p in procs}
        # Desktop, próprio app (ancestral) e Xorg nunca são alvo.
        for pid in (100, 200, 500):
            self.assertFalse(by_pid[pid].terminated)
        # Firefox continuou vivo após a graça → SIGTERM (nunca SIGKILL).
        self.assertTrue(by_pid[300].terminated)
        for proc in procs:
            self.assertFalse(proc.killed)
        self.assertEqual(report.closed, 1)
        self.assertEqual(report.remaining, [])

    def test_close_apps_wmctrl_reports_closed_when_window_gone(self):
        state = {"open": True}

        def handler(argv, _kwargs):
            if argv[:2] == ["wmctrl", "-lpx"]:
                stdout = (
                    "0x1 0 300 Navigator.firefox host Firefox\n"
                    if state["open"]
                    else ""
                )
                return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
            if argv[:2] == ["wmctrl", "-ic"]:
                state["open"] = False
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = _FakeRunner(handler)
        procs = [_FakeProc(100, "python3"), _FakeProc(300, "firefox")]
        service = self._service(runner, {"wmctrl"}, procs=procs)
        report = service.close_user_apps(4.0)
        self.assertEqual(report.closed, 1)
        self.assertEqual(report.remaining, [])

    def test_close_apps_wmctrl_resolves_flatpak_pid_namespace_and_sigterm(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(2, "kthreadd", uid=0),  # _NET_WM_PID=2 do Flatpak Chrome
            _FakeProc(2459, "chrome", uid=1000, exe="/app/extra/chrome"),
            _FakeProc(300, "firefox", uid=1000, exe="/usr/lib/firefox/firefox"),
        ]
        wmctrl_out = (
            "0x04000003  1 2 google-chrome.Google-chrome host Chrome\n"
            "0x03800004  0 300 Navigator.firefox host Firefox\n"
        )

        def handler(argv, _kwargs):
            if argv[:2] == ["wmctrl", "-lpx"]:
                return SimpleNamespace(returncode=0, stdout=wmctrl_out, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = _FakeRunner(handler)
        service = self._service(runner, {"wmctrl"}, procs=procs)
        report = service.close_user_apps(1.0)
        by_pid = {p.pid: p for p in procs}
        # PID 2 no host é kthreadd (uid 0): nunca terminado.
        self.assertFalse(by_pid[2].terminated)
        # Chrome real do usuário (Flatpak) resolvido pelo wm_class → SIGTERM.
        self.assertTrue(by_pid[2459].terminated)
        self.assertTrue(by_pid[300].terminated)
        for proc in procs:
            self.assertFalse(proc.killed)
        ic_calls = [args for args in runner.argvs if args[:2] == ["wmctrl", "-ic"]]
        self.assertEqual(
            ic_calls,
            [["wmctrl", "-ic", "0x04000003"], ["wmctrl", "-ic", "0x03800004"]],
        )
        self.assertEqual(report.closed, 2)
        self.assertEqual(report.remaining, [])

    def test_close_apps_wmctrl_tray_allowlist_sigterm_only_allowlisted(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(150, "discord", uid=1000, exe="/usr/bin/discord"),  # ancestral
            _FakeProc(700, "discord", uid=1000, exe="/usr/bin/discord"),
            _FakeProc(701, "vesktop", uid=1000, exe="/usr/bin/vesktop"),
            _FakeProc(300, "firefox", uid=1000, exe="/usr/lib/firefox/firefox"),
            _FakeProc(800, "obsidian", uid=1000, exe="/usr/bin/obsidian"),
            _FakeProc(900, "discord", uid=2000, exe="/usr/bin/discord"),  # outro uid
        ]

        def handler(argv, _kwargs):
            # Nenhuma janela mapeada: só restam os apps de bandeja.
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = _FakeRunner(handler)
        service = self._service(
            runner,
            {"wmctrl"},
            procs=procs,
            getpid_fn=lambda: 150,
        )
        report = service.close_user_apps(1.0)
        by_pid = {p.pid: p for p in procs}
        self.assertTrue(by_pid[700].terminated)
        self.assertTrue(by_pid[701].terminated)
        for pid in (100, 150, 300, 800, 900):
            self.assertFalse(by_pid[pid].terminated)
        for proc in procs:
            self.assertFalse(proc.killed)
        self.assertEqual(report.closed, 2)
        self.assertEqual(report.remaining, [])

    def test_close_apps_wmctrl_tray_disabled_does_not_touch_tray_apps(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(700, "discord", uid=1000, exe="/usr/bin/discord"),
        ]

        def handler(argv, _kwargs):
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runner = _FakeRunner(handler)
        service = self._service(
            runner,
            {"wmctrl"},
            procs=procs,
            config_manager=_FakeConfig(power_close_tray_apps=False),
        )
        report = service.close_user_apps(1.0)
        self.assertFalse(procs[1].terminated)
        self.assertEqual(report.closed, 0)
        self.assertEqual(report.remaining, [])
        self.assertEqual(runner.argvs, [["wmctrl", "-lpx"]])

    def test_close_apps_psutil_fallback_only_sigterm(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(200, "cinnamon"),
            _FakeProc(500, "systemd"),
            _FakeProc(300, "firefox", uid=1000, exe="/usr/bin/firefox"),
            _FakeProc(400, "gnome-terminal-server", uid=1000, exe="/usr/bin/gnome-terminal-server"),
            _FakeProc(600, "firefox", uid=2000, exe="/usr/bin/firefox"),
            _FakeProc(700, "discord", uid=1000, exe="/usr/bin/discord"),
        ]
        service = self._service(_FakeRunner(), set(), procs=procs)
        service._desktop_executables_cache = {
            "firefox",
            "discord",
            "gnome-terminal-server",
        }
        report = service.close_user_apps(4.0)
        by_pid = {p.pid: p for p in procs}
        self.assertTrue(by_pid[300].terminated)
        self.assertTrue(by_pid[700].terminated)
        self.assertFalse(by_pid[400].terminated)  # terminal só com opt-in
        for pid in (100, 200, 500, 600):
            self.assertFalse(by_pid[pid].terminated)
        for proc in procs:
            self.assertFalse(proc.killed)  # NUNCA SIGKILL
        self.assertEqual(report.closed, 2)
        self.assertEqual(report.remaining, [])

    def test_close_terminal_apps_opt_in(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(400, "gnome-terminal-server", uid=1000, exe="/usr/bin/gnome-terminal-server"),
        ]
        service = self._service(
            _FakeRunner(),
            set(),
            procs=procs,
            config_manager=_FakeConfig(power_close_terminal_apps=True),
        )
        service._desktop_executables_cache = {"gnome-terminal-server"}
        report = service.close_user_apps(1.0)
        self.assertTrue(procs[1].terminated)
        self.assertEqual(report.closed, 1)

    def test_close_apps_psutil_reports_remaining_when_process_stays(self):
        procs = [
            _FakeProc(100, "python3"),
            _FakeProc(300, "firefox", uid=1000, exe="/usr/bin/firefox", stay_alive=True),
        ]
        service = self._service(_FakeRunner(), set(), procs=procs)
        service._desktop_executables_cache = {"firefox"}
        report = service.close_user_apps(1.0)
        self.assertEqual(report.closed, 0)
        self.assertEqual(report.remaining, ["firefox"])



class _StubPowerController:
    def __init__(self):
        self.requests: list[tuple[str, int]] = []
        self.cancels = 0

    def request(self, action, delay_seconds=0):
        self.requests.append((action, delay_seconds))
        return f"PERGUNTA:{action}:{delay_seconds}"

    def cancel_scheduled(self):
        self.cancels += 1
        return "cancelado"


class _StubOS:
    def __init__(self, result=None, exc=None):
        self.calls: list[tuple[str, int]] = []
        self._result = result
        self._exc = exc

    def power_action(self, action, delay_minutes=0):
        self.calls.append((action, delay_minutes))
        if self._exc is not None:
            raise self._exc
        return self._result


class AdapterAndToolsPowerTests(unittest.TestCase):
    def test_system_power_action_delegates_to_power_controller(self):
        power = _StubPowerController()
        os_adapter = _StubOS()
        registry = ToolsRegistry(
            _FakeConfig(), os_adapter, None, None, power_controller=power
        )
        self.assertEqual(
            registry.system_power_action("shutdown", 5), "PERGUNTA:shutdown:300"
        )
        self.assertEqual(
            registry.system_power_action("restart"), "PERGUNTA:restart:0"
        )
        self.assertEqual(registry.system_power_action("cancel_shutdown"), "cancelado")
        self.assertEqual(power.requests, [("shutdown", 300), ("restart", 0)])
        self.assertEqual(power.cancels, 1)
        self.assertEqual(os_adapter.calls, [])  # nada foi direto ao SO

    def test_request_power_action_without_controller_never_executes(self):
        os_adapter = _StubOS()
        registry = ToolsRegistry(
            _FakeConfig(), os_adapter, None, None, power_controller=None
        )
        message = registry.request_power_action("shutdown", 300)
        self.assertIn("não executado", message)
        self.assertIn("não suportada", registry.request_power_action("lock", 0))
        self.assertEqual(os_adapter.calls, [])

    def test_cancel_scheduled_power_variants(self):
        power = _StubPowerController()
        registry = ToolsRegistry(
            _FakeConfig(), _StubOS(), None, None, power_controller=power
        )
        self.assertEqual(registry.cancel_scheduled_power(), "cancelado")
        self.assertEqual(power.cancels, 1)

        legacy_ok = ToolsRegistry(_FakeConfig(), _StubOS(None), None, None)
        self.assertEqual(
            legacy_ok.cancel_scheduled_power(),
            "Cancelando desligamento/reinício agendado.",
        )
        legacy_fail = ToolsRegistry(
            _FakeConfig(), _StubOS((False, "sem agendamento")), None, None
        )
        self.assertEqual(
            legacy_fail.cancel_scheduled_power(),
            "Não há nenhum desligamento ou reinício agendado.",
        )

    def test_system_power_action_legacy_and_error_reporting(self):
        registry = ToolsRegistry(_FakeConfig(), _StubOS(None), None, None)
        self.assertEqual(registry.system_power_action("lock"), "Travando a sessão.")
        self.assertEqual(registry.system_power_action("suspend"), "Suspendendo o sistema.")
        self.assertEqual(
            registry.system_power_action("shutdown"), "Desligando o computador agora."
        )
        self.assertEqual(
            registry.system_power_action("shutdown", 2), "Desligando em 2 minuto(s)."
        )
        failing = ToolsRegistry(
            _FakeConfig(), _StubOS((False, "boom")), None, None
        )
        self.assertIn("Não consegui desligar o computador: boom",
                      failing.system_power_action("shutdown"))
        self.assertIn("Não consegui reiniciar o computador: boom",
                      failing.system_power_action("restart"))
        self.assertIn("Não foi possível cancelar o agendamento: boom",
                      failing.system_power_action("cancel_shutdown"))
        self.assertIn("Não foi possível executar 'lock': boom",
                      failing.system_power_action("lock"))
        raising = ToolsRegistry(
            _FakeConfig(), _StubOS(exc=RuntimeError("falhou")), None, None
        )
        self.assertIn("Não foi possível executar 'lock': falhou",
                      raising.system_power_action("lock"))

    def test_os_adapter_delegates_power_to_service(self):
        adapter = object.__new__(OSAdapter)
        adapter.config = _FakeConfig()
        service = _FakePowerService()
        adapter._power_service_instance = service

        ok, msg = OSAdapter._power_windows(adapter, "shutdown", 0)
        self.assertTrue(ok)
        self.assertEqual(msg, "ok:shutdown")
        ok, _msg = OSAdapter._power_linux(adapter, "restart", 0)
        self.assertTrue(ok)
        self.assertEqual(service.execute_calls, ["shutdown", "restart"])
        ok, _msg = OSAdapter._power_windows(adapter, "cancel_shutdown", 0)
        self.assertTrue(ok)
        self.assertEqual(service.cancel_calls, 1)
        ok, msg = OSAdapter._power_linux(adapter, "hack", 0)
        self.assertFalse(ok)
        self.assertIn("não suportada", msg)

    def test_os_adapter_lock_and_suspend_stay_direct(self):
        adapter = object.__new__(OSAdapter)
        adapter.config = _FakeConfig()
        adapter._power_service_instance = _FakePowerService()
        fake_proc = SimpleNamespace()
        with patch("core.os_adapter.subprocess.Popen", return_value=fake_proc) as popen:
            ok, msg = OSAdapter._power_windows(adapter, "lock", 0)
            self.assertTrue(ok)
            self.assertIn("Travando", msg)
            self.assertEqual(popen.call_args[0][0], ["rundll32.exe", "user32.dll,LockWorkStation"])
            ok, msg = OSAdapter._power_linux(adapter, "suspend", 0)
            self.assertTrue(ok)
            self.assertIn("Suspendendo", msg)
            self.assertEqual(popen.call_args[0][0], ["systemctl", "suspend"])



class AudioEnginePowerHooksTests(unittest.TestCase):
    def test_speak_returns_generation_and_zero_in_stealth(self):
        engine = AudioEngine(_FakeConfig())
        try:
            with patch.object(engine, "_tts_thread", lambda *a, **k: None), patch.object(
                audio_engine_module.sd, "stop", lambda *a, **k: None
            ):
                generation = engine.speak("olá", open_follow_up=False)
                self.assertGreaterEqual(generation, 1)
        finally:
            engine.stop()

        stealth_engine = AudioEngine(_FakeConfig(stealth_mode=True))
        try:
            self.assertEqual(stealth_engine.speak("olá", open_follow_up=False), 0)
        finally:
            stealth_engine.stop()

    def test_trigger_listening_confirm_origin_wait_seconds_and_chime(self):
        engine = AudioEngine(_FakeConfig())
        try:
            chimes: list[int] = []
            with patch.object(engine, "play_chime", lambda: chimes.append(1)):
                engine.trigger_listening(
                    is_follow_up=False,
                    origin="confirm",
                    wait_seconds=10.0,
                    chime=False,
                )
                self.assertEqual(chimes, [])
                self.assertEqual(engine._listen_origin, "confirm")
                self.assertEqual(
                    engine._max_wait_frames,
                    max(1, round(10.0 * SAMPLE_RATE / FRAME_SAMPLES)),
                )
                self.assertEqual(engine.state, "listening")
                engine.trigger_listening(is_follow_up=True, origin="follow_up")
                self.assertEqual(chimes, [1])
                self.assertEqual(
                    engine._max_wait_frames,
                    max(1, round(6 * SAMPLE_RATE / FRAME_SAMPLES)),
                )
                self.assertIn("confirm", AudioEngine.ORIGIN_TAGS)
        finally:
            engine.stop()

    def test_tts_thread_emits_speaking_completed_only_when_not_cancelled(self):
        engine = AudioEngine(_FakeConfig())
        completed: list[int] = []
        finished: list[int] = []
        engine.speaking_completed.connect(completed.append)
        engine.speaking_finished.connect(lambda: finished.append(1))

        def _patches():
            return (
                patch.object(
                    engine,
                    "_resolve_voice",
                    lambda *a, **k: ("pt-BR-AntonioNeural", "+10%", "+0Hz", ""),
                ),
                patch.object(engine, "_split_sentences", lambda *_a, **_k: ["Oi"]),
                patch.object(
                    engine, "_synthesize_sentence", lambda *a, **k: (b"mp3", True)
                ),
                patch.object(
                    engine,
                    "_decode_tts_bytes",
                    lambda _b: (np.zeros(240, dtype=np.int16), 24000),
                ),
                patch.object(audio_engine_module.sd, "play", lambda *a, **k: None),
                patch.object(engine, "_wait_playback", lambda _g: None),
                patch.object(engine, "_reset_wake_detector", lambda **k: None),
            )

        try:
            engine._tts_generation = 1
            engine._tts_busy.set()
            patches = _patches()
            for patcher in patches:
                patcher.start()
            try:
                engine._tts_thread("Oi", False, generation=1, profile_id=None)
            finally:
                for patcher in reversed(patches):
                    patcher.stop()
            self.assertEqual(completed, [1])
            self.assertEqual(len(finished), 1)

            completed.clear()
            finished.clear()
            engine._tts_generation = 2  # simula cancel_tts/barge-in durante a fala
            engine._tts_busy.set()
            patches = _patches()
            for patcher in patches:
                patcher.start()
            try:
                engine._tts_thread("Oi", False, generation=1, profile_id=None)
            finally:
                for patcher in reversed(patches):
                    patcher.stop()
            self.assertEqual(completed, [])
            self.assertEqual(finished, [])
        finally:
            engine.stop()

